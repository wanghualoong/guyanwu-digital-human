# 顾炎武数字人 · 自建向量检索 + RAG-LLM 网关（05）

> 2026-06-17。放弃用 RagFlow 做实时检索（其混合检索全文匹配当门槛，文言库对现代提问召回差，"经世致用"等直接 0）。改为**自建纯向量检索 + RAG-LLM 网关**，全本机 Docker 部署，不影响其他服务。

## 一、为什么自建（结论）
- RagFlow 0.26.0 `rag/nlp/search.py`：`matchText(min_match=0.3)+matchDense+FusionExpr(weighted_sum 0.05/0.95)`，全文匹配是候选门槛 → 现代词面对不上文言原文就 0（实证："经世致用"=0，"风俗"=65）。
- 自建纯向量：语料小(几千条)、走精确/HNSW，召回100%无门槛；用**古今对照(原文+白话+出处)**做chunk、**embed白话**，最贴合现代提问。

## 二、组件（全 Docker，GPU 不受影响）
| 组件 | 容器/端口 | 说明 |
|---|---|---|
| 向量库 Qdrant | `guyanwu-qdrant`，127.0.0.1:6333 | CPU，卷 `/opt/guyanwu/voice_test/qdrant_storage`，集合 `guyanwu` (dim 4096, cosine, **6671点**，2026-07-31 语料重建 v2) |
| RAG-LLM 网关 | `guyanwu-gateway`，0.0.0.0:**9890** | OpenAI 兼容 `/v1/chat/completions`(+/v1/models,/health,/reset)；**`/voice_chat` 直接返回顾炎武语音 WAV**（见第八节）。镜像 `guyanwu-gateway:latest` |
| docker 网络 | `guyanwu-net` | 网关↔Qdrant 容器名互通；网关→Xinference 走宿主 <SERVER_IP>:9998；网关→GPT-SoVITS 走宿主 <SERVER_IP>:9884 |
- embedding=Xinference Qwen3-Embedding-8B(4096)、rerank=Qwen3-Reranker-8B、LLM=guyanwu，均复用 9998 现有模型，**不增 GPU 负担**。

## 三、检索/问答流程（网关内）
```
query → [三级路由(见第十节): 关键词/embedding语义/qwen3.6分类器]
      ├─ persona 分支 → [追问改写(有历史时,qwen3.6)] → Qwen3-Embedding-8B 向量化 → Qdrant 召回 top20
      │                → Qwen3-Reranker-8B 重排 top5 → 拼[顾炎武人设system + 对话摘要 + 原文+白话+出处 + 近窗历史]
      │                → guyanwu(enable_thinking=false) → 去markdown+去英文 → 写入记忆 → 返回(流式/非流式)
      └─ search 分支 → 博查(Bocha)联网搜索 → qwen3.6 以顾炎武口吻转述(不用微调 guyanwu) → 去markdown+去英文 → 写入记忆 → 返回
```
人设system内置（含"优先据参考资料、引原文标出处、口语化简短、禁markdown"）。temperature 默认 **0.2**（2026-08-12 由 0.7 降，事实型人物问答用低温更一致，见 §十·事实型问答一致性；`chat_once` 与 `ChatReq` 两处默认都降，调用方仍可覆盖）。

## 四、实测
- 「经世致用」(RagFlow曾0) → 召回并答，引《日知录·卷十三》，**端到端 2.5s**。
- 现代白话「读书人天天空谈心性有什么坏处」→ 引《日知录·卷十三》作答。
- 流式 SSE 逐字输出正常。

## 五、会话记忆与 compact（2026-07-27 新增）

> 场景确定：**单麦克风、不会多人同时对话**。故网关由"无状态"改为"服务端单会话有状态"，客户端每轮只需发**当前这句**（发全量历史也兼容，只取最后一句 user；服务重启后遇带历史的请求会自动 seed 近窗，不丢上下文）。

### 设计
| 维度 | 方案 |
|---|---|
| 会话边界 | 全局单会话，**距上次问答 >10 分钟(`IDLE_TIMEOUT=600`)** 视为换人，自动清空重开（单麦克风无需隔离键） |
| 近期记忆 | 最近 **`RECENT_TURNS=8`** 轮原文逐字保留（2026-08-12 由 6→8，见 §五末调优结论） |
| 长期记忆 | 更早的用 **qwen3.6** 压成中立第三人称**滚动摘要**（`_summarize`） |
| compact 触发 | 窗口达 `RECENT_TURNS+COMPACT_BATCH=12` 轮时，把最老 **`COMPACT_BATCH=4`** 轮压进摘要、窗口回落到 8（`RECENT_TURNS` 2026-08-12 由 6→8，触发点随之 10→12 轮、回落 6→8）；摘要超 `SUMMARY_MAX=1500` 字再压缩自身 → **长度有界**。**compact 异步化(2026-08-03)**：昂贵的 qwen3.6 摘要调用改到**后台守护线程**执行，本轮答完立即返回、不再阻塞；算完在 `_MEM_LOCK` 内快速落库(更新摘要+删最老 overflow)，`MEM["compacting"]` 标志防重入。消除了"每 4 轮 +2.7s"的周期尖峰(实测触发轮从 4.5s 降回 2s 基线)，记忆有界与上下文连续性不变。**会话边界竞态修复·epoch 守卫(2026-08-12)**：异步 worker 的慢摘要(1~3s)在锁外跑，期间若发生 `_reset_mem`(idle 超时/重置词/`POST /reset`)，旧 worker 事后仍会把**上一个人的摘要写进已清空的新会话**、并 `del` 掉新访客的最近轮——**用真实代码确定性复现**(reset 撞窗口→新会话 summary 变旧人记忆、新访客两轮被删空)。修法=给 `MEM` 加 `epoch`(会话代次)，`_reset_mem` 时 +1；`compact` 快照 spawn 时的 epoch，worker 落库前在 `_MEM_LOCK` 内比对，`epoch` 变了即**丢弃结果、绝不回写**；同时把 `compact` 的 check-then-set 收进锁内(防并发请求 spawn 双 worker 过删)、`_remember` 的追加也纳入锁(与 worker 的 del 互斥)。happy path 零代价(仅多一次锁内 int 比较、无延迟、行为不变)。验证：探针复现→修后 (A)reset 竞态消除、(B)正常压缩未破坏(20→12 删对最老8条)；route_test 210 题 0/0/0、英文锚点/学费21万/中文人设 E2E 全过。备份 `app.py.bak_mem_epoch_guard_20260812_185305`、回滚镜像 `guyanwu-gateway:bak-before-epochguard-20260812_185600`。 |
| 追问改写 | 有历史时用 **qwen3.6** 把"那读书人当如何自处"补成完整查询再检索（`rewrite_query`，失败回退原问题） |
| 工具模型 | 改写/摘要都用 **qwen3.6**（中立），不用 guyanwu，避免污染人设 |
| temperature | persona 生成 **0.2**（2026-08-12 由 0.7 降，见 §十·事实型问答一致性）；工具模型改写/摘要本就 0~0.2 |

> 工具模型只在"有历史"时才调用（改写每轮 1 次小调用、compact 每 4 轮 1 次），单人短对话开销很小。全局状态在单 worker 进程内（`uvicorn.run` 默认 1 worker），一致安全。

### 相关参数（均可用容器 env 覆盖）
`IDLE_TIMEOUT / RECENT_TURNS / COMPACT_BATCH / SUMMARY_MAX / TOOL_MODEL`

> **调优结论(2026-08-03)：`COMPACT_BATCH`/`SUMMARY_MAX` 维持现值(4 / 1500)，不调大。** 当初想调大 `COMPACT_BATCH` 的唯一目的是减少 compact 触发频率以消尖峰——该目的已由 **compact 异步化**解决(见上表)。而这两个参数实际控的是**每轮 prompt 大小**：逐字窗口 `MEM["hist"]`(上限 `RECENT_TURNS+COMPACT_BATCH`)每轮原样喂给 guyanwu、摘要每轮注入 system，调大反而让稳态每轮延迟与 token 升高，方向相反。单麦/10分钟空闲重置/短问答场景下当前值最优。

> **`RECENT_TURNS` 6→8 已落地(2026-08-12)。** 起因是评估"10 轮触发 compact 是否合理，参考 Claude Code 逻辑"。Claude Code 按 **token 预算/窗口占用率**触发压缩(其单轮体量大且剧烈波动，轮数不是好代理)；本网关相反——**实测**满 prompt(满摘要+6轮逐字+满RAG)仅 **~3814 字≈2383 token**，而模型(guyanwu/qwen3.6)上下文窗口 **262144(256K)**，占用率 **~0.9%**，逐字历史仅占其中 **~7%**(每轮才 ~37 token；大头是 RAG 参考资料+摘要)。故本网关的 compact **不是**被容量逼的，而是为**人设聚焦/防跨轮串味/工程简单**主动做；轮长均匀，**固定轮数**是准确代理，无需照搬 Claude Code 的 token 预算触发(对本负载属过度工程)。借鉴 Claude Code"不到必要不压缩"这一条：256K 余量充裕、每轮多留几乎零成本(延迟瓶颈是 TTS 6.9s)，故把逐字窗口 `RECENT_TURNS` 6→8，让更多**原话**在被摘要吞掉前保留、长会话早期细节更稳。仍不动 `COMPACT_BATCH`。若还要更长，可再抬 `RECENT_TURNS`；唯一需实测的约束是"persona 模型喂更长原始历史后是否仍稳/不跑偏"(这是回答质量问题，非容量问题)。

### 新增/变化的端点
- `POST /reset` —— 手动清空记忆（返回 `{"status":"reset"}`）。
- 对话中用户说 **"重新开始/重来/清空/换个人"** 等词 → 自动清空并回一句"好，咱们重新聊"。
- `GET /health` —— 新增 `memory` 字段（`turns_in_window / has_summary / idle_seconds` 等）便于观测。

### 实测（2026-07-27，全通过）
- 多轮记忆 + 追问改写：第2轮"那读书人当如何自处"正确落在上一轮"天下兴亡"语境。
- compact：连问 11 轮，第 10 轮触发，窗口 9→6、`has_summary` 转真。
- 空闲超时：临时容器 `IDLE_TIMEOUT=2` 验证——未超时 1→2 累加，超时后回落 1。
- 重置词 / `POST /reset`：记忆归零。

### 多轮上下文复测（2026-08-12，epoch 守卫上线后，全通过）
> 方法：每轮只发**当前单句**（模拟语音/UE 真实链路），靠服务端 `MEM` 累积、中途不 reset。故结论对生产语音场景直接成立。

- **A 组·指代消解链（7 轮）**：`你是谁`→`你写过哪些书`→`其中你最看重哪一部`（其中=著作→《日知录》）→`它大概写了多少年`（它=《日知录》→三十余年）→`为什么取这个名字`（=《日知录》之名→子夏"日知其所亡"）→`你母亲是谁`→`她后来怎么样了`（她=嗣母王氏→绝食殉国，**未与生母何氏缝合**）。全部正确带入上下文。
- **检索层铁证**：QA 日志 `query`（改写后检索词）字段显示——`它大概写了多少年`→`顾炎武的《日知录》大概写了多少年`、`她后来怎么样了`→`顾炎武的嗣母王氏后来怎么样了`，指代在检索前即被 `rewrite_query` 正确还原（可用 `tail logs/qa_*.jsonl` 比对 `user_q`↔`query` 自查）。
- **B 组·跨 compact 长期记忆（11 轮）**：Q1 访客自报"我叫王明"→连问 10 轮**真实触发异步压缩**（`/health` 的 `turns_in_window` 10→**6**、`has_summary` 转真，首轮已进摘要移出逐字窗口）→Q11"还记得我叫什么名字吗"→**"记得。你叫王明"**。证明摘要长期记忆有效，且**反证 epoch 守卫不破坏 happy path**（一次完整 10+ 轮跨压缩：摘要正常落库、窗口回落 6、早期信息保留）。
- 结论：逐字窗口、指代改写检索、两母消歧多轮稳定、跨压缩摘要记忆均健康；异步 compact + epoch 会话守卫在真实多轮流量下无回归。**此两组可作为记忆机制的标准回归抽查**（见 §十四）。

> **注：上文两处 compact 触发数字为当时（`RECENT_TURNS=6`）实测。** 2026-08-12 已把 `RECENT_TURNS` 6→8，**触发点现为第 12 轮、窗口回落 8**——已在线复验：reset 后连问 12 轮短问，前 11 轮 `turns_in_window` 线性累加不压，**第 12 轮触发异步压缩**、几秒后 `turns_in_window` 12→**8**、`has_summary` 转真；route_test 210 题 0/0/0。

### 自指/元问题：访客本人记忆的召回修复（2026-08-12）

> **问题**：验证记忆机制时发现——访客问 **"还记得我叫什么名字吗 / 我是谁 / 我刚才说过什么"** 这类**关于访客本人、或本次对话**的问题，答案本在会话记忆（摘要+近轮）里，网关却答成**顾炎武自己的名号**（"我初名绛、字宁人…"）。三重根因链：① `rewrite_query` 给每个问句 prepend "顾炎武，" → ② RAG 只召回**顾炎武本人名号资料** → ③ 这些 chunk 反客为主淹没摘要，且 persona 模型第一人称 **"我"=顾炎武** 与访客 **"我"=访客** 人称冲突，模型把自己当成答案。

**三层修法**（`app.py`，`route_test 210 题 0/0/0`、跨压缩 E2E 全过）：

1. **元问题识别 + 跳过检索**（`_is_meta_self()` + `_prepare`）：正则 `_META_SELF_RE` 命中"我叫什么/我是谁/(记得…)我/我刚才说过/我跟你说过…"（含中英）→ **强制 persona、不 `rewrite_query`、不走 RAG**（`route,query,ctx="persona",user_q,""`），让模型纯从**摘要+近轮**作答，杜绝召回顾炎武本人资料抢答。开关 `META_SELF_ENABLE=1`。
2. **人称消歧锚点**：命中元问题时给最近 user 轮贴锚点——"[访客问的是他自己…所指是'访客'而非你顾炎武本人；只据记忆如实答，无则坦言不记得，勿把自己名号当答案、勿杜撰访客生平]"（英文链路对应英文锚点），消解 "我" 的第一人称歧义。
3. **摘要保留访客身份**（`_summarize` prompt 增 `keep` 指令）：要求用 **"访客"** 指称提问者，**若访客自报姓名/身份，务必用明确句子保留**（如"访客自称周文渊"），不要只把名字当作某句话的主语——否则名字在被压进摘要时丢失，跨 compact 后无从召回。

**验证（在线 E2E）**：reset → "你好，我叫周文渊，请记住我的名字" → 连问 11 轮触发压缩（首轮已移出逐字窗口、折进摘要）→ 问 "还记得我叫什么名字吗？" → **"记得，周文渊。"**；"我是谁？" → **"你是周文渊。"**。三层修法叠加后**在窗内 / 跨压缩**均正确召回访客本人信息；负向回归（顾炎武本人 persona 题）route_test 210 全过、无误伤。备份 `app.py.bak_metaself_sumfix_20260812_*`。

### 语音连线自检：「听得见吗 / can you hear me」确定性肯定（2026-08-13）

> **问题**：访客对**会说话的数字人**问 **"可以听到我说话吗 / 听得见吗 / 能听清我说话吗 / can you hear me"** 这类**语音连线自检**，被答成 **"不能。我通过文字与你往来，没有听觉，也无法听见你的声音。"**——对一个正在用 TTS 发声的数字人**自相矛盾、破坏体验**，且误读了"听到**我**说话"。

