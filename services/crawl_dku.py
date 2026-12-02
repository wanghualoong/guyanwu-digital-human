#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
昆山杜克大学(DKU)官网稳定内容 → 独立向量库 dku (2026-08-05)
分层混合方案的「稳定内容 RAG 层」。易变数字(学费/截止/政策)不入此库, 由网关按需直抓官网(见 app.py)。

发现:   逐子域取 sitemap.xml(WordPress/Yoast, sitemap index → 子 sitemap → 页 URL), 自动展开;
        丢弃频变/无正文子 sitemap(news/events/story/jet-menu/jet-popup/category/post_tag)与频变/资源 URL。
抽正文: <main>/<article> 优先(admissions 站有), 否则整页; 按块级标签切行;
        **按子域做跨页行频去样板**(导航巨型菜单/页脚在每页重复 → 出现率高者剔除), 这是站点无关的通用去样板法。
分类:   category = 子域 + 首路径段(如 admissions/why-duke-kunshan、www/about), 写进 payload 便于溯源/过滤。
入库:   独立集合 dku(dim 4096, Cosine), 与 guyanwu 集合互不影响; 全量重建(稳定内容重建成本低)。
纯 requests + re 实现(宿主机 python3 即可跑, 与 index_corpus_v2.py 同栈, 无重依赖)。

