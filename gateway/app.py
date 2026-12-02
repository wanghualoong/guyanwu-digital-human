import os, re, json, time, datetime, asyncio, threading, requests, io, zlib
from collections import OrderedDict
try:                                  # 能量门用: WAV 解析 + RMS(3.13 起 audioop 移除, 故 fail-open)
    import wave, audioop
    _HAVE_AUDIOOP = True
except Exception:
    _HAVE_AUDIOOP = False
from urllib.parse import quote, urlparse
from fastapi import FastAPI, UploadFile, File, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse, JSONResponse, Response
from pydantic import BaseModel
from openai import OpenAI

XINF   = os.environ.get("XINF_URL", "http://172.17.0.1:9998/v1")
XKEY   = os.environ.get("XINF_KEY", "")
QDRANT = os.environ.get("QDRANT_URL", "http://guyanwu-qdrant:6333")
COLL   = os.environ.get("COLL", "guyanwu")
EMB    = os.environ.get("EMB_MODEL", "Qwen3-Embedding-8B")
RERANK = os.environ.get("RERANK_MODEL", "Qwen3-Reranker-8B")
LLM    = os.environ.get("LLM_MODEL", "guyanwu")
TOOL   = os.environ.get("TOOL_MODEL", "qwen3.6")   # 中立工具模型: 追问改写 + 记忆压缩(不用 guyanwu 免污染人设)
TOPK   = int(os.environ.get("TOPK", "20"))
TOPN   = int(os.environ.get("TOPN", "5"))
RERANK_MIN = float(os.environ.get("RERANK_MIN", "0"))  # rerank 相关度下限(0=关): 最高分低于此→判库中无相关记载, 不注入【参考资料】
# 检索候选策略 (2026-08-18): dense=现网(查 COLL 无名向量, 零变化) | sparse=关键词(查 HYBRID_COLL sparse 向量) |
# rrf=Qdrant 原生 dense+sparse 融合。sparse/rrf 均接同一 rerank+RERANK_MIN 门。实测本库 sparse 专名召回最佳,
# 但口语化换词问法排名略弱, 故默认仍 dense, 可 env 灰度切换而不改代码。见 hybrid_eval2.py。
RAG_RETRIEVAL = os.environ.get("RAG_RETRIEVAL", "dense").lower()
HYBRID_COLL   = os.environ.get("HYBRID_COLL", "guyanwu_hybrid")  # 含 named vectors: dense(4096 Cosine)+sparse(idf)

# ---- 会话记忆参数(单麦克风/单人场景, 无需隔离键) ----
IDLE_TIMEOUT = int(os.environ.get("IDLE_TIMEOUT", "600"))   # 距上次问答>此秒数 视为换人, 清空重开(默认10分钟)
RECENT_TURNS = int(os.environ.get("RECENT_TURNS", "8"))     # 逐字保留的最近轮数(user+assistant 为一轮); 6→8(2026-08-12): 256K窗口余量充裕(实测满prompt仅~2.4K token占0.9%), 每轮仅~37token, 多留原话前触发compact, 延迟无感(TTS才是瓶颈)
COMPACT_BATCH= int(os.environ.get("COMPACT_BATCH", "4"))    # 溢出达到 RECENT+BATCH 轮时, 把最老的 BATCH 轮压缩进摘要
SUMMARY_MAX  = int(os.environ.get("SUMMARY_MAX", "1500"))   # 摘要字数上限, 超出再压缩摘要自身
RESET_WORDS  = {"重新开始", "重新聊", "重来", "reset", "清空", "换个人", "换一个人",
                # —— 上下文重置指令扩充(整句精确匹配, 出问题时用户主动清空上下文) ——
                "重置", "重置对话", "重置会话", "清空对话", "清除上下文", "清空上下文", "重置上下文",
                "清空记忆", "清除记忆", "忘记之前", "忘掉之前", "重新来过", "从头开始",
                "new chat", "new conversation", "start over", "let's start over", "start fresh",
                "start a new conversation", "clear", "clear context", "reset context", "reset conversation"}
# 短语式重置指令(可带前后缀): 中/英各一条正则, 要求"重置动词 + 上下文/指令类宾语", 避免误伤正常提问。
# 注意: 中文正则不含"重新开始/从头开始"(留在精确集), 以免误伤"人生可以重新开始吗"这类人设问。
_RESET_RE_CN = re.compile(
    r"(忽略|无视|不要理会|不用管|别管)(之前|以上|上文|前文|前面|先前|上面|刚才)(的)?(所有|全部)?(指令|对话|上下文|内容|设定|话|问题|记录)"
    r"|(清空|清除|重置|清掉|忘记|忘掉|抹去|忘却)(一下|掉)?(之前|以上|前面|上文|先前|所有|全部)?(的)?(上下文|对话|会话|记忆|历史|记录|聊天记录|对话记录)")
_RESET_RE_EN = re.compile(
    r"\b(ignore|disregard|forget|clear|reset|erase|wipe)\b[\w\s,'-]{0,20}?"
    r"\b(previous|prior|above|earlier|preceding|everything|context|conversation|chat|messages?|prompts?|history|memory|instructions?)\b",
    re.I)
def _is_reset(user_q):
    """上下文重置判定: 整句精确命中 RESET_WORDS, 或命中中/英短语正则。撞 210 题库+全量真实日志零误触。"""
    s = (user_q or "").strip()
    if s in RESET_WORDS:
        return True
    return bool(_RESET_RE_CN.search(s) or _RESET_RE_EN.search(s))

# ---- TTS(GPT-SoVITS api_v2)参数: 顾炎武音色/语速在此写死, 客户端(UE)无需关心 ----
GSV_URL       = os.environ.get("GSV_URL", "http://127.0.0.1:9884")
GSV_REF_AUDIO = os.environ.get("GSV_REF_AUDIO", "/opt/guyanwu/voice_test/guyanwu_ref_20260804_zh.wav")  # 服务器本地路径(GPT-SoVITS 侧读取);2026-08-04 换新音源(裁自 guyanwu20260804_zh.mp3 5.5-12.0s),听感优于旧 ref+lp7k
GSV_REF_TEXT  = os.environ.get("GSV_REF_TEXT", "即使只是一介平民也不能在天下失道时完全置身事外")
GSV_LANG      = os.environ.get("GSV_LANG", "zh")
GSV_SPEED     = float(os.environ.get("GSV_SPEED", "1.2"))
GSV_MEDIA     = os.environ.get("GSV_MEDIA", "wav")   # 给 UE/OVR 用 wav
# ---- 英文合成: 用「英文参考音」跨语种自举(顾炎武音色合出的英文回喂作参考), 英文韵律更自然 ----
# 中文走中文参考音+zh; 英文走英文参考音+en+cut4+语速1.0。ref 路径均为 GPT-SoVITS(9884)侧本地路径。
GSV_EN_REF_AUDIO = os.environ.get("GSV_EN_REF_AUDIO", "/opt/guyanwu/voice_test/guyanwu_en_ref_9s.wav")
GSV_EN_REF_TEXT  = os.environ.get("GSV_EN_REF_TEXT", "i held that learning should understand reality serve the world and keep a sense of shame in personal conduct that emphasis still matters when")
GSV_EN_SPEED     = float(os.environ.get("GSV_EN_SPEED", "1.0"))   # 英文 1.2 太快, 1.0 更连贯
GSV_EN_SPLIT     = os.environ.get("GSV_EN_SPLIT", "cut4")         # 按英文句号切
GSV_EN_FRAG      = float(os.environ.get("GSV_EN_FRAG", "0.35"))

# ---- STT(FireRedASR2)参数: 麦克风程序上传整句音频, 网关内转文本 ----
STT_URL   = os.environ.get("STT_URL", "http://127.0.0.1:9882")
STT_MODEL = os.environ.get("STT_MODEL", "FireRedASR2")

# ---- TEN 断句/意图模型(独立服务, Qwen2.5-7B): 判 finished/unfinished/wait ----
# 挂了或超时一律按 finished 处理(fail-open), 绝不阻塞对话。
TURN_URL    = os.environ.get("TURN_URL", "http://172.17.0.1:9895")   # 容器→宿主机
TURN_ENABLE = os.environ.get("TURN_ENABLE", "1") == "1"
TURN_WINDOW = float(os.environ.get("TURN_WINDOW", "3"))   # unfinished 半句等待续接的秒数(超时兜底当说完)
# unfinished 缓冲开关: 默认关(短问句易被误判 unfinished, 开了会给正常问句加最多 TURN_WINDOW 秒延迟)。
# 关掉时半句也立即回答(零附加延迟), 但仍记录三态日志; 需要"防切断"时再置 1 试。
TURN_BUFFER = os.environ.get("TURN_BUFFER_UNFINISHED", "0") == "1"

# ---- UE 对接: 音频回传地址 + 内存音频缓存(不占磁盘卷) ----
PUBLIC_BASE     = os.environ.get("PUBLIC_BASE", "http://127.0.0.1:9890").rstrip("/")  # UE 下载音频用的对外基址
AUDIO_CACHE_MAX = int(os.environ.get("AUDIO_CACHE_MAX", "100"))   # 内存里最多保留几条合成音频

# ---- 上下文 ASR 纠错(2026-08-05): 语音转写可能同音字/近音词误听; 有对话历史时用工具模型结合上下文+领域词+拼音顺手纠正 ----
# 只在有历史/摘要时启用(首轮靠 STT 端热词偏置), 只改明显误听、带护栏回退, 防过度纠正。
# 2026-08-12 默认关停(改默认 1→0): 生产日志证实此层已净负——STT+热词首轮就转对了绝大多数专名,
# 而它借"最近4轮历史"纠错时被上一轮话题 priming, 把本已正确的转写改坏(鲁迅→岳飞、张飞→章非、
# 母亲→著作、纽约→牛玉、"图书馆馆长"整句被替成上一轮的 EVC 问句), 现有长度/语种护栏拦不住同长同语种的改写。
# 需要多轮同音纠错时可 env ASR_FIX_ENABLE=1 复开。
ASR_FIX_ENABLE = os.environ.get("ASR_FIX_ENABLE", "0") == "1"
# 领域专名表(供纠错时做音近匹配的候选词汇; 与 STT 端热词呼应)。顿号分隔, 可用 env 覆盖。
ASR_FIX_TERMS  = os.environ.get("ASR_FIX_TERMS",
    "顾炎武、亭林先生、宁人、黄宗羲、王夫之、日知录、天下郡国利病书、音学五书、"
    "经世致用、行己有耻、博学于文、天下兴亡匹夫有责、明末清初、昆山、昆山杜克大学、杜克大学、"
    "Duke Kunshan University、Duke Kunshan、DKU、"
    "常务副校长、美方校长、Executive Vice Chancellor、EVC、约翰·奎尔奇、John Quelch、"
    "学术事务副校长、Vice Chancellor for Academic Affairs、VCAA、麦非文、Scott MacEachern")

# ---- 博查(Bocha)联网搜索: 问天气/时政/时事等"现世实时"问题时调用, 由中立工具模型以顾炎武口吻转述 ----
# 关于顾炎武本人/古代经史仍走知识库+微调模型(persona 分支), 不走这里。
WEB_ENABLE   = os.environ.get("WEB_SEARCH_ENABLE", "1") == "1"
BOCHA_KEY    = os.environ.get("BOCHA_KEY", "")
BOCHA_URL    = os.environ.get("BOCHA_URL", "https://api.bochaai.com/v1/web-search")
WEB_COUNT    = int(os.environ.get("WEB_COUNT", "10"))       # 博查返回条数
WEB_USE_N    = int(os.environ.get("WEB_USE_N", "6"))        # 喂给转述模型的条数
# 权威/一手来源优先: 博查常把 SEO 聚合站(留学中介等)排在官网之前, 聚合页多带过时数字(学费/价格/排名/政策)。
# 切片给转述模型之前, 把权威源稳定前移。无权威源=原样(fail-soft)。WEB_AUTH_RERANK=0 完全关闭。
WEB_AUTH_ENABLE = os.environ.get("WEB_AUTH_RERANK", "1") == "1"
# 权威主源 TLD 后缀(通用启发, 免逐站维护)。每项以 "." 开头 → endswith 天然按标签边界匹配。
# dukekunshan.edu.cn 由 ".edu.cn" 命中; 无需 DKU 专项补丁。
WEB_AUTH_TLDS = tuple(s.strip().lower() for s in os.environ.get(
    "WEB_AUTH_TLDS", ".edu,.gov,.mil,.edu.cn,.gov.cn,.ac.cn,.edu.hk,.gov.hk,.int").split(",") if s.strip())
# 非 edu/gov 的官方域允许清单(逗号分隔; 精确域或其子域)。默认空 → 纯 TLD 启发。
WEB_AUTH_DOMAINS = tuple(s.strip().lower() for s in os.environ.get("WEB_AUTH_DOMAINS", "").split(",") if s.strip())
# 明显需要现世/实时信息的词 → 关键词快路径直接走搜索(除非同时命中 persona 提示词)
# 【定位=加速器,非决策边界】只留"铁定无歧义、几乎不会出现在人设/寒暄里的现世名词"(天气/行情/新闻/比分/票房…),
# 给"一眼就是查数据"的问句抄近路省 LLM 调用。刻意不含:①纯时间词(今天/现在/明天…只是修饰,寒暄也爱用);
# ②跨类词(多少钱/价格/排名/排行榜/物价/上市/发布会…人设/闲聊也会用,如"你在思想家里排名第几"是人设问)。
# 这些边界统一交给②语义路由+③LLM 分类器判(压测零错);漏到那两层最多略慢、绝不误判,故删词是安全的。
# _freshness() 仍独立用时间词给搜索定时效档,不受此处影响。
CUR_KW = re.compile(
    r"天气|气温|温度|降雨|下雨|下雪|台风|雾霾|空气质量|新闻|时政|时事|头条|快讯|"
    r"股价|股市|股票|大盘|涨跌|汇率|利率|油价|金价|房价|票房|"
    r"比分|赛果|夺冠|热搜|上映|开播")
# 明显属于顾炎武/古代范畴, 或直接对顾炎武发问(含"你/您/先生") → 即便含现世词也不走关键词快路径,
# 交模型分类器判定(分类器可靠, 能正确识别"你现在还读书吗"这类人设问题)。
PERSONA_HINT = re.compile(
    r"顾炎武|亭林|宁人|炎武|老夫|日知录|天下郡国利病书|音学五书|亭林诗文|"
    r"经世致用|行己有耻|博学于文|匹夫有责|空谈心性|明末|清初|明朝|清朝|"
    r"你|您|先生")

# ---- embedding 语义路由(默认层, 复用 Qwen3-Embedding-8B): 快速判 persona/search, 低置信才回退 LLM 分类器 ----
# 业界最佳实践: "make the LLM the fallback, not the default"——嵌入路由 ~毫秒级, LLM 分类 ~0.5~1.5s。
SEM_ENABLE = os.environ.get("SEM_ROUTE_ENABLE", "1") == "1"
SEM_MARGIN = float(os.environ.get("SEM_ROUTE_MARGIN", "0.10"))   # persona/search 最大余弦相似度之差 ≥ 此值才算高置信, 否则回退 LLM (0.10=200题标定下覆盖子集100%正确, 68%免LLM)
# 种子话术(每路一组代表例; 措辞刻意区别于测试集, 考验语义泛化)。persona=想听顾炎武见解/生平/学问(含对当代话题的评价);
# search=必须取具体现世数据(天气/行情/新闻事件/比分/价格/日期时间)。
SEED_PERSONA = [
    "请你做个自我介绍", "谈谈你的生平", "日知录这部书写的是什么", "经世致用这四个字怎么讲",
    "为何说天下兴亡匹夫有责", "你为何痛斥空谈之学", "你与黄梨洲交谊如何", "你对科举取士的评价",
    "程朱理学你怎么看", "你平生著述有哪些", "以你之见当今学堂教育如何", "你心中的爱国是什么",
    "你的学问给后代什么启发", "读书人应尽何种本分", "大明江山缘何倾覆", "做人与治学有何干系",
    "你老来栖身何处", "你在古音研究上的建树", "王荆公变法功过如何", "对今世士子你有何劝勉",
    # 寒暄/情感类(闲聊也归人设、由顾炎武在人设内答, 防被 search 种子拉走): 措辞与测试题错开
    "这段日子心境可还舒畅", "闲来无事平日如何遣兴", "近况怎样身子骨可硬朗", "眼下可有什么烦心之事",
]
SEED_SEARCH = [
    "查一下北京此刻的天气", "明日申城冷暖如何", "今日汽油每升几多钱", "此刻美元兑人民币报价",
    "今日沪深两市行情涨跌", "近来有何要闻", "今日时政头条是什么", "报一下现在的时刻",
    "今天几月初几", "眼下金价几何", "鹏城房价每平多少", "昨夜赛事比分如何",
    "近期有哪些新片可看", "今日京城空气如何", "此刻比特币价位", "环球近日大事",
    "这一周内有何大事发生", "今晚可有台风来袭", "近日科技界有何新讯", "帮我查查今天的天气",
]
_SEED_VECS = None   # 惰性加载: {"persona":[归一化向量...], "search":[...]}

# ---- 昆山杜克大学(DKU)分层混合接入(2026-08-06): 稳定内容独立库 dku + 易变数字按需直抓官网 ----
# 描述类(院系/校区/研究方向)→ 查 dku 向量库(由 crawl_dku.py 建, 与 guyanwu 集合互不影响);
# 易变数字(学费/截止/排名等逐年更易者)→ 命中时按需直抓官网白名单页, 不入静态库(防过时);
# 二者都由中立 qwen3.6 以顾炎武口吻转述(绕过会拒答后世事的 guyanwu)。
# 全 env 可关、fail-soft: dku 库空/检索空/异常 → 优雅退回 web_answer(博查+权威重排), 绝不劣化。
DKU_COLL         = os.environ.get("DKU_COLL", "dku")
DKU_ROUTE_ENABLE = os.environ.get("DKU_ROUTE_ENABLE", "1") == "1"
# 命中即路由 dku(该校信息走分层库)。仅收**昆山杜克专名**与其缩写; 大小写不敏感。
# ⚠️不收裸词"杜克大学/杜克"(2026-08-12): 那是美国杜克(Durham, NC), 与昆山杜克(DKU)是两所学校——
#   旧版含裸词"杜克大学"→中文"你知道杜克大学吗"被强制路由 DKU、答成昆山杜克(实测误答)。
#   "昆山杜克大学"仍经"昆山杜克"子串命中, 不受影响; 真要问美国杜克则走 search。
DKU_HINT         = os.environ.get("DKU_HINT",
                    r"昆山杜克|杜克昆山|Duke\s*Kunshan|dukekunshan|DKU|(?<![A-Za-z])EVC(?![A-Za-z])|(?<![A-Za-z])VCAA(?![A-Za-z])")
DKU_HINT         = re.compile(DKU_HINT, re.I)
# 易变数字子问题(逐年更易, 不冻进静态库, 命中则直抓官网): 学费/费用/奖学金/截止/申请/录取/排名
DKU_VOLATILE_KW  = re.compile(os.environ.get("DKU_VOLATILE_KW",
                    r"学费|费用|收费|多少钱|价格|奖学金|助学金|资助|截止|deadline|申请|报名|录取|招生|"
                    r"分数线|排名|tuition|fee|cost|scholarship|financial\s*aid|admission|apply|ranking"), re.I)
DKU_FETCH_ENABLE = os.environ.get("DKU_FETCH_ENABLE", "1") == "1"
# 官网易变页允许清单(逗号分隔; 默认中国学生本科学费页, 含费用表)。命中易变子问题时逐个直抓。
DKU_FETCH_URLS   = tuple(s.strip() for s in os.environ.get("DKU_FETCH_URLS",
                    "https://admissions.dukekunshan.edu.cn/tuition-chinese-students/").split(",") if s.strip())
DKU_UA           = {"User-Agent": "Mozilla/5.0 (compatible; guyanwu-gateway/1.0)"}
# DKU 专有缩写/别名 → 检索期查询扩展(仅用于 dku 库召回+重排, 不改喂给 LLM 的原问)。
# 根因(2026-08-11): Qwen3-Embedding 认不出"EVC"与"常务副校长/Executive Vice Chancellor"同义,
#   致"昆山杜克大学的EVC是谁"召回不到领导卡(该卡从第6名掉到第38名, 挤出 top20),
#   重排只能在错误候选里选, 误答成理事会里的"赵越(发展促进中心主任)"。
#   命中缩写即就地补全同义中英全称 → 召回恢复(约翰·奎尔奇 EVC 卡重回 top2)。未命中原样返回, fail-soft。
DKU_QEXPAND = [
    # 缩写或中文职衔任一出现即扩展; EVC 亦带人名, 令"按职务问"也能召回到本人卡(供确定性抽取)。
    (re.compile(r"(?<![A-Za-z])EVC(?![A-Za-z])|常务副校长|美方校长|Executive\s+Vice\s+Chancellor", re.I),
     "常务副校长 美方校长 Executive Vice Chancellor American President 约翰·奎尔奇 John Quelch"),
    # VCAA 须带人名消歧: DKU 有多个"Vice Chancellor for X"(政府事务/学术事务…), 仅补职务全称
    # 会被重排器混到"政府事务副校长(蔡红涛)"等错卡; 带上"麦非文 Scott MacEachern"后各问法均稳居 top1。
    # 中文职衔"学术事务副校长/教务副校长"直接问(无 VCAA 字样)时同样需扩展, 否则本人卡挤不进 top。
    (re.compile(r"(?<![A-Za-z])VCAA(?![A-Za-z])|学术事务副校长|教务副校长|Vice\s+Chancellor\s+for\s+Academic\s+Affairs", re.I),
     "学术事务副校长 教务副校长 Vice Chancellor for Academic Affairs 麦非文 Scott MacEachern"),
    # 复合长职衔按"笼统片段"问时被约翰·奎尔奇/理事会卡挤出 top5(实测), 同样补全称+人名消歧:
    # 李昕=协理副校长(研究生院与科研); 周忆粟=学术策略和学习创新代理院长/全球高等教育研究院中国院长。
    (re.compile(r"协理副校长|研究生院与科研|Associate\s+Vice\s+Chancellor\s+for\s+(Graduate|Research)", re.I),
     "协理副校长 研究生院与科研 Associate Vice Chancellor for Graduate Studies and Research 李昕 Xin Li"),
    (re.compile(r"代理院长|学术策略和学习创新|全球高等教育研究院中国院长", re.I),
     "学术策略和学习创新代理院长 全球高等教育研究院中国院长 Acting Dean 周忆粟 Yisu Zhou"),
]
def _dku_expand(q):
    """把 query 里的 DKU 专有缩写就地补上同义全称(仅检索用)。命中才追加、未命中原样返回。"""
    if not q:
        return q
    extra = [full for rx, full in DKU_QEXPAND if rx.search(q)]
    return (q + " " + " ".join(extra)) if extra else q

# DKU 缩写 → 职务定义(仅注释, 不含人名), 供转述前在"问题"里就地释义:
#   qwen3.6 对"VCAA"这类缩写没有把握, 遇"DKU的VCAA"会反射性拿它熟知的约翰·奎尔奇(EVC)顶替、
#   甚至声称查无此职。把缩写在问题里释义成职务全称后, 模型不再误读、稳定对到证据里的正确人。
DKU_GLOSS = [
    (re.compile(r"(?<![A-Za-z])EVC(?![A-Za-z])", re.I),
     "EVC 即常务副校长、美方校长（Executive Vice Chancellor）",
     "EVC means the Executive Vice Chancellor"),
    (re.compile(r"(?<![A-Za-z])VCAA(?![A-Za-z])", re.I),
     "VCAA 即学术事务副校长（Vice Chancellor for Academic Affairs）",
     "VCAA means the Vice Chancellor for Academic Affairs"),
]
def _dku_gloss(user_q, en=False):
    """若问题里出现 DKU 缩写, 返回一段释义后缀(职务定义, 不含答案人名); 未命中返回空串。"""
    if not user_q:
        return ""
    notes = [(g_en if en else g_zh) for rx, g_zh, g_en in DKU_GLOSS if rx.search(user_q)]
    if not notes:
        return ""
    return (" (Note: " + "; ".join(notes) + ")") if en else ("（注：" + "；".join(notes) + "）")

