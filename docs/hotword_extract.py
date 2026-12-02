# -*- coding: utf-8 -*-
"""从 RAG/训练语料 数据驱动地抽领域专名, 生成热词候选表 (人名/地名/专名 + 《》著作)"""
import sys, json, glob, re, collections
sys.path.insert(0, "/tmp/jieba_pkg")
import jieba, jieba.posseg as pseg

DATADIRS = ["/opt/guyanwu/guyanwu_L20_package/dataset",
            "/opt/guyanwu/guyanwu_L20_package/dataset_new"]

# ---- 收集"会被说出来"的文本: 访客提问 + 数字人回答/白话; 跳过每行重复的 system ----
spoken, alltext = [], []
book_field = collections.Counter()
for d in DATADIRS:
    for fp in glob.glob(d + "/**/*.jsonl", recursive=True):
        for line in open(fp, encoding="utf-8", errors="ignore"):
            line = line.strip()
            if not line: continue
            try: o = json.loads(line)
            except: continue
            if not isinstance(o, dict): continue
            if o.get("book"): book_field[o["book"]] += 1
            for k in ("instruction", "input", "output", "vernacular"):
                v = o.get(k)
                if isinstance(v, str): spoken.append(v)
            # 全文(含 original 文言)只用来抽《》书名
            for v in o.values():
                if isinstance(v, str): alltext.append(v)

spoken_text = "\n".join(spoken)
all_text = "\n".join(alltext)
print(f"语料: 口语文本 {len(spoken)} 段 / {len(spoken_text)} 字; 全文 {len(all_text)} 字", flush=True)

# ---- 1) 《》著作名 (可靠, 无需NER) ----
books = collections.Counter(re.findall(r"《([^》\n]{1,15})》", all_text))

# ---- 2) jieba 词性标注: 人名nr / 地名ns / 机构nt / 其他专名nz ----
STOP = set("我你他她它们的了是在有和与也就都很")
cand = collections.Counter()
tagmap = {}
for w, flag in pseg.cut(spoken_text):
    if flag in ("nr", "ns", "nt", "nz") and len(w) >= 2 and w not in STOP:
        cand[w] += 1
        tagmap[w] = flag

def show(title, counter, topn, minc):
    print(f"\n===== {title} (freq>={minc}, top{topn}) =====", flush=True)
    items = [(w, c) for w, c in counter.most_common() if c >= minc][:topn]
    for w, c in items:
        t = tagmap.get(w, "")
        print(f"  {c:5}  {w}  {t}", flush=True)
    return [w for w, _ in items]

b_book_field = show("著作 (古今对照 book 字段)", book_field, 40, 1)
b_books = show("《》著作名 (全文抽取)", books, 40, 3)
b_nr = show("人名 nr", collections.Counter({w:c for w,c in cand.items() if tagmap[w]=="nr"}), 60, 3)
b_ns = show("地名 ns", collections.Counter({w:c for w,c in cand.items() if tagmap[w]=="ns"}), 40, 3)
b_nz = show("其他专名 nz", collections.Counter({w:c for w,c in cand.items() if tagmap[w]=="nz"}), 40, 3)

print(f"\n候选合计: book字段{len(b_book_field)} 《》{len(b_books)} 人名{len(b_nr)} 地名{len(b_ns)} 专名{len(b_nz)}", flush=True)
