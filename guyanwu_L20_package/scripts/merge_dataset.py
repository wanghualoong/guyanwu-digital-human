#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""合并基线集 + LLM 改写集，去重、打散，产出最终训练集 guyanwu_sft_plus_final.jsonl
用法：python scripts/merge_dataset.py dataset/guyanwu_sft.jsonl dataset/guyanwu_sft_plus.jsonl
"""
import json, sys, random
random.seed(42)
out = []
seen = set()
for fp in sys.argv[1:]:
    for l in open(fp, encoding='utf-8'):
        try: d = json.loads(l)
        except Exception: continue
        key = (d.get('instruction','')[:40], d.get('output','')[:40])
        if key in seen: continue
        seen.add(key); out.append(d)
random.shuffle(out)
dst = 'dataset/guyanwu_sft_final.jsonl'
with open(dst, 'w', encoding='utf-8') as f:
    for d in out: f.write(json.dumps(d, ensure_ascii=False)+'\n')
print(f"合并去重后 {len(out)} 条 -> {dst}")
print("→ 把 configs/qwen3.6_35b_qlora.yaml 的 dataset 改成 guyanwu_sft_final，并在 dataset_info.json 增加同名条目")
