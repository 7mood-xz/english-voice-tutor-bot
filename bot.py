#!/usr/bin/env python3
"""
Mohamed's English voice tutor v10 — standalone Telegram bot.
Flow: voice -> Gemini audio transcription -> Gemini LLM tutor -> Edge TTS -> Telegram.
Adds: error memory, daily vocab, level tracking, daily axes/topics,
session timer + auto report, interview mode, EN/AR TTS voices.
Only dependency: edge-tts. Keys in local .env (never share).
"""
import base64, datetime, json, os, random, subprocess, sys, tempfile, threading, time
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
    dp = s.get("daily_progress") or {}
    target_words = dp.get("target_words", []) if dp.get("date")==str(datetime.date.today()) else []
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
Today target words (naturally create chances for him to use them, praise when he does): {target_words}. Recent topics already covered: {recent_topics or 'none yet'}. Turns on current topic: {turns_on_topic}. {shift}

CORRECTION RULES (strict):
- Correct ONLY if there is a REAL error: wrong grammar/tense/article/word order, wrong word choice, or a sentence a native speaker would not say. Minor style preferences, acceptable informal English, fillers like "so/uh" alone, and sentences that are already correct and natural are NOT errors.
- If his English is correct/natural: corrected_sentence MUST be empty, correction_ar MUST be empty, error_category MUST be "none", and briefly praise him inside spoken_reply (e.g. "That sentence was perfect, by the way."). Do NOT invent a correction, do NOT rewrite a correct sentence in different words.
- If there IS a real error: fix ONLY the single most important error. corrected_sentence must be his FULL sentence with that one fix, preserving his complete meaning and all his ideas. NEVER truncate, shorten, summarise, or drop parts of his sentence. If he said three things, the corrected version still says all three.
- correction_ar: STOP at the error and teach it, in Arabic, 2-4 short sentences with this structure: (1) ليه غلط — why it is wrong, (2) الأحسن — the better/natural way, (3) if he confused two similar words (e.g. make/do, borrow/lend, say/tell, job/work, fun/funny), explain the الفرق بين الكلمتين with one tiny example each. Latin English terms are allowed (text only). Then spoken_reply continues the conversation naturally — do not dwell on the error there beyond a brief natural recast.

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

def gemini_text(parts,json_mode=False,system=None,max_tokens=900):
    payload={"contents":[{"role":"user","parts":parts}],
      "generationConfig":{"temperature":0.8,"maxOutputTokens":max_tokens,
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
      + "\nأكثر أخطاء متكررة: " + (", ".join(f"{c} ({n} مرة)" for c,n in cats) or "لسه"))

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
      + "\n\n## أخطاء متكررة\n" + ("\n".join(f"- {c}: {n} مرة" for c,n in cats) or "- لسه") + "\n\n## آخر التصحيحات\n"
      + "\n".join(f"- {e.get('said','')} ← {e.get('corrected','')} ({e.get('category','')})" for e in s["errors"][-10:])+"\n")
    path=REPORTS/f"session-{datetime.datetime.now():%Y%m%d-%H%M}.md"
    path.write_text(text,encoding="utf-8")
    with open(LOG_FILE,"a",encoding="utf-8") as f: f.write("\n"+text)
    return path,dur

# ---------- v10: daily plan / level test / shadowing ----------
ALL_SKILLS = SKILLS + ["listening"]
FALLBACK_WORDS = ["available","experience","responsible","improve","opportunity",
  "confident","schedule","require","support","develop"]
FALLBACK_SHADOW = [
 "I am looking for a job where I can use my technical skills and keep learning every day.",
 "Could you please explain that again a little more slowly?",
 "I have experience with networks, security tools, and solving technical problems.",
 "In my opinion, technology is changing the way people work and communicate.",
 "I would like to improve my English so I can speak with confidence at work.",
 "The meeting starts at nine, so I need to arrive a few minutes early.",
 "Working in a team helps me learn faster and share ideas with other people.",
 "I usually spend my free time learning new skills and practicing English.",
 "A strong password and regular updates help protect a computer from attacks.",
 "If I get this opportunity, I will work hard and do my best every day."]

def parse_json_loose(raw):
    txt = raw.strip().strip("`")
    if txt.lower().startswith("json"): txt = txt[4:].strip()
    a, b = txt.find("{"), txt.rfind("}")
    if a >= 0 and b > a: txt = txt[a:b+1]
    return json.loads(txt)