**根因**：`SYS` 人设含「遇后世（清以后）事物则坦言未尝闻见」，模型把**实时语音对话**这一情境当成"后世"，反射性否认自己能听能说。该先验极强，**低温 0.2 + prompt 均压不住**（实测多种问法稳定复现"我无听觉"）。注：`你在吗/在吗`（在场确认）模型本就正确答"在"，问题只集中在**"听/说话"子类**。

**修法（确定性 canned，与 `RESET_WORDS`/meta-self 同范式）**：`_prepare` 里在 dcorrect 之后、meta-self 之前加 `_is_voice_hear(user_q)` 判定（正则 `_VOICE_HEAR_RE`：`听得[见到清]`/`能听[到见清]`/`可以听[到见清]`/`听[到见清]我` + `can you hear me` 等）——命中即**直接返回固定人设化肯定答**（中文"听得见，先生请讲。"；英文"Yes, I hear you clearly. Speak freely, and I shall answer as best I can."），**不走 RAG、不调模型**，彻底杜绝"我无听觉"。开关 `VOICE_HEAR_ENABLE=1`。范围刻意收紧只认"听/说话"自检，避免误伤"你听说过王阳明吗/我想听听你的看法/你能听懂古文吗"等正常问法。

**顺带修正 canned 落盘 route 标签**：原先所有 canned（含 reset）在两处调用点被硬编码记为 `route="reset"`；改为记 `_prepare` 返回的真实 route——reset 返回 `"reset"`（日志不变）、语音自检返回 `"persona"`，落盘 route 字段现在语义正确。

**验证（在线 E2E + 回归）**：五种问法（中英）全部返回确定性肯定答；无回归——`你在吗`→在场自然答、`天下兴亡`→persona、`who are you`→英文 persona、`重新开始`→reset canned 均正常。`route_test_200.py` 新增 `HEAR_YES`(10)/`HEAR_NO`(11) 两组断言（测 `_is_voice_hear`），与路由/时钟同脚本跑出「语音自检回归」小节，0 漏命中/0 误命中；route_test 210 题 0/0/0。备份 `app.py.bak_before_voicehear_20260813_125334`。


## 六、给下游用（LiveTalking/Dify）
把"LLM 地址"指向网关即可（OpenAI 兼容）：
- Base URL：`http://<SERVER_IP>:9890/v1`，model `guyanwu-rag`，key 任意。
- LiveTalking 改 `llm.py` 的 base_url/model 指此；它收到的就是"带RAG+人设+出处、已去markdown"的回答。
- 需对 LiveTalking 那台放行 9890（firewalld：`firewall-cmd --permanent --add-port=9890/tcp && firewall-cmd --reload`）。

## 七、运维
- 重建索引（语料更新后）：`python /opt/guyanwu/voice_test/index_corpus.py`（可扩充 sources/ 其余著作）。
- 容器 `--restart unless-stopped`，宿主重启自动拉起；Qdrant 数据持久化在卷。
- 代码：网关 `/opt/guyanwu/voice_test/gateway/{app.py,Dockerfile}`；索引 `/opt/guyanwu/voice_test/index_corpus.py`。
- **改网关后重建**（保留回滚）：
  ```bash
  cd /opt/guyanwu/voice_test/gateway
  docker tag guyanwu-gateway:latest guyanwu-gateway:bak-$(date +%Y%m%d)   # 回滚点
  docker build -t guyanwu-gateway:latest .
  docker rm -f guyanwu-gateway
  docker run -d --name guyanwu-gateway --network guyanwu-net -p 9890:9890 --restart unless-stopped \
    -e XINF_URL=http://<SERVER_IP>:9998/v1 -e QDRANT_URL=http://guyanwu-qdrant:6333 \
    guyanwu-gateway:latest
  ```
  > 必须带 `--network guyanwu-net` + 两个 env，否则连不上 Qdrant/Xinference。回滚：把 run 的镜像换成 `guyanwu-gateway:bak-<日期>`。app.py 改动前的备份在 `gateway/app.py.bak_*`。

## 八、语音一站式端点 /voice_chat（2026-07-27，UE 直连用）

> 弃用 LiveTalking 后，UE 直接对接网关。网关内**集成了 TTS**：一次调用完成 RAG+人设+记忆→顾炎武文本→GPT-SoVITS 合成，**直接返回音频**。UE 只管发问题、拿音频播放 + 喂口型(OVR LipSync)。

### 为什么放网关里
GPT-SoVITS `api_v2`(:9884)**没有默认音色**——顾炎武音色(参考音频)+语速需每次请求带参数，且 `ref_audio_path` 是**服务器本地路径**，不适合让 UE 传。故把这些**在网关里写死**，UE 保持傻瓜、只传文本。

### 端点
`POST http://<SERVER_IP>:9890/voice_chat`
```json
{"text": "先生如何看待天下兴亡？"}          // 或 {"messages":[...]} OpenAI 风格历史
```
- **响应体** = `audio/wav`(整段，16bit/mono/32kHz)。
- **响应头** `X-Answer-Text` = 回答文本(URL 编码，供字幕)；已设 `Access-Control-Expose-Headers` 便于浏览器读。
- 走**同一套会话记忆**(单会话/10分钟窗口，与 /v1/chat/completions 共享 MEM)。
- TTS 失败返回 502 JSON(含 `text` 字段，UE 至少能显字幕)。

### 音色/语速参数(env 可覆盖，默认已是顾炎武)
| env | 默认 | 说明 |
|---|---|---|
| `GSV_URL` | `http://<SERVER_IP>:9884` | GPT-SoVITS api_v2 |
| `GSV_REF_AUDIO` | `/opt/guyanwu/voice_test/guyanwu_ref_20260804_zh.wav` | 顾炎武中文音色参考音(**GPT-SoVITS 侧本地路径**;**2026-08-04 换新音源**,裁自 `tts_check/guyanwu20260804_zh.mp3` 5.5-12.0s/6.5s,听感优于旧 ref+lp7k;详见 06§TTS) |
| `GSV_REF_TEXT` | `即使只是一介平民也不能在天下失道时完全置身事外` | 参考音对应文字(FireRedASR2 精确转写) |
| `GSV_SPEED` | `1.2` | 语速 |
| `GSV_MEDIA` | `wav` | 输出格式(给 UE/OVR) |

### UE 侧链路
```
UE 麦克风 → FireRedASR2(:9882)转文本 → POST 网关 /voice_chat(text) → 收 WAV(+X-Answer-Text)
         → UE 播放 WAV + 喂 OVR LipSync 出 viseme 驱动口型；X-Answer-Text 做字幕
```
> 口型识别(OVR LipSync)在 UE 侧本地跑，服务器不参与。整体延迟主要在 STT/LLM/TTS，OVR 可忽略。

### 已验证(2026-07-27)
`/voice_chat` 返回合法 WAV(~2MB) + `X-Answer-Text`(顾炎武引《日知录·卷十三》)；文本端点与记忆不受影响。

### 纯中文输出（2026-07-27 修复）
微调模型 `guyanwu` 偶尔在中文里蹦英文词（如 responsibility），中文 TTS 会读错。已双管齐下根治：
1. **防生成**：人设 system 增加硬约束「务必全程使用中文，绝不出现任何英文字母或英文单词，外来概念也用中文表述」。
2. **兜底过滤**：`zh_only()` 在去 markdown 后再删残留英文——纯英文括注（如 `（responsibility）`）整块删、散落英文单词/字母删；**数字（如 1613）、中文标点、书名号出处全部保留**。文本/语音两条链路都经此清洗（流式按 delta 清洗，纯 ASCII 删除与切分位置无关，安全）。
- 代码：`app.py` 的 `zh_only()` / `clean()=zh_only(strip_md())`；应用于 `chat_once`（非流式，含 /voice_chat）与流式 delta。工具模型（改写/摘要）内部仍用 `strip_md`，不动。
- 实测：文本端点与 `/voice_chat` 的 `X-Answer-Text` 均为纯中文（`[A-Za-z]` 检测为 False）。

## 九、语音双工对接：麦克风程序 + UE（2026-07-28）

> 弃用 LiveTalking 后的 UE 方案：**麦克风程序送音频 → 网关全包(ASR+RAG+TTS) → 网关 WS 推 UE**。
> 网关成中枢，麦克风程序与 UE 互不直连。完整对接契约见《07_UE对接技术文档.md》，麦克风程序见《08》。

### 新增端点（app.py）
| 方法 | 端点 | 说明 |
|---|---|---|
| POST | `/voice_in` | multipart `file`=整句WAV → `asr()`(FireRedASR2) → `chat_once`(RAG+记忆) → `tts_wav` → 存内存音频 → **WS 广播** → 返回 `{question,answer,audio_url}` |
| POST | `/interrupt` | WS 向 UE 广播 `{"type":"interrupt"}`（用户开口打断） |
| WS | `/ue_ws` | UE 订阅：每轮收 `{type:user\|bot\|interrupt}`（`bot` 带 `text`+`audio_url`） |
| GET | `/audio/{id}.wav` | UE 下载合成音频；内存 `OrderedDict` 只留最近 `AUDIO_CACHE_MAX=20` 条，不占磁盘卷 |

### 关键实现点
- **ASR 进网关**：`asr()` 调 FireRedASR2 `:9882 /v1/audio/transcriptions`（~1.2s/句）。原网关只"文本进"，现补"音频进"。
- **WS 跨线程广播**：sync 端点(`/voice_in` 在线程池)经 `asyncio.run_coroutine_threadsafe` 回推到启动时抓取的事件循环 `LOOP`；连接集合 `UE_CONNS`。
- **音频回传用 URL**（`PUBLIC_BASE`，默认 `http://<SERVER_IP>:9890`），不塞进 WS 帧；WS 只走小 JSON。
- 事件顺序：`interrupt`(开口) → `user`(识别,先出字幕) → `bot`(回答+音频)。
- 新增 env：`STT_URL / STT_MODEL / PUBLIC_BASE / AUDIO_CACHE_MAX`。Dockerfile 增 `python-multipart`。
- 原 `/voice_chat`、`/v1/chat/completions` **不动**（向后兼容）。回滚镜像 `guyanwu-gateway:bak-voicein-20260728`。

### 已验证（2026-07-28）
WS 连上收 `hello`；`POST /voice_in` 上传整句 → 2.2s 收 `user`、6.9s 收 `bot`(带 audio_url)；`/audio/{id}.wav` 下载得合法 WAV(1.1MB)；`/interrupt` 广播到 UE。`/health` 新增 `stt`、`ue` 字段。

## 十、联网搜索 + 三级路由（2026-08-03）

> 顾炎武（卒于 1682）本无从知晓今日天气、时政、行情、赛事——微调模型 `guyanwu` 还被特意训练成对身后事"坦言未闻"而拒答。故网关加**联网搜索分支**：现世实时问题走**博查(Bocha)联网搜索**+中立工具模型转述，**关于顾炎武本人/古代经史仍走 RAG 知识库+微调模型**（persona 分支，原逻辑不动）。

### 四级路由级联（"让 LLM 做兜底，而非默认"）

> 每个问题最终归到三条通道之一：**`dku`**（昆山杜克大学分层库+官网直抓）、**`search`**（博查联网转述）、**`persona`**（RAG 知识库+微调 `guyanwu`，即顾炎武本人）。`route_query`（`app.py:893`）用**四级级联**从最确定到最模糊逐级判定，任一级命中即返回，常见情形省掉 LLM 开销。原为三级（persona/search），2026-08-06 接入 DKU 后在最前面加了"① DKU 关键词快路径"，成四级。

| 级 | 手段 | 延迟 | 判定 | 命中→ |
|---|---|---|---|---|
| **① DKU 关键词快路径** | 正则 `DKU_HINT` 匹配**原问或改写后 q** | 亚毫秒 | 命中 `昆山杜克\|杜克昆山\|Duke Kunshan\|dukekunshan\|DKU\|EVC\|VCAA`（**不含裸词"杜克大学"**；缩写带 `(?<![A-Za-z])…(?![A-Za-z])` 边界） | `dku` |
| **② 现世词快路径** | 正则 `CUR_KW` **且非** `PERSONA_HINT` | 亚毫秒 | 命中现世词（天气/今天/现在/最新/汇率/股价/比分…）**且不含** persona 提示词（你/您/先生/顾炎武/亭林/日知录…） | `search` |
| **③ embedding 语义路由** | `semantic_route`，复用 Qwen3-Embedding-8B（不增 GPU） | ~几十 ms | query 向量与 20 persona+20 search **人工种子**求最大余弦，差值 `margin ≥ SEM_MARGIN`(默 0.10) 才算高置信 | `persona`/`search` |
| **④ LLM 分类器兜底** | `_classify_rewrite`，qwen3.6 单次 JSON | ~0.5~1.5s | 仅 ③ 低置信时调；**观点 vs 事实**（听顾炎武见解/生平/学问→persona，即便涉当代；须取现世数据→search）；**dku 输出一律回退 search** | `persona`/`search` |

**级联流程图**：

```
                          用户问 user_q
                               │
              ┌────────────────▼─────────────────┐
              │ rewrite_query 消解指代 → q         │  （无历史则 q=user_q, 不调 LLM）
              │  "它的学费" →"昆山杜克大学的学费"    │
              └────────────────┬─────────────────┘
                               ▼
        ┌──────────────────────────────────────────────────┐
   ①    │ DKU_HINT.search(user_q 或 q)?                     │  亚毫秒
        │ 昆山杜克|杜克昆山|Duke Kunshan|dukekunshan|DKU|EVC|VCAA │
        └───────┬──────────────────────────────────┬───────┘
            命中 │ ─────────────► route=dku          │ 未命中
                 │                (dku 库+官网直抓)    ▼
                 │                        ┌────────────────────────────────┐
   ②            │                        │ CUR_KW.search(user_q)          │  亚毫秒
                 │                        │   AND NOT PERSONA_HINT.search  │
                 │                        └───────┬────────────────┬───────┘
                 │                            命中 │─► route=search │ 未命中
                 │                                 │   (博查+重排)   ▼
                 │                                 │      ┌──────────────────────┐
   ③            │                                 │      │ semantic_route:       │  ~几十ms
                 │                                 │      │ margin ≥ SEM_MARGIN?   │
                 │                                 │      └────┬──────────────┬───┘
                 │                                 │    高置信 │─►persona     │ 低置信
                 │                                 │          │  或 search    ▼
                 │                                 │          │    ┌────────────────────────┐
   ④            │                                 │          │    │ _classify_rewrite(qwen3.6)│ ~0.5-1.5s
                 │                                 │          │    │ persona / search          │
                 │                                 │          │    │ (任何 dku → 强制 search)   │
                 │                                 │          │    └───────────┬──────────────┘
                 ▼                                 ▼          ▼                ▼
              dku_answer                       web_answer            persona: RAG(guyanwu库)
           (retrieve_dku +                    (博查转述,                 → 微调 guyanwu 第一人称
            官网直抓, qwen3.6                   qwen3.6 顾炎武              (顾炎武本人/古代经史)
            顾炎武口吻转述)                       口吻转述)
```

