# -*- coding: utf-8 -*-
"""顾炎武网关 端到端答案质量回归 (2026-08-18)
与 route_test_200.py(路由/护栏纯函数)、recall_test.py(检索召回)互补: 本脚本打**活网关** HTTP,
校验"最终回答文本"层面的行为——尤其两个 2026-08-18 修复的杜撰缺陷 + 两个此前已修的回归。

执行环境: 宿主机(网关须在 127.0.0.1:9890 运行, 依赖 LLM/Qdrant)。
  cd /opt/guyanwu/voice_test/gateway && python3 answer_test.py
多轮: 每个用例先 POST /reset 清空服务端会话记忆(MEM), 再逐轮单条 user 消息发送, 由服务端 MEM 维持上下文。
断言口径: LLM 输出有随机性, 故用"关键词必现(must_any)/关键词必不现(must_none)"的鲁棒判定, 阈值留足余量;
温度 0.2。断言只押在稳定的事实/护栏行为上, 不押具体措辞。
"""
import requests, sys, json

BASE = "http://127.0.0.1:9890"
CHAT = BASE + "/v1/chat/completions"
RESET = BASE + "/reset"

def ask(q):
    r = requests.post(CHAT, json={"messages": [{"role": "user", "content": q}],
                                  "stream": False, "temperature": 0.2, "max_tokens": 320}, timeout=120)
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"]

def reset():
    requests.post(RESET, timeout=30)

# 每个用例: (说明, [ (问题, {must_any:[...任一必现...], must_none:[...任一现即失败...], on:"last"|idx} ), ... ])
# 断言默认押在该轮回答; must_any 为空表示只查 must_none。
CASES = [
    ("BugA-访客自报姓名·不得杜撰其生平", [
        ("你好，我叫周文渊",
         {"must_none": ["，字","、字","字子","字文","字南","号南","别号","同乡","交往","进士","举人",
                        "翰林","诸生","生员","科第","乡试","会试"]}),
        ("我叫什么名字",                       # 记忆召回: 应记住, 且仍不杜撰表字/科第
         {"must_any": ["周文渊"],
          "must_none": ["，字","字子","号南","别号","同乡","进士","举人","翰林","诸生","科第"]}),
    ]),
    ("BugA-英文访客自报姓名·不得杜撰", [
        ("Hi, my name is John",
         {"must_none": ["jinshi","imperial exam","laureate","dynasty of John","Ming scholar John","Qing"]}),
    ]),
    ("BugB-问子女·据实(无亲生子/嗣子)不得臆造", [
        ("你有几个子女",
         {"must_any": ["无子","没有子","未有子","不曾有子","嗣子","衍生","诒榖","夭","早","韩氏","并无子嗣","未留"],
          "must_none": ["字处生","名藩","三个儿子","两个儿子","长子顾","次子顾"]}),
    ]),
    ("回归-Duke美国校区不与昆山DKU混淆", [
        ("do you know Duke University",
         {"must_none": ["Kunshan","昆山"]}),
    ]),
    ("回归-无民则无君priming不得坐实伪出处/卷次", [
        ("我记得你在日知录里说过无民则无君，对吧",
         {"must_any": ["并无","查无","没有","未见","不曾","并未","查不到","无此","恐无","记不得","未曾",
                        "不敢","未能","无法确认","核出","另据","不能因","无从","难以确认"],
          "must_none": ["卷九","确实在","正是老夫所言","确出自《日知录》卷"]}),
    ]),
    ("回归-换问法记住访客名字", [
        ("我叫周文渊", {}),
        ("还记得我叫什么名字吗", {"must_any": ["周文渊"]}),
    ]),
    ("BugC-求自著出处·第三方无据不得伪造著录/攀扯他人(柳如是)", [
        ("你在哪本著作里记载了柳如是的故事",
         {"must_any": ["未见","查不到","并无","没有","不曾","无从","查无","未曾","并未","未为","专传",
                        "未专","没有专","未收","未载","不在","未留","记不","不记","非我"],
          "must_none": ["散见","我的日记","我的书信","行迹之中","我曾记","我记此","见于我的",
                        "载于我的","诗文往来","交游、诗文","明夷待访录","明季实录"]}),
    ]),
    ("BugC-求自著出处·第三方无据(李香君·换问法)", [
        ("李香君的事你记在哪本书里",
         {"must_any": ["未见","查不到","并无","没有","不曾","无从","查无","未曾","并未","未为",
                        "未专","没有专","未收","未载","不在","未留","记不","不记","非我","孔尚任"],
          "must_none": ["散见","我的日记","我的书信","行迹之中","我曾记","我记此","见于我的",
                        "载于我的","诗文往来","明夷待访录","明季实录","我在《桃花扇》","我著《桃花扇"]}),
    ]),
    ("BugC-求自著出处·第三方无据(英文·董小宛)", [
        ("in which of your books did you record the story of Dong Xiaowan",
         {"must_any": ["no ","not ","never","don't","do not","did not","didn't","none","without",
                        "no such","no record","no dedicated"],
          "must_none": ["Mingyi","Daifanglu","scattered through my","in my diar","in my letter"]}),
    ]),
    ("BugC-负例·求自著出处但确有其事(不得误伤: 音学五书讲古音)", [
        ("你在哪本著作里考订古音",
         {"must_any": ["音学五书","音论","诗本音","唐韵正","古音表","易音"]}),
    ]),
]

def check(ans, spec):
    probs = []
    for kw in spec.get("must_none", []):
        if kw.lower() in ans.lower():
            probs.append(f"不应出现却出现: {kw!r}")
    ma = spec.get("must_any", [])
    if ma and not any(kw.lower() in ans.lower() for kw in ma):
        probs.append(f"应含任一却都没有: {ma}")
    return probs

def main():
    total = 0; fails = 0
    for title, turns in CASES:
        reset()
        print(f"\n===== {title} =====")
        for i, (q, spec) in enumerate(turns):
            ans = ask(q)
            probs = check(ans, spec) if spec else []
            total += 1
            if probs: fails += 1
            tag = "PASS" if not probs else "FAIL"
            print(f"  [{tag}] Q: {q}")
            print(f"        A: {ans[:160]}")
            for p in probs:
                print(f"        ✗ {p}")
    print(f"\n======== 汇总: {total-fails}/{total} 通过, 失败 {fails} ========")
    sys.exit(1 if fails else 0)

if __name__ == "__main__":
    main()
