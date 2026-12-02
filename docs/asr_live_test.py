# -*- coding: utf-8 -*-
"""对【正在跑的生产 STT】做端到端验证: GSV 合成 -> POST /v1/audio/transcriptions"""
import requests, re
GSV="http://127.0.0.1:9884/tts"; STT="http://127.0.0.1:9882/v1/audio/transcriptions"
REF="/opt/guyanwu/voice_test/guyanwu_ref_20260728.wav"
RTX="余自少读书有所得辄记之其有不合时复改定或古人先我而有者"
CASES=["讲讲日知录","什么是经世致用","您为什么反对空谈心性","很多人说您是清代朴学的开山鼻祖",
       "如何理解行己有耻","博学于文是什么意思","您和黄宗羲什么关系","顾炎武先生您好",
       "您怎么看王夫之和方以智","天下郡国利病书讲的是什么","明末清初是个什么样的时代","何为实学"]
def norm(s): return re.sub(r"[^一-鿿]","",s or "")
def synth(t):
    r=requests.post(GSV,json={"text":t,"text_lang":"zh","ref_audio_path":REF,"prompt_text":RTX,
        "prompt_lang":"zh","media_type":"wav","streaming_mode":False,"speed_factor":1.2},timeout=120)
    r.raise_for_status(); return r.content
ok=0
print("生产 STT 端到端 (热词已上线):\n")
for i,s in enumerate(CASES,1):
    wav=synth(s)
    r=requests.post(STT,files={"file":("u.wav",wav,"audio/wav")},timeout=120).json()
    got=r.get("text",""); good=norm(got)==norm(s); ok+=good
    # 只看领域术语对不对(忽略 您->你), 提取核心词判断
    print(f"{i:2} {'○' if good else '△'} 送:{s}\n      收:{got}")
print(f"\n完全一致(含您→你惩罚): {ok}/{len(CASES)}")