**三条路径如何互不误触**：
- **`dku` 入口唯一且窄**——只有 ① 关键词能产出 dku；④ 分类器的 dku 一律回退 search（2026-08-12 修，见 §十二末）。故"非昆山杜克"的词**在结构上没有进 dku 的入口**：清华/北大/MIT/牛津/纽约大学/美国杜克 全落 search，"太学/书院/通识教育"落 persona。裸缩写 `EVC/VCAA/DKU` 带边界护栏（`EVCS/EVCharging/VCAAB/handkerchief/vodka` 均不误命中），仅刻意加入的这三个专名标记会进 dku。
- **`search` 需"够格"**——要么 ② 明确现世词**且非对顾炎武发问**（`and not PERSONA_HINT` 拦下"你怎么看今天的教育"这类含时间词的人设问），要么 ③ 高 margin，要么 ④ 判定；避免闲聊/寒暄被误搜。
- **`persona` 是缺省安全网**——③ 不够自信、④ 无法判断时一律回 persona（顾炎武在人设内答、不查任何现世数据）；宁可让他谈见解也不乱触发联网/DKU。

- **阈值标定**（`gateway/route_calib.py`，200 题只跑 ③ 语义层）：argmax 原始准确率 188/200=94%，错的 12 条全是"人设问但语义偏时事"的边界题。`SEM_ROUTE_MARGIN=0.05` 覆盖 85% 但覆盖子集 98.8%（漏 2）；**`0.10` 覆盖子集 100% 正确、68% 免 LLM** → 定为默认。
- **全级联回归**（`gateway/route_test_200.py`，现 **210 题**=170 persona/KB + 40 search）：**0 假阳性 0 假阴性**（每次改 `app.py` 必跑，见 §十四）。历史 200 题分层：① 前身关键词 31(15.5%)+② embedding 105(52.5%)+③ LLM 64(32%)=**免 LLM 68%**（仅边界题落到 qwen3.6）。
- `embed()` 加 32 条 LRU 缓存：路由算的向量被后续 RAG 检索复用，单轮 persona 问路由近乎零额外开销。

### search 分支（博查转述）
- 博查：`POST https://api.bochaai.com/v1/web-search`，头 `Authorization: Bearer <key>`，体 `{query, summary:true, count, freshness}`，取 `data.webPages.value[]`（name/url/summary/snippet/siteName/datePublished）。
- **freshness 按 query 选**（`_freshness`）：天气/热不热/明天/今晚/汇率/股价 → `oneDay`；新闻/时政/最新 → `oneWeek`；否则 `noLimit`。**坑**：weather 类若给 noLimit，博查会返历史缓存页导致答旧日期，故口语"热不热/明天/今晚"也须归 oneDay。
- **转述用中立 `qwen3.6`**（`web_answer`），系统提示令其以顾炎武口吻转述（"此乃后世之事，老夫遣人探得…"），**只据【讯息】不编造**，走同一 `clean()` 纯中文清洗。**不用微调 guyanwu**（它对后世事会拒答）。转述失败/无结果有兜底话术。

### 旅游类问题被答成天气：query 误加年月触发博查天气卡片（2026-08-13）
- **现象**：`如果我有一个周末的时间要去昆山玩你会推荐什么` 正确走 search，但答案通篇是昆山天气（阴转中雨/气温三十四…）。route 对、转述模型也没错——错在**检索 query**。
- **根因**：`_classify_rewrite` 提示词原有"若查询需要时间限定，一律用今天的年份"，工具模型见"周末"就把旅游问题当时效查询，产出 `2026年8月昆山周末旅游推荐景点`。而**"城市+年月"恰好命中博查天气预报卡片**：实测这条 query 只回 3 条、2 条昆山天气、1 条还是昆明（错城市）；去掉年月则回 6–7 条纯景点、0 天气。
- **修复两层**（均在 `app.py`）：
  1. **提示词治本**：把"需时间限定就加年份"收紧为**仅实时/时效信息（天气/行情/新闻/赛果/当日事件）才加年份**；对不随时间变化的信息（旅游景点/攻略/地理常识）**切勿加年月**。同时 search 判据显式纳入"旅游景点/去哪儿玩/好玩的地方/攻略/本地美食"，并注明"即便句中说'你会推荐什么'也走 search，勿误判 persona"（否则"你会推荐"会被当成请他发表见解 → persona，凭空编景点）。
  2. **确定性护栏兜底**：新增 `_strip_spurious_date(query, user_q)`——分类器返回 search query 后，若 `_freshness(query)==noLimit`（不含任何实时关键词）且其中的年份/日期**在用户原话 `user_q` 里没出现过**（即分类器臆加），就剥掉；用户自己打的年份（如「2026世界杯」）保留，实时类（天气→oneDay/新闻→oneWeek）整体不动。正则 `_SPURIOUS_DATE_RE` 同时匹配 `YYYY年[M月][D日]` 与**裸年份**，且**只认 19xx/20xx**（避开价格/型号等四位数）。
- **验证**：6 条旅游问法（昆山/北京/上海，含"你会推荐什么"框架）全部稳定 search 且 query 无年月；原例 E2E 转述给出亭林园/千灯古镇/顾园/周庄/歇马村/生态森林公园 + 石浦羊肉/昆山糕团等真实推荐，零天气。`route_test_200.py` 210 题 0/0/0 + 时钟 0/0 + 语音自检 0/0 无回归。备份 `app.py.bak_before_travel_date_strip_20260813_131354`。

### 「下一次人口普查」被裸年份「2026」带偏 + 护栏升级（2026-08-13）
- **现象**：`下一次人口普查是什么时候` → 答成「二六二六年将开展两次人口固定样本跟访调查」（route=search）。两处错：①内容是 **2026 年抽样跟访调查**而非**人口普查**（下一次全国普查其实是 2030 年第八次，每十年一次）；②年份被模型写成「二六二六」（应二〇二六）。
- **根因**：与旅游同一病根——`_classify_rewrite` 给 query 臆加了**裸年份「2026」**（`中国下一次人口普查时间 2026`），把博查导向 2026 抽样活动；且"2026"无「年」字，逃过了首版只匹配 `YYYY年` 的护栏。年份写错则是查询被带偏后模型的一次性笔误。
- **修复**：把 `_strip_spurious_date` 升级为**带 `user_q` 对照**——正则同时吃裸年份，凡"用户原话没提过"的 19xx/20xx 年份（含/不含「年」）在 noLimit query 里一律剥掉；用户自己打的年份保留。`_classify_rewrite` 调用点改传 `_strip_spurious_date(query, user_q)`。
- **收敛为单一收口点（2026-08-13，同日续）**：原来剥离只在 ④分类器分支内做，而 `route_query` 的 ②关键词快路径、③embedding 语义路由也会产出 search query（虽 `rewrite_query` 被指示不臆加年份、实测不注入，但缺防御）。改为**把 `_strip_spurious_date` 上提到 `route_query` 的每一条 search 返回**（②③④统一过一遍，`_classify_rewrite` 内部不再各自剥）。这样"用户没提过的年份绝不带进任何一条搜索"成为结构保证，而非依赖某一分支。三路径 E2E 验证：`下一次人口普查`/`昆山旅游`→无年份、`天气/汇率`→oneDay 原样、`最近新闻`→oneWeek、**`2026世界杯在哪举办`→保留「2026年」（用户自打）**。

- **验证**：`下一次人口普查是什么时候` → query 剥为 `中国下一次人口普查时间`，E2E 转述「自一九九〇年起每十年一次、第七次已于二〇二〇年完成、下一次当在二〇三〇年」——内容对、数字也对（笔误随根因消失）。`route_test_200.py` 新增 `DATE_STRIP`(7 例含裸年份/带年月/用户自打年份/天气新闻不动)断言，跑出「误加年份剥离」小节 0 不符；210 题 0/0/0 + 时钟/语音自检全绿。备份 `app.py.bak_before_bareyear_strip_20260813_133717`。

### 出处核验护栏：修「persona 把伪句坐实成《日知录·卷一》并编造引文」（2026-08-13）
- **现象**：`无民则无君这句话是在日知录里面的吗`（persona 路由）→ 答「是。《日知录·卷一》说："无民则无君。"……」。双重幻觉：①**顺从假前提**确认了一句并不存在于顾炎武著作的伪句；②**凭空编造卷次**「卷一」坐实出处。（"无民则无君"实为对《孟子·尽心下》"民为贵…君为轻"之意的后人化用，全库 6671 点 0 命中。）
- **根因**：让微调 persona 模型**凭记忆核验引文出处**根本不可靠。业界共识（见调研）：伪造引文的模型自报置信度平均 **0.91**，靠 prompt/置信度压不住——须**确定性核验**（把被问引文拿到自有语料做精确子串比对，生成前拦截假前提）。复现证实：干净上下文模型尚能答对，一旦有"前轮把该句当自己话"的 priming 就翻车坐实。
- **修复**（`app.py`，`_provenance_guard`）：新增三件——① `_kb_corpus()` 惰性把全库 `original+vernacular` 去标点(仅留汉字)拼成一个大串(279 万字，首个出处问句时构建一次)；② `_extract_quote()` 三档抽被问引文(引号内 / "X这句话…"前缀 / "说过X吗"后缀)；③ `_provenance_guard(user_q)`：**仅当**「出处核验问句(`出自/出处/见于/说过/在…里…吗/是…书篇卷` 等 + 疑问词)」且「高置信抽到引文(≥3 汉字)」且「全库子串查无该句」三者同时成立，才在 `_prepare` 非-meta persona 分支的 **prefix(最近 user 轮，模型最关注处)** 注入'无依据'指令。
- **关键设计——只撤假依据、绝不断言不存在**：KB 是**节选非全集**，"库里查不到"≠"他没写过"。注入措辞是「经检索你现存著作文本，未见"X"一语原文；不可编卷次/坐实《日知录》等出处、不可臆断出自《孟子》等他书、当如实说记不真切、有相近论述可分开简述」，**不说此句/此书不存在**。这样无论被问著作在不在库里都安全。**抽不准/语料没建起来/库中查到 → 一律不干预**（业界结论：假阳性率决定能否上线）。
- **验证**：离线——抽取 5/5 正确；`无民则无君` 4 种问法(含改写带"顾炎武")全触发；库中真实片段"风在天上山在地上"、纯书目问`《肇域志》是你写的吗`、普通 persona 问全部不触发；**全 210 题假阳性扫描 = 0**。E2E——干净 & priming 两场景均改口为「未找到原文、不敢坐实为《日知录》或任何一卷」**不再出现"卷一"**；对照组`天下兴亡匹夫有责是你说的吗`护栏不触发、模型自答「后人概括《日知录·正始》…原文'保天下者匹夫之贱与有责焉耳矣'」准确无误伤。线上 `/v1/chat/completions` 冒烟通过。备份 `app.py.bak_prov_20260813_140455`。

- **深验补漏：priming 绕过（2026-08-13 当日）**——「多验证下出处的问题」的 E2E 复现暴露初版护栏被**3 类问法绕过**、仍坐实伪句编卷次：① `那这句无民则无君是在你日知录**哪一卷**`→答"《日知录·卷九》…"；② `…说过无民则无君，**对吧**`→"我确实在《日知录·卷九》中提出…"；③ `无民则无君这句在日知录**卷一还是卷二**`→"卷一。《日知录·卷一·君道》说…"。**两处根因**：(a) `_PROV_Q_CUE` 只认 `吗/么/是不是/？`，漏了**追认(对吧/对不对/是吧)、选择(还是)、指认卷次(哪一卷/哪本)**；(b) `_extract_quote` 只会抓"X**这句**"(引文在前)，抓不到"**这句**X"(引文在后，如"那这句无民则无君")。**修复**：Q_CUE 增 `对吧|对不对|是吧|还是|哪`；新增 `_QUOTE_MARK_THEN`(标记在前引文在后，负向前瞻排除"这句话是你说的"这类非引文)＋尾部追认词剥离(`对吧/呢/吧`)。**验证**：抽取 10/10、深验 PART A 26 题 0 不符预期、3 个 priming 全部改为如实否认(线上 `/v1/chat/completions` 实测 priming-A→"未见'无民则无君'一语原文，无法确认它出自《日知录》哪一卷")；对照真句`保天下者…`仍准确作答不误伤；**全 210 题假阳性再扫 = 0**、路由/时钟/语音自检/年份剥离全回归绿。回归题库 `route_test_200.py` 的 `PROV_FIRE` 已补 3 条 priming 问法。备份 `app.py.bak_prov_priming_20260813`。
- **已知残余局限**：被问句若**恰好作为问答/讨论文本出现在语料里**(如后世名句"师夷长技以制夷"/"先天下之忧而忧"/"知行合一")，护栏视作"库中有"→不触发(交常规 RAG)。实测这类模型多能自纠("师夷长技以制夷…出自魏源《海国图志》，不是我的原话")，属可接受残余；若日后发现此类被坐实，再考虑把"命中位置是否落在 `original`(顾原文) vs 问答讨论文本"纳入判定。

### 卷次感知检索：修「某卷第一句/开篇/讲什么」答不出且杜撰卷内容（2026-08-14）
- **现象**：`卷的第一句话是什么` / `日知录第一卷讲了什么`（persona 路由、确实走了 RAG）→ 泛泛而谈或**编造卷内容**。查昨日聊天记录，`日知录的开头`被答成「卷一从君开始／君，臣民统名也／卷一·君道／无民则无君」并在 ~10 轮里滚雪球——**100% 杜撰**：日知录卷一实为**《易》/周易**（○三易、重卦不始文王、朱子周易本义、互体…），全库 0 命中"臣民统名""无民则无君"。出处核验护栏**不拦这类**（`日知录的开头是什么`不是"某句是不是出自"的出处核验问句）。
- **根因**：**位置/结构型问句**（第一句、开篇、第一条、某卷讲什么）无法由**语义相似召回**服务——它问的是**次序/结构**而非语义，模型拿不到确定性锚点便顺势编造。但 KB 里**次序信息是可恢复的**：`point-id = 成书顺序`，同卷 id 连续升序（卷一 id 1~78）。
- **方案——卷次感知检索 `_juan_aware`（命中即用真实卷内容确定性锚定）**：①`_juan_work` 判被问著作（**仅这两部 src 带卷次**：日知录 32 卷、日知录之馀 4 卷；其余音学五书/诗本音/古音表等无卷次）；②`_JUAN_FIRST`(开篇/第一句/第一条…) vs `_JUAN_OVERVIEW`(讲什么/内容/主旨…)判问型；③`_cn2int`/`_int2cn` 解析卷次（一~三十二、阿拉伯数字、十/十三/二十七 等），未指卷次且是开篇型→默认卷一（全书开篇）；④`_juan_points` 取该卷全部点**按 point-id 升序**：**开篇型**取 id-min 首条作权威 ctx＋prefix（"按成书顺序确定性定位"）；**概览型**取前 12 真实条目作 ctx 令模型据实概括。命中则**优先于出处护栏**（真实内容已锚定，避免指令打架），未命中→返回 None 回落普通 RAG。
- **两书 src 结构不同（实现要点）**：日知录正编 src **扁平** `日知录·卷N`（2265 点）；日知录之馀 src **三级** `日知录之馀·卷N·条目名`（620 点）。故 `_juan_points` 按 `work` 过滤后再用**边界安全的卷前缀切分**（`base` 或 `base+"·"` 开头），避免"卷二"误吞"卷二十"。
- **验证**：纯函数单测（`_cn2int`11/11、`_int2cn`往返 9/9、归属/线索正则全对）；线上 `/v1/chat/completions` 实测——「日知录卷一的第一句」→**○三易…**真实原文（昨日杜撰的"君道/臣民统名"清零）、「卷一讲了什么」→《周易》经学考辨、「之馀卷二讲什么」→货币/赋税/民生（合真实"禁销金银/禁铜"）。回归题库 `route_test_200.py` 新增 `JUAN_FIRST/JUAN_OVER/JUAN_NONE` 三组共 11 题（含反杜撰断言＋之馀三级 src 切分＋无卷次著作回落），部署后容器内**全 210 路由 0 假阳/假阴、全部子回归绿**。备份 `app.py.bak_before_juanaware_20260814`。
- **补漏：越界卷次纠正（2026-08-14 生产实测发现）**——逐条打生产时发现 `日知录第三十三卷讲什么`（日知录仅 32 卷）被**言之凿凿**答成"讨论古音/韵部/反切"（实为《音学五书》内容被安到不存在的卷三十三）。根因：卷次感知对越界卷次按设计"不干预、回落普通 RAG"，但回落后 persona 仍顺假前提编造——**存在的卷已锚定，问不存在的卷时防线是空的**。修：`_juan_aware` 里把"越界"从 `return None` 改为**确定性纠正**——识别到被问著作＋卷次线索＋卷次 `<1 或 >maxj`（日知录 32/之馀 4，硬事实）时，返回 `(ctx, prefix)`：ctx=`【卷次核验】《X》共 N 卷，并无第 M 卷`，prefix 令其如实说明本书实际卷数、**不得为不存在的卷杜撰内容/原文/主旨、不得把《音学五书》等别书内容安进来**。零假阳性风险（卷数是常量）。线上实测：卷三十三→"《日知录》没有第三十三卷，全书共三十二卷…不能据此杜撰内容"；之馀卷五→"《日知录之馀》只到卷四…也不能同《音学五书》混在一起"；真实卷次（卷十三等）不受影响。回归题库补 `JUAN_OOR` 3 题（校验 ctx 含"并无第…卷"），全绿。备份 `app.py.bak_before_juan_oor_20260814`。

