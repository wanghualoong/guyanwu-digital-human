# -*- coding: utf-8 -*-
"""Layer2 确定性音素纠错(dcorrect_asr)综合测试: 正例(该纠) + 负例(绝不能过纠)。
在容器内跑: docker run --rm -v $PWD/test_dcorrect.py:/app/test_dcorrect.py \
  --entrypoint python3 guyanwu-gateway:latest /app/test_dcorrect.py"""
import sys
import app  # 触发模块级加载(不联网)

dc = app.dcorrect_asr
print("PINYIN_OK=%s METAPHONE_OK=%s DCORRECT_ENABLE=%s" %
      (getattr(app, "_PINYIN_OK", "?"), getattr(app, "_METAPHONE_OK", "?"), app.DCORRECT_ENABLE))

fails = []

def chk(kind, text, cond, got):
    ok = bool(cond)
    tag = "PASS" if ok else "FAIL"
    print("[%s] %-6s %r -> %r" % (tag, kind, text, got))
    if not ok:
        fails.append((kind, text, got))

# ---------------- 正例: 应当纠正 ----------------
# 中文 distinctive 专名(整词拼音精确相同)
chk("pos", "困山读客大学在哪里", "昆山杜克大学" in dc("困山读客大学在哪里"), dc("困山读客大学在哪里"))
chk("pos", "顾言武的日知录", "顾炎武" in dc("顾言武的日知录"), dc("顾言武的日知录"))
chk("pos", "黄宗西的思想", "黄宗羲" in dc("黄宗西的思想"), dc("黄宗西的思想"))
chk("pos", "麦飞文是谁", "麦非文" in dc("麦飞文是谁"), dc("麦飞文是谁"))
# 英文缩略词(需上下文门控) vcai -> VCAA
chk("pos", "昆山杜克大学的vcai是谁", "VCAA" in dc("昆山杜克大学的vcai是谁"), dc("昆山杜克大学的vcai是谁"))
chk("pos", "DKU的vcai是谁", "VCAA" in dc("DKU的vcai是谁"), dc("DKU的vcai是谁"))
chk("pos", "who is the vcai at duke kunshan",
    "VCAA" in dc("who is the vcai at duke kunshan"), dc("who is the vcai at duke kunshan"))
# 英文专名(Double Metaphone)
chk("pos", "welcome to kunshine university",
    "Kunshan" in dc("welcome to kunshine university"), dc("welcome to kunshine university"))

# ---------------- 负例: 绝不能改动 ----------------
NEG = [
    "昆山杜克大学的VCAA是谁",   # 已正确
    "杜克大学在哪里",           # 已正确
    "经世致用是什么意思",       # 已正确成语
    "顾炎武是谁",               # 已正确
    "鲁迅是谁",                 # 前话题人名, 不在闭集
    "岳飞的故事",               # 不在闭集
    "张飞是谁",                 # 不在闭集
    "你母亲是怎么过世的",       # 普通词, 历史过纠案例
    "我想学飞行",               # 含"学飞"(xue fei)=学费拼音, 但已移除2字词, 不得改
    "他在学飞机维修",           # 同上
    "who is eve at the university",  # eve 在 deny 且有大学上下文
    "北京大学的eva怎么样",       # eva 在 deny + 大学上下文
    "the machine is broken",    # 普通英文词
    "eva是我的朋友",            # 无上下文门控
    "现在几点了",               # 时间问题, 无关
    "what time is it in new york",
]
for t in NEG:
    chk("neg", t, dc(t) == t, dc(t))

print("\n==== dcorrect: %d FAIL ====" % len(fails))
for f in fails:
    print("  FAIL", f)
sys.exit(1 if fails else 0)
