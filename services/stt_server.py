import io, tempfile, os, subprocess
import numpy as np, soundfile as sf, torch, torchaudio
import imageio_ffmpeg
from fastapi import FastAPI, UploadFile, File, Form
from pydantic import BaseModel
from fireredasr2.asr import FireRedAsr2, FireRedAsr2Config
from fireredasr2.tokenizer.llm_tokenizer import DEFAULT_SPEECH_TOKEN
FFMPEG=imageio_ffmpeg.get_ffmpeg_exe()

MODEL_DIR='/opt/guyanwu/voice_test/models/FireRedASR2-LLM'
cfg=FireRedAsr2Config(1,1,3,1,0,1.0,0.0,1.0,0,0,3.0,1.0,1.0,'',0.0)  # use_gpu,half,beam=3...
print('loading FireRedASR2-LLM...', flush=True)
model=FireRedAsr2.from_pretrained('llm', MODEL_DIR, cfg)
print('loaded', flush=True)

# ---- 领域热词偏置(可选, 由 env STT_HOTWORDS 控制) ----
# 空 -> 走原生 model.transcribe, 行为与未改动前 100% 一致(向后兼容)
# 非空 -> 把热词拼进 LLM 的 user prompt 做 contextual biasing, 只改提示不改权重, 零额外显存
_HOTWORDS=os.environ.get('STT_HOTWORDS','').strip()
_BIAS_SUFFIX=(f'，音频内容可能涉及以下人名与专有名词：{_HOTWORDS}。' if _HOTWORDS else '')
print(f'STT_HOTWORDS: {_HOTWORDS!r} (biasing {"ON" if _BIAS_SUFFIX else "OFF"})', flush=True)

def _build_prompt_ids(batch):
    content=f'{DEFAULT_SPEECH_TOKEN}请转写音频为文字{_BIAS_SUFFIX}'
    T=("{% for message in messages %}{{'<|im_start|>' + message['role'] + '\n' + message['content']}}"
       "{% if loop.last %}{{''}}{% else %}{{ '<|im_end|>\n' }}{% endif %}{% endfor %}")
    tok=model.tokenizer
    rows=[tok.apply_chat_template(
            [{'role':'user','content':content},{'role':'assistant','content':''}],
            tokenize=True, chat_template=T, add_generation_prompt=False,
            max_length=512, truncation=True, return_dict=False) for _ in range(batch)]
    m=max(len(r) for r in rows)
    rows=[list(r)+[tok.pad_token_id]*(m-len(r)) for r in rows]  # padding_side=right
    ii=torch.tensor(rows,dtype=torch.int)
    return ii.long(), ii.ne(tok.pad_token_id)

@torch.no_grad()
def _transcribe_biased(path):
    feats,lengths,durs,_,_=model.feat_extractor([path],['utt'])
    if feats is None: return ''
    if model.config.use_gpu:
        feats,lengths=feats.cuda(),lengths.cuda()
        if model.config.use_half:
            feats=feats.bfloat16() if torch.cuda.is_bf16_supported() else feats.half()
    ii,am=_build_prompt_ids(feats.size(0))
    if model.config.use_gpu: ii,am=ii.cuda(),am.cuda()
    gen=model.model.transcribe(feats,lengths,ii,am,
        model.config.beam_size,model.config.decode_max_len,model.config.decode_min_len,
        model.config.repetition_penalty,model.config.llm_length_penalty,model.config.temperature)
    out=model.tokenizer.batch_decode(gen,skip_special_tokens=True)
    return (out[0] if out else '').lower()

# ---- FireRedPunc: 给 ASR 文本补标点(仅供字幕展示, 不影响识别/RAG/断句) ----
# 加载失败不影响 STT: /punc 直接回传原文(passthrough)。
_PUNC=None
try:
    from fireredpunc.punc import FireRedPunc, FireRedPuncConfig
    _PUNC_DIR=os.environ.get('PUNC_MODEL_DIR','/opt/guyanwu/voice_test/models/FireRedPunc')
    print('loading FireRedPunc...', flush=True)
    _PUNC=FireRedPunc.from_pretrained(_PUNC_DIR, FireRedPuncConfig(1, -1))  # use_gpu, sentence_max_length
    _PUNC.process(['预热一下'])  # warmup
    print('FireRedPunc loaded', flush=True)
except Exception as e:
    print(f'FireRedPunc load FAILED ({e!r}); /punc will passthrough', flush=True)

app=FastAPI()

def to_16k_pcm16(raw, name):
    # 写入临时文件, 用 ffmpeg 解码任意格式(wav/mp3/m4a/webm/ogg...)→16k单声道PCM16
    fd_in,inp=tempfile.mkstemp(suffix='_'+os.path.basename(name)); os.write(fd_in,raw); os.close(fd_in)
    fd,path=tempfile.mkstemp(suffix='.wav'); os.close(fd)
    try:
        subprocess.run([FFMPEG,'-y','-i',inp,'-ac','1','-ar','16000','-f','wav','-acodec','pcm_s16le',path],
                       capture_output=True, timeout=60, check=True)
    except Exception:
        # 兜底: torchaudio/soundfile
        try:
            w,sr=torchaudio.load(io.BytesIO(raw))
        except Exception:
            y,sr=sf.read(io.BytesIO(raw)); w=torch.tensor(y.T if getattr(y,'ndim',1)>1 else y).unsqueeze(0).float()
        if w.dim()==1: w=w.unsqueeze(0)
        if w.shape[0]>1: w=w.mean(0,keepdim=True)
        if sr!=16000: w=torchaudio.functional.resample(w,sr,16000)
        sf.write(path, w.squeeze(0).numpy(), 16000, subtype='PCM_16')
    finally:
        os.remove(inp)
    return path

@app.get('/health')
def health(): return {'status':'ok','model':'FireRedASR2-LLM','punc':_PUNC is not None}

class PuncReq(BaseModel):
    text: str = ''

@app.post('/punc')
def punc(req: PuncReq):
    """给一段文本补标点(中英), 仅供字幕。加载失败或异常一律回传原文(fail-open)。"""
    t=(req.text or '').strip()
    if not t or _PUNC is None:
        return {'text': t, 'punc': False}
    try:
        r=_PUNC.process([t])
        return {'text': r[0]['punc_text'], 'punc': True}
    except Exception as e:
        return {'text': t, 'punc': False, 'error': str(e)[:200]}

@app.post('/asr')
async def asr(file: UploadFile = File(...)):
    raw=await file.read()
    return {'text': _transcribe(raw, file.filename or 'audio')}

def _transcribe(raw, name):
    path=to_16k_pcm16(raw, name)
    try:
        if _BIAS_SUFFIX:                      # 热词偏置开启
            return _transcribe_biased(path)
        res=model.transcribe(['utt'], [path]) # 原生路径(热词关时完全等价于改动前)
        return res[0].get('text','') if res else ''
    finally:
        os.remove(path)

# ---- OpenAI 兼容(供 RagFlow/Dify) ----
@app.get('/v1/models')
def v1_models():
    return {"object":"list","data":[{"id":"firered-asr","object":"model","owned_by":"local","created":0}]}

@app.post('/v1/audio/transcriptions')
async def v1_transcriptions(file: UploadFile = File(...), model: str = Form('firered-asr')):
    raw=await file.read()
    return {'text': _transcribe(raw, file.filename or 'audio')}

if __name__=='__main__':
    import uvicorn; uvicorn.run(app, host='0.0.0.0', port=9882)