### ASR 噪声/静音幻听防线：修「无人说话却凭空作答」（2026-08-14）
- **现象**——生产日志见 `user_q=none`/`<spk2>` 及 `顾炎武亭林先生黄宗羲王夫之方以智傅山` 等，均触发一段幻答并推给 UE；"君道"杜撰的源头亦在此。
- **根因（两种失效模式）**：①**哨兵/标签**——FireRedASR2 无有效内容时吐 `<spk2>`/字面 `none`，非空串，旧 `if not question` 拦不住 → `rewrite_query` 把它当"最新问题"结合记忆**脑补出全新问题并作答**；②**静音幻听**——遇静音/无语音会"脑补"出**一句固定的明清学者人名串**（顾炎武·亭林·先生·宁人·黄宗羲·王夫之·方以智·傅山…含真实汉字、无标签哨兵，文本实词过滤判不出）。②是 ASR 模型通病（Whisper 同类"Thank you for watching"），学界共识（arXiv 2501.11378 / faster-whisper）：**VAD/能量门是首选前置手段，输出端已知幻听短语黑名单是唯一可靠兜底**；FireRedASR2 跑在 Xinference 内，够不到其 `no_speech_threshold`/`condition_on_previous_text` 解码旋钮，故只能用"音频层能量门 + 文本层黑名单"两杠杆。
- **方案（分层防御，三层）**：①**能量门 `_audio_too_quiet`**（`/voice_in` 喂 ASR 之前）——`wave`+`audioop.rms` 算上传 WAV 的 RMS，`< VOICE_MIN_RMS`(默 200) 即判静音直接拒、根本不喂 ASR（实测真人语音 RMS≥4600、纯静音 0/低噪≤175，**20x 余量**几乎不误杀；无 audioop/解析失败 **fail-open** 放行绝不误杀真语音）；②**幻听签名黑名单 `_is_asr_halluc`**——拦能量门漏掉的"嘈杂但无语音→裸人名串"：以'顾炎武'起、由≥2 个固定人名(+的/文集等连接)堆成、去人名+连接后**一无所剩**、且**无任何提问/动词线索**（有 `什么/谁/讲/评价/关系…` 一律放行真问句）；③**哨兵/标签过滤 `_clean_asr_text`+`_is_asr_noise`**——剥 `<spk2>` 等标签、拒 `none` 等哨兵词、拒无中英实词。②③并入 `_is_asr_noise`，`/voice_in` 与 `rewrite_query` 两处入口共用 → 噪声段**一律不作答/不进记忆/不推 UE**。
- **验证**：单测——幻听串 5 条全判噪声、真问句(顾炎武是谁/亭林文集讲什么/单名"顾炎武"…)6 条零误杀、静音 3 条全拦、类语音 1 条放行（`audioop=True`，容器 py3.11）；线上——纯静音/0.5s/低噪 amp150 打 `/voice_in` 均 `note=noise_asr`、无 answer/audio、日志见 `silence gated rms=0/86 < 200`、**无 bot 广播、memory turns_in_window=0**（此前同一静音会推幻答给 UE）。回归 210 题 0/0/0 全绿。env `VOICE_MIN_RMS`(默 200，≤0 关能量门)。备份 `app.py.bak_before_silence_gate_20260814`。


### 集成点与端点覆盖
路由集成在 `_prepare`（返回 5 元组 `(conv,user_q,canned,route,query)`）→ `chat_once`/流式 `chat` 按 route 分流。故 **`/v1/chat/completions`（流+非流）、`/voice_chat`、`/voice_in`（UE 语音）全部**自动获得联网能力，无需各端点改动。

### 相关 env（容器可覆盖）
`WEB_SEARCH_ENABLE`(默1)、`BOCHA_KEY`(默 `<BOCHA_API_KEY>`)、`BOCHA_URL`、`WEB_COUNT`(10)、`WEB_USE_N`(6，喂转述模型条数)、`SEM_ROUTE_ENABLE`(默1)、`SEM_ROUTE_MARGIN`(默**0.10**)。容器须带 `-e BOCHA_KEY=…`；网关容器有完整外网出口（实测 bochaai 通）。`/health` 新增 `web_search` 字段。

### 已验证（2026-08-03）
- 天气/国际时政/汇率均正确走 search 并第一人称转述带真实数据；"你是谁/匹夫有责/你对当今空谈之风"正确留 persona。
- 200 题级联压测 0 假阳性 0 假阴性、免LLM 68%。
- 备份：`app.py.bak_semrouter_20260803_115411`、镜像 `guyanwu-gateway:bak-semrouter-20260803_115411`（联网搜索加入前另有 `*_beforewebsearch_*`/`*_routefix_*` 系列）。
- **重建须带** `-e BOCHA_KEY=…`（其余 env 同第七节）；标定/压测脚本需 `docker cp` 进容器再 `docker exec … python /app/xx.py`（因 import route_test_200 取题库）。

### 追问改写补全 + 当前日期注入 + 上下文 ASR 纠错（2026-08-05）
三个针对"多轮 + 语音"链路的修复，均只动网关 `app.py`（COPY 进镜像，改后须 build+recreate）：

**① search 分支补追问改写**：原来只有 **persona 分支**走 `rewrite_query`（消解指代），`route_query` 的 ① 关键词快路径与 ② embedding 语义路由把 **search 的 query 原样**丢博查——追问"它有哪些学院/学费多少"缺主语 → 博查搜空。现两处 search 也走 `rewrite_query`（无历史则原样，命中 embed 缓存），persona/search 对齐。实测（先问"介绍昆山杜克大学"）："它在哪个城市"→`昆山杜克大学 所在城市`、"有哪些学院"→`昆山杜克大学有哪些学院`。

**② 注入当前日期**：改写/路由提示词原来不含"今天几号"，qwen3.6 给 search query 加年份时按训练期臆造"2024"（实际 2026）。新增 `_today_str()`（`time.strftime("%Y年%m月%d日")`）注入 `_classify_rewrite` prompt，并令"时间限定一律用今天年份、勿臆造或沿用旧年份"。实测"学费多少"→`昆山杜克大学2026年学费标准`。

**③ 上下文 ASR 纠错（GER，拼音/Metaphone 音素增强）**：语音转写的同音/近音误听（困山读客→昆山杜克、雪飞→学费），STT 端热词偏置（decode 时，治首轮）盖不住的残留，在网关加 `correct_asr()` 兜底——**仅当有对话历史/摘要时**（首轮仍靠热词），用 qwen3.6 结合**对话历史 + 领域词表 `ASR_FIX_TERMS` + 1-best 音素线索**纠正明显误听；**护栏**：输出为空 / 长度比原文不在 0.5~1.8 / 含元话语（"抱歉/我是/换行解释"）一律回退原文，防过度纠正。集成在 `_prepare` 路由前，把 `user_q` 替换为纠正版 → 路由/RAG/答复/博查**全用**纠正后文本。
- **音素线索按语言分流（`_phonetic`）**：中文→**拼音**（`pypinyin`，Dockerfile `pypinyin==0.53.0`）；英文→**Double Metaphone 逐词发音码**（`Metaphone==0.6`，形如 `kunshine=KNXN`）。修的是"英文那行拼音退化无用"——pypinyin 遇英文原样吐字母，等于没给音近线索；Metaphone 让 `kunshine`/`kunshan` 都编码成 `KNXN`、`tuwition`/`tuition` 都 `TXN`，模型据此判"听起来一样→误听"。**英文实测（带上下文，2026-08-05）**：`duke kunshine`/`duke coonshan`/`duke can shan`→`kunshan`、`tuwition`→`tuition`、`dook kunshan`→`Duke Kunshan`；正确句（`...at dku`、`how far is it from shanghai`）与首轮无上下文均不误改。中文 `困山读客大学的雪飞多少`→`昆山杜克大学的学费多少` 行为不变。**注**：STT 偏置路径输出统一小写（`stt_server.py:51` `.lower()`），英文专名大小写由 `correct_asr` 还原。
- **研究依据**：GER 最佳实践＝喂 N-best + 用对话上下文 + **拼音音素线索防过度纠正** + 长度护栏防幻觉。但对**自回归/LLM 解码型 ASR（FireRedASR2-LLM 属此类）纯文本 GER 收益有限**，真信号在拼音与 N-best；领域专名首选杠杆仍是**热词**。故本次只做"上下文能推断的残留同音字"，**N-best（须改 STT 吐 top-k）暂未做**，留作现场不足时的下一步。
- **实测**：`困山读客大学的雪飞多少`→纠正`昆山杜克大学的学费多少`→博查`昆山杜克大学2026年学费标准`；"有哪些学院"（本就对）不误改；首轮无上下文不臆改。
- **env**：`ASR_FIX_ENABLE`(默1)、`ASR_FIX_TERMS`(领域词表，顿号分隔)。**含英文专名(2026-08-05)**：词表已加 `昆山杜克大学、杜克大学、Duke Kunshan University、Duke Kunshan、DKU`，双语访客说英文名/缩写时也能纠（同步加进 STT 端热词 `STT_HOTWORDS`，见 06；实测 `duke kunshine`→`duke kunshan`、`DK U`→`DKU`）。
- **备份/回滚**：`app.py.bak_searchrewrite_20260805_193736`/`bak_injectdate_20260805_194508`/`bak_asrfix_20260805_195107`；镜像 `guyanwu-gateway:bak-searchrewrite-20260805`（①前）、`bak-asrfix-20260805`（③前，已含①②+日期）。

### 权威/一手来源优先重排 + 软时效转述（2026-08-05）

> 一类问题：博查常把 SEO/留学中介聚合站（compassedu、xdf、职教招生网…）排在**官方一手来源之前**，而聚合页多带**过时数字**——对**逐年变动的事实**（学费/价格/排名/招生政策/费用）最严重。实例"昆山杜克大学学费"被聚合站的去年 19 万淹没。通用修复（非 DKU 专项补丁），只动 `app.py` 的 search 分支。

- **关键杠杆**：`web_search` 已抓 `WEB_COUNT=10` 条，但 `web_answer` 只喂 `results[:WEB_USE_N]`(6) 给转述模型。在切片**之前**插入一次"权威源稳定前移"（`_rerank_authoritative`），把排在 6~10 位的官网浮进 6 条窗口并顶到 `[1]`。
- **权威判定**（`_is_authoritative`/`_host`，纯 stdlib `urllib.parse`）：host 命中 `WEB_AUTH_TLDS`（默认 `.edu,.gov,.mil,.edu.cn,.gov.cn,.ac.cn,.edu.hk,.gov.hk,.int`，**每项带前导 `.` 故 `endswith` 按标签边界匹配、不会误命中 `foo.mededu`**）或落在 `WEB_AUTH_DOMAINS` 允许清单（域或子域，默认空）。`dukekunshan.edu.cn` 由 `.edu.cn` 命中，无需专项。
- **稳定分区**：`[权威] + [其余]`，两组内部各保留博查相关性次序（只把权威桶抬到聚合桶之上）。**无权威源→原样返回(fail-soft)**、行为与改前逐字等价。
- **证据标注**：每条证据行加权威标签（zh `〔官方〕`/en `[OFFICIAL]`）并保留日期，与标签同处一行，供转述模型权衡"权威+时效"。
- **转述提示强化**（zh+en 各追加一句）：数字冲突时（尤其学费/价格/排名/政策等逐年更易者）以〔官方〕来源 + 日期最新者为准报最新值；若仅有聚合来源则点明"此数或非最新、仅供参考"。
- **软时效（明确不动 `_freshness`）**：**不**给"逐年变动"类加硬 freshness 过滤——博查 freshness 是服务端硬截断，官网页 `datePublished` 可能早于任何年度窗口，硬过滤会把要浮上来的官网页直接删掉（更糟、违反 fail-soft）。这是**排序/信任**问题非**抓取时效**问题，由重排 + date-aware 转述解决，日期只作软信号。`_freshness` 的 oneDay/oneWeek（天气/行情/新闻）保持不变。
- **env**：`WEB_AUTH_RERANK`(默1，置 0 完全回到改前行为)、`WEB_AUTH_TLDS`、`WEB_AUTH_DOMAINS`。
- **实测（2026-08-05，容器内直调）**：①`昆山杜克大学 本科 学费 每年`——官网 `dukekunshan.edu.cn` 原在第 6，重排后顶到 `[1]`，转述改为先引"校方所布"的官方口径（而非聚合站数字）。②`WEB_AUTH_RERANK=0`——排序逐字不变、`has_auth=False`。③天气查询——`.gov` 气象台被前移为净正、答当日数据正常。④persona 路由不受影响（`天下兴亡`→persona、`昆山杜克大学学费`→search）。
- **⚠️ 残余局限（现场须知）**：重排只能对**博查已返回**的结果排序。对"昆山杜克大学2026年学费"，博查前 10 条**根本不含 DKU 官网**（官网 21 万在 `admissions.dukekunshan.edu.cn/undergrad-tuition-adjustment-2026/` 一页，博查未收录进结果），故重排无官方可浮——此时转述已改为**如实报聚合数字 + 点明"或非官方最新、供参考"**（较改前"直接断言 19 万"是改进），但**给不出 21 万**。真要拿到该页 21 万须上 v2 档"直接抓官网正文抽数字"（本次按用户决定不做，见下）。
- **v2（暂不做，默认关）**：当证据里有官方源但 snippet 未含具体数字、或官网未被博查收录时，抓取单个 top 官方 URL 正文抽数字。权衡：语音轮 +1~3s、抗爬/JS 渲染脆弱、想稳需 bs4/readability 违反"无重依赖"。留作现场不足时的下一步，须 env 门控 `WEB_FETCH_AUTH=0`。
- **备份/回滚**：`app.py.bak_websearchauth_20260805`、镜像 `guyanwu-gateway:bak-websearchauth-20260805`（本次改动前）。

### 关键词路由收窄：把 `CUR_KW` 从"决策边界"降级为"加速器"（2026-08-11）

