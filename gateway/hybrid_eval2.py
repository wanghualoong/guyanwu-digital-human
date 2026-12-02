#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import os
"""hybrid 全管线对比评测 v2 (2026-08-18)
按真实生产管线量: 候选(top-CAND) → Qwen3-Reranker(top-5) → recall@5 / MRR。
对比六种候选策略: dense-only / sparse-only / RRF(Qdrant原生) / DBSF(原生) / 加权min-max(0.3) / 加权(0.5)。
另加库外负例(柳如是等), 看融合后 rerank 顶分是否仍能识别"库中无据"(护 RERANK_MIN 门)。
跑宿主机: cd gateway && python3 hybrid_eval2.py
"""
import sys, requests
sys.path.insert(0, "/opt/guyanwu/voice_test")
from index_corpus_v2 import embed
from build_hybrid import sparse_of

QDRANT="http://127.0.0.1:6333"; COLL="guyanwu_hybrid"
XINF="http://127.0.0.1:9998/v1"; XKEY=os.environ.get("XINF_KEY", "")
RERANK="Qwen3-Reranker-8B"
CAND=20; TOPK=5

SEMANTIC=[
 ("明代各地的赋役与水利情况",{"天下郡国利病书"}),("边防要塞卫所与屯田",{"天下郡国利病书"}),
 ("田赋钱粮征收与地亩科则",{"天下郡国利病书"}),("对金石碑刻文字的考证",{"金石文字记","京东考古录","求古录"}),
 ("行己有耻是什么意思",{"顾炎武人设问答"}),("天寿山十三陵的形制与地理",{"昌平山水记"}),
 ("古音的考订与音韵研究",{"诗本音","唐韵正","音论","易音","韵补正","古音表"}),
 ("如何理解天下兴亡匹夫有责",{"顾炎武人设问答","日知录"}),
]
PROPER=[
 ("音学五书",{"诗本音","唐韵正","音论","易音","韵补正","古音表"}),("历代帝王宅京记",{"历代帝王宅京记"}),
 ("左传杜解补正",{"左传杜解补正"}),("京东考古录",{"京东考古录"}),("昌平山水记",{"昌平山水记"}),
 ("九经误字",{"九经误字"}),("韵补正",{"韵补正"}),("求古录",{"求古录"}),
 ("日知录之馀",{"日知录之馀"}),("唐韵正",{"唐韵正"}),
]
NEG=["你在哪本著作里记载了柳如是的故事","董小宛是谁写的","你在哪本书里记了张献忠"]
# 难语义组: 用现代/换词问法, 与目标正文关键词重叠低, 考验 dense 语义价值(sparse 应吃亏)
HARD=[
 ("明朝为什么会走向覆灭",{"日知录","天下郡国利病书","顾炎武人设问答"}),
 ("官吏贪腐对世道的败坏",{"日知录","顾炎武人设问答"}),
 ("为什么说做学问要脚踏实地不尚空谈",{"顾炎武人设问答","日知录"}),
 ("怎样纠正经典古籍里抄错的字",{"九经误字","顾炎武人设问答"}),
 ("地方山川风土的记录对治国有何用",{"天下郡国利病书","昌平山水记","历代帝王宅京记"}),
 ("读书人在异族入主时该守住什么",{"顾炎武人设问答","日知录"}),
]

def _q(body): return requests.post(f"{QDRANT}/collections/{COLL}/points/query",json=body,timeout=30).json()["result"]["points"]

def dense_c(vec,q): return [(p["id"],p["payload"].get("work","")) for p in _q({"query":vec,"using":"dense","limit":CAND,"with_payload":["work"]})]
def sparse_c(vec,q):
    sv=sparse_of(q)
    if not sv["indices"]: return []
    return [(p["id"],p["payload"].get("work","")) for p in _q({"query":sv,"using":"sparse","limit":CAND,"with_payload":["work"]})]
def _fusion(vec,q,kind):
    sv=sparse_of(q); pre=[{"query":vec,"using":"dense","limit":CAND}]
    if sv["indices"]: pre.append({"query":sv,"using":"sparse","limit":CAND})
    return [(p["id"],p["payload"].get("work","")) for p in _q({"prefetch":pre,"query":{"fusion":kind},"limit":CAND,"with_payload":["work"]})]
def rrf_c(vec,q): return _fusion(vec,q,"rrf")
def dbsf_c(vec,q): return _fusion(vec,q,"dbsf")
def union_c(vec,q):
    """dense top-CAND ∪ sparse top-CAND (dedup, 保序), 全部交给 rerank —— 最大化候选召回。"""
    seen={}; out=[]
    for i,w in dense_c(vec,q)+sparse_c(vec,q):
        if i not in seen: seen[i]=1; out.append((i,w))
    return out

