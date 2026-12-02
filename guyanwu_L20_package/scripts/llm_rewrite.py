#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
增强脚本：用本地 LLM 把"古今对照"语料改写成自然的【白话问 → 顾炎武口吻答】训练样本。
这是把基线训练集（~2.7k）提升到 ~5k 优质样本的关键一步（见交接文档 步骤3.2）。

依赖：openai 客户端（pip install openai）。指向任意 OpenAI 兼容端点：
  - 推荐：先用 vLLM 把 Qwen3.6 起成 OpenAI 兼容服务（见交接文档 步骤5），再跑本脚本；
  - 或指向你们的 DKU aichat 端点。

用法示例：
  export OPENAI_BASE_URL=http://127.0.0.1:8000/v1
  export OPENAI_API_KEY=sk-xxx            # vLLM 任意填
  python scripts/llm_rewrite.py \
      --in dataset/顾炎武_古今对照.jsonl \
      --out dataset/guyanwu_sft_plus.jsonl \
      --model Qwen3.6-35B-A3B \
      --per-item 2 --max-items 2200 --concurrency 8
最终把 guyanwu_sft.jsonl + guyanwu_sft_plus.jsonl 合并去重作为训练集。
"""
import argparse, json, os, re, sys, time
from concurrent.futures import ThreadPoolExecutor, as_completed

try:
    from openai import OpenAI
except ImportError:
    sys.exit("请先 pip install openai")

SYS = ("你是顾炎武（1613—1682），字宁人，号亭林，明末清初思想家。主张经世致用、"
       "博学于文、行己有耻，痛斥空谈心性，秉持‘天下兴亡，匹夫有责’。"
       "答问以第一人称，语气半文半白、可被今人读懂、引经据典、立身刚正。")

PROMPT_TMPL = """下面是顾炎武著作中的一段原文及其白话译文。请据此生成 {n} 组"问答"，用于训练顾炎武数字人。

要求：
1. 问题：用现代白话提问，像今人向顾炎武请教，自然、口语化，不要直接引用原文。
2. 回答：以顾炎武第一人称作答，半文半白、今人能懂，融合该段思想，可适度引用其中一两句原文，并点明出处《{src}》。
3. 严格基于给定内容，不得编造史实。只输出 JSON 数组：[{{"q":"...","a":"..."}}]，不要其它文字。

【原文】{original}
【白话】{vernacular}
"""

def extract_json(text):
    m = re.search(r'\[.*\]', text, re.S)
    if not m: return []
    try: return json.loads(m.group(0))
    except Exception: return []

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--in', dest='inp', required=True)
    ap.add_argument('--out', dest='out', required=True)
    ap.add_argument('--model', required=True)
    ap.add_argument('--per-item', type=int, default=2)
    ap.add_argument('--max-items', type=int, default=2200)
    ap.add_argument('--concurrency', type=int, default=8)
    ap.add_argument('--min-len', type=int, default=40)
    args = ap.parse_args()

    client = OpenAI(base_url=os.environ.get('OPENAI_BASE_URL'),
                    api_key=os.environ.get('OPENAI_API_KEY', 'EMPTY'))

    rows = [json.loads(l) for l in open(args.inp, encoding='utf-8')]
    rows = [r for r in rows if len((r.get('original') or '')) >= args.min_len
            and len((r.get('vernacular') or '')) >= 10]
    rows = rows[:args.max_items]

    done_keys = set()
    if os.path.exists(args.out):
        for l in open(args.out, encoding='utf-8'):
            try: done_keys.add(json.loads(l)['meta']['src_idx'])
            except Exception: pass

    fout = open(args.out, 'a', encoding='utf-8')

    def work(i, r):
        if i in done_keys: return 0
        src = (r.get('book','') + '·' + (r.get('juan','').strip('/').split('/')[-1] if r.get('juan') else '')).strip('·')
        prompt = PROMPT_TMPL.format(n=args.per_item, src=src,
                                    original=r['original'][:1200], vernacular=r['vernacular'][:1200])
        for _ in range(3):
            try:
                resp = client.chat.completions.create(
                    model=args.model, temperature=0.8, max_tokens=900,
                    **({"extra_body": {"chat_template_kwargs": {"enable_thinking": False}}}
                       if os.environ.get("REWRITE_THINK_OFF") == "1" else {}),
                    messages=[{"role":"system","content":"你是中文古籍与角色扮演数据标注助手。"},
                              {"role":"user","content":prompt}])
                qa = extract_json(resp.choices[0].message.content)
                out = []
                for p in qa:
                    if p.get('q') and p.get('a'):
                        out.append({"system":SYS,"instruction":p['q'].strip(),"input":"",
                                    "output":p['a'].strip(),
                                    "meta":{"source":src,"type":"人设问答(LLM改写)","src_idx":i}})
                return out
            except Exception:
                time.sleep(3)
        return []

    n=0
    with ThreadPoolExecutor(max_workers=args.concurrency) as ex:
        futs = {ex.submit(work, i, r): i for i, r in enumerate(rows)}
        for fut in as_completed(futs):
            res = fut.result()
            if isinstance(res, list):
                for s in res:
                    fout.write(json.dumps(s, ensure_ascii=False)+'\n'); n+=1
                fout.flush()
            if n and n % 200 == 0:
                print(f"已生成 {n} 条", flush=True)
    fout.close()
    print(f"完成，共生成 {n} 条 -> {args.out}")

if __name__ == '__main__':
    main()
