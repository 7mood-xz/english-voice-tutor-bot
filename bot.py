#!/usr/bin/env python3
"""
Mohamed's English voice tutor v5 — standalone Telegram bot.
Flow: voice -> Groq Whisper -> Groq LLM tutor -> Edge TTS -> Telegram.
Adds: error memory, daily vocab, level tracking, daily axes/topics,
session timer + auto report, interview mode, EN/AR TTS voices.
Only dependency: edge-tts. Keys in local .env (never share).
"""
import datetime, json, os, subprocess, sys, tempfile, time
import urllib.request, urllib.error, uuid
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATE_FILE = HERE / "state.json"
LOG_FILE = HERE / "session-log.md"
REPORTS = HERE / "reports"

def load_env():
    env = {}
    p = HERE / ".env"
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1); env[k.strip()] = v.strip().strip('"').strip("'")
    for k in list(env) + ["TELEGRAM_BOT_TOKEN","GROQ_API_KEY","GROQ_MODEL",
            "TTS_VOICE","TTS_VOICE_EN","TTS_VOICE_AR","TTS_ARABIC","TTS_RATE"]:
        if os.environ.get(k): env[k] = os.environ[k]
    return env

ENV = load_env()
BOT_TOKEN = ENV.get("TELEGRAM_BOT_TOKEN",""); GROQ_KEY = ENV.get("GROQ_API_KEY","")
GROQ_MODEL = ENV.get("GROQ_MODEL","openai/gpt-oss-120b")
# Clear voices: Guy (US male, clear) / Hamed (Saudi Arabic male). Alternatives in README.
VOICE_EN = ENV.get("TTS_VOICE_EN") or ENV.get("TTS_VOICE") or "en-US-GuyNeural"
VOICE_AR = ENV.get("TTS_VOICE_AR","ar-SA-HamedNeural")
TTS_ARABIC = ENV.get("TTS_ARABIC","1") == "1"
TTS_RATE = ENV.get("TTS_RATE","-10%")  # slightly slow = clearer for B1
TG = f"https://api.telegram.org/bot{BOT_TOKEN}"
TG_FILE = f"https://api.telegram.org/file/bot{BOT_TOKEN}"

# Daily plan: (core axis, secondary axis, prepared topic) by weekday Mon=0
DAILY = [
 ("Grammar: past tense","Vocabulary: work words","Tell me about your internship: what did you do yesterday there?"),
 ("Fluency: no fillers (like/exactly/amazing)","Grammar: present perfect","Describe your job search this week without filler words."),
 ("Vocabulary: cybersecurity terms","Pronunciation: CCNA, Security+, network","Explain VLANs and ACLs in simple English."),
 ("Grammar: future plans (will / going to)","Fluency: clear closing sentence","Your plan for the next 3 months. End with one clear target sentence."),
 ("Interview skills","Vocabulary: strengths","Interview: Tell me about yourself in 60 seconds."),
 ("Pronunciation: word stress","Grammar: articles a/the","Describe your daily routine and your laptop setup."),
 ("Review: repeated errors","Vocabulary: review week's words","Free talk: your week, using this week's 5x words."),
]
SKILLS = ["grammar","vocabulary","pronunciation","fluency"]

def today_plan():
    return DAILY[datetime.date.today().weekday()]

def level_name(score):
    return "A2" if score<35 else "B1" if score<55 else "B1+" if score<65 else "B2" if score<80 else "B2+/C1"

def default_state():
    return {"owner_chat_id":None,"history":[],"errors":[],"vocab":[],
      "level":{"baseline":"B1","since":"2026-12-24",
               "scores":{s:40 for s in SKILLS},"sessions":0,"total_minutes":0},
      "mode":"normal","session":None,"topic_index":0}

def load_state():
    s = default_state()
    if STATE_FILE.exists():
        try:
            old = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            s.update(old)
            # migrate v4 errors (list of strings)
            s["errors"] = [e if isinstance(e,dict) else
                {"date":"","said":"","corrected":e,"category":"grammar"} for e in s.get("errors",[])]
            for k,v in default_state()["level"].items(): s["level"].setdefault(k,v)
        except Exception: pass
    return s

