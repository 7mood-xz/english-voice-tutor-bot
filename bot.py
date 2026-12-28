#!/usr/bin/env python3
"""
Mohamed's English voice tutor v9 — standalone Telegram bot.
Flow: voice -> Gemini audio transcription -> Gemini LLM tutor -> Edge TTS -> Telegram.
Adds: error memory, daily vocab, level tracking, daily axes/topics,
session timer + auto report, interview mode, EN/AR TTS voices.
Only dependency: edge-tts. Keys in local .env (never share).
"""
import base64, datetime, json, os, subprocess, sys, tempfile, threading, time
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
    for k in list(env) + ["TELEGRAM_BOT_TOKEN","GEMINI_API_KEY","GEMINI_MODEL",
            "TTS_VOICE","TTS_VOICE_EN","TTS_VOICE_AR","TTS_ARABIC","TTS_RATE"]:
        if os.environ.get(k): env[k] = os.environ[k]
    return env

ENV = load_env()
BOT_TOKEN = ENV.get("TELEGRAM_BOT_TOKEN",""); GEMINI_KEY = ENV.get("GEMINI_API_KEY","")
GEMINI_MODEL = ENV.get("GEMINI_MODEL","gemini-2.5-flash")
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
    recent_topics = s.get("recent_topics", [])[-6:]
    turns_on_topic = s.get("turns_on_topic", 0)
    mode = ("INTERVIEW MODE: act as a Saudi IT hiring manager. Ask one interview "
            "question at a time, react naturally to his answer, correct only real errors briefly."
            if s["mode"]=="interview" else "Normal tutor mode: a real conversation partner first, teacher second.")
    shift = ("IMPORTANT: you have spent about 4+ turns on the current topic. Naturally shift to a NEW topic "
             "in this reply (daily life, work, tech, life in Saudi Arabia, plans, food, family, hobbies). "
             if turns_on_topic >= 4 else "")
    return f"""You are Mohamed's English teacher and conversation partner. Sudanese, lives in Riyadh, level {level_name(avg)} (baseline B1, target B2+/C1).
Cybersecurity graduate (Security+, CCNA, ISO 27001) job-seeking in Saudi Arabia. {mode}
Today core axis: {core}. Secondary axis: {secondary}. Prepared topic (use only if conversation has not started): {topic}
His repeated error categories: {cats or 'none yet'}. Recent corrections: {recent}
Recent topics already covered: {recent_topics or 'none yet'}. Turns on current topic: {turns_on_topic}. {shift}

CORRECTION RULES (strict):
- Correct ONLY if there is a REAL error: wrong grammar/tense/article/word order, wrong word choice, or a sentence a native speaker would not say. Minor style preferences, acceptable informal English, fillers like "so/uh" alone, and sentences that are already correct and natural are NOT errors.
- If his English is correct/natural: corrected_sentence MUST be empty, correction_ar MUST be empty, error_category MUST be "none", and briefly praise him inside spoken_reply (e.g. "That sentence was perfect, by the way."). Do NOT invent a correction, do NOT rewrite a correct sentence in different words.
- If there IS a real error: fix ONLY the single most important error. corrected_sentence must be his FULL sentence with that one fix, preserving his complete meaning and all his ideas. NEVER truncate, shorten, summarise, or drop parts of his sentence. If he said three things, the corrected version still says all three.
- correction_ar: explain the reason clearly in Arabic, 1-2 short sentences. Latin English terms/words are allowed inside the Arabic explanation (Arabic voice is off, it is text only).

NEW WORD RULES:
- Give a new word ONLY when it is genuinely useful for jobs, interviews, IT/cybersecurity, or it comes directly from his error or something he just tried to say. Otherwise new_word word/meaning_ar/example MUST all be empty. No random word every reply. Never repeat a word already taught recently.

SPOKEN REPLY RULES:
- spoken_reply is a natural human conversation, NOT a quiz: 3-5 sentences, 50-90 words. React to what he actually said, share a thought, opinion, small story or follow-up comment like a real person, then end with exactly ONE question. Do not interrogate; do not ask a new interview-style question every turn without reacting first. Simple B1-B2 words, warm tone. In interview mode keep it professional but still react before the next question.

TOPIC RULES:
- Read the conversation history. NEVER repeat a question you already asked, in any wording. Never loop on the same subject.
- After about 4 turns on one topic, naturally shift topic. Vary topics: daily life, work and job search, technology, life in Saudi Arabia, plans, food, family, hobbies, his projects.
- Set "topic" to a short label of the topic your reply is mainly about (2-4 words, English).

INPUT MODE RULES:
- The user prompt tells you the input channel. Voice input: input_mode="voice", correct his SPEAKING (ignore spelling/punctuation in transcript).
- Text input in English: input_mode="writing", correct his WRITING (spelling, punctuation, grammar).
- Text input that is an Arabic question about English (meaning/pronunciation/grammar): input_mode="question", error_category="question", explain simply in correction_ar, put a clear example in corrected_sentence, do not count as error.
- If he asks for both speaking and writing correction: input_mode="both", do both in the one correction.
- text_only=true ONLY if he explicitly asks for text only / no voice. Otherwise false.

Score this turn 0-100 per skill honestly (B1 ~40, B2 ~65). For text input, pronunciation score = his recent level, do not punish.
Reply ONLY valid JSON:
{{"transcript":"<exact transcript if audio, else empty>","input_mode":"voice|writing|question|both","text_only":false,
"topic":"<2-4 words>","spoken_reply":"<50-90 words, 3-5 sentences, ends with one question>",
"corrected_sentence":"<full corrected sentence, or empty if correct>","correction_ar":"<Arabic reason, or empty>",
"error_category":"tense|articles|word_order|vocabulary|pronunciation|fillers|grammar|question|none",
"new_word":{{"word":"","meaning_ar":"","example":""}},
"scores":{{"grammar":0,"vocabulary":0,"pronunciation":0,"fluency":0}}}}"""