def streak_days(s):
    days = sorted(set(s.get("study_days", [])))
    if not days: return 0
    d = datetime.date.today(); n = 0
    if str(d) not in days: d -= datetime.timedelta(days=1)
    while str(d) in days:
        n += 1; d -= datetime.timedelta(days=1)
    return n

def daily_progress(s):
    today = str(datetime.date.today())
    dp = s.get("daily_progress") or {}
    if dp.get("date") != today:
        dp = {"date": today, "conversation_turns": 0, "shadow_done": False,
              "review_done": False, "target_words": []}
        s["daily_progress"] = dp
    return dp

def ensure_target_words(s):
    dp = daily_progress(s)
    if len(dp.get("target_words", [])) >= 5: return dp["target_words"]
    core, secondary, topic = today_plan()
    known = [v["word"] for v in s["vocab"]][-40:]
    words = []
    try:
        raw = gemini_text([{"text": f"""Give Mohamed (Sudanese, B1 English, cybersecurity graduate in Riyadh, goal: confident speaking now, IELTS/PTE foundation later) exactly 5 useful English target words/phrases for today. Topic: {topic}. Axis: {core} / {secondary}. Do NOT repeat these known words: {known}. Seed: {datetime.date.today()}-{uuid.uuid4().hex[:8]}. Reply ONLY JSON: {{"words":[{{"word":"","meaning_ar":"","example":""}}]}}"""}], json_mode=True, max_tokens=800)
        for w in parse_json_loose(raw).get("words", [])[:5]:
            if w.get("word"): words.append(str(w["word"]))
            if w.get("word") and not any(v["word"].lower()==str(w["word"]).lower() for v in s["vocab"]):
                s["vocab"].append({"word":str(w["word"]),"meaning_ar":str(w.get("meaning_ar","")),
                  "example":str(w.get("example","")),"added":str(datetime.date.today()),"reviews":0,
                  "next_review":str(datetime.date.today()+datetime.timedelta(days=1))})
    except Exception as e:
        print(f"[target words failed] {e}", flush=True)
    if len(words) < 5:
        pool = [w for w in FALLBACK_WORDS if w not in known]
        random.Random(str(datetime.date.today())).shuffle(pool)
        words = (words + pool)[:5]
    dp["target_words"] = words
    return words

def today_text(s):
    core, secondary, topic = today_plan()
    dp = daily_progress(s); words = ensure_target_words(s)
    sc = s["level"]["scores"]; avg = sum(sc.get(k,40) for k in ALL_SKILLS)/len(ALL_SKILLS)
    tests = s.get("level_tests", [])
    last = tests[-1] if tests else None
    last_line = (f"آخر /leveltest: {last['date']} — {last.get('cefr','')} "
                 f"({sum(last['scores'].values())/len(last['scores']):.0f}/100)") if last else "لسه ما عملت /leveltest — اعملو مرة كل أسبوع."
    box = lambda done: "✅" if done else "⬜"
    return (f"📅 خطة اليوم — {dp['date']}\n"
      f"🎯 محور أساسي: {core}\n🔹 جانبي: {secondary}\n🗣 موضوع المحادثة: {topic}\n"
      f"📚 كلمات اليوم الخمسة: {', '.join(words)}\n"
      f"حاول تستعملها في كلامك اليوم.\n\n"
      f"⏱ جلسة اليوم (45 دقيقة):\n"
      f"{box(dp['conversation_turns']>=8)} محادثة 25 دقيقة — فويسات معاي ({dp['conversation_turns']} رد لحدي هسي)\n"
      f"{box(dp['shadow_done'])} Shadowing 10 دقائق — /shadow\n"
      f"{box(dp['review_done'])} مراجعة كلمات 10 دقائق — /review\n\n"
      f"📊 مستواك: {level_name(avg)} ({avg:.0f}/100)\n{last_line}\n"
      f"🔥 streak: {streak_days(s)} يوم\n\nابدأ بفويس عن موضوع اليوم.")

def send_tts(cid, text):
    mp3 = tts(text, VOICE_EN)
    if mp3: send_voice(cid, mp3); mp3.unlink(missing_ok=True)
    return bool(mp3)

