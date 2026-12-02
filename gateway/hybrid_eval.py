#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hybrid 召回评测 (2026-08-18)
对比 dense-only vs 加权融合(min-max 归一, score=w·dense+(1-w)·sparse) 的召回质量。
eval 集: 语义/paraphrase 组(dense 强项) + 专名/书名/精确词组(dense 弱项, keyword 强项)。
ground truth = 期望 work 应出现在 top-K。指标: recall@5 与 MRR(首个命中 work 的 1/rank)。
扫 w_vec × threshold, 标最优, 并单列用户指定的 w_vec=0.3/thr=0.2。
跑宿主机: cd gateway && python3 hybrid_eval.py
"""
import sys, requests
sys.path.insert(0, "/opt/guyanwu/voice_test")
from index_corpus_v2 import embed          # 复用嵌入(含有效 key, token 不落新文件)
from build_hybrid import sparse_of          # 与入库同一套 char n-gram

QDRANT = "http://127.0.0.1:6333"
COLL   = "guyanwu_hybrid"
CAND   = 30      # 候选池
TOPK   = 5       # 评测 top-K

# —— eval 集: (query, {可接受 work 集合}) ——
SEMANTIC = [
 ("明代各地的赋役与水利情况",           {"天下郡国利病书"}),
 ("边防要塞卫所与屯田",                 {"天下郡国利病书"}),
 ("田赋钱粮征收与地亩科则",             {"天下郡国利病书"}),
 ("对金石碑刻文字的考证",               {"金石文字记","京东考古录","求古录"}),
 ("行己有耻是什么意思",                 {"顾炎武人设问答"}),
 ("天寿山十三陵的形制与地理",           {"昌平山水记"}),
 ("古音的考订与音韵研究",               {"诗本音","唐韵正","音论","易音","韵补正","古音表"}),
 ("如何理解天下兴亡匹夫有责",           {"顾炎武人设问答","日知录"}),
]
PROPER = [
 ("音学五书",       {"诗本音","唐韵正","音论","易音","韵补正","古音表"}),
 ("历代帝王宅京记", {"历代帝王宅京记"}),
 ("左传杜解补正",   {"左传杜解补正"}),
 ("京东考古录",     {"京东考古录"}),
 ("昌平山水记",     {"昌平山水记"}),
 ("九经误字",       {"九经误字"}),
 ("韵补正",         {"韵补正"}),
 ("求古录",         {"求古录"}),
 ("日知录之馀",     {"日知录之馀"}),
 ("唐韵正",         {"唐韵正"}),
]

def _q(body):
    return requests.post(f"{QDRANT}/collections/{COLL}/points/query", json=body, timeout=30).json()["result"]["points"]

def dense_hits(vec):
    pts = _q({"query": vec, "using": "dense", "limit": CAND, "with_payload": ["work"]})
    return [(p["id"], p["score"], p["payload"].get("work","")) for p in pts]

def sparse_hits(query):
    sv = sparse_of(query)
    if not sv["indices"]:
        return []
    pts = _q({"query": sv, "using": "sparse", "limit": CAND, "with_payload": ["work"]})
    return [(p["id"], p["score"], p["payload"].get("work","")) for p in pts]

def _norm(d):
    if not d: return {}
    vs = list(d.values()); lo, hi = min(vs), max(vs)
    if hi <= lo: return {k: 1.0 for k in d}
    return {k: (v-lo)/(hi-lo) for k,v in d.items()}

def fuse(dh, sh, w_vec, thr):
    ds = _norm({i:s for i,s,_ in dh})
    ss = _norm({i:s for i,s,_ in sh})
    work = {i:wk for i,_,wk in dh}; work.update({i:wk for i,_,wk in sh})
    combined = {}
    for i in set(ds)|set(ss):
        combined[i] = w_vec*ds.get(i,0.0) + (1-w_vec)*ss.get(i,0.0)
    ranked = sorted(combined.items(), key=lambda x:-x[1])
    kept = [(i,sc) for i,sc in ranked if sc >= thr]
    return [(i, work.get(i,"")) for i,_ in kept], [(i,work.get(i,""),sc) for i,sc in ranked]

def recall_mrr(topk_works, accept):
    hit = any(w in accept for w in topk_works)
    rank = next((r for r,w in enumerate(topk_works,1) if w in accept), 0)
    return (1 if hit else 0), (1.0/rank if rank else 0.0)

def eval_config(w_vec, thr, cache):
    """返回 (语义 recall,语义 mrr, 专名 recall,专名 mrr)"""
    def run(group):
        rc=mr=0
        for q,acc in group:
            dh,sh = cache[q]
            fused,_ = fuse(dh, sh, w_vec, thr)
            works=[w for _,w in fused[:TOPK]]
            r,m = recall_mrr(works, acc); rc+=r; mr+=m
        return rc/len(group), mr/len(group)
    return run(SEMANTIC)+run(PROPER)

def eval_dense(cache):
    def run(group):
        rc=mr=0
        for q,acc in group:
            dh,_=cache[q]
            works=[w for _,_,w in dh[:TOPK]]
            r,m=recall_mrr(works,acc); rc+=r; mr+=m
        return rc/len(group), mr/len(group)
    return run(SEMANTIC)+run(PROPER)

def main():
    cache={}
    allq=[q for q,_ in SEMANTIC+PROPER]
    vecs=embed(allq)
    for (q,_),v in zip(SEMANTIC+PROPER, vecs):
        cache[q]=(dense_hits(v), sparse_hits(q))

    print("="*70)
    print("baseline: DENSE-ONLY (top5)")
    sr,sm,pr,pm = eval_dense(cache)
    print(f"  语义组  recall@5={sr:.2f}  MRR={sm:.3f}   (n={len(SEMANTIC)})")
    print(f"  专名组  recall@5={pr:.2f}  MRR={pm:.3f}   (n={len(PROPER)})")
    print(f"  总体    recall@5={(sr*len(SEMANTIC)+pr*len(PROPER))/(len(SEMANTIC)+len(PROPER)):.2f}"
          f"  MRR={(sm*len(SEMANTIC)+pm*len(PROPER))/(len(SEMANTIC)+len(PROPER)):.3f}")

    print("\n"+"="*70)
    print("WEIGHTED HYBRID sweep (阈值仅影响过滤, 这里 recall/MRR 用 thr=0 排名评; 另列 thr 存活)")
    print(f"{'w_vec':>6} | {'语义 R@5':>8} {'语义MRR':>7} | {'专名 R@5':>8} {'专名MRR':>7} | {'总R@5':>6} {'总MRR':>6}")
    print("-"*70)
    best=None
    for w in [0.1,0.2,0.3,0.4,0.5,0.7]:
        sr,sm,pr,pm = eval_config(w, 0.0, cache)
        n1,n2=len(SEMANTIC),len(PROPER)
        tot_r=(sr*n1+pr*n2)/(n1+n2); tot_m=(sm*n1+pm*n2)/(n1+n2)
        mark=""
        if best is None or tot_r>best[1] or (tot_r==best[1] and tot_m>best[2]):
            best=(w,tot_r,tot_m);
        print(f"{w:>6.1f} | {sr:>8.2f} {sm:>7.3f} | {pr:>8.2f} {pm:>7.3f} | {tot_r:>6.2f} {tot_m:>6.3f}")
    print("-"*70)
    print(f"最优(按总 recall@5, 次 MRR): w_vec={best[0]}  总recall@5={best[1]:.2f} 总MRR={best[2]:.3f}")

    # 用户指定配置 + 阈值存活
    print("\n"+"="*70)
    print("用户指定: w_vec=0.3, threshold=0.2  (逐 query 阈值存活数, 看是否误杀)")
    for q,acc in SEMANTIC+PROPER:
        dh,sh=cache[q]
        fused,ranked = fuse(dh,sh,0.3,0.2)
        works=[w for _,w in fused[:TOPK]]
        r,m=recall_mrr(works,acc)
        survive=len(fused)
        top_before=ranked[0][2] if ranked else 0
        tag="OK " if r else "MISS"
        print(f"  [{tag}] R@5={r} MRR={m:.2f} 存活={survive:2d}/{len(ranked)} 顶分={top_before:.2f}  {q}")

if __name__=="__main__":
    main()