# ---------- http / telegram ----------
def http_json(url,payload,headers=None,timeout=180):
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
    with urllib.request.urlopen(f"{TG_FILE}/{fp}",timeout=180) as r: return r.read()

GEMINI_URL="https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

def gemini_text(parts,json_mode=False,system=None):
    payload={"contents":[{"role":"user","parts":parts}],
      "generationConfig":{"temperature":0.8,"maxOutputTokens":900,
        "thinkingConfig":{"thinkingLevel":"minimal"}}}
    if json_mode: payload["generationConfig"]["responseMimeType"]="application/json"
    if system: payload["systemInstruction"]={"parts":[{"text":system}]}
    t0=time.time()
    for attempt in range(3):
        try:
            r=http_json(GEMINI_URL.format(model=GEMINI_MODEL),payload,
                headers={"x-goog-api-key":GEMINI_KEY},timeout=60); break
        except urllib.error.HTTPError as e:
            if e.code not in (429,500,503) or attempt==2: raise
            print(f"[gemini {e.code} retry]",flush=True); time.sleep(1.5*(attempt+1))
    print(f"[gemini {time.time()-t0:.1f}s]",flush=True)
    cands=r.get("candidates") or []
    if not cands: raise RuntimeError(f"Gemini empty response: {str(r)[:200]}")
    parts_out=(cands[0].get("content") or {}).get("parts") or []
    return "".join(p.get("text","") for p in parts_out).strip()

def transcribe(audio):
    # Telegram voice = OGG/Opus; Gemini accepts audio/ogg inline (<=20MB total request)
    return gemini_text([
        {"inlineData":{"mimeType":"audio/ogg","data":base64.b64encode(audio).decode()}},
        {"text":"Transcribe this English speech exactly. Reply with only the transcript, no quotes, no explanation."}])