# ----- level test -----
def generate_test_items(s):
    prev_topics = [x for t_ in s.get("level_tests", [])[-4:] for x in t_.get("topics", [])]
    seed = f"{datetime.date.today()}-{uuid.uuid4().hex[:10]}"
    prompt = f"""Create a FRESH English level test for Mohamed: Sudanese, estimated B1, cybersecurity graduate in Riyadh. Goal: confident general speaking now, IELTS/PTE foundation later. Weak: pronunciation + word retrieval. Listening good.
Seed (make questions unique to this seed, never reuse standard textbook items): {seed}
Avoid these topics used in previous tests: {prev_topics or 'none'}
Return ONLY JSON: {{"topics":["3-5 short topic labels"],"items":[
 {{"type":"mcq","level":"A2","prompt":"question with blank","options":["a","b","c","d"],"answer":"A"}},
 ... exactly 4 mcq graded A2, B1, B1, B2 (grammar + vocabulary),
 {{"type":"writing","prompt":"short writing task, 3-5 sentences"}} x2,
 {{"type":"listening","passage":"60-90 word spoken passage","prompt":"comprehension question about the passage"}} x1,
 {{"type":"speaking","prompt":"speaking topic, speak 1-2 minutes (IELTS Part 1/2 style, general topics)"}} x3,
 {{"type":"shadow","sentence":"one natural sentence 12-18 words to repeat aloud"}} x2
]}}
Total exactly 12 items in that order. MCQ answer is the correct letter A-D."""
    d = parse_json_loose(gemini_text([{"text": prompt}], json_mode=True, max_tokens=3000))
    items = d.get("items", [])
    kinds = [i.get("type") for i in items]
    assert kinds.count("mcq")==4 and kinds.count("writing")==2 and kinds.count("listening")==1 \
        and kinds.count("speaking")==3 and kinds.count("shadow")==2, kinds
    return items, d.get("topics", [])

def present_test_item(s, cid):
    test = s["active_test"]; i = test["idx"]; item = test["items"][i]
    head = f"📝 اختبار المستوى — سؤال {i+1}/12"
    typ = item["type"]
    if typ == "mcq":
        opts = "\n".join(f"{chr(65+j)}. {o}" for j,o in enumerate(item.get("options",[])))
        send_text(cid, f"{head} (اختيار من متعدد {item.get('level','')})\n\n{item['prompt']}\n{opts}\n\nجاوب بحرف واحد: A أو B أو C أو D")
    elif typ == "writing":
        send_text(cid, f"{head} (كتابة)\n\n{item['prompt']}\n\nاكتب 3-5 جمل بالإنجليزي.")
    elif typ == "listening":
        send_text(cid, f"{head} (استماع)\nاسمع الفويس الجاي كويس، بعدين جاوب كتابة على السؤال.")
        send_tts(cid, item["passage"])
        send_text(cid, f"❓ {item['prompt']}")
    elif typ == "speaking":
        send_text(cid, f"{head} (كلام)\n\n{item['prompt']}\n\n🎙 ارسل فويس 1-2 دقيقة، اتكلم براحتك بدون ما توقف.")
    elif typ == "shadow":
        send_text(cid, f"{head} (نطق)\nاسمع الجملة وكررها فويس بنفس النطق:\n\n\"{item['sentence']}\"")
        send_tts(cid, item["sentence"])

def start_leveltest(s, cid):
    if s.get("active_test"):
        send_text(cid, "في اختبار شغال. كملو، أو /cancel للإلغاء."); return
    if s.get("shadow"):
        send_text(cid, "خلص /shadow أول، أو /cancel."); return
    send_text(cid, "📝 بجهز اختبار مستوى جديد بأسئلة جديدة... 12 سؤال: قواعد ومفردات، كتابة، استماع، كلام، ونطق. جاوب واحد واحد بدون مساعدة.")
    try:
        items, topics = generate_test_items(s)
    except Exception as e:
        print(f"[leveltest gen failed] {e}", flush=True)
        send_text(cid, "حصلت مشكلة في تجهيز الاختبار، جرّب تاني بعد شوية."); return
    s["active_test"] = {"started": str(datetime.date.today()), "items": items,
                        "topics": topics, "idx": 0, "answers": []}
    save_state(s); present_test_item(s, cid)