编码坑: requests 默认可能按 latin-1 解码 → 中文乱码; 必须 r.encoding = r.apparent_encoding。
连接:   宿主直连 QDRANT/XINF 127.0.0.1。若宿主不能出网, 改在容器内跑并把 QDRANT 换 guyanwu-qdrant:6333。
"""
import re, time, hashlib, requests, os, sys, html
from collections import Counter
from urllib.parse import urlparse, urljoin

QDRANT = os.environ.get("QDRANT_URL", "http://127.0.0.1:6333")
COLL   = os.environ.get("DKU_COLL", "dku")
DIM    = 4096
XINF   = os.environ.get("XINF_URL", "http://127.0.0.1:9998/v1")
XKEY   = os.environ.get("XINF_KEY", "")
EMB    = os.environ.get("EMB_MODEL", "Qwen3-Embedding-8B")
HDR    = {"Authorization": f"Bearer {XKEY}", "Content-Type": "application/json"}

# 抓取的子域(逗号分隔)。默认机构核心 www+admissions; library 多为 new-books/blog/video 噪声, 默认不含, 需要可加。
SUBDOMAINS = [s.strip() for s in os.environ.get("DKU_SUBDOMAINS", "www,admissions").split(",") if s.strip()]
ROOT_DOMAIN = "dukekunshan.edu.cn"
UA = {"User-Agent": "Mozilla/5.0 (compatible; DKU-KB-crawler/1.0)"}

# 丢弃的子 sitemap(频变/无正文): 新闻/活动/学生故事/菜单/弹窗/分类/标签
SUBMAP_EXCL = re.compile(os.environ.get("DKU_SUBMAP_EXCLUDE",
    r"(news|jet-menu|jet-popup|post_tag|category|events|story)-sitemap"), re.I)
# 丢弃的页 URL: 新闻/日期归档/活动/评论/带查询串/二进制资源;
# leadership / board-of-trustees 的**根列表页**也丢弃(改由双语人物卡模块专门抓取配对, 见下),
# 但 /leadership/<name>/ 个人 bio 子页仍保留(英文细节, 增召回) —— 故用 $ 只锚定根页。
URL_EXCL = re.compile(os.environ.get("DKU_URL_EXCLUDE",
    r"/news/|/20\d\d/|/event|/comments/|\?|/(leadership|board-of-trustees)/?$|"
    r"\.(pdf|jpe?g|png|gif|svg|zip|docx?|pptx?|xlsx?|mp4|mp3)(/|$)"), re.I)

MAX_PAGES   = int(os.environ.get("DKU_MAX_PAGES", "800"))   # 总量上限(安全阀)
MIN_CHARS   = int(os.environ.get("DKU_MIN_CHARS", "120"))   # 去样板后过短的页丢弃(空壳/纯菜单)
CHUNK       = int(os.environ.get("DKU_CHUNK", "1000"))      # 分块字符数
OVERLAP     = int(os.environ.get("DKU_OVERLAP", "120"))     # 块重叠
MAXLEN      = 1500                                          # 嵌入截断(与 index_corpus_v2 一致)
# 样板行判定用**绝对页数**阈值(非比例): 导航/页脚只出现在"无 <main>/<article> 的少数页"上,
# 大量 bio 页走 article 抽取本就无导航, 用比例会被稀释成 0(实测 123 页 40% 阈值→0 样板)。
# 正文句子极少在 ≥6 个不同页逐字重复 → 绝对阈值 6 既能揪出导航又几乎不误删正文。
BOILER_MINPAGES = int(os.environ.get("DKU_BOILER_MINPAGES", "6"))


def get(u):
    r = requests.get(u, timeout=20, headers=UA)
    r.encoding = r.apparent_encoding or "utf-8"
    return r

def locs(xml):
    return re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", xml)


def discover(sub):
    """取一个子域全部页 URL(经子 sitemap + URL 过滤); sitemap 缺失则回退浅层链接跟进。"""
    base = f"https://{sub}.{ROOT_DOMAIN}"
    urls = set()
    try:
        idx = get(base + "/sitemap.xml")
        if idx.status_code != 200 or "<loc>" not in idx.text:
            raise RuntimeError("no sitemap")
        submaps = [s if s.startswith("http") else urljoin(base, s) for s in locs(idx.text)]
        submaps = [s for s in submaps if not SUBMAP_EXCL.search(s)]
        for sm in submaps:
            try:
                for u in locs(get(sm).text):
                    u = u if u.startswith("http") else urljoin(base, u)
                    if ROOT_DOMAIN in u and not URL_EXCL.search(u):
                        urls.add(u.rstrip("/") + "/")
            except Exception as e:
                print(f"    submap ERR {sm}: {e}", flush=True)
    except Exception as e:
        print(f"  [{sub}] sitemap 不可用({e}), 回退主页浅层链接跟进", flush=True)
        try:
            html = get(base + "/").text
            for href in re.findall(r'href=["\']([^"\'#]+)', html):
                u = href if href.startswith("http") else urljoin(base, href)
                if f"{sub}.{ROOT_DOMAIN}" in u and not URL_EXCL.search(u):
                    urls.add(u.rstrip("/") + "/")
        except Exception as e2:
            print(f"  [{sub}] 回退亦失败: {e2}", flush=True)
    return sorted(urls)


def page_lines(u):
    """抓一页 → 正文行列表(<main>/<article> 优先, 否则整页; 按块级标签切行)。失败返回 []。"""
    try:
        r = get(u)
    except Exception as e:
        print(f"    fetch ERR {u}: {e}", flush=True)
        return "", []
    if r.status_code != 200 or "html" not in r.headers.get("Content-Type", "").lower():
        return "", []
    doc = r.text
    ttl = re.search(r"<title[^>]*>([\s\S]*?)</title>", doc, re.I)
    title = re.sub(r"\s+", " ", ttl.group(1)).strip() if ttl else ""
    t = re.sub(r"<script[\s\S]*?</script>", " ", doc)
    t = re.sub(r"<style[\s\S]*?</style>", " ", t)
    m = re.search(r"<main[\s\S]*?</main>", t, re.I) or re.search(r"<article[\s\S]*?</article>", t, re.I)
    body = m.group(0) if m else t
    body = re.sub(r"(?i)</(p|div|li|ul|ol|h[1-6]|section|nav|header|footer|tr|td|article|main)>", "\n", body)
    body = re.sub(r"(?i)<br\s*/?>", "\n", body)
    body = re.sub(r"<[^>]+>", " ", body)
    lines = [re.sub(r"\s+", " ", html.unescape(ln)).strip() for ln in body.split("\n")]
    lines = [ln for ln in lines if len(ln) >= 2]
    return title, lines


def category(u):
    m = re.match(r"https?://([^.]+)\." + re.escape(ROOT_DOMAIN) + r"/([^/]*)", u)
    if not m:
        return "other"
    sub = m.group(1); seg = m.group(2) or "root"
    return f"{sub}/{seg}"


def chunks(text):
    text = text.strip()
    if len(text) <= CHUNK:
        return [text] if text else []
    out = []; i = 0
    while i < len(text):
        out.append(text[i:i + CHUNK])
        i += CHUNK - OVERLAP
    return out


def embed(texts):
    r = requests.post(f"{XINF}/embeddings", headers=HDR,
                      json={"model": EMB, "input": texts}, timeout=120)
    r.raise_for_status()
    return [e["embedding"] for e in r.json()["data"]]


# ============================================================================
# 双语人物卡(leadership 卡片型 / 理事会 名录型): 中英页按位配对, 名字/职务中英对照。
# 通用爬虫分语言零散抓入 → 同一人中英名无对应; 这里两页各抓一次, 按出现顺序 EN[i]↔ZH[i]
# 配对, 每人合成一条同时含中英双名/双职务/双语简介的 chunk → 任一语言/任一名字形式/按职务问
# 都命中同一张卡。均带 count 护栏: EN/ZH 人数不等就放弃该组注入(不污染库)。
# ============================================================================
LEAD_EN = "https://www.dukekunshan.edu.cn/leadership/"
LEAD_ZH = "https://www.dukekunshan.edu.cn/zh-hans/leadership/"
TRUS_EN = "https://www.dukekunshan.edu.cn/about/board-of-trustees/"
TRUS_ZH = "https://www.dukekunshan.edu.cn/zh-hans/about/board-of-trustees/"
_FOOT = ("Linkedin", "Youtube", "Instagram", "Facebook", "Weixin", "Weibo",
         "Quick Links", "快速连接", "快速链接")
_EN_ORG = re.compile(r"\b(University|College|School|Dean|Director|Professor|President|"
    r"Secretary|Mayor|Committee|Office|Associates|Provost|Chancellor|Chair|Government|"
    r"Institute|Center|Centre|Department|Practice|Staff|Faculty|Vice|CPC|Deputy)\b")
_ZH_ORG = re.compile(r"(大学|学院|教授|主任|院长|市长|书记|办公室|中心|商学院|公司|"
    r"部长|秘书|主席|委员会|政府|校长|教务长|Associates)")


def _mainlines(u):
    """整页正文行(复用 page_lines)。失败返回 []。"""
    _, lns = page_lines(u)
    return lns


def _evc(s):
    """把常见职务就地补上英文缩写, 绑定对应关系(利于按缩写提问召回/作答)。
    Executive Vice Chancellor→(EVC); Vice Chancellor for Academic Affairs→(VCAA)。"""
    if not s:
        return s
    if "Executive Vice Chancellor" in s and "EVC" not in s:
        s = s.replace("Executive Vice Chancellor", "Executive Vice Chancellor (EVC)")
    if "Vice Chancellor for Academic Affairs" in s and "VCAA" not in s:
        s = s.replace("Vice Chancellor for Academic Affairs",
                      "Vice Chancellor for Academic Affairs (VCAA)")
    return s


def _name_en(s):
    """英文名: 去学位后缀(逗号后), 保留主名及括号内别名 'Wei (Robin) Wang'。"""
    return re.split(r",\s*", s.strip())[0].strip()


def _name_zh(s):
    """中文名: 去尾部括号(角色)与学位敬称(博士/教授/女士/先生)。"""
    x = re.sub(r"[（(].*?[)）]\s*$", "", s.strip())
    return re.sub(r"(博士|教授|女士|先生)+\s*$", "", x).strip()


def _split_cards(lns, marker, sect):
    """卡片型: 从 section 标题(sect)起, 按 marker 切人物卡; 每卡=行列表(首行姓名)。
    首卡(校长)在首个 marker 前, 起点回溯到 sect 标题。"""
    mks = [i for i, x in enumerate(lns) if x == marker]
    if not mks:
        return []
    m0 = mks[0]
    j = m0 - 1
    while j >= 0 and lns[j] != sect:
        j -= 1
    start = j + 1 if j >= 0 else m0        # sect 标题之后即首卡姓名行
    cards = []
    prev = start - 1
    for mk in mks:
        seg = lns[prev + 1:mk]
        if seg:
            cards.append(seg)
        prev = mk
    return cards


def _parse_card(card, en):
    """卡片 → (name, title, bio)。name=首行; bio=首个'以姓名/Dr.开头或很长'的行起; 之间为 title。"""
    name = _name_en(card[0]) if en else _name_zh(card[0])
    bio_i = None
    for k in range(1, len(card)):
        ln = card[k]
        if en:
            if (re.match(r"(Dr\.|Professor|Prof\.|Ms\.|Mr\.|Mrs\.)\b", ln)
                    or ln.startswith(name) or len(ln) >= 90):
                bio_i = k; break
        else:
            if ln.startswith(name[:2]) or len(ln) >= 40:
                bio_i = k; break
    if bio_i is None:
        bio_i = len(card)
    title = " / ".join(card[1:bio_i]) if bio_i > 1 else ""
    bio = " ".join(card[bio_i:])[:600]
    return name, title, bio


def crawl_leadership_bilingual():
    en = _mainlines(LEAD_EN); zh = _mainlines(LEAD_ZH)
    if not en or not zh:
        print("[leadership] 抓取失败, 跳过双语注入", flush=True); return []
    ec = _split_cards(en, "More", "Leadership")
    zc = _split_cards(zh, "查看更多", "领导风采")
    print(f"[leadership] EN卡 {len(ec)} / ZH卡 {len(zc)}", flush=True)
    if not ec or len(ec) != len(zc):
        print("[leadership] 中英卡片数不等或为空 -> 放弃双语注入(护栏)", flush=True); return []
    rows = []; now = time.strftime("%Y-%m-%d")
    for e, z in zip(ec, zc):
        ne, te, be = _parse_card(e, True)
        nz, tz, bz = _parse_card(z, False)
        te = _evc(te)
        text = (f"{nz}（{ne}），昆山杜克大学{tz}（{te}）。中文简介：{bz} "
                f"English: {ne} is {te} at Duke Kunshan University. {be}")
        rows.append({"payload": {
            "text": text, "title": f"{nz} {ne}", "url": LEAD_ZH,
            "name_zh": nz, "name_en": ne, "title_zh": tz, "title_en": te,
            "category": "leadership/bilingual",
            "content_hash": hashlib.md5(text.encode("utf-8")).hexdigest(),
            "chunk": 0, "fetched_at": now, "source": "dku_people_bi"},
            "embed": text[:MAXLEN]})
    print(f"[leadership] 生成双语人物卡 {len(rows)}", flush=True)
    return rows


def _en_is_name(line):
    core = re.sub(r"\s*[（(].*?[)）]\s*$", "", line).strip()
    if not core or "," in core or "&" in core:
        return False
    if _EN_ORG.search(core):
        return False
    toks = core.split()
    if not (1 <= len(toks) <= 5):
        return False
    return all(t[0].isupper() for t in toks if t)


def _zh_is_name(line):
    core = re.sub(r"[（(].*?[)）]\s*$", "", line).strip()
    if not core or _ZH_ORG.search(core):
        return False
    return bool(re.match(r"^[一-鿿·\.A-Za-z\s]{2,14}$", core)) and \
        bool(re.search(r"[一-鿿]", core))


def _trustee_members(lns, en):
    """名录型: 名单锚点后逐行分「人名行」/「任职行」, 到社媒页脚止。返回成员列表。"""
    if en:
        a = [i for i, x in enumerate(lns) if x == "Members:"]
    else:
        a = [i for i, x in enumerate(lns) if "理事会成员" in x]
    if not a:
        return []
    members = []; cur = None
    for x in lns[a[-1] + 1:]:
        if any(x == f or x.startswith(f) for f in _FOOT):
            break
        is_name = _en_is_name(x) if en else _zh_is_name(x)
        if is_name:
            if cur:
                members.append(cur)
            m = re.search(r"[（(](.*?)[)）]", x)
            role = m.group(1).strip() if m else ""
            nm = _name_en(re.sub(r"\s*[（(].*?[)）]\s*$", "", x)) if en else _name_zh(x)
            cur = {"name": nm, "role": role, "affil": []}
        elif cur:
            cur["affil"].append(x)
    if cur:
        members.append(cur)
    return members


def _intro_before(lns, anchor_idx, minlen):
    out = []; j = anchor_idx - 1
    while j >= 0 and len(lns[j]) >= minlen and len(out) < 4:
        out.insert(0, lns[j]); j -= 1
    return " ".join(out)


# 理事会中英按位配对不可靠(实测中西混合名录里有相邻换位: 余振/Zhen Yu 与 玛丽/Mary Frances Luce
# 在中英页顺序相反)。改用「双语机构锚点」重叠做一对一贪心匹配, 位置差作次序 tie-break —— 锚点全静默
# 时自动退化为按位配对。锚点取中英恒等的机构/职务词(intersection 天然抵消 substring 溢出, 如 校长⊂副校长)。
_TRU_ANCHORS = [
    ("Gorrie", "Gorrie"), ("Fuqua", "富卡"), ("Wuhan", "武汉"),
    ("Duke Kunshan", "昆山杜克"), ("Provost", "教务长"), ("Chancellor", "校长"),
    ("Mayor", "市长"), ("Secretary", "书记"), ("Vice President", "副校长"),
    ("Undergraduate", "本科生"), ("Honors", "弘毅"), ("International Affairs", "国际交流"),
    ("Chemistry", "化学"), ("Faculty Assembly", "教师大会"),
    ("Promotion", "发展促进"), ("Chief of Staff", "办公室主任"),
]


def _anchset(m, en):
    txt = m["role"] + " " + " ".join(m["affil"])
    idx = 0 if en else 1
    return {k for k, pair in enumerate(_TRU_ANCHORS) if pair[idx] in txt}


def _match_by_anchors(em, zm):
    """EN[i]↔ZH[j] 一对一贪心: 主键锚点重叠数, 次键 -|i-j|(位置就近)。返回 [(en,zh),...]。"""
    ez = [_anchset(m, True) for m in em]
    zz = [_anchset(m, False) for m in zm]
    cand = []
    for i in range(len(em)):
        for j in range(len(zm)):
            cand.append((len(ez[i] & zz[j]) * 100 - abs(i - j), i, j))
    cand.sort(reverse=True)
    usedE = set(); usedZ = set(); res = [None] * len(em)
    for _, i, j in cand:
        if i in usedE or j in usedZ:
            continue
        usedE.add(i); usedZ.add(j); res[i] = zm[j]
    return list(zip(em, res))


def crawl_trustees_bilingual():
    en = _mainlines(TRUS_EN); zh = _mainlines(TRUS_ZH)
    if not en or not zh:
        print("[trustees] 抓取失败, 跳过", flush=True); return []
    em = _trustee_members(en, True); zm = _trustee_members(zh, False)
    print(f"[trustees] EN成员 {len(em)} / ZH成员 {len(zm)}", flush=True)
    if not em or len(em) != len(zm):
        print("[trustees] 中英成员数不等或为空 -> 放弃(护栏)", flush=True); return []
    rows = []; now = time.strftime("%Y-%m-%d")
    ea = [i for i, x in enumerate(en) if x == "Members:"]
    za = [i for i, x in enumerate(zh) if "理事会成员" in x]
    intro_en = _intro_before(en, ea[-1], 40) if ea else ""
    intro_zh = _intro_before(zh, za[-1], 30) if za else ""
    if intro_zh or intro_en:
        t = f"昆山杜克大学理事会（Board of Trustees）说明。{intro_zh} English: {intro_en}"
        rows.append({"payload": {
            "text": t, "title": "昆山杜克大学理事会 Board of Trustees", "url": TRUS_ZH,
            "category": "trustees/about",
            "content_hash": hashlib.md5(t.encode("utf-8")).hexdigest(),
            "chunk": 0, "fetched_at": now, "source": "dku_people_bi"},
            "embed": t[:MAXLEN]})
    for e, z in _match_by_anchors(em, zm):
        ae = _evc("; ".join(e["affil"])); az = "；".join(z["affil"])
        re_, rz = e["role"], z["role"]
        rolepart = f"（{rz}{('/' + re_) if re_ else ''}）" if (rz or re_) else ""
        text = (f"{z['name']}（{e['name']}），昆山杜克大学理事会成员{rolepart}。"
                f"任职：{az}（{ae}）")
        rows.append({"payload": {
            "text": text, "title": f"{z['name']} {e['name']}", "url": TRUS_ZH,
            "name_zh": z["name"], "name_en": e["name"], "role_zh": rz, "role_en": re_,
            "affil_zh": az, "affil_en": ae, "category": "trustees/bilingual",
            "content_hash": hashlib.md5(text.encode("utf-8")).hexdigest(),
            "chunk": 0, "fetched_at": now, "source": "dku_people_bi"},
            "embed": text[:MAXLEN]})
    print(f"[trustees] 生成双语成员卡 {len(rows)} (含说明卡)", flush=True)
    return rows


def main():
    # ---- 1) 发现 URL ----
    all_urls = []
    for sub in SUBDOMAINS:
        us = discover(sub)
        print(f"[{sub}] 发现 {len(us)} 页", flush=True)
        all_urls += us
    all_urls = list(dict.fromkeys(all_urls))[:MAX_PAGES]
    print(f"合计待抓 {len(all_urls)} 页 (上限 {MAX_PAGES})", flush=True)

    # ---- 2) 抓取 + 抽行(第一遍) ----
    docs = {}   # url -> (title, lines)
    for k, u in enumerate(all_urls, 1):
        title, lines = page_lines(u)
        if lines:
            docs[u] = (title, lines)
        if k % 50 == 0:
            print(f"  fetched {k}/{len(all_urls)}", flush=True)
    print(f"成功抓取 {len(docs)} 页", flush=True)

    # ---- 3) 按子域做跨页行频去样板 ----
    by_sub = {}
    for u in docs:
        by_sub.setdefault(urlparse(u).hostname, []).append(u)
    boiler = set()
    for host, us in by_sub.items():
        df = Counter()
        for u in us:
            for ln in set(docs[u][1]):
                df[ln] += 1
        n = len(us); thr = min(BOILER_MINPAGES, n)
        b = {ln for ln, c in df.items() if c >= thr}
        boiler |= b
        print(f"  [{host}] 页数 {n} 阈值 {thr} 样板行 {len(b)}", flush=True)

    # ---- 4) 组装条目(去样板 → 正文 → 分块 → payload) ----
    rows = []
    now = time.strftime("%Y-%m-%d")
    kept_pages = 0
    for u, (title, lines) in docs.items():
        content = " ".join(ln for ln in lines if ln not in boiler).strip()
        if len(content) < MIN_CHARS:
            continue
        kept_pages += 1
        chash = hashlib.md5(content.encode("utf-8")).hexdigest()
        cat = category(u)
        for ci, ch in enumerate(chunks(content)):
            rows.append({
                "payload": {
                    "text": ch,
                    "title": title,
                    "url": u,
                    "category": cat,
                    "content_hash": chash,
                    "chunk": ci,
                    "fetched_at": now,
                    "source": "dku_web",
                },
                "embed": ch[:MAXLEN],
            })
    print(f"保留正文页 {kept_pages}, 生成 chunk {len(rows)}", flush=True)
    if not rows:
        print("没有可入库内容, 终止(不动现有集合)"); sys.exit(1)

    # ---- 4b) 注入双语人物卡(leadership 卡片型 / 理事会 名录型), fail-soft ----
    try:
        rows += crawl_leadership_bilingual()
        rows += crawl_trustees_bilingual()
    except Exception as e:
        print("[people] 双语注入异常, 跳过:", e, flush=True)
    print(f"注入双语人物卡后 chunk 总数 {len(rows)}", flush=True)

    cat_dist = Counter(r["payload"]["category"] for r in rows)
    print("category 分布(前 20):")
    for c, n in cat_dist.most_common(20):
        print(f"    {c:40s} {n}")

    # ---- 5) 重建集合 dku 并入库 ----
    requests.delete(f"{QDRANT}/collections/{COLL}")
    r = requests.put(f"{QDRANT}/collections/{COLL}",
                     json={"vectors": {"size": DIM, "distance": "Cosine"}})
    print("create collection:", r.status_code, flush=True)

    B = 16; n = 0; t0 = time.time(); total = len(rows)
    for i in range(0, total, B):
        batch = rows[i:i + B]
        vecs = embed([b["embed"] for b in batch])
        points = [{"id": i + j, "vector": vecs[j], "payload": batch[j]["payload"]}
                  for j in range(len(batch))]
        rr = requests.put(f"{QDRANT}/collections/{COLL}/points", json={"points": points})
        if rr.status_code >= 300:
            print("UPSERT ERR", rr.status_code, rr.text[:300]); sys.exit(1)
        n += len(batch)
        if n % 160 == 0:
            print(f"  indexed {n}/{total} ({time.time()-t0:.0f}s)", flush=True)
    print(f"DONE indexed {n} in {time.time()-t0:.0f}s", flush=True)

    info = requests.get(f"{QDRANT}/collections/{COLL}").json()["result"]
    print("collection points:", info["points_count"], "status:", info["status"])


if __name__ == "__main__":
    main()
