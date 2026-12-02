# -*- coding: utf-8 -*-
"""回归检查: 热词 prompt 对【不含领域术语】的普通句子有无副作用"""
import os, sys, re, tempfile, requests
os.environ["CUDA_VISIBLE_DEVICES"] = "6"
sys.path.insert(0, "/opt/guyanwu/voice_test/FireRedASR2S")
sys.path.insert(0, "/opt/guyanwu/voice_test/FireRedASR2S/fireredasr2s")
import torch
from fireredasr2.asr import FireRedAsr2, FireRedAsr2Config
from fireredasr2.tokenizer.llm_tokenizer import DEFAULT_SPEECH_TOKEN

MODEL_DIR="/opt/guyanwu/voice_test/models/FireRedASR2-LLM"
GSV="http://127.0.0.1:9884/tts"; REF="/opt/guyanwu/voice_test/guyanwu_ref_20260728.wav"
RTX="余自少读书有所得辄记之其有不合时复改定或古人先我而有者"
HOTWORDS="顾炎武、日知录、经世致用、空谈心性、朴学、行己有耻、天下兴亡、匹夫有责、博学于文、黄宗羲、明末清初、天下郡国利病书"
BIAS=f"，音频内容可能涉及以下人名与专有名词：{HOTWORDS}。"

# 普通句 (无任何领域术语), 检查偏置是否把它们带偏
CASES=["你好请问现在几点了","今天天气怎么样","我想喝杯咖啡","这本书多少钱","请帮我推荐一部电影",
       "明天要下雨吗","这附近有地铁站吗","我叫张伟很高兴认识你","这道菜太辣了","周末我们去爬山吧"]

def norm(s): return re.sub(r"[^一-鿿]","",s or "")
def build(tok,suf=""):
    c=f"{DEFAULT_SPEECH_TOKEN}请转写音频为文字{suf}"
    T=("{% for message in messages %}{{'<|im_start|>' + message['role'] + '\n' + message['content']}}"
       "{% if loop.last %}{{''}}{% else %}{{ '<|im_end|>\n' }}{% endif %}{% endfor %}")
    ids=tok.apply_chat_template([{"role":"user","content":c},{"role":"assistant","content":""}],
        tokenize=True,chat_template=T,add_generation_prompt=False,max_length=256,truncation=True,return_dict=False)
    ii=torch.tensor([ids],dtype=torch.int); return ii.long(), ii.ne(tok.pad_token_id)
@torch.no_grad()
def tr(m,p,suf=""):
    f,l,d,_,_=m.feat_extractor([p],["u"])
    if f is None: return ""
    f,l=f.cuda(),l.cuda(); f=f.bfloat16() if torch.cuda.is_bf16_supported() else f.half()
    ii,am=build(m.tokenizer,suf); ii,am=ii.cuda(),am.cuda()
    g=m.model.transcribe(f,l,ii,am,m.config.beam_size,m.config.decode_max_len,m.config.decode_min_len,
        m.config.repetition_penalty,m.config.llm_length_penalty,m.config.temperature)
    t=m.tokenizer.batch_decode(g,skip_special_tokens=True); return (t[0] if t else "").lower()
def synth(t):
    r=requests.post(GSV,json={"text":t,"text_lang":"zh","ref_audio_path":REF,"prompt_text":RTX,
        "prompt_lang":"zh","media_type":"wav","streaming_mode":False,"speed_factor":1.2},timeout=120)
    r.raise_for_status(); return r.content

cfg=FireRedAsr2Config(1,1,3,1,0,1.0,0.0,1.0,0,0,3.0,1.0,1.0,"",0.0)
m=FireRedAsr2.from_pretrained("llm",MODEL_DIR,cfg)
print("回归检查: 普通句 基线 vs 热词偏置\n",flush=True)
b_ok=x_ok=0
for i,s in enumerate(CASES,1):
    p=tempfile.NamedTemporaryFile(suffix=".wav",delete=False); p.write(synth(s)); p.close()
    base=tr(m,p.name,""); bias=tr(m,p.name,BIAS); os.unlink(p.name)
    bo=norm(base)==norm(s); xo=norm(bias)==norm(s); b_ok+=bo; x_ok+=xo
    flag="" if norm(base)==norm(bias) else "  <== 偏置改变了输出!"
    print(f"{i:2} 送:{s}\n   基线{'○' if bo else '×'}:{base}\n   偏置{'○' if xo else '×'}:{bias}{flag}\n",flush=True)
n=len(CASES)
print(f"普通句 基线 {b_ok}/{n} | 偏置 {x_ok}/{n}  (相等=无副作用)",flush=True)