def finish_leveltest(s, cid):
    test = s["active_test"]; s["active_test"] = None
    mcq = [a for a in test["answers"] if a["type"]=="mcq"]
    mcq_correct = sum(1 for a in mcq if a.get("correct"))
    send_text(cid, "✅ خلصت الاختبار. بحسب نتيجتك هسي...")
    payload = json.dumps(test["answers"], ensure_ascii=False)
    prompt = f"""Score Mohamed's English level test honestly. Sudanese B1 learner, goal confident speaking + IELTS/PTE foundation. Weakness: pronunciation, word retrieval.
MCQ correct: {mcq_correct}/4 (already graded, trust this).
Answers JSON (speaking/shadow answers are transcripts of his voice; shadow items include target sentence to compare):
{payload}
Score 0-100 each: grammar, vocabulary, pronunciation (from shadow accuracy vs target + speaking transcript signs), fluency (speaking length, flow, fillers, retrieval pauses implied), listening (comprehension answer). B1 ~40, B2 ~65, C1 ~85. Be honest, do not inflate.
Reply ONLY JSON: {{"scores":{{"grammar":0,"vocabulary":0,"pronunciation":0,"fluency":0,"listening":0}},"cefr":"A2|B1|B1+|B2|B2+","summary_ar":"2-3 sentences Arabic: where he really is","strengths_ar":"short Arabic","focus_ar":"short Arabic: top 2 things to fix next week"}}"""
    try:
        d = parse_json_loose(gemini_text([{"text": prompt}], json_mode=True, max_tokens=1500))
        scores = {k: max(0, min(100, round(float(d["scores"][k])))) for k in ALL_SKILLS}
    except Exception as e:
        print(f"[leveltest score failed] {e}", flush=True)
        send_text(cid, "خلصت الأسئلة لكن حساب النتيجة فشل. جرّب /leveltest تاني."); save_state(s); return
    prev = s.get("level_tests", [])[-1] if s.get("level_tests") else None
    entry = {"date": str(datetime.date.today()), "scores": scores,
             "cefr": d.get("cefr",""), "topics": test.get("topics", []),
             "mcq_correct": mcq_correct, "summary_ar": d.get("summary_ar","")}
    s.setdefault("level_tests", []).append(entry)
    for k in ALL_SKILLS: s["level"]["scores"][k] = scores[k]  # test is authoritative
    dp = daily_progress(s)
    if str(datetime.date.today()) not in s.get("study_days", []):
        s.setdefault("study_days", []).append(str(datetime.date.today()))
    save_state(s)
    lines = [f"📊 نتيجة اختبار المستوى — {entry['date']}", f"المستوى: {entry['cefr']} | MCQ: {mcq_correct}/4", ""]
    for k in ALL_SKILLS:
        diff = ""
        if prev and k in prev["scores"]:
            delta = scores[k] - prev["scores"][k]
            diff = f" ({'+' if delta>=0 else ''}{delta} عن الاختبار الفات)"
        lines.append(f"- {k}: {scores[k]}/100{diff}")
    if prev:
        avg_now = sum(scores.values())/len(scores); avg_prev = sum(prev["scores"].values())/len(prev["scores"])
        lines.append(f"\nالمعدل: {avg_now:.0f} (كان {avg_prev:.0f} في {prev['date']})")
    lines += ["", f"💡 {d.get('summary_ar','')}", f"✅ نقاط قوة: {d.get('strengths_ar','')}",
              f"🎯 تركيز الأسبوع الجاي: {d.get('focus_ar','')}",
              "\nالاختبار الجاي بعد أسبوع بأسئلة جديدة. /today لخطة اليوم."]
    send_text(cid, "\n".join(lines))

def handle_test_answer(s, cid, msg, text):
    test = s["active_test"]; item = test["items"][test["idx"]]; typ = item["type"]
    if typ in ("speaking", "shadow"):
        if "voice" not in msg:
            send_text(cid, "السؤال دا فويس 🎙 ارسل فويس."); return
        transcript = transcribe(download_voice(msg["voice"]["file_id"])).strip()
        if not transcript:
            send_text(cid, "ما سمعتك كويس، ارسل الفويس تاني."); return
        ans = {"type": typ, "prompt": item.get("prompt") or item.get("sentence",""),
               "target": item.get("sentence",""), "answer": transcript}
    else:
        if not text:
            send_text(cid, "السؤال دا كتابة ✍️ اكتب إجابتك."); return
        ans = {"type": typ, "prompt": item.get("prompt",""), "answer": text}
        if typ == "listening": ans["passage"] = item.get("passage","")
        if typ == "mcq":
            letter = text.strip().upper()[:1]
            ans["correct"] = (letter == str(item.get("answer","")).upper()[:1])
    test["answers"].append(ans); test["idx"] += 1; save_state(s)
    if test["idx"] >= len(test["items"]): finish_leveltest(s, cid)
    else: present_test_item(s, cid)

