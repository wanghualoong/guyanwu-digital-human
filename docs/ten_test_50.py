# -*- coding: utf-8 -*-
import requests, time, threading, json, re, collections
import websocket  # websocket-client

GW  = "http://127.0.0.1:9890"
GSV = "http://127.0.0.1:9884/tts"
ASRURL = "http://127.0.0.1:9882/v1/audio/transcriptions"
WS  = "ws://127.0.0.1:9890/ue_ws"
REF = "/opt/guyanwu/voice_test/guyanwu_ref_20260728.wav"
RTX = "余自少读书有所得辄记之其有不合时复改定或古人先我而有者"

# ---------------- WS 监听(假 UE): 抓网关推来的所有帧 ----------------
frames = []            # (t, type, text_snippet)
frames_lock = threading.Lock()
def on_msg(ws, m):
    try: d = json.loads(m)
    except: d = {"type":"?","raw":m[:40]}
    with frames_lock:
        frames.append((time.monotonic(), d.get("type","?"), (d.get("text") or "")[:20]))
def ws_thread():
    while True:
        try:
            wsapp = websocket.WebSocketApp(WS, on_message=on_msg)
            wsapp.run_forever(ping_interval=20, ping_timeout=10)
        except Exception:
            pass
        time.sleep(2)
threading.Thread(target=ws_thread, daemon=True).start()
time.sleep(2.0)  # 等 WS 连上

def synth(t):
    r = requests.post(GSV, json={"text":t,"text_lang":"zh","ref_audio_path":REF,"prompt_text":RTX,
        "prompt_lang":"zh","media_type":"wav","streaming_mode":False,"speed_factor":1.2}, timeout=120)
    r.raise_for_status(); return r.content
def norm(s): return re.sub(r"[^一-鿿]", "", s or "")
def cer_ok(sent, got):  # 简单字级完全一致
    return norm(sent) == norm(got)

# ---------------- 50 条不同长短用例 ----------------
WAIT = ["闭嘴","别说了","等一下","停","先别说","你安静点","打住","别念了我想想"]
UNFIN= ["我想问一下","请问您对","就是那个经世致用","我听说您写过","您觉得天下兴亡这个","我有个问题就是关于","那个您能不能给我"]
FIN_S= ["你好","你是谁","您贵姓","何为学问","讲讲日知录","您多大了","在吗","顾炎武","你会啥","早上好"]
FIN_M= ["什么是经世致用","您对读书有什么看法","天下兴亡匹夫有责什么意思","您为什么反对空谈心性","您是哪个朝代的人",
        "能给年轻人一些建议吗","您最得意的著作是什么","如何理解行己有耻","您怎么看待做学问","您对当今教育怎么看",
        "您和黄宗羲什么关系","博学于文是什么意思","您为何主张经世致用"]
FIN_L= ["先生您好我一直仰慕您的学问请问经世致用到底是什么意思",
        "您生活在明末清初动荡年代经历国破家亡这段经历对您思想有何影响",
        "现在很多年轻人读书只为考试和文凭您怎么看待这种为功名而读书的现象",
        "您提出的天下兴亡匹夫有责这句话在今天对普通人还有什么现实意义",
        "我最近在读日知录感觉内容非常庞杂请问您编写这本书想达到什么目的",
        "如果让您给现在的大学生讲一堂课您最想告诉他们的道理是什么呢",
        "您一生游历天下遍访名山大川这种行万里路的方式对治学有什么帮助",
        "很多人说您是清代朴学的开山鼻祖您自己认同这个评价吗为什么",
        "在您看来一个真正的读书人应该具备哪些品格才算得上是君子呢",
        "您年轻时也参加过科举后来为什么放弃了仕途转而专心做学问",
        "面对国家危难时您认为普通百姓能够做些什么力所能及的事情",
        "请用最简单的话给完全不懂国学的现代人解释什么叫做行己有耻"]

cases = ([(t,"wait","W") for t in WAIT] + [(t,"unfinished","U") for t in UNFIN] +
         [(t,"finished","S") for t in FIN_S] + [(t,"finished","M") for t in FIN_M] +
         [(t,"finished","L") for t in FIN_L])