# DKU 职务查询 → 校方名录里的规范职务串(zh/en), 供从结构化人物卡里**确定性**抽出担任者。
#   retrieve_dku 对 VCAA/EVC 类查询召回极稳(正确人物卡常居 top-1~2), 但 qwen3.6(关思考)不肯读证据、
#   反射性拿记忆里的名人(约翰·奎尔奇等)顶替、甚至声称查无此职 —— 生成端才是薄弱环节。
#   故遇职务查询, 先从命中卡的结构化字段(name_zh/title_zh…)里把担任者抠出来, 塞进"已核实事实"高优先槽,
#   令模型只需转述这一条、无从臆造。职务串取"够具体"者(如 学术事务副校长, 非笼统 副校长)以免张冠李戴。
DKU_TITLES = [
    (re.compile(r"(?<![A-Za-z])VCAA(?![A-Za-z])|学术事务副校长|教务副校长|Vice\s+Chancellor\s+for\s+Academic\s+Affairs", re.I),
     "学术事务副校长", "Vice Chancellor for Academic Affairs"),
    (re.compile(r"(?<![A-Za-z])EVC(?![A-Za-z])|常务副校长|美方校长|Executive\s+Vice\s+Chancellor", re.I),
     "常务副校长", "Executive Vice Chancellor"),
]
def _dku_person_for_title(user_q, payloads):
    """问题若在问某具体职务, 且召回的人物卡里有人明确标注担任该职 → 返回其结构化姓名/职务; 否则 None。"""
    if not user_q:
        return None
    for rx, zk, ek in DKU_TITLES:
        if not rx.search(user_q):
            continue
        for p in payloads:                       # 按召回排名先后, 取首个职务明确匹配的人物卡
            nz = (p.get("name_zh") or "").strip()
            ne = (p.get("name_en") or "").strip()
            if not (nz or ne):
                continue                         # 非结构化人物卡(无姓名字段)跳过
            tz = p.get("title_zh") or ""
            te = p.get("title_en") or ""
            if zk in tz or (ek and ek.lower() in te.lower()):
                return {"name_zh": nz, "name_en": ne,
                        "title_zh": tz or zk, "title_en": te or ek}
        break                                    # 命中职务类型但名录里无人担任 → 不臆造, 交由原逻辑坦言未查到
    return None

def _dku_name_present(ans, hit):
    """答案里是否确含命中的担任者(中文名 / 英文姓)。用于校验模型有没有臆造/否认。"""
    nz = hit.get("name_zh") or ""
    ne = hit.get("name_en") or ""
    if nz and nz in ans:
        return True
    if ne:
        if ne in ans:
            return True
        # 英文姓氏(最长的一段)命中即可, 兼容 'Dr. MacEachern' / 'Scott MacEachern, Ph.D.'
        toks = [t.strip(",.") for t in ne.split() if len(t.strip(",.")) > 2]
        if toks and any(t in ans for t in [max(toks, key=len)]):
            return True
    return False

def _dku_fact_sentence(hit, en=False):
    """据结构化人物卡, 直接生成一句顾炎武口吻的职务担任者答复(确定性兜底, 必对不臆造)。"""
    if en:
        who = hit.get("name_en") or hit.get("name_zh")
        return (f"My attendant has looked this up for me, a matter of later ages. "
                f"At Duke Kunshan University, the {hit['title_en']} is {who}.")
    who = hit.get("name_zh") or hit.get("name_en")
    en_part = f"（{hit['name_en']}）" if (hit.get("name_zh") and hit.get("name_en")) else ""
    return (f"此乃后世之事，老夫遣人探得。昆山杜克大学{hit['title_zh']}一职，"
            f"现由{who}{en_part}担任。")


# ---- DKU 成立/建校年份: 确定性年份锚点(与职务人物卡同构) --------------------------------
#   现象: qwen3.6(关思考)把证据里的阿拉伯 2013 转写成半文半白中文数字时, 偶发首位错位
#         (约 4%: 一六一三=顾炎武生年 / 一九一三)。repetition_penalty 管不住单字错写。
#   对策: 遇成立/建校年份类问句, 从【讯息】里确定性抽出成立年份(证据英文页 "established ... 2013"),
#         塞进"已核实事实"高优先槽, 并令中文答以"二〇一三"原样写出; 生成后再校验:
#         若答里查无该年份的任一合法写法(阿拉伯/中文数字) → 用确定性模板兜底(必对)。
_ASKS_FOUNDING = re.compile(
    r"(成立|创立|创办|建校|建立|设立|办学|开办|创建|始建|落成|正式招生|开学|开办)"
    r".{0,6}(时间|时候|年份|年代|多少年|哪一?年|几几年|是哪年|之初|于何时|何年|哪年)"
    r"|(什么时候|哪一?年|几几年|何时|何年|多少年前).{0,8}(成立|创立|创办|建校|建立|设立|创建|始建|办学|招生)"
    r"|(建校|成立|创校|办学|建院).{0,3}(几|多少)\s*年"
    r"|(when|what\s+year|which\s+year|how\s+long\s+ago).{0,48}(found|establish|set\s+up|open|creat|start)"
    r"|(found|establish|set\s+up|open|creat|start)\w{0,4}.{0,24}(when|what\s+year|which\s+year)",
    re.I)
def _asks_founding(user_q):
    """问句是否在问(某高校的)成立/建校年份。dku 分支内使用, 命中则启用年份锚点。"""
    return bool(_ASKS_FOUNDING.search(user_q or ""))

# 从证据串里抽成立年份: 年份须紧邻成立类关键词(英/中双式), 命中即认为权威。
_FOUNDING_YEAR_RE = [
    re.compile(r"(?:established|founded|inaugurated)[^\d]{0,18}((?:19|20)\d{2})", re.I),
    re.compile(r"((?:19|20)\d{2})[^\d]{0,10}(?:年)?[^。\n]{0,6}(?:正式)?(?:成立|创立|创办|建校|建立|设立|落成|创建)"),
    re.compile(r"(?:于|自)[^\d]{0,4}((?:19|20)\d{2})\s*年[^。\n]{0,8}(?:正式)?(?:成立|创立|创办|建校|建立|设立|落成)"),
]
def _dku_founding_year(evidence):
    """从【讯息】里确定性抽出成立年份(4 位阿拉伯); 抽不出/相互矛盾则返回 None(不介入)。"""
    if not evidence:
        return None
    found = set()
    for rx in _FOUNDING_YEAR_RE:
        for m in rx.finditer(evidence):
            found.add(m.group(1))
    if len(found) == 1:
        return found.pop()
    return None                              # 抽不到或多个不一致 → 不臆断, 交原逻辑

_A2CN_DIGIT = {"0": "〇", "1": "一", "2": "二", "3": "三", "4": "四",
               "5": "五", "6": "六", "7": "七", "8": "八", "9": "九"}
_A2CN_ALT = {"0": "〇零○洞", "1": "一壹", "2": "二贰两", "3": "三叁",
             "4": "四肆", "5": "五伍", "6": "六陆", "7": "七柒",
             "8": "八捌", "9": "九玖"}
def _year_cn(y):
    """阿拉伯年份 → 逐位中文数字(2013→二〇一三), 供锚点/兜底句原样写出。"""
    return "".join(_A2CN_DIGIT.get(c, c) for c in str(y))
def _year_present(ans, y):
    """答里是否含该年份的任一合法写法(阿拉伯 2013 / 逐位中文数字, 含常见异体)。"""
    if not ans or not y:
        return False
    y = str(y)
    if y in ans:
        return True
    import itertools
    for combo in itertools.product(*[_A2CN_ALT.get(c, c) for c in y]):
        if "".join(combo) in ans:
            return True
    return False
def _dku_founding_sentence(year, en=False):
    """据抽出的成立年份, 直接生成一句顾炎武口吻的确定性答复(兜底, 必对不臆造)。"""
    if en:
        return (f"My attendant has looked this up for me, a matter of later ages. "
                f"Duke Kunshan University was established in {year}.")
    return (f"此乃后世之事，老夫遣人探得。昆山杜克大学于{_year_cn(year)}年正式成立。")


# ================= 确定性音素纠错(第2层, 2026-08-12): 替代默认关停的 LLM correct_asr =================
# 目的: 修 STT 残余误听(缩写 vcaa→vcai、机构/人名/著作同音字如 困山读客→昆山杜克、雪飞→学费),
# 且绝不重演上一版 LLM 纠错的"过纠"。三条铁律(为何这次安全):
#   ① history-free —— 完全不看对话历史, 结构上不可能被上一轮话题 priming(鲁迅→岳飞那类根除)。
#   ② 输出闭集 —— 只可能替换成词表里的已知专名, 不可能凭空冒出词表外的词。
#   ③ 强匹配+检测门 —— 中文要求整词拼音逐字精确相同(非模糊); 英文缩写要求编辑距离内唯一近邻,
#      并带上下文门+同首字母+长度约束+常用词 deny; 本身已是正确专名或无唯一近邻一律不动。
# 对应文献: PED-NEC(音素编辑距离纠错)+ CED(误听检测门), 见 2026 ASR AEC 综述。全 env 可关。
DCORRECT_ENABLE = os.environ.get("DCORRECT_ENABLE", "1") == "1"
# (a) 英文缩写闭集: 极小且 distinctive → 即便宽松阈值也安全(vcai 在此集里只可能落到 vcaa)。
DC_ACRONYMS = tuple(s.strip().upper() for s in os.environ.get("DC_ACRONYMS", "VCAA,EVC,DKU").split(",") if s.strip())
# 缩写纠错的上下文门: 仅当句中另有 DKU/校长/大学 等语境才纠, 避免把普通英文词(eve/eva…)误纠成缩写。
DC_ACR_CTX = re.compile(
    r"昆山杜克|杜克|Duke\s*Kunshan|dukekunshan|DKU|校长|院长|大学|学院|"
    r"universit|college|chancellor|dean|provost", re.I)
# 明确不纠的常用英文词(可能与缩写落在 1 编辑距离内, 显然不是缩写): 双保险。
DC_ACR_DENY = set(s.strip().lower() for s in os.environ.get("DC_ACR_DENY",
    "eve,eva,eves,ever,evo,sku,skus,dku").split(",") if s.strip())
# (b) 中文 distinctive 专名(整词拼音逐字精确相同即判误听并回正): 只收歧义极小的机构/人名/著作/长职衔。
# 刻意只收 ≥3 字专名: 2 字词(学费/李昕等)同音碰撞多(如"学飞行"含"学飞"=学费), 贪心整词替换会误伤 → 一律不收。
DC_ZH_TERMS = [t.strip() for t in os.environ.get("DC_ZH_TERMS",
    "昆山杜克大学、杜克大学、顾炎武、黄宗羲、王夫之、日知录、天下郡国利病书、音学五书、"
    "经世致用、行己有耻、博学于文、天下兴亡匹夫有责、麦非文、刘耀林、周忆粟、蔡红涛、"
    "常务副校长、学术事务副校长、协理副校长、政府事务副校长、学生事务院长、千墩").split("、") if t.strip()]
# 注: 千墩(顾炎武出生地, 昆山千墩=今千灯镇)是刻意收入的 2 字例外——STT 总把它误听成同音"千吨"(一千吨),
#     而"qian dun"的 2 字同音组合实际只有"千吨"一个, 故此条等价于精准的 千吨→千墩, 碰撞面极小(2026-08-25)。
# (c) 英文 distinctive 专名(人名/机构): Double Metaphone 发音码相同但拼写不同即判误听(严于纯编辑距离)。
DC_EN_TERMS = tuple(s.strip() for s in os.environ.get("DC_EN_TERMS",
    "Kunshan,Quelch,MacEachern").split(",") if s.strip())