**问题**：闲聊/寒暄（"今天过得开心吗""今天心情好吗"）**只含时间词、不含"你/您/先生"**，被 ① 关键词快路径 `CUR_KW` 硬判 search → 联网搜出无关碎语。根因是 `CUR_KW` 里混进了**一整行纯时间词**（今天/今日/现在/目前/此刻/最新/近日/近来/近期/当前/本周/本月/今年/昨天/昨日/明天/实时/直播/截至）——时间词只是修饰、本身不代表要现世数据（"今天天气"要搜是因"天气"而非"今天"），而寒暄爱带时间词故被误触。

**方案**（web 调研：Adaptive RAG=便宜分类器前置 + 只把多跳丢 agentic；全 agentic 对单跳低延迟问答是 pure waste）：把 ① 关键词层定位为**加速器、非决策边界**——
- **删 `CUR_KW` 整行纯时间词**，再删跨类词（多少钱/价格/报价/排名/排行榜/物价/销量/指数/上市/发布会——人设/闲聊也会用，如"你在思想家里排名第几"），只留**铁定无歧义的现世名词**（天气/气温/股价/汇率/油价/新闻/时政/比分/票房/热搜…）。真要数据的照旧秒判 search；只带时间词或跨类词的，安全落到 ② 语义路由 + ③ LLM 分类器（两层已验证可靠，删词只会略慢、绝不误判）。
- `SEED_PERSONA` 补 **4 条寒暄/情感种子**（措辞与测试题错开）——原 20 条全书面治学话，导致闲聊在嵌入空间偏 search。
- `_classify_rewrite` 分类器 prompt 补"与他寒暄/问候/问心境近况（最近怎么样/今天过得开心吗/累不累）一律 persona、无需查现世数据"。
- `_freshness()` 仍用时间词给搜索定时效档，不受影响。

**回归**：压测扩到 **210 题**（`route_test_200.py` 加"陷阱2·闲聊寒暄"10 条）复跑 **0 假阳性 0 假阴性 0 错误**；端到端：最近怎么样/今天过得开心吗→persona 人设内答、天气/油价/最新新闻→search、学费→dku、天下兴亡→persona。备份 `app.py.bak_before_curkw_timeword_20260811_171745`、`app.py.bak_before_curkw_narrow_20260811_173820`。

### 事实型问答一致性四连修（2026-08-12）

**问题**："岳飞是谁"时对时乱、"顾炎武母亲死因"换问法时对时错。**全新会话（无历史无摘要）即复现，故主因非上下文压缩**。真因四条：① persona 生成 `temperature=0.7` 对事实题是**有害随机**（Vectara 实测 0.7 措辞波动明显放大；Qwen3 基准幻觉率 T0.3→0.9 由 22%→72%）；② KB **无"岳飞"资料** → 检索全是顾炎武自己的 chunk → 模型靠参数记忆高温自由发挥 → 偶乱；③ KB 里**两位母亲**并存（嗣母王氏绝食殉国 / 生母何氏城破受伤、未死于此），"母亲"类问法**同时召回两条** → 模型缝合（把何氏说成绝食而死）；④ 低置信问法落 ③ LLM 分类器/`rewrite_query`，把"母亲"臆改成"母亲**何氏**"（semantic drift，与旧日期臆造同类）。

**方案**（web 核验为事实型 RAG 最佳实践：低温 0–0.2 + grounding + abstention + 约束改写防注入）四处改：
- **#1 降温**：`chat_once` 默认 + `ChatReq.temperature` 默认 **0.7→0.2**（语音链路 + API 入口都降）。
- **#2 约束改写**：`rewrite_query` + `_classify_rewrite` 两处 prompt 加"只做指代消解与主语补全、忠于原意，**不得臆加原问未出现的人名/字号/年份/地名等具体词**"。
- **#3 两母消歧**：`SYS`/`SYS_EN` 显式区分——嗣母王氏（养母）国变后绝食殉国、遗命"无仕二姓"；生母何氏城破时右臂受伤、**并未因此身亡**，二者切不可混同。
- **#4 KB 外兜底**：`SYS`/`SYS_EN` 加 grounding+abstention——参考资料无某人某事则据一贯所知如实简答、宁可坦言所知有限，也不臆造或张冠李戴/缝合。

**回归/验证**：route_test **210 题 0/0/0** 无回归；#2 生效（"你母亲的死因"改写不再注入"何氏"）；#1 生效（岳飞 3 次稳定正确、"你娘为什么去世"两次逐字一致；天下兴亡→persona、英文问→英文答、学费→dku 21 万均无回归）。**残留**：纯歧义问法"顾炎武的母亲怎么死的"（未指明哪位母亲）偶仍缝合（检索同时召回两条、低温 0.2 非 0 压不到零）；指明的问法已全稳。彻底根治需检索层只取一位母亲或加专用 QA 卡（记账未做）。备份 `app.py.bak_before_factual_consistency_20260812_144750`。

## 十一、中英双语支持（英文提问→英文答，2026-08-03）

> 需求：英文访客用英文提问要得到**英文**回答，中文提问仍**中文**回答，同一会话可自由切换，且**中文链路零回归**。采用**跨语言 RAG**（不新增英文库/英文模型，微调 `guyanwu` 是多语言基座上的薄 LoRA，本就能用英文答人设题）。

### 语言识别（脚本判定，零延迟）
`detect_lang(text)`：文本含 CJK(`[一-鿿]`)→`zh`；纯拉丁无 CJK→`en`；否则默认 `zh`。因 FireRedASR2 是**转写非翻译**，ASR 出的文本文字=说话所用语言，故对 ASR 文本判定即等于判说话人语言。无模型调用、零延迟、偏向中文（任何 CJK 都算中文，混输安全）。

### 双向语言保证
| 输入 | 人设 system | 输出清洗 |
|---|---|---|
| zh | `SYS`（中文人设） | `zh_only()` 删残留英文（原逻辑） |
| en | `SYS_EN`（英文人设，结尾硬约束"respond ONLY in English"） | **跳过 `zh_only`**，只 `strip_md`（否则英文答会被删光） |

- `clean(t, lang)`：`strip_md` 后，`lang!="en"` 才 `zh_only`。
- `_prepare` 返回 **6 元组** `(conv,user_q,canned,route,query,lang)`：算 `lang=detect_lang(user_q)`、按 lang 选 `SYS_EN/SYS`、重置话术/摘要注入头也按 lang 出中/英。`chat_once`、流式 `chat`、`web_answer`（博查转述亦分中英人设与兜底话术）全线程 `lang`。**中文路径逐字不变=零回归。**

### 英文回答语言锚点：修「英文问被整段中文作答」（2026-08-12）
**问题**：英文提问（如 "can you tell me one of your famous quote"）经 persona 路径后**整段中文作答**。`_prepare` 判定完全正确（`lang=en`、`SYS_EN`、`route=persona`、无历史），dcorrect 不动英文；直连模型（仅 `SYS_EN`）也确能英文答。差异只在 **RAG 证据块**：跨语言检索把一大段**古文【参考资料】拼到 `SYS_EN` 结尾**（此题路由把 query 译成中文 `顾炎武的一句名言是什么`，召回《日知录·序》等约 2900 字中文），微调模型强中文先验被这段结尾中文块盖过，无视 `SYS_EN` 的 "respond ONLY in English"。

**定位（实测三对照）**：① 真实端点 temp0.2 → 纯中文；② 直连模型 `SYS_EN`（无/带英文 query 的轻量 ctx）→ 英文；③ 复现 `_prepare` 精确 conv（`SYS_EN`+中文重 ctx）→ 纯中文。⇒ 是**结尾中文块淹没指令**，非温度/非 dcorrect/非历史。

**方案**：语言锚点必须贴到**最近的 user 轮**（模型最关注的生成点处）。实测 **加在 `system` 尾部无效**（被前面的大段中文块淹没），**加到 user 文本前有效**。仅改 `conv` 内最后一条 user 文本、**不动返回的 `user_q`**（历史/记忆仍存访客纯净原文），中文路径完全不进此分支：
```python
conv = [{"role":"system","content":sys_full}] + MEM["hist"] + [{"role":"user","content":user_q}]
if lang == "en":
    conv[-1] = {"role":"user","content":
        "[Reply in English only. You may quote at most one short Chinese phrase, "
        "immediately followed by its English translation.] " + user_q}
```
允许「引一句原文+即时英译」以保真（如 `"行己有耻" is one of my most important phrases…`）。

**回归/验证（重建镜像后活体 E2E）**：英文 persona 4 问全英文（除引句 4 个汉字即时翻译，符合预期）；中文 persona 4 问全中文**零回归**；**中文历史下切英文提问**→英文（锚点在中文历史下仍生效，0 汉字）；英文 **search**（上海天气）、英文 **dku**（学费）转述均英文（0 汉字）；#3 两母消歧中英文均保持。dcorrect 单测 24/24 PASS。备份镜像沿用上次；本次仅 `_prepare` 尾部 6 行增量。

### 英文 TTS = 跨语种自举（关键）
难点：GPT-SoVITS v2/v4 的英文**绕过 BERT 韵律**；且用顾炎武**中文参考音**合英文，模型照中文说话人节奏读英文，像"一字一顿念英文"，连贯/重读差。官方文档另证 **v3/v4 合成更偏参考音而非训练集风格**→直接用 v4 跨语种反而英文更中式更平。
**解法**：把用顾炎武音色跨语种合出的**一句英文**回喂作**英文参考音**（`prompt_lang=en`）——参考音本身是英语（有英文韵律）、音色又源自顾炎武，再叠加 v4"更偏参考音"特性放大。英文的重读/连读/句调显著改善，兼保几分顾炎武音色。
- 参考音固化：`voice_test/guyanwu_en_ref_9s.wav`(9s，须3-10s故裁到9s并重 ASR 让 `prompt_text` 严格对齐) + `guyanwu_en_ref_9s.txt`；来源留底 `guyanwu_en_ref_source_v2_en_1.wav`。
- 网关 `tts_wav` 按 `detect_lang(答案)` 分流（单实例，ref/lang 都是请求级参数）：
  - 中文 → 中文参考音 + `prompt_lang=zh` + 语速 `GSV_SPEED`(1.2)
  - 英文 → 英文参考音 + `prompt_lang=en` + `text_split_method=cut4` + 语速 `GSV_EN_SPEED`(1.0，英文 1.2 太快) + `fragment_interval=0.35`
- 新增 env：`GSV_EN_REF_AUDIO / GSV_EN_REF_TEXT / GSV_EN_SPEED / GSV_EN_SPLIT / GSV_EN_FRAG`。
- 因分流在 `tts_wav` 内按答案文字自动判，`/voice_chat`、`/voice_in`（UE 语音）**全部端点自动获得**，无需各端点改动。

### TTS 版本：v2 → v4（48kHz）
选版历程：v2+C(cut4/速度1.0)英文可用但韵律弱 → v4 直合英文反更差(见上文档结论) → 英文参考音自举是关键杠杆 → **定 v4 + 英文参考音**。中文克隆经听感确认过关。切换见 06§三。⚠️ v4 输出 **48kHz**（v2 32kHz），下游 UE/wav2lip 需吃 48kHz；兜底可在网关重采样回 32kHz。

### 已验证（2026-08-03）
- 英文 /voice_chat：英文人设答（自称 Gu Yanwu、born in 1613…），48kHz，音频回环 ASR 逐字可懂；中文 /voice_chat：中文人设答，48kHz。漂移测试（英↔英、中↔中、混输→中、中英联网搜索、5 轮同会话切语言含跨语指代改写）均无漂移。
- 备份：`app.py.bak_en_20260803_194833`（加英文支持前）、`app.py.bak_v4entts_20260803_211952`（英文 TTS 分流前）、镜像 `guyanwu-gateway:bak-v4entts-*`；TTS 配置 `tts_infer.yaml.bak_v2_20260803_211537`。

### `correct_asr` 语言护栏：纠错绝不改变语言（2026-08-12）

**问题**：同一会话里一直中文、**突然改用英文提问，却仍被中文作答**。根因在 ASR 同音纠错 `correct_asr`（qwen3.6 用中文史料+领域词+拼音提示修同音错字，仅在有历史/摘要时才跑）：面对短英文（如 "hi"）它会**顺手"纠"成中文**（"hi"→"你好"）；`_prepare` 随后按纠错结果 `detect_lang` → 判成 zh → 走 `SYS`/中文 clean/中文 TTS。是**随机性危害**（qwen3.6 非确定，不是每次都译，故偶发）。

**方案**：在 `correct_asr` 已有的"元词护栏"后加**语言护栏**——纠错结果若 `detect_lang(s) != lang`（入参原语言）直接 `return text` 丢弃纠错，只允许**同语言内**的同音修正：

```python
if any(w in s for w in ("抱歉", "无法", "对不起", "我是", "\n")):
    return text
if detect_lang(s) != lang:
    return text   # 纠错绝不改变语言(防把英文问句译成中文, 反之亦然); 只修同音错字
```

**验证**：monkeypatch 强制 `correct_asr` 输出"你好"→被护栏 revert 回原英文；同语言纠错（中→中错字修正）保留；`_prepare` 对"中文历史里的英文问句"产出 `lang=en`；route_test 210 题 0/0/0 无回归。备份 `app.py.bak_before_asrlangguard_20260812`（改动前）。

## 十二、昆山杜克大学（DKU）分层混合接入（2026-08-05）

> 需求：把「昆山杜克大学」官网信息接进网关。评审两处已证缺口：①**博查覆盖盲区**——问"昆山杜克大学2026年学费"，博查前 10 条根本不含官网（官网 21 万在 `admissions.dukekunshan.edu.cn` 页），权威重排救不了没返回的页 → 只能报聚合站过时"19 万"；②描述类（介绍/院系/校区）靠博查零散抓取，覆盖与延迟都差。
> **评审结论（研究共识 + 本系统实况）**：纯"抓全站建库"非最优——建库头号失效是**过时**，而学费/截止/政策等*逐年变动*的事实正是刚在联网分支修好的那类，冻进静态库会**重新引入**已解决的问题。故采**按内容易变性分层的混合**：稳定内容进独立静态库、易变数字按需直抓官网。用户已定：架构＝分层混合；抓取范围＝**自动化 sitemap 发现 + URL 模式过滤**（不逐页人工选定）。

### 稳定内容 RAG 层 —— 爬虫 `crawl_dku.py` + 独立集合 `dku`
- **脚本** `/opt/guyanwu/voice_test/crawl_dku.py`（宿主直连 `127.0.0.1:6333`/`9998`，纯 `requests`+`re`，风格对齐 `index_corpus_v2.py`，无重依赖）。
- **发现（零逐页人工）**：逐子域取 `sitemap.xml`（WordPress/Yoast，sitemap index→子 sitemap→页 URL），正则抽 `<loc>` 递归展开；缺失则回退主页浅层链接跟进。默认子域 `www,admissions`（`DKU_SUBDOMAINS`；library 多为 new-books/blog 噪声，默认不含）。
- **URL 过滤**：黑名单丢频变/无正文子 sitemap（`news|events|story|jet-menu|jet-popup|category|post_tag`）与页 URL（`/news/`、日期戳 `/20\d\d/`、`?`、二进制资源）。env `DKU_SUBMAP_EXCLUDE`/`DKU_URL_EXCLUDE`。
- **抽正文**：`<main>`/`<article>` 优先（admissions 站有，含费用表），否则整页；**编码坑必修** `r.encoding = r.apparent_encoding`（否则 latin-1 中文乱码）。
- **通用去样板（关键）**：导航巨型菜单/页脚在每页重复 → **按子域做跨页行频统计**，出现在 ≥`DKU_BOILER_MINPAGES`(默 **6**) 个不同页的行判为样板剔除，站点无关。**坑**：起初用比例阈值（40%）失效——www 多为 `<article>` bio 页（advisory-board ×102、leadership ×49）本无导航、把比例稀释成 0 → 改**绝对页数**阈值。实测 www 样板 180 行、chunk 896→465、www/about 431→136。
- **分类/分块/入库**：`category`=子域+首路径段（`admissions/why-duke-kunshan`、`www/about`），写进 payload 便于溯源；~1000 字/块、120 重叠、embed 截断 1500；payload `{text,title,url,category,content_hash,fetched_at,source:"dku_web"}`；全量重建独立集合 `dku`（dim 4096, Cosine，与 `guyanwu` 互不影响），批量 16 upsert。
- **v1 建库结果**：`dku` 集合 **465 点** green，抽查 tuition 表/校情介绍/FAQ 检索正确。

