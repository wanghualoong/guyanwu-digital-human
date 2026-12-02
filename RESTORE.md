# 顾炎武数字人栈 · 复原手册 (RESTORE.md)

[English](RESTORE.en.md) | **中文**

归档于 2026-10-26，源主机为一台（8×NVIDIA L20 46GB，AlmaLinux 9.8，Docker 28.4.0，
NVIDIA 驱动 580.159.04 / CUDA 13）。本文档记录**本仓库未包含的大模型权重从何而来**，以及如何把整套
系统在一台机器上重新拉起来。

---

## 0. 本仓库未包含什么（需另行获取）

| 组件 | 原路径 | 体积 | 来源 / 复原方式 |
|---|---|---|---|
| 合并后 LLM `guyanwu-qwen36-v2` | `~/.cache/huggingface/guyanwu-qwen36-v2` | 66G | **由 base + 本仓库 LoRA 重新合并**（见 §2） |
| 基座 `Qwen3.6-35B-A3B` | `~/.cache/huggingface/Qwen3.6-35B-A3B` | ~66G | HuggingFace / ModelScope 下载 |
| STT `FireRedASR2-LLM` | `voice_test/models/FireRedASR2-LLM` | 18G | HuggingFace `FireRedTeam/FireRedASR2-LLM`（权重最新即可） |
| 断句 `TEN_Turn_Detection` | `voice_test/models/TEN_Turn_Detection` | 15G | HuggingFace `TEN-framework/TEN_Turn_Detection`（Qwen2.5-7B, Apache-2.0） |
| 标点 `FireRedPunc` | `voice_test/models/FireRedPunc` | 1.3G | HuggingFace `xukaituo/FireRedPunc`（chinese-lert-base） |
| GPT-SoVITS 预训练 v4 | `voice_test/GPT-SoVITS/GPT_SoVITS/pretrained_models/gsv-v4-pretrained/` | — | GPT-SoVITS 官方仓库预训练权重 `s2Gv4.pth` + `s1v3.ckpt` |
| GPT-SoVITS 代码仓库 | `voice_test/GPT-SoVITS/` | 5.3G | `git clone` 官方 GPT-SoVITS，再放入 `configs/tts_infer.yaml`（本仓库 `configs/`） |
| Qdrant 向量库数据 | `voice_test/qdrant_storage/` | 526M | **由数据集重建**（见 §5），无需搬运 |
| 旧 Qdrant 快照 | `guyanwu_L20_package/backups/` | 113M | 已弃用（旧 3776 点库），不复原 |
| xinference 辅助模型 | 容器内 | — | HuggingFace：`Qwen3-Embedding-8B`、`Qwen3-Reranker-8B`、`bge-*`、`whisper-large-v3`、`FishSpeech-1.5`、`Qwen3-VL-Embedding-8B` |

> **代理提示**：本机 GitHub 必须走 `<HTTP_PROXY>`；
> NVIDIA / AlmaLinux / PyPI / HuggingFace / ModelScope 则**直连**（挂代理反被阻断）。

---

## 1. GPU 布局（源主机实际占用，供参考）

- GPU0,1：`qwen3.6`（xinference，TP=2，开思考）
- GPU2,3：`guyanwu`（qwen3.6 第二副本，数字人 LLM 后端，**关思考**）
- GPU4：Qwen3-Embedding-8B / bge-large-zh / whisper-large-v3 / **TEN 断句 (:9895)**
- GPU5：bge-reranker-v2-m3 / Qwen3-Reranker-8B / FishSpeech-1.5
- GPU6：Qwen3-VL-Embedding-8B / bge-large-en
- GPU7：**STT FireRedASR2 (17.9G) + TTS GPT-SoVITS (3.4G)**

---

## 2. 合并 LLM 权重（base + LoRA → guyanwu-qwen36-v2）

1. 下载基座 `Qwen3.6-35B-A3B` 到 `~/.cache/huggingface/Qwen3.6-35B-A3B`。
2. 本仓库 `lora_adapter/` = LLaMA-Factory 产出的 LoRA 适配器（r16/α32，bf16，数据集见
   `guyanwu_L20_package/dataset_new/`，4601 条）。
3. 用 LLaMA-Factory `export` 把 base + LoRA 合并为 `guyanwu-qwen36-v2`：

   ```bash
   llamafactory-cli export \
     --model_name_or_path ~/.cache/huggingface/Qwen3.6-35B-A3B \
     --adapter_name_or_path <本仓库>/lora_adapter \
     --template qwen --finetuning_type lora \
     --export_dir ~/.cache/huggingface/guyanwu-qwen36-v2 \
     --export_size 5 --export_legacy_format false
   ```

   > 合并细节/训练超参见 `docs/10_llamafactory_deployment.md` 与
   > `guyanwu_L20_package/02_微调结果与已知问题.md`。

---

## 3. xinference 拉起两个 LLM（:9998）

容器重启后 **无 autostart**，须手动逐个重拉，且**必须传显式 `model_path`**
（否则会误触发联网下载失败）：

- `qwen3.6`（base）：`model_path=~/.cache/huggingface/Qwen3.6-35B-A3B`，GPU0,1，TP=2，`enable_thinking=true`
- `guyanwu`：`model_name=qwen3.6` + `model_uid=guyanwu` +
  `model_path=~/.cache/huggingface/guyanwu-qwen36-v2`，GPU2,3，TP=2，**不传** `--enable-thinking`

