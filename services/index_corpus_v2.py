#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
顾炎武 RAG 知识库重建 v2 (2026-07-31)
数据来源(人工校验):
  1) 主库  RAG最终语料_6498.jsonl  —— 原文+白话, 只保留 vernacular 与 original_text 均非空者(4837), 自动丢弃 待补译。
  2) 人设问答 RL/顾炎武数字人训练QA_合并版.md —— 核心QA(等级A/B, 排除C) + 原典扩展QA(1500), 第一人称答问, 标 type=persona_qa。
纯 requests 实现(宿主机 python3 无 openai 亦可运行); 嵌入走 xinference /v1/embeddings, 用有效 key。
payload 兼容网关 app.py: 字段 original / vernacular / src (+ type/work/grade 便于溯源与过滤)。
"""
import json, re, time, requests, os, sys

QDRANT   = "http://127.0.0.1:6333"
COLL     = "guyanwu"
DIM      = 4096
XINF     = "http://127.0.0.1:9998/v1"
XKEY=os.environ.get("XINF_KEY", "")   # 有效 key(test-guyanwu-library); 旧 xf-Ygm9 已失效
EMB      = "Qwen3-Embedding-8B"
HDR      = {"Authorization": f"Bearer {XKEY}", "Content-Type": "application/json"}

RAG_JSONL = "/opt/guyanwu/guyanwu_L20_package/dataset_new/RAG/RAG最终语料_6498.jsonl"
RL_MD     = "/opt/guyanwu/guyanwu_L20_package/dataset_new/RL/顾炎武数字人训练QA_合并版.md"

MAXLEN = 1500   # 嵌入截断长度


def mk_src(work, section):
    s = (section or "").strip().replace(" > ", "·").replace(">", "·")
    w = (work or "").strip()
    return (w + "·" + s) if (w and s) else (w or s)


def load_primary():
    """主库: 保留原文非空的条目; 有白话则嵌白话(优先), 无白话则嵌文言原文。
    (2026-08-14: 天下郡国利病书等无白话译本的大著, 改为嵌文言原文入库, 不再整段丢弃。)"""
    rows = []
    for line in open(RAG_JSONL, encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        d = json.loads(line)
        o = (d.get("original_text") or "").strip()
        v = (d.get("vernacular") or "").strip()
        if not o:                     # 原文都没有 → 无内容残片, 丢弃
            continue
        rows.append({
            "payload": {
                "original":  o,
                "vernacular": v,       # 可能为空(如天下郡国利病书); 网关 rerank/展示已按 v or o 回退
                "src":       mk_src(d.get("work"), d.get("section")),
                "work":      d.get("work", ""),
                "type":      "primary",
            },
            "embed": (v or o)[:MAXLEN],  # 白话优先; 无白话则退回文言原文作嵌入文本
        })
    return rows


def load_persona_qa():
    """人设问答: 解析核心QA(### QA-###, 有等级, 排除C) 与 原典扩展QA(## QA-EX-####)。
    嵌入文本 = 问+答(问在前, 利于按用户提问召回); 答存 vernacular 作参考/重排文本。"""
    txt = open(RL_MD, encoding="utf-8").read()
    rows = []
    dropped_c = 0
    # 以 QA 标题切块(2~3 个 #, 兼容 QA-001 与 QA-EX-0001)
    blocks = re.split(r'^#{2,3}\s+QA(?:-EX)?-\d+\s*$', txt, flags=re.M)
    heads  = re.findall(r'^#{2,3}\s+(QA(?:-EX)?-\d+)\s*$', txt, flags=re.M)
    for head, body in zip(heads, blocks[1:]):
        grade = re.search(r'^-\s*等级：\s*(\S+)', body, flags=re.M)
        grade = grade.group(1) if grade else ""
        if grade == "C":               # C 级: 谨慎辨析, 不作确定事实, 排除
            dropped_c += 1
            continue
        q = re.search(r'^-\s*问：\s*(.+)', body, flags=re.M)
        a = re.search(r'^-\s*答：\s*(.+)', body, flags=re.M)
        if not q or not a:
            continue
        q = q.group(1).strip(); a = a.group(1).strip()
        if not q or not a:
            continue
        is_ex = head.startswith("QA-EX")
        rows.append({
            "payload": {
                "original":  q,        # 问
                "vernacular": a,       # 答(网关用它作参考文本与重排文本)
                "src":       "顾炎武问答·原典扩展" if is_ex else "顾炎武问答·核心",
                "work":      "顾炎武人设问答",
                "type":      "persona_qa",
                "grade":     grade,
            },
            "embed": (q + "\n" + a)[:MAXLEN],
        })
    return rows, dropped_c


def embed(texts):
    r = requests.post(f"{XINF}/embeddings", headers=HDR,
                      json={"model": EMB, "input": texts}, timeout=120)
    r.raise_for_status()
    return [e["embedding"] for e in r.json()["data"]]


def main():
    prim = load_primary()
    pqa, dropped_c = load_persona_qa()
    print(f"主库 primary: {len(prim)}")
    print(f"人设问答 persona_qa: {len(pqa)}  (排除 C 级 {dropped_c} 条)")
    rows = prim + pqa
    total = len(rows)
    print(f"合计待入库: {total}")

    # 重建集合
    requests.delete(f"{QDRANT}/collections/{COLL}")
    r = requests.put(f"{QDRANT}/collections/{COLL}",
                     json={"vectors": {"size": DIM, "distance": "Cosine"}})
    print("create collection:", r.status_code)

    B = 16; n = 0; t0 = time.time()
    for i in range(0, total, B):
        batch = rows[i:i+B]
        vecs = embed([b["embed"] for b in batch])
        points = [{"id": i+j, "vector": vecs[j], "payload": batch[j]["payload"]}
                  for j in range(len(batch))]
        rr = requests.put(f"{QDRANT}/collections/{COLL}/points", json={"points": points})
        if rr.status_code >= 300:
            print("UPSERT ERR", rr.status_code, rr.text[:300]); sys.exit(1)
        n += len(batch)
        if n % 512 == 0:
            print(f"  indexed {n}/{total} ({time.time()-t0:.0f}s)", flush=True)
    print(f"DONE indexed {n} in {time.time()-t0:.0f}s")

    info = requests.get(f"{QDRANT}/collections/{COLL}").json()["result"]
    print("collection points:", info["points_count"], "status:", info["status"])


if __name__ == "__main__":
    main()
