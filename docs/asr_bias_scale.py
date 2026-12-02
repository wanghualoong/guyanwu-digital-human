# -*- coding: utf-8 -*-
"""扩表验证: ~35 词热词表, 同时测 领域术语句 + 普通句, 看规模是否仍零副作用"""
import os, sys, re, tempfile, requests
os.environ["CUDA_VISIBLE_DEVICES"]="6"
sys.path.insert(0,"/opt/guyanwu/voice_test/FireRedASR2S")
sys.path.insert(0,"/opt/guyanwu/voice_test/FireRedASR2S/fireredasr2s")
import torch
from fireredasr2.asr import FireRedAsr2, FireRedAsr2Config
from fireredasr2.tokenizer.llm_tokenizer import DEFAULT_SPEECH_TOKEN

MODEL_DIR="/opt/guyanwu/voice_test/models/FireRedASR2-LLM"
GSV="http://127.0.0.1:9884/tts"; REF="/opt/guyanwu/voice_test/guyanwu_ref_20260728.wav"
RTX="余自少读书有所得辄记之其有不合时复改定或古人先我而有者"

# ~35 词精编表
HOTWORDS=("顾炎武、亭林先生、黄宗羲、王夫之、方以智、傅山、归庄、李颙、"
          "日知录、天下郡国利病书、音学五书、亭林诗文集、金石文字记、肇域志、"
          "经世致用、行己有耻、博学于文、天下兴亡、匹夫有责、空谈心性、朴学、实学、"
          "明道救世、寓封建于郡县之中、保国保天下、明末清初、昆山、江左")
BIAS=f"，音频内容可能涉及以下人名与专有名词：{HOTWORDS}。"
print(f"热词数≈{HOTWORDS.count('、')+1}, prompt后缀长度={len(BIAS)}字\n",flush=True)

DOMAIN=["讲讲日知录","什么是经世致用","您为什么反对空谈心性","很多人说您是清代朴学的开山鼻祖",
        "如何理解行己有耻","博学于文是什么意思","您和黄宗羲什么关系","顾炎武先生您好",
        "您怎么看王夫之和方以智","天下郡国利病书讲的是什么"]
GENERAL=["你好请问现在几点了","今天天气怎么样","我想喝杯咖啡","请帮我推荐一部电影","明天要下雨吗",
         "这附近有地铁站吗","我叫张伟很高兴认识你","这道菜太辣了","周末我们去爬山吧","帮我订一张明天的火车票"]

def norm(s): return re.sub(r"[^一-鿿]","",s or "")
def build(tok,suf=""):
    c=f"{DEFAULT_SPEECH_TOKEN}请转写音频为文字{suf}"
    T=("{% for message in messages %}{{'<|im_start|>' + message['role'] + '\n' + message['content']}}"
       "{% if loop.last %}{{''}}{% else %}{{ '<|im_end|>\n' }}{% endif %}{% endfor %}")
    ids=tok.apply_chat_template([{"role":"user","content":c},{"role":"assistant","content":""}],
        tokenize=True,chat_template=T,add_generation_prompt=False,max_length=512,truncation=True,return_dict=False)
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

def run(title,cases):
    print(f"===== {title} =====",flush=True); chg=0
    for i,s in enumerate(cases,1):
        p=tempfile.NamedTemporaryFile(suffix=".wav",delete=False); p.write(synth(s)); p.close()
        base=tr(m,p.name,""); bias=tr(m,p.name,BIAS); os.unlink(p.name)
        d = norm(base)!=norm(bias)
        if d: chg+=1
        print(f"{i:2} 送:{s}\n   基线:{base}\n   偏置:{bias}{'  <== 变化' if d else ''}\n",flush=True)
    return chg

run("领域术语句",DOMAIN)
gchg=run("普通句(副作用检查)",GENERAL)
print(f"★ 普通句被偏置改变 = {gchg}/10 (越低越安全)",flush=True)
