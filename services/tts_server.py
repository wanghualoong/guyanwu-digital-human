import sys; sys.path.append('third_party/Matcha-TTS')
import io, numpy as np, soundfile as sf, torch
from fastapi import FastAPI, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel
from cosyvoice.cli.cosyvoice import AutoModel

MODEL_DIR='/opt/guyanwu/voice_test/models/Fun-CosyVoice3-0.5B-2512'
REF_WAV='/opt/guyanwu/voice_test/guyanwu_ref12s.wav'
REF_TEXT='一字不可改多一笔则冗余少一笔则乏力日知录终卷校定关乎世道人心'
PROMPT='You are a helpful assistant.<|endofprompt|>'+REF_TEXT

print('loading CosyVoice3...', flush=True)
cv=AutoModel(model_dir=MODEL_DIR, fp16=False)
SR=cv.sample_rate
cv.add_zero_shot_spk(PROMPT, REF_WAV, 'guyanwu')   # 预注册克隆音色, 之后免每次现算说话人特征
print('loaded + spk registered, sr=',SR, flush=True)

app=FastAPI()
class Req(BaseModel):
    text:str
    speed:float=1.0

@app.get('/health')
def health(): return {'status':'ok','model':'CosyVoice3-guyanwu','sr':SR}

@app.post('/tts')
def tts(r:Req):
    return _synth(r.text, r.speed)

def _synth(text, speed=1.0):
    text='，'+(text or '')          # 前导逗号: 让CosyVoice句首不稳定落在停顿上, 保住首字
    segs=[]
    for j in cv.inference_zero_shot(text, '', '', zero_shot_spk_id='guyanwu', stream=False, speed=speed):
        segs.append(j['tts_speech'])
    sp=torch.cat(segs,dim=1) if segs else torch.zeros(1,1)
    buf=io.BytesIO(); sf.write(buf, sp.squeeze(0).numpy(), SR, format='WAV', subtype='PCM_16')
    return Response(content=buf.getvalue(), media_type='audio/wav')

# ---- OpenAI 兼容(供 RagFlow/Dify) ----
@app.get('/v1/models')
def v1_models():
    return {"object":"list","data":[{"id":"guyanwu-tts","object":"model","owned_by":"local","created":0}]}

class SpeechReq(BaseModel):
    model:str="guyanwu-tts"
    input:str
    voice:str="guyanwu"
    response_format:str="wav"
    speed:float=1.0

@app.post('/v1/audio/speech')
def v1_speech(r:SpeechReq):
    return _synth(r.input, r.speed)

# ---- LiveTalking 流式(CosyVoice runtime 协议): 流式 int16/24k 裸PCM, 用克隆音色 ----
@app.api_route('/inference_zero_shot', methods=['GET','POST'])
async def inference_zero_shot(request: Request):
    text=None
    try:
        form=await request.form(); text=form.get('tts_text')
    except Exception: pass
    if not text: text=request.query_params.get('tts_text')
    text=(text or '').strip()
    def gen():
        if not text: return
        # 内部用非流式合成(CosyVoice3流式句首会出垃圾, 非流式干净) + 前导逗号保首字, 再切块吐出
        segs=[]
        for j in cv.inference_zero_shot('，'+text, '', '', zero_shot_spk_id='guyanwu', stream=False):
            segs.append(j['tts_speech'])
        if not segs: return
        sp=torch.cat(segs,dim=1).squeeze(0)   # 逗号前缀已吸收句首杂音, 不再裁剪(裁剪会切进首字)
        pcm=(sp.clamp(-1,1).numpy()*32767).astype('int16').tobytes()
        CH=9600                              # ~200ms/块, 与 LiveTalking iter_content 对齐
        for i in range(0,len(pcm),CH):
            yield pcm[i:i+CH]
    return StreamingResponse(gen(), media_type='application/octet-stream')

if __name__=='__main__':
    import uvicorn
    uvicorn.run(app, host='0.0.0.0', port=9881)
