#!/usr/bin/env python3
"""
Mohamed's English voice tutor v14 — standalone Telegram bot.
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

TOPIC_BANK = [
 "Tell me about your morning routine. What do you do first?",
 "What food do you like cooking or eating at home?",
 "Describe your city, Riyadh. What do you like about it?",
 "What did you do last weekend? Tell me the story.",
 "Talk about a hobby you enjoy or want to start.",
 "Describe your family and what you do together.",
 "What is your favourite place to relax, and why?",
 "Talk about your phone and the apps you use every day.",
 "What are your plans for the next three months?",
 "Describe a good teacher you had. Why was he good?",
 "Talk about shopping: what do you buy every week?",
 "What music or videos do you enjoy in your free time?",
 "Describe your laptop and how you use it for work.",
 "Tell me about a problem you fixed at work or at home.",
 "What job do you want, and why is it good for you?",
 "Talk about learning English: what is hard, what is easy?",
 "Describe a trip you took or a trip you want to take.",
 "What do you do when you feel tired or stressed?",
 "Talk about your friends. How do you spend time together?",
 "Describe the weather in Riyadh and your favourite season.",
 "What skill do you want to learn this year? Why?",
 "Talk about money: how do you save or spend wisely?",
 "Describe your dream house or apartment.",
 "Tell me about your internship: what did you learn there?",
 "What makes a good team at work, in your opinion?",
 "Talk about a film or series you watched recently.",
]

def _topic_used_recently(s, topic):
    return topic in [x.get("topic") for x in s.get("recent_session_topics", [])[-7:]]

def ensure_daily_topic(s, force_new=False):
    dp = daily_progress(s)
    if dp.get("topic") and not force_new:
        return dp["topic"]
    recent = s.get("recent_session_topics", [])
    week_ago = str(datetime.date.today() - datetime.timedelta(days=6))
    internship_used = any("internship" in str(x.get("topic","")).lower()
                          and str(x.get("date","")) >= week_ago for x in recent)
    pool = [x for x in TOPIC_BANK if not _topic_used_recently(s, x)]
    if internship_used:
        pool = [x for x in pool if "internship" not in x.lower()]
    if not pool:
        pool = [x for x in TOPIC_BANK if x != dp.get("topic")] or TOPIC_BANK[:]
    rng = random.Random(f"{datetime.date.today()}-{len(recent)}-{dp.get('sessions_started',0)}")
    topic = rng.choice(pool)
    dp["topic"] = topic
    s["recent_session_topics"] = (recent + [{"date": str(datetime.date.today()),
                                              "topic": topic}])[-30:]
    return topic

def today_plan(s=None):
    core, secondary, _old_topic = DAILY[datetime.date.today().weekday()]
    if s is None:
        topic = TOPIC_BANK[datetime.date.today().toordinal() % len(TOPIC_BANK)]
    else:
        topic = ensure_daily_topic(s)
    return core, secondary, topic

def level_name(score):
    return "A2" if score<35 else "B1" if score<55 else "B1+" if score<65 else "B2" if score<80 else "B2+/C1"

def default_state():
    return {"owner_chat_id":None,"history":[],"errors":[],"vocab":[],
      "level":{"baseline":"B1","since":"2026-12-24",
               "scores":{s:40 for s in SKILLS},"sessions":0,"total_minutes":0},
      "mode":"normal","session":None,"topic_index":0,
      # v11 additive keys (never reset existing progress)
      "plan":None,"awaiting_duration":False,"pending_repeat":None,"review":None,
      "recent_session_topics":[],"last_lesson":None,"v12_migrated":False,
      "active_test":None,"shadow":None,"daily_progress":None,"study_days":[],
      "level_tests":[],"recent_topics":[],"turns_on_topic":0,"recent_shadow":[],
      "chat_memory":[],"pending_repeat_queue":[]}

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
            s["level"]["scores"].setdefault("listening",40)
        except Exception: pass
    return s

STATE_LOCK = threading.RLock()
def save_state(s):
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(s,ensure_ascii=False,indent=2),encoding="utf-8")
    try: tmp.chmod(0o600)
    except Exception: pass
    tmp.replace(STATE_FILE)

def repeated_errors(s, n=5):
    c = Counter(e.get("category","grammar") for e in s["errors"])
    recent = [e["corrected"] for e in s["errors"][-5:] if e.get("corrected")]
    return c.most_common(n), recent

LESSONS = [
 {"cat":"tense","title":"Past Simple: yesterday = finished","rule_ar":"مع yesterday / last week الفعل يكون ماضي بسيط: go→went, buy→bought, see→saw. ما تقول I go yesterday.","examples":["Yesterday I went to the market.","Last week I bought a new phone."]},
 {"cat":"tense","title":"Present Perfect: have + done","rule_ar":"لتجربة أو شي حصل ولسه مهم هسي: I have done / I have seen. مع yesterday ما بنستعمل have.","examples":["I have worked with networks before.","I have not found a job yet."]},
 {"cat":"tense","title":"will vs going to","rule_ar":"going to لخطة جاهزة، will لقرار سريع أو وعد.","examples":["I am going to study tonight.","I will help you now."]},
 {"cat":"tense","title":"was/were vs did","rule_ar":"was/were مع صفة أو مكان، did مع فعل: I was tired. I did my work.","examples":["Yesterday I was very tired.","Yesterday I did my homework."]},
 {"cat":"tense","title":"used to","rule_ar":"عادة قديمة وقفت: I used to live in Sudan = كنت ساكن هناك زمان.","examples":["I used to play football every week.","She used to work in a bank."]},
 {"cat":"vocabulary","title":"make vs do","rule_ar":"do للمهام والنشاطات العامة، make لصنع شي جديد أو نتيجة.","examples":["I do my homework every day.","Please make coffee for us."]},
 {"cat":"vocabulary","title":"borrow vs lend","rule_ar":"borrow = آخد من زول مؤقتاً، lend = أدي زول مؤقتاً.","examples":["Can I borrow your pen?","I can lend you my book."]},
 {"cat":"vocabulary","title":"job vs work","rule_ar":"job وظيفة معدودة (a job)، work شغل عام ما بيتعد.","examples":["I am looking for a job.","I have a lot of work today."]},
 {"cat":"grammar","title":"a / the","rule_ar":"a لشي أول مرة أو أي واحد، the لشي معروف ومحدد.","examples":["I saw a man near the office.","The man was my manager."]},
 {"cat":"grammar","title":"much vs many","rule_ar":"many مع المعدود (books)، much مع غير المعدود (money, time).","examples":["How many books do you have?","How much time do you need?"]},
 {"cat":"pronunciation","title":"comfortable = KUMF-ter-bul","rule_ar":"comfortable بتنطق KUMF-ter-bul، 3 مقاطع، الضغط على KUMF. ما تقول kom-for-TAY-bul.","examples":["I feel comfortable at home.","This chair is very comfortable."]},
 {"cat":"pronunciation","title":"p vs b","rule_ar":"حرف p فيهو نفخة هوا: pen, people. حرف b بدون نفخة: ben, book.","examples":["Please park near the office.","The book is on the table."]},
 {"cat":"fillers","title":"بدل like و exactly","rule_ar":"قلل like و exactly، واستعمل وقفة قصيرة أو for example لمن تدي مثال.","examples":["I like IT work, for example networks.","For example, I fixed the router yesterday."]},
]

def pick_lesson(s):
    cats, _ = repeated_errors(s, 1)
    top = cats[0][0] if cats else "tense"
    # most days (4 of 7) tie the lesson to his top error category
    if datetime.date.today().weekday() in (0, 2, 4, 6):
        pool = [l for l in LESSONS if l["cat"] == top] or LESSONS
    else:
        pool = LESSONS
    idx = datetime.date.today().toordinal() % len(pool)
    lesson = pool[idx]
    last = s.get("last_lesson") or {}
    if last.get("title") == lesson["title"]:
        pool2 = [l for l in (pool if len(pool) > 1 else LESSONS)
                 if l["title"] != lesson["title"]]
        if pool2: lesson = pool2[idx % len(pool2)]
    return lesson

def lesson_text(s, save=True):
    lesson = pick_lesson(s)
    if save:
        s["last_lesson"] = {"date": str(datetime.date.today()), "title": lesson["title"]}
        dp = daily_progress(s)
        dp["lesson"] = lesson["title"]
        dp["lesson_rule"] = lesson["rule_ar"]
    ex = "\n".join(f"• {e}" for e in lesson["examples"])
    return (f"📌 درس صغير: {lesson['title']}\n{lesson['rule_ar']}\n{ex}\n"
            f"حاول تستعملها في كلامك هسي، واكتبها في كراسك.")

PRON_GUIDE = {
 "comfortable":"KUMF-ter-bul","usually":"YOO-zhoo-uh-lee","vegetable":"VEJ-tuh-bul",
 "temperature":"TEM-pruh-cher","environment":"en-VY-ruh-ment","development":"de-VEL-up-ment",
 "experience":"ik-SPEER-ee-uhns","especially":"es-PESH-uh-lee","actually":"AK-choo-uh-lee",
 "probably":"PROB-uh-blee","interesting":"IN-truh-sting","different":"DIF-ruhnt",
 "business":"BIZ-ness","people":"PEE-pul","very":"VER-ee","think":"thingk",
 "work":"werk","word":"werd","world":"werld","schedule":"SKEJ-ool",
 "security":"se-KYOOR-uh-tee","network":"NET-werk","interview":"IN-ter-vyoo",
 "available":"uh-VAY-luh-bul","important":"im-POR-tuhnt",
}
def pron_guide(word):
    return PRON_GUIDE.get(str(word or "").strip().lower().strip(".,!?"), "")

def system_prompt(s):
    core, secondary, topic = today_plan(s)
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
Today mini-lesson (create a natural chance for him to USE it in this conversation, praise correct use): {dp.get("lesson","none yet") if dp.get("date")==str(datetime.date.today()) else "none yet"} — {dp.get("lesson_rule","") if dp.get("date")==str(datetime.date.today()) else ""}

CORRECTION RULES (strict) — SEPARATE the two kinds, Mohamed must always know which kind of error he made:
- pronunciation_error: ONLY for voice input. LISTEN PHONETICALLY to the actual sounds, word by word — do NOT just read the transcript you expect. He is a Sudanese Arabic speaker; check especially: p/b, v/f, th sounds, vowel length, word stress, dropped word endings (-ed, -s), and swallowed syllables. Example of a real error you MUST catch: "comfortable" said as kom-FORT or kom-for-TAY-bul instead of KUMF-ter-bul. If ANY word is mispronounced, unclear, or stressed wrong, report the single worst one with ALL FOUR fields filled, never empty: word = the exact word; said_as = how he actually pronounced it, written phonetically like kom-for-TAY-bul (what YOU heard, not the spelling); correct_pron = the CORRECT pronunciation in CAPS-stress transliteration, e.g. comfortable = KUMF-ter-bul (CAPS = stressed part) — MANDATORY, a pronunciation correction without correct_pron is invalid; fix_ar in simple Arabic naming both: you said it like <said_as>, the correct way is <correct_pron>, plus one short tip. Do NOT default to "pronunciation is fine" — only leave word/fix_ar empty if every word was truly clear and correctly stressed, or input is text. Never invent an error from transcript spelling alone; base it on the sounds you heard.
- grammar_error: ONLY a real grammar/vocabulary error. said = the exact wrong part, correct = the fixed part/full sentence, why_ar = ليه غلط + الأحسن + الفرق بين الكلمتين if he confused similar words. If grammar is fine: all fields empty.
- At most ONE pronunciation error and ONE grammar error (the most important of each).
- Correct ONLY if there is a REAL error: wrong grammar/tense/article/word order, wrong word choice, or a sentence a native speaker would not say. Minor style preferences, acceptable informal English, fillers like "so/uh" alone, and sentences that are already correct and natural are NOT errors.
- If his English is correct/natural: corrected_sentence MUST be empty, correction_ar MUST be empty, error_category MUST be "none", and briefly praise him inside spoken_reply (e.g. "That sentence was perfect, by the way."). Do NOT invent a correction, do NOT rewrite a correct sentence in different words.
- If there IS a real error: fix ONLY the single most important error. corrected_sentence must be his FULL sentence with that one fix, preserving his complete meaning and all his ideas. NEVER truncate, shorten, summarise, or drop parts of his sentence. If he said three things, the corrected version still says all three.
- correction_ar: STOP at the error and teach it, in Arabic, 2-4 short sentences with this structure: (1) ليه غلط — why it is wrong, (2) الأحسن — the better/natural way, (3) if he confused two similar words (e.g. make/do, borrow/lend, say/tell, job/work, fun/funny), explain the الفرق بين الكلمتين with one tiny example each. Latin English terms are allowed (text only). Then spoken_reply continues the conversation naturally — do not dwell on the error there beyond a brief natural recast.

NEW WORD RULES:
- Give a new word ONLY when it is genuinely useful for jobs, interviews, IT/cybersecurity, or it comes directly from his error or something he just tried to say. Otherwise new_word word/meaning_ar/example MUST all be empty. No random word every reply. Never repeat a word already taught recently.

SPOKEN REPLY RULES:
- spoken_reply is a natural human conversation, NOT a quiz: 3-5 SHORT sentences (max ~15 words each), 40-75 words. React to what he actually said, share a thought or small comment like a real person, then end with exactly ONE simple question. Do not interrogate. LANGUAGE LEVEL: strict B1 — only common everyday words. NO idioms or slang (never: kicking back, at ease, energized, whatever tasks come your way, end up, check out). If you must use a harder word, explain it briefly in Arabic inside correction_ar or as new_word. Warm tone. In interview mode keep it professional but still react before the next question.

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
"pronunciation_error":{{"word":"","said_as":"","correct_pron":"","fix_ar":""}},
"grammar_error":{{"said":"","correct":"","why_ar":""}},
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

def send_text(cid,text):
    r=http_json(f"{TG}/sendMessage",{"chat_id":cid,"text":text[:4000]})
    return ((r.get("result") or {}).get("message_id"))
def send_voice(cid,mp3): http_multipart(f"{TG}/sendVoice",{"chat_id":str(cid)},"voice","reply.mp3",mp3.read_bytes())
def send_doc(cid,path): http_multipart(f"{TG}/sendDocument",{"chat_id":str(cid)},"document",path.name,path.read_bytes())
def download_voice(fid):
    fp=http_json(f"{TG}/getFile",{"file_id":fid})["result"]["file_path"]
    with urllib.request.urlopen(f"{TG_FILE}/{fp}",timeout=180) as r: return r.read()

def remember_chat(s, role, content, message_id=None, kind="text"):
    content=(content or "").strip()
    if not content: return
    item={"message_id":message_id,"role":role,"kind":kind,
          "content":content[:2000],"date":str(datetime.date.today())}
    memory=s.setdefault("chat_memory",[])
    if message_id and any(m.get("message_id")==message_id and m.get("role")==role for m in memory):
        return
    memory.append(item)
    s["chat_memory"]=memory[-200:]

def chat_memory_text(s, limit=30):
    items=s.get("chat_memory") or []
    if items:
        return "\n".join(f"{m.get('role','user')} ({m.get('kind','text')}): {m.get('content','')}" for m in items[-limit:])
    return "\n".join(f"{m['role']}: {m['content']}" for m in s.get("history",[])[-limit:])

def replied_message_context(s,msg):
    """Return (context_text, replied_audio_bytes_or_None).
    Telegram includes reply_to_message in the update, so replying to an old
    voice/text lets the bot hear/read that exact old message again."""
    old=msg.get("reply_to_message") or {}
    if not old: return "",None
    old_id=old.get("message_id")
    sender=(old.get("from") or {})
    role="assistant" if sender.get("is_bot") else "user"
    if "voice" in old or "audio" in old:
        media=old.get("voice") or old.get("audio") or {}
        try:
            audio=download_voice(media["file_id"])
        except Exception as e:
            return f"Mohamed replied to an old voice message (id {old_id}), but it could not be downloaded: {e}",None
        return (f"Mohamed replied to an OLD {role} voice message (id {old_id}). "
                "Listen to that old voice again carefully and use it as the main context for his current message."),audio
    old_text=(old.get("text") or old.get("caption") or "").strip()
    if old_text:
        remember_chat(s,role,old_text,old_id,"text")
        return f"Mohamed replied to an OLD {role} message (id {old_id}):\n{old_text}",None
    return f"Mohamed replied to an old message (id {old_id}) with no readable text or voice.",None

GEMINI_URL="https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

def gemini_text(parts,json_mode=False,system=None,max_tokens=900):
    payload={"contents":[{"role":"user","parts":parts}],
      "generationConfig":{"temperature":0.8,"maxOutputTokens":max_tokens,
        "thinkingConfig":{"thinkingLevel":"minimal"}}}
    if json_mode: payload["generationConfig"]["responseMimeType"]="application/json"
    if system: payload["systemInstruction"]={"parts":[{"text":system}]}
    t0=time.time()
    for attempt in range(6):
        try:
            r=http_json(GEMINI_URL.format(model=GEMINI_MODEL),payload,
                headers={"x-goog-api-key":GEMINI_KEY},timeout=60); break
        except urllib.error.HTTPError as e:
            if e.code not in (429,500,503) or attempt==5: raise
            print(f"[gemini {e.code} retry]",flush=True); time.sleep(min(20, 2**(attempt+1)))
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
          "pronunciation_error":d.get("pronunciation_error") or {},
          "grammar_error":d.get("grammar_error") or {},
          "new_word":d.get("new_word") or {},"scores":d.get("scores") or {}}
    except Exception:
        return {"transcript":"","spoken_reply":raw.strip(),"corrected_sentence":"","correction_ar":"",
                "error_category":"none","input_mode":"","text_only":False,"topic":"",
                "pronunciation_error":{},"grammar_error":{},
                "new_word":{},"scores":{}}

def tutor_reply_audio(s,audio,extra_context=""):
    hist=chat_memory_text(s,30)
    prompt=((f"Chat memory (recent messages, do not repeat any question already asked):\n{hist}\n\n" if hist else "")
      +((extra_context+"\n\n") if extra_context else "")
      +"INPUT CHANNEL: voice. Listen to Mohamed's voice message PHONETICALLY, sound by sound, not just for meaning: check every word's pronunciation and stress (p/b, v/f, th, endings, swallowed syllables — e.g. comfortable must sound like KUMF-ter-bul). Put his exact words in transcript, report the worst real mispronunciation in pronunciation_error with word, said_as (how he said it, phonetically), correct_pron (CAPS-stress, e.g. KUMF-ter-bul) and fix_ar all filled, then reply as his teacher.")
    raw=gemini_text([{"inlineData":{"mimeType":"audio/ogg","data":base64.b64encode(audio).decode()}},
                     {"text":prompt}],json_mode=True,system=system_prompt(s))
    return parse_tutor_json(raw)

def tutor_reply(s,user_text,extra_context=""):
    hist=chat_memory_text(s,30)
    prompt=((f"Chat memory (recent messages, do not repeat any question already asked):\n{hist}\n\n" if hist else "")
      +((extra_context+"\n\n") if extra_context else "")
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
    return (f"مستواك الحالي: {level_name(avg)} (البداية B1 في {s['level']['since']}، الدرجات من اختبار المستوى بس)\n"
      + "\n".join(f"- {k}: {v:.0f}/100" for k,v in sc.items())
      + f"\nجلسات: {s['level']['sessions']} | مجموع الدقائق: {s['level']['total_minutes']}"
      + "\nأكثر أخطاء متكررة: " + (", ".join(f"{c} ({n} مرة)" for c,n in cats) or "لسه"))

def write_report(s,ended=False):
    REPORTS.mkdir(exist_ok=True)
    core,secondary,topic=today_plan(s); sess=s.get("session") or {}
    dur=fmt_duration(session_seconds(s)) if sess else "-"
    cats,_=repeated_errors(s)
    today=str(datetime.date.today())
    words=[v for v in s["vocab"] if v.get("added")==today]
    text=(f"# تقرير جلسة إنجليزي — {datetime.datetime.now():%Y-%m-%d %H:%M}\n\n"
      f"- المدة: {dur}\n- الوضع: {sess.get('mode',s['mode'])}\n- ردود: {sess.get('turns',0)} | تصحيحات: {sess.get('errors',0)}\n"
      f"- محور أساسي: {core}\n- محور جانبي: {secondary}\n- موضوع اليوم: {topic}\n\n"
      f"## المستوى\n{level_text(s)}\n\n## كلمات اليوم ({len(words)})\n"
      + ("\n".join(f"- {v['word']} = {v['meaning_ar']} — {v['example']}" for v in words) or "- لا شيء بعد")
      + "\n\n## أخطاء متكررة\n" + ("\n".join(f"- {c}: {n} مرة" for c,n in cats) or "- لسه") + "\n\n## آخر التصحيحات\n"
      + "\n".join(f"- {e.get('said','')} ← {e.get('corrected','')} ({e.get('category','')})" for e in s["errors"][-10:])+"\n")
    path=REPORTS/f"session-{datetime.datetime.now():%Y%m%d-%H%M}.md"
    path.write_text(text,encoding="utf-8")
    with open(LOG_FILE,"a",encoding="utf-8") as f: f.write("\n"+text)
    return path,dur

# ---------- v10: daily plan / level test / shadowing ----------
ALL_SKILLS = SKILLS + ["listening"]
FALLBACK_WORDS = ["available","experience","schedule","support","responsible",
  "usually","comfortable","expensive","together","healthy",
  "however","because of","in my opinion","for example","at the moment"]
FALLBACK_SHADOW = [
 "I usually wake up early in the morning.",
 "Could you please say that again more slowly?",
 "I am looking for a good job now.",
 "My family lives in a small quiet house.",
 "I drink coffee before I start work every day.",
 "The weather is very hot in Riyadh today.",
 "I want to speak English with confidence every day.",
 "We had a nice dinner together last night.",
 "Please send me the file when you can.",
 "I feel comfortable when I am at home."]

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
    core, secondary, topic = today_plan(s)
    known = [v["word"] for v in s["vocab"]][-40:]
    words = []
    try:
        raw = gemini_text([{"text": f"""Give Mohamed (Sudanese, B1 English, cybersecurity graduate in Riyadh, goal: confident speaking now, IELTS/PTE foundation later) exactly 5 useful English target words/phrases for today, in this MIX: 2 work/IT words, 2 daily-life words, 1 connector or useful phrase (like however, because of, in my opinion). Varied forms in BASE form — NOT all past-tense verbs, at most one word ending in -ed. Topic: {topic}. Axis: {core} / {secondary}. Do NOT repeat these known words: {known}. Seed: {datetime.date.today()}-{uuid.uuid4().hex[:8]}. Reply ONLY JSON: {{"words":[{{"word":"","meaning_ar":"","example":""}}]}}"""}], json_mode=True, max_tokens=800)
        for w in parse_json_loose(raw).get("words", [])[:8]:
            if len(words)>=5: break
            if w.get("word") and str(w["word"]).lower() not in [x.lower() for x in words] \
               and str(w["word"]).lower() not in [str(k).lower() for k in known] \
               and not (str(w["word"]).lower().endswith("ed")
                        and any(x.lower().endswith("ed") for x in words)):
                words.append(str(w["word"]))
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
    core, secondary, topic = today_plan(s)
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
      f"⏱ جلسة اليوم ماشية تلقائياً، أنا البنقلك بين الخطوات:\n"
      f"{box(dp['conversation_turns']>=8)} محادثة ({dp['conversation_turns']} رد لحدي هسي)\n"
      f"{box(dp['shadow_done'])} Shadowing — نطق\n"
      f"{box(dp['review_done'])} مراجعة كلمات\n\n"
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
 {{"type":"shadow","sentence":"one natural B1 everyday sentence 8-12 words to repeat aloud"}} x2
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
def start_shadow(s, cid, count=5):
    if s.get("active_test"):
        send_text(cid, "خلص الاختبار أول، أو /cancel."); return
    if s.get("shadow"):
        send_text(cid, "في جولة shadowing شغالة، كملها أو /cancel."); return
    recent = s.get("recent_shadow", [])[-15:]
    sentences = []
    try:
        raw = gemini_text([{"text": f"""Give {count} fresh English shadowing sentences for Mohamed (B1, Sudanese, Riyadh; goal confident speaking + IELTS/PTE foundation). Mostly everyday life (home, food, family, weather, shopping, plans) with at most ONE light work sentence. NO heavy technical sentences. Each 8-12 words, simple B1, natural spoken English, varied sounds. Avoid these recent sentences: {recent}. Seed {datetime.date.today()}-{uuid.uuid4().hex[:8]}. Reply ONLY JSON: {{"sentences":["..."]}}"""}], json_mode=True, max_tokens=800)
        sentences = [str(x) for x in parse_json_loose(raw).get("sentences", []) if 8<=len(str(x).split())<=12][:count]
    except Exception as e:
        print(f"[shadow gen failed] {e}", flush=True)
    if len(sentences) < count:
        pool = [x for x in FALLBACK_SHADOW if x not in recent] or FALLBACK_SHADOW[:]
        random.Random(uuid.uuid4().hex).shuffle(pool)
        sentences = (sentences + pool)[:count]
    s["shadow"] = {"sentences": sentences, "idx": 0, "results": []}
    s["recent_shadow"] = (recent + sentences)[-30:]
    save_state(s)
    send_text(cid, f"🎧 Shadowing: {len(sentences)} جمل. اسمع كل جملة وكررها فويس بنفس النطق والإيقاع.")
    present_shadow(s, cid)

def present_shadow(s, cid):
    sh = s["shadow"]; i = sh["idx"]
    send_text(cid, f"🎧 جملة {i+1}/{len(sh['sentences'])}:\n\"{sh['sentences'][i]}\"\nاسمع وكرر فويس 👇")
    send_tts(cid, sh["sentences"][i])

def handle_shadow_answer(s, cid, msg):
    if "voice" not in msg:
        send_text(cid, "كرر الجملة فويس 🎙"); return
    sh = s["shadow"]; target = sh["sentences"][sh["idx"]]
    audio = download_voice(msg["voice"]["file_id"])
    prompt = f"""Mohamed (B1, Sudanese) repeated this English sentence for shadowing practice.