### 易变数字层 —— 按需直抓官网白名单（`app.py`，env 门控）
- 命中**易变子问题**（`_dku_volatile`：学费/费用/奖学金/截止/申请/录取/排名/tuition/fee/scholarship/deadline/admission/ranking，env `DKU_VOLATILE_KW`）且 `DKU_FETCH_ENABLE`(默1) → 对 `DKU_FETCH_URLS`（默 `admissions.dukekunshan.edu.cn/tuition-chinese-students/`）逐个 `requests.get(timeout=4)`（同款编码修复 + main/article 抽正文），作**最高优先 〔官方〕证据**并入 `dku_answer`；逐页 fail-soft，超时/异常忽略。**不入静态库**（防过时）。

### 路由 —— 新增第三类 `dku`
今天路由 persona/search 两类，新增 `dku`：
- **① DKU 关键词快路径（主力）**：`route_query` 顶部**先做一次 `rewrite_query`**（有历史才触发 LLM，消解"它的学费"→补主语），再以 `DKU_HINT`（`昆山杜克|杜克昆山|Duke Kunshan|dukekunshan|DKU|EVC|VCAA`）匹配**原问或改写后**任一命中 → `dku`。这一步让**多轮指代**（"介绍昆山杜克大学"→"它的学费呢"）也能进 `dku`。**⚠️ `DKU_HINT` 不含裸词"杜克大学/杜克"**（2026-08-12 移除，见下"§十二·裸词/分类器误归修复"）——那指美国杜克，不是昆山杜克。
- **② LLM 兜底不再判 dku（2026-08-12 起）**：`_classify_rewrite` 保留 dku 提示语，但**其 dku 输出一律回退 search 并弃用被污染的 query**——因为能走到分类器 = 关键词快路径已未命中（原问与改写都无 DKU 关键词），此时判 dku 必是把 Duke University/纽约大学等**非昆山杜克**高校误归、还硬塞"昆山杜克大学"进 query。故 DKU 现为**纯关键词门控**；真正的 DKU 追问由 `rewrite_query` 把"它/该校"还原成"昆山杜克大学"后经 ① 命中，不依赖分类器。
- semantic_route 保持二分（keyword + LLM 兜底已覆盖，SEED_DKU 暂不加）。
- **接线**：`_prepare`/`chat_once`/流式 `chat` 三处 `route in ("search","dku")` 分流，`dku`→`dku_answer`。persona/search 分支逐字不动，**单轮 200 题路由行为零变化**（单轮无历史→`rewrite_query` 原样返回、不调 LLM；非 DKU 问不命中 `DKU_HINT`）。仅**多轮落到 LLM 兜底**的极少数轮多一次改写调用。

### `dku_answer(user_q, query, lang)` —— 复用 `web_answer` 模式
- `retrieve_dku`：与 `retrieve()` 同构、仅集合换 `DKU_COLL`、payload 取 `text` 字段；embed（复用 `_EMB_CACHE`）→Qdrant→Qwen3-Reranker-8B 重排 topN。
- 证据块：官网直抓正文（〔官方〕，最高优先）+ 库内 chunk（带 title/category）；走 `TOOL`(qwen3.6) 顾炎武口吻转述（现世内容绕过会拒答的 `guyanwu`），同一 `clean(…,lang)` 中英清洗，中英各一套 sys/兜底。
- **fail-soft 退化**：`dku` 集合不存在/检索空/合成失败 → **回退 `web_answer`**（博查+权威重排）。⇒ 即便库没建好，`dku` 路由也优雅退化为现状，可分步上线。

### 新增 env（容器可覆盖，均有默认、可关）
`DKU_COLL`(dku)、`DKU_ROUTE_ENABLE`(默1，置 0 **完全回到今天行为**)、`DKU_HINT`、`DKU_VOLATILE_KW`、`DKU_FETCH_ENABLE`(默1)、`DKU_FETCH_URLS`（逗号分隔白名单）。爬虫侧 `DKU_SUBDOMAINS`/`DKU_SUBMAP_EXCLUDE`/`DKU_URL_EXCLUDE`/`DKU_BOILER_MINPAGES` 等。`/health` 新增 `dku` 字段。

### 已验证（2026-08-05，7 点全过）
1. **建库** `dku` 465 点 green。
2. **描述类**"介绍昆山杜克大学有哪些学院"→ route `dku`（keyword）→ 官网内容作答（十四个专业、大二选方向、通识博雅）。
3. **易变数字**"昆山杜克大学2026年学费多少"→ `dku`+直抓官网 → 答**当前 21 万**、引"校方 2026-06-17 公告、发改委批准"。
4. **多轮指代** reset 后"介绍昆山杜克大学"→"它的学费呢"→ `rewrite_query` 补成"昆山杜克大学的学费"→ `dku` → 21 万。
5. **无回归**："天下兴亡"→persona（RAG+guyanwu，"后人对我的概括"口径正确）；"今天北京天气"→search（博查、真实数据）。
6. **fail-soft**：临时容器 `DKU_COLL=nonexist_coll`+`DKU_FETCH_ENABLE=0` → 日志 `[DKU] no evidence -> fallback web_answer` → 正常答（退回博查的 19 万，即今天行为）。
7. **关阀**：`DKU_ROUTE_ENABLE=0` → DKU 问题走 search，`health.dku.route_enable=false`。

### 上线后端到端复测（2026-08-05，正式容器 `/v1/chat/completions`，全过）
逐条 `POST /v1/chat/completions` 打正式运行容器（非临时容器），每条抓 `docker logs [ROUTE]` 核路由。健康：`dku.route_enable=true/coll=dku/fetch_enable=true/fetch_urls=1`；`dku` 465 green、`guyanwu` 6671 green（两集合物理隔离）。

| # | 问 | 路由（日志） | 结果 |
|---|----|------|------|
| 1 | 天下兴亡匹夫有责何意 / 请介绍你自己 | `persona`（sem margin 0.361 / 0.326） | 顾炎武原话与生平，走 `guyanwu` 库，未被 DKU 干扰 |
| 2 | 昆山杜克大学有哪些学院和专业 | `dku`（keyword） | 库内官网内容：合办背景、十四个教育部批准专业、大二选方向 |
| 3 | 昆山杜克大学2026年本科学费 | `dku`+直抓官网 | **当前 21 万**，引官方公告（非聚合站过时 19 万） |
| 4 | 多轮：介绍昆山杜克大学 →「它的学费呢？」 | 改写→`dku` | 补主语成「昆山杜克大学的学费」→ 21 万 + 奖助学金说明 |
| 5 | 今天上海天气怎么样 | `search` | 博查联网真实数据，未被 DKU 串 |
| 6 | 你如何看待古代的太学与书院教育 | `persona`（sem margin 0.157） | 含「大学/太学」但**不触发 `DKU_HINT`**，顾炎武口吻正常作答 |

**"不误伤顾炎武库"三重保证（本轮复测确认）**：① **库物理隔离**——`dku_answer` 走 `retrieve_dku` 只读 `dku` 集合，从不碰 `guyanwu`（两集合独立、点数各自 green）；② **路由不误触**——`DKU_HINT` 只匹配昆山杜克专名 `昆山杜克|杜克昆山|Duke Kunshan|dukekunshan|DKU|EVC|VCAA`（**已移除裸词"杜克大学"**，见下），光「大学/太学」不命中（#6 证实），非 DKU 问题照旧 persona/search；③ **fail-soft 兜底**——dku 库/直抓异常只优雅退回博查（即今天行为），不污染、不误答人设问题。现世问题统一用「此非老夫在世所及，然侍者查得 / 此乃后世之事，老夫遣人探得」转述口吻（qwen3.6），绕开会拒答后世事的 guyanwu 微调，人设一致。

### 裸词/分类器误归修复：非昆山杜克高校被答成 DKU（2026-08-12）

> **问题**：英文 "do you know Duke University" / "New York University" 均被答成**昆山杜克大学**简介；中文"你知道杜克大学吗"答成昆山杜克、"你知道纽约大学吗"偶发同样串味。经排查**与热词纠错无关**（`_dc_zh_pass` 是闭集+整词拼音精确匹配+无历史，不会把 纽约大学 映成 杜克大学）。两处**路由**根因：

1. **`DKU_HINT` 含裸词 `杜克大学`**：中文"你知道杜克大学吗"（=美国杜克，Durham NC）被 ①关键词快路径强制路由 dku。
2. **LLM 分类器 stage④ 幻觉 dku**：走到分类器 = 原问与改写 q **都无** DKU 关键词，此时分类器仍把 Duke University / New York University / 纽约大学 判成 dku，**还把「昆山杜克大学」硬塞进检索 query**（实测 `你知道纽约大学吗`→query 变 `你知道昆山杜克大学吗`；NYU→`昆山杜克大学与纽约大学有什么区别`）。英文全崩、中文偶发（分类器 flaky）皆源于此。

**两处修法**（`app.py`）：
- **Fix A**：`DKU_HINT` 删裸词 `杜克大学`（保留 `昆山杜克|杜克昆山|Duke Kunshan|dukekunshan|DKU|EVC|VCAA`）。`昆山杜克大学` 仍经"昆山杜克"子串命中；裸词"杜克大学/杜克"→美国杜克，走 search（已与用户确认此产品判断）。
- **Fix B**：DKU 改**纯关键词门控**——`_classify_rewrite` 的 dku 输出**一律回退 search 且弃用被污染 query**（`route,query="search",(pre or user_q)`）。真正的 DKU 追问由 `rewrite_query` 把"它/该校"还原成"昆山杜克大学"后经 ① 命中，不依赖分类器。

**验证（在线 E2E，中英双语，全过）**：
- **负向（不得为 DKU）**：`do you know Duke University`→美国杜克(Durham NC 1838)；`New York University`→NYU(1831)；`你知道杜克大学吗`→美国杜克(北卡达勒姆)；`你知道纽约大学吗`→NYU；`你听说过哈佛大学吗`→哈佛。
- **正向（仍须 DKU）**：`what is Duke Kunshan University`/`昆山杜克大学的学费`（21 万）/`how much is DKU tuition`/`昆山杜克大学的EVC是谁`（约翰·奎尔奇）均正确走 dku。
- **多轮追问**：DKU 上下文后"那申请截止日期呢"→`rewrite_query` 补成"昆山杜克大学的申请截止日期"→ ① 命中 dku（不依赖分类器）。
- **零回归**：`route_test` 210 题 0/0/0。备份 `app.py.bak_dku_route_fix_20260812_*`。


### 部署 / 重建（DKU 版）
```bash
# 建/重爬库(宿主直连): python3 /opt/guyanwu/voice_test/crawl_dku.py  → GET /collections/dku 点数>0
cd /opt/guyanwu/voice_test/gateway
cat app.py > app.py.bak_dku_$(date +%Y%m%d_%H%M%S)                 # cp 有 -i 别名, 用重定向
docker tag guyanwu-gateway:latest guyanwu-gateway:bak-dku-$(date +%Y%m%d)
docker build -t guyanwu-gateway:latest .
docker rm -f guyanwu-gateway
docker run -d --name guyanwu-gateway --network guyanwu-net -p 9890:9890 --restart unless-stopped \
  -e XINF_URL=http://<SERVER_IP>:9998/v1 -e QDRANT_URL=http://guyanwu-qdrant:6333 \
  -e BOCHA_KEY=<BOCHA_API_KEY> \
  -e DKU_FETCH_URLS='https://admissions.dukekunshan.edu.cn/tuition-chinese-students/' \
  guyanwu-gateway:latest
```
> 三 env（Qdrant/Xinference/博查）必带，DKU_FETCH_URLS 追加。回滚＝run 换回 `guyanwu-gateway:bak-dku-20260805`。app.py 备份 `app.py.bak_dku_20260805_213815`。**稳定内容变化慢**：手动/月度重跑 `crawl_dku.py` 即可（可选 cron）；易变数字由直抓层保证最新，不靠重爬。
- **暂不做**（记账）：增量重爬（content_hash diff）、PDF 附件抽取、易变数字正则精确抠数值（v1 已把官网正文交转述模型、够用）。

### leadership / 理事会「中英对照 person-card」（2026-08-06）
**问题**：通用爬虫分语言零散抓入，同一个人的**中英名无对应**——用英文名（"who is John Quelch"）或中文名（"约翰·奎尔奇是谁"）问，命中的证据可能只含另一种语言，转述模型给不出中英对照姓名；按职务问（"常务副校长/理事会主席是谁"）也召回不全。
**做法**：`crawl_dku.py` 在 `main()` 组装 `rows` 后、upsert 前**注入**双语人物卡（两个抓取函数复用 `page_lines`，均带 **count 护栏**：中英解析人数不等就告警放弃该组、不污染库）。每人合成**一条**同时含中英双名 / 中英职务 / 中英简介的 chunk → 任一语言、任一名字形式、按职务问都命中同一张卡。
- **① leadership（卡片型，`crawl_leadership_bilingual`）**：两页正文以 `More`/`查看更多` 切卡，**首卡（校长）**在首分隔符前、回溯 `Leadership`/`领导风采` 标题定起点；每卡解析 `name`（剥 `, Ph.D./DBA/博士/女士` 等学位敬称，保留 `Wei (Robin) Wang` 括号别名）/`title`（name 与 bio 间短行）/`bio`（其余行，截 ~600）。EN[i]↔ZH[i] **按位配对**（实测两页 22 人**同序**）。`category="leadership/bilingual"`（22 条）。
- **② 理事会（名录型，`crawl_trustees_bilingual`）**：定位 `Members:`/`理事会成员：` 到社媒页脚止，逐行分「人名行/任职行」（EN 人名=去尾括号后 2–5 首字母大写词、无逗号/&、不含机构词；ZH 人名=去尾括号后主体全中文/·、≤14 字、不含机构词），括号内 `chair/ex-officio`、`主席/当然成员` 抽为 `role`。**⚠️ 中英页顺序不一致**（实测「余振/Zhen Yu」与「玛丽·弗朗西斯·卢斯/Mary Frances Luce」相邻换位）→ **不能按位配对**，改用**双语机构锚点重叠贪心一对一匹配**（`_TRU_ANCHORS`：Wuhan↔武汉、Fuqua↔富卡、Gorrie↔Gorrie、Provost↔教务长…，位置差作 tie-break，锚点全静默时退化为按位）；intersection 天然抵消 substring 溢出（校长⊂副校长）。`category="trustees/bilingual"`（12 条）+ 1 张理事会说明卡 `trustees/about`。
- **③ 去重**：`URL_EXCL` 加 `/(leadership|board-of-trustees)/?$` **只跳根列表页**（改由 person-card 覆盖），`/leadership-team/`、`/advisory-board-team/` 等个人 bio 子页仍保留（英文细节增召回）。另 `page_lines` 补 `html.unescape`（`&amp;`→`&`）。
- **EVC 对应关系**：`_evc()` 把 `Executive Vice Chancellor` 就地补 `(EVC)`，绑定 EVC↔Executive Vice Chancellor↔常务副校长/美方校长↔John Quelch/约翰·奎尔奇（落在 John Quelch 的 leadership 卡与理事会卡 text 内，另同步进 `ASR_FIX_TERMS`/`STT_HOTWORDS`）。