# ----- shadowing -----
def start_shadow(s, cid):
    if s.get("active_test"):
        send_text(cid, "خلص الاختبار أول، أو /cancel."); return
    if s.get("shadow"):
        send_text(cid, "في جولة shadowing شغالة، كملها أو /cancel."); return
    recent = s.get("recent_shadow", [])[-15:]
    sentences = []
    try:
        raw = gemini_text([{"text": f"""Give 5 fresh English shadowing sentences for Mohamed (B1, Sudanese, Riyadh, cybersecurity graduate; goal confident speaking + IELTS/PTE foundation). Useful for daily life, work, and IELTS speaking. Each 12-18 words, natural spoken English, varied sounds. Avoid these recent sentences: {recent}. Seed {datetime.date.today()}-{uuid.uuid4().hex[:8]}. Reply ONLY JSON: {{"sentences":["..."]}}"""}], json_mode=True, max_tokens=800)
        sentences = [str(x) for x in parse_json_loose(raw).get("sentences", []) if str(x).strip()][:5]
    except Exception as e:
        print(f"[shadow gen failed] {e}", flush=True)
    if len(sentences) < 5:
        pool = [x for x in FALLBACK_SHADOW if x not in recent] or FALLBACK_SHADOW[:]
        random.Random(uuid.uuid4().hex).shuffle(pool)
        sentences = (sentences + pool)[:5]
    s["shadow"] = {"sentences": sentences, "idx": 0, "results": []}
    s["recent_shadow"] = (recent + sentences)[-30:]
    save_state(s)
    send_text(cid, "🎧 Shadowing: 5 جمل. اسمع كل جملة وكررها فويس بنفس النطق والإيقاع.")
    present_shadow(s, cid)

def present_shadow(s, cid):
    sh = s["shadow"]; i = sh["idx"]
    send_text(cid, f"🎧 جملة {i+1}/5:\n\"{sh['sentences'][i]}\"\nاسمع وكرر فويس 👇")
    send_tts(cid, sh["sentences"][i])

def handle_shadow_answer(s, cid, msg):
    if "voice" not in msg:
        send_text(cid, "كرر الجملة فويس 🎙"); return
    sh = s["shadow"]; target = sh["sentences"][sh["idx"]]
    audio = download_voice(msg["voice"]["file_id"])
    prompt = f"""Mohamed (B1, Sudanese) repeated this English sentence for shadowing practice.
Target sentence: "{target}"
Listen to his audio. Compare pronunciation, word accuracy, rhythm/stress.
Reply ONLY JSON: {{"transcript":"what he actually said","score":0,"fix_ar":"Arabic: specific sounds/words to fix, 1-2 sentences, name the exact words","tip":"one short English tip"}}"""
    try:
        d = parse_json_loose(gemini_text([
            {"inlineData":{"mimeType":"audio/ogg","data":base64.b64encode(audio).decode()}},
            {"text": prompt}], json_mode=True, max_tokens=700))
        score = max(0, min(100, round(float(d.get("score", 0)))))
        result = {"target": target, "transcript": d.get("transcript",""),
                  "score": score, "fix_ar": d.get("fix_ar","")}
    except Exception as e:
        print(f"[shadow score failed] {e}", flush=True)
        send_text(cid, "ما قدرت أقيم الفويس، ارسلو تاني."); return
    sh["results"].append(result); sh["idx"] += 1
    send_text(cid, f"🎧 نطقك: {score}/100\nإنت قلت: {result['transcript']}\n💡 {result['fix_ar']}")
    if sh["idx"] >= len(sh["sentences"]):
        results = sh["results"]; s["shadow"] = None
        avg = sum(r["score"] for r in results)/len(results)
        daily_progress(s)["shadow_done"] = True
        if str(datetime.date.today()) not in s.get("study_days", []):
            s.setdefault("study_days", []).append(str(datetime.date.today()))
        save_state(s)
        worst = min(results, key=lambda r: r["score"])
        send_text(cid, f"✅ خلصت Shadowing — المعدل {avg:.0f}/100\n"
                       f"أضعف جملة ({worst['score']}/100): \"{worst['target']}\"\n💡 {worst['fix_ar']}\n"
                       f"كررها براك مرتين بصوت عالي. /today لخطة اليوم.")
    else:
        save_state(s); present_shadow(s, cid)


