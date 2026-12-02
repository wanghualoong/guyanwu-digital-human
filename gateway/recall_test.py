# -*- coding: utf-8 -*-
"""顾炎武 RAG 检索召回回归 (2026-08-14)
与 route_test_200.py(路由/护栏纯函数, 容器内跑)互补: 本脚本连 Qdrant+Xinference,
校验"著作在库 + 语义查询能召回", 覆盖 2026-08-14 新入库的《天下郡国利病书》(1509条)。

执行环境: 宿主机(依赖 127.0.0.1:6333 Qdrant 与 Xinference)。
  cd /opt/guyanwu/voice_test/gateway && python3 recall_test.py
嵌入复用 index_corpus_v2.embed()(token 留在该文件内, 不上命令行)。
断言口径: 期望著作(或候选集之一)出现在 top-K 命中的 work 里; 阈值留足余量防脆断。
新增著作/查询直接往 RECALL 里加, 并更新计数。标准结果: 全部 PASS。
"""
import importlib.util, requests, sys

spec = importlib.util.spec_from_file_location("idx", "/opt/guyanwu/voice_test/index_corpus_v2.py")
idx = importlib.util.module_from_spec(spec); spec.loader.exec_module(idx)
Q = "http://127.0.0.1:6333"
COLL = "guyanwu"

# --- KB 完整性: (著作, 最少条数); 防止某著作被整体丢弃的回归(如曾经的天下郡国利病书只进7条) ---
MIN_TOTAL = 8100
WORK_MIN = [
    ("天下郡国利病书", 1500),   # 2026-08-14 补入, 实测 1509
    ("日知录",         2200),   # 实测 2319
    ("顾炎武诗歌材料", 700),    # 实测 778
]

# --- 召回: (查询, 期望命中(著作 或 候选集), top-K) ; 期望之一出现在前K个结果的 work 中即通过 ---
RECALL = [
    # 天下郡国利病书(本轮新入库, 重点覆盖)
    ("明代各地的赋役与水利情况",       "天下郡国利病书", 5),
    ("边防要塞卫所与屯田",             "天下郡国利病书", 5),
    ("田赋钱粮征收与地亩科则",         "天下郡国利病书", 5),
    # 锚点著作(防 KB 大面积错乱/串位)
    ("顾炎武对金石文字的考证",         "金石文字记",     3),
    # 音韵: 用内容向问法(书目/列举向问法会被"昆山顾炎武…著"样板头抢占, 属已知元问题局限, 不作断言)
    ("顾炎武在音韵学上的贡献与古音考证", {"韵补正","古音表","音论","诗本音","唐韵正","易音"}, 5),
    ("行己有耻是什么意思",             "顾炎武人设问答", 3),
    ("昌平天寿山十三陵的形制",         "昌平山水记",     5),
]

def search(q, k):
    v = idx.embed([q])[0]
    r = requests.post(f"{Q}/collections/{COLL}/points/search",
                      json={"vector": v, "limit": k, "with_payload": True}, timeout=30)
    r.raise_for_status()
    return r.json()["result"]

def work_counts():
    c = {}; nxt = None; total = 0
    while True:
        b = {"limit": 1000, "with_payload": True, "with_vector": False}
        if nxt: b["offset"] = nxt
        j = requests.post(f"{Q}/collections/{COLL}/points/scroll", json=b, timeout=60).json()["result"]
        for p in j["points"]:
            w = p["payload"].get("work"); c[w] = c.get(w, 0) + 1; total += 1
        nxt = j.get("next_page_offset")
        if not nxt: break
    return c, total

def main():
    fails = 0
    print("======== KB 完整性 ========")
    counts, total = work_counts()
    ok = total >= MIN_TOTAL
    fails += 0 if ok else 1
    print(f"  [{'PASS' if ok else 'FAIL'}] 总点数 {total} (>= {MIN_TOTAL})")
    for w, mn in WORK_MIN:
        n = counts.get(w, 0); ok = n >= mn
        fails += 0 if ok else 1
        print(f"  [{'PASS' if ok else 'FAIL'}] {w} {n} 条 (>= {mn})")

    print("\n======== 语义召回 top-K ========")
    for q, expect, k in RECALL:
        hits = search(q, k)
        works = [h["payload"].get("work") for h in hits]
        want = expect if isinstance(expect, set) else {expect}
        hit = any(w in want for w in works)
        fails += 0 if hit else 1
        top = hits[0]["score"] if hits else 0.0
        exp_s = "/".join(sorted(want)) if len(want) > 1 else next(iter(want))
        print(f"  [{'PASS' if hit else 'FAIL'}] «{q}» top{k}含[{exp_s}]  实得: "
              + ", ".join(f"{w}({h['score']:.2f})" for w, h in zip(works, hits)))

    n_cases = 1 + len(WORK_MIN) + len(RECALL)
    print(f"\n======== 汇总: {n_cases-fails}/{n_cases} 通过, 失败 {fails} ========")
    sys.exit(1 if fails else 0)

if __name__ == "__main__":
    main()
