#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""顾炎武数字人 · CosyVoice3 声音克隆合成
用法(在 cosyvoice 环境):
  cd /opt/guyanwu/voice_test/CosyVoice
  CUDA_VISIBLE_DEVICES=7 PYTHONPATH=$PWD:$PWD/third_party/Matcha-TTS \
    /root/miniconda3/envs/cosyvoice/bin/python /opt/guyanwu/voice_test/synth_guyanwu.py "要合成的文本"
参考音色: guyanwu_ref12s.wav (从 guyanwu.mp3 裁取的12s)；参考文本见 REF_TEXT。
首次可 add_zero_shot_spk 保存说话人，之后复用更快(此脚本每次现算，简单可靠)。
"""
import sys; sys.path.append('third_party/Matcha-TTS')
import torch, torchaudio as ta
from cosyvoice.cli.cosyvoice import AutoModel

MODEL_DIR = '/opt/guyanwu/voice_test/models/Fun-CosyVoice3-0.5B-2512'
REF_WAV   = '/opt/guyanwu/voice_test/guyanwu_ref12s.wav'
REF_TEXT  = '一字不可改多一笔则冗余少一笔则乏力日知录终卷校定关乎世道人心'
PROMPT    = 'You are a helpful assistant.<|endofprompt|>' + REF_TEXT

def synth(text, out='/opt/guyanwu/guyanwu_L20_package/guyanwu_tts.wav'):
    cv = AutoModel(model_dir=MODEL_DIR, fp16=False)
    for j in cv.inference_zero_shot(text, PROMPT, REF_WAV, stream=False):
        sp = j['tts_speech']
        sp = sp[:, int(0.1*cv.sample_rate):]   # 裁掉首0.1s起音杂音
        ta.save(out, sp, cv.sample_rate)
        print('SAVED', out, '%.1fs' % (sp.shape[1]/cv.sample_rate)); break

if __name__ == '__main__':
    txt = sys.argv[1] if len(sys.argv) > 1 else '老夫顾炎武，天下兴亡，匹夫有责。'
    out = sys.argv[2] if len(sys.argv) > 2 else '/opt/guyanwu/guyanwu_L20_package/guyanwu_tts.wav'
    synth(txt, out)
