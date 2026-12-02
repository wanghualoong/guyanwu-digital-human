# Gu Yanwu Digital Human · Restore Guide

**English** | [中文](RESTORE.md)

Archived 2026-10-26 from a server with 8× NVIDIA L20 (46 GB), AlmaLinux 9.8, Docker 28.4, NVIDIA driver 580.159.04 / CUDA 13. This guide lists the model weights **not** included in this repository and how to bring the whole system back up on one machine.

## 0. Not included (obtain separately)

| Component | Size | Source / how to restore |
|---|---|---|
| Merged LLM `guyanwu-qwen36-v2` | 66 GB | **Re-merge base + the LoRA in this repo** (§2) |
| Base `Qwen3.6-35B-A3B` | ~66 GB | HuggingFace / ModelScope |
| STT `FireRedASR2-LLM` | 18 GB | HuggingFace `FireRedTeam/FireRedASR2-LLM` |
| Turn detection `TEN_Turn_Detection` | 15 GB | HuggingFace `TEN-framework/TEN_Turn_Detection` (Qwen2.5-7B, Apache-2.0) |
| Punctuation `FireRedPunc` | 1.3 GB | HuggingFace `xukaituo/FireRedPunc` |
| GPT-SoVITS v4 pretrained | — | Official GPT-SoVITS release: `s2Gv4.pth` + `s1v3.ckpt` |
| GPT-SoVITS code | 5.3 GB | `git clone` the official repo, then use `configs/tts_infer.yaml` from this repo |
| Qdrant data | 526 MB | **Rebuilt from the datasets** (§5) |
| Xinference auxiliary models | — | HuggingFace: `Qwen3-Embedding-8B`, `Qwen3-Reranker-8B`, `bge-*`, `whisper-large-v3`, `FishSpeech-1.5`, `Qwen3-VL-Embedding-8B` |

## 1. Reference GPU layout (original host)

- GPU0,1: `qwen3.6` (Xinference, TP=2, thinking on) — neutral relay / classifier model
- GPU2,3: `guyanwu` (merged persona model, TP=2, thinking off)
- GPU4: Qwen3-Embedding-8B / bge-large-zh / whisper-large-v3 / TEN turn detection (:9895)
- GPU5: bge-reranker-v2-m3 / Qwen3-Reranker-8B / FishSpeech-1.5
- GPU6: Qwen3-VL-Embedding-8B / bge-large-en
- GPU7: STT FireRedASR2 (17.9 GB) + TTS GPT-SoVITS (3.4 GB)

## 2. Merge the LLM (base + LoRA → guyanwu-qwen36-v2)

`lora_adapter/` is a LLaMA-Factory LoRA (r16/α32, bf16) trained on `guyanwu_L20_package/dataset_new/` (4,601 examples).

```bash
llamafactory-cli export \
  --model_name_or_path ~/.cache/huggingface/Qwen3.6-35B-A3B \
  --adapter_name_or_path <this-repo>/lora_adapter \
  --template qwen --finetuning_type lora \
  --export_dir ~/.cache/huggingface/guyanwu-qwen36-v2 \
  --export_size 5 --export_legacy_format false
```

Training hyper-parameters and known issues: `guyanwu_L20_package/02_微调结果与已知问题.md`.

## 3. Serve two LLMs with Xinference (:9998)

Always pass an explicit local `model_path` (otherwise Xinference tries to download):

- `qwen3.6` (base): `model_path=<Qwen3.6-35B-A3B>`, GPU0,1, TP=2, `enable_thinking=true`
- `guyanwu`: `model_name=qwen3.6`, `model_uid=guyanwu`, `model_path=<guyanwu-qwen36-v2>`, GPU2,3, TP=2, **no** `--enable-thinking`

If Xinference authentication is enabled, create an API key and pass it to the gateway as `XINF_KEY`.

## 4. Local services (systemd)