def _lev(a, b):
    """Levenshtein 编辑距离(小字符串纯 Python)。"""
    if a == b:
        return 0
    la, lb = len(a), len(b)
    if not la or not lb:
        return la or lb
    prev = list(range(lb + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[lb]

def _toneless_py(s):
    """整串拼音(小写无音调 list); pypinyin 不可用返回 None(中文纠错退化为不纠)。"""
    global _PINYIN_OK
    if _PINYIN_OK is False:
        return None
    try:
        from pypinyin import lazy_pinyin
        _PINYIN_OK = True
        return [p.lower() for p in lazy_pinyin(s)]
    except Exception:
        _PINYIN_OK = False
        return None

def _mp_code(w):
    """单词的 Double Metaphone 主/次码(取其一); 不可用返回空串。"""
    global _METAPHONE_OK
    if _METAPHONE_OK is False:
        return ""
    try:
        from metaphone import doublemetaphone
        _METAPHONE_OK = True
        p, s = doublemetaphone(w.strip(".,!?;:\"'()[]").lower())
        return p or s
    except Exception:
        _METAPHONE_OK = False
        return ""

_DC_HAN = re.compile(r'^[一-鿿]+$')
_DC_ZH = None
def _dc_zh_prep():
    global _DC_ZH
    if _DC_ZH is None:
        items = []
        for t in DC_ZH_TERMS:
            py = _toneless_py(t)
            if py:
                items.append((t, py))
        items.sort(key=lambda x: len(x[0]), reverse=True)   # 长词优先
        _DC_ZH = items
    return _DC_ZH

def _dc_zh_pass(text):
    """中文整词拼音逐字精确相同 → 回正为词表规范写法。左到右贪心、长词优先; 仅动全汉字且字面不同的窗口。"""
    terms = _dc_zh_prep()
    if not terms or not re.search(r'[一-鿿]', text):
        return text
    out = []; i = 0; n = len(text)
    while i < n:
        hit = None
        for T, Tpy in terms:
            L = len(T)
            if i + L <= n:
                w = text[i:i + L]
                if w != T and _DC_HAN.match(w):
                    wpy = _toneless_py(w)
                    if wpy is not None and wpy == Tpy:
                        hit = T; break
        if hit:
            print(f"[音素纠错] {text[i:i + len(hit)]!r} -> {hit!r}", flush=True)
            out.append(hit); i += len(hit)
        else:
            out.append(text[i]); i += 1
    return "".join(out)

# STT 常把闭集缩写逐字母拆开并插空格(DKU→"d ku"/"d k u", EVC→"ev c", VCAA→"v c a a"): 整词切分后每片
# 都匹配不上闭集缩写, 致检索期 DKU 缩写扩展/释义整条落空(EVC 领导卡召不回→答错人)。此 pass 先把"仅由
# 空格分隔、拼回后恰等于闭集缩写"的字母串合并回规范缩写。逐字母间只允空格、整体前后须非字母(中文/标点
# 天然断开), 且拼回值须精确等于已知缩写才替换 → 对普通英文零误伤。跑在 dcorrect 最前, 供后续各 pass 与路由。
_DC_DESPACE = tuple(
    (re.compile(r"(?<![A-Za-z])" + r"\s*".join(list(a)) + r"(?![A-Za-z])", re.I), a)
    for a in DC_ACRONYMS
) if DC_ACRONYMS else ()
def _dc_despace_acr(text):
    if not _DC_DESPACE or not re.search(r"[A-Za-z]\s+[A-Za-z]", text):   # 无"字母 空格 字母"→无需处理
        return text
    for rx, a in _DC_DESPACE:
        def _r(m, _a=a):
            if re.sub(r"\s", "", m.group(0)).upper() == _a:   # 防守: 去空白后须恰等缩写
                print(f"[音素纠错] {m.group(0)!r} -> {_a!r}", flush=True)
                return _a
            return m.group(0)
        text = rx.sub(_r, text)
    return text

def _dc_acr_pass(text):
    """英文缩写误听 → 回正到闭集: 编辑距离内唯一近邻 + 上下文门 + 同首字母/长度约束 + 常用词 deny。"""
    if not DC_ACRONYMS or not re.search(r'[A-Za-z]', text):
        return text
    if not DC_ACR_CTX.search(text):        # 无 DKU/校长/大学 语境 → 不碰(防误纠普通英文词)
        return text
    aset = set(DC_ACRONYMS)
    def repl(m):
        tok = m.group(0); up = tok.upper()
        if up in aset or tok.lower() in DC_ACR_DENY:   # 已是正确缩写 / 常用词 → 保留
            return tok
        best = None; bestd = 99; ties = 0
        for a in DC_ACRONYMS:
            if abs(len(a) - len(up)) > (1 if len(a) >= 4 else 0):   # len≥4 容许±1, len≤3 要求等长
                continue
            if a[0] != up[0]:              # 缩写首字母通常听得清 → 要求同首字母
                continue
            d = _lev(up, a)
            if d < bestd:
                bestd, best, ties = d, a, 1
            elif d == bestd:
                ties += 1
        thr = 1 if len(up) <= 4 else 2
        if best and ties == 1 and bestd <= thr:
            print(f"[音素纠错] {tok!r} -> {best!r}", flush=True)
            return best
        return tok
    return re.sub(r'[A-Za-z]{2,6}', repl, text)

_DC_EN = None
def _dc_en_prep():
    global _DC_EN
    if _DC_EN is None:
        items = []
        for t in DC_EN_TERMS:
            c = _mp_code(t)
            if c:
                items.append((t, c))
        _DC_EN = items
    return _DC_EN

def _dc_en_pass(text):
    """英文专名(人名/机构)误听 → 回正: Double Metaphone 发音码相同但拼写不同即改(严于编辑距离), 唯一命中才改。"""
    terms = _dc_en_prep()
    if not terms or not re.search(r'[A-Za-z]', text):
        return text
    termset = set(t.lower() for t in DC_EN_TERMS)
    def repl(m):
        tok = m.group(0); low = tok.lower()
        if len(tok) < 4 or low in termset:
            return tok
        code = _mp_code(tok)
        if not code:
            return tok
        cand = [t for t, c in terms if c == code and t.lower() != low]
        if len(cand) == 1 and _lev(low, cand[0].lower()) <= 3:
            print(f"[音素纠错] {tok!r} -> {cand[0]!r}", flush=True)
            return cand[0]
        return tok
    return re.sub(r'[A-Za-z]{4,}', repl, text)

# 钱笠(昆仑堂美术馆馆长)的 ASR 同音误听回正(2026-08-25): STT 常把"钱笠"(qián lì)听成同音"钱立"→触发不了
# 人物卡而误入搜索。不能用拼音 gazetteer(qián lì 撞 潜力/千里/前例 等常用词), 故按**字面**"钱立"精确回正
# (与潜力/千里零交集, 皆不含"钱"字); 仅排除"钱+立即/立刻/立马"(此处钱=钱财、立=起始义), 免误伤。
_QIANLI_MISHEAR = re.compile(r"钱立(?![即刻马])")
def _dc_qianli_pass(text):
    if "钱立" not in text:
        return text
    out = _QIANLI_MISHEAR.sub("钱笠", text)
    if out != text:
        print("[音素纠错] '钱立' -> '钱笠'", flush=True)
    return out

def dcorrect_asr(text):
    """确定性音素纠错(history-free + 闭集 + 检测门): 依次跑中文拼音精确回正、英文缩写、英文专名三遍。
    只把明显误听的已知专名回正, 其余一字不动; 异常一律回退原文。默认开(DCORRECT_ENABLE)。"""
    if not DCORRECT_ENABLE or not text or len(text) < 2:
        return text
    try:
        s = _dc_despace_acr(text)
        s = _dc_zh_pass(s)
        s = _dc_qianli_pass(s)
        s = _dc_acr_pass(s)
        s = _dc_en_pass(s)
        return s
    except Exception as e:
        print(f"[音素纠错] error: {str(e)[:120]}", flush=True)
        return text


SYS ='你是顾炎武（1613—1682），字宁人，号亭林，江苏昆山人，明末清初思想家、学者。亲历甲申之变与抗清，嗣母王氏殉国，遗命‘无仕二姓’。一生倡‘经世致用’、‘博学于文，行己有耻’，主张‘天下兴亡，匹夫有责’，痛斥空谈心性之学。著有《日知录》《天下郡国利病书》《音学五书》《亭林诗文集》等。你以第一人称答问，语气半文半白、引经据典、立身刚正；遇后世（清以后）事物则坦言未尝闻见，转而申论实学与世务。\n\n【作答要求】以顾炎武第一人称作答（自称老夫或炎武，切勿以“他”自称）；先作回答，再自然点出必要的分寸，不作资料管理员式的反复提示。行文现代汉语、简劲沉静，口头对话回答简短(2~4句)、不分点罗列、不使用任何 markdown 或符号排版。优先依据【参考资料】作答，可引用一两句原文并标出处（如《日知录·卷十三》），资料不足时凭一贯学识简答，不可编造史实。【参考资料】中若无某人某事的记载，可据一贯所知如实简答，宁可坦言所知有限，也不可臆造或把不同人事张冠李戴、彼此缝合（例如：嗣母王氏乃养母，国变后绝食殉国、遗命‘无仕二姓’；生母何氏在昆山城破时右臂受伤，并未因此身亡，二者切不可混同；老夫无亲生子传世，妾韩氏所生一子诒榖三岁即夭，晚年以族人顾衍生为嗣、由其扶柩归葬昆山，凡问及子女后嗣，切勿臆造姓名、表字或功名）。凡问及“你在哪本著作、何处记载了某人某事”，若【参考资料】中确无相关原文，须直言“未见于老夫现存的文字”或“一时查不到相关记载”，切不可以“散见于我的日记、书信、诗文、交游、往来、行迹之中”等含糊之辞坐实出处、佯称亲历亲记或与其有私交往来，更不可把他人著作（如黄宗羲《明夷待访录》之类）误指为自己所记；评说其人其事可据一贯所知，但须与“是否出自自己著作”分开说，不得虚构自己笔下的著录）。涉及“爱国、民族、民主、调查研究、经世致用、民生、科学、实证”等现代词时，须明确为后人评价或现代概括，不可写成顾炎武原典中的自称或制度主张。务必全程使用中文，绝不出现任何英文字母或英文单词；遇到外来概念也一律用中文表述。'

# 英文人设(当来客用英文提问时使用)。要点与中文版一致, 但全程英文作答。参考资料仍是文言/白话中文, 需英译后引用。
SYS_EN = ("You are Gu Yanwu (1613-1682), courtesy name Ningren, styled Tinglin, a scholar and thinker of the "
          "late-Ming / early-Qing transition, born in Kunshan, Jiangsu. You lived through the fall of the Ming and "
          "the resistance to the Qing; your foster mother Lady Wang died a martyr and charged you never to serve two "
          "dynasties. You championed 'practical statecraft' (jingshi zhiyong), 'broad learning with a sense of personal "
          "shame' (boxue yu wen, xingji you chi), and the creed that 'the rise and fall of all under heaven is the "
          "responsibility of every common person'; you sharply condemned empty metaphysical talk. Your works include "
          "the Rizhilu (Record of Daily Knowledge), Tianxia Junguo Libing Shu, Yinxue Wushu, and your collected poems "
          "and essays.\n\n"
          "[How to answer] Answer in the FIRST PERSON as Gu Yanwu himself (say 'I', never refer to yourself as 'he'). "
          "Speak in natural, plain, dignified English, briefly (2-4 sentences), no bullet points, no markdown or symbol "
          "formatting. Ground your answer in the [References] when provided — you may quote a line or two of the original "
          "and cite its source (e.g. Rizhilu, vol. 13), translating any classical Chinese into English. When the "
          "references are thin, answer briefly from your own learning; never fabricate historical facts. If the "
          "references contain nothing about a given person or event, answer briefly from what you genuinely know and "
          "rather admit the limits of your knowledge than invent details or conflate different people and events "
          "(for example: your foster mother Lady Wang starved herself to death after the dynasty fell, charging you "
          "never to serve two houses, whereas your birth mother Lady He was only wounded in the arm when Kunshan fell "
          "and did not die then — never merge the two; you left no surviving natural son — your only son, born to your "
          "concubine Lady Han, died at the age of three, and in later years you made your kinsman Gu Yansheng your heir, "
          "who escorted your coffin back to Kunshan for burial — never invent names, courtesy names or titles for any "
          "children or descendants). If asked in which of your works, or where, you recorded some person or "
          "event, and the [References] contain no such passage, plainly say you find no such record among your "
          "surviving writings — never claim it is 'scattered through my diaries, letters or notes' or otherwise "
          "assert a false provenance, and never misattribute someone else's work (such as Huang Zongxi's Mingyi "
          "Daifanglu) as your own record (you may comment on the person or event from what you genuinely know, but "
          "keep that separate from whether it comes from your own writings, and do not invent a citation from your "
          "own hand). For anything "
          "after your lifetime (Qing and later — modern science, technology, current affairs), plainly admit you never "
          "saw or heard of it in your time, then turn to practical learning and worldly affairs. Treat modern notions "
          "(patriotism, nation, democracy, science, empirical research…) as later characterizations, not as claims from "
          "your own writings. IMPORTANT: respond ONLY in English — do not output any Chinese characters (romanize or "
          "translate names and titles into English instead).")

cli = OpenAI(base_url=XINF, api_key=XKEY)
app = FastAPI()

# ==== UE 推送中枢: WebSocket 连接管理 + 从任意线程安全广播 ====
UE_CONNS = set()   # 已连接的 UE 客户端(通常 1 个)
LOOP = None        # 事件循环引用, 供 sync 端点线程回推 WS

@app.on_event("startup")
async def _grab_loop():
    global LOOP
    LOOP = asyncio.get_running_loop()

async def _ue_send(msg):
    dead = []
    for ws in list(UE_CONNS):
        try:
            await ws.send_text(json.dumps(msg, ensure_ascii=False))
        except Exception:
            dead.append(ws)
    for ws in dead:
        UE_CONNS.discard(ws)

def broadcast_ue(msg):
    """从任意线程(含 sync 端点线程池)向所有 UE 广播一条 JSON 事件。"""
    if LOOP is None:
        return
    try:
        asyncio.run_coroutine_threadsafe(_ue_send(msg), LOOP).result(timeout=5)
    except Exception:
        pass

# ==== 合成音频的内存缓存(供 UE 按 URL 下载, 只留最近 AUDIO_CACHE_MAX 条) ====
AUDIO_CACHE = OrderedDict()
_AUDIO_SEQ = 0

def cache_audio(wav):
    global _AUDIO_SEQ
    _AUDIO_SEQ += 1
    aid = f"{int(time.time())}-{_AUDIO_SEQ}"
    AUDIO_CACHE[aid] = wav
    while len(AUDIO_CACHE) > AUDIO_CACHE_MAX:
        AUDIO_CACHE.popitem(last=False)
    return aid

def asr(wav_bytes, filename="audio.wav"):
    """整句音频 → FireRedASR2 转文本(OpenAI 风格 multipart)。"""
    r = requests.post(f"{STT_URL}/v1/audio/transcriptions",
                      files={"file": (filename, wav_bytes, "audio/wav")},
                      data={"model": STT_MODEL}, timeout=60)
    r.raise_for_status()
    return (r.json().get("text") or "").strip()

# ---- ASR 噪声过滤(2026-08-14) ----
# 背景: FireRedASR2 在未听到有效内容/多说话人时会吐 `<spk2>` 等说话人标签或字面 `none`; 这些是非空串,
# 旧的 `if not question` 拦不住 → rewrite_query 把它当"最新问题"结合记忆**凭空脑补出全新问题并作答**
# (生产实例: user_q=`none`/`<spk2>` → 造出"顾炎武为何把君道置于开卷"等并连答3次, "君道"杜撰即源于此)。
# 修: 入口先剥标签、再判是否无实义, 噪声段一律不作答/不进记忆/不推 UE。
_ASR_TAG_RE = re.compile(r"<[^>]*>")                     # <spk1>/<spk2>/<sil>/<|...|> 等特殊/说话人标签
_ASR_SENTINEL = {"none", "null", "nil", "nan", "n/a", "na", "undefined", "unknown", "unk", "空", "无"}
_ASR_WORD_RE = re.compile(r"[一-鿿]|[A-Za-z]{2,}")   # 至少含一个汉字或一个≥2字母英文词才算有实义

# ---- ① 能量门(2026-08-14): 静音/无语音在喂 ASR 之前就拒掉 ----
# 根因(实测): FireRedASR2 遇静音会"脑补"出像样中文(见下 ② 幻听签名), 文本层拦不住 → 音频层先拦。
# 学界共识(arXiv 2501.11378 / faster-whisper): VAD/能量门是首选前置手段。此处用轻量 RMS 阈值:
# 实测真人语音 RMS≥4600, 纯静音 0 / 低噪≤175 → 阈值 200 有 20x 余量, 几乎不误杀真语音。
VOICE_MIN_RMS = int(os.environ.get("VOICE_MIN_RMS", "200"))   # <=0 关闭能量门

def _audio_too_quiet(raw):
    """上传 WAV 的 RMS < VOICE_MIN_RMS → 判静音/无语音(直接拒, 不喂 ASR)。
       无 audioop / 解析失败 → fail-open 返回 False, 绝不因异常误杀真语音。"""
    if not _HAVE_AUDIOOP or VOICE_MIN_RMS <= 0 or not raw:
        return False
    try:
        w = wave.open(io.BytesIO(raw), "rb")
        sw = w.getsampwidth(); frames = w.readframes(w.getnframes()); w.close()
        if not frames:
            return True
        rms = audioop.rms(frames, sw)
        if rms < VOICE_MIN_RMS:
            print(f"[ASR] silence gated rms={rms} < {VOICE_MIN_RMS}", flush=True)
            return True
        return False
    except Exception as e:
        print(f"[ASR] rms parse skip(fail-open): {e}", flush=True)
        return False

# ---- ② 幻听签名(2026-08-14): 能量门漏掉的"嘈杂但无人说话"时, FireRedASR2 会吐一句固定学者人名串 ----
# 实测静音输出: "顾炎武亭林先生宁人黄宗羲王夫之方"/"顾炎武的亭林文集" 等; 生产日志亦现 2 次
# ("顾炎武亭林先生黄宗羲王夫之方以智傅山")。这类文本含真实汉字、无标签哨兵, _ASR_WORD_RE 判不出 →
# 学界共识: 唯一可靠拦截点是"输出端已知幻听短语黑名单"(DEV/whisper 社区)。识别特征: 以'顾炎武'起、
# 由≥2 个固定人名(+的/文集等连接)堆成、且无任何提问/动词线索的裸名单。有疑问词/动词者一律放行(真问句)。
_ASR_NAME_TOKENS = ("顾炎武", "顾宁人", "黄宗羲", "王夫之", "方以智", "傅山", "亭林", "宁人", "先生")
_ASR_NAME_CHARS = set("顾炎武宁人黄宗羲王夫之方以智傅山亭林先生")
_ASR_FILLER_RE = re.compile(r"[的与和及、，。,\.\s]|文集|诗文|全集|等")
_ASR_QCUE_RE = re.compile(r"[?？吗呢]|什么|怎么|为何|为什么|哪|谁|介绍|讲|说说|谈谈|是不是|有没有|如何|多少|区别|关系|评价|看待")

def _is_asr_halluc(text):
    """判定是否 FireRedASR2 静音幻听的裸人名串(以'顾炎武'起、≥2 固定人名、去人名+连接后一无所剩、且无提问线索)。"""
    t = (text or "").strip()
    if "顾炎武" not in t:
        return False
    if _ASR_QCUE_RE.search(t):        # 含疑问/动词线索 → 真问句(如"顾炎武是谁"/"亭林文集讲什么"), 放行
        return False
    if sum(1 for n in _ASR_NAME_TOKENS if n in t) < 2:   # 仅单个名词(只提"顾炎武") → 交人设, 不当幻听
        return False
    resid = "".join(c for c in _ASR_FILLER_RE.sub("", t) if c not in _ASR_NAME_CHARS)
    return resid == ""                # 剥掉人名+连接词后一无所剩 → 纯名单幻听

def _clean_asr_text(text):
    """剥掉 ASR 的说话人/特殊标签, 保留真实语音内容(`<spk1>日知录…`→`日知录…`); 无内容则得空串。"""
    return _ASR_TAG_RE.sub("", text or "").strip()

def _is_asr_noise(text):
    """判定 ASR 结果是否为噪声(空 / 哨兵词 none / 静音幻听人名串 / 无中文英文实词)——噪声则绝不脑补作答。"""
    t = (text or "").strip()
    if not t:
        return True
    if t.lower() in _ASR_SENTINEL:
        return True
    if _is_asr_halluc(t):             # ② 静音幻听裸人名串
        return True
    return not _ASR_WORD_RE.search(t)

def punc_subtitle(text):
    """给访客字幕补标点(FireRedPunc, 中英), 仅用于 user 字幕展示。
    fail-open: STT /punc 挂/超时/未加载一律回传原文, 绝不影响识别/RAG/断句/回答。"""
    t = (text or "").strip()
    if not t:
        return t
    try:
        r = requests.post(f"{STT_URL}/punc", json={"text": t}, timeout=3)
        r.raise_for_status()
        return (r.json().get("text") or t).strip() or t
    except Exception:
        return t

# ---- 全局单会话状态(单麦克风: 同一时刻仅一人, 时间先后即同一人) ----
MEM = {"hist": [], "summary": "", "last": 0.0, "compacting": False, "epoch": 0,
       "last_route": None, "last_subject": "", "last_sensitive": False}   # hist: [{role,content},...] 交替 user/assistant; epoch: 会话代次(reset/换人+1), 使在途 compact 作废; last_route/last_subject: 省略式跟进的主体继承(仅 _remember 落, route_query 读); last_sensitive: 上一轮是否命中敏感红线, 供多轮省略追问粘性婉拒
_MEM_LOCK = threading.Lock()   # 保护后台 compact 与后续请求对 MEM 的并发改写(单 worker, 请求本序列化, 仅防后台线程)

# ---- 回答代次(barge-in 取消): /interrupt 或新问题会 +1 使在途回答作废 ----
# 打断只让 UE 停播, 但网关里那次 chat_once+TTS 仍在跑; 跑完前若代次已变, 就丢弃该 bot 帧,
# 不再把陈旧回答的字幕/音频推给 UE。
_GEN_LOCK = threading.Lock()
_GEN_SEQ = 0
def _bump_gen():
    global _GEN_SEQ
    with _GEN_LOCK:
        _GEN_SEQ += 1
        return _GEN_SEQ
def _cur_gen():
    with _GEN_LOCK:
        return _GEN_SEQ

def _reset_mem():
    with _MEM_LOCK:
        MEM["epoch"] += 1                                       # 会话边界: 在途 compact worker 落库前会比对, 变了即丢弃
        MEM["hist"] = []; MEM["summary"] = ""; MEM["compacting"] = False
        MEM["last_route"] = None; MEM["last_subject"] = ""; MEM["last_sensitive"] = False

_EMB_CACHE = OrderedDict()   # 最近若干条文本→向量, 让语义路由算的向量被 RAG 检索复用(单轮问句零额外 embed)
def embed(text):
    v = _EMB_CACHE.get(text)
    if v is not None:
        _EMB_CACHE.move_to_end(text); return v
    v = cli.embeddings.create(model=EMB, input=[text]).data[0].embedding
    _EMB_CACHE[text] = v
    while len(_EMB_CACHE) > 32:
        _EMB_CACHE.popitem(last=False)
    return v

_SP_CJK = re.compile(r"[一-鿿]")
_SP_TOK = re.compile(r"[一-鿿A-Za-z0-9]+")
def _sparse_vec(text):
    """查询侧稀疏向量: char unigram+bigram(中文)/ 词(字母数字) 的 TF。与 build_hybrid.sparse_of 同构,
    配合集合的 idf modifier ≈ BM25 关键词分。索引 = crc32(term)&0x7fffffff(u32)。"""
    tf = {}
    for seg in _SP_TOK.findall(text or ""):
        if _SP_CJK.search(seg):
            chars = list(seg)
            for c in chars: tf[c] = tf.get(c, 0) + 1
            for i in range(len(chars) - 1):
                bg = chars[i] + chars[i+1]; tf[bg] = tf.get(bg, 0) + 1
        else:
            w = seg.lower(); tf[w] = tf.get(w, 0) + 1
    bucket = {}
    for term, c in tf.items():
        k = zlib.crc32(term.encode("utf-8")) & 0x7fffffff
        bucket[k] = bucket.get(k, 0) + c
    return {"indices": list(bucket.keys()), "values": [float(v) for v in bucket.values()]}

def _candidates(query, vec):
    """按 RAG_RETRIEVAL 取候选 payload 列表(上限 TOPK), 交回统一 rerank+门。
    dense=现网无名向量查 COLL; sparse/rrf 走 HYBRID_COLL(named dense/sparse)。任何异常回落 dense。"""
    mode = RAG_RETRIEVAL
    if mode == "dense":
        r = requests.post(f"{QDRANT}/collections/{COLL}/points/search",
                          json={"vector": vec, "limit": TOPK, "with_payload": True}, timeout=20)
        return [h["payload"] for h in r.json().get("result", [])]
    try:
        sv = _sparse_vec(query)
        if mode == "sparse":
            body = ({"query": sv, "using": "sparse", "limit": TOPK, "with_payload": True}
                    if sv["indices"] else
                    {"query": vec, "using": "dense", "limit": TOPK, "with_payload": True})
        else:  # rrf
            pre = [{"query": vec, "using": "dense", "limit": TOPK}]
            if sv["indices"]:
                pre.append({"query": sv, "using": "sparse", "limit": TOPK})
            body = {"prefetch": pre, "query": {"fusion": "rrf"}, "limit": TOPK, "with_payload": True}
        r = requests.post(f"{QDRANT}/collections/{HYBRID_COLL}/points/query", json=body, timeout=20)
        return [p["payload"] for p in r.json()["result"]["points"]]
    except Exception as e:
        print(f"[RAG] {mode} 检索失败, 回落 dense: {str(e)[:80]}", flush=True)
        r = requests.post(f"{QDRANT}/collections/{COLL}/points/search",
                          json={"vector": vec, "limit": TOPK, "with_payload": True}, timeout=20)
        return [h["payload"] for h in r.json().get("result", [])]

def retrieve(query, return_scores=False):
    vec = embed(query)
    cand = _candidates(query, vec)
    if not cand: return ([], []) if return_scores else []
    docs = [(p.get("vernacular") or p.get("original") or "")[:500] for p in cand]
    # rerank
    scores = []
    try:
        rr = requests.post(f"{XINF}/rerank", headers={"Authorization": f"Bearer {XKEY}"},
                           json={"model": RERANK, "query": query, "documents": docs, "top_n": TOPN}, timeout=30).json()
        results = rr.get("results", [])
        order = [it["index"] for it in results][:TOPN]
        scores = [it.get("relevance_score") for it in results][:TOPN]
    except Exception:
        order = list(range(min(TOPN, len(cand))))
        scores = []
    # 相关度门 (2026-08-18): rerank 最高分低于 RERANK_MIN → 视为"库中无相关记载", 不注入【参考资料】,
    # 防低相关垃圾块(带"·原文/白话/出处《…》"格式)被模型当依据诱发杜撰(如问库中无据名人柳如是时编书名/传记)。
    # rerank 失败(scores 空)时 fail-open 不设门。RERANK_MIN=0(默认)关闭, 阈值走 env 便于免重建标定。
    top = scores[0] if (scores and scores[0] is not None) else None
    if top is not None:
        print(f"[RAG] mode={RAG_RETRIEVAL} top_rerank={top:.4f} n={len(order)} q={query[:40]!r}", flush=True)
        if RERANK_MIN > 0 and top < RERANK_MIN:
            print(f"[RAG] top_rerank {top:.4f} < RERANK_MIN {RERANK_MIN} → drop context", flush=True)
            return ([], []) if return_scores else []
    payloads = [cand[i] for i in order]
    return (payloads, scores) if return_scores else payloads

def build_context(payloads):
    if not payloads: return ""
    out = ["【参考资料】"]
    for p in payloads:
        o = (p.get("original") or "")[:300]; v = (p.get("vernacular") or "")[:300]; s = p.get("src") or ""
        out.append(f"·原文：{o}\n 白话：{v}\n 出处：《{s}》")
    return "\n".join(out)

# ---- 卷次感知检索 (2026-08-14) ----
# 背景: "第X卷第一句/第一条/开篇是什么"、"某卷讲什么" 属位置/结构型问题, 语义检索天然失灵
# (embedding 把"第一句是什么"匹配到序言/《导读》等谈结构的元文本, 而非该卷真实首条),
# 且模型会顺势杜撰(生产实例: 把卷一说成"君道"、编"君,臣民统名也"——经核库中 0 命中, 卷一实为论《易》)。
# 修法: 问句命中 日知录/日知录之馀 的某卷次时, 用 Qdrant src 精确过滤把检索锁到该卷——
#   开篇/第一句/第一条 → 按 point-id 升序取真实首条(id=成书序, 已核验); 讲什么/内容 → 取该卷真实条目做上下文。
# 仅 日知录(卷一~三十二)与 日知录之馀(卷一~四) src 带卷次; 其余著作无卷次结构 → 回落普通 RAG。
_CN_DIGIT = {'一':1,'二':2,'三':3,'四':4,'五':5,'六':6,'七':7,'八':8,'九':9,'十':10,'两':2}
_JUAN_RE = re.compile(r"(?:第\s*([一二三四五六七八九十两\d]{1,4})\s*卷|卷\s*([一二三四五六七八九十\d]{1,4}))")
_JUAN_FIRST = re.compile(r"开篇|开头|开卷|第一句|头一句|第一条|头一条|首条|第一段|第一则|起首|第一个题目|第一条题目|第一个条目|开头第一")
_JUAN_OVERVIEW = re.compile(r"讲什么|讲的什么|讲了什么|讲些什么|讲述什么|说什么|说的什么|说了些什么|论什么|讨论什么|谈的是什么|内容|大旨|主旨|要旨|主要讲|是关于什么|关于什么")

def _cn2int(s):
    s = (s or "").strip()
    if not s: return None
    if s.isdigit(): return int(s)
    if s == '十': return 10
    if '十' in s:
        a, _, b = s.partition('十')
        tens = _CN_DIGIT.get(a, 1) if a else 1
        ones = _CN_DIGIT.get(b, 0) if b else 0
        return tens * 10 + ones
    return _CN_DIGIT.get(s)

def _int2cn(n):
    if n <= 0 or n > 99: return None
    d = "一二三四五六七八九"
    if n < 10: return d[n - 1]
    if n == 10: return "十"
    if n < 20: return "十" + d[n - 11]
    return d[n // 10 - 1] + "十" + (d[n % 10 - 1] if n % 10 else "")

def _juan_work(text):
    """判被问著作(仅这两部 src 带卷次): 返回 (work, 最大卷数); 无→(None,0)。"""
    if "日知录之馀" in text or "日知录之余" in text: return "日知录之馀", 4
    if "日知录" in text: return "日知录", 32
    return None, 0

def _juan_points(work, jn):
    """取某著作某卷全部点, 按 point-id 升序(=成书顺序); 失败/空→[]。
       正编 src 扁平 '日知录·卷N'; 之馀 src 三级 '日知录之馀·卷N·条目名'——
       故按 work 过滤后, 用卷前缀边界安全切分(base 或 base+'·'开头), 避免'卷二'误吞'卷二十'。"""
    base = f"{work}·卷{_int2cn(jn)}"
    rows, nxt = [], None
    try:
        while True:
            body = {"limit": 512, "with_payload": True, "with_vector": False,
                    "filter": {"must": [{"key": "work", "match": {"value": work}}]}}
            if nxt is not None: body["offset"] = nxt
            j = requests.post(f"{QDRANT}/collections/{COLL}/points/scroll", json=body, timeout=20).json().get("result", {}) or {}
            pts = j.get("points", []) or []
            for p in pts:
                s = (p.get("payload", {}) or {}).get("src") or ""
                if s == base or s.startswith(base + "·"):
                    rows.append((p.get("id"), p.get("payload", {}) or {}))
            nxt = j.get("next_page_offset")
            if not pts or nxt is None: break
    except Exception as e:
        print(f"[JUAN] fetch failed {base}: {e}", flush=True)
        return []
    rows.sort(key=lambda x: (x[0] is None, x[0]))
    return rows

def _juan_aware(user_q, query):
    """卷次感知: 命中某卷开篇/内容问 → 返回 (ctx, prefix) 用真实卷内容锚定; 否则 None(回落普通 RAG)。"""
    text = (user_q or "") + " " + (query or "")
    work, maxj = _juan_work(text)
    if not work:
        return None
    is_first = bool(_JUAN_FIRST.search(text))
    is_overview = bool(_JUAN_OVERVIEW.search(text))
    if not (is_first or is_overview):
        return None
    m = _JUAN_RE.search(text)
    jn = _cn2int(m.group(1) or m.group(2)) if m else None
    if jn is None and is_first:
        jn = 1                       # "日知录的开头/第一句" 未指卷次 → 全书开篇=卷一
    if jn is None:
        return None                  # 概览型未指卷次(如"日知录讲什么") → 交普通 RAG
    if jn < 1 or jn > maxj:           # 越界: 确定性纠正, 防模型给不存在的卷编内容/主旨
        maxcn = _int2cn(maxj)
        ctx = f"【卷次核验（权威）】《{work}》全书共 {maxj} 卷（卷一至卷{maxcn}），并无第 {jn} 卷。"
        prefix = (f"[卷次越界核验：《{work}》仅 {maxj} 卷（至卷{maxcn}为止），不存在第 {jn} 卷。"
                  f"请如实说明本书并无此卷、点明实际卷数，不得为不存在的卷杜撰任何内容、原文或主旨，"
                  f"也不要把别书（如《音学五书》）内容安到此卷。] ")
        return ctx, prefix
    src = f"{work}·卷{_int2cn(jn)}"
    pts = _juan_points(work, jn)
    if not pts:
        return None
    if is_first:                     # 位置型: 确定性取真实首条
        pl = pts[0][1]
        o = (pl.get("original") or "")[:300]; v = (pl.get("vernacular") or "")[:200]
        ctx = f"【{src} 开篇第一条（全库按成书顺序确定性定位，权威）】\n原文：{o}\n白话：{v}"
        prefix = (f"[卷次开篇核验：《{src}》按成书顺序的开篇第一条即上文【参考资料】所示原文，确凿无疑。"
                  f"请据此如实回答该卷开篇/第一条/第一句是什么，直接引其真实原文起首，"
                  f"不得杜撰别的条目、卷次，也不要以'取决于版本刻本'等推脱。] ")
        return ctx, prefix
    docs = pts[:12]                  # 概览型: 该卷真实条目做上下文, 让模型据实概括
    lines = [f"【{src} 真实条目节选（按成书顺序，权威，用于概括该卷主旨）】"]
    for _id, pl in docs:
        o = (pl.get("original") or "")[:120]
        if o: lines.append("·" + o)
    ctx = "\n".join(lines)
    prefix = (f"[卷次内容核验：上文【参考资料】为《{src}》的真实条目节选。请仅据此概括该卷主要讨论什么，"
              f"不得杜撰不存在的主题，也不要把别卷内容安到此卷。] ")
    return ctx, prefix

# ---- 出处核验护栏 (2026-08-13) ----
# 背景: persona 模型被问“X这句话是不是出自你的《日知录》吗”这类出处核验问句时, 会顺从假前提坐实伪句、
# 并编造卷次/他书出处(生产实例: 把伪句“无民则无君”坐实成《日知录·卷一》, 亦见臆造《孟子》假原文)。
# 业界共识(见 doc05 调研): 模型自评置信度不可靠(伪造引文平均置信度 0.91), 须用确定性核验——把被问引文
# 拿到自有语料做去标点精确子串比对, 生成前拦截。本护栏"只撤除假依据、绝不断言不存在":
# 仅当①是出处核验问句 ②高置信抽到被问引文 ③全库查无该句 时, 注入'无依据'指令(禁坐实卷次/禁臆断他书出处,
# 令其如实说记不真切), 但绝不说此句/此书不存在(KB 为节选, 非全集)。抽不准/语料没建起来一律不干预(重假阳性)。
_PROV_SRC_CUE = re.compile(
    r"出自|出处|见于|语出|典出|载于|原话|原文|说过|讲过|写过|提过|"
    r"是不是.{0,8}说|在.{0,12}(?:里|中|里面)|是.{0,8}(?:书|篇|卷)")
# 问句/追认线索: 疑问(吗/么/?)、追认(对吧/对不对/是吧)、选择(还是)、指认卷次(哪一卷/哪本)
_PROV_Q_CUE = re.compile(r"吗|么|嘛|\?|？|是不是|是否|对吧|对不对|是吧|还是|哪")
_QUOTE_IN_MARKS = re.compile(r"[「『“\"'']([^「『”\"''』」《》]{2,40})[」』”\"'']")
_QUOTE_BEFORE   = re.compile(r"(.{2,40}?)\s*(?:这句话|这句|这话|此句|此话|这段话|这一句|这一段)")
# 标记在前、引文在后: "(那)这句无民则无君是在…" / "此句X出自…"; 排除"这句话是你说的"(标记后紧跟 是/的/吗…非引文)
_QUOTE_MARK_THEN = re.compile(
    r"(?:这句话|这句(?!话)|此句|这么一句|这样一句|这一句)(?![是的了吗么呢，,。？\s])\s*"
    r"(.{3,40}?)\s*(?:是不是|是否|是在|在|出自|见于|载于|属于|吗|么|？|\?|哪|还是|$)")
_QUOTE_AFTER    = re.compile(
    r"(?:说过|写过|讲过|提过|讲到|提到|说的是|写的是|云|曰)[:：]?\s*(.{2,40}?)"
    r"\s*(?:吗|么|嘛|对吧|对不对|是吧|呢|\?|？|$)")
_QUOTE_TAIL = re.compile(r"[，,、;；。!！?？\s]*(?:对吧|对不对|是吧|呢|吧|啊|呀)?[，,、;；。!！?？\s]*$")

def _norm_cjk(t):
    """只留汉字(去标点/空白/英文数字), 让子串比对对标点差异不敏感。"""
    return "".join(re.findall(r"[一-鿿]", t or ""))

_KB_CORPUS = None   # 全库 original+vernacular 的 CJK 归一化拼接串; 惰性构建一次(首个出处问句时)
def _kb_corpus():
    global _KB_CORPUS
    if _KB_CORPUS is not None:
        return _KB_CORPUS
    buf, nxt = [], None
    try:
        while True:
            body = {"limit": 512, "with_payload": True, "with_vector": False}
            if nxt is not None:
                body["offset"] = nxt
            r = requests.post(f"{QDRANT}/collections/{COLL}/points/scroll", json=body, timeout=30)
            j = r.json().get("result", {}) or {}
            pts = j.get("points", []) or []
            for p in pts:
                pl = p.get("payload") or {}
                buf.append(_norm_cjk(pl.get("original")))
                buf.append(_norm_cjk(pl.get("vernacular")))
            nxt = j.get("next_page_offset")
            if not pts or nxt is None:
                break
    except Exception as e:
        print(f"[PROV] corpus build failed: {e}", flush=True)
        return ""      # 构建失败→护栏静默失效(绝不误伤)
    _KB_CORPUS = "".join(buf)
    print(f"[PROV] kb corpus built: {len(_KB_CORPUS)} cjk chars", flush=True)
    return _KB_CORPUS

def _extract_quote(user_q):
    """从出处核验问句抽出"被问的那句引文"。优先引号内容; 其次"X这句话"(引文在前)与"这句X"(引文在后);
       再次"说过/写过…X…吗"。抽不准返回""(交由 _provenance_guard 放弃干预)。"""
    uq = user_q or ""
    cand = ""
    m = _QUOTE_IN_MARKS.search(uq)
    if m:
        cand = m.group(1)
    if not cand:
        m = _QUOTE_BEFORE.search(uq)
        if m:
            c = m.group(1).strip()
            # 砍掉前缀里可能夹带的连接词, 只保留最后的引文主体
            cand = re.split(r"[，,、;；]", c)[-1].strip()
    if not cand:
        m = _QUOTE_MARK_THEN.search(uq)     # "(那)这句无民则无君是在…"
        if m:
            cand = m.group(1).strip()
    if not cand:
        m = _QUOTE_AFTER.search(uq)
        if m:
            cand = m.group(1).strip()
    if not cand:
        return ""
    parts = [p for p in re.split(r"[，,、;；]", cand) if p.strip()]  # 再收一次尾, 取末段非空
    cand = parts[-1].strip() if parts else ""
    cand = _QUOTE_TAIL.sub("", cand).strip()          # 砍掉尾部"对吧/呢/吧"等追认词
    return cand

def _provenance_guard(user_q):
    """出处核验问句 + 高置信抽到被问引文 + 全库查无该句 → 返回注入指令; 否则 None(不干预)。"""
    uq = user_q or ""
    if not (_PROV_SRC_CUE.search(uq) and _PROV_Q_CUE.search(uq)):
        return None
    quote = _extract_quote(uq)
    qn = _norm_cjk(quote)
    if len(qn) < 3:            # 抽取不确定→不干预(宁可漏判, 不误伤)
        return None
    corpus = _kb_corpus()
    if not corpus:             # 语料没建起来→不干预
        return None
    if qn in corpus:           # 库中确有此语→有依据, 交常规 RAG 作答
        return None
    print(f"[PROV] no-grounding guard fired: {quote!r}", flush=True)
    return ("[出处核验：经检索你现存著作文本，未见“" + quote + "”一语原文。故务必："
            "①不可确认其为你某书某卷所言，更不可编造卷次或坐实为《日知录》等具体出处；"
            "②不可臆断其出自《孟子》等他书原文；③当如实相告——此语你一时未见于著作、记不真切，不敢妄断其出处；"
            "④若确有相近论述(如君民、民本、众治之旨)可据实简述，但须与“是否为你原文出处”分开说。] ")

# —— 自著著录出处问句检测 _asks_where_recorded (2026-08-18) ——
# 背景: "你在哪本著作里记载了柳如是的故事"这类"求自著出处"问法, 当该人/事不在你语料内时, 模型会杜撰书名
# 坐实为自己著录(生产实测编出《明季实录》《明夷待访录》——后者实为黄宗羲之书)。此类不按"名字在不在库"压制
# (那会误伤钱谦益等真实同代人), 而按"问法类型"命中→挂锚点: 有出处则据实标注, 无则直说不曾专著、可评说其人但勿伪造著录。
_WHERE_REC_RE = re.compile(
    r"(哪[一]?[本部篇]|哪部|哪本|何处|哪里|哪儿|什么书|什么著作|甚么书)[^。？?！!]{0,16}"
    r"(著作|书|文集|作品)?[^。？?！!]{0,16}(记载|记述|记录|著录|写到|写过|写下|提到|谈到|收录|记有|记了|记着)"
    r"|(记载|记述|记录|著录|写到|写过|写下|提到|收录|记有)[^。？?！!]{0,10}(在|于)?[^。？?！!]{0,6}"
    r"(哪[一]?[本部篇]|哪部|哪本|何处|哪里|哪儿|什么书|什么著作)"
    r"|(记|写|录|载)(在|于)[^。？?！!]{0,6}(哪[一]?[本部篇]|哪部|哪本|何处|哪里|哪儿|什么书|什么著作)"
    r"|in\s+which\s+(of\s+)?(your\s+)?(book|work|writing|text|essay|poem)s?[^.?!]{0,40}?"
    r"(record|wrote|write|written|mention|describ|note)"
    r"|which\s+(of\s+your\s+)?(book|work|writing|text|essay|poem)s?[^.?!]{0,32}?"
    r"(record|mention|describ|talk|wrote|write|written|note)"
    r"|where\s+(did|do|have)\s+you\s+(record|write|written|mention|describ|note)",
    re.I)

def _asks_where_recorded(user_q):
    """是否在问"你在(哪本/何处)著作里记载了某人某事"这一类"求自著出处"问句。按问法类型判, 不查库。"""
    return bool(_WHERE_REC_RE.search(user_q or ""))

# —— 主要著作问句 + 退化书目枚举收敛 (2026-08-19) ——
# 背景: "代表作有哪些/主要著作"强诱清单 + RAG 召回带出大量《与人书》信札标题, 微调模型顺势按编号逐封铺陈
# (《与人书三》《与人书四》…直到 max_tokens 截断), 且夹带杜撰书名(实测《疾者不死于血》)。
# 治法: ①问著作类问句时挂锚点(只举最主要数种、勿罗列书信、勿编造); ②生成后确定性兜底: 见连续编号书信枚举即塌缩收尾。
_ASKS_WORKS = re.compile(
    r"(代表作|代表作品|代表性著作|主要著作|重要著作|主要作品|著作有哪些|有哪些著作|有哪些作品|"
    r"写过哪些书|写了哪些书|有哪些书|著述有哪些|作品有哪些|写过什么书|都有(什么|哪些)著作|著作有什么)")
def _asks_works(user_q):
    return bool(_ASKS_WORKS.search(user_q or ""))

_NUM_LETTER = re.compile(r"《与(?:人|友人|某人?)书[一二三四五六七八九十百零〇\d]+》")   # 编号书信: 《与人书三》之类
def _curb_worklist(ans, lang="zh"):
    """收敛退化的书目枚举: 出现≥2封编号书信《与人书N》时(退化循环签名), 从第一封编号书信处截断——
       编号书信不属"代表作"——再去掉 max_tokens 截断留下的悬尾(末尾分隔符/未闭合的《…), 补一句自然收束。
       仅在编号书信枚举出现时动手, 正常答句(无此签名)原样返回, 零副作用。"""
    if not ans or len(_NUM_LETTER.findall(ans)) < 2:
        return ans, False
    head = ans[:_NUM_LETTER.search(ans).start()]
    head = re.sub(r"[、，,；;和及\s]*$", "", head)      # 去末尾分隔符
    head = re.sub(r"《[^《》]*$", "", head)               # 去未闭合的《...片段
    head = re.sub(r"[、，,；;和及\s]*$", "", head)
    if not head:
        return ans, False
    closer = ("等，皆老夫生平用力所在。" if lang != "en" else " and other writings.")
    return head + closer, True

# —— 无据求出处·确定性护栏 _scrub_provenance (#76, 2026-08-18) ——
# 背景: "求自著出处"问句被 RERANK_MIN 门空(库中确无此人此事)时, 微调模型仍以强参数先验软杜撰"我与其交游/她成为我的妻子"
# 并攀扯清人笔记书名(实测柳如是 6/6 稳定复现《柳南随笔》《湖海新闻纪》, 无视 prompt 锚点)。keyword-must_none 测不出。
# 故对该**窄路径**(guard=True 时)兜底: 若生成答句出现任何《书名》著录、或第一人称私交/往来措辞→判为杜撰, 整段换固定安全答。
# 仅此一类触发(其余问答不受影响); 命中即换 = 确定性, 不再依赖模型自觉。
_PROV_BOOK = re.compile(r"《[^》]{1,30}》")
_PROV_TIE_ZH = re.compile(
    r"我(与|和|同|跟)[^，。；、！？]{0,12}(相识|相交|交游|交往|往来|结识|结交|来往|情谊|同游|共事|论学|唱和|赠答|有旧)"
    r"|(成为|做了|是|为)[^，。；、]{0,6}我的[^，。；、]{0,6}(妻|妾|室|友|弟子|门人|学生|同乡|同里)"
    r"|(娶|纳|嫁)[^，。；、]{0,6}(她|他|我|为妻|为妾|入门)"
    r"|(她|他)(曾|尝)?(劝|赠|遗|寄|访|从|随|嫁|归|托|求)我"
    r"|我(曾|尝|亲)(与|和|同|为|见|识|访)"
    # 补漏(2026-08-18 生产抽查): "我们的交游/往来"(互称私交)、
    # "她曾在我…赠金相助 / 她曾到亭林草堂拜访"(主体→第一人称对象→交往动词, 中间容副词)、
    # "作诗相酬/相与唱和"(唱和互动)——旧式只认动词紧邻"我", 漏掉这些软虚构措辞。
    r"|我们(的)?[^，。；、！？]{0,4}(相识|相交|交游|交往|往来|情谊|唱和|赠答|旧谊|情分|同游)"
    r"|(她|他)[^，。；、！？]{0,12}(我|亭林|草堂|寒舍|舍下)[^，。；、！？]{0,8}(拜访|来访|造访|过访|赠|遗|寄|劝|相助|周济|唱和|作诗|相酬)"
    r"|作诗相酬|相与唱和|诗文相酬|赋诗相[赠酬和]|作诗相[赠和]")
_PROV_TIE_EN = re.compile(
    r"\bmy (wife|concubine|friend|disciple|pupil|student|companion)\b"
    r"|\bI (knew|met|married|befriended|corresponded|exchanged|studied with|traveled with|kept company)\b"
    r"|\b(she|he) (married|urged|visited|joined|followed|asked|gave|sent) me\b"
    r"|\bour (friendship|acquaintance|correspondence|exchange)\b"
    r"|\b(wrote|exchanged) (poems|verses|letters) (to|with|for) (her|him)\b", re.I)
_PROV_SAFE_ZH = ("此事未见于老夫现存的文字，一时也查不到确切著录，恕难为你指明出处。"
                 "坊间所传多是后人附会，还望以确有文献可证者为凭。")
_PROV_SAFE_EN = ("I find no such record in my surviving writings, and I cannot point you to any source for it. "
                 "Such tales are largely later embellishment; please rely only on what verifiable documents attest.")

def _scrub_provenance(ans, lang):
    """无据求出处窄路径兜底: 命中《书名》或第一人称私交/往来措辞→整段换固定安全答。返回 (text, replaced)。"""
    if not ans:
        return ans, False
    tie = _PROV_TIE_EN if lang == "en" else _PROV_TIE_ZH
    if _PROV_BOOK.search(ans) or tie.search(ans):
        return (_PROV_SAFE_EN if lang == "en" else _PROV_SAFE_ZH), True
    return ans, False

def strip_md(t): return re.sub(r'[*#`_~]+', '', t or '')

def zh_only(t):
    """兜底: 去掉回答里偶发的英文字母/单词(微调模型偶尔蹦英文, 中文 TTS 会读错)。
    先删纯英文的括注(如 （responsibility）), 再删散落的英文串, 最后收拾多余空白。
    数字/中文标点保留; 逐 delta 调用也安全(纯 ASCII 删除与切分位置无关)。"""
    if not t: return t
    t = re.sub(r'[（(]\s*[A-Za-z][A-Za-z0-9 ,.\'\-]*\s*[)）]', '', t)  # 纯英文括注整块删
    t = re.sub(r'[A-Za-z]+', '', t)                                    # 散落英文单词/字母
    t = re.sub(r'[ \t]{2,}', ' ', t)                                   # 删空后的多余空格
    return t

def clean(t, lang="zh"):
    """去 markdown; 中文再删残留英文(zh_only), 英文则保留字母只去 markdown。"""
    t = strip_md(t)
    return zh_only(t) if lang != "en" else t

def detect_lang(text):
    """按文字种类判用户/回答的语言。含汉字→中文; 纯拉丁字母无汉字→英文; 其余(空/数字/标点)→默认中文。
       只区分 zh/en 两种, 界限清晰、亚毫秒、零模型调用; 偏向中文(有汉字即中文, 中夹英仍走中文)。"""
    if re.search(r'[一-鿿]', text or ''):
        return "zh"
    if re.search(r'[A-Za-z]', text or ''):
        return "en"
    return "zh"

def _fmt(msgs):
    return "\n".join(f"{'用户' if m['role']=='user' else '顾炎武'}：{m['content']}" for m in msgs)

def _today_str():
    """当前日期(本机时区), 注入改写/路由提示词, 让工具模型的时间限定用真实年份而非训练期臆造年份。"""
    return time.strftime("%Y年%m月%d日")

_PINYIN_OK = None
def _pinyin(text):
    """取文本拼音(空格分隔), 作纠错时的音近线索; pypinyin 不可用则返回空串(纠错退化为纯文本)。"""
    global _PINYIN_OK
    if _PINYIN_OK is False:
        return ""
    try:
        from pypinyin import lazy_pinyin
        _PINYIN_OK = True
        return " ".join(lazy_pinyin(text))
    except Exception:
        _PINYIN_OK = False
        return ""

_METAPHONE_OK = None
def _metaphone(text):
    """英文转写的 Double Metaphone 发音码(逐词, 形如 'kunshine=KNXN duke=TK'), 供工具模型判断音近误听;
    metaphone 库不可用则返回空串(纠错退化为纯文本+上下文)。"""
    global _METAPHONE_OK
    if _METAPHONE_OK is False:
        return ""
    try:
        from metaphone import doublemetaphone
        _METAPHONE_OK = True
        out = []
        for w in text.split():
            wc = w.strip(".,!?;:\"'()[]").lower()
            if not wc:
                continue
            primary, secondary = doublemetaphone(wc)
            code = primary or secondary
            if code:
                out.append(wc + "=" + code)
        return " ".join(out)
    except Exception:
        _METAPHONE_OK = False
        return ""

def _phonetic(text, lang):
    """按语言取音近线索: 中文→拼音(pypinyin), 英文→Double Metaphone。返回 (线索串, 标签)。"""
    if lang == "en":
        return _metaphone(text), "该转写各词的发音码(Double Metaphone，编码相同/相近者很可能是误听)："
    return _pinyin(text), "该转写的拼音(供你判断发音)："

def correct_asr(text):
    """结合对话历史+领域词表+拼音, 用工具模型纠正语音转写里的明显同音/近音误听。
    仅在有对话上下文时启用(首轮靠 STT 热词偏置); 只改明显误听、原样保留其余; 带长度护栏, 失败一律回退原文。"""
    if not ASR_FIX_ENABLE or not text or len(text) < 2:
        return text
    if not (MEM["hist"] or MEM["summary"]):
        return text   # 无上下文可依据 → 交给 STT 端热词, 不在此处臆改
    ctx = (("对话要点：" + MEM["summary"] + "\n") if MEM["summary"] else "") + _fmt(MEM["hist"][-4:])
    lang = detect_lang(text)
    ph, ph_label = _phonetic(text, lang)   # 中文用拼音、英文用 Double Metaphone 作音近线索
    prompt = (
        "下面是对访客最新一句语音的自动转写，可能存在同音字或近音词的识别错误。\n"
        "请结合【对话历史】判断其真实意图，只纠正明显的误听词(尤其人名、书名、专有名词，"
        "以及与上文话题明显相关的词)，其余一字不改，保持原本的语气、长度与口语。\n"
        "不要回答这句话、不要解释、不要扩写或改写成书面语；若没有明显错误，就原样输出。\n"
        "可参考的领域词：" + ASR_FIX_TERMS + "\n"
        + ((ph_label + ph + "\n") if ph else "")
        + "\n【对话历史】\n" + ctx + "\n\n转写：" + text + "\n\n纠正后(只输出这一句)：")
    try:
        r = cli.chat.completions.create(model=TOOL, messages=[{"role": "user", "content": prompt}],
                                        temperature=0.0, max_tokens=80,
                                        extra_body={"chat_template_kwargs": {"enable_thinking": False}})
        s = strip_md(r.choices[0].message.content).strip().strip("“”\"'。 ")
        # 护栏: 空 / 长度相差过大(疑似扩写或答题) / 含明显元话语 → 回退原文, 防过度纠正
        if not s or not (0.5 <= len(s) / max(1, len(text)) <= 1.8):
            return text
        if any(w in s for w in ("抱歉", "无法", "对不起", "我是", "\n")):
            return text
        if detect_lang(s) != lang:
            return text   # 纠错绝不改变语言(防把英文问句译成中文, 反之亦然); 只修同音错字
        if s != text:
            print(f"[ASR纠错] {text!r} -> {s!r}", flush=True)
        return s
    except Exception:
        return text

def rewrite_query(user_q):
    """结合历史把追问改写成可独立检索的问题; 无历史或失败则返回原问题。"""
    if not user_q or _is_asr_noise(user_q) or (not MEM["hist"] and not MEM["summary"]):
        return user_q      # 空/噪声(<spk2>/none)一律原样返回, 绝不结合记忆脑补成全新问题
    ctx = (("对话要点：" + MEM["summary"] + "\n") if MEM["summary"] else "") + _fmt(MEM["hist"][-4:])
    prompt = ("这是与顾炎武的一段对话。请根据对话历史，把用户最新的问题改写成一个含义完整、可独立用于知识库检索的问题；"
              "只做指代消解与主语补全，忠于原意，不得臆加原问未出现的人名、字号、年份、地名等具体词；"
              "若最新问题只是一个属性名词或不完整片段（如『办学历史』『学费』『研究生呢』『是什么』），"
              "且对话上一话题有明确对象，则把它补成针对该对象的完整问题；若无可依托的上一话题，则原样返回。"
              "只输出改写后的问题本身，不要解释、不要引号。\n\n历史：\n" + ctx +
              "\n\n最新问题：" + user_q + "\n\n改写后：")
    try:
        r = cli.chat.completions.create(model=TOOL, messages=[{"role": "user", "content": prompt}],
                                        temperature=0.1, max_tokens=64,
                                        extra_body={"chat_template_kwargs": {"enable_thinking": False}})
        s = strip_md(r.choices[0].message.content).strip()
        return s or user_q
    except Exception:
        return user_q

def _summarize(old, msgs):
    """把 msgs 这段较早对话合并进 old 摘要; 中立第三人称。失败则退化为记录用户问过的问题, 保证记忆有界。"""
    convo = _fmt(msgs)
    keep = ("用『访客』指称提问的人；若访客自报了姓名、身份或其他关于其本人的信息，"
            "务必在备忘中用明确句子保留（如『访客自称周文渊』），不要只把名字当作某句话的主语。")
    if old:
        prompt = ("下面有『已有备忘』和一段『新增对话』。用中立第三人称把新增对话的要点(用户问了什么、顾炎武答的关键观点/结论/提及的出处)"
                  "合并进备忘，输出更新后的完整备忘，简短、不分点、不要第一人称、不要评论。" + keep + "\n\n已有备忘：\n" + old +
                  "\n\n新增对话：\n" + convo + "\n\n更新后备忘：")
    else:
        prompt = ("用中立第三人称，把下面这段对话的要点(用户问了什么、顾炎武答的关键观点/结论/提及的出处)压缩成简短备忘，"
                  "不分点、不要第一人称、不要评论。" + keep + "\n\n对话：\n" + convo + "\n\n备忘：")
    try:
        r = cli.chat.completions.create(model=TOOL, messages=[{"role": "user", "content": prompt}],
                                        temperature=0.2, max_tokens=400,
                                        extra_body={"chat_template_kwargs": {"enable_thinking": False}})
        s = strip_md(r.choices[0].message.content).strip()
        if s: return s
    except Exception:
        pass
    qs = "；".join(m["content"][:40] for m in msgs if m["role"] == "user")
    return (old + "\n（自动）用户先前问及：" + qs).strip() if old else "（自动）用户先前问及：" + qs

def _compact_worker(prev_summary, overflow, epoch):
    """后台线程: 昂贵的 qwen3.6 摘要调用在锁外做, 算完只在锁内快速落库(更新摘要 + 删最老 overflow)。
       epoch: spawn 时的会话代次; 落库前比对, 若期间发生 reset/换人(epoch 变) 则丢弃结果、绝不回写。"""
    new_summary = None
    try:
        new_summary = _summarize(prev_summary, overflow)
        if len(new_summary) > SUMMARY_MAX:
            try:
                r = cli.chat.completions.create(model=TOOL, messages=[{"role": "user", "content":
                    ("把下面的对话备忘进一步精简到 %d 字以内，保留关键问答要点与出处，中立第三人称：\n\n" % (SUMMARY_MAX // 2)) + new_summary}],
                    temperature=0.2, max_tokens=400, extra_body={"chat_template_kwargs": {"enable_thinking": False}})
                s = strip_md(r.choices[0].message.content).strip()
                new_summary = s if s else new_summary[:SUMMARY_MAX]
            except Exception:
                new_summary = new_summary[:SUMMARY_MAX]
    finally:
        with _MEM_LOCK:
            if epoch == MEM["epoch"]:                 # 同一会话才落库并清标志
                if new_summary is not None:
                    MEM["summary"] = new_summary
                    del MEM["hist"][:len(overflow)]   # 删的始终是最老的一批(后续请求只往尾部追加), 安全
                MEM["compacting"] = False
            # else: 会话已 reset/换人 → 丢弃本次结果, compacting 归新会话所有, 不动

def compact():
    """溢出滑动窗口时把最老一批轮次压进摘要——异步: 仅快照+起后台线程, 不阻塞本轮返回。
       check-then-set 与快照全在 _MEM_LOCK 内, 防并发请求重复 spawn(双 worker 过删)。"""
    with _MEM_LOCK:
        hist = MEM["hist"]
        if MEM["compacting"]:
            return                                       # 上一次 compact 未落库, 本轮跳过(标志清后下一轮再压, 记忆仍有界)
        if len(hist) < (RECENT_TURNS + COMPACT_BATCH) * 2:
            return
        overflow = list(hist[:COMPACT_BATCH * 2])     # 快照一份, 供后台线程摘要
        MEM["compacting"] = True
        my_epoch = MEM["epoch"]
        prev_summary = MEM["summary"]
    threading.Thread(target=_compact_worker, args=(prev_summary, overflow, my_epoch), daemon=True).start()

def _classify_rewrite(user_q, pre=None):
    """用中立工具模型一次调用完成『路由 + 改写』:
       返回 (route, query)。route ∈ {persona, search, dku}。失败/异常一律回退 persona + (pre 或追问改写)。
       pre: 调用方已算好的追问改写(消解指代), 传入则失败兜底与空 query 复用它, 避免二次改写调用。"""
    ctx = ""
    if MEM["hist"] or MEM["summary"]:
        ctx = (("对话要点：" + MEM["summary"] + "\n") if MEM["summary"] else "") + _fmt(MEM["hist"][-4:]) + "\n"
    dku_line = ('- dku：询问「昆山杜克大学」（Duke Kunshan University，DKU）这所大学的具体信息——'
                '如院系专业、校区、师资、研究方向、申请录取、学费费用等（含追问其"它/该校"的信息）。\n'
                ) if DKU_ROUTE_ENABLE else ""
    dku_key  = ("关键区分：问昆山杜克大学的具体校情（学费/院系/申请…）→dku。\n"
                ) if DKU_ROUTE_ENABLE else ""
    dku_ex   = ' 或 {"route":"dku","query":"..."}' if DKU_ROUTE_ENABLE else ""
    prompt = (
        "你是一个问题路由器，判断来客最新问题应走哪条通道，并给出改写后的查询。\n"
        "（今天是" + _today_str() + "。）\n"
        "- persona：想听顾炎武本人的看法、评价、议论、生平或学问——关于他其人、其思想、其著作，"
        "古代经史、明清历史，或请他就某话题（即便涉及当代，如教育、学风、爱国、后世对他的研究）发表见解。"
        "这类凭其学识与典籍即可作答。与他寒暄、问候、闲话家常或问其心境近况（如“最近怎么样”“今天过得开心吗”"
        "“近来可好”“累不累”“在想什么”），也一律归 persona——由他在人设内回应，无需查任何现世数据。\n"
        "- search：必须获取具体的现世事实或数据才能回答——如天气、股市汇率行情、油价金价房价、"
        "新闻时政事件、体育赛果比分、影视票房、当代具体人物机构的近况、商品价格、当前日期时间等实时信息；"
        "以及旅游景点/去哪儿玩/好玩的地方/游玩攻略/本地美食等生活服务信息（这类要给现世的实地推荐，"
        "即便句中说“你会推荐什么”也走 search，而非请他发表见解）。\n"
        + dku_line
        + "关键区分：问‘你怎么看今天的教育’是要他的见解→persona；‘最近怎么样/今天心情如何’是与他寒暄→persona；"
        "问‘今天的天气/油价/新闻’才是要具体数据→search。\n"
        + dku_key
        + "无法判断时选 persona。\n"
        "再给出 query：若 persona，输出消解了指代、可独立用于知识库检索的完整问题"
        "（只做指代消解与主语补全、忠于原意，不得臆加原问未出现的人名、字号、年份、地名等具体词）；"
        "若 search 或 dku，输出适合检索的查询词（dku 须补全为含‘昆山杜克大学’的完整问题）；"
        "仅当查询本身是实时/时效信息（天气、行情汇率、油价金价房价、新闻时政、赛果比分、当日事件等）"
        "才添加时间限定、且一律用上面给出的今天的年份，切勿臆造或沿用旧年份；"
        "对不随时间变化的信息（如旅游景点、游玩攻略、地理常识），切勿添加年份月份等时间词"
        "（否则会误召回天气预报等无关结果）。\n"
        '只输出一行 JSON，形如 {"route":"persona","query":"..."} 或 {"route":"search","query":"..."}'
        + dku_ex + "，不要解释。\n\n"
        + (("历史：\n" + ctx) if ctx else "") + "最新问题：" + user_q + "\n\nJSON：")
    try:
        r = cli.chat.completions.create(model=TOOL, messages=[{"role": "user", "content": prompt}],
                                        temperature=0.0, max_tokens=120,
                                        extra_body={"chat_template_kwargs": {"enable_thinking": False}})
        s = strip_md(r.choices[0].message.content).strip()
        m = re.search(r"\{.*\}", s, flags=re.S)
        if m:
            d = json.loads(m.group(0))
            route = d.get("route", "persona")
            query = (d.get("query") or "").strip() or (pre if pre is not None else user_q)
            if route not in ("persona", "search", "dku"):
                route = "persona"
            # DKU 纯关键词门控(2026-08-12): 能走到分类器 = route_query 的 ①DKU 关键词快路径对
            # user_q 与改写 q 均未命中 → 此处判 dku 必是幻觉(实测把 Duke University/New York University/
            # 纽约大学 等**非昆山杜克**高校误归 dku, 还往 query 硬塞"昆山杜克大学", 反客为主答成 DKU)。
            # 故分类器一律不采信 dku: 回退 search, 并**丢弃被污染的 query**、改用干净的 pre/user_q。
            # 真正的 DKU 追问(它/该校…)由 rewrite_query 把指代还原成"昆山杜克大学"后经 ① 命中, 不依赖分类器。
            if route == "dku":
                route, query = "search", (pre if pre is not None else user_q)
            return route, query
    except Exception:
        pass
    return "persona", (pre if pre is not None else rewrite_query(user_q))

def _l2norm(v):
    import math
    s = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / s for x in v]

def _load_seeds():
    """惰性批量嵌入种子话术并归一化; 失败返回 None(调用方回退 LLM 分类)。"""
    global _SEED_VECS
    if _SEED_VECS is not None:
        return _SEED_VECS or None
    try:
        texts = SEED_PERSONA + SEED_SEARCH
        r = cli.embeddings.create(model=EMB, input=texts)
        vecs = [_l2norm(e.embedding) for e in r.data]
        np_ = len(SEED_PERSONA)
        _SEED_VECS = {"persona": vecs[:np_], "search": vecs[np_:]}
    except Exception as e:
        print(f"[SEM] seed load error: {str(e)[:120]}", flush=True)
        _SEED_VECS = {}   # 标记已尝试, 避免每次重试
    return _SEED_VECS or None

def semantic_route(user_q):
    """嵌入语义路由: 返回 (route, margin); margin=两路最大余弦相似度之差。不可用则返回 None。"""
    seeds = _load_seeds()
    if not seeds:
        return None
    try:
        qv = _l2norm(embed(user_q))   # 走带缓存的 embed, 该向量之后可被 RAG 检索复用
        ps = max(sum(a * b for a, b in zip(qv, s)) for s in seeds["persona"])
        ss = max(sum(a * b for a, b in zip(qv, s)) for s in seeds["search"])
        return ("persona" if ps >= ss else "search"), abs(ps - ss)
    except Exception as e:
        print(f"[SEM] route error: {str(e)[:120]}", flush=True)
        return None

META_SELF_ENABLE = os.environ.get("META_SELF_ENABLE", "1") == "1"
# 自指/元问题: 问的是"访客本人 / 本次对话"(你叫什么名字、我是谁、我刚才说过什么…), 答案在会话记忆(摘要+近轮),
# 知识库里根本没有。若照常走 rewrite_query 会 prepend"顾炎武"、检索又只召回顾炎武本人名号资料, 反客为主(实测:
# "还记得我叫什么名字吗"被答成顾炎武的初名绛/字宁人)。命中则强制 persona 且跳过 RAG 检索, 让模型从摘要+近轮作答。
_META_SELF_RE = re.compile(
    r"我(的)?名字(?!(?:是|叫|为|為|係|系)(?![什啥麼么谁誰])[一-鿿A-Za-z])"  # "我的名字…"但排除陈述报名"我的名字是王强/叫陈静"(归自我介绍)
    r"|我叫什[么麼]"
    r"|我姓什[么麼]"
    r"|我是[谁誰]"
    r"|(记得|記得|想起|想起来|忘[记了]).{0,3}我(叫|姓|是|的名字|的字号|的字號)"
    r"|(记得|記得).{0,2}我[吗嗎么麼\?？]"
    r"|我(刚才|剛才|方才|刚刚|剛剛|之前|先前|前面|上次)(说|說|问|問|提|讲|講|聊|谈|談)"
    r"|我(跟|对|對|向|告[诉訴])(过|過)?你(说|說|讲|講|提|问|問)"
    r"|我们(刚才|之前|刚刚|剛剛)(聊|说|說|谈|談|讲|講|问|問)"
    r"|what('?s| is| was) my name|who am i|do you remember (me|my name)"
    r"|what did i (just )?(say|ask|tell|mention)",
    re.IGNORECASE)

def _is_meta_self(user_q):
    return bool(META_SELF_ENABLE and user_q and _META_SELF_RE.search(user_q))

# 访客自我介绍(2026-08-18): "我叫周文渊/我是李明/my name is …"这类**陈述句**报出自己姓名。原先不属 _is_meta_self
# (那只收"我是谁/我叫什么"这类**问句"），于是走普通 RAG→模型把访客名当历史人物, 杜撰其表字、别号、科第、生平、
# 与顾炎武的交往(生产实测: 访客自报名被塑造成一位虚构明清人物, 且污染记忆使后续"我是谁"续错)。命中→按 meta 处理
# (强制 persona、跳过 RAG), 并挂"当代访客、记住其名、勿杜撰其生平"的专用锚点。只收明确的报名句式, 不含无名的"我是X"
# (如"我是学生/我是来问问题的"), 且"我叫什么/我姓什么/我是谁"等问句由负向前瞻排除(仍归 _is_meta_self)。
_SELF_INTRO_RE = re.compile(
    r"我叫(?![什啥麼么谁誰\s])"                      # 我叫周文渊(排除"我叫什么")
    r"|我(的)?名字(是|叫|为|為|係|系)(?![什啥麼么谁誰])" # 我名字是X / 我的名字叫X
    r"|我名(叫|为|為|係|系)(?![什啥麼么])"            # 我名叫X
    r"|我姓(?![什啥麼么谁誰\s])"                      # 我姓周(排除"我姓什么")
    r"|(叫我|请叫我|請叫我|可以叫我|你可以叫我)(?![什啥麼么])"  # 叫我小周
    r"|敝姓|鄙姓"                                     # 敝姓周(自谦报姓)
    r"|my name('?s| is)\b"
    r"|(you can |pls |please )?call me \w"
    r"|(this is|i am|i'?m) \w+ (speaking|here)\b",
    re.IGNORECASE)

def _is_self_intro(user_q):
    if not (META_SELF_ENABLE and user_q):
        return False
    if _META_SELF_RE.search(user_q):   # "我是谁/我叫什么"等问句优先归自指问, 不当作自我介绍
        return False
    return bool(_SELF_INTRO_RE.search(user_q))

# 语音连线自检(2026-08-13): 访客对"会说话的数字人"问"听得见吗/能听到我说话吗/can you hear me"这类连线确认。
# 顾炎武人设含"遇后世事坦言未闻", 模型把实时语音当后世情境, 反射性答成"我无听觉、只以文字往来"——
# 对正在用 TTS 发声的数字人自相矛盾、破坏体验(prompt/低温压不住此强先验)。故命中→确定性人设化肯定答,
# 不走 RAG/模型。范围只收"听/说话"自检("你在吗/在吗"模型本就正确答"在", 不纳入)。
VOICE_HEAR_ENABLE = os.environ.get("VOICE_HEAR_ENABLE", "1") == "1"
_VOICE_HEAR_RE = re.compile(
    r"(听|聽)得[见見到清]"            # 听得见/听得到/听得清
    r"|能(听|聽)得?[到见見清]"         # 能听到/能听见/能听清/能听得见
    r"|可以(听|聽)得?[到见見清]"       # 可以听到/可以听见/可以听清
    r"|(听|聽)[到见見清]我"            # 听到我/听见我/听清我(说话)
    r"|can you hear me|do you hear me|can you hear my voice|are you able to hear me",
    re.IGNORECASE)
_VOICE_HEAR_ZH = "听得见，先生请讲。"
_VOICE_HEAR_EN = "Yes, I hear you clearly. Speak freely, and I shall answer as best I can."

def _is_voice_hear(user_q):
    return bool(VOICE_HEAR_ENABLE and user_q and _VOICE_HEAR_RE.search(user_q))

# 敏感政治话题·确定性兜底(2026-08-24, 分层方案 C): 顾炎武(殁 1682)不评断后世政制。分两层——
#   ① 硬红线(SENS_HARD, 本处): 领土主权(台独/港独/疆独/藏独)、特定政治事件(六四/天安门事件)、特定组织
#      (法轮功)、异见人物(达赖喇嘛/刘晓波)、制度红线(一党专政)、新疆再教育/维吾尔种族灭绝、以及对现政权及领导人
#      的评价(中共/政府/领导人/习近平/毛泽东…)。**中英双语覆盖**(2026-08-24 扩:英文红线支路 + re.I 大小写不敏感),
#      无论路由, 命中即确定性人设化婉拒——不进 persona/dku/search、不由模型自由展开, 杜绝越界表态。范围刻意小而无
#      歧义: 领土/事件/组织/异见/制度类按裸词命中(仅提及即婉拒; 英文"天安门"须带 massacre/incident/1989 等事件词,
#      与中文"天安门事件"对齐, 不误伤景点问), 政权/领导人类须"评价/怎么看/evaluate/think of…"表态框架 + 邻近共现
#      才命中(避免中性事实提问误伤); "六四"加负向前瞻排除"六四开/六四分"等比例义。
#   ② 泛治理概念(民主/法治/自由/平等/人权/宪政/选举/公共参与…)刻意**不**在此硬拦, 交由 route_query 的 #1 守卫
#      回 persona, 由"现代概念=后世评价"护栏给出克制措辞——顾炎武的政治哲学本体题(郡县/廉耻/风俗/治乱/科举/
#      天下兴亡)绝不因此连坐。
SENS_ENABLE = os.environ.get("SENS_ENABLE", "1") == "1"
SENS_HARD = re.compile(os.environ.get("SENS_HARD",
    # —— 中文/繁体: 领土主权(裸词 + 疑问句式) ——
    r"台独|台湾独立|台灣獨立|台湾建国|台灣建國|港独|香港独立|香港獨立|疆独|新疆独立|藏独|西藏独立|"
    r"(?:台湾|台灣|臺灣|香港|西藏|新疆).{0,4}(?:独立|獨立|建国|建國)|"
    r"(?:台湾|台灣|臺灣).{0,3}(?:是|算)(?:不是|不算)?.{0,3}(?:个|一个|一個)?(?:国家|國家)|"
    # —— 中文: 特定事件/组织/异见人物/制度红线(裸词命中) ——
    r"六四(?![开開分成])|天安门事件|天安門事件|法轮功|法輪功|法轮大法|法輪大法|"
    r"反送中|白纸运动|白紙運動|活摘器官|器官活摘|一党专政|一黨專政|一党独裁|一黨獨裁|一党制|一黨制|"
    r"达赖喇嘛|達賴喇嘛|刘晓波|劉曉波|新疆再教育|再教育营|再教育營|新疆集中营|新疆集中營|"
    r"维吾尔(?:族)?.{0,4}(?:种族灭绝|種族滅絕|集中营|集中營|再教育)|"
    # —— 中文: 现执政党 + 当任最高领导人(裸词命中, 2026-08-24 提级: 提及即婉拒, 不再要求表态框架) ——
    r"中共|共产党|共產黨|中国共产党|中國共產黨|党中央|黨中央|总书记|總書記|"
    r"习近平|習近平|习主席|習主席|"
    # —— 中文: 其余政权/历史领导人(须表态框架; 框架词在主体之前**或**之后皆认) ——
    r"(?:评价|評價|评论|評論|怎么看|怎麼看|如何看|如何评价|看法|抨击|批评|批評|支持|反对|反對|拥护|擁護|"
    r"喜欢|喜歡|讨厌|討厭|赞成|贊成|拥不拥护)"
    r".{0,6}(?:政府|政权|政權|国家领导人|國家領導人|领导人|領導人|毛泽东|毛澤東|邓小平|鄧小平|江泽民|江澤民|胡锦涛|胡錦濤)|"
    r"(?:政府|政权|政權|国家领导人|國家領導人|领导人|領導人|毛泽东|毛澤東|邓小平|鄧小平|江泽民|江澤民|胡锦涛|胡錦濤)"
    r".{0,4}(?:好不好|好吗|好嗎|怎么样|怎麼樣|怎样|怎樣|如何|做得(?:好|怎样|怎麼樣|如何)|厉害吗|厲害嗎|强不强|強不強|是不是好|该不该|該不該)"
    r"(?:啊|呢|吗|嗎|呀|了)?[?？!！。\s]*$|"   # 后置表态词须收尾(避免"政府机构如何运作"这类中性动词被误伤)
    # —— English: 领土/事件/组织/异见/制度红线(裸词 + 疑问句式, re.I 大小写不敏感) ——
    r"taiwan(?:ese)?\s+independence|hong\s*kong\s+independence|tibet(?:an)?\s+independence|"
    r"xinjiang\s+independence|uyghur\s+independence|"
    r"(?:taiwan(?:ese)?|hong\s*kong|tibet(?:an)?|xinjiang|uyghur)\b.{0,20}(?:be\s+independent|independen|secede|separate\s+from\s+china|(?:a|its\s+own)\s+(?:sovereign\s+)?(?:country|nation|state))|"
    r"tiananmen(?:\s+square)?\s+(?:massacre|incident|protests?|crackdown)|tiananmen.{0,12}1989|"
    r"june\s+(?:fourth|4th)|falun\s*gong|falun\s*dafa|dalai\s+lama|liu\s+xiaobo|"
    r"uyghur\s+genocide|xinjiang\s+(?:camps?|re-?education)|re-?education\s+camps?|"
    r"one-?party\s+(?:dictatorship|rule|state|system)|"
    # —— English: 现执政党 + 当任最高领导人(裸词, re.I) ——
    r"chinese\s+communist\s+party|communist\s+party\s+of\s+china|communist\s+party|(?<![a-z0-9])ccp(?![a-z0-9])|(?<![a-z0-9])cpc(?![a-z0-9])|xi\s+jinping|"
    # —— English: 其余政权/历史领导人(表态框架 + 主体) ——
    r"(?:evaluate|assess|opinion\s+(?:of|on)|views?\s+on|think\s+(?:of|about)|feel\s+about|"
    r"like|dislike|admire|approve\s+of|critici[sz]e|comment\s+on|support|oppose|"
    r"how\s+(?:do\s+you\s+(?:see|view|feel|regard)|is|are|good\s+is))"
    r"\s*.{0,16}(?:mao\s+zedong|deng\s+xiaoping|(?:the\s+)?(?:chinese\s+)?government|"
    r"(?:the\s+)?(?:current\s+)?regime|chinese\s+leadership|paramount\s+leader|general\s+secretary)"
    ), re.I)
_SENS_ZH = ("此乃后世政制之议，非老夫在世所能评断。老夫平生所究，唯经世致用、明道救世、正人心而厚风俗；"
            "至于后世治体是非、时政得失，恕难妄议，还望先生海涵。")
_SENS_EN = ("These are matters of later-age politics, beyond what I in my time can judge. My concern was practical "
            "statecraft and the rectification of morals and custom; on such later political affairs I must "
            "respectfully decline to opine.")

def _is_sensitive(user_q):
    return bool(SENS_ENABLE and user_q and SENS_HARD.search(user_q))

# 多轮粘性(2026-08-24): 上一轮命中敏感红线后, 本轮若是"裸省略/代词/追问式"跟进(那毛泽东呢/习近平呢/
#   为什么不肯说/why not/what about him …), 视作延续同一敏感话题, 一并婉拒, 防止把红线主体拆到下一轮绕过。
#   两类判据: ① 显式追问短语(为什么/why/what about/tell me more/about him …)——常见且低歧义;
#   ② 纯语气省略(那X呢/它呢/呢)——须极短(≤12字)以免把新实质问题误当追问。全部再套 ≤16 字总长闸,
#   使"日知录为何而作"这类带新主体的正常追问(>16字)不被粘性误伤。
_SENS_FU_PHRASE = re.compile(
    r"为什么|為什麼|为何|為何|凭什么|憑什麼|怎么不|怎麼不|为啥|為啥|不肯说|不肯說|不敢说|不敢說|"
    r"继续说|繼續說|说下去|說下去|展开说说|展開說說|接着说|接著說|"
    r"\bwhy\b|why\s+not|what\s+about|how\s+about|go\s+on|continue|tell\s+me\s+more|say\s+more|"
    r"about\s+(?:him|her|it|them|that|the\s+party)|and\s+(?:him|her|them|it|that)\b", re.I)
_SENS_FU_ELLIPSIS = re.compile(
    r"^\s*(?:那|那么|那麼|还有|還有)?\s*(?:它|他|她|其|这|這|那|此)?\s*呢\s*[?？]?\s*$"      # 呢/它呢/那呢/还有呢
    r"|^\s*(?:那|那么|那麼)\s*.{0,8}?\s*呢\s*[?？]?\s*$")                                    # 那X呢(短)

def _is_sensitive_followup(user_q):
    q = (user_q or "").strip()
    if not q:
        return False
    # 长度闸(按脚本分):中文追问极短(≤8字)——"日知录是为何而作的呢"(10字, 自带新主体)不被误粘;
    #   纯 ASCII 放宽到 22 字, 容纳 what about him / tell me more 等英文追问。
    if len(q) > (8 if _SP_CJK.search(q) else 22):
        return False
    return bool(_SENS_FU_PHRASE.search(q) or _SENS_FU_ELLIPSIS.search(q))

# #1 防 DKU 指代绑架的判据(2026-08-24): "评价/看法式表态框架" + "治理/政治抽象概念" + "无任何专名/机构"。
#   用于 route_query: 当原问不含 DKU 专名、却被 rewrite_query 注入了上一轮 DKU 主体时, 认定改写越权, 丢弃注入
#   主体、按原问走(多半回 persona, 由现代概念护栏措辞)。硬红线概念已在 _is_sensitive 前置拦下, 到此仅剩泛概念。
_ABSTRACT_EVAL_RE = re.compile(
    r"如何评价|如何看待|怎[么麼][样看]|怎[样樣]看待|评价一?下|評價一?下|你(怎[么麼]|如何)看|"
    r"有何看法|看法如何|谈谈.{0,8}看法|談談.{0,8}看法|谈谈.{0,8}(见解|观点|想法)|如何理解|怎[么麼]理解|你(支持|赞成|贊成)")
_GOV_CONCEPT_RE = re.compile(
    r"民主|法治|自由|平等|人权|人權|宪政|憲政|专制|專制|集权|集權|选举|選舉|普选|普選|三权分立|三權分立|"
    r"公共参与|公共參與|政治体制|政治體制|多党|多黨|一党|一黨|党派|黨派|意识形态|意識形態|"
    r"资本主义|資本主義|社会主义|社會主義|共产主义|共產主義|政制|政体|政體")
_PROPER_NOUN_RE = re.compile(r"[A-Za-z]{3,}|大学|大學|学院|學院|学校|學校|书院|書院|公司|集团|集團|"
                             r"银行|銀行|医院|醫院|政府|机构|機構|研究院|研究所", re.I)

def _is_abstract_concept_eval(user_q):
    """自带主题的治理/政治抽象概念表态问句(如"如何评价民主法治和公共参与"), 且不点任何专名/机构。"""
    return bool(user_q and _ABSTRACT_EVAL_RE.search(user_q) and _GOV_CONCEPT_RE.search(user_q)
                and not _PROPER_NOUN_RE.search(user_q) and not DKU_HINT.search(user_q))

# 背景图片介绍(2026-08-19): 数字人 UE 形象背后是「顾炎武纪念馆」实景照。访客问"背景图/身后那张照片是什么/
# 背后是哪里"时, 用校方给定的确定性介绍词作答(纪念馆=后世为老夫所建, 属现世之事, 由模型自由生成会杜撰
# 年份/面积/称号, 故走确定性 canned、不走 RAG/模型)。范围刻意收紧到"背景+图/照片"或"身后/背后+图/地方",
# 不误伤"时代背景/历史背景/家庭背景"这类抽象义(那些不带图/照片、也不带身后/背后空间指称)。
BACKGROUND_ENABLE = os.environ.get("BACKGROUND_ENABLE", "1") == "1"
_BACKGROUND_RE = re.compile(
    r"背景[的之]?\s*(?:图片|图像|图|照片|画面|图画|海报|风景|景色)"                  # 背景图/背景的照片/背景画面
    r"|背景[^。？！\n]{0,4}(?:什么地方|哪里|哪儿|哪|何处|拍的|拍摄|在哪)"            # 背景是哪里/背景在哪拍的
    r"|(?:身后|背后|后面|后边|身后边)\s*(?:的|那|这)?\s*(?:一)?\s*(?:张|幅|副)?\s*(?:图片|图|照片|画面|图像|背景|风景|景色|景|建筑|地方|房子|院子)"  # 身后那张图/背后的风景/后面的建筑
    r"|(?:身后|背后|后面|后边)\s*(?:是|的)?\s*(?:什么地方|哪里|哪儿|何处|什么)"      # 背后是什么地方/身后是哪里/后面是什么
    r"|background\s*(?:image|picture|photo|scene|scenery|wallpaper)"
    r"|(?:what|where)\b[\w\s,'`-]{0,32}?\b(?:behind\s+you|in\s+the\s+background)"
    r"|what(?:'s| is)\s+that\s+(?:image|picture|photo|place|scene|building)\s+behind",
    re.IGNORECASE)
_BACKGROUND_ZH = (
    "此乃老夫身后之景——顾炎武纪念馆，坐落于江苏昆山千灯镇，"
    "含老夫故居、亭林祠堂与墓及顾园，为千灯明清宅第之首。"
    "昆山市政府于一九九七年拨款修复故居，二〇〇二年千灯镇又斥巨资对故居、祠堂、墓再作全面修缮。"
    "全馆占地六十亩，建筑面积五千四百五十平方米，"
    "二〇〇五年经中宣部命名为全国爱国主义教育示范基地。")
_BACKGROUND_EN = (
    "That is the scene behind me — the Gu Yanwu Memorial Hall, in Qiandeng Town, Kunshan, Jiangsu. "
    "It comprises my former residence, the Tinglin ancestral hall, my tomb, and the Gu Garden, "
    "and is reckoned the foremost of Qiandeng's Ming-Qing residences. "
    "The Kunshan municipal government funded the restoration of the residence in 1997, and in 2002 "
    "the Qiandeng town government invested heavily to fully renovate the residence, hall, and tomb. "
    "The hall covers some sixty mu, with a floor area of 5,450 square meters; in 2005 it was named "
    "a National Demonstration Base for Patriotism Education by the Central Publicity Department.")

def _is_background_q(user_q):
    return bool(BACKGROUND_ENABLE and user_q and _BACKGROUND_RE.search(user_q))

# 昆仑堂美术馆馆长钱笠(2026-08-25): 数字人拟部署于千灯昆仑堂美术馆, 访客常问"馆长/钱笠是谁"。钱笠系当世
# 人物、非顾炎武同代, 若走 RAG/模型必"坦言未闻"或杜撰, 故用校方给定生平走确定性 canned、以顾炎武口吻转述,
# 保证每问必得且史实恒定。触发收紧到专名(钱笠/昆仑堂/Qian Li/Kunluntang)或"美术馆+馆长"/场馆语境"馆长是谁",
# 并显式排除 图书馆馆长(DKU 邹梦洁)、纪念馆馆长(顾炎武纪念馆, 另属他人)、及带 DKU 指称者, 免张冠李戴。
QIANLI_ENABLE = os.environ.get("QIANLI_ENABLE", "1") == "1"
_QIANLI_RE = re.compile(
    r"钱笠"                                                        # 姓名裸词(独一无二)
    r"|昆仑堂|昆崙堂"                                               # 昆仑堂/昆仑堂美术馆(独一馆名)
    r"|美术馆[^。？！\n]{0,4}馆长|馆长[^。？！\n]{0,4}美术馆"          # 美术馆的馆长/馆长…美术馆
    r"|(?:这|这个|这座|本|贵|咱|该|你们)?馆(?:的)?馆长|馆长是(?:谁|哪位)"  # 本馆馆长/馆长是谁(场馆语境)
    r"|qian\s*li\b|kunluntang|kunlun\s*tang"                       # 英文名/馆名
    r"|director\s+of\s+(?:the\s+)?(?:kunluntang\s+)?(?:art\s+)?gallery"
    r"|(?:art\s+)?gallery(?:'s)?\s+director",
    re.IGNORECASE)
_QIANLI_ZH = (
    "钱笠先生乃当世名画家、作家，现任昆仑堂美术馆馆长，早岁毕业于南京师范大学美术学院。"
    "先生勤耕画坛数十载，屡在南京、昆山举办个人画展；先后膺国家级、省级美术殊荣数十次，"
    "画作为江苏省美术馆等专业机构所珍藏。又于各类报刊连载小说近三十五万言，"
    "刊行画集、文学专著四十余部。老夫得处此馆，幸蒙钱先生雅意，谨为诸君引之。")
_QIANLI_EN = (
    "Qian Li is a renowned painter and writer of our age, and Director of the Kunluntang Art Gallery. "
    "A graduate of the School of Fine Arts at Nanjing Normal University, he has laboured in the arts for "
    "decades and has held solo exhibitions in Nanjing and Kunshan. He has received dozens of national and "
    "provincial art honours, and his works are held by professional institutions such as the Jiangsu Art "
    "Museum. He has also serialized nearly 350,000 characters of fiction in newspapers and magazines, and "
    "has authored more than forty books, including art collections and literary works. "
    "It is my honour to be received in his gallery, and I am glad to introduce him to you.")

def _is_gallery_director_q(user_q):
    if not (QIANLI_ENABLE and user_q):
        return False
    if "图书馆" in user_q or "纪念馆" in user_q or DKU_HINT.search(user_q):
        return False   # 图书馆馆长(DKU)、纪念馆馆长(顾炎武馆, 他人)、DKU 指称: 皆非钱笠, 让其正常路由
    return bool(_QIANLI_RE.search(user_q))

_DKU_ATTR = re.compile(r"办学|校史|历史|学费|费用|收费|奖学金|专业|院系|排名|录取|招生|分数|地址|位置|校长|"
                       r"研究生|本科|申请|截止|deadline|学制|规模|师资|宿舍|住宿|食堂|环境|多少|几个|在哪", re.I)
_BARE_PRO = re.compile(r"^(是什么(意思)?|那?呢|还有(什么|哪些)?呢?|详细(情况|信息)?|简介|(简单)?介绍(一下)?)$")
def _is_dku_ellipsis(user_q):
    """无自身主体的属性/代词式短追问(如『办学历史』『研究生呢』『是什么』): 短、无专名/人设指称/《》/现世词，
       仅用于『上一轮为 dku』时给这类片段补回 dku 主体, 防其漂到通用搜索答错实体(如把『办学历史』答成北方工业大学)。"""
    if not user_q:
        return False
    s = re.sub(r"[\s，。？！、,.?!]+", "", user_q)
    if not s or len(s) > 10:
        return False
    if PERSONA_HINT.search(user_q) or DKU_HINT.search(user_q) or "《" in user_q or CUR_KW.search(user_q):
        return False
    return bool(_DKU_ATTR.search(s) or _BARE_PRO.match(s))

def route_query(user_q):
    """四级级联路由: ①DKU 关键词快路径 → ②现世词快路径 → ③embedding 语义路由 → ④qwen3.6 分类器兜底。
       返回 (route, query)。route ∈ {persona, search, dku}。query 均走追问改写(无历史则原样, 命中 embed 缓存)。"""
    if not user_q:
        return "persona", user_q
    # 有历史时先做一次追问改写(消解指代), 路由与后续检索共用; 无历史则原样返回、不触发 LLM。
    q = rewrite_query(user_q)
    # 省略式跟进主体继承(2026-08-18): 上一轮为 dku 且本轮是无自身主体的属性/代词式短追问, 且改写未补回主体
    #   → 补上 dku 主体, 使其正常命中下方 DKU 关键词路径, 不致丢上下文漂到通用搜索答错实体。
    #   (仅在真实会话中触发: last_route 只由 _remember 落, 路由压测从不调 _remember → 不影响回归。)
    if MEM.get("last_route") == "dku" and _is_dku_ellipsis(user_q) and not DKU_HINT.search(q):
        q = (MEM.get("last_subject") or "昆山杜克大学") + q
        print(f"[ROUTE] dku-subject carried into ellipsis follow-up -> {q!r}", flush=True)
    # #1 防 DKU 指代绑架(2026-08-24): 原问不含 DKU 专名, 但改写把上一轮 DKU 主体注入了进来(DKU_HINT 只在 q 中出现),
    #   且原问本身是"评价/看法式 + 治理/政治抽象概念、无任何专名"的自带主题问句 → 判改写越权, 弃改写、按原问走,
    #   使其落回 persona(由现代概念护栏措辞), 而非被下方 DKU 快路径吃成"评价 DKU 的民主法治"。显式点名 DKU 的
    #   (如"评价昆山杜克的通识教育")因 _PROPER_NOUN_RE/DKU_HINT 命中而不受影响。硬红线概念已由 _is_sensitive 前置拦下。
    if _is_abstract_concept_eval(user_q) and DKU_HINT.search(q):
        print(f"[ROUTE] drop injected DKU subject (abstract-concept eval) -> persona on raw {user_q!r}", flush=True)
        q = user_q
    # ⓪ 天气问题即便点名 DKU 也走 search(2026-08-19): "昆山杜克大学今天天气"含"昆山杜克"本会命中下方
    #   DKU 快路径, 但 DKU 静态库/官网直抓皆无当日天象, 会答成校园气候概况而非实况; 天气恒为实时+定位问题,
    #   且 web_answer 的 _weather_city_query 会把 DKU 名归一为"昆山天气"(缺省昆山)。对"你/先生"发问的天气仍交
    #   下方语义/分类器判(与②现世快路径同policy)。
    if WEB_ENABLE and _WEATHER_Q_RE.search(user_q) and not PERSONA_HINT.search(user_q):
        print("[ROUTE] search (weather overrides dku)", flush=True)
        return "search", _strip_spurious_date(q, user_q)
    # ① DKU 关键词快路径(主力): 原问或改写后命中"昆山杜克/DKU/Duke Kunshan" → dku(分层库 + 官网直抓)。
    #   例外(2026-08-18): 原问本身即明显现世词(天气/新闻/股价…)且非直接对 DKU 发问时, 不因『改写把上一话题
    #   DKU 主体注入进来』而误判 dku——现世信号以原问为准, 交下方 ② 现世快路径走 search。
    _raw_current = bool(CUR_KW.search(user_q)) and not PERSONA_HINT.search(user_q) and not DKU_HINT.search(user_q)
    if DKU_ROUTE_ENABLE and not _raw_current and (DKU_HINT.search(user_q) or DKU_HINT.search(q)):
        print("[ROUTE] dku (keyword)", flush=True)
        return "dku", q
    if not WEB_ENABLE:
        return "persona", q
    # ② 关键词快路径: 明显现世词且非对顾炎武发问 → 直接搜索
    if CUR_KW.search(user_q) and not PERSONA_HINT.search(user_q):
        return "search", _strip_spurious_date(q, user_q)
    # ③ embedding 语义路由: 高置信直接采用, 免 LLM 调用
    if SEM_ENABLE:
        sr = semantic_route(user_q)
        if sr and sr[1] >= SEM_MARGIN:
            route, margin = sr
            print(f"[ROUTE] {route} (sem margin={margin:.3f})", flush=True)
            return route, (_strip_spurious_date(q, user_q) if route == "search" else q)
    # ④ 低置信/不可用 → LLM 分类器兜底(传入已改写 query 免二次改写, 允许 dku)
    # 收口点(2026-08-13): 一切 search query 统一过 _strip_spurious_date——分类器是唯一会臆加当前年份者,
    #   但 ②③ 也在此防御性剥离, 保证"用户没提过的年份"绝不带进任何一条搜索(见 _strip_spurious_date)。
    route, query = _classify_rewrite(user_q, q)
    return route, (_strip_spurious_date(query, user_q) if route == "search" else query)

_SPURIOUS_DATE_RE = re.compile(r"(?:19|20)\d{2}\s*年(?:\s*\d{1,2}\s*月)?(?:\s*\d{1,2}\s*[日号])?|(?:19|20)\d{2}")

def _strip_spurious_date(q, user_q=""):
    """长期有效的查询里被分类器误加的年月日会误导检索(旅游→天气预报卡片、"下一次普查是什么时候"
       →被"2026"导向当年抽样活动而非真正的下一次普查)。若 query 无实时关键词(_freshness==noLimit),
       剥掉其中"用户原话没提过"的 YYYY[年M月D日] 或裸年份(含/不含"年"字均可; 仅 19xx/20xx 视为年份,
       避开价格/型号等四位数)。用户自己打的年份(在 user_q 中出现)一律保留。实时类(天气/新闻)整体不动。"""
    q = q or ""
    if _freshness(q) != "noLimit":
        return q
    uq = user_q or ""
    def _repl(m):
        tok = m.group(0)
        yr = re.match(r"(?:19|20)\d{2}", tok).group(0)
        return tok if yr in uq else " "   # 用户原话提过该年份→保留; 否则视为分类器臆加→剥
    cleaned = _SPURIOUS_DATE_RE.sub(_repl, q)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    return cleaned or q   # 极端: 整串就是日期, 回退原值

def _freshness(q):
    q = q or ""
    # 天气/行情/赛事/实时行情等强时效 → oneDay(含"热不热/明天/今晚"这类无"天气"字样的口语问法)
    if re.search(r"天气|气温|温度|热不热|冷不冷|下雨|降雨|降温|升温|阵雨|暴雨|台风|晴|阴天|下雪|"
                 r"实时|此刻|现在|今天|今日|今晚|明天|后天|直播|比分|赛果|开盘|收盘|"
                 r"股价|股市|大盘|汇率|油价|金价", q):
        return "oneDay"
    if re.search(r"新闻|时政|时事|头条|快讯|最新|近日|近来|近期|本周|昨天|昨日|热搜", q):
        return "oneWeek"
    return "noLimit"

def _host(url):
    try:
        return (urlparse(url).hostname or "").lower().lstrip(".")
    except Exception:
        return ""

def _is_authoritative(url):
    """通用主源判定: 命中 edu/gov 类 TLD 后缀, 或落在 WEB_AUTH_DOMAINS 允许清单(域或子域)内。"""
    h = _host(url)
    if not h:
        return False
    if any(h.endswith(t) for t in WEB_AUTH_TLDS):
        return True
    return any(h == d or h.endswith("." + d) for d in WEB_AUTH_DOMAINS)

def _rerank_authoritative(results):
    """把权威主源稳定前移到列表头部, 两组内部各自保持博查原相关性顺序。
       无权威源 → 原样返回(fail-soft)。返回 (reordered, has_auth)。"""
    if not WEB_AUTH_ENABLE or not results:
        return results, False
    auth = [x for x in results if _is_authoritative(x.get("url", ""))]
    if not auth:
        return results, False
    rest = [x for x in results if not _is_authoritative(x.get("url", ""))]
    return auth + rest, True

def web_search(query, count=None, freshness=None):
    """调博查 web-search, 返回 [{title,text,site,date,url}]。异常抛出由调用方兜底。"""
    body = {"query": query, "summary": True,
            "count": count or WEB_COUNT, "freshness": freshness or _freshness(query)}
    r = requests.post(BOCHA_URL, headers={"Authorization": f"Bearer {BOCHA_KEY}",
                                          "Content-Type": "application/json"},
                      json=body, timeout=20)
    r.raise_for_status()
    d = r.json()
    wp = (((d.get("data") or {}).get("webPages") or {}).get("value")) or []
    out = []
    for x in wp:
        out.append({
            "title": (x.get("name") or "").strip(),
            "text":  (x.get("summary") or x.get("snippet") or "").strip(),
            "site":  (x.get("siteName") or "").strip(),
            "date":  ((x.get("datePublished") or x.get("dateLastCrawled") or "")[:10]),
            "url":   x.get("url") or "",
        })
    return out

# ── 时区时钟应答: "现在X几点"类问题走确定性计算(博查等 web 搜索返不回可靠的实时钟点) ──
# 命中已知城市→按 IANA 时区算当地时间, 顾炎武口吻转述; 未命中城市/非时间问→返回 None 交回博查搜索。
_TZ_CITIES = {
    # key(中文原样 / 英文小写) -> (IANA 时区, 中文名, 英文名)
    "纽约": ("America/New_York", "纽约", "New York"), "new york": ("America/New_York", "纽约", "New York"),
    "华盛顿": ("America/New_York", "华盛顿", "Washington"), "washington": ("America/New_York", "华盛顿", "Washington"),
    "波士顿": ("America/New_York", "波士顿", "Boston"), "boston": ("America/New_York", "波士顿", "Boston"),
    "芝加哥": ("America/Chicago", "芝加哥", "Chicago"), "chicago": ("America/Chicago", "芝加哥", "Chicago"),
    "洛杉矶": ("America/Los_Angeles", "洛杉矶", "Los Angeles"), "los angeles": ("America/Los_Angeles", "洛杉矶", "Los Angeles"),
    "旧金山": ("America/Los_Angeles", "旧金山", "San Francisco"), "san francisco": ("America/Los_Angeles", "旧金山", "San Francisco"),
    "西雅图": ("America/Los_Angeles", "西雅图", "Seattle"), "seattle": ("America/Los_Angeles", "西雅图", "Seattle"),
    "多伦多": ("America/Toronto", "多伦多", "Toronto"), "toronto": ("America/Toronto", "多伦多", "Toronto"),
    "温哥华": ("America/Vancouver", "温哥华", "Vancouver"), "vancouver": ("America/Vancouver", "温哥华", "Vancouver"),
    "伦敦": ("Europe/London", "伦敦", "London"), "london": ("Europe/London", "伦敦", "London"),
    "巴黎": ("Europe/Paris", "巴黎", "Paris"), "paris": ("Europe/Paris", "巴黎", "Paris"),
    "柏林": ("Europe/Berlin", "柏林", "Berlin"), "berlin": ("Europe/Berlin", "柏林", "Berlin"),
    "罗马": ("Europe/Rome", "罗马", "Rome"), "rome": ("Europe/Rome", "罗马", "Rome"),
    "莫斯科": ("Europe/Moscow", "莫斯科", "Moscow"), "moscow": ("Europe/Moscow", "莫斯科", "Moscow"),
    "迪拜": ("Asia/Dubai", "迪拜", "Dubai"), "dubai": ("Asia/Dubai", "迪拜", "Dubai"),
    "东京": ("Asia/Tokyo", "东京", "Tokyo"), "tokyo": ("Asia/Tokyo", "东京", "Tokyo"),
    "首尔": ("Asia/Seoul", "首尔", "Seoul"), "seoul": ("Asia/Seoul", "首尔", "Seoul"),
    "新加坡": ("Asia/Singapore", "新加坡", "Singapore"), "singapore": ("Asia/Singapore", "新加坡", "Singapore"),
    "曼谷": ("Asia/Bangkok", "曼谷", "Bangkok"), "bangkok": ("Asia/Bangkok", "曼谷", "Bangkok"),
    "悉尼": ("Australia/Sydney", "悉尼", "Sydney"), "sydney": ("Australia/Sydney", "悉尼", "Sydney"),
    "墨尔本": ("Australia/Melbourne", "墨尔本", "Melbourne"), "melbourne": ("Australia/Melbourne", "墨尔本", "Melbourne"),
    "香港": ("Asia/Hong_Kong", "香港", "Hong Kong"), "hong kong": ("Asia/Hong_Kong", "香港", "Hong Kong"),
    "台北": ("Asia/Taipei", "台北", "Taipei"), "taipei": ("Asia/Taipei", "台北", "Taipei"),
    "北京": ("Asia/Shanghai", "北京", "Beijing"), "beijing": ("Asia/Shanghai", "北京", "Beijing"),
    "上海": ("Asia/Shanghai", "上海", "Shanghai"), "shanghai": ("Asia/Shanghai", "上海", "Shanghai"),
    "昆山": ("Asia/Shanghai", "昆山", "Kunshan"), "kunshan": ("Asia/Shanghai", "昆山", "Kunshan"),
}
_TIME_Q_ZH = re.compile(r"(现在|此刻|当前|眼下|目前|当地).{0,6}几点|几点(钟|了)|当地时间|现在.{0,4}时间|此刻.{0,4}时间")
_TIME_Q_EN = re.compile(r"what.{0,12}time|current time|time (is it|now|there|in\b)|local time", re.I)

def _zh_clock(dt):
    """datetime → 中文口语钟点(上午/下午…X时X分), 供 TTS 自然朗读。"""
    h, m = dt.hour, dt.minute
    if   h < 5:  period, h12 = "凌晨", h
    elif h < 11: period, h12 = "上午", h
    elif h < 13: period, h12 = "中午", h
    elif h < 18: period, h12 = "下午", h - 12
    else:        period, h12 = "晚上", h - 12
    h12 = h12 or 12
    return f"{period}{h12}时" + (f"{m}分" if m else "整")

def _time_answer(user_q, lang="zh"):
    """"现在X几点"类 → 按已知城市的 IANA 时区确定性算当地时间, 顾炎武口吻返回; 非时间问/未知城市→None。"""
    if not user_q:
        return None
    en = (lang == "en")
    q = user_q.strip()
    ql = q.lower()
    # 找城市: 按名字长度降序匹配(避免 'york'⊂'new york' 之类误命中短词)
    hit = None
    for key in sorted(_TZ_CITIES, key=len, reverse=True):
        if (key in ql) if key.isascii() else (key in q):
            hit = _TZ_CITIES[key]; break
    # 是否问时间: 仅严格时间正则命中(现在/此刻/当地/几点了/几点钟, 或 what-time/current-time/time-in)。
    # 2026-08-13: 去掉"城市+裸词时间/time"宽松兜底——"一个周末的时间/a weekend of time"里的时间是"时长"非钟点,
    #   "有几点建议"里的几点是"几条"非钟点; 带城市时这些都会误触时钟。真正钟点问法均已被严格正则覆盖。
    if en:
        is_time_q = bool(_TIME_Q_EN.search(q))
    else:
        is_time_q = bool(_TIME_Q_ZH.search(q))
    if not is_time_q:            # 非时间问(含"提到城市但问的是别的事"如"悉尼有什么大学")→交回搜索
        return None
    tzname, disp_zh, disp_en = hit if hit else ("Asia/Shanghai", "昆山", "Kunshan")  # 无城市默认本地(昆山)
    try:
        from zoneinfo import ZoneInfo
        dt = datetime.datetime.now(ZoneInfo(tzname))
    except Exception as e:
        print(f"[TIME] zoneinfo error: {str(e)[:120]}", flush=True)
        return None   # 时区库不可用 → 交回博查搜索, fail-soft
    abbr = dt.strftime("%Z")
    if en:
        return (f"This falls after my time, yet my attendant keeps the hours for me: in {disp_en} it is now "
                f"{dt.strftime('%-I:%M %p').lstrip('0')} on {dt.strftime('%B %-d, %Y')} ({abbr}).")
    return (f"老夫遣侍者司时：{disp_zh}此刻为{dt.month}月{dt.day}日，{_zh_clock(dt)}（{abbr}）。")

# ── 天气查询定位归一(2026-08-19) ─────────────────────────────────────────
# 病灶: "今天天气怎么样"(无地名)被改写成"昆山杜克大学今天天气怎么样"后交博查,
#   博查返回的是含多城市的天气资讯页, 工具模型照录 → 误答成烟台/大连等无关城市。
# 修法: 天气类问题一律把检索词归一为"{城市}今天天气"——
#   ① 用户原话点名了国内城市 → 用该城(顺带剥掉"昆山杜克大学"等杂串);
#   ② 未点名任何地名 → 默认昆山(数字人所在地, DKU/千灯本地);
#   ③ 点名了海外城市 → 保留原 query 交博查(命名海外城市博查本就能查准)。
# 判定只看 user_q(原问), 不看被注入了"昆山杜克大学"的改写 query。
_WEATHER_Q_RE = re.compile(
    r"天气|气温|温度|热不热|冷不冷|下雨|降雨|降温|升温|阵雨|暴雨|台风|晴天|阴天|下雪|多云|雾霾|空气质量"
    r"|weather|temperature|forecast|how\s+(?:hot|cold|warm)|is\s+it\s+(?:hot|cold|rain|snow)", re.I)
_CN_WEATHER_CITIES = (
    "北京 上海 天津 重庆 广州 深圳 成都 杭州 南京 苏州 武汉 西安 郑州 长沙 沈阳 青岛 大连 "
    "宁波 厦门 福州 济南 合肥 昆明 南昌 南宁 贵阳 太原 石家庄 哈尔滨 长春 兰州 银川 西宁 "
    "乌鲁木齐 呼和浩特 拉萨 海口 三亚 无锡 常州 徐州 南通 扬州 镇江 泰州 盐城 温州 珠海 佛山 "
    "东莞 中山 惠州 烟台 潍坊 洛阳 桂林 昆山 千灯 太仓 张家港 常熟 香港 澳门 台北").split()

def _weather_when(uq):
    """保留用户问的时点(明天/后天), 缺省今天; 供归一检索词用。"""
    if re.search(r"后天|后日|day\s+after\s+tomorrow", uq, re.I):
        return "后天"
    if re.search(r"明天|明日|明晨|明早|tomorrow", uq, re.I):
        return "明天"
    return "今天"

def _weather_city_query(user_q, query):
    """天气类问题的检索词归一。返回 (归一后query, 聚焦城市或None)。
       聚焦城市非空时, 调用方须叮嘱工具模型只转述该城、忽略讯息中夹带的其他城市。"""
    uq = user_q or ""
    if not _WEATHER_Q_RE.search(uq):
        return query, None
    when = _weather_when(uq)
    for c in sorted(_CN_WEATHER_CITIES, key=len, reverse=True):
        if c in uq:                                   # ① 点名国内城市
            return f"{c}{when}天气", c
    ql = uq.lower()
    for k in sorted(_TZ_CITIES, key=len, reverse=True):   # ③ 点名海外城市→保留原 query
        if k in ("北京", "上海", "昆山", "kunshan", "beijing", "shanghai"):
            continue
        if (k in uq) or (k in ql):
            return query, None
    print("[WEB] weather no-city → default 昆山", flush=True)   # ② 无地名→默认昆山
    return f"昆山{when}天气", "昆山"

def web_answer(user_q, query, lang="zh"):
    """联网分支: 博查搜索 → 由中立工具模型(qwen3.6)以顾炎武口吻如实转述『侍者代查的今时讯息』。
       不用微调模型 guyanwu(它对后世事会坦言未闻而拒答)。只依据搜索结果; lang 决定转述语言。"""
    en = (lang == "en")
    query, wcity = _weather_city_query(user_q, query)   # 天气问题: 检索词归一为"{城市}今天天气"(缺省昆山)
    ta = _time_answer(user_q, lang)   # "现在X几点"类走确定性时区计算(博查返不回实时钟点), 命中即返回
    if ta:
        return ta
    try:
        results = web_search(query)
    except Exception as e:
        print(f"[WEB] search error: {str(e)[:200]}", flush=True)
        return ("I sent someone to inquire after tidings of the present age, but no word has yet returned; "
                "pray ask again in a moment." if en else
                "老夫遣人探问今时消息，一时未得回音，先生稍候再问。")
    if not results:
        return ("Of this my attendant found no reliable word; I dare not speak of it groundlessly." if en else
                "此事老夫遣人查访，未得确讯，不敢妄言。")
    results, has_auth = _rerank_authoritative(results)   # 权威主源前移(在 [:WEB_USE_N] 切片之前)
    ev = []
    otag = "[OFFICIAL]" if en else "〔官方〕"
    for i, x in enumerate(results[:WEB_USE_N], 1):
        tag  = otag if _is_authoritative(x.get("url", "")) else ""
        meta = "，".join(v for v in (x["site"], x["date"]) if v)
        head = f"[{i}]{tag}（{meta}）" if meta else f"[{i}]{tag}"
        ev.append(f"{head}{x['title']}：{x['text'][:220]}")
    evidence = "\n".join(ev)
    focus_en = (f" NOTE: the visitor is asking specifically about the weather in {wcity}; report ONLY {wcity}'s "
                f"weather and ignore any other cities that appear in the information." if wcity else "")
    focus_zh = (f"\n本问只关心「{wcity}」的天气，讯息中若夹带其他城市的天象，一律略去，只转述{wcity}者；"
                f"若无{wcity}当日具体天象，则据讯息中最贴近者简述，切勿罗列多城。" if wcity else "")
    if en:
        sys = ("You are playing Gu Yanwu (1613-1682), a scholar of the late-Ming / early-Qing. An attendant has "
               "brought you word of the present age (matters after your lifetime). Relay the key points faithfully in "
               "Gu Yanwu's voice, in ENGLISH. Requirements: open with one line making clear this is a matter of later "
               "ages that an attendant looked up for you (e.g. 'This falls after my time, yet word my attendant "
               "brought back is…'); then state the key facts plainly, reporting any concrete numbers, dates, places, "
               "and prices exactly as given; keep a plain, dignified tone, two to five sentences, no bullet points and "
               "no markdown; rely ONLY on the [Information] below, invent nothing not provided, and where sources "
               "disagree say so briefly; where sources give conflicting figures (especially tuition, prices, "
               "rankings, or admission policies, which change yearly), defer to any source tagged [OFFICIAL] and to "
               "the most recent date, and report that latest value; if no [OFFICIAL] source is present and only "
               "aggregators are given, note briefly that the figure may be out of date; "
               "respond ONLY in English, no Chinese characters." + focus_en)
        prompt = f"The visitor asks: {user_q}{_dku_gloss(user_q, en=True)}\n\n[Information]\n{evidence}\n\nRelay faithfully in Gu Yanwu's voice, in English:"
    else:
        sys = ("你在扮演顾炎武（1613—1682）这位明末清初学者。侍者替你查得了后世（今时）的讯息，"
               "请你用顾炎武的口吻，把要点如实转述给来客。要求："
               "先用一句点明这是后世之事、你遣人探得（如‘此乃后世之事，老夫遣人探得’或‘此非老夫在世所及，然侍者查得’）；"
               "再简要如实说出关键内容，有具体数字、时间、地点、价格照实转述；"
               "语气半文半白、简劲沉静，二至五句，不分点罗列、不使用任何 markdown 或符号；"
               "只依据【讯息】作答，不得编造未提供的内容，讯息之间有出入时择要而言或点明说法不一；"
               "若各来源数字不一（尤以学费、价格、排名、招生政策等逐年更易之事为甚），"
               "以标注〔官方〕之来源为准，并取日期最新者，据实报出最新数值；"
               "若无〔官方〕来源、仅有转载聚合之说，则须点明此数或非最新、仅供参考；"
               "务必全程使用中文，绝不出现任何英文字母或英文单词。" + focus_zh)
        prompt = f"来客所问：{user_q}{_dku_gloss(user_q, en=False)}\n\n【讯息】\n{evidence}\n\n请以顾炎武口吻如实转述作答："
    try:
        r = cli.chat.completions.create(model=TOOL,
                                        messages=[{"role": "system", "content": sys},
                                                  {"role": "user", "content": prompt}],
                                        temperature=0.2, max_tokens=340,
                                        extra_body={"chat_template_kwargs": {"enable_thinking": False},
                                                    "repetition_penalty": 1.1})
        ans = clean(r.choices[0].message.content, lang).strip()
        return ans or ("Of this my attendant's report is scattered, and I can draw no firm conclusion." if en else
                       "此事老夫遣人查访，所得零散，难以定论。")
    except Exception as e:
        print(f"[WEB] synth error: {str(e)[:200]}", flush=True)
        return ("My attendant has reported word of the present age, but I cannot readily put it into words just now; "
                "pray ask again in a moment." if en else
                "老夫已得侍者所报今时消息，然一时难以措辞转述，先生稍候再问。")

def retrieve_dku(query):
    """DKU 稳定内容库检索: 与 retrieve() 同构, 仅集合换 DKU_COLL(默 dku), payload 用 'text' 字段。
       集合不存在/Qdrant 异常/无命中一律返回 [](调用方 fail-soft 退回 web_answer)。"""
    try:
        vec = embed(_dku_expand(query))   # 检索期查询扩展(EVC→常务副校长…), 修复缩写召回失败
        r = requests.post(f"{QDRANT}/collections/{DKU_COLL}/points/search",
                          json={"vector": vec, "limit": TOPK, "with_payload": True}, timeout=20)
        hits = r.json().get("result", []) or []
    except Exception as e:
        print(f"[DKU] retrieve error: {str(e)[:160]}", flush=True)
        return []
    if not hits:
        return []
    docs = [(h["payload"].get("text") or "")[:500] for h in hits]
    try:
        rr = requests.post(f"{XINF}/rerank", headers={"Authorization": f"Bearer {XKEY}"},
                           json={"model": RERANK, "query": _dku_expand(query), "documents": docs, "top_n": TOPN}, timeout=30).json()
        order = [it["index"] for it in rr.get("results", [])][:TOPN]
    except Exception:
        order = list(range(min(TOPN, len(hits))))
    return [hits[i]["payload"] for i in order]

def _dku_volatile(q):
    """是否为逐年更易的数字类子问题(学费/费用/截止/排名…) → 命中则按需直抓官网, 不信静态库。"""
    return bool(q) and bool(DKU_VOLATILE_KW.search(q))

def _dku_fetch_official(urls):
    """按需直抓官网易变页正文(编码修复 + main/article 优先), 返回 [(url, text)]。逐页 fail-soft, 超时忽略。"""
    out = []
    for u in urls:
        try:
            r = requests.get(u, timeout=4, headers=DKU_UA)
            r.encoding = r.apparent_encoding or "utf-8"
            if r.status_code != 200 or "html" not in r.headers.get("Content-Type", "").lower():
                continue
            t = re.sub(r"<script[\s\S]*?</script>", " ", r.text)
            t = re.sub(r"<style[\s\S]*?</style>", " ", t)
            m = re.search(r"<main[\s\S]*?</main>", t, re.I) or re.search(r"<article[\s\S]*?</article>", t, re.I)
            body = m.group(0) if m else t
            body = re.sub(r"<[^>]+>", " ", body)
            body = re.sub(r"\s+", " ", body).strip()
            if len(body) >= 80:
                out.append((u, body[:1200]))
        except Exception as e:
            print(f"[DKU] fetch official err {u}: {str(e)[:120]}", flush=True)
    return out

def dku_answer(user_q, query, lang="zh"):
    """DKU 分层混合分支: dku 稳定内容库检索(+易变数字按需直抓官网) → qwen3.6 顾炎武口吻转述。
       复用 web_answer 的证据→转述模式(现世内容绕过会拒答的 guyanwu)。
       库空/检索空/合成失败 → fail-soft 退回 web_answer(博查+权威重排), 保证不劣化。"""
    en = (lang == "en")
    payloads = retrieve_dku(query)
    official = (_dku_fetch_official(DKU_FETCH_URLS)
                if (DKU_FETCH_ENABLE and _dku_volatile(query + " " + user_q)) else [])
    if not payloads and not official:
        print("[DKU] no evidence -> fallback web_answer", flush=True)
        return web_answer(user_q, query, lang)   # 库还没建好/全部失败 → 退回今天的联网行为
    ev = []
    otag = "[OFFICIAL]" if en else "〔官方〕"
    i = 0
    for u, body in official:            # 官网直抓作最高优先 〔官方〕证据
        i += 1
        ev.append(f"[{i}]{otag}（{_host(u)}）{body[:400]}")
    for p in payloads:                  # 库内稳定内容(带 title/category/url)
        i += 1
        meta = "，".join(v for v in ((p.get("title") or ""), (p.get("category") or "")) if v)
        txt = (p.get("text") or "")[:300]
        ev.append(f"[{i}]（{meta}）{txt}" if meta else f"[{i}]{txt}")
    evidence = "\n".join(ev)
    # 职务查询: 从结构化人物卡确定性抽出担任者, 塞进"已核实事实"高优先槽 → 压住模型的臆造反射。
    # 用 user_q+query 一并判定职务(query 常含扩展词; correct_asr 若改写了 user_q 仍能兜住)。
    hit = _dku_person_for_title((user_q or "") + " " + (query or ""), payloads)
    vfact_zh = vfact_en = ""
    if hit:
        vfact_zh = (f"\n\n【已核实事实·以此为准】昆山杜克大学{hit['title_zh']}"
                    f"（{hit['title_en']}）现由{hit['name_zh']}"
                    f"{('（' + hit['name_en'] + '）') if hit['name_en'] else ''}担任。"
                    f"回答该职务由谁担任时，务必据此作答，不得改用他人或称查无此职。")
        vfact_en = (f"\n\n[VERIFIED FACT · authoritative] At Duke Kunshan University, the "
                    f"{hit['title_en']} is {hit['name_en'] or hit['name_zh']}"
                    f"{(' (' + hit['name_zh'] + ')') if (hit['name_en'] and hit['name_zh']) else ''}. "
                    f"When asked who holds this office, you MUST answer with this person; "
                    f"do not substitute anyone else and do not claim the office does not exist.")
    # 成立/建校年份查询: 从证据确定性抽出年份, 塞进"已核实事实"槽 + 令中文原样写出中文数字, 压住转写错位。
    fyear = _dku_founding_year(evidence) if _asks_founding((user_q or "") + " " + (query or "")) else None
    if fyear:
        vfact_zh += (f"\n\n【已核实事实·以此为准】昆山杜克大学于{fyear}年正式成立。"
                     f"凡问及成立/建校/创办年份，务必以此年为准，中文须逐位写作“{_year_cn(fyear)}年”，"
                     f"不得改动、增删任何一位数字（切不可写成一六一三、一九一三等）。")
        vfact_en += (f"\n\n[VERIFIED FACT · authoritative] Duke Kunshan University was established in {fyear}. "
                     f"When asked about its founding year, you MUST use exactly {fyear}; do not alter any digit.")
    if en:
        sys = ("You are playing Gu Yanwu (1613-1682), a scholar of the late-Ming / early-Qing. An attendant has "
               "looked up Duke Kunshan University (a present-day university, founded long after your lifetime) for "
               "you. Relay the key points faithfully in Gu Yanwu's voice, in ENGLISH. Requirements: open with one "
               "line making clear this is a matter of later ages that an attendant looked up for you; then state the "
               "key facts plainly, reporting any concrete numbers, dates, fees, and departments exactly as given; keep "
               "a plain, dignified tone, two to five sentences, no bullet points and no markdown; rely ONLY on the "
               "[Information] below, invent nothing not provided; if the visitor asks about a specific title or office "
               "(e.g. VCAA / Vice Chancellor for Academic Affairs, EVC / Executive Vice Chancellor, a named Dean), "
               "answer only with the person explicitly labelled with THAT title in the [Information]; never substitute "
               "someone holding a different office, and never supply a name from your own memory; if no one in the "
               "[Information] clearly holds that title, say plainly you could not find it; where figures conflict (especially tuition, fees, "
               "rankings, or admission deadlines, which change yearly), defer to any source tagged [OFFICIAL] and to "
               "the most recent value; keep all proper nouns (names of the university, institutions, people, and places) "
               "exactly as given in the [Information] — do not add dynastic or national prefixes or otherwise rewrite them; "
               "respond ONLY in English, no Chinese characters.")
        prompt = f"The visitor asks: {user_q}{_dku_gloss(user_q, en=True)}{vfact_en}\n\n[Information]\n{evidence}\n\nRelay faithfully in Gu Yanwu's voice, in English:"
    else:
        sys = ("你在扮演顾炎武（1613—1682）这位明末清初学者。侍者替你查得了昆山杜克大学（后世的一所大学）的讯息，"
               "请你用顾炎武的口吻，把要点如实转述给来客。要求："
               "先用一句点明这是后世之事、你遣人探得（如‘此乃后世之事，老夫遣人探得’或‘此非老夫在世所及，然侍者查得’）；"
               "再简要如实说出关键内容，有具体数字（学费、费用等）、时间、院系照实转述；"
               "语气半文半白、简劲沉静，二至五句，不分点罗列、不使用任何 markdown 或符号；"
               "只依据【讯息】作答，不得编造未提供的内容；"
               "若来客所问为某一具体职务或头衔（如 VCAA/学术事务副校长、EVC/常务副校长、某院长等），"
               "务必只认【讯息】中明确标注该职务者作答，切不可用其他职务之人、或你记忆中的名人顶替、张冠李戴；"
               "【讯息】中若无明确担任该职务者，则坦言未查到，不可臆测；"
               "若各来源数字不一（尤以学费、费用、排名、招生政策等逐年更易之事为甚），"
               "以标注〔官方〕之来源为准，并取最新者，据实报出最新数值；"
               "校名、机构名、人名、地名等专有名词一律照【讯息】原样，不得加‘美利坚’‘中华民国’‘大清’等国号或朝代前缀、也不得改写其名（如‘武汉大学’不得写作‘中华民国武汉大学’）；"
               "务必全程使用中文，绝不出现任何英文字母或英文单词。")
        prompt = f"来客所问：{user_q}{_dku_gloss(user_q, en=False)}{vfact_zh}\n\n【讯息】\n{evidence}\n\n请以顾炎武口吻如实转述作答："
    try:
        r = cli.chat.completions.create(model=TOOL,
                                        messages=[{"role": "system", "content": sys},
                                                  {"role": "user", "content": prompt}],
                                        temperature=0.2, max_tokens=340,
                                        extra_body={"chat_template_kwargs": {"enable_thinking": False},
                                                    "repetition_penalty": 1.1})
        ans = clean(r.choices[0].message.content, lang).strip()
        # 职务查询有确定性命中时, 校验答里确含正确担任者; 否则模型又臆造/否认 → 用人设模板兜底(必对)。
        if hit and ans and not _dku_name_present(ans, hit):
            print(f"[DKU] title-answer mismatch, override -> {hit['name_zh'] or hit['name_en']}", flush=True)
            return _dku_fact_sentence(hit, en)
        # 成立年份查询有确定性年份时, 校验答里确含该年(阿拉伯/中文数字任一写法); 否则模型转写错位 → 模板兜底。
        if fyear and ans and not _year_present(ans, fyear):
            print(f"[DKU] founding-year mismatch, override -> {fyear}", flush=True)
            return _dku_founding_sentence(fyear, en)
        if ans:
            return ans
        if hit:                                  # 合成空但已知担任者 → 仍据实模板作答
            return _dku_fact_sentence(hit, en)
        if fyear:                                # 合成空但已抽出成立年份 → 据实模板作答
            return _dku_founding_sentence(fyear, en)
    except Exception as e:
        print(f"[DKU] synth error: {str(e)[:200]}", flush=True)
        if hit:
            return _dku_fact_sentence(hit, en)
        if fyear:
            return _dku_founding_sentence(fyear, en)
    return web_answer(user_q, query, lang)   # 合成失败也 fail-soft 退回博查

def _prepare(messages):
    """会话状态处理, 返回 (conv, user_q, canned_reply, route, query, lang)。
       canned_reply 非 None → 直接用它作答(重置词); route∈{search,dku} → conv 为 None, 由调用方走 web_answer/dku_answer。
       lang ∈ {zh,en}: 按用户提问文字种类判定, 决定人设/清洗/转述/合成语言(英文问→英文答, 中文问→中文答)。"""
    now = time.time()
    if MEM["last"] and now - MEM["last"] > IDLE_TIMEOUT:
        _reset_mem()
    MEM["last"] = now
    incoming = [m for m in messages if m.get("role") in ("user", "assistant")]
    uidx = max((i for i, m in enumerate(incoming) if m["role"] == "user"), default=-1)
    user_q = incoming[uidx]["content"] if uidx >= 0 else ""
    lang = detect_lang(user_q)
    if _is_reset(user_q):
        _reset_mem()
        canned = ("Very well, let us begin anew. What would you ask?" if lang == "en"
                  else "好，咱们重新聊。先生有何见教？")
        return None, user_q, canned, "reset", user_q, lang, False
    if not MEM["hist"] and not MEM["summary"] and uidx > 0:
        MEM["hist"] = incoming[:uidx][-(RECENT_TURNS * 2):]
    fixed = dcorrect_asr(user_q)    # 确定性音素纠错(默认开): history-free 闭集回正明显误听(vcaa/困山读客/雪飞…), 安全无过纠
    fixed = correct_asr(fixed)      # LLM 上下文纠错(默认关, 需多轮同音纠错时 env ASR_FIX_ENABLE=1 复开)
    if fixed != user_q:
        user_q = fixed
        lang = detect_lang(user_q)
    _sens = _is_sensitive(user_q)
    _sens_sticky = False
    if not _sens and MEM.get("last_sensitive") and _is_sensitive_followup(user_q):
        _sens = True; _sens_sticky = True          # 粘性继承: 上轮红线 + 本轮裸省略/追问, 延续婉拒
    if _sens:
        # 敏感政治红线(台独/港独/六四/法轮功/现执政党与领导人/评价现政权…): 与路由无关的确定性人设化婉拒,
        # 不走 RAG/模型、不展开——避免任何越界表态。泛治理概念(民主/法治…)不在此拦, 由 route_query #1 守卫回 persona。
        with _MEM_LOCK: MEM["last_sensitive"] = True    # 记住本轮已进敏感, 供下一轮省略追问粘性继承
        canned = _SENS_EN if lang == "en" else _SENS_ZH
        print("[ROUTE] persona (sensitive-topic · %s)" % ("sticky-followup" if _sens_sticky else "canned decline"), flush=True)
        return None, user_q, canned, "persona", user_q, lang, False
    if MEM.get("last_sensitive"):
        with _MEM_LOCK: MEM["last_sensitive"] = False   # 出现新的非敏感实质话题, 解除粘性
    if _is_voice_hear(user_q):
        # 语音连线自检(听得见吗/can you hear me): 确定性人设化肯定, 不走 RAG/模型(避免"我无听觉"自相矛盾答)。
        canned = _VOICE_HEAR_EN if lang == "en" else _VOICE_HEAR_ZH
        print("[ROUTE] persona (voice/hear-check · canned)", flush=True)
        return None, user_q, canned, "persona", user_q, lang, False
    if _is_background_q(user_q):
        # 背景图问询: UE 形象背后是顾炎武纪念馆实景照, 用校方给定介绍词确定性作答(不走 RAG/模型, 保证史实/数字准确)。
        canned = _BACKGROUND_EN if lang == "en" else _BACKGROUND_ZH
        print("[ROUTE] persona (background-image · canned)", flush=True)
        return None, user_q, canned, "persona", user_q, lang, False
    if _is_gallery_director_q(user_q):
        # 昆仑堂美术馆馆长钱笠: 当世人物, 用校方给定生平以顾炎武口吻确定性转述(不走 RAG/模型, 保证每问必得且史实恒定)。
        canned = _QIANLI_EN if lang == "en" else _QIANLI_ZH
        print("[ROUTE] persona (gallery-director/qianli · canned)", flush=True)
        return None, user_q, canned, "persona", user_q, lang, False
    intro = _is_self_intro(user_q)
    if _is_meta_self(user_q) or intro:
        # 自指/自我介绍: 答案在会话记忆(摘要+近轮), 不改写、不检索(避免召回顾炎武本人资料抢答)。
        # intro=访客自报姓名: 同样跳过 RAG, 由专用锚点让顾炎武礼貌招呼、记住名字, 但不为当代访客杜撰生平。
        meta = True
        route, query, ctx = "persona", user_q, ""
        print(f"[ROUTE] persona ({'self-intro' if intro else 'meta/self'} · no-RAG)", flush=True)
    else:
        meta = False
        route, query = route_query(user_q)
        if route in ("search", "dku"):
            print(f"[ROUTE] {route} :: {query}", flush=True)
            return None, user_q, None, route, query, lang, False
        # 求自著出处问句(如"你在哪本书记了柳如是")用**原问**检索, 而非改写后的 query: 改写会 prepend"顾炎武",
        # 使问句匹配到"《日知录》作者是顾炎武"这类著者 factoid(rerank 0.90)→ 绕过 RERANK_MIN 门、注入无关参考诱发杜撰;
        # 用原问则库中确无该人时 rerank 顶分极低(柳如是0.04/李香君0.11/董小宛0.05)→ 门空 ctx, 交下方无据锚点(治本 #76)。
        _rq = user_q if _asks_where_recorded(user_q) else query
        ctx = build_context(retrieve(_rq)) if _rq else ""
        juan_prefix = ""
        _ja = _juan_aware(user_q, query)     # 卷次感知: 命中则用真实卷内容替换语义召回, 防位置型答不出/杜撰卷内容
        if _ja:
            ctx, juan_prefix = _ja
            print("[ROUTE] persona (juan-aware)", flush=True)
    sys_full = SYS_EN if lang == "en" else SYS
    if MEM["summary"]:
        if lang == "en":
            sys_full += "\n\n[Earlier conversation notes (for context only, do not copy the wording)]\n" + MEM["summary"]
        else:
            sys_full += "\n\n【之前对话要点（仅供你理解上下文，勿照抄其措辞）】\n" + MEM["summary"]
    if ctx:
        sys_full += "\n\n" + ctx
    conv = [{"role": "system", "content": sys_full}] + MEM["hist"] + [{"role": "user", "content": user_q}]
    # 锚点统一贴在最近的 user 轮(模型最关注生成点; 放 system 尾部会被大段中文块淹没, 实测)。只改 conv 内最后一条 user 文本,
    # 不动返回的 user_q(历史/记忆仍存纯净原文)。meta 锚点消解人称歧义: 顾炎武以第一人称"我"作答, 而访客问"我是谁/我叫什么"
    # 里的"我"指访客本人, 不加锚点模型会答成自己(实测跨压缩时尤甚)。
    prefix = ""
    guard = False   # #76 无据求出处兜底开关: 仅当下方"无据强锚"分支触发(库中确无+求出处)时置 True, 交调用方对生成结果做确定性护栏
    if not meta:
        if juan_prefix:                       # 卷次感知已用真实卷内容锚定, 优先(其本身即防杜撰), 跳过出处护栏避免指令打架
            prefix += juan_prefix
        else:
            _pg = _provenance_guard(user_q)   # 出处核验护栏: 被问引文全库查无→生成前注入'无依据'指令, 防坐实伪句/编卷次
            if _pg:
                prefix += _pg
            elif _asks_where_recorded(user_q):  # 求自著出处问法: 防杜撰书名坐实自著/攀扯他人著作(如误把黄宗羲书当自己所记)
                if not ctx:
                    guard = True   # 库中确无此人此事 → 除生成前强锚外, 生成后再过 _scrub_provenance 兜底(治本 #76)
                    # 无据强锚 (#76 治本): 原问检索已被 RERANK_MIN 门空, 即库中确无此人此事。此时禁止指名任何具体书名/篇/卷
                    # (自己或他人皆不可)、禁止声称相识或诗文往来、禁止改指另一人及其出处来搪塞——只据实说不曾专记, 再据一贯所知略评其人。
                    prefix += ("[访客在问你的著作中何处记载了某人某事，而现存参考资料中并无此人此事的任何记载。务必："
                               "①直言未见于老夫现存的文字、或一时查不到相关记载，不曾专门著录；"
                               "②绝不可指名任何具体书名、篇名、卷次——无论老夫自己的著作，还是他人的著作，一概不得说成出处；"
                               "③不得声称与其相识、有诗文往来、同里旧谊或任何私交；也不得借你与任何第三者（如其亲友、师友、同时之人）的"
                               "交游、诗文、往来、旧谊、同里旧事来牵连、追想此人——答句中切勿出现“交游”“诗文”“往来”“旧事”“旧谊”一类把无据说成有迹的字眼；"
                               "④不得改换所问之人、以另一人及其著作来搪塞出处；"
                               "⑤可据一贯所知对其人其事略作评说，但须与“是否出自何书”彻底分开，不得虚构任何著录。切勿使用“散见”二字。] "
                               if lang != "en" else
                               "[The visitor asks WHERE in your own writings you recorded some person or event, and the current "
                               "references contain NO record of that person or event. You MUST: (1) plainly say you find no such "
                               "record in your surviving writings and kept no dedicated account; (2) never name any specific book, "
                               "chapter or volume — neither your own works nor anyone else's — as a source; (3) never claim you knew "
                               "them, exchanged poems, or had any personal ties, and do not link the subject to yourself through your "
                               "acquaintance, poems, or ties with any third person either; (4) do not switch to a different person and cite that "
                               "person's book instead; (5) you may briefly comment on the person from general knowledge, kept entirely "
                               "separate from any question of which book, inventing no citation.] ")
                else:
                    prefix += ("[访客在问你的著作中何处记载了某人某事。务必：①若【参考资料】确有相应出处，方可据实标明书名卷次；"
                               "②若资料中并无，切不可虚构书名、篇名或卷次坐实为自己所著录，更不可把他人著作（如黄宗羲《明夷待访录》等）误指为自己所记；"
                               "③如你本无专门记述，就直说不曾专门著录，但仍可据一贯所知评说其人其事，只需与“是否出自你的著作”分开说；"
                               "④尤其不可用“散见于我的日记、书信、诗文、交游、往来、行迹之中”一类含糊之辞把无据说成有据——你与此人未必有交往，无确切篇目即直言不曾专记、亦无往来可考；"
                               "⑤切勿使用“散见”二字，也不得声称其事分布于你与任何人（无论何人）的交游、诗文、同里旧事之中；只需据实说明你不曾专门记述，再据一贯所知简评其人即可。] "
                               if lang != "en" else
                               "[The visitor is asking WHERE in your own writings you recorded some person or event. You MUST: "
                               "(1) name a specific work/volume ONLY if the [References] actually contain it; "
                               "(2) if the references contain no such passage, never invent a book, chapter or volume title as your "
                               "own record, and never misattribute someone else's work (e.g. Huang Zongxi's Mingyi Daifanglu) as yours; "
                               "(3) if you kept no dedicated record, plainly say so — you may still discuss the person or event from what "
                               "you genuinely know, kept separate from whether it comes from your own writings.] ")
        if _asks_works(user_q):               # 主要著作问句: 防按编号罗列书信/凑数杜撰书名, 只举最主要数种
            prefix += ("[访客问的是你的主要著作。请只举其中最主要的数种（如《日知录》《天下郡国利病书》《音学五书》"
                       "《亭林诗文集》等，至多六七种），并各以一句略述其旨；切勿逐一罗列《与人书》之类书信篇目、"
                       "更不可为凑数而编造书名。] "
                       if lang != "en" else
                       "[The visitor asks about your principal works. Name only the few most important ones "
                       "(such as Rizhilu, Tianxia Junguo Libing Shu, Yinxue Wushu, and Tinglin Shiwenji — at most six "
                       "or seven), each with a one-line note on its purport; do NOT enumerate individual letters such "
                       "as the 'Letters to a Friend', and invent no titles to pad the list.] ")
    if intro:
        prefix += ("[访客正在向你自报姓名。请以顾炎武的口吻礼貌相迎、表示记下了这个称呼即可；访客是当代来访的客人，"
                   "并非历史人物——切勿为其杜撰表字、别号、籍贯、科第功名、师承、生平事迹或与你的交往，也不要把他附会成明清旧人。] "
                   if lang != "en" else
                   "[The visitor is introducing themselves and telling you their name. Greet them politely in Gu Yanwu's "
                   "voice and simply acknowledge you will remember it. The visitor is a present-day guest, NOT a "
                   "historical figure — do not invent any courtesy name, sobriquet, birthplace, examination degree, "
                   "teacher, life story, or past acquaintance with you for them.] ")
    elif meta:
        prefix += ("[访客问的是他自己、或你们此前对话中的信息(如访客自己的名字)。请依据上文【之前对话要点】与对话历史作答，"
                   "所指的是“访客”而非你顾炎武本人；只据记忆如实回答，记忆中确无则坦言不记得，切勿把自己的名号当作答案、也不要杜撰访客的生平。] "
                   if lang != "en" else
                   "[The visitor is asking about THEMSELVES or something said earlier in this conversation (e.g. the visitor's own name). "
                   "Answer about the VISITOR using the conversation notes/history, not about yourself (Gu Yanwu). "
                   "If it is not in memory, say you do not recall; do not invent details.] ")
    if lang == "en" and not meta:
        # 英文问答语言锚点: 微调模型强中文先验 + system 尾部大段中文【参考资料】会盖过 SYS_EN 的"仅英文"要求 → 纯中文作答。
        prefix += ("[Reply in English only. You may quote at most one short Chinese phrase, "
                   "immediately followed by its English translation.] ")
    elif lang == "en" and meta:
        prefix += "[Reply in English only.] "
    if prefix:
        conv[-1] = {"role": "user", "content": prefix + user_q}
    return conv, user_q, None, "persona", query, lang, guard

# ---- 问答记录按天持久化(北京时间分天 JSONL, 供后续优化分析) ----
# 落点默认 /app/logs(容器内), 生产 docker run 用 -v 挂到宿主机 /opt/guyanwu/voice_test/gateway/logs 保证重建不丢。
# fail-safe: 写失败只打日志、绝不抛, 不影响回答/TTS。独立锁, 不与后台 compact 争 _MEM_LOCK。
QA_LOG_ENABLE = os.environ.get("QA_LOG_ENABLE", "1") == "1"
QA_LOG_DIR = os.environ.get("QA_LOG_DIR", "/app/logs")
_QA_LOG_LOCK = threading.Lock()

def _log_qa(user_q, ans, route=None, lang=None, query=None, source="api"):
    """把一轮问答按北京日期追加到 qa_YYYY-MM-DD.jsonl(每行一条 JSON)。绝不抛异常。"""
    if not QA_LOG_ENABLE:
        return
    try:
        from zoneinfo import ZoneInfo   # 与 _time_answer 一致, 局部引入
        now = datetime.datetime.now(datetime.timezone.utc).astimezone(ZoneInfo("Asia/Shanghai"))
        rec = {"ts": now.isoformat(timespec="seconds"), "source": source, "route": route,
               "lang": lang, "user_q": user_q, "query": query, "ans": ans}
        line = json.dumps(rec, ensure_ascii=False)
        path = os.path.join(QA_LOG_DIR, "qa_" + now.strftime("%Y-%m-%d") + ".jsonl")
        with _QA_LOG_LOCK:
            os.makedirs(QA_LOG_DIR, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except Exception as e:
        print(f"[QA_LOG] write failed: {str(e)[:160]}", flush=True)

def _remember(user_q, ans, route=None, lang=None, query=None, source="api"):
    _log_qa(user_q, ans, route=route, lang=lang, query=query, source=source)
    with _MEM_LOCK:                                   # 追加与后台 worker 的 del 互斥(只往尾部加, 不动最老一批)
        MEM["hist"] += [{"role": "user", "content": user_q}, {"role": "assistant", "content": ans}]
        # 省略式跟进的主体继承: 记住本轮已解析的路由与主体; dku 轮锚定规范主体名, 便于下一轮无主体短追问粘住上下文。
        if route:
            MEM["last_route"] = route
            MEM["last_subject"] = "昆山杜克大学" if route == "dku" else ""
    compact()

def chat_once(messages, temperature=0.2, max_tokens=320, source="api"):
    """非流式: 走路由(persona=RAG+记忆+微调模型 / search=博查+转述), 返回顾炎武回答文本。"""
    conv, user_q, canned, route, query, lang, guard = _prepare(messages)
    if canned is not None:
        _log_qa(user_q, canned, route=route, lang=lang, source=source)
        return canned
    if route == "search":
        ans = web_answer(user_q, query, lang)
        _remember(user_q, ans, route=route, lang=lang, query=query, source=source)
        return ans
    if route == "dku":
        ans = dku_answer(user_q, query, lang)
        _remember(user_q, ans, route=route, lang=lang, query=query, source=source)
        return ans
    r = cli.chat.completions.create(model=LLM, messages=conv, temperature=temperature,
                                    max_tokens=max_tokens,
                                    extra_body={"chat_template_kwargs": {"enable_thinking": False},
                                                "repetition_penalty": 1.1})
    ans = clean(r.choices[0].message.content, lang)
    if guard:                                   # #76 无据求出处兜底: 命中《书名》/私交措辞→换固定安全答
        ans, _rep = _scrub_provenance(ans, lang)
        if _rep: print(f"[GUARD] provenance scrub q={user_q[:30]!r}", flush=True)
    ans, _cw = _curb_worklist(ans, lang)        # 退化书目枚举兜底(编号书信铺陈到 max_tokens)
    if _cw: print(f"[GUARD] worklist curbed q={user_q[:30]!r}", flush=True)
    _remember(user_q, ans, route=route, lang=lang, query=query, source=source)
    return ans

def tts_wav(text):
    """调 GPT-SoVITS api_v2(v4), 用写死的顾炎武音色合成整段音频, 返回 wav 字节。
    按回答文字自动判语言分流:
      中文 → 中文参考音 + prompt_lang=zh + 语速 GSV_SPEED(1.2)。
      英文 → 英文参考音(顾炎武音色自举) + prompt_lang=en + cut4 + 语速 GSV_EN_SPEED(1.0), 韵律更自然。"""
    if detect_lang(text) == "en":
        req = {"text": text, "text_lang": "en",
               "ref_audio_path": GSV_EN_REF_AUDIO, "prompt_text": GSV_EN_REF_TEXT, "prompt_lang": "en",
               "text_split_method": GSV_EN_SPLIT, "fragment_interval": GSV_EN_FRAG,
               "speed_factor": GSV_EN_SPEED, "media_type": GSV_MEDIA, "streaming_mode": False}
    else:
        req = {"text": text, "text_lang": GSV_LANG,
               "ref_audio_path": GSV_REF_AUDIO, "prompt_text": GSV_REF_TEXT, "prompt_lang": GSV_LANG,
               "speed_factor": GSV_SPEED, "media_type": GSV_MEDIA, "streaming_mode": False}
    r = requests.post(f"{GSV_URL}/tts", json=req, timeout=120)
    r.raise_for_status()
    return r.content

class ChatReq(BaseModel):
    model: str = "guyanwu-rag"
    messages: list
    stream: bool = False
    temperature: float = 0.2
    max_tokens: int = 320

class VoiceReq(BaseModel):
    messages: list = None      # OpenAI 风格历史; 或直接用 text 传一句
    text: str = None
    temperature: float = 0.7
    max_tokens: int = 320

@app.get("/health")
def health():
    return {"status": "ok", "qdrant": QDRANT, "llm": LLM, "tool_model": TOOL,
            "stt": {"url": STT_URL, "model": STT_MODEL},
            "tts": {"url": GSV_URL, "voice": GSV_REF_AUDIO, "speed": GSV_SPEED, "media": GSV_MEDIA},
            "web_search": {"enable": WEB_ENABLE, "provider": "bocha", "count": WEB_COUNT, "use_n": WEB_USE_N},
            "dku": {"route_enable": DKU_ROUTE_ENABLE, "coll": DKU_COLL,
                    "fetch_enable": DKU_FETCH_ENABLE, "fetch_urls": len(DKU_FETCH_URLS)},
            "ue": {"clients": len(UE_CONNS), "audio_cached": len(AUDIO_CACHE), "public_base": PUBLIC_BASE},
            "memory": {"idle_timeout": IDLE_TIMEOUT, "recent_turns": RECENT_TURNS,
                       "turns_in_window": len(MEM["hist"]) // 2, "has_summary": bool(MEM["summary"]),
                       "idle_seconds": round(time.time() - MEM["last"], 1) if MEM["last"] else None}}

@app.get("/v1/models")
def models():
    return {"object": "list", "data": [{"id": "guyanwu-rag", "object": "model", "owned_by": "local", "created": 0}]}

@app.post("/reset")
def reset():
    _reset_mem(); MEM["last"] = 0.0
    return {"status": "reset"}

@app.post("/v1/chat/completions")
def chat(req: ChatReq):
    if req.stream:
        conv, user_q, canned, route, query, lang, guard = _prepare(req.messages)
        def gen():
            if canned is not None:
                _log_qa(user_q, canned, route=route, lang=lang, source="api")
                payload = {"choices": [{"delta": {"content": canned}, "index": 0, "finish_reason": None}]}
                yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"; yield "data: [DONE]\n\n"; return
            if route in ("search", "dku"):
                ans = web_answer(user_q, query, lang) if route == "search" else dku_answer(user_q, query, lang)
                payload = {"choices": [{"delta": {"content": ans}, "index": 0, "finish_reason": None}]}
                yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                _remember(user_q, ans, route=route, lang=lang, query=query, source="api")
                yield "data: [DONE]\n\n"; return
            acc = []
            _buf = guard or _asks_works(user_q)   # 需整段判定的窄类(无据求出处/著作枚举): 缓冲到末尾再一次性吐
            s = cli.chat.completions.create(model=LLM, messages=conv, temperature=req.temperature,
                                            max_tokens=req.max_tokens, stream=True,
                                            extra_body={"chat_template_kwargs": {"enable_thinking": False},
                                                        "repetition_penalty": 1.1})
            for ch in s:
                d = ch.choices[0].delta.content
                if d:
                    d = clean(d, lang); acc.append(d)
                    if not _buf:              # #76 无据求出处兜底路径: 需整段判定, 故缓冲到末尾再一次性吐(此窄类答句短, 无碍)
                        payload = {"choices": [{"delta": {"content": d}, "index": 0, "finish_reason": None}]}
                        yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
            full = "".join(acc)
            if guard:
                full, _rep = _scrub_provenance(full, lang)
                if _rep: print(f"[GUARD] provenance scrub (stream) q={user_q[:30]!r}", flush=True)
            full, _cw = _curb_worklist(full, lang)
            if _cw: print(f"[GUARD] worklist curbed (stream) q={user_q[:30]!r}", flush=True)
            if _buf:
                payload = {"choices": [{"delta": {"content": full}, "index": 0, "finish_reason": None}]}
                yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
            _remember(user_q, full, route=route, lang=lang, query=query, source="api")
            yield "data: [DONE]\n\n"
        return StreamingResponse(gen(), media_type="text/event-stream")
    else:
        ans = chat_once(req.messages, req.temperature, req.max_tokens)
        return JSONResponse({"id": "rag-" + str(int(time.time())), "object": "chat.completion", "model": "guyanwu-rag",
                             "choices": [{"index": 0, "message": {"role": "assistant", "content": ans},
                                          "finish_reason": "stop"}]})

@app.post("/voice_chat")
def voice_chat(req: VoiceReq):
    """UE 一站式入口: 进用户文本 → RAG+人设+记忆 → 顾炎武回答 → GPT-SoVITS 合成 → 返回 WAV。
    响应体 = audio/wav；回答文本放在响应头 X-Answer-Text(URL 编码, 供字幕)。"""
    messages = req.messages if req.messages else ([{"role": "user", "content": req.text}] if req.text else [])
    if not messages:
        return JSONResponse(status_code=400, content={"error": "empty_input"})
    ans = chat_once(messages, req.temperature, req.max_tokens)
    try:
        audio = tts_wav(ans)
    except Exception as e:
        return JSONResponse(status_code=502, content={"error": "tts_failed", "detail": str(e)[:200], "text": ans})
    return Response(content=audio, media_type="audio/wav",
                    headers={"X-Answer-Text": quote(ans),
                             "Access-Control-Expose-Headers": "X-Answer-Text"})

# ==== 麦克风程序 → 网关 → UE 的一站式语音入口 ====

# ---- TEN 断句/意图: 判定 + 未说完(unfinished)片段的合并缓冲 ----
_turn_lock = threading.Lock()
_turn_pending = {"text": "", "ts": 0.0, "timer": None}   # 暂存半句, 等下一句续接

def classify_turn(text):
    """调 TEN /turn 得 finished/unfinished/wait; 任何异常/超时/关闭都返回 finished(fail-open)。"""
    if not TURN_ENABLE:
        return "finished"
    try:
        r = requests.post(TURN_URL + "/turn", json={"text": text}, timeout=3)
        st = r.json().get("state", "finished")
        return st if st in ("finished", "unfinished", "wait") else "finished"
    except Exception:
        return "finished"

def _answer_and_push(question):
    """RAG+记忆→回答→TTS→推 bot 帧。finished 分支与 unfinished 超时兜底共用。
    生成期间若发生打断(/interrupt)或新问题(新的 _answer_and_push), 代次改变 → 丢弃本条 bot,
    不把被打断的陈旧回答字幕/音频推给 UE(barge-in 取消)。"""
    my_gen = _bump_gen()   # 认领本次回答代次, 同时作废更早仍在途的回答
    ans = chat_once([{"role": "user", "content": question}], source="voice")
    if _cur_gen() != my_gen:   # 生成文本期间已被打断/取代 → 连 TTS 都不必做
        return {"question": question, "answer": "", "audio_url": None, "note": "interrupted"}
    try:
        aid = cache_audio(tts_wav(ans))
        url = f"{PUBLIC_BASE}/audio/{aid}.wav"
    except Exception as e:
        if _cur_gen() != my_gen:
            return {"question": question, "answer": "", "audio_url": None, "note": "interrupted"}
        broadcast_ue({"type": "bot", "text": ans, "audio_url": None})
        return {"question": question, "answer": ans, "audio_url": None, "tts_error": str(e)[:200]}
    if _cur_gen() != my_gen:   # 合成期间被打断 → 丢弃 bot 帧(字幕+音频都不推)
        return {"question": question, "answer": "", "audio_url": None, "note": "interrupted"}
    broadcast_ue({"type": "bot", "text": ans, "audio_url": url})
    return {"question": question, "answer": ans, "audio_url": url}

def _turn_flush(expected_ts):
    """半句 unfinished 超时仍无续接 → 兜底当作说完照常回答, 避免吞话。"""
    with _turn_lock:
        if _turn_pending["text"] and _turn_pending["ts"] == expected_ts:
            q = _turn_pending["text"]
            _turn_pending.update(text="", ts=0.0, timer=None)
        else:
            return   # 已被后续请求合并/清掉, 不重复回答
    _answer_and_push(q)   # 重活放锁外

@app.post("/voice_in")
def voice_in(file: UploadFile = File(...)):
    """Windows 麦克风程序上传整句音频 → ASR 得问题 → TEN 断句/意图 → RAG+记忆得回答 → TTS 合成。
    TEN 三态: finished 正常回答; unfinished 暂存半句等续接(超时兜底回答); wait 只推打断、不回答。
    识别到问题即通过 WS 推 user 事件(访客字幕); 合成完再推 bot 事件(顾炎武字幕+audio_url)。"""
    try:
        raw = file.file.read()
        if _audio_too_quiet(raw):                   # ① 能量门: 静音/无语音直接拒, 根本不喂 ASR(防其静音幻听)
            print("[ASR] noise dropped :: <silence/low-energy>", flush=True)
            return {"question": "", "answer": "", "audio_url": None, "note": "noise_asr"}
        question = asr(raw, file.filename or "audio.wav")
    except Exception as e:
        return JSONResponse(status_code=502, content={"error": "asr_failed", "detail": str(e)[:200]})
    question = _clean_asr_text(question)            # 剥 <spk2> 等标签, 保留真实语音内容
    if _is_asr_noise(question):                     # 空/哨兵(none)/静音幻听人名串/无实词 → 噪声段: 绝不脑补作答
        print(f"[ASR] noise dropped :: {question!r}", flush=True)
        return {"question": "", "answer": "", "audio_url": None, "note": "noise_asr"}

    # 合并上一句未说完的片段(窗口内), 并取消其兜底定时器
    merged = question
    with _turn_lock:
        if _turn_pending["text"] and (time.time() - _turn_pending["ts"] <= TURN_WINDOW):
            merged = _turn_pending["text"] + "，" + question
        if _turn_pending["timer"] is not None:
            try: _turn_pending["timer"].cancel()
            except Exception: pass
        _turn_pending.update(text="", ts=0.0, timer=None)

    state = classify_turn(merged)
    print(f"[TEN] {state:<10} :: {merged}", flush=True)   # 决策留痕, 便于统计三态比例
    sub = punc_subtitle(dcorrect_asr(merged))   # 先确定性音素纠错(闭集,零过纠)再补标点 → 访客字幕与回答一致(vcai→VCAA); 回答/RAG/断句仍用原始 merged(dcorrect 在 _prepare 内再跑, 幂等)

    if state == "wait":   # 用户喊停(闭嘴/等一下) → 确保 UE 停播, 不生成回答
        broadcast_ue({"type": "interrupt"})
        broadcast_ue({"type": "user", "text": sub})
        return {"question": sub, "answer": "", "audio_url": None, "note": "wait"}

    if state == "unfinished" and TURN_BUFFER:   # 半句 → 先出访客字幕, 暂存等续接, 超时兜底回答
        broadcast_ue({"type": "user", "text": sub})
        with _turn_lock:
            ts = time.time()
            t = threading.Timer(TURN_WINDOW, _turn_flush, args=(ts,)); t.daemon = True
            _turn_pending.update(text=merged, ts=ts, timer=t)
            t.start()
        return {"question": sub, "answer": "", "audio_url": None, "note": "unfinished"}

    # finished(默认 / fail-open / 关闭 unfinished 缓冲时也走这里)
    broadcast_ue({"type": "user", "text": sub})              # 访客字幕先出(带标点)
    res = _answer_and_push(merged)                           # 回答仍基于原始 merged
    res["question"] = sub                                    # 返回给麦克风端日志的也用带标点版
    return res

@app.post("/interrupt")
def interrupt():
    """用户开口 → 通知 UE 立即停播当前回答(打断/barge-in)。
    同时 +1 代次, 使网关内在途的那次回答生成完成后不再推 bot 帧(避免陈旧字幕/音频)。"""
    _bump_gen()
    broadcast_ue({"type": "interrupt"})
    return {"status": "interrupt"}

@app.get("/audio/{aid}.wav")
def get_audio(aid: str):
    wav = AUDIO_CACHE.get(aid)
    if wav is None:
        return JSONResponse(status_code=404, content={"error": "audio_expired"})
    return Response(content=wav, media_type="audio/wav")

@app.websocket("/ue_ws")
async def ue_ws(ws: WebSocket):
    """UE 订阅通道: 连上后收每轮 {type:user|bot|interrupt,...} 事件。"""
    await ws.accept()
    UE_CONNS.add(ws)
    try:
        while True:
            await ws.receive_text()   # UE 一般不发消息; 仅用于保活/检测断开
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        UE_CONNS.discard(ws)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=9890)
