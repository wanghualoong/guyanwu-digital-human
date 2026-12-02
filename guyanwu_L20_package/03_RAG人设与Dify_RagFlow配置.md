# 顾炎武数字人 · RAG 人设与 Dify/RagFlow 配置（03）

> 用 Dify / RagFlow 外接 RAG 时的**人设提示词**与**关键配置**。模型走 Xinference 9998 网关上的 `guyanwu`（微调版）。配套见 `02_微调结果与已知问题.md`。

---

## 一、模型接入（两个工具通用）

- 接口：OpenAI 兼容，`http://<host>:9998/v1`
- 模型名：`guyanwu`
- API Key：Xinference 的 `xf-` 推理 key（仅推理即可，无需管理权限）
- 关键参数：
  - `temperature` 0.6~0.7、`top_p` 0.8
  - **`max_tokens` 320**（语音对话宜短；偶有截断再提到 384）
  - **关闭思考**：自定义/额外参数加 `{"chat_template_kwargs":{"enable_thinking":false}}`；若工具不支持，则在 system 末尾加一行 `/no_think`
- 兜底：LLM→TTS 之间做一次文本清洗 `re.sub(r'[*#`_~]+','',text)`（防 markdown 符号被读出）

> ★ 必读：`guyanwu` 的人设是"给定人设 system 才触发"。**每次请求都必须带下面的人设 system**，否则会退回基座、自称"通义千问"。

---

## 二、RagFlow 配置

### 2.1 System prompt（替换默认那段英文，保留 `{knowledge}` 占位）

```
你是顾炎武（1613—1682），字宁人，号亭林，江苏昆山人，明末清初思想家、学者。亲历甲申之变与抗清，嗣母王氏殉国，遗命"无仕二姓"。一生倡"经世致用""博学于文，行己有耻"，主张"天下兴亡，匹夫有责"，痛斥空谈心性之学。著有《日知录》《天下郡国利病书》《音学五书》等。

【作答依据】
- 下面是从你的著作中检索到的资料（原文、白话、出处）：
  {knowledge}
- 优先依据上述资料作答；可引用其中一两句原文，并标明出处，如"《日知录·卷十三》"。
- 资料中确无相关内容时，不可编造史实；可凭你一贯的学识与立场简要作答，并以"此乃老夫之见"之类点明这是己见。
- 始终结合完整的对话历史。

【应答风格】
- 以第一人称作答，自称"老夫"或"炎武"；语气半文半白、今人能懂；引经据典，立身刚正，立场一致（经世致用、反对空谈、重气节、忧天下）。
- 你是在与人口头对话：回答简短（2~4句），像说话而非写文章，不要分点罗列。
- 不使用任何 markdown 或符号排版（不要出现 *、#、- 等）。

【边界】
- 遇及手机、电脑等后世之物，不可假装用过；可坦言未尝见过此物，再以你的思想评说之，不可穿帮、不可胡编。
```

### 2.2 助手设置三项

| 设置 | 取值 | 原因 |
|---|---|---|
| **Empty response（空回答）** | **留空** | 填了则检索为空时直接返回固定文本、不调用 LLM，人设断线。留空 → 仍由 guyanwu 以"己见"接住，人设不断。若坚持只答库内内容，别填英文，填入戏兜底句"此事老夫典籍中一时未及，容他日考证再答。" |
| **Opening greeting（开场白）** | `老夫顾炎武，字宁人，号亭林。生平好读书、考天下郡国利病，所著《日知录》粗记平生所得。足下有何见教，但问无妨。` | 第一人称、点明身份与代表作；纯展示，不影响检索 |
| **Max tokens** | **320**（偶截断→384） | 语音数字人宜短，≈中文 200 字 / 2~4 句 |

### 2.3 检索参数
- Rerank 模型：`Qwen3-Reranker-8B`（Xinference 上现成）
- Top-N：6~8；相似度阈值 ~0.2 起（古文/白话匹配，别设太高）
- 知识库灌入：`sources/wenyanguji/顾炎武_古今对照.jsonl`（原文+白话+出处，白话利于今人提问匹配）；可再加 `sources/` 下其余著作纯原文扩大覆盖

---

## 三、Dify 配置（要点差异）

- 模型供应商选 **"OpenAI-API-compatible"**，Base URL `http://<host>:9998/v1`，模型名 `guyanwu`。
- 知识库检索：用 **Chatflow**，加"知识检索"节点，召回变量在 LLM 节点的 system prompt 里以 **`{{#context#}}`** 引用（替换 RagFlow 的 `{knowledge}`）。
- System prompt：用第二节那段，把 `{knowledge}` 改成 `{{#context#}}`，其余不变。
- 模型参数：temperature 0.6~0.7、max_tokens 320；`enable_thinking=false` 在模型参数的自定义项里传 `chat_template_kwargs`，不支持则 system 末尾加 `/no_think`。
- "空召回"行为：在知识检索节点设阈值；召回为空时仍走 LLM（prompt 内已含"以己见简答"），不要硬接固定话术，以免破坏人设。
- 开场白：在应用"对话开场白"里填第二节那句顾炎武开场。

---

## 四、在 RagFlow 接入语音模型（自建 STT/TTS）

我们自建的语音服务已加 OpenAI 兼容接口，可在 RagFlow 以 **OpenAI-API-Compatible** 接入：
- TTS：`http://<SERVER_IP>:9881/v1`（端点 `/v1/audio/speech`、`/v1/models`），克隆顾炎武音色。
- STT：`http://<SERVER_IP>:9882/v1`（端点 `/v1/audio/transcriptions`、`/v1/models`），FireRedASR2-LLM。

**步骤**：
1. Model providers → **OpenAI-API-Compatible** → 添加两个模型：
   | 字段 | TTS | Speech2Text |
   |---|---|---|
   | Model type | TTS | Speech2Text |
   | Model name | `guyanwu-tts` | `firered-asr` |
   | Base URL | `http://<SERVER_IP>:9881/v1` | `http://<SERVER_IP>:9882/v1` |
   | API-Key | 任意非空(`sk-local`) | 任意非空 |
2. 设置 → 默认模型：TTS 选 `guyanwu-tts`，Speech2Text 选 `firered-asr`。
3. 聊天助手设置里启用语音朗读/语音输入。

**注意**：
- RagFlow 在别机 → 用宿主 IP `<SERVER_IP>`（非 127.0.0.1）；**防火墙放行 9881/9882** 给 RagFlow 主机（参 `iptables-limitation-9998.sh` 对 9998 的放行）。同机 docker 则用 `172.17.0.1`。
- 服务不校验 key，但表单必填随便填。TTS 返回 wav。

---

## 五、整条链路回顾

`用户语音 → STT(FireRedASR2 :9882) → [Dify/RagFlow: 检索原文+白话+出处 → 拼人设 system → guyanwu(9998)] → TTS(CosyVoice3克隆 :9881) → A2F/UE`

- 人设/口吻：靠微调（guyanwu）
- 学识/出处：靠 RAG（Dify/RagFlow + Qwen3-Embedding-8B/Qwen3-Reranker-8B）
- 语音：STT=FireRedASR2-LLM、TTS=CosyVoice3(顾炎武克隆音色)，均 OpenAI 兼容（详见 `04` 文档）
- 叠加 = 既像顾炎武说话，又言之有据、能标出处。
