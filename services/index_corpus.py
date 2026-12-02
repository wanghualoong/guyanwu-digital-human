import os
import json, requests, time, html
from openai import OpenAI
QDRANT="http://127.0.0.1:6333"; COLL="guyanwu"; DIM=4096
EMB_MODEL="Qwen3-Embedding-8B"
cli=OpenAI(base_url="http://127.0.0.1:9998/v1", api_key=os.environ.get("XINF_KEY", ""))
SRC="/opt/guyanwu/guyanwu_L20_package/sources/wenyanguji/顾炎武_古今对照.jsonl"

# 1) 建集合
requests.delete(f"{QDRANT}/collections/{COLL}")
r=requests.put(f"{QDRANT}/collections/{COLL}", json={"vectors":{"size":DIM,"distance":"Cosine"}})
print("create collection:", r.status_code)

# 2) 读语料
rows=[]
for l in open(SRC, encoding='utf-8'):
    l=l.strip()
    if not l: continue
    d=json.loads(l)
    o=(d.get('original') or '').strip(); v=(d.get('vernacular') or '').strip()
    if len(o)<10 and len(v)<10: continue
    juan=(d.get('juan') or '').strip().strip('/').split('/')[-1].lstrip('●').strip()
    src=(d.get('book','')+ ('·'+juan if juan else '')).strip('·')
    rows.append({"original":o,"vernacular":v,"book":d.get('book',''),"juan":juan,"src":src})
print("rows:", len(rows))

def embed(texts):
    r=cli.embeddings.create(model=EMB_MODEL, input=texts)
    return [e.embedding for e in r.data]

# 3) 批量 embed(白话优先, 缺则原文) + upsert
B=32; n=0; t0=time.time()
for i in range(0, len(rows), B):
    batch=rows[i:i+B]
    texts=[(r['vernacular'] if len(r['vernacular'])>=10 else r['original'])[:1500] for r in batch]
    vecs=embed(texts)
    points=[{"id":i+j, "vector":vecs[j], "payload":batch[j]} for j in range(len(batch))]
    requests.put(f"{QDRANT}/collections/{COLL}/points", json={"points":points})
    n+=len(batch)
    if n % 640 == 0: print(f"  indexed {n}/{len(rows)} ({time.time()-t0:.0f}s)", flush=True)
print(f"DONE indexed {n} in {time.time()-t0:.0f}s")
# 校验
info=requests.get(f"{QDRANT}/collections/{COLL}").json()
print("collection points:", info['result']['points_count'])