def save_state(s): STATE_FILE.write_text(json.dumps(s,ensure_ascii=False,indent=2),encoding="utf-8")

def repeated_errors(s, n=5):
    c = Counter(e.get("category","grammar") for e in s["errors"])
    recent = [e["corrected"] for e in s["errors"][-5:] if e.get("corrected")]
    return c.most_common(n), recent

def system_prompt(s):
    core, secondary, topic = today_plan()
    cats, recent = repeated_errors(s)
    scores = s["level"]["scores"]; avg = sum(scores.values())/len(scores)
    mode = ("INTERVIEW MODE: act as a Saudi IT hiring manager. Ask one interview "
            "question at a time, then correct his answer briefly." if s["mode"]=="interview"
            else "Normal tutor mode.")
    return f"""You are Mohamed's English teacher. Sudanese, lives in Riyadh, level {level_name(avg)} (baseline B1, target B2+/C1).
Cybersecurity graduate (Security+, CCNA, ISO 27001) job-seeking in Saudi Arabia. {mode}
Today core axis: {core}. Secondary axis: {secondary}. Prepared topic: {topic}
His repeated error categories: {cats or 'none yet'}. Recent corrections: {recent}
Focus corrections on the repeated categories and today's axes first.
Rules: direct, no flattery; max 2 corrections; spoken reply 2-4 short sentences ending with one question.
If his message is a QUESTION about English (Arabic/meaning/pronunciation), explain simply in correction_ar,
give pronunciation in syllables if asked, example in corrected_sentence, do not count as error (category "question").
Give ONE useful new word per reply, ideally from his error/topic, with Arabic meaning + example.
Score this turn 0-100 per skill honestly (B1 ~40, B2 ~65).
Reply ONLY valid JSON:
{{"spoken_reply":"<English, ends with question>","corrected_sentence":"<or empty>",
"correction_ar":"<short Arabic reason or empty>","error_category":"tense|articles|word_order|vocabulary|pronunciation|fillers|grammar|question|none",
"new_word":{{"word":"","meaning_ar":"","example":""}},
"scores":{{"grammar":0,"vocabulary":0,"pronunciation":0,"fluency":0}}}}"""

# ---------- http / telegram ----------
def http_json(url,payload,headers=None,timeout=60):
    req=urllib.request.Request(url,data=json.dumps(payload).encode(),method="POST")
    req.add_header("Content-Type","application/json"); req.add_header("User-Agent","Mozilla/5.0")
    for k,v in (headers or {}).items(): req.add_header(k,v)
    with urllib.request.urlopen(req,timeout=timeout) as r: return json.loads(r.read().decode())

def http_multipart(url,fields,file_field,filename,data,headers=None,timeout=90):
    b=uuid.uuid4().hex; body=b""
    for n,v in fields.items():
        body+=(f"--{b}\r\nContent-Disposition: form-data; name=\"{n}\"\r\n\r\n{v}\r\n").encode()
    body+=(f"--{b}\r\nContent-Disposition: form-data; name=\"{file_field}\"; filename=\"{filename}\"\r\nContent-Type: application/octet-stream\r\n\r\n").encode()+data+f"\r\n--{b}--\r\n".encode()
    req=urllib.request.Request(url,data=body,method="POST")
    req.add_header("Content-Type",f"multipart/form-data; boundary={b}"); req.add_header("User-Agent","Mozilla/5.0")
    for k,v in (headers or {}).items(): req.add_header(k,v)
    with urllib.request.urlopen(req,timeout=timeout) as r: return json.loads(r.read().decode())

def send_text(cid,text): http_json(f"{TG}/sendMessage",{"chat_id":cid,"text":text[:4000]})
def send_voice(cid,mp3): http_multipart(f"{TG}/sendVoice",{"chat_id":str(cid)},"voice","reply.mp3",mp3.read_bytes())
def send_doc(cid,path): http_multipart(f"{TG}/sendDocument",{"chat_id":str(cid)},"document",path.name,path.read_bytes())
def download_voice(fid):
    fp=http_json(f"{TG}/getFile",{"file_id":fid})["result"]["file_path"]
    with urllib.request.urlopen(f"{TG_FILE}/{fp}",timeout=60) as r: return r.read()