def parse_tutor_json(raw):
    txt=raw.strip()
    if txt.startswith("```"):
        txt=txt.strip("`")
        if txt.lower().startswith("json"): txt=txt[4:].strip()
    try:
        d=json.loads(txt)
        return {"transcript":str(d.get("transcript","")).strip(),"spoken_reply":str(d.get("spoken_reply","")).strip(),
          "corrected_sentence":str(d.get("corrected_sentence","")).strip(),
          "correction_ar":str(d.get("correction_ar","")).strip(),
          "error_category":str(d.get("error_category","none")).strip(),
          "input_mode":str(d.get("input_mode","")).strip(),
          "text_only":bool(d.get("text_only",False)),
          "topic":str(d.get("topic","")).strip(),
          "new_word":d.get("new_word") or {},"scores":d.get("scores") or {}}
    except Exception:
        return {"transcript":"","spoken_reply":raw.strip(),"corrected_sentence":"","correction_ar":"",
                "error_category":"none","input_mode":"","text_only":False,"topic":"",
                "new_word":{},"scores":{}}

def tutor_reply_audio(s,audio):
    hist="\n".join(f"{m['role']}: {m['content']}" for m in s["history"][-20:])
    prompt=((f"Conversation so far (last 10 turns, do not repeat any question already asked):\n{hist}\n\n" if hist else "")
      +"INPUT CHANNEL: voice. Listen to Mohamed's voice message. Put his exact words in transcript, then reply as his teacher.")
    raw=gemini_text([{"inlineData":{"mimeType":"audio/ogg","data":base64.b64encode(audio).decode()}},
                     {"text":prompt}],json_mode=True,system=system_prompt(s))
    return parse_tutor_json(raw)

def tutor_reply(s,user_text):
    hist="\n".join(f"{m['role']}: {m['content']}" for m in s["history"][-20:])
    prompt=((f"Conversation so far (last 10 turns, do not repeat any question already asked):\n{hist}\n\n" if hist else "")
      +f"INPUT CHANNEL: text. Detect intent: English text = correct writing; Arabic question about English = explain; explicit request for both = both.\nMohamed writes: {user_text}")
    raw=gemini_text([{"text":prompt}],json_mode=True,system=system_prompt(s))
    return parse_tutor_json(raw)

FALLBACK={"en":"en-US-BrianNeural","ar":"ar-SA-HamedNeural"}
def tts(text,voice):
    fb=FALLBACK["ar" if voice.startswith("ar") else "en"]
    for v in ([voice] if voice==fb else [voice,fb]):
        out=Path(tempfile.gettempdir())/f"tutor-{uuid.uuid4().hex}.mp3"; t0=time.time()
        try:
            subprocess.run([sys.executable,"-m","edge_tts","--voice",v,"--rate",TTS_RATE,
                "--text",text,"--write-media",str(out)],check=True,capture_output=True,timeout=25)
            if out.exists() and out.stat().st_size>0:
                print(f"[tts {v} {time.time()-t0:.1f}s]",flush=True); return out
        except Exception as e: print(f"[tts {v} failed {time.time()-t0:.1f}s] {e}",flush=True)
    return None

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
    return min((datetime.datetime.now()-start).total_seconds(), 3*3600)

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
 "/end إنهاء الجلسة + تقرير ومدة\n/report آخر تقرير\n/streak أيام الدراسة المتتالية\n/reset محادثة جديدة\n"
 "ارسل فويس بالإنجليزي ونتكلم (تصحيح كلام)، أو اكتب بالإنجليزي (تصحيح كتابة)، أو اسأل بالعربي عن معنى/نطق أي كلمة. قول \"نص بس\" لو ما داير فويس.")