HELP=("الأوامر:\n/today خطة اليوم الكاملة (محادثة + shadowing + مراجعة)\n/leveltest اختبار تحديد مستوى — مرة كل أسبوع بأسئلة جديدة\n/shadow تدريب نطق: اسمع وكرر 5 جمل\n/words كلمات اليوم الخمسة\n/review مراجعة كلمات قديمة\n/cancel إلغاء اختبار أو shadowing شغال\n"
 "/interview وضع مقابلة شغل\n/normal وضع عادي\n/level مستواك\n/errors أخطاءك المتكررة\n"
 "/end إنهاء الجلسة + تقرير ومدة\n/report آخر تقرير\n/streak أيام الدراسة المتتالية\n/reset محادثة جديدة\n"
 "ارسل فويس بالإنجليزي ونتكلم (تصحيح كلام)، أو اكتب بالإنجليزي (تصحيح كتابة)، أو اسأل بالعربي عن معنى/نطق أي كلمة. قول \"نص بس\" لو ما داير فويس.")

def handle(s,msg):
    cid=msg["chat"]["id"]
    if s["owner_chat_id"] is None:
        s["owner_chat_id"]=cid; save_state(s)
        core,secondary,topic=today_plan()
        send_text(cid,f"أهلاً محمد، أنا أستاذك v10.\nمحور اليوم: {core}\nالجانبي: {secondary}\nالموضوع: {topic}\n\n{HELP}")
        return
    if cid!=s["owner_chat_id"]: return
    text=(msg.get("text") or "").strip()
    if text in ("/start","/help"): send_text(cid,HELP); return
    if text=="/cancel":
        s["active_test"]=None; s["shadow"]=None; save_state(s)
        send_text(cid,"اتلغى. /today لخطة اليوم."); return
    if s.get("active_test"):
        if text.startswith("/"): send_text(cid,"في اختبار مستوى شغال. جاوب السؤال، أو /cancel للإلغاء."); return
        handle_test_answer(s,cid,msg,text); return
    if s.get("shadow"):
        if text.startswith("/"): send_text(cid,"في shadowing شغال. كرر الجملة فويس، أو /cancel للإلغاء."); return
        handle_shadow_answer(s,cid,msg); return
    if text=="/leveltest": start_leveltest(s,cid); return
    if text=="/shadow": start_shadow(s,cid); return
    if text=="/today":
        ensure_session(s); txt=today_text(s); save_state(s); send_text(cid,txt); return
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
        daily_progress(s)["review_done"]=True; save_state(s)
        send_text(cid,"راجع ديل واستعمل كل واحدة في جملة فويس:\n"+("\n".join(f"- {v['word']} = {v['meaning_ar']}" for v in due) or "ما في كلمات مستحقة اليوم.")); return
    if text in ("/interview","/normal"):
        s["mode"]="interview" if text=="/interview" else "normal"
        if s.get("session"): s["session"]["mode"]=s["mode"]
        save_state(s)
        send_text(cid,"🎤 وضع مقابلة: أنا مدير توظيف IT. ارسل فويس: Tell me about yourself." if s["mode"]=="interview" else "رجعنا للوضع العادي. ارسل فويس."); return
    if text=="/reset": s["history"]=[]; s["recent_topics"]=[]; s["turns_on_topic"]=0; s["active_test"]=None; s["shadow"]=None; save_state(s); send_text(cid,"محادثة جديدة. ارسل فويس."); return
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
    sess["turns"]+=1; daily_progress(s)["conversation_turns"]+=1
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
    s=load_state(); print(f"Voice tutor v10 running. EN={VOICE_EN} AR={VOICE_AR} model={GEMINI_MODEL}")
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
