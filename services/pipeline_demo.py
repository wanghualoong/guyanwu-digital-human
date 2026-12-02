import os
import re, requests
from openai import OpenAI
KEY=os.environ.get("XINF_KEY", "")
XINF="http://127.0.0.1:9998/v1"
STT="http://127.0.0.1:9882/asr"; TTS="http://127.0.0.1:9881/tts"
SYS=("你是顾炎武（1613—1682），字宁人，号亭林，明末清初思想家。主张经世致用、博学于文、行己有耻，"
     "痛斥空谈心性，秉持'天下兴亡，匹夫有责'。答问以第一人称，半文半白、今人能懂、引经据典。"
     "你在与人口头对话：回答简短(2~4句)、不分点、不用任何markdown或符号。")
QUESTION="先生您好，请问什么是经世致用？为什么您那么反对空谈？"

# 0) 造用户问题语音(FishSpeech, 区别于顾炎武音色)
print("[0] 合成用户问题语音(FishSpeech)...")
import json
r=requests.post(f"{XINF}/audio/speech", headers={"Authorization":f"Bearer {KEY}"},
    json={"model":"FishSpeech-1.5","input":QUESTION,"response_format":"wav"}, timeout=60)
open("/opt/guyanwu/voice_test/q.wav","wb").write(r.content); print("   q.wav",len(r.content),"bytes")

# 1) STT
print("[1] STT(FireRedASR2)...")
t=requests.post(STT, files={"file":open("/opt/guyanwu/voice_test/q.wav","rb")}, timeout=60).json()["text"]
print("   听到:",t)

# 2) LLM 大脑
print("[2] guyanwu 大脑...")
cli=OpenAI(base_url=XINF, api_key=KEY)
a=cli.chat.completions.create(model="guyanwu",temperature=0.7,max_tokens=256,
    messages=[{"role":"system","content":SYS},{"role":"user","content":t}],
    extra_body={"chat_template_kwargs":{"enable_thinking":False}}).choices[0].message.content
a=re.sub(r'[*#`_~]+','',a).strip()   # 去markdown
print("   回答:",a)

# 3) TTS 克隆音色
print("[3] TTS(CosyVoice3 克隆音色)...")
w=requests.post(TTS, json={"text":a}, timeout=120).content
open("/opt/guyanwu/guyanwu_L20_package/pipeline_answer.wav","wb").write(w)
print("   已存 pipeline_answer.wav",len(w),"bytes")
print("PIPELINE DONE")