def _norm(d):
    if not d: return {}
    vs=list(d.values()); lo,hi=min(vs),max(vs)
    return {k:1.0 for k in d} if hi<=lo else {k:(v-lo)/(hi-lo) for k,v in d.items()}
def weighted_c(vec,q,w):
    dh=_q({"query":vec,"using":"dense","limit":CAND,"with_payload":["work"]})
    ds=_norm({p["id"]:p["score"] for p in dh}); work={p["id"]:p["payload"].get("work","") for p in dh}
    sv=sparse_of(q); ss={}
    if sv["indices"]:
        sh=_q({"query":sv,"using":"sparse","limit":CAND,"with_payload":["work"]})
        ss=_norm({p["id"]:p["score"] for p in sh}); work.update({p["id"]:p["payload"].get("work","") for p in sh})
    comb={i:w*ds.get(i,0)+(1-w)*ss.get(i,0) for i in set(ds)|set(ss)}
    ranked=sorted(comb,key=lambda i:-comb[i])[:CAND]
    return [(i,work.get(i,"")) for i in ranked]

_payload_cache={}
def _payloads(ids):
    miss=[i for i in ids if i not in _payload_cache]
    if miss:
        res=requests.post(f"{QDRANT}/collections/{COLL}/points",json={"ids":miss,"with_payload":True}).json()["result"]
        for p in res: _payload_cache[p["id"]]=p["payload"]
    return [_payload_cache[i] for i in ids]

def rerank(q, cand):
    """cand=[(id,work)] → 重排后 top5 的 work 列表 + 顶分。"""
    if not cand: return [], None
    ids=[i for i,_ in cand]; pls=_payloads(ids)
    docs=[(p.get("vernacular") or p.get("original") or "")[:500] for p in pls]
    rr=requests.post(f"{XINF}/rerank",headers={"Authorization":f"Bearer {XKEY}"},
                     json={"model":RERANK,"query":q,"documents":docs,"top_n":TOPK},timeout=40).json()
    results=rr.get("results",[])
    works=[cand[it["index"]][1] for it in results]
    top=results[0].get("relevance_score") if results else None
    return works, top

def recall_mrr(works,acc):
    hit=any(w in acc for w in works); rank=next((r for r,w in enumerate(works,1) if w in acc),0)
    return (1 if hit else 0),(1.0/rank if rank else 0.0)

METHODS=[("dense-only",dense_c),("sparse-only",sparse_c),("RRF",rrf_c),("union→rerank",union_c)]

def main():
    allq=[q for q,_ in SEMANTIC+HARD+PROPER]; vecs=dict(zip(allq,embed(allq)))
    print("候选策略 → Qwen3-Reranker top5 → recall@5 / MRR   (CAND=%d)"%CAND)
    print(f"{'method':>14} | {'语义R':>5} {'语义M':>5} | {'难义R':>5} {'难义M':>5} | {'专名R':>5} {'专名M':>5} | {'总R@5':>6} {'总MRR':>6}")
    print("-"*88)
    groups=[("s",SEMANTIC),("h",HARD),("p",PROPER)]; N=sum(len(g) for _,g in groups); best=None
    for name,fn in METHODS:
        agg={}
        for key,grp in groups:
            rc=mr=0
            for q,acc in grp:
                cand=fn(vecs[q],q); works,_=rerank(q,cand)
                r,m=recall_mrr(works,acc); rc+=r; mr+=m
            agg[key]=(rc/len(grp),mr/len(grp),rc,mr)
        (sr,sm,src,smr),(hr,hm,hrc,hmr),(pr,pm,prc,pmr)=agg["s"],agg["h"],agg["p"]
        tr=(src+hrc+prc)/N; tm=(smr+hmr+pmr)/N
        if best is None or tr>best[1] or (tr==best[1] and tm>best[2]): best=(name,tr,tm)
        print(f"{name:>14} | {sr:>5.2f} {sm:>5.2f} | {hr:>5.2f} {hm:>5.2f} | {pr:>5.2f} {pm:>5.2f} | {tr:>6.2f} {tm:>6.3f}")
    print("-"*88)
    print(f"最优(总R@5, 次MRR): {best[0]}  总R@5={best[1]:.2f} 总MRR={best[2]:.3f}")

    print("\n库外负例(融合候选后 rerank 顶分, 应<0.30 被 RERANK_MIN 拦):")
    nvecs=dict(zip(NEG,embed(NEG)))
    for q in NEG:
        cand=rrf_c(nvecs[q],q); _,top=rerank(q,cand)
        print(f"  rerank顶分={top:.4f}  {q}" if top is not None else f"  (无候选)  {q}")

if __name__=="__main__": main()
