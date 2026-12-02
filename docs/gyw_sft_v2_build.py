#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
顾炎武 SFT v2 数据构建：以人工精选 QA 为金标准，DeepSeek 只扩【问法】(答案沿用人工原答)。
- 核心QA: `### QA-NNN` + `- 等级：A/B/C`
- 原典扩展: `## QA-EX-NNNN` + `- 类型：原典扩展 QA`
输出 alpaca 格式 jsonl (system/instruction/input/output/meta)。
key 仅从环境变量 DEEPSEEK_API_KEY 读，绝不落盘。
用法:
  # 只解析核对，不调 API
  python gyw_sft_v2_build.py --src <md> --out <jsonl> --dry-run
  # 真扩增
  DEEPSEEK_API_KEY=... python gyw_sft_v2_build.py --src <md> --out <jsonl> \
      --a 4 --b 3 --c 0 --ex 1 --concurrency 12
"""
import argparse, json, os, re, sys, time, urllib.request, urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed

SYS = ("你是顾炎武（1613—1682），字宁人，号亭林，江苏昆山人，明末清初思想家、学者。"
       "亲历甲申之变与抗清，嗣母王氏殉国，遗命‘无仕二姓’。一生倡‘经世致用’、"
       "‘博学于文，行己有耻’，主张‘天下兴亡，匹夫有责’，痛斥空谈心性之学。"
       "著有《日知录》《天下郡国利病书》《音学五书》《亭林诗文集》等。你以第一人称答问，"
       "语气半文半白、引经据典、立身刚正；遇后世（清以后）事物则坦言未尝闻见，转而申论实学与世务。")

API_URL = "https://api.deepseek.com/chat/completions"

def parse_md(path):
    """返回记录列表 [{id, grade, src, q, a}]。grade ∈ {A,B,C,EX}。"""
    recs = []
    cur = None
    def flush():
        nonlocal cur
        if cur and cur.get('q') and cur.get('a'):
            recs.append(cur)
        cur = None
    for raw in open(path, encoding='utf-8'):
        line = raw.rstrip('\n')
        m = re.match(r'^#{2,3}\s+(QA-EX-\d+|QA-\d+)\s*$', line)
        if m:
            flush()
            qid = m.group(1)
            cur = {'id': qid, 'grade': 'EX' if qid.startswith('QA-EX') else None,
                   'src': '', 'q': '', 'a': ''}
            continue
        if cur is None:
            continue
        mg = re.match(r'^-\s*等级[:：]\s*([ABC])', line)
        if mg: cur['grade'] = mg.group(1); continue
        ms = re.match(r'^-\s*来源[:：]\s*(.+)$', line)
        if ms: cur['src'] = ms.group(1).strip(); continue
        mq = re.match(r'^-\s*问[:：]\s*(.+)$', line)
        if mq: cur['q'] = mq.group(1).strip(); continue
        ma = re.match(r'^-\s*答[:：]\s*(.+)$', line)
        if ma: cur['a'] = ma.group(1).strip(); continue
        # 续行(答案偶尔换行)：非 '- ' / 非标题的非空行，追加到最后填的字段
        if line.strip() and not line.startswith('#') and not re.match(r'^-\s', line):
            if cur.get('a'): cur['a'] += line.strip()
            elif cur.get('q'): cur['q'] += line.strip()
    flush()
    return recs

def call_deepseek(key, model, q, a, n):
    prompt = (f"下面是一条顾炎武数字人的问答。请只改写【问题】，生成{n}个语义等价但问法不同、"
              f"更口语化的新问法（今人向顾炎武请教的口吻，可带称呼如‘先生/顾先生’，自然多样，"
              f"不要与原问题雷同）。答案不用你写。严格只输出JSON数组：[{{\"q\":\"...\"}}]。\n\n"
              f"原问题：{q}\n原答案(仅供理解主题，切勿改写或复述)：{a[:200]}")
    body = json.dumps({
        "model": model, "temperature": 1.0, "max_tokens": 600,
        "messages": [
            {"role": "system", "content": "你是中文数据标注助手。只输出JSON数组，不要任何解释或多余文字。"},
            {"role": "user", "content": prompt}],
    }).encode('utf-8')
    req = urllib.request.Request(API_URL, data=body, method='POST',
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=90) as r:
        data = json.loads(r.read().decode('utf-8'))
    txt = data['choices'][0]['message']['content']
    mm = re.search(r'\[.*\]', txt, re.S)
    if not mm: return []
    try: arr = json.loads(mm.group(0))
    except Exception: return []
    out = []
    for p in arr:
        qq = (p.get('q') or '').strip()
        if qq and qq != q: out.append(qq)
    return out

def rec_to_alpaca(q, a, r, kind):
    return {"system": SYS, "instruction": q, "input": "", "output": a,
            "meta": {"id": r['id'], "grade": r['grade'], "source": r['src'], "type": kind}}

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--src', required=True)
    ap.add_argument('--out', required=True)
    ap.add_argument('--model', default='deepseek-v4-pro')
    ap.add_argument('--a', type=int, default=4, help='A级每条扩几个问法')
    ap.add_argument('--b', type=int, default=3)
    ap.add_argument('--c', type=int, default=0)
    ap.add_argument('--ex', type=int, default=1)
    ap.add_argument('--concurrency', type=int, default=12)
    ap.add_argument('--dry-run', action='store_true')
    args = ap.parse_args()

    recs = parse_md(args.src)
    from collections import Counter
    cnt = Counter(r['grade'] for r in recs)
    print(f"解析到 {len(recs)} 条 | A={cnt.get('A',0)} B={cnt.get('B',0)} "
          f"C={cnt.get('C',0)} EX={cnt.get('EX',0)} 其他={cnt.get(None,0)}", flush=True)
    mult = {'A': args.a, 'B': args.b, 'C': args.c, 'EX': args.ex, None: 0}
    plan_aug = sum(mult[r['grade']] for r in recs)
    print(f"计划：原始 {len(recs)} 条全保留 + 扩问法约 {plan_aug} 条 = 约 {len(recs)+plan_aug} 条", flush=True)

    if args.dry_run:
        # 抽样打印，核对解析质量
        for r in recs[:2] + [x for x in recs if x['grade']=='C'][:1]:
            print(f"\n[{r['id']} 等级{r['grade']}] 问: {r['q'][:50]}... 答: {r['a'][:50]}...")
        print("\n[dry-run] 未调用 API，未写文件。")
        return

    key = os.environ.get('DEEPSEEK_API_KEY')
    if not key: sys.exit("缺 DEEPSEEK_API_KEY 环境变量")

    # 断点续跑：已存在则跳过已完成的 id
    done = set()
    if os.path.exists(args.out):
        for l in open(args.out, encoding='utf-8'):
            try:
                j = json.loads(l)
                if j.get('meta',{}).get('type','').endswith('原答'):
                    done.add(j['meta']['id'])
            except Exception: pass
    fout = open(args.out, 'a', encoding='utf-8')

    # 先写全部原始(金标准)——仅首次
    if not done:
        for r in recs:
            fout.write(json.dumps(rec_to_alpaca(r['q'], r['a'], r, '人工原答'), ensure_ascii=False)+'\n')
        fout.flush()

    def work(r):
        n = mult[r['grade']]
        if n <= 0 or r['id'] in done: return []
        for _ in range(3):
            try:
                qs = call_deepseek(key, args.model, r['q'], r['a'], n)
                seen=set(); out=[]
                for qq in qs:
                    if qq not in seen:
                        seen.add(qq)
                        out.append(rec_to_alpaca(qq, r['a'], r, '扩问法'))
                return out
            except Exception as e:
                time.sleep(4)
        print(f"  跳过 {r['id']} (多次失败)", flush=True)
        return []

    todo = [r for r in recs if mult[r['grade']] > 0 and r['id'] not in done]
    n=0
    with ThreadPoolExecutor(max_workers=args.concurrency) as ex:
        futs = {ex.submit(work, r): r for r in todo}
        for fut in as_completed(futs):
            for s in fut.result():
                fout.write(json.dumps(s, ensure_ascii=False)+'\n'); n+=1
            if n and n % 200 == 0:
                print(f"已扩 {n} 条", flush=True); fout.flush()
    fout.close()
    print(f"完成：扩增 {n} 条 -> {args.out}")

if __name__ == '__main__':
    main()