print(f"用例总数 = {len(cases)}  (wait{len(WAIT)}/unfin{len(UNFIN)}/短{len(FIN_S)}/中{len(FIN_M)}/长{len(FIN_L)})", flush=True)

requests.post(GW+"/reset", timeout=10)  # 清记忆, 干净起测

stat = collections.Counter()
asr_ok = 0; ans_ok = 0; lat = []
barge_fired = 0
detail = []
t_start = time.monotonic()

for i,(text,exp,ln) in enumerate(cases, 1):
    # 每 10 条穿插一次"声学级 barge-in"(麦克风端 /interrupt), 验证打断帧能到 UE
    if i % 10 == 1 and i>1:
        with frames_lock: before = len(frames)
        requests.post(GW+"/interrupt", timeout=10); barge_fired += 1
        time.sleep(0.4)
        with frames_lock: got = [f for f in frames[before:] if f[1]=="interrupt"]
        print(f"  [barge-in] POST /interrupt -> UE 收到 interrupt 帧: {len(got)}", flush=True)
    try:
        wav = synth(text)
        t0 = time.monotonic()
        r = requests.post(GW+"/voice_in", files={"file":("u.wav",wav,"audio/wav")}, timeout=180).json()
        dt = time.monotonic()-t0
        lat.append(dt)
        q = r.get("question",""); a = r.get("answer","") or ""; note = r.get("note","") or "finished"
        st = "wait" if note=="wait" else ("unfinished" if note=="unfinished" else "finished")
        stat[(exp,st)] += 1
        aok = cer_ok(text,q); asr_ok += aok
        # 期望有回答的(finished/unfinished-bufferoff) 是否真出了回答
        want_ans = (exp != "wait")
        aa = bool(a) if want_ans else (not a)
        ans_ok += aa
        mark = "✓" if (st==exp or (exp=="unfinished")) else "·"  # unfin 误判无害, 不算错
        detail.append(f"{i:2} [{ln}] exp={exp:<10} got={st:<10} ASR={'○' if aok else '×'} ans={len(a):3} {dt:4.1f}s | 送:{text[:14]} | 收:{q[:14]}")
    except Exception as e:
        detail.append(f"{i:2} [{ln}] exp={exp:<10} ERROR {str(e)[:60]}")
    if i % 10 == 0:
        print(f"  ...{i}/{len(cases)} done ({time.monotonic()-t_start:.0f}s)", flush=True)

print("\n================ 明细 ================", flush=True)
for d in detail: print(d, flush=True)

print("\n================ 汇总 ================", flush=True)
tot = len(cases)
print(f"总用时 {time.monotonic()-t_start:.0f}s, 平均 /voice_in 时延 {sum(lat)/len(lat):.1f}s (min{min(lat):.1f}/max{max(lat):.1f})")
print(f"ASR 完全一致: {asr_ok}/{tot} = {asr_ok/tot*100:.0f}%")
print(f"回答符合预期(该答的答了/该停的停了): {ans_ok}/{tot} = {ans_ok/tot*100:.0f}%")
print("\nTEN 混淆(期望 -> 实际):")
for exp in ["wait","unfinished","finished"]:
    row = {k[1]:v for k,v in stat.items() if k[0]==exp}
    print(f"  {exp:<10} -> " + ", ".join(f"{k}:{v}" for k,v in sorted(row.items())))
# 安全性关键指标
false_wait = sum(v for k,v in stat.items() if k[0]!="wait" and k[1]=="wait")
miss_wait  = sum(v for k,v in stat.items() if k[0]=="wait" and k[1]!="wait")
print(f"\n★ 安全: 正常句被误判 wait(会吞回答) = {false_wait}  | 真 wait 被漏(该停没停) = {miss_wait}")

print("\n================ WS 帧统计(网关->UE) ================")
tc = collections.Counter(f[1] for f in frames)
print(f"  共收到 {sum(tc.values())} 帧: " + ", ".join(f"{k}:{v}" for k,v in tc.items()))
print(f"  声学 barge-in 次数 POST /interrupt = {barge_fired}")
print("DONE", flush=True)