Target sentence: "{target}"
Listen to his audio. Compare pronunciation, word accuracy, rhythm/stress.
Scoring rubric: 90-100 near-native, 75-89 clear with small errors, 55-74 understandable with clear errors, below 55 hard to understand. Score MUST match your feedback: never give a low score while saying there are no clear errors, and never a high score with major errors.
Reply ONLY JSON: {{"transcript":"what he actually said","score":0,"fix_ar":"simple Arabic, 1-2 sentences: name the EXACT word, how he said it, and the CORRECT pronunciation in CAPS-stress transliteration (e.g. definitely = DEF-uh-nut-lee), e.g. كلمة definitely ركز على صوت f فيها. If pronunciation is clear say so plainly.","tip":"one short English tip"}}"""
    try:
        d = parse_json_loose(gemini_text([
            {"inlineData":{"mimeType":"audio/ogg","data":base64.b64encode(audio).decode()}},
            {"text": prompt}], json_mode=True, max_tokens=700))
        score = max(0, min(100, round(float(d.get("score", 0)))))
        # consistency guard: score must match transcript accuracy + feedback
        overlap = word_overlap(d.get("transcript",""), target)
        fix_txt = str(d.get("fix_ar",""))
        if ("لا توجد أخطاء" in fix_txt or "ما في أخطاء" in fix_txt) and score < 80:
            score = 85; d["fix_ar"] = "نطقك واضح، ما في خطأ كبير. ركز بس على الإيقاع الطبيعي للجملة."
        elif overlap >= 0.9: score = max(score, 80)
        elif overlap < 0.5: score = min(score, 60)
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
                       f"كررها براك مرتين بصوت عالي.")
        if (s.get("plan") or {}).get("phase") == "shadow":
            advance_phase(s, cid)
    else:
        save_state(s); present_shadow(s, cid)


# ---------- v11: automatic timed session / review / repeat-correction ----------
def _norm_words(text):
    return [w.strip(".,!?;:'\"()").lower() for w in str(text).split() if w.strip(".,!?;:'\"()")]

def word_overlap(said, target):
    tw = _norm_words(target)
    if not tw: return 0.0
    sw = set(_norm_words(said))
    return sum(1 for w in tw if w in sw) / len(tw)

def split_minutes(total):
    conv = max(1, round(total * 0.55)); shadow = max(1, round(total * 0.22))
    review = max(1, total - conv - shadow)
    return {"conversation": conv, "shadow": shadow, "review": review}

def phase_deadline(plan):
    start = datetime.datetime.fromisoformat(plan["phase_started_at"])
    mins = plan["phases"][plan["phase"]]
    return start + datetime.timedelta(minutes=mins, seconds=plan.get("paused_total_sec", 0))

def phase_remaining_sec(plan):
    if plan.get("paused") and plan.get("paused_at"):
        paused_at = datetime.datetime.fromisoformat(plan["paused_at"])
        return max(0, (phase_deadline(plan) - paused_at).total_seconds())
    return max(0, (phase_deadline(plan) - datetime.datetime.now()).total_seconds())

def plan_expired(s):
    plan = s.get("plan")
    return bool(plan and not plan.get("paused") and not s.get("active_test")
                and datetime.datetime.now() >= phase_deadline(plan))

def start_plan(s, cid, total):
    phases = split_minutes(total)
    dp = daily_progress(s)
    dp["sessions_started"] = dp.get("sessions_started", 0) + 1
    if dp["sessions_started"] > 1:
        ensure_daily_topic(s, force_new=True)
    s["session"] = {"started_at": datetime.datetime.now().isoformat(timespec="seconds"),
                    "turns": 0, "errors": 0, "words": [], "mode": s["mode"]}
    words = ensure_target_words(s)
    core, secondary, topic = today_plan(s)
    s["plan"] = {"date": str(datetime.date.today()), "total_minutes": total,
                 "phases": phases, "phase": "conversation",
                 "phase_started_at": datetime.datetime.now().isoformat(timespec="seconds"),
                 "paused": False, "paused_at": None, "paused_total_sec": 0}
    s["awaiting_duration"] = False
    save_state(s)
    send_text(cid, f"⏱ جلسة الليلة {total} دقيقة، أنا البقسمها وبنقلك:\n"
                   f"1) محادثة {phases['conversation']} دقيقة\n"
                   f"2) Shadowing {phases['shadow']} دقيقة\n"
                   f"3) مراجعة كلمات {phases['review']} دقيقة\n\n"
                   f"🎯 محور اليوم: {core}\n📚 كلمات اليوم: {', '.join(words)}\n\n"
                   f"🗣 نبدأ المحادثة هسي. موضوعنا: {topic}\nارسل فويس واتكلم براحتك.")
    send_text(cid, lesson_text(s)); save_state(s)

def end_session(s, cid, prefix=""):
    if str(datetime.date.today()) not in s.get("study_days", []):
        s.setdefault("study_days", []).append(str(datetime.date.today()))
    plan_total = (s.get("plan") or {}).get("total_minutes")
    s["plan"] = None; s["review"] = None; s["shadow"] = None; s["active_test"] = None
    s["pending_repeat"] = None; s["pending_repeat_queue"] = []; s["awaiting_duration"] = False
    if not s.get("session"):
        save_state(s); send_text(cid, prefix + "ما في جلسة شغالة. /today للبدء."); return
    path, dur = write_report(s, ended=True)
    mins = min(round(session_seconds(s) / 60), plan_total) if plan_total else round(session_seconds(s) / 60)
    s["level"]["sessions"] += 1; s["level"]["total_minutes"] += mins
    s["session"] = None; save_state(s)
    send_text(cid, f"{prefix}✅ خلصت الجلسة في {dur}.\n{level_text(s)}\nالتقرير جاييك ملف، ابعتو لjeffara.")
    send_doc(cid, path)

def advance_phase(s, cid):
    plan = s.get("plan")
    if not plan: return
    phase = plan["phase"]
    plan["paused"] = False; plan["paused_at"] = None
    s["pending_repeat"] = None; s["pending_repeat_queue"] = []
    if phase == "conversation":
        plan["phase"] = "shadow"
        plan["phase_started_at"] = datetime.datetime.now().isoformat(timespec="seconds")
        plan["paused_total_sec"] = 0; save_state(s)
        send_text(cid, f"⏰ زمن المحادثة خلص. يلا نمشي للـShadowing ({plan['phases']['shadow']} دقيقة) — اسمع وكرر.")
        count = max(3, min(8, plan["phases"]["shadow"] // 2))
        start_shadow(s, cid, count=count)
    elif phase == "shadow":
        s["shadow"] = None; daily_progress(s)["shadow_done"] = True
        plan["phase"] = "review"
        plan["phase_started_at"] = datetime.datetime.now().isoformat(timespec="seconds")
        plan["paused_total_sec"] = 0; save_state(s)
        send_text(cid, f"⏰ زمن الـShadowing خلص. يلا نمشي لمراجعة الكلمات ({plan['phases']['review']} دقيقة).")
        start_review(s, cid)
    elif phase == "review":
        daily_progress(s)["review_done"] = True; save_state(s)
        end_session(s, cid, prefix="⏰ زمن المراجعة خلص. ")

def check_and_advance(s, cid):
    plan = s.get("plan")
    if plan and plan.get("date") != str(datetime.date.today()):
        s["plan"] = None; s["shadow"] = None; s["review"] = None
        s["awaiting_duration"] = False; save_state(s); return False
    if cid is not None and plan_expired(s):
        advance_phase(s, cid); return True
    return False

def timer_thread(s):
    while True:
        time.sleep(15)
        try:
            with STATE_LOCK:
                cid = s.get("owner_chat_id")
                if cid is not None:
                    check_and_advance(s, cid)
        except Exception as e:
            print(f"[timer failed] {e}", flush=True)

# ----- review (runs inside /today flow; /review typed still works) -----
def start_review(s, cid):
    today = str(datetime.date.today())
    due = [v for v in s["vocab"] if v.get("next_review", "") <= today][:5]
    if not due:
        words = ensure_target_words(s)
        by_word = {v["word"].lower(): v for v in s["vocab"]}
        due = [by_word.get(w.lower(), {"word": w, "meaning_ar": ""}) for w in words]
    if not due:
        send_text(cid, "ما في كلمات للمراجعة اليوم.")
        daily_progress(s)["review_done"] = True; save_state(s)
        if (s.get("plan") or {}).get("phase") == "review": advance_phase(s, cid)
        return
    s["review"] = {"words": [{"word": v["word"], "meaning_ar": v.get("meaning_ar", "")} for v in due],
                   "idx": 0}
    save_state(s); present_review(s, cid)

def present_review(s, cid):
    rv = s["review"]; i = rv["idx"]; w = rv["words"][i]
    send_text(cid, f"📚 مراجعة {i+1}/{len(rv['words'])}: {w['word']} = {w['meaning_ar']}\n"
                   f"استعملها في جملة من عندك، فويس أو كتابة.")

def handle_review_answer(s, cid, msg, text):
    rv = s["review"]; w = rv["words"][rv["idx"]]
    if "voice" in msg:
        said = transcribe(download_voice(msg["voice"]["file_id"])).strip()
        if not said:
            send_text(cid, "ما سمعتك كويس، ارسل الفويس تاني."); return
    elif text:
        said = text
    else:
        send_text(cid, "استعمل الكلمة في جملة، فويس أو كتابة."); return
    stem = w["word"].lower()[:5]
    used = stem in said.lower()
    # update spaced repetition for the real vocab entry
    for v in s["vocab"]:
        if v["word"].lower() == w["word"].lower():
            v["reviews"] = v.get("reviews", 0) + 1
            days = 1 if not used else min(7, 2 ** min(v["reviews"], 3))
            v["next_review"] = str(datetime.date.today() + datetime.timedelta(days=days))
    send_text(cid, f"{'✅ تمام، استعملتها صح.' if used else '⚠️ ما سمعت الكلمة في جملتك، راجعها: ' + w['word'] + ' = ' + w['meaning_ar']}")
    rv["idx"] += 1
    if rv["idx"] >= len(rv["words"]):
        s["review"] = None; daily_progress(s)["review_done"] = True; save_state(s)
        send_text(cid, "✅ خلصت مراجعة الكلمات.")
        if (s.get("plan") or {}).get("phase") == "review":
            advance_phase(s, cid)
    else:
        save_state(s); present_review(s, cid)

# ----- repeat-the-correction -----
def repeat_queue(s):
    """Non-blocking queue: a correction never hijacks the conversation."""
    q=s.setdefault("pending_repeat_queue",[])
    old=s.get("pending_repeat")
    if old and old not in q:
        q.insert(0,old)
    s["pending_repeat"]=q[0] if q else None
    return q

def queue_repeat(s,item):
    q=repeat_queue(s)
    if not any(x.get("sentence")==item.get("sentence") for x in q):
        q.append(item)
    del q[:-3]  # keep at most 3 waiting repeats
    s["pending_repeat"]=q[0] if q else None
    return q

def pop_repeat(s):
    q=repeat_queue(s)
    done=q.pop(0) if q else None
    s["pending_repeat"]=q[0] if q else None
    return done,q

def handle_pending_repeat(s, cid, msg, text):
    """Consume only a clear repeat attempt.

    Replying to an old message, writing text, or answering the tutor's
    question by voice must flow normally. The repeat stays queued and is
    reminded after the normal reply, so the chat never gets tangled.
    """
    q=repeat_queue(s)
    if not q: return False
    pr=q[0]
    if msg.get("reply_to_message"):
        for item in q: item["resume"]=""
        save_state(s); return False
    if "voice" not in msg:
        for item in q: item["resume"]=""
        save_state(s); return False
    said = transcribe(download_voice(msg["voice"]["file_id"])).strip()
    if not said:
        send_text(cid, "ما سمعتك كويس، كرر فويس تاني."); return True
    if pr.get("kind") == "pronunciation":
        _tw=_norm_words(pr["sentence"])
        matched = bool(_tw) and all(w in _norm_words(said) for w in _tw)
        # A longer sentence without the target word is conversation, not a repeat.
        if not matched and len(_norm_words(said)) > 3:
            for item in q: item["resume"]=""
            save_state(s); return False
    else:
        overlap=word_overlap(said, pr["sentence"])
        matched = overlap >= 0.7
        # Clearly answering the question / saying something else: normal flow.
        if overlap < 0.35:
            for item in q: item["resume"]=""
            save_state(s); return False
    resume = pr.get("resume", "")
    if matched:
        _done,q=pop_repeat(s); save_state(s)
        if q:
            send_text(cid, f"✅ كدا اترسخت. لسه عندك تكرار واحد:\n\"{q[0]['sentence']}\"")
            send_tts(cid, q[0]["sentence"])
        else:
            send_text(cid, "✅ كدا اترسخت. نكمل محادثتنا." + (f"\n💬 {resume}" if resume else ""))
            if resume: send_tts(cid, resume)
        return True
    if pr.get("reminders", 0) >= 1:
        _done,q=pop_repeat(s); save_state(s)
        send_text(cid, f"تمام، دي مختلفة عن المطلوب. الصح كان:\n\"{pr['sentence']}\"\nنكمل محادثتنا."
                  + (f"\n💬 {resume}" if resume and not q else "")
                  + (f"\n🔁 التكرار البعدو:\n\"{q[0]['sentence']}\"" if q else ""))
        if q: send_tts(cid, q[0]["sentence"])
        elif resume: send_tts(cid, resume)
        return True
    pr["reminders"] = pr.get("reminders", 0) + 1; save_state(s)
    send_text(cid, f"قريب، لكن دي مختلفة. كرر دي زي ما هي فويس:\n\"{pr['sentence']}\"")
    send_tts(cid, pr["sentence"])
    return True

def register_commands():
    cmds = [
        {"command": "today", "description": "بداية جلسة اليوم"},
        {"command": "leveltest", "description": "اختبار تحديد المستوى الأسبوعي"},
        {"command": "level", "description": "مستواك الحالي"},
        {"command": "streak", "description": "أيام الدراسة المتتالية"},
        {"command": "end", "description": "إنهاء الجلسة والتقرير"},
        {"command": "help", "description": "مساعدة"},
    ]
    try:
        http_json(f"{TG}/setMyCommands", {"commands": cmds}, timeout=30)
        print("[commands registered]", flush=True)
    except Exception as e:
        print(f"[setMyCommands failed] {e}", flush=True)


HELP=("أنا البمشيك في الجلسة خطوة خطوة، إنت بس ابدأ:\n"
 "/today بداية جلسة اليوم — بسألك كم دقيقة، وبقسمها محادثة + shadowing + مراجعة وبنقلك تلقائياً\n"
 "/leveltest اختبار تحديد المستوى — مرة كل أسبوع بأسئلة جديدة\n"
 "/level مستواك الحالي\n/memory آخر رسائل محفوظة في ذاكرة الشات\n/streak أيام الدراسة المتتالية\n/end إنهاء الجلسة + التقرير\n/help مساعدة\n\n"
 "أثناء الجلسة: /next للخطوة البعدها، /pause إيقاف مؤقت، /resume استئناف، /cancel إلغاء.\n"
 "ارسل فويس بالإنجليزي ونتكلم (تصحيح نطق وقواعد منفصلين)، أو اكتب بالإنجليزي (تصحيح كتابة)، أو اسأل بالعربي عن معنى/نطق أي كلمة. /lesson لدرس صغير في أي وقت. قول \"نص بس\" لو ما داير فويس.\nلو رديت Reply على أي رسالة قديمة، صوت أو نص، حسمعها/أقراها تاني وأجاوبك عليها من ذاكرة الشات.")

def handle_inner(s,msg):
    cid=msg["chat"]["id"]
    if s["owner_chat_id"] is None:
        s["owner_chat_id"]=cid; save_state(s)
        core,secondary,topic=today_plan(s)
        send_text(cid,f"أهلاً محمد، أنا أستاذك v14.\nمحور اليوم: {core}\nالجانبي: {secondary}\nالموضوع: {topic}\n\n{HELP}")
        return
    if cid!=s["owner_chat_id"]: return
    text=(msg.get("text") or "").strip()
    if text in ("/start","/help"): send_text(cid,HELP); return
    if text=="/lesson":
        if s.get("active_test"): send_text(cid,"خلص الاختبار أول، أو /cancel."); return
        send_text(cid, lesson_text(s)); save_state(s); return
    if text=="/end": end_session(s,cid); return
    if text=="/cancel":
        if s.get("active_test"):
            s["active_test"]=None; save_state(s); send_text(cid,"اتلغى الاختبار. /today لخطة اليوم."); return
        if (s.get("plan") or {}).get("phase") in ("shadow","review"):
            advance_phase(s,cid); return
        s["shadow"]=None; s["review"]=None; s["pending_repeat"]=None; s["pending_repeat_queue"]=[]
        s["awaiting_duration"]=False; save_state(s)
        send_text(cid,"اتلغى. /today لخطة اليوم."); return
    if text=="/next":
        if s.get("active_test"): send_text(cid,"في اختبار شغال، خلصو أو /cancel.")
        elif s.get("plan"): advance_phase(s,cid)
        else: send_text(cid,"ما في جلسة شغالة. /today للبدء.")
        return
    if text=="/pause":
        plan=s.get("plan")
        if plan and not plan.get("paused"):
            plan["paused"]=True
            plan["paused_at"]=datetime.datetime.now().isoformat(timespec="seconds")
            save_state(s); send_text(cid,"⏸ وقفنا مؤقتاً. /resume لمن ترجع.")
        else: send_text(cid,"ما في جلسة شغالة توقفها.")
        return
    if text=="/resume":
        plan=s.get("plan")
        if plan and plan.get("paused"):
            paused_at=datetime.datetime.fromisoformat(plan["paused_at"])
            plan["paused_total_sec"]=plan.get("paused_total_sec",0)+int((datetime.datetime.now()-paused_at).total_seconds())
            plan["paused"]=False; plan["paused_at"]=None; save_state(s)
            send_text(cid,f"▶️ رجعنا. باقي في الخطوة دي {round(phase_remaining_sec(plan)/60)} دقيقة تقريباً.")
        else: send_text(cid,"ما في جلسة موقفة.")
        return
    if s.get("active_test"):
        if text.startswith("/"): send_text(cid,"في اختبار مستوى شغال. جاوب السؤال، أو /cancel للإلغاء."); return
        handle_test_answer(s,cid,msg,text); return
    if s.get("shadow"):
        if text.startswith("/"): send_text(cid,"في shadowing شغال. كرر الجملة فويس، أو /next للخطوة البعدها."); return
        handle_shadow_answer(s,cid,msg); return
    if s.get("review"):
        if text.startswith("/"): send_text(cid,"في مراجعة كلمات شغالة. استعمل الكلمة في جملة، أو /next للإنهاء."); return
        handle_review_answer(s,cid,msg,text); return
    if s.get("awaiting_duration"):
        digits="".join(ch for ch in text if ch.isdigit())
        if digits and 3<=int(digits)<=480:
            start_plan(s,cid,int(digits)); return
        send_text(cid,"قول لي كم دقيقة الليلة: 45 ولا 60 ولا 90؟ أو اكتب أي عدد دقائق."); return
    if s.get("pending_repeat") and not text.startswith("/"):
        if handle_pending_repeat(s,cid,msg,text): return
    if text=="/leveltest": start_leveltest(s,cid); return
    if text=="/shadow": start_shadow(s,cid); return
    if text=="/today" or text.startswith("/today "):
        plan=s.get("plan")
        if plan:
            names={"conversation":"المحادثة","shadow":"الـShadowing","review":"مراجعة الكلمات"}
            send_text(cid,f"⏱ جلستك شغالة: هسي في {names.get(plan['phase'],plan['phase'])}، "
                          f"باقي {round(phase_remaining_sec(plan)/60)} دقيقة تقريباً للخطوة دي.\n"
                          f"/next للخطوة البعدها، /pause إيقاف، /end إنهاء."); return
        digits="".join(ch for ch in text[6:] if ch.isdigit())
        if digits and 3<=int(digits)<=480:
            start_plan(s,cid,int(digits)); return
        s["awaiting_duration"]=True; save_state(s)
        send_text(cid,"📅 جلسة الليلة كم دقيقة؟ 45 ولا 60 ولا 90؟\nأو اكتب أي عدد دقائق، وأنا بقسمها وبمشيك خطوة خطوة."); return
    if text=="/memory":
        items=(s.get("chat_memory") or [])[-10:]
        if not items:
            send_text(cid,"ذاكرة الشات فاضية لسه. ابعت فويس أو رد Reply على رسالة قديمة."); return
        lines=["🧠 آخر رسائل في ذاكرة الشات:"]
        for m in items:
            who="إنت" if m.get("role")=="user" else "أنا"
            lines.append(f"- {who} ({m.get('kind','text')}): {str(m.get('content',''))[:180]}")
        send_text(cid,"\n".join(lines)); return
    if text=="/level": send_text(cid,level_text(s)); return
    if text=="/errors":
        cats,_=repeated_errors(s,10)
        send_text(cid,"أخطاءك المتكررة:\n"+("\n".join(f"- {c}: {n} مرة" for c,n in cats) or "لسه ما في.")); return
    if text=="/words":
        words=ensure_target_words(s); save_state(s)
        by_word={v["word"].lower():v for v in s["vocab"]}
        lines=[]
        for wname in words[:5]:
            v=by_word.get(wname.lower(),{})
            lines.append(f"- {wname} = {v.get('meaning_ar','')}\n  {v.get('example','')}")
        send_text(cid,f"كلمات اليوم {min(len(words),5)}/5:\n"+"\n".join(lines)+"\n\nاستعمل كلمة منها في فويس هسي."); return
    if text=="/review": start_review(s,cid); return
    if text in ("/interview","/normal"):
        s["mode"]="interview" if text=="/interview" else "normal"
        if s.get("session"): s["session"]["mode"]=s["mode"]
        save_state(s)
        send_text(cid,"🎤 وضع مقابلة: أنا مدير توظيف IT. ارسل فويس: Tell me about yourself." if s["mode"]=="interview" else "رجعنا للوضع العادي. ارسل فويس."); return
    if text=="/reset":
        s["history"]=[]; s["recent_topics"]=[]; s["turns_on_topic"]=0
        s["active_test"]=None; s["shadow"]=None; s["review"]=None
        s["pending_repeat"]=None; s["pending_repeat_queue"]=[]; s["awaiting_duration"]=False
        save_state(s); send_text(cid,"محادثة جديدة. تقدمك محفوظ. ارسل فويس."); return
    if text=="/report":
        path,dur=write_report(s); send_doc(cid,path); return
    if text=="/streak":
        days=sorted(set(s.get("study_days",[])))
        send_text(cid,f"🔥 streak: {streak_days(s)} يوم متتالي | أيام دراسة مسجلة: {len(days)}\nآخر يوم: {days[-1] if days else 'لسه ما بديت'}"); return
    if text.startswith("/"): send_text(cid,HELP); return

    sess=ensure_session(s)
    reply_context,replied_audio=replied_message_context(s,msg)
    if "voice" in msg:
        current_audio=download_voice(msg["voice"]["file_id"])
        if replied_audio:
            old_transcript=transcribe(replied_audio).strip()
            remember_chat(s,"user",old_transcript,(msg.get("reply_to_message") or {}).get("message_id"),"voice")
            reply_context += f"\nOld voice transcript: {old_transcript}"
        reply=tutor_reply_audio(s,current_audio,reply_context)
        user_text=reply.get("transcript","")
        if not user_text: send_text(cid,"ما سمعتك كويس، ارسل الفويس تاني."); return
        remember_chat(s,"user",user_text,msg.get("message_id"),"voice")
    elif replied_audio:
        # Current message is text/a mention replying to an old voice:
        # listen to the old voice again, with his current text as instruction.
        instruction=text or "Listen to this old voice message again and correct it."
        reply=tutor_reply_audio(s,replied_audio,
            reply_context+f"\nMohamed's current instruction about that old voice: {instruction}")
        user_text=reply.get("transcript","") or instruction
        remember_chat(s,"user",user_text,(msg.get("reply_to_message") or {}).get("message_id"),"voice")
        if text: remember_chat(s,"user",text,msg.get("message_id"),"text")
    elif text:
        user_text=text; reply=tutor_reply(s,user_text,reply_context)
        remember_chat(s,"user",user_text,msg.get("message_id"),"text")
    else: send_text(cid,"ارسل فويس نوت بالإنجليزي، أو رد Reply على رسالة قديمة."); return
    spoken=reply["spoken_reply"] or "Good. Tell me more about your day."
    sess["turns"]+=1; daily_progress(s)["conversation_turns"]+=1
    s["history"]=(s["history"]+[{"role":"user","content":user_text},
                                {"role":"assistant","content":spoken}])[-80:]
    remember_chat(s,"assistant",spoken,None,"text")
    topic_label=(reply.get("topic") or "").strip().lower()
    if topic_label:
        prev=(s.get("recent_topics") or [None])[-1]
        s["turns_on_topic"]=s.get("turns_on_topic",0)+1 if topic_label==prev else 1
        if topic_label!=prev:
            s["recent_topics"]=(s.get("recent_topics",[])+[topic_label])[-12:]
    # sanitize: never present his own sentence back as a "correction"
    if reply["corrected_sentence"] and _norm_words(reply["corrected_sentence"])==_norm_words(user_text):
        reply["corrected_sentence"]=""; reply["correction_ar"]=""
        if reply["error_category"]!="question": reply["error_category"]="none"
        if isinstance(reply.get("grammar_error"),dict): reply["grammar_error"]={}
    pron=reply.get("pronunciation_error") or {}
    gram=reply.get("grammar_error") or {}
    if not reply.get("input_mode"):
        reply["input_mode"]="voice" if "voice" in msg else ("question" if reply["error_category"]=="question" else "writing")
    if isinstance(gram,dict) and gram.get("correct") and not reply["corrected_sentence"] \
       and _norm_words(gram["correct"])!=_norm_words(user_text):
        reply["corrected_sentence"]=str(gram["correct"])
        if reply["error_category"] in ("none",""): reply["error_category"]="grammar"
    if isinstance(gram,dict) and gram.get("correct") and _norm_words(gram["correct"])==_norm_words(gram.get("said","")):
        gram={}; reply["grammar_error"]={}
    has_pron=bool(isinstance(pron,dict) and (pron.get("word") or pron.get("fix_ar")))
    has_gram=bool(reply["corrected_sentence"] and reply["error_category"] not in ("question","none"))
    if reply["corrected_sentence"] and reply["error_category"] not in ("question","none"):
        s["errors"].append({"date":str(datetime.date.today()),"said":user_text,
            "corrected":reply["corrected_sentence"],"category":reply["error_category"]})
        s["errors"]=s["errors"][-200:]; sess["errors"]+=1
    elif has_pron:
        s["errors"].append({"date":str(datetime.date.today()),"said":user_text,
            "corrected":str(pron.get("word","")),"category":"pronunciation"})
        s["errors"]=s["errors"][-200:]; sess["errors"]+=1
    nw=reply["new_word"]
    # never repeat a word already in today's list or vocab
    if isinstance(nw,dict) and nw.get("word"):
        dp_words=[str(w).lower() for w in (daily_progress(s).get("target_words") or [])]
        shown=[str(w).lower() for w in (daily_progress(s).get("shown_new_words") or [])]
        if str(nw["word"]).lower() in dp_words or str(nw["word"]).lower() in shown or \
           any(v["word"].lower()==str(nw["word"]).lower() for v in s["vocab"]):
            nw={}; reply["new_word"]={}
        else:
            daily_progress(s)["shown_new_words"]=(daily_progress(s).get("shown_new_words") or [])+[str(nw["word"])]
    if isinstance(nw,dict) and nw.get("word"):
        today=str(datetime.date.today())
        if not any(v["word"].lower()==str(nw["word"]).lower() for v in s["vocab"]):
            if sum(1 for v in s["vocab"] if v.get("added")==today)<5:
                s["vocab"].append({"word":str(nw["word"]),"meaning_ar":str(nw.get("meaning_ar","")),
                  "example":str(nw.get("example","")),"added":today,"reviews":0,
                  "next_review":str(datetime.date.today()+datetime.timedelta(days=1))})
                sess["words"].append(str(nw["word"]))
    # v12: level scores are FROZEN between level tests. Daily turns never
    # move them; only /leveltest (finish_leveltest) sets scores.
    save_state(s)

    mode_label={"voice":"🎙 تصحيح كلام","writing":"✍️ تصحيح كتابة",
                "question":"❓ شرح","both":"🎙✍️ تصحيح كلام وكتابة"}.get(reply.get("input_mode",""),"")
    lines=[f"🗣 إنت قلت:\n{user_text}"]
    if mode_label: lines.append(mode_label)
    if reply["error_category"]=="question":
        if reply["corrected_sentence"]: lines.append(f"📌 مثال:\n{reply['corrected_sentence']}")
        if reply["correction_ar"]: lines.append(f"💡 الشرح:\n{reply['correction_ar']}")
    else:
        if has_pron:
            _w=str(pron.get('word','')).strip()
            _correct=str(pron.get('correct_pron','')).strip() or pron_guide(_w)
            if _w and _correct.lower().startswith(_w.lower()+" ="):
                _correct=_correct[len(_w)+3:].strip()
            _said_as=str(pron.get('said_as','')).strip()
            _fix=str(pron.get('fix_ar','')).strip()
            _pl=["🎙 أخطاء النطق:"] + ([f"كلمة \"{_w}\""] if _w else [])
            if _said_as: _pl.append(f"إنت قلتها: {_said_as}")
            if _correct: _pl.append(f"✅ النطق الصح: {_w} = {_correct}")
            if _fix and (not _correct or _correct not in _fix): _pl.append(f"💡 {_fix}")
            lines.append("\n".join(_pl))
        elif reply.get("input_mode")=="voice":
            lines.append("🎙 النطق: كويس، ما في خطأ نطق واضح.")
        if has_gram:
            said_part=(gram.get("said") if isinstance(gram,dict) else "") or user_text
            why=(gram.get("why_ar") if isinstance(gram,dict) else "") or reply["correction_ar"]
            lines.append(f"✍️ أخطاء القواعد:\nإنت قلت: {said_part}\n✅ الصح: {reply['corrected_sentence']}"
                         + (f"\n💡 ليه: {why}" if why else ""))
        else:
            lines.append("✍️ القواعد: كلامك صح، ما في تصحيح المرة دي.")
    if isinstance(nw,dict) and nw.get("word"):
        lines.append(f"📚 كلمة جديدة: {nw['word']} = {nw.get('meaning_ar','')}\n{nw.get('example','')}")
    lines.append(f"💬 ردي:\n{spoken}")
    # v13: grammar error -> repeat corrected sentence (wording changed).
    # Pronunciation-only -> repeat just the WORD with correct sound, never
    # demand the same full sentence he already said correctly in words.
    repeat_sentence=""; repeat_kind="grammar"
    if has_gram and _norm_words(reply["corrected_sentence"])!=_norm_words(user_text):
        repeat_sentence=reply["corrected_sentence"]
    elif has_pron and str(pron.get('word','')).strip():
        repeat_sentence=str(pron['word']).strip(); repeat_kind="pronunciation"
    queued=repeat_queue(s)
    if repeat_sentence:
        queued=queue_repeat(s,{"sentence":repeat_sentence,"kind":repeat_kind,
                             "reminders":0,"resume":spoken})
        save_state(s)
    if queued:
        first=queued[0]
        if first.get("kind")=="pronunciation":
            _cp=pron_guide(first["sentence"])
            lines.append(f"🔁 بعد ردك، كرر الكلمة دي فويس مرة واحدة بالنطق الصح"
                         + (f" ({_cp})" if _cp else "") + f":\n\"{first['sentence']}\"")
        else:
            lines.append(f"🔁 بعد ردك، كرر الجملة الصح فويس مرة واحدة:\n\"{first['sentence']}\"")
        if len(queued)>1:
            lines.append(f"عندك {len(queued)} تكرارات منتظرة، بنمشي واحد واحد.")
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

def handle(s,msg):
    handle_inner(s,msg)
    # bot drives transitions: if phase time expired during/before this
    # message, move to the next phase now (timer thread covers silence)
    if msg["chat"]["id"]==s.get("owner_chat_id"):
        try: check_and_advance(s,msg["chat"]["id"])
        except Exception as e: print(f"[phase advance failed] {e}",flush=True)

def migrate_v12(s):
    """One-time v12 cleanup. Returns number of fake errors removed."""
    if s.get("v12_migrated"):
        return 0
    tests = s.get("level_tests", [])
    if tests:
        for k, v in tests[-1]["scores"].items():
            s["level"]["scores"][k] = v
    else:
        s["level"]["scores"] = {"grammar":42,"vocabulary":38,"pronunciation":45,
                                "fluency":40,"listening":45}
    s["level"]["total_minutes"] = 0
    kept, removed = [], 0
    for e in s.get("errors", []):
        said = str(e.get("said","")).strip(); corr = str(e.get("corrected","")).strip()
        sw, cw = len(said.split()), len(corr.split())
        fake = (sw <= 2 or (cw <= 9 and sw >= 15)
                or (corr and corr[-1] not in ".?!" and len(corr) < len(said))
                or _norm_words(said) == _norm_words(corr))
        if fake: removed += 1
        else: kept.append(e)
    s["errors"] = kept
    dp = s.get("daily_progress") or {}
    if dp.get("date") == str(datetime.date.today()):
        tw = dp.get("target_words") or []
        if tw and all(str(w).lower().endswith("ed") for w in tw):
            dp["target_words"] = []
    s["v12_migrated"] = True
    s["v12_errors_removed"] = removed
    return removed

def main():
    if not BOT_TOKEN or not GEMINI_KEY:
        print("ناقص مفاتيح: املأ TELEGRAM_BOT_TOKEN و GEMINI_API_KEY في .env"); sys.exit(1)
    s=load_state()
    removed=migrate_v12(s); save_state(s)
    print(f"[v12 migration] fake errors removed: {removed}", flush=True)
    register_commands()
    threading.Thread(target=timer_thread,args=(s,),daemon=True).start()
    print(f"Voice tutor v14 running. EN={VOICE_EN} AR={VOICE_AR} model={GEMINI_MODEL}")
    offset=None
    while True:
        try:
            payload={"timeout":30}
            if offset is not None: payload["offset"]=offset
            for u in http_json(f"{TG}/getUpdates",payload,timeout=40).get("result",[]):
                offset=u["update_id"]+1; msg=u.get("message")
                if msg:
                    try:
                        with STATE_LOCK: handle(s,msg)
                    except Exception as e:
                        print(f"[handle failed] {e}")
                        try: send_text(msg["chat"]["id"],"حصلت مشكلة مؤقتة، جرّب تاني.")
                        except Exception: pass
        except KeyboardInterrupt: print("Stopped."); return
        except Exception as e: print(f"[poll failed] {e}"); time.sleep(5)

if __name__=="__main__": main()
