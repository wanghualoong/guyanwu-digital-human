# -*- coding: utf-8 -*-
"""
FireRedASR2-LLM 热词(prompt biasing)探索实验
- 独占 GPU6, 不碰 GPU7 上正在跑的生产 STT
- 同一模型副本, 只改 LLM 的 user prompt: 基线 "请转写音频为文字"
  vs 偏置 "...，可能涉及以下专有名词: <热词表>"
- 测试音频: 用 GSV 合成 50-test 里出错的领域术语句
- 纯读取/对比, 不修改任何服务、不写任何配置
"""
import os, sys, time, re, io, wave, requests, tempfile, subprocess

os.environ["CUDA_VISIBLE_DEVICES"] = "6"        # 避开生产 STT 的 GPU7
sys.path.insert(0, "/opt/guyanwu/voice_test/FireRedASR2S")
sys.path.insert(0, "/opt/guyanwu/voice_test/FireRedASR2S/fireredasr2s")

import torch
from fireredasr2.asr import FireRedAsr2, FireRedAsr2Config
from fireredasr2.tokenizer.llm_tokenizer import LlmTokenizerWrapper, DEFAULT_SPEECH_TOKEN

MODEL_DIR = "/opt/guyanwu/voice_test/models/FireRedASR2-LLM"
GSV = "http://127.0.0.1:9884/tts"
REF = "/opt/guyanwu/voice_test/guyanwu_ref_20260728.wav"
RTX = "余自少读书有所得辄记之其有不合时复改定或古人先我而有者"

# ---- 领域热词表 (顾炎武语料核心术语) ----
HOTWORDS = "顾炎武、日知录、经世致用、空谈心性、朴学、行己有耻、天下兴亡、匹夫有责、博学于文、黄宗羲、明末清初、天下郡国利病书"
BIAS_SUFFIX = f"，音频内容可能涉及以下人名与专有名词：{HOTWORDS}。"

# ---- 测试句 (含 50-test 出错的术语) + 期望文本 ----
CASES = [
    "讲讲日知录",
    "什么是经世致用",
    "您为什么反对空谈心性",
    "很多人说您是清代朴学的开山鼻祖您自己认同这个评价吗",
    "天下兴亡匹夫有责什么意思",
    "如何理解行己有耻",
    "博学于文是什么意思",
    "您和黄宗羲什么关系",
    "顾炎武先生您好",
    "您编写天下郡国利病书想达到什么目的",
]

def norm(s):
    return re.sub(r"[^一-鿿]", "", s or "")

# ---------- 自定义 preprocess: 允许注入 prompt 后缀 ----------
def build_input_ids(tokenizer, batch, prompt_suffix=""):
    content = f"{DEFAULT_SPEECH_TOKEN}请转写音频为文字{prompt_suffix}"
    TEMPLATE = ("{% for message in messages %}{{'<|im_start|>' + message['role'] + '\n' + message['content']}}"
                "{% if loop.last %}{{''}}{% else %}{{ '<|im_end|>\n' }}{% endif %}{% endfor %}")
    texts = []
    for _ in range(batch):
        msg = [{"role": "user", "content": content}, {"role": "assistant", "content": ""}]
        texts.append(tokenizer.apply_chat_template(
            msg, tokenize=True, chat_template=TEMPLATE,
            add_generation_prompt=False, max_length=256, truncation=True, return_dict=False))
    maxlen = max(len(t) for t in texts)
    # padding_side == right
    texts = [list(t) + [tokenizer.pad_token_id]*(maxlen-len(t)) for t in texts]
    input_ids = torch.tensor(texts, dtype=torch.int)
    attention_mask = input_ids.ne(tokenizer.pad_token_id)
    return input_ids.long(), attention_mask

# ---------- 一次转写(可带 prompt 后缀) ----------
@torch.no_grad()
def transcribe(model, wav_path, prompt_suffix=""):
    feats, lengths, durs, wavpaths, uttids = model.feat_extractor([wav_path], ["u"])
    if feats is None:
        return ""
    if model.config.use_gpu:
        feats, lengths = feats.cuda(), lengths.cuda()
        if model.config.use_half:
            feats = feats.bfloat16() if torch.cuda.is_bf16_supported() else feats.half()
    input_ids, attn = build_input_ids(model.tokenizer, feats.size(0), prompt_suffix)
    if model.config.use_gpu:
        input_ids, attn = input_ids.cuda(), attn.cuda()
    gen = model.model.transcribe(
        feats, lengths, input_ids, attn,
        model.config.beam_size, model.config.decode_max_len, model.config.decode_min_len,
        model.config.repetition_penalty, model.config.llm_length_penalty, model.config.temperature)
    txt = model.tokenizer.batch_decode(gen, skip_special_tokens=True)
    return (txt[0] if txt else "").lower()

def synth(text):
    r = requests.post(GSV, json={"text": text, "text_lang": "zh", "ref_audio_path": REF,
        "prompt_text": RTX, "prompt_lang": "zh", "media_type": "wav",
        "streaming_mode": False, "speed_factor": 1.2}, timeout=120)
    r.raise_for_status()
    return r.content

def to_16k(raw):
    # GSV 出 32k, feat_extractor 需路径; 直接写临时 wav, extractor 内部会重采样
    f = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
    f.write(raw); f.close()
    return f.name

def main():
    print("加载 FireRedASR2-LLM 到 GPU6 (副本, 不影响生产)...", flush=True)
    cfg = FireRedAsr2Config(1, 1, 3, 1, 0, 1.0, 0.0, 1.0, 0, 0, 3.0, 1.0, 1.0, "", 0.0)
    model = FireRedAsr2.from_pretrained("llm", MODEL_DIR, cfg)
    print("模型就绪。开始对比 (基线 vs 热词偏置)\n", flush=True)
    print(f"热词表: {HOTWORDS}\n", flush=True)

    base_ok = bias_ok = 0
    for i, sent in enumerate(CASES, 1):
        try:
            wav = synth(sent)
            p = to_16k(wav)
            base = transcribe(model, p, "")
            bias = transcribe(model, p, BIAS_SUFFIX)
            os.unlink(p)
        except Exception as e:
            print(f"{i:2} ERROR {e}", flush=True); continue
        b_ok = norm(base) == norm(sent)
        x_ok = norm(bias) == norm(sent)
        base_ok += b_ok; bias_ok += x_ok
        flag = "" if b_ok == x_ok else ("  <== 偏置修复!" if x_ok else "  <== 偏置变差!")
        print(f"{i:2} 送: {sent}", flush=True)
        print(f"   基线{'○' if b_ok else '×'}: {base}", flush=True)
        print(f"   偏置{'○' if x_ok else '×'}: {bias}{flag}\n", flush=True)

    n = len(CASES)
    print("================ 汇总 ================", flush=True)
    print(f"基线   完全一致: {base_ok}/{n} = {base_ok/n*100:.0f}%", flush=True)
    print(f"热词偏置 完全一致: {bias_ok}/{n} = {bias_ok/n*100:.0f}%", flush=True)

if __name__ == "__main__":
    main()