def handle(s,msg):
    cid=msg["chat"]["id"]
    if s["owner_chat_id"] is None:
        s["owner_chat_id"]=cid; save_state(s)
        core,secondary,topic=today_plan()
        send_text(cid,f"أهلاً محمد، أنا أستاذك v6.\nمحور اليوم: {core}\nالجانبي: {secondary}\nالموضوع: {topic}\n\n{HELP}")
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
    if text=="/reset": s["history"]=[]; s["recent_topics"]=[]; s["turns_on_topic"]=0; save_state(s); send_text(cid,"محادثة جديدة. ارسل فويس."); return
    if text=="/report":
        path,dur=write_report(s); send_doc(cid,path); return
    if text=="/streak":
        days=sorted(set(s.get("study_days",[])))
        send_text(cid,f"🔥 أيام دراسة مسجلة: {len(days)}\nآخر يوم: {days[-1] if days else 'لسه ما بديت'}"); return
    if text=="/end":
        import datetime as _dt
        s.setdefault("study_days",[]).append(str(_dt.date.today()))
        if not s.get("session"): send_text(cid,"ما في جلسة شغالة. /today للبدء."); return
        path,dur=write_report(s,ended=True)
        mins=round(session_seconds(s)/60)
        s["level"]["sessions"]+=1; s["level"]["total_minutes"]+=mins; s["session"]=None; save_state(s)
        send_text(cid,f"✅ خلصت الجلسة في {dur}.\n{level_text(s)}\nالتقرير جاييك ملف، ابعتو لjeffara.")
        send_doc(cid,path); return
    if text.startswith("/"): send_text(cid,HELP); return

    sess=ensure_session(s)
    if "voice" in msg:
        reply=tutor_reply_audio(s,download_voice(msg["voice"]["file_id"]))
        user_text=reply.get("transcript","")
        if not user_text: send_text(cid,"ما سمعتك كويس، ارسل الفويس تاني."); return
    elif text:
        user_text=text; reply=tutor_reply(s,user_text)
    else: send_text(cid,"ارسل فويس نوت بالإنجليزي."); return
    spoken=reply["spoken_reply"] or "Good. Tell me more about your day."
    sess["turns"]+=1
    s["history"]=(s["history"]+[{"role":"user","content":user_text},
                                {"role":"assistant","content":spoken}])[-40:]
    topic_label=(reply.get("topic") or "").strip().lower()
    if topic_label:
        prev=(s.get("recent_topics") or [None])[-1]
        s["turns_on_topic"]=s.get("turns_on_topic",0)+1 if topic_label==prev else 1
        if topic_label!=prev:
            s["recent_topics"]=(s.get("recent_topics",[])+[topic_label])[-12:]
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

    mode_label={"voice":"🎙 تصحيح كلام","writing":"✍️ تصحيح كتابة",
                "question":"❓ شرح","both":"🎙✍️ تصحيح كلام وكتابة"}.get(reply.get("input_mode",""),"")
    lines=[f"🗣 إنت قلت:\n{user_text}"]
    if mode_label: lines.append(mode_label)
    if reply["corrected_sentence"]:
        label="📌 مثال:" if reply["error_category"]=="question" else "✅ الصح:"
        lines.append(f"{label}\n{reply['corrected_sentence']}")
    elif reply["error_category"]=="none":
        lines.append("✅ كلامك صح، ما في تصحيح المرة دي.")
    if reply["correction_ar"]: lines.append(f"💡 السبب:\n{reply['correction_ar']}")
    if isinstance(nw,dict) and nw.get("word"):
        lines.append(f"📚 كلمة جديدة: {nw['word']} = {nw.get('meaning_ar','')}\n{nw.get('example','')}")
    lines.append(f"💬 ردي:\n{spoken}")
    send_text(cid,"\n\n".join(lines))  # text first, voice after
    if reply.get("text_only"): return
    jobs=[(spoken,VOICE_EN)]
    if TTS_ARABIC and reply["correction_ar"]: jobs.append((reply["correction_ar"],VOICE_AR))
    results={}
    def gen(i,t,v): results[i]=tts(t,v)
    threads=[threading.Thread(target=gen,args=(i,t,v)) for i,(t,v) in enumerate(jobs)]
    [t.start() for t in threads]; [t.join() for t in threads]
    for i in sorted(results):
        mp3=results[i]
        if mp3: send_voice(cid,mp3); mp3.unlink(missing_ok=True)

def main():
    if not BOT_TOKEN or not GEMINI_KEY:
        print("ناقص مفاتيح: املأ TELEGRAM_BOT_TOKEN و GEMINI_API_KEY في .env"); sys.exit(1)
    s=load_state(); print(f"Voice tutor v9 running. EN={VOICE_EN} AR={VOICE_AR} model={GEMINI_MODEL}")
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