Copy `configs/systemd/*.service` to `/etc/systemd/system/`, adjust paths, `daemon-reload`, enable and start:

- **guyanwu-stt** (:9882): FireRedASR2, code `services/stt_server.py`; `STT_HOTWORDS` env for domain hotword biasing (quote values containing spaces).
- **guyanwu-gptsovits** (:9884): `api_v2.py -c GPT_SoVITS/configs/tts_infer.yaml` (v4 weights in the `custom` section).
- **guyanwu-turndetect** (:9895): code `services/ten_turn_serve.py`, `TEN_MODEL=<TEN_Turn_Detection>`.
- On SELinux hosts, conda Pythons under `/root` need `SELinuxContext=unconfined_u:unconfined_r:unconfined_t:s0` or systemd fails with 203/EXEC.

Deprecated (not restored): `guyanwu-livetalking`, `guyanwu-idxtts`, `guyanwu-tts` (CosyVoice era).

## 5. Qdrant + RAG gateway

```bash
docker run -d --name guyanwu-qdrant --restart unless-stopped \
  --network guyanwu-net -p 6333:6333 \
  -v /opt/guyanwu/qdrant_storage:/qdrant/storage qdrant/qdrant:latest
```

Rebuild the knowledge base with `services/index_corpus_v2.py` (embeddings via Xinference `/v1/embeddings`, needs `XINF_KEY`). Sources: `guyanwu_L20_package/dataset_new/RAG/` + `dataset_new/RL/顾炎武数字人训练QA_合并版.md`. About 580 s / 8,173 points. The DKU sub-collection (`dku`) is re-crawled with `services/crawl_dku.py`.

Gateway (image built from `gateway/Dockerfile`):

```bash
cd gateway && docker build -t guyanwu-gateway:latest .
docker run -d --name guyanwu-gateway --restart unless-stopped \
  --network guyanwu-net -p 9890:9890 \
  -v /opt/guyanwu/gateway/logs:/app/logs \
  -e QDRANT_URL=http://guyanwu-qdrant:6333 \
  -e XINF_URL=http://<SERVER_IP>:9998/v1 -e XINF_KEY=<XINFERENCE_API_KEY> \
  -e BOCHA_KEY=<BOCHA_API_KEY> \
  -e STT_URL=http://<SERVER_IP>:9882 -e GSV_URL=http://<SERVER_IP>:9884 \
  -e TURN_URL=http://<SERVER_IP>:9895 -e PUBLIC_BASE=http://<SERVER_IP>:9890 \
  -e RERANK_MIN=0.30 \
  guyanwu-gateway:latest
```

`app.py` is copied into the image (not mounted): rebuild and recreate after code changes. Mount `logs/` or Q&A logs are lost with the container. **No API keys are hard-coded**; `XINF_KEY` and `BOCHA_KEY` must be supplied via environment.

## 6. Unreal Engine avatar + microphone client

- UE lip-sync uses Oculus Lipsync (OVR) locally; UE only connects to the gateway `/ue_ws` for subtitles and audio.
- The Windows microphone client (GuyanwuMic) is in `ue_integration/mic_client/` (also published as a separate repository) and is built by GitHub Actions on `windows-latest`. Protocol: `guyanwu_L20_package/07_UE对接技术文档.md`, `08_麦克风采集程序.md`.

## 7. Regression tests (run after any gateway change)

```bash
docker cp gateway/route_test_200.py guyanwu-gateway:/tmp/
docker exec -e PYTHONPATH=/app guyanwu-gateway python /tmp/route_test_200.py | tail -20
```

Expected: every group 0 false positives / 0 false negatives / 0 errors. Also `recall_test.py` (retrieval recall, host), `answer_test.py` (end-to-end answers against a live gateway), `test_dcorrect.py` (ASR phonetic correction unit tests).

> Note on the routing benchmark: the 200-question set in `route_test_200.py` was also used to calibrate the semantic-router margin (`route_calib.py`), so it is a development set, not a held-out test set.