def transcribe(audio):
    r=http_multipart("https://api.groq.com/openai/v1/audio/transcriptions",
        {"model":"whisper-large-v3-turbo","language":"en"},"file","voice.ogg",audio,
        headers={"Authorization":f"Bearer {GROQ_KEY}"})
    return r.get("text","").strip()

def tutor_reply(s,user_text):
    msgs=[{"role":"system","content":system_prompt(s)}]+s["history"][-10:]+[{"role":"user","content":user_text}]
    r=http_json("https://api.groq.com/openai/v1/chat/completions",
        {"model":GROQ_MODEL,"messages":msgs,"temperature":0.6,"response_format":{"type":"json_object"}},
        headers={"Authorization":f"Bearer {GROQ_KEY}"})
    raw=r["choices"][0]["message"]["content"]
    try:
        d=json.loads(raw)
        return {"spoken_reply":str(d.get("spoken_reply","")).strip(),
          "corrected_sentence":str(d.get("corrected_sentence","")).strip(),
          "correction_ar":str(d.get("correction_ar","")).strip(),
          "error_category":str(d.get("error_category","none")).strip(),
          "new_word":d.get("new_word") or {},"scores":d.get("scores") or {}}
    except Exception:
        return {"spoken_reply":raw.strip(),"corrected_sentence":"","correction_ar":"",
                "error_category":"none","new_word":{},"scores":{}}

def tts(text,voice):
    out=Path(tempfile.gettempdir())/f"tutor-{uuid.uuid4().hex}.mp3"
    try:
        subprocess.run([sys.executable,"-m","edge_tts","--voice",voice,"--rate",TTS_RATE,
            "--text",text,"--write-media",str(out)],check=True,capture_output=True,timeout=60)
        return out if out.exists() and out.stat().st_size>0 else None
    except Exception as e: print(f"[tts failed] {e}"); return None

# ---------- session / report ----------
def ensure_session(s):
    if not s.get("session"):
        s["session"]={"started_at":datetime.datetime.now().isoformat(timespec="seconds"),
                      "turns":0,"errors":0,"words":[],"mode":s["mode"]}
    return s["session"]

def fmt_duration(sec):
    m,s_ = divmod(int(sec),60); return f"{m} دقيقة {s_} ثانية" if m else f"{s_} ثانية"

def session_seconds(s):
    if not s.get("session"): return 0
    start=datetime.datetime.fromisoformat(s["session"]["started_at"])
    return (datetime.datetime.now()-start).total_seconds()

def level_text(s):
    sc=s["level"]["scores"]; avg=sum(sc.values())/len(sc)
    cats,_=repeated_errors(s)
    return (f"مستواك الحالي: {level_name(avg)} (البداية B1 في {s['level']['since']})\n"
      + "\n".join(f"- {k}: {v:.0f}/100" for k,v in sc.items())
      + f"\nجلسات: {s['level']['sessions']} | مجموع الدقائق: {s['level']['total_minutes']}"
      + f"\nأكثر أخطاء متكررة: {cats or 'لسه'}")

def write_report(s,ended=False):
    REPORTS.mkdir(exist_ok=True)
    core,secondary,topic=today_plan(); sess=s.get("session") or {}
    dur=fmt_duration(session_seconds(s)) if sess else "-"
    cats,_=repeated_errors(s)
    today=str(datetime.date.today())
    words=[v for v in s["vocab"] if v.get("added")==today]
    text=(f"# تقرير جلسة إنجليزي — {datetime.datetime.now():%Y-%m-%d %H:%M}\n\n"
      f"- المدة: {dur}\n- الوضع: {sess.get('mode',s['mode'])}\n- ردود: {sess.get('turns',0)} | تصحيحات: {sess.get('errors',0)}\n"
      f"- محور أساسي: {core}\n- محور جانبي: {secondary}\n- موضوع اليوم: {topic}\n\n"
      f"## المستوى\n{level_text(s)}\n\n## كلمات اليوم ({len(words)}/5)\n"
      + ("\n".join(f"- {v['word']} = {v['meaning_ar']} — {v['example']}" for v in words) or "- لا شيء بعد")
      + f"\n\n## أخطاء متكررة\n{cats}\n\n## آخر التصحيحات\n"
      + "\n".join(f"- {e.get('said','')} ← {e.get('corrected','')} ({e.get('category','')})" for e in s["errors"][-10:])+"\n")
    path=REPORTS/f"session-{datetime.datetime.now():%Y%m%d-%H%M}.md"
    path.write_text(text,encoding="utf-8")
    with open(LOG_FILE,"a",encoding="utf-8") as f: f.write("\n"+text)
    return path,dur