**重建后核对（2026-08-06）**：`dku` **482 green**（`leadership/bilingual` 22 / `trustees/bilingual` 12 / `trustees/about` 1）；John Quelch 卡 `name_zh=约翰·奎尔奇 / name_en=John Quelch / title_zh=常务副校长、美方校长 / title_en=Executive Vice Chancellor (EVC) and American President`。端到端 `/v1/chat/completions` 全过：「常务副校长是谁」→约翰·奎尔奇；「Who is John Quelch」→EVC & American President；「约翰·奎尔奇是谁」→中英对照；「DKU 的 EVC 是谁」→约翰·奎尔奇（**缩写正确解析**）；「理事会主席是谁」→亚历克·加里莫尔（Alec D. Gallimore）；「理事会有哪些成员」→中英对照名单。**无回归**：`guyanwu` 仍 6671 green、「天下兴亡」→persona、「上海今天天气」/「2024 美国大选」→search 真实数据、学费→dku+直抓→21 万。（旁注：裸问「今天天气」无地点时，改写会注入"昆山杜克所在地"→被 DKU 关键词快路径截为 dku，此为既有 rewrite+路由次序小瑕、与本次改动无关，带地点/时事问 search 正常。）
> 备份：`app.py.bak_people_20260806_095425`、镜像 `guyanwu-gateway:bak-people-20260806`、`guyanwu-stt.service.bak-20260806_095040`。**暂不做**：顾问委员会等其余名录（同法可扩）、person-card 结构化字段深抽（学位/任期年份，v1 整段交转述够用）。

### EVC 两连修：先修路由词界、再修检索召回（2026-08-07 / 2026-08-11）

**路由词界（2026-08-07）**：`DKU_HINT` 里 `\bEVC\b` 因 Python Unicode `\b` 把 **CJK 也视作词字符**——"EVC是谁"在"C"与"是"间没有词界，`\bEVC\b` 匹配失败 → 漏判、走 search。改成 ASCII 字母 lookaround `(?<![A-Za-z])EVC(?![A-Za-z])`：允许 CJK 邻接、只挡 Latin 词内误命中。部署验证"EVC是谁"→dku。备份 `app.py.bak_evchint2_20260807_124223`、镜像 `guyanwu-gateway:bak-evchint2-20260806`。

**检索召回（2026-08-11）**：路由已对（走 dku），但**"昆山杜克大学的EVC是谁"仍答错成"赵越（发展促进中心主任）"**。根因是**召回失败、非数据缺失**：Qwen3-Embedding 认不出"EVC"与"常务副校长 / Executive Vice Chancellor"同义——领导卡（约翰·奎尔奇 EVC）对该 query 从问"常务副校长是谁"时的第 6 名掉到**第 38 名、被挤出 top20 召回**，重排只能在含"赵越"的理事会页等错误候选里选。数据本身完好（`leadership/bilingual` 22 张卡俱在、全库 482 点）。

**修法＝检索期查询扩展**（`app.py`：`DKU_QEXPAND` 映射 + `_dku_expand()`）：在 `retrieve_dku` 的 **embed 与 rerank 两处**对 query 命中缩写就地追加同义中英全称，**只影响召回+重排、不改喂 LLM 的原问**，未命中原样返回（fail-soft）：

```
EVC → 常务副校长 美方校长 Executive Vice Chancellor American President
```

**验证**：扩展后领导卡重回 top2，"昆山杜克大学的EVC是谁 / Dku的evc是谁 / 常务副校长 / 校长 / Who is the EVC"五种问法全答对（EVC=约翰·奎尔奇、校长=刘耀林，中英皆可）；回归无损（学费 21 万、顾炎武人设正常）。**未来加 DKU 专有缩写只需往 `DKU_QEXPAND` 加一行**。备份 `app.py.bak_before_dku_qexpand_20260811_165918`。

### VCAA「问得出来」三连修：路由→召回→**生成端确定性兜底**（2026-08-12）

**目标**：`VCAA`（学术事务副校长 Vice Chancellor for Academic Affairs，现任麦非文 Scott MacEachern）"要能问出来是谁"。沿 EVC 的路子先补路由/召回，但发现**真正的薄弱环节在生成端**，故最后加了一层确定性兜底。

**① 路由**：`DKU_HINT` + STT 热词加 `(?<![A-Za-z])VCAA(?![A-Za-z])` 及全套中英词（学术事务副校长 / Vice Chancellor for Academic Affairs / 麦非文 / Scott MacEachern）。各问法均 →dku。

**② 召回**：`DKU_QEXPAND` 加 VCAA 条目，且**触发正则不止缩写、连中文职衔与英文全称一并覆盖**（`VCAA|学术事务副校长|教务副校长|Vice Chancellor for Academic Affairs`），命中即追加同义全称**外加人名"麦非文 Scott MacEachern"**。人名不可省——DKU 有多个"Vice Chancellor for X"（政府/学术…），只补职务全称会被重排器混到"政府事务副校长（蔡红涛）"错卡；带人名后本人卡各问法稳居 top1~2。EVC 条目同步扩成"缩写|中文职衔|英文全称"并补人名"约翰·奎尔奇 John Quelch"。

**③ 生成端确定性兜底（本轮关键发现）**：召回已极稳（麦非文卡常居 top1~2、卡内明写"学术事务副校长（Vice Chancellor for Academic Affairs (VCAA)）"），但 **qwen3.6（关思考）不肯读证据**——遇"DKU的VCAA"反射性拿记忆里的**约翰·奎尔奇**（其熟知的 DKU EVC）顶替、甚至声称"查无此职"，且**臆造的奎尔奇/王玲玲根本不在召回证据里**（纯参数先验）。仅靠 prompt（缩写释义 `_dku_gloss`、反顶替护栏、"已核实事实"高优先槽、temp 0.2）**压不住**，各问法 1~4/5 飘忽、含"昆山杜克大学"字样时反更差（0/5）。

　故改为**从结构化人物卡确定性抽取 + 校验兜底**（`app.py`）：
- `DKU_TITLES` 把职务查询正则映射到规范职务串（zh/en）；`_dku_person_for_title(user_q+query, payloads)` 按召回排名取**首个** `title_zh/title_en` 明确匹配、且带 `name_zh/name_en` 的人物卡，抠出担任者（职务串取"够具体"者如"学术事务副校长"、非笼统"副校长"，避免张冠李戴）。
- `dku_answer` 拿到 `hit` 后：先照常喂 LLM（含"已核实事实"槽）；拿到答案再 `_dku_name_present(ans, hit)` **校验答里确含正确担任者**（中文名 / 英文姓氏）；**不含即判定模型又臆造/否认 → 用 `_dku_fact_sentence(hit)` 顾炎武口吻模板兜底**（"此乃后世之事，老夫遣人探得。昆山杜克大学学术事务副校长一职，现由麦非文博士担任。"），合成空/异常时同样兜底。模型合作时保留其自然文采（含 bio），不合作时保证必对。
- 判定用 `user_q+query` 合并串——`query` 常含扩展词，且 `correct_asr` 在多轮里若改写了 `user_q` 仍能兜住（此坑实测过：连问同一问题时记忆累积→改写→纯 user_q 判定会漏）。

**验证（2026-08-12，正式容器 HTTP）**：VCAA 六问法（`DKU的VCAA是谁 / VCAA是谁 / 昆山杜克大学的VCAA是谁 / 谁是昆山杜克的学术事务副校长 / VCAA是什么职务谁担任 / Who is the VCAA at DKU`）逐条重置记忆各 5 次 = **30/30**；同一会话累积记忆连问 6 次 = **6/6**。回归无损：EVC/常务副校长→约翰·奎尔奇、政府事务副校长→蔡红涛（未被 VCAA 扩展污染）、学生事务院长→冯凯、校长→刘耀林、学费→21 万、天下兴亡→人设、English EVC→John Quelch。备份 `app.py.bak_vcaa_deterministic_20260812_154230`（以及本轮起点 `app.py.bak_before_vcaa_20260812_150715`）。爬虫 `crawl_dku.py` 的 `_evc()` 亦已泛化：正文里 `Executive Vice Chancellor`→`…(EVC)`、`Vice Chancellor for Academic Affairs`→`…(VCAA)`，重建库时把缩写绑进卡文。

**留痕**：加新 DKU 职务问答只需三处各加一行——`DKU_HINT`（路由）、`DKU_QEXPAND`（召回，带人名消歧）、`DKU_TITLES`（生成端确定性抽取，职务串要够具体）。

### leadership 22 人召回全量体检 + 复合长职衔补扩（2026-08-12）

**先说清相似度阈值**：RAG 召回**不设硬相似度阈值**（`score_threshold`），两库检索链路同构——`retrieve()`(guyanwu) / `retrieve_dku()`(dku) 的 Qdrant 请求只有 `{vector, limit:TOPK(20), with_payload}`，**只按余弦排序取前 20、不卡分数**，再用 Qwen3-Reranker-8B 精排取 `TOPN(5)` 喂生成。这是有意的**召回优先**设计：不会因分数低误杀边缘正确命中；副作用（离题问题也硬凑 5 条）由路由（`DKU_HINT` 才走 dku）、精排、生成端接地 + persona/`web_answer` 兜底三道挡住。（注：`SEM_MARGIN=0.10` 是**路由**persona/search 置信度阈值，与 RAG 召回过滤无关，勿混淆。）

**体检**：对 `leadership/bilingual` 全部 22 人，走 `retrieve_dku`（embed+rerank 全链路）逐人测"按姓名问""按职务问"是否进 top5——
- **按姓名 22/22 全中**（几乎全 top1，仅黄锴、艾伦·马修·麦克查尔斯为 top2）。
- **按职务 20/22**。**2 例掉出 top5**：**李昕**（协理副校长（研究生院与科研））与**周忆粟**（学术策略和学习创新代理院长 / 全球高等教育研究院中国院长）。根因：二者是**复合长职衔**，用**笼统片段**（"协理副校长""代理院长"）去问时，rerank 偏向反复出现"副校长/院长"字样的约翰·奎尔奇卡与理事会卡；用**完整职衔**问则两人本就 top1。

**补法**（沿 VCAA 套路，`DKU_QEXPAND` 各加一行、补人名消歧）：
```python
(re.compile(r"协理副校长|研究生院与科研|Associate\s+Vice\s+Chancellor\s+for\s+(Graduate|Research)", re.I),
 "协理副校长 研究生院与科研 Associate Vice Chancellor for Graduate Studies and Research 李昕 Xin Li"),
(re.compile(r"代理院长|学术策略和学习创新|全球高等教育研究院中国院长", re.I),
 "学术策略和学习创新代理院长 全球高等教育研究院中国院长 Acting Dean 周忆粟 Yisu Zhou"),
```
只做召回层扩展、**未进 `DKU_TITLES`**——二者非 VCAA/EVC 那类会被强先验顶替的易混淆缩写，证据补足后 qwen3.6 正常接地即可（若日后仍被张冠李戴再单加 `DKU_TITLES` 一行）。

**验证（正式容器 HTTP）**：李昕「协理副校长是谁」→ **top1**；周忆粟「代理院长是谁 / 学术策略和学习创新代理院长是谁」→ 本人 bio+双语卡占 **top1~3**（均从"前5未命中"修复到前5内）。回归 8 条既有职务全过、0 失败（VCAA→麦非文、EVC/常务副校长→约翰·奎尔奇、政府事务副校长→蔡红涛、学生事务院长→冯凯、校长→刘耀林、中国招生录取院长→李含果），新正则未误伤。备份 `app.py.bak_qexpand_lixin_zhouyisu_20260812_155703`。

### 默认关停 `correct_asr`（同音纠错净负）+ 确定性时区应答（2026-08-12）

查生产对话记录，报出 6 个问题，除时间外 5 个同一根因——**ASR 同音纠错 `correct_asr` 借"最近 4 轮历史"纠错时被上一轮话题 priming，把本已转对的转写改坏**：

| 现象 | 实为 | 被 `correct_asr` 改成 |
|------|------|------|
| 问纽约时间答非所问 | STT 转对，但调了博查（博查返不回实时钟点） | — （另修，见下）|
| 问岳飞后再问鲁迅仍答岳飞 | STT 转对"鲁迅" | 借上一轮"岳飞"改成 **岳飞** |
| 问张飞答章非 | STT 转对"张飞" | **章非** |
| 问"图书馆馆长"答错，须改口"dku的图书馆馆长" | STT 转对整句 | 整句被替成上一轮的 **EVC 问句** |
| 问"IT资深总监"答错，须改口"信息技术资深总监" | STT 转对"IT" | 被改坏 |
| 问母亲绝食/怎么过世连错两次 | STT 转对 | "母亲"被拖成 **著作**类 |

**根因判定**：`correct_asr`（app.py:480，qwen3.6 生成式纠错 GER）本为修**首轮之后无热词偏置**的残余同音错，但生产实况是 **STT + 解码期热词已首轮转对绝大多数专名**——这层没多少正经活可干，却因条件在对话历史上，把正确转写朝上一轮话题重写；这类**同长、同语种**的改写，现有长度（0.5~1.8）/元词/语言护栏都拦不住。属净负。

**方案（用户已确认"禁用它"）**：默认关停，`ASR_FIX_ENABLE` 默认 `1→0`（`app.py:61`）；需要多轮同音纠错时 env `ASR_FIX_ENABLE=1` 复开。代码逻辑保留（含 §「`correct_asr` 语言护栏」的护栏），只改默认。

```python
# 2026-08-12 默认关停(改默认 1→0): 生产日志证实此层已净负——STT+热词首轮就转对了绝大多数专名,
# 而它借"最近4轮历史"纠错时被上一轮话题 priming, 把本已正确的转写改坏(鲁迅→岳飞、张飞→章非、
# 母亲→著作、纽约→牛玉、"图书馆馆长"整句被替成上一轮的 EVC 问句), 现有长度/语种护栏拦不住同长同语种的改写。
ASR_FIX_ENABLE = os.environ.get("ASR_FIX_ENABLE", "0") == "1"
```

**时间问题（第 1 个）单独修——确定性时区应答**：博查搜"现在几点"返回的是文章而非实时钟点，故在 `web_answer` 里、博查调用**之前**加确定性拦截 `_time_answer(user_q, lang)`：
- 中英双语正则识别"现在/此刻/当前/当地……几点""几点了""local time""what time is it"等；**护栏**要求带时间语境，避免"你的思想有几点"（方面义）、"有几个学院"误触发。
- 城市→IANA 时区小表 `_TZ_CITIES`（~27 城：纽约/华盛顿/波士顿/芝加哥/洛杉矶/旧金山/西雅图/多伦多/温哥华/伦敦/巴黎/柏林/罗马/莫斯科/迪拜/东京/首尔/新加坡/曼谷/悉尼/墨尔本/香港/台北/北京/上海/昆山……），未指定城市默认昆山。
- Python `zoneinfo.ZoneInfo` 算当地时间（**含夏令时偏移与时区缩写**，容器内实测正确），persona 口吻返回（中文"老夫遣侍者司时：纽约此刻为8月12日，凌晨4时XX分（EDT）"）；异常/不认识则 `return None` **fail-soft 回落博查**。