认证：容器以 `--env-file /opt/guyanwu/xinference-auth.env` 启动；调用需带 API Key。
部署/升级/补丁细节见 `docs/01_xinference_deployment.md`、`docs/02_xinference_upgrade.md`、
`docs/09_auth_oidc_monitoring.md`。

---

## 4. 三个本地服务（systemd）

把 `configs/systemd/*.service` 装进 `/etc/systemd/system/`，`daemon-reload` 后 enable+start。
各单元的实际内容（WorkingDirectory / conda env / env / 端口）以归档文件为准，要点：

- **guyanwu-stt**（:9882）：FireRedASR2S，conda env `firered`，`CUDA_VISIBLE_DEVICES=7`，
  `STT_HOTWORDS`（领域热词偏置，**含空格的值须整体双引号**，否则从空格处被截断）。
- **guyanwu-gptsovits**（:9884）：conda env `gptsovits`，`CUDA_VISIBLE_DEVICES=7`，
  `api_v2.py -c GPT_SoVITS/configs/tts_infer.yaml`（配置在本仓库 `configs/tts_infer.yaml`，
  `custom` 段指向 v4 权重）。
- **guyanwu-turndetect**（:9895）：conda env `guyanwu-turndetect`，`CUDA_VISIBLE_DEVICES=4`，
  `TEN_MODEL=.../models/TEN_Turn_Detection`。服务代码 = 本仓库 `services/ten_turn_serve.py`。
- **坑**：systemd 跑 `/root` 下 conda python 须加
  `SELinuxContext=unconfined_u:unconfined_r:unconfined_t:s0`，否则 203/EXEC。

STT 服务代码 = 本仓库 `services/stt_server.py`（读 env `STT_HOTWORDS`，空=原生逐字等价）。

> 弃用（不复原）：`guyanwu-livetalking`、`guyanwu-idxtts`、`guyanwu-tts`（CosyVoice 时代）、
> `services/tts_server.py`（CosyVoice3，已被 GPT-SoVITS 取代）。

---

## 5. 向量库 Qdrant + RAG 网关

### 5.1 Qdrant（docker）

```bash
docker run -d --name guyanwu-qdrant --restart unless-stopped \
  --network guyanwu-net -p 6333:6333 \
  -v /opt/guyanwu/voice_test/qdrant_storage:/qdrant/storage \
  qdrant/qdrant:latest
```

### 5.2 重建知识库（无需搬运 qdrant_storage）

用 `services/index_corpus_v2.py` 全量重建（宿主机 python3 直接跑，嵌入走 xinference
`/v1/embeddings`，用有效 key）。语料来源：
`guyanwu_L20_package/dataset_new/RAG/` + `dataset_new/RL/顾炎武数字人训练QA_合并版.md`。
重建约 580s / 8173 点（主库 primary + persona_qa + 天下郡国利病书文言原文）。

DKU 子库（集合 `dku`）用 `services/crawl_dku.py` 重爬（sitemap 自动发现，~482 点）。

### 5.3 网关（docker，镜像由 gateway/Dockerfile 构建）

```bash
cd gateway && docker build -t guyanwu-gateway:latest .
docker run -d --name guyanwu-gateway --restart unless-stopped \
  --network guyanwu-net -p 9890:9890 \
  -v /opt/guyanwu/voice_test/gateway/logs:/app/logs \
  -e QDRANT_URL=http://guyanwu-qdrant:6333 \
  -e XINF_URL=http://<SERVER_IP>:9998/v1 \
  -e RERANK_MIN=0.30 \
  -e DKU_FETCH_URLS=https://admissions.dukekunshan.edu.cn/tuition-chinese-students/ \
  guyanwu-gateway:latest
```

> `app.py` 是 **COPY 进镜像**（非挂载）→ 改码后须 `docker build` + recreate。
> **必带 `-v .../logs:/app/logs`**，否则问答日志随容器 rm 丢失。
> **必须**通过环境变量传入 `XINF_KEY`（xinference API Key）与 `BOCHA_KEY`（博查搜索 Key），代码内不含任何默认密钥。
> 网关能力与所有确定性护栏（路由级联 / ASR 纠错 / 出处核验 / 卷次感知 / DKU 职务人物卡 /
> 敏感话题分层 / 中英双语等）详见 `docs/guyanwu_architecture.md` 与
> `guyanwu_L20_package/05_自建向量检索与RAG网关.md`。

---

## 6. UE 数字人 + 麦克风客户端

- UE 侧口型 = Oculus Lipsync (OVR) 本地推理；UE 只连网关 `/ue_ws` 取字幕/音频。
- Windows 麦克风客户端 GuyanwuMic 源码在 `ue_integration/`，经 GitHub Actions
  （windows-latest）编译出 exe。对接契约见 `docs/` 07/08 与
  `guyanwu_L20_package/07_UE对接技术文档.md`、`08_麦克风采集程序.md`。

---

## 7. 回归测试（改动网关后必跑）

在 `gateway/` 容器内：

```bash
docker cp route_test_200.py guyanwu-gateway:/tmp/
docker exec -e PYTHONPATH=/app guyanwu-gateway python /tmp/route_test_200.py | tail -20
```

标准结果各组 0 假阳 / 0 假阴 / 0 错误。另有 `recall_test.py`（检索召回，跑宿主机）、
`answer_test.py`（端到端答案质量，打活网关）、`test_dcorrect.py`（ASR 音素纠错单测）。
题库构成与跑法见 `docs/guyanwu_architecture.md` 对应段落。
