"""
TEN Turn Detection 独立推理服务(顾炎武数字人用)。
- 模型: TEN-framework/TEN_Turn_Detection (Qwen2.5-7B 微调, 中英断句/意图)
- 输入一句(ASR 文本), 输出三态之一: finished / unfinished / wait
    finished  : 说完整了, 期待回答
    unfinished: 半句, 用户还会继续说
    wait      : 明确让 AI 别说/停(如"闭嘴""等一下")
- 只读加载本地权重, 不联网; 独占一张空闲卡(由 CUDA_VISIBLE_DEVICES 指定, 默认避开 STT 的 7 号)。
- 与现有 STT/TTS/LLM/网关完全解耦, 挂了也不影响它们(网关侧 fail-open)。
"""
import os, torch
from fastapi import FastAPI
from pydantic import BaseModel
from transformers import AutoTokenizer, AutoModelForCausalLM

MODEL_ID = os.environ.get("TEN_MODEL", "/opt/guyanwu/voice_test/models/TEN_Turn_Detection")
PORT     = int(os.environ.get("TEN_PORT", "9895"))
MAXTOK   = int(os.environ.get("TEN_MAXTOK", "4"))   # 标签是短词, 生成几个 token 足够
LABELS   = ("unfinished", "finished", "wait")       # 先判 unfinished(它含 "finished" 子串)

print(f"[TEN] loading {MODEL_ID} ...", flush=True)
tok = AutoTokenizer.from_pretrained(MODEL_ID, trust_remote_code=True)
model = AutoModelForCausalLM.from_pretrained(
    MODEL_ID, trust_remote_code=True, torch_dtype=torch.bfloat16
).cuda().eval()
print("[TEN] model loaded on", next(model.parameters()).device, flush=True)


def classify(text: str) -> str:
    msgs = [{"role": "system", "content": ""}, {"role": "user", "content": text}]
    ids = tok.apply_chat_template(msgs, add_generation_prompt=True, return_tensors="pt").cuda()
    attn = torch.ones_like(ids)   # pad==eos, 必须显式传 mask 才可靠
    with torch.no_grad():
        out = model.generate(ids, attention_mask=attn, max_new_tokens=MAXTOK,
                             do_sample=False, temperature=None, top_p=None, top_k=None,
                             pad_token_id=tok.eos_token_id)
    resp = tok.decode(out[0][ids.shape[-1]:], skip_special_tokens=True).strip().lower()
    for lab in LABELS:
        if lab in resp:
            return lab
    return "finished"   # 解析不出 → 兜底当说完, 绝不卡住对话


app = FastAPI()


class Req(BaseModel):
    text: str


@app.get("/health")
def health():
    return {"status": "ok", "model": os.path.basename(MODEL_ID.rstrip("/")),
            "device": str(next(model.parameters()).device)}


@app.post("/turn")
def turn(r: Req):
    t = (r.text or "").strip()
    if not t:
        return {"state": "finished", "text": t}
    try:
        return {"state": classify(t), "text": t}
    except Exception as e:
        return {"state": "finished", "text": t, "error": str(e)[:200]}


if __name__ == "__main__":
    import uvicorn
    # 启动即预热一次, 避免首个真实请求慢
    try:
        print("[TEN] warmup:", classify("你好"), flush=True)
    except Exception as e:
        print("[TEN] warmup failed:", e, flush=True)
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="warning")
