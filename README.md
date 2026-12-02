# Gu Yanwu Digital Human · 顾炎武数字人

**English** | [中文](#中文)

An interactive, bilingual (Chinese/English) spoken-dialogue digital human of the early-Qing scholar **Gu Yanwu (顾炎武, 1613–1682)**. A visitor speaks aloud; a photorealistic Unreal Engine avatar answers in a re-created Gu Yanwu voice. Answers are grounded in a human-verified corpus of his writings through retrieval-augmented generation (RAG), with a fine-tuned persona model, live web search for present-day questions, and a layered guardrail stack.

> This repository is the code, configuration, documentation and data of a system that ran in production on an 8×L20 GPU server. It does **not** contain the large model weights (base LLM, ASR, TTS, turn detection); see [`RESTORE.md`](RESTORE.md) / [`RESTORE.en.md`](RESTORE.en.md) for where each one comes from. The only weight included is the fine-tuned LoRA adapter.

## Architecture

```
Mic client (Windows, Silero VAD) ──► Gateway (FastAPI, :9890) ──► UE avatar (/ue_ws)
                                        │
            ┌──────────────┬────────────┼───────────────┬──────────────┐
         ASR (FireRedASR2)  Turn detection  Router       RAG (Qdrant +   TTS (GPT-SoVITS v4,
                            (TEN, Qwen2.5)  keyword →    Qwen3-Embedding  48 kHz clone)
                                            embedding →  + Qwen3-Reranker)
                                            LLM fallback      │
                                               │         Persona LLM (Qwen3.6-35B-A3B + LoRA)
                                          Web search (Bocha) / DKU hybrid route
```

Full design write-ups: [`docs/guyanwu_architecture.md`](docs/guyanwu_architecture.md) (English, detailed), [`docs/guyanwu_summary.md`](docs/guyanwu_summary.md) (bilingual summary), [`docs/guyanwu_architecture_academic.md`](docs/guyanwu_architecture_academic.md).

## Repository layout

| Path | Contents |
|---|---|
| `gateway/` | Gateway source (`app.py`), `Dockerfile`, regression suites (`route_test_200.py`, `recall_test.py`, `answer_test.py`, `test_dcorrect.py`), routing-threshold calibration (`route_calib.py`) |
| `services/` | STT server, TEN turn-detection server, RAG indexers (`index_corpus_v2.py`), DKU crawler, TTS helpers |
| `ue_integration/mic_client/` | Windows microphone client (C#/.NET 8); also published separately as GuyanwuMic |
| `configs/` | systemd units and the GPT-SoVITS inference config |
| `ref_audio/` | Chinese/English reference clips for the cloned voice |
| `lora_adapter/` | Fine-tuned LoRA adapter (r16/α32, bf16) for Qwen3.6-35B-A3B |
| `guyanwu_L20_package/` | Handover docs 00–08 (Chinese), SFT/RAG datasets, public-domain source texts, training configs and scripts |
| `docs/` | Architecture docs, ASR/turn-detection test scripts, audio samples |

## Configuration and secrets

No API keys are stored in this repository. The gateway and indexers read them from the environment:

| Variable | Purpose |
|---|---|
| `XINF_URL`, `XINF_KEY` | Xinference OpenAI-compatible endpoint and API key (LLM / embedding / rerank) |
| `BOCHA_KEY` | Bocha web-search API key (search branch) |
| `QDRANT_URL` | Qdrant vector DB |
| `STT_URL`, `GSV_URL`, `TURN_URL`, `PUBLIC_BASE` | ASR, TTS, turn detection, and the externally reachable gateway URL (defaults point to `127.0.0.1`) |

## Data and licensing

- **Code and documentation**: [Apache License 2.0](LICENSE).
- **Source texts** (`guyanwu_L20_package/sources/`): Gu Yanwu's original classical-Chinese works from 殆知阁 (daizhige) and Kanripo, in the public domain.
- **LoRA adapter**: a derivative of Qwen3.6-35B-A3B; use it under the base model's license as well.
- **Removed before publication**: real visitor conversation logs, and paid modern-Chinese translations from a membership site (the scripts `build_dataset.py` / `llm_rewrite.py` / `services/index_corpus.py` referenced those files and will need your own translation data to run).
- **Voice**: the reference clips are synthesized/cloned voices for this project. Do not use them to impersonate real people.

## Quick start

See [`RESTORE.en.md`](RESTORE.en.md): download weights → merge base + LoRA → serve LLM/embedding/rerank via Xinference → start ASR/TTS/turn detection → rebuild the Qdrant index → build and run the gateway container → run the regression suites.

---

<a id="中文"></a>
# 中文

[English](#gu-yanwu-digital-human--顾炎武数字人) | **中文**

早清学者**顾炎武（1613–1682）**的交互式中英双语语音对话数字人。访客开口提问，Unreal Engine 照片级虚拟形象以复刻的顾炎武嗓音作答。回答通过检索增强生成（RAG）以人工核验的顾炎武著作语料为依据，并结合微调人设模型、面向当代问题的联网搜索，以及多层确定性护栏。

> 本仓库是一套曾在 8×L20 GPU 服务器上实际运行系统的代码、配置、文档与数据。**不含大模型权重**（基座 LLM、ASR、TTS、断句模型），各自的获取方式见 [`RESTORE.md`](RESTORE.md)。唯一包含的权重是微调 LoRA 适配器。

## 架构

麦克风客户端（Windows，Silero VAD）→ 网关（FastAPI，:9890）→ UE 数字人（`/ue_ws`）。网关内部串联：ASR（FireRedASR2）、断句（TEN Turn Detection）、三级路由（关键词 → embedding 语义路由 → LLM 兜底）、RAG（Qdrant + Qwen3-Embedding-8B + Qwen3-Reranker-8B）、人设 LLM（Qwen3.6-35B-A3B + LoRA）、联网搜索（博查）/ 昆山杜克大学混合路由、TTS（GPT-SoVITS v4，48kHz 克隆音色）。

详细设计：[`docs/guyanwu_architecture.md`](docs/guyanwu_architecture.md)（英文）、[`docs/guyanwu_summary.md`](docs/guyanwu_summary.md)（中英摘要）、`guyanwu_L20_package/05_自建向量检索与RAG网关.md`（中文，最详尽）。

## 目录结构

| 路径 | 内容 |
|---|---|
| `gateway/` | 网关源码 `app.py`、`Dockerfile`、回归测试（`route_test_200.py`、`recall_test.py`、`answer_test.py`、`test_dcorrect.py`）、路由阈值标定 `route_calib.py` |
| `services/` | STT 服务、TEN 断句服务、RAG 建库（`index_corpus_v2.py`）、DKU 爬虫、TTS 辅助脚本 |
| `ue_integration/mic_client/` | Windows 麦克风客户端（C#/.NET 8），另有独立仓库 GuyanwuMic |
| `configs/` | systemd 单元与 GPT-SoVITS 推理配置 |
| `ref_audio/` | 克隆音色的中/英参考音 |
| `lora_adapter/` | Qwen3.6-35B-A3B 的 LoRA 适配器（r16/α32，bf16） |
| `guyanwu_L20_package/` | 交接文档 00–08（中文）、SFT/RAG 数据集、公有领域原文、训练配置与脚本 |
| `docs/` | 架构文档、ASR/断句测试脚本、音频样例 |

## 配置与密钥

仓库内**不含任何 API Key**，全部通过环境变量传入：`XINF_URL`/`XINF_KEY`（Xinference 端点与 Key）、`BOCHA_KEY`（博查搜索）、`QDRANT_URL`、`STT_URL`/`GSV_URL`/`TURN_URL`/`PUBLIC_BASE`（默认指向 `127.0.0.1`）。

## 数据与许可

- **代码与文档**：[Apache License 2.0](LICENSE)。
- **原文语料**（`guyanwu_L20_package/sources/`）：来自殆知阁与 Kanripo 的顾炎武文言原著，公有领域。
- **LoRA 适配器**：Qwen3.6-35B-A3B 的衍生品，使用时须同时遵守基座模型许可。
- **发布前已移除**：真实访客问答日志；会员付费网站的白话译文及其派生文件（`build_dataset.py`、`llm_rewrite.py`、`services/index_corpus.py` 原本引用这些文件，需自备译文数据才能运行）。
- **音色**：参考音为本项目合成/克隆音色，请勿用于冒充真实人物。

## 快速开始

见 [`RESTORE.md`](RESTORE.md)：下载权重 → 基座 + LoRA 合并 → 用 Xinference 部署 LLM/嵌入/重排 → 启动 ASR/TTS/断句 → 重建 Qdrant 知识库 → 构建并运行网关容器 → 跑回归测试。
