# 顾炎武数字人 · 语音(STT/TTS)选型与部署评测（04）

> 2026-06-16。在 GPU7 上独立部署并实测了"最好版"的开源中文 STT/TTS：**FireRedASR2-LLM** 与 **CosyVoice 3**，与现有 whisper-large-v3 / FishSpeech-1.5 对比。
>
> ⚠️ **最终结论(2026-06-17 更新)**：TTS 经 CosyVoice3(句首随机吞字)→IndexTTS2(不吞但慢)→**最终选定 GPT-SoVITS**(快 RTF~0.25 + 句首干净 + 克隆好 + 中文强)。STT 语音输入用 **FireRedASR2**。**当前数字人实际部署、端点、运维以 `06_数字人系统总览与运维.md` 为准**(本文为选型评测历史)。

## 一、结论速览
- **STT 建议换 FireRedASR2-LLM**：开源中文 SOTA，**直接输出简体**（whisper 输出繁体需转换）、速度快（RTF 0.19~0.33）。
- **TTS 建议换 CosyVoice 3**：最新 SOTA，吐字清晰自然，**支持拼音纠音**（治古文多音字），支持零样本声音克隆。
- 现有 whisper/FishSpeech 能用，但中文与古文场景上述两者更优。

## 二、为什么没走 Xinference
- 这台 Xinference(v2.10) 自带：CosyVoice 最高到 **CosyVoice2**、ASR 有 whisper/paraformer/sensevoice/qwen3-asr/fun-asr，**均无 CosyVoice3、无 FireRedASR**。
- 故二者只能**独立部署**（官方仓库 + ModelScope 权重）。GitHub 被墙，用 DKU 代理 `<HTTP_PROXY>` 克隆（代理放行 GitHub，但**对 PyPI 403**，故 pip 用清华镜像直连、不带代理）。

## 三、部署位置与运行方式（GPU7）
工作区 `/opt/guyanwu/voice_test/`：
- **FireRedASR2-LLM**（STT，Encoder-Adapter-Qwen2-7B，~8B）
  - 代码 `FireRedASR2S/`（注意 v2 在 FireRedASR2S 仓库，非 FireRedASR）；权重 `models/FireRedASR2-LLM/`
  - conda env `firered`（torch2.1+cu118，**需 setuptools<81**，kaldiio 依赖 pkg_resources）
  - 跑：`CUDA_VISIBLE_DEVICES=7 PYTHONPATH=FireRedASR2S:FireRedASR2S/fireredasr2s python fireredasr2s/fireredasr2/speech2text.py --asr_type llm --model_dir models/FireRedASR2-LLM --wav_path <16k_PCM16.wav> --output out.txt`
  - 输入须 16k 单声道 PCM16（float wav 会报 bytes_per_sample 错）。
- **CosyVoice 3**（TTS，Fun-CosyVoice3-0.5B-2512）
  - 代码 `CosyVoice/`（含 third_party/Matcha-TTS）；权重 `models/Fun-CosyVoice3-0.5B-2512/`
  - conda env `cosyvoice`（torch2.3.1+cu121；**openai-whisper 需 --no-build-isolation + setuptools<81**；用 wetext 做文本前端，无需 pynini）
  - 关键：CosyVoice3 输入须含 `<|endofprompt|>`，zero-shot 调用：
    `cv.inference_zero_shot(text, 'You are a helpful assistant.<|endofprompt|>'+prompt_text, ref_wav, stream=False)`
  - 拼音纠音语法：字后加 `[声母][韵母+调]`，如 `给[j][ǐ]`（注：`恶[w][ù]` 我首测写法致重读，**语法待细调**，参 cosyvoice/tokenizer/tokenizer.py)。

## 四、实测对比（同一句古文回环转写）
原句：天下兴亡，匹夫有责。老夫顾炎武，所恶于空谈心性者，为其无益于经世也。
- FishSpeech→whisper：繁体，专名/经世同音错。
- CosyVoice3普通→FireRedASR2：简体，仅"顾炎武/经世"同音差，**转写最干净**（吐字清晰）。
样音文件（可 scp 试听）：`/opt/guyanwu/guyanwu_L20_package/`：`tts_sample.wav`(FishSpeech) / `cosyvoice3_plain.wav` / `cosyvoice3_pinyin.wav`。

## 五、后续待办（产品化）
- [x] 两者各包**常驻 HTTP 服务**（GPU7，模型常驻不重载）：
  - **TTS** `http://<host>:9881/tts`  POST `{"text":"..."}` → wav(24k)；`/health`。脚本 `voice_test/tts_server.py`(cosyvoice env)，已内置顾炎武克隆音色。
  - **STT** `http://<host>:9882/asr`  POST 表单 `file=@audio.wav` → `{"text":"..."}`；`/health`。脚本 `voice_test/stt_server.py`(firered env, fp16~15G)。自动转 16k PCM16。
  - 启动(各自 env + CUDA_VISIBLE_DEVICES=7 + PYTHONPATH)，现以 nohup 运行；生产建议改 systemd/docker 常驻。
- [x] **端到端闭环已验证**：`voice_test/pipeline_demo.py`：问题语音→STT→guyanwu(9998,带人设system+enable_thinking=false+去markdown)→TTS克隆音色→`pipeline_answer.wav`。实测 STT 全对、回答引《日知录》出处、克隆音色输出。
- [x] CosyVoice3 顾炎武声音克隆（见上一条/synth_guyanwu.py）。
- [ ] 细调拼音纠音语法 + 古文多音字词典（恶wù/为wéi…）。
- [ ] STT 加热词（顾炎武、经世致用…）降专名误识。
- [ ] 接 Dify/RagFlow 的 RAG（让回答带检索原文出处），再把三段接入实时编排(A2F/UE)。

## 六、当前 GPU7 常驻服务一览
| 服务 | 端口 | 进程/env | 显存 |
|---|---|---|---|
| TTS CosyVoice3(克隆) | 9881 | cosyvoice env | ~5G |
| STT FireRedASR2-LLM(fp16) | 9882 | firered env | ~15G |
> GPU0,1=生产qwen3.6；GPU2,3=guyanwu大脑；GPU4/5/6=原生产embedding/rerank/whisper/FishSpeech。

## 七、systemd 开机自启（已配置）
两服务已做成 **systemd 服务、enabled 开机自启、Restart=always**，单元文件：
- `/etc/systemd/system/guyanwu-tts.service`、`/etc/systemd/system/guyanwu-stt.service`
- 运维：`systemctl {status|restart|stop} guyanwu-tts guyanwu-stt`；日志 `journalctl -u guyanwu-tts -f`。
- **SELinux 坑**：本机 SELinux=Enforcing，systemd 默认上下文无法执行 /root 下 conda python（`status=203/EXEC Permission denied`）。已解决：
  1. 单元加 `SELinuxContext=unconfined_u:unconfined_r:unconfined_t:s0`；
  2. 装自定义策略模块放行 `init_t` 执行该 python 并 entrypoint 到 unconfined_t：模块 `guyanwu_voice`（源 `voice_test/guyanwu_voice.te`，`semodule -i guyanwu_voice.pp` 已安装，持久生效）。
- 验证：Enforcing 下两服务 active、健康、TTS→STT 回环正常。

> 注：Xinference 里的 `guyanwu`/`qwen3.6` 等 LLM 是通过 Xinference API launch 的，**不随 Xinference 容器自动恢复**——宿主/容器重启后需重新 launch（用 admin token，见 02 文档）。如需它们也开机自启，可另写一个"等 Xinference 起来后调用 launch API"的 systemd oneshot。
