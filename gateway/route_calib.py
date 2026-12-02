# -*- coding: utf-8 -*-
# 语义路由阈值标定: 对 200 题只跑 embedding 路由(不调 LLM), 看 argmax 原始准确率, 及各 margin 阈值下的
# 覆盖率(免 LLM 比例)与被覆盖子集准确率。据此选 SEM_ROUTE_MARGIN。
import app
from route_test_200 import PERSONA, SEARCH

items = [(q, "persona") for q in PERSONA] + [(q, "search") for q in SEARCH]
rows = []
for q, exp in items:
    sr = app.semantic_route(q)
    if sr is None:
        rows.append((q, exp, "NA", 0.0)); continue
    rows.append((q, exp, sr[0], sr[1]))

# 原始 argmax 准确率(忽略阈值)
correct = sum(1 for q,exp,r,m in rows if r == exp)
print(f"argmax 原始准确率: {correct}/{len(rows)} = {correct/len(rows)*100:.1f}%")
wrong = [(q,exp,r,m) for q,exp,r,m in rows if r != exp and r!="NA"]
if wrong:
    print("argmax 判错的题(按 margin 升序):")
    for q,exp,r,m in sorted(wrong, key=lambda x:x[3]):
        print(f"  margin={m:.3f}  期望={exp} 判={r}  {q}")

print("\nmargin阈值   覆盖率(免LLM)   覆盖子集准确率   回退LLM数")
for T in [0.0,0.01,0.02,0.03,0.04,0.05,0.06,0.08,0.10,0.12,0.15]:
    covered = [(q,exp,r,m) for q,exp,r,m in rows if r!="NA" and m>=T]
    fb = len(rows)-len(covered)
    acc = sum(1 for q,exp,r,m in covered if r==exp)/len(covered)*100 if covered else 0
    print(f"  {T:.2f}       {len(covered)/len(rows)*100:5.1f}%          {acc:5.1f}%          {fb}")
