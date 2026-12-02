#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""构建 guyanwu_hybrid 平行集合 (2026-08-18, hybrid 召回实验)
思路: 从现网 guyanwu scroll 出全部点(含 dense 向量+payload), 就地按 char unigram+bigram 算
sparse(TF, 配合 Qdrant idf modifier ≈ TF-IDF/BM25 关键词分), 灌入新集合 guyanwu_hybrid
(named vectors: dense 4096 Cosine + sparse idf)。**不重新嵌入、不碰现网 guyanwu。**
"""
import requests, zlib, re, sys, time

QDRANT = "http://127.0.0.1:6333"
SRC    = "guyanwu"
DST    = "guyanwu_hybrid"
DIM    = 4096

_CJK = re.compile(r"[一-鿿]")
_TOK = re.compile(r"[一-鿿A-Za-z0-9]+")   # 连续 CJK/字母数字段

def _idx(term):
    # 稳定 term->u32 (Qdrant sparse indices 需 u32)
    return zlib.crc32(term.encode("utf-8")) & 0x7fffffff

def sparse_of(text):
    """char unigram + bigram (CJK) / 词 (字母数字) 的 TF 稀疏向量。"""
    tf = {}
    for seg in _TOK.findall(text or ""):
        if _CJK.search(seg):                       # 中文段: 逐字 unigram + 相邻 bigram
            chars = list(seg)
            for c in chars:
                tf[c] = tf.get(c, 0) + 1
            for i in range(len(chars) - 1):
                bg = chars[i] + chars[i+1]
                tf[bg] = tf.get(bg, 0) + 1
        else:                                       # 英文/数字: 整段 + 小写
            w = seg.lower()
            tf[w] = tf.get(w, 0) + 1
    if not tf:
        return {"indices": [], "values": []}
    # 同一 crc 桶合并(碰撞极少)
    bucket = {}
    for term, c in tf.items():
        k = _idx(term)
        bucket[k] = bucket.get(k, 0) + c
    idxs = list(bucket.keys())
    vals = [float(bucket[k]) for k in idxs]
    return {"indices": idxs, "values": vals}

def main():
    # 1) 重建目标集合
    requests.delete(f"{QDRANT}/collections/{DST}")
    r = requests.put(f"{QDRANT}/collections/{DST}", json={
        "vectors": {"dense": {"size": DIM, "distance": "Cosine"}},
        "sparse_vectors": {"sparse": {"modifier": "idf"}},
    })
    print("create", DST, r.status_code, r.text[:200])
    if r.status_code >= 300:
        sys.exit(1)

    # 2) scroll 现网全部点(含向量)
    t0 = time.time(); n = 0; nxt = None
    while True:
        body = {"limit": 256, "with_payload": True, "with_vector": True}
        if nxt is not None:
            body["offset"] = nxt
        res = requests.post(f"{QDRANT}/collections/{SRC}/points/scroll", json=body, timeout=60).json()["result"]
        pts = res["points"]
        if not pts:
            break
        out = []
        for p in pts:
            pl = p["payload"]
            dense = p["vector"]
            # 源集合是无名向量 → scroll 返回 list; 若已是 dict 取默认
            if isinstance(dense, dict):
                dense = dense.get("") or dense.get("dense") or next(iter(dense.values()))
            # 关键词文本纳入 work+src(书名/篇名只存于元数据, 正文常不含), 使专名/书名查询可命中;
            # idf modifier 自动压低"日知录"等高频、抬高"京东考古录"等稀有书名。
            kw_text = " ".join([pl.get("work") or "", pl.get("src") or "",
                                pl.get("original") or "", pl.get("vernacular") or ""])
            out.append({
                "id": p["id"],
                "vector": {"dense": dense, "sparse": sparse_of(kw_text)},
                "payload": pl,
            })
        rr = requests.put(f"{QDRANT}/collections/{DST}/points", json={"points": out})
        if rr.status_code >= 300:
            print("UPSERT ERR", rr.status_code, rr.text[:300]); sys.exit(1)
        n += len(out)
        nxt = res.get("next_page_offset")
        if n % 1024 == 0 or nxt is None:
            print(f"  indexed {n} ({time.time()-t0:.0f}s)", flush=True)
        if nxt is None:
            break

    info = requests.get(f"{QDRANT}/collections/{DST}").json()["result"]
    print(f"DONE {n} points in {time.time()-t0:.0f}s; collection points:",
          info["points_count"], "status:", info["status"])

if __name__ == "__main__":
    main()