HELP=("الأوامر:\n/today خطة اليوم والمحاور\n/words كلمات اليوم الخمسة\n/review مراجعة كلمات قديمة\n"
 "/interview وضع مقابلة شغل\n/normal وضع عادي\n/level مستواك\n/errors أخطاءك المتكررة\n"
 "/end إنهاء الجلسة + تقرير ومدة\n/report آخر تقرير\n/reset محادثة جديدة\n"
 "ارسل فويس بالإنجليزي ونتكلم. اسأل بالعربي عن معنى/نطق أي كلمة.")

def handle(s,msg):
    cid=msg["chat"]["id"]
    if s["owner_chat_id"] is None:
        s["owner_chat_id"]=cid; save_state(s)
        core,secondary,topic=today_plan()
        send_text(cid,f"أهلاً محمد، أنا أستاذك v5.\nمحور اليوم: {core}\nالجانبي: {secondary}\nالموضوع: {topic}\n\n{HELP}")
        return
    if cid!=s["owner_chat_id"]: return
    text=(msg.get("text") or "").strip()
    if text in ("/start","/help"): send_text(cid,HELP); return
    if text=="/today":
        core,secondary,topic=today_plan(); ensure_session(s); save_state(s)
        send_text(cid,f"🎯 أساسي: {core}\n🔹 جانبي: {secondary}\n🗣 موضوع جاهز: {topic}\n⏱ الجلسة بدأت، /end للإنهاء والتقرير."); return
    if text=="/level": send_text(cid,level_text(s)); return
    if text=="/errors":
        cats,_=repeated_errors(s,10)
        send_text(cid,"أخطاءك المتكررة:\n"+("\n".join(f"- {c}: {n} مرة" for c,n in cats) or "لسه ما في.")); return
    if text=="/words":
        today=str(datetime.date.today()); w=[v for v in s["vocab"] if v.get("added")==today]
        send_text(cid,f"كلمات اليوم {len(w)}/5:\n"+("\n".join(f"- {v['word']} = {v['meaning_ar']}\n  {v['example']}" for v in w)
            or "لسه، اتكلم معاي وكل رد فيه كلمة جديدة.")+"\n\nاستعمل كلمة منها في فويس هسي."); return
    if text=="/review":
        due=[v for v in s["vocab"] if v.get("next_review","")<=str(datetime.date.today())][:5]
        send_text(cid,"راجع ديل واستعمل كل واحدة في جملة فويس:\n"+("\n".join(f"- {v['word']} = {v['meaning_ar']}" for v in due) or "ما في كلمات مستحقة اليوم.")); return
    if text in ("/interview","/normal"):
        s["mode"]="interview" if text=="/interview" else "normal"
        if s.get("session"): s["session"]["mode"]=s["mode"]
        save_state(s)
        send_text(cid,"🎤 وضع مقابلة: أنا مدير توظيف IT. ارسل فويس: Tell me about yourself." if s["mode"]=="interview" else "رجعنا للوضع العادي. ارسل فويس."); return
    if text=="/reset": s["history"]=[]; save_state(s); send_text(cid,"محادثة جديدة. ارسل فويس."); return
    if text=="/report":
        path,dur=write_report(s); send_doc(cid,path); return
    if text=="/end":
        if not s.get("session"): send_text(cid,"ما في جلسة شغالة. /today للبدء."); return
        path,dur=write_report(s,ended=True)
        mins=round(session_seconds(s)/60)
        s["level"]["sessions"]+=1; s["level"]["total_minutes"]+=mins; s["session"]=None; save_state(s)
        send_text(cid,f"✅ خلصت الجلسة في {dur}.\n{level_text(s)}\nالتقرير جاييك ملف، ابعتو لjeffara.")
        send_doc(cid,path); return
    if text.startswith("/"): send_text(cid,HELP); return

    if "voice" in msg:
        user_text=transcribe(download_voice(msg["voice"]["file_id"]))
        if not user_text: send_text(cid,"ما سمعتك كويس، ارسل الفويس تاني."); return
    elif text: user_text=text
    else: send_text(cid,"ارسل فويس نوت بالإنجليزي."); return

    sess=ensure_session(s)
    reply=tutor_reply(s,user_text)
    spoken=reply["spoken_reply"] or "Good. Tell me more about your day."
    sess["turns"]+=1
    s["history"]=(s["history"]+[{"role":"user","content":user_text},
                                {"role":"assistant","content":spoken}])[-20:]
    if reply["corrected_sentence"] and reply["error_category"] not in ("question","none"):
        s["errors"].append({"date":str(datetime.date.today()),"said":user_text,
            "corrected":reply["corrected_sentence"],"category":reply["error_category"]})
        s["errors"]=s["errors"][-200:]; sess["errors"]+=1
    nw=reply["new_word"]
    if isinstance(nw,dict) and nw.get("word"):
        today=str(datetime.date.today())
        if not any(v["word"].lower()==str(nw["word"]).lower() for v in s["vocab"]):
            if sum(1 for v in s["vocab"] if v.get("added")==today)<5:
                s["vocab"].append({"word":str(nw["word"]),"meaning_ar":str(nw.get("meaning_ar","")),
                  "example":str(nw.get("example","")),"added":today,"reviews":0,
                  "next_review":str(datetime.date.today()+datetime.timedelta(days=1))})
                sess["words"].append(str(nw["word"]))
    for k in SKILLS:  # EMA so one turn cannot swing level
        try:
            v=float(reply["scores"].get(k))
            if 0<=v<=100: s["level"]["scores"][k]=round(0.85*s["level"]["scores"][k]+0.15*v,1)
        except (TypeError,ValueError): pass
    save_state(s)

    mp3=tts(spoken,VOICE_EN)
    if mp3: send_voice(cid,mp3); mp3.unlink(missing_ok=True)
    if TTS_ARABIC and reply["correction_ar"]:
        mp3=tts(reply["correction_ar"],VOICE_AR)
        if mp3: send_voice(cid,mp3); mp3.unlink(missing_ok=True)

    lines=[f"🗣 إنت قلت:\n{user_text}"]
    if reply["corrected_sentence"]: lines.append(f"✅ الصح:\n{reply['corrected_sentence']}")
    if reply["correction_ar"]: lines.append(f"💡 السبب:\n{reply['correction_ar']}")
    if isinstance(nw,dict) and nw.get("word"):
        lines.append(f"📚 كلمة جديدة: {nw['word']} = {nw.get('meaning_ar','')}\n{nw.get('example','')}")
    lines.append(f"💬 ردي:\n{spoken}")
    lines.append(f"⏱ زمن الجلسة لحدي هسي: {fmt_duration(session_seconds(s))}")
    send_text(cid,"\n\n".join(lines))

def main():
    if not BOT_TOKEN or not GROQ_KEY:
        print("ناقص مفاتيح: املأ TELEGRAM_BOT_TOKEN و GROQ_API_KEY في .env"); sys.exit(1)
    s=load_state(); print(f"Voice tutor v5 running. EN={VOICE_EN} AR={VOICE_AR} model={GROQ_MODEL}")
    offset=None
    while True:
        try:
            payload={"timeout":30}
            if offset is not None: payload["offset"]=offset
            for u in http_json(f"{TG}/getUpdates",payload,timeout=40).get("result",[]):
                offset=u["update_id"]+1; msg=u.get("message")
                if msg:
                    try: handle(s,msg)
                    except Exception as e:
                        print(f"[handle failed] {e}")
                        try: send_text(msg["chat"]["id"],"حصلت مشكلة مؤقتة، جرّب تاني.")
                        except Exception: pass
        except KeyboardInterrupt: print("Stopped."); return
        except Exception as e: print(f"[poll failed] {e}"); time.sleep(5)

if __name__=="__main__": main()