**验证（正式容器 E2E，6 问全修）**：①纽约→EDT、悉尼→AEST 确定性钟点；②再问鲁迅→鲁迅（不再岳飞）；③张飞→三国张飞；④图书馆馆长→邹梦洁；⑤IT资深总监→李光；⑥母亲绝食→正确区分**嗣母王氏**（绝食殉国）vs **生母何氏**，"怎么过世"两次一致。route_test 210 题 0/0/0 无回归。备份 `app.py.bak_disable_asrfix_add_timezone_20260812_163036`。（残留、超范围：鲁迅殁于 1682 后，人设称"读过其作"属时代错位——是接地时限，非本轮所报 bug。）

**收紧时钟触发护栏——"时间/几点"歧义误触修复（2026-08-13）**：上线后发现 `_time_answer` 的宽松兜底分支误触发。原判定为「严格时间正则命中 **或**（句中提到城市 且 出现裸词 `几点`/`时间`/`time`）」，其中**第二支的裸词分支**把中文「时间」（时长义）、「几点」（几条义）与英文 `time`（时长义）都当成了问钟点：
- 报告原例 `如果我有一个周末的时间要去昆山玩你会推荐什么`——`时间`是"一段时间/时长"，`昆山`命中城市表 → 误答「昆山此刻为…12时XX分」。同类 `我有时间想去昆山玩推荐一下`、英文 `if I have a weekend of time to visit Kunshan…`（`time`+城市）亦然；`关于去昆山玩你有几点建议`（`几点`=几条）同理。
- **根因**：真正的钟点问法一定带钟点语境（`现在/此刻/当地…几点`、`几点了/几点钟`、`当地时间`、`what time`、`current time`、`time in…`），这些**严格正则 `_TIME_Q_ZH`/`_TIME_Q_EN` 已全覆盖**；裸词兜底分支纯属画蛇添足，且引入歧义。
- **修复**：删除「城市+裸词」兜底分支，`is_time_q` **只认严格正则**（`_time_answer` 约 app.py:1043）。这样「时间=时长／几点=几条」即便句中带城市也不再误触，而 `现在昆山几点了`/`what time is it in New York` 等真钟点问法照常命中。
- **验证**：新增时钟回归块（见下）16 例 0 误触/0 漏触；E2E 三句实测——两条陷阱句改走搜索/人设（`…要去昆山玩` → 昆山天气/出游建议；`我有时间想去昆山玩` → 人设答故乡），`现在昆山几点了` 仍确定性返回钟点。route_test 210 题 0/0/0 无回归。备份 `app.py.bak_before_bug2_time_20260813_*`。
- **回归固化**：`route_test_200.py` 增 `TIME_NO`（7 例，须 `_time_answer→None`）/`TIME_YES`（9 例，须触发）两组断言，与路由压测同脚本一次跑出「时钟(_time_answer)回归」小节。


### 确定性音素词表纠错 `dcorrect_asr`（history-free 闭集回正，替代 `correct_asr`，2026-08-12）

关停 `correct_asr` 消除了过纠，但也丢了对**真误听**（发音不清 `vcaa`→`vcai`、`困山读客`→`昆山杜克`）的回正。GER（生成式纠错）的过纠是 2025 文献公认失败模式；改用文献里成熟的确定性范式 **PED-NEC + CED**（音素编辑距离命名实体纠错 + 损坏实体检测门控）。新函数 `dcorrect_asr`（`_prepare` 里在 `correct_asr` 之前跑，**默认开** `DCORRECT_ENABLE=1`），三条安全保证使其**结构上不可能**重演 `correct_asr` 的过纠：①**history-free**（不看对话历史→无 priming→无鲁迅→岳飞类 bug）；②输出**闭集**（只能回正到内置词表 `DC_*`，无法凭空造词）；③强匹配+检测门控。三遍处理：

- **中文专名（`_dc_zh_pass`）**：对全汉字窗口，**整词无调拼音逐字精确相同且字面不同**才判误听回正（`pypinyin`）。词表 `DC_ZH_TERMS` **只收 ≥3 字**歧义极小的机构/人名/著作/长职衔（昆山杜克大学、顾炎武、日知录、麦非文、常务副校长……）；**刻意剔除 2 字词**——如 `学费`(xué fèi) 会把 `学飞行` 的 `学飞` 误纠成 `学费行`，2 字同音碰撞多，一律不收。左到右贪心、长词优先。
- **英文缩略词（`_dc_acr_pass`）**：`DC_ACRONYMS=VCAA,EVC,DKU`。**上下文门控**：整句须含 `DC_ACR_CTX`（DKU/杜克/大学/校长/院长/university/chancellor…）才启动，否则原样返回；对每个 2–6 字母 token，找唯一最近的缩写（同首字母 + 长度约束 + 编辑距离阈值 + 唯一性），命中才替换；`DC_ACR_DENY`（eve/eva/ever/sku…常用词）永不改。故 `vcai`→VCAA（有 DKU 上下文），而 `who is eve at the university` 的 `eve` 不动。
- **英文专名（`_dc_en_pass`）**：`DC_EN_TERMS=Kunshan,Quelch,MacEachern`，**Double Metaphone 发音码相等且编辑距离 ≤3** 才回正（`kunshine`→Kunshan），比缩写更严。

**测试（容器内，2026-08-12）**：①单元 24/24——正例 `困山读客→昆山杜克`/`顾言武→顾炎武`/`黄宗西→黄宗羲`/`麦飞文→麦非文`/`vcai→VCAA`/`kunshine→Kunshan` 全纠；过纠负例 `昆山杜克大学的VCAA是谁`/`鲁迅`/`张飞`/`你母亲…`/`我想学飞行`/`who is eve…`/`eva` 全不动。②**210 题问题库全过 `dcorrect_asr`→0 改动**（过纠零回归）。③route_test 210 题 0/0/0。④正式容器 E2E：`昆山杜克大学的vcai是谁`→日志 `[音素纠错] 'vcai' -> 'VCAA'`、答"学术事务副校长麦非文"；`你怎么看待鲁迅`→鲁迅不动、正常作答。备份 `app.py.bak_dcorrect_layer2_20260812_171338`。

> 分层"彻底"方案：**第 2 层**（本节，网关确定性回正，零风险，已上线）覆盖 STT 漏网的明显误听；**第 1 层**（STT 解码期缩写/热词偏置，最根本，动生产 STT）——查证**已无安全收益**：VCAA/EVC/DKU 及全套中英全称早在 `STT_HOTWORDS`（45 词，已达长度稀释天花板），软提示压不住 vcaa↔vcai 声学近音、再加词只会稀释，故按用户决定不动；**第 3 层**（声学特征检索，重，暂缓）。

**UE 访客字幕也用纠正后文本（2026-08-12）**：`/voice_in` 的访客字幕原来只 `punc_subtitle(merged)`（原始 ASR），与走 `_prepare→dcorrect_asr` 的回答不一致（屏幕显示 vcai、数字人却答 VCAA）。改 `app.py:1459` 为 `sub = punc_subtitle(dcorrect_asr(merged))`——先确定性音素纠错再补标点，字幕与回答一致；**回答/RAG/断句仍用原始 `merged`**（dcorrect 在 `_prepare` 内再跑，幂等，零回归）。同时惠及 UE 的两处字幕源（WS `user` 帧 + 麦克风端读的 HTTP `question` 字段）。注：英文缩写在 FireRedPunc 补标点时会被小写（`VCAA`→`vcaa`，此为标点模型固有行为、非本改引入，回答内容不受影响）。验证：容器内 `punc_subtitle(dcorrect_asr("昆山杜克大学的vcai是谁"))`→`昆山杜克大学的vcaa是谁？`、`鲁迅`/`eve` 不动；route_test 210 题 0/0/0；英文 E2E（`who is the vcai at duke kunshan`→VCAA=Scott MacEachern、`duke kunshine`→Kunshan、`eve` 不纠）。备份 `app.py.bak_before_subtitle_dcorrect_20260812_172056`。

## 十三、问答记录按天持久化（北京时间分天，2026-08-12）

> 需求：把每轮问答**按天存下来**供后续优化分析。改前**完全不持久化**——所有回答路径都汇聚 `_remember(user_q,ans)`（app.py），但它只写内存 `MEM["hist"]`（10 分钟空闲重置 + 6 轮滑窗 + 溢出被 compact 摘要吞），容器重启即丢，且容器**无任何挂载**（写容器内文件 `docker rm` 就没）。

- **落盘点**：`_log_qa()`（app.py，紧邻 `_remember`）；`_remember` 扩展签名 `(user_q,ans,route,lang,query,source)`，进函数先 `_log_qa` 再滚内存。覆盖全端点（chat_once persona/search/dku 三分支、流式 `chat.gen()` 两处、`_answer_and_push`→chat_once），`chat_once` 加 `source` 形参（默认 `api`，`_answer_and_push` 传 `voice`）；会话内重置词 canned 也记（`route="reset"`）。
- **按天文件**：`logs/qa_YYYY-MM-DD.jsonl`，**北京时间分天**——容器时区是 UTC，故用 `datetime.datetime.now(datetime.timezone.utc).astimezone(ZoneInfo("Asia/Shanghai"))` 取日期与 `ts`（`+08:00`），与 `_time_answer` 同 import 风格。每行一条 JSON：`{ts,source(api|voice),route(persona|search|dku|reset),lang(zh|en),user_q,query,ans}`（`ensure_ascii=False` 中文可读）。
- **fail-safe**：整个写入 `try/except`，失败只 `print("[QA_LOG] write failed…")` **绝不抛**，不影响回答/TTS；独立锁 `_QA_LOG_LOCK`（不与后台 compact 争 `_MEM_LOCK`）；同步 append 单行、语音轮开销 <1ms。
- **持久化到宿主机（关键）**：docker run **必须加** `-v /opt/guyanwu/voice_test/gateway/logs:/app/logs`（否则随容器 rm 丢失）；**以后所有重建都要带此挂载**。落点默认 `/app/logs`（容器内），可 env `QA_LOG_DIR` 改；`QA_LOG_ENABLE=0` 可关。
- **验证（2026-08-12）**：中文/英文 persona、search、dku、流式、语音各路一轮 → `logs/qa_2026-08-12.jsonl` 逐行字段完整、`ts` 带 `+08:00`、中文不转义；fail-safe（指不可写目录→回答正常只打日志）；持久性（`docker rm` 后文件仍在、重启后同一天文件续 append）；route_test 210 题 0/0/0、英文语言锚点英文答、学费 21 万均无回归。备份 `app.py.bak_before_qa_log_20260812_180317`。

## 十四、回归测试基准（210 题路由集，**每次改代码必跑**，2026-08-12）

> 约定：**网关代码（app.py 等）每次改动后、重建部署前，必须跑这套回归**，标准结果 **0/0/0**（假阳性/假阴性/错误 全 0）。任何一项非 0 都要先查明再部署。未来新增测试问题**直接往对应列表里加**即可（见下「如何扩充」）。

**1) 路由回归 `route_test_200.py`（当前 210 题，主基准）**
- 位置：`/opt/guyanwu/voice_test/gateway/route_test_200.py`。直接调 `app.route_query(q)`，只测**路由是否正确**（persona/知识库 vs search），不测答案文本/语言。
- 题库结构（**扩充时按类别往对应列表追加**）：
  - `PERSONA`（170 题，期望走 persona/知识库）：传记 30 + 著作 30 + 思想 35 + 历史经学 35 +
    **陷阱①**（人设问题但含时间/现代词，如「你现在还读书吗」「你目前最关心什么」「你怎么看待科学」「放在今天你会怎么做学问」，30 题）+
    **陷阱②**（闲聊寒暄，无「你/您/先生」只含时间/情感词，须走人设不得误判 search，如「今天过得开心吗」「最近读什么书了」，10 题）。
  - `SEARCH`（40 题，期望走 search）：天气 8 + 新闻时政 8 + 财经 8 + 体育娱乐 6 + 其它实时/对「你」发问 10（含「你能查下现在的美元汇率吗」这类**带「你」但属实时查询**的边界题）。
- 跑法（容器内跑，用的是部署版 app）：
  ```
  docker cp /opt/guyanwu/voice_test/gateway/route_test_200.py guyanwu-gateway:/app/route_test_200.py
  docker exec guyanwu-gateway python3 /app/route_test_200.py | tail -20
  ```
  尾部 SUMMARY 看三个数：`假阳性(知识库→search)` / `假阴性(search→persona)` / `errors`，**标准 0/0/0**；非 0 时上方带 `<== MISROUTE` 的行即失败题。
- 设计意图：两类陷阱专防"三级路由"两个方向的误判——① 人设问题含时间词被误抛去联网、② 实时问题漏判成人设。改路由关键词/正则后**必回归**。

**2) 配套抽查（改到对应逻辑时补跑，非 0 不部署）**
- **英文语言锚点**：英文人设问（如 `who are you` / `can you tell me one of your famous quote`）→**英文作答**（仅允许引用短中文句并紧跟英译）；中文问仍中文答（防锚点回归中文路径）。
- **DKU 学费**：`昆山杜克学费多少` → 命中 **21 万/年**（本科中国学生），不串其它数字。
- **事实一致性 `dcorrect`**：若动了语音纠错/歧义消解，跑其 24 项单测（两位母亲区分等）应全过。
- **多轮上下文**：改到会话记忆/compact/rewrite 时，跑 §五「多轮上下文复测」两组（A 指代消解链、B 跨 compact 记忆"王明"），确认指代改写、跨压缩摘要记忆正常、happy path 未被 epoch 守卫破坏。
- **问答落盘**：改到 `_remember/_log_qa` 或重建后，确认 `logs/qa_$(date +%F).jsonl` 当天文件在追加、字段完整。

**3) 一次完整回归 checklist（改 app.py 后）**
`py_compile` → **route_test_200 210 题 0/0/0** → 英文锚点抽查 → DKU 21 万抽查 →（动纠错才跑）dcorrect 24/24 → build+带挂载重建 → `/health` ok → 落盘当天文件有新行。

## 十五、待办

- [ ] LiveTalking 接入（LLM 指 9890；STT/TTS 见 04；TTS 需流式）。
- [ ] (可选) 把白话+原文都各建一条向量提升召回；或扩入 sources/ 其余著作。
- [ ] CosyVoice3 流式接口（LiveTalking 低延迟）。

## 十六、可选增强：声纹隔离记忆（暂不做）

> 当前记忆按"单会话 + 10 分钟空闲窗口"划分（见第五节），适配**单麦克风、一次一人**。若将来出现"**多人共用一个麦、交替提问、各记各的**"或"**认出回头客**"的需求，可升级为**按声纹分会话**。

**做法**：每句音频先过说话人向量模型得声纹 embedding，与已存说话人比余弦相似度（>阈值=同一人用其会话，否则新建）；网关把 `MEM` 从单全局改成 `dict[speaker_id]`，滑窗/compact/超时逻辑不变。可与时间窗 hybrid（声纹分人 + 时间窗做过期）。

**可用模型**（均可跑本机 L20）：3D-Speaker(CAM++/ERes2Net，ModelScope，中文首选)、SpeechBrain ECAPA-TDNN、WeSpeaker、pyannote.audio(diarization)、Resemblyzer(最轻)。

**为何暂不做 / 坑**：单麦一次一人时时间窗已等效，声纹反而多出——短句(“嗯/那呢”)embedding 不稳易误判、麦克风收到数字人自身 TTS 会被当成说话人(需回声消除)、阈值难调(近似嗓音误合并/同人误拆分)、每句多一次推理延迟。**仅当真出现多人交替或回头客识别需求时再上。**
