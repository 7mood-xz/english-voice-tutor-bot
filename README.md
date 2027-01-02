# English Voice Tutor Bot 🎙️

A personal AI English teacher that lives in Telegram. Send a voice note in English — it transcribes you, corrects your mistakes (with the reason explained in Arabic), replies by voice, teaches you a new word, and tracks your level over time. Built by a B1 learner aiming for B2+/C1, for real daily practice — not a demo.

## Features

- **Voice conversation loop** — voice note → single Gemini call (transcribe + tutor) → text reply first, then spoken English reply; Arabic explanation as text by default
- **Structured corrections** — what you said / the correct version / why, in a fixed order, one most-important correction per turn so you are never overwhelmed
- **Error memory** — every correction is categorised (tense, articles, fillers, word order…) and persisted; the tutor focuses future corrections on your most repeated categories
- **Daily vocabulary** — up to 5 new words per day drawn from your own errors and the day's topic, with Arabic meaning + example, and spaced review (`/review`)
- **Level tracking** — baseline CEFR level with per-skill scores (grammar, vocabulary, pronunciation, fluency) updated by exponential moving average so one turn can't swing your level
- **Daily study plan** — a prepared core axis + secondary axis + speaking topic for each weekday (e.g. Monday: past tense + work vocabulary + "tell me about your internship")
- **Interview mode** — `/interview` turns the tutor into an IT hiring manager asking one question at a time
- **Session timer & auto report** — `/end` produces a Markdown session report (duration, corrections, new words, level) and sends it as a file
- **Ask in Arabic** — type a question in Arabic about a word's meaning or pronunciation and get a simple explanation with syllable breakdown
- **Configurable voices** — clear English + Saudi Arabic neural TTS voices, adjustable speed for learners

## Architecture

```
Telegram voice note
      │
      ▼
Gemini (gemini-3.5-flash-lite)          ← transcription + tutor brain in one call, strict JSON output
      │   system prompt injects: level, today's axes/topic,
      │   repeated error categories, recent corrections, mode
      ▼
Edge TTS (en-US-BrianNeural)            ← spoken English reply, generated in parallel
      │
      ▼
Telegram voice + structured text card
```

- **Single-file Python** (`bot.py`, ~700 lines), standard library only except `edge-tts`
- **No framework, no database** — Telegram Bot API via long polling with `urllib`; state persisted in a local `state.json` (errors, vocabulary, level, sessions)
- **Structured LLM output** — the model must reply in a fixed JSON schema (spoken reply, correction, Arabic reason, error category, new word, per-skill scores), parsed defensively with a plain-text fallback
- **Single-owner bot** — the first chat to message it becomes the owner; all other chats are ignored

## Setup

1. Create a bot with [@BotFather](https://t.me/BotFather) and copy the token.
2. Get a free API key from [Google AI Studio](https://aistudio.google.com/apikey).
3. Clone and configure:

```bash
git clone https://github.com/7mood-xz/english-voice-tutor-bot.git
cd english-voice-tutor-bot
cp .env.example .env   # fill in TELEGRAM_BOT_TOKEN and GEMINI_API_KEY
pip install -r requirements.txt
python bot.py
```

On Windows, `run.bat` installs the dependency and starts the bot.

> ⚠️ Never commit your `.env`. It is already covered by `.gitignore`. Run only one instance per bot token.

### Configuration (`.env`)

| Variable | Default | Purpose |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | — | Bot token from BotFather (required) |
| `GEMINI_API_KEY` | — | Gemini API key (required) |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | Transcription + tutor model |
| `TTS_VOICE_EN` | `en-US-BrianNeural` | English voice |
| `TTS_VOICE_AR` | `ar-SA-HamedNeural` | Arabic explanation voice |
| `TTS_ARABIC` | `0` | Speak the Arabic correction (`1` to enable; off by default — Arabic voice quality) |
| `TTS_RATE` | `-5%` | Speech rate (comfortable pace for B1) |

## Commands

Just send a voice note to start talking. Commands are extras:

| Command | What it does |
|---|---|
| `/today` | Today's core/secondary axes + prepared topic, starts the session timer |
| `/words` | Today's 5 new words |
| `/review` | Words due for spaced review |
| `/interview` | Interview mode (IT hiring manager) |
| `/normal` | Back to tutor mode |
| `/level` | Current level + per-skill scores |
| `/errors` | Your most repeated error categories |
| `/end` | End session: duration + auto-generated report file |
| `/report` | Generate a report anytime |
| `/reset` | Clear conversation history |
| `/streak` | Consecutive study days |
| `/leveltest` | Weekly level test: fresh questions every run, per-skill scores + CEFR, compared with last week |
| `/shadow` | Shadowing round: listen, repeat, pronunciation score + fix |
| `/cancel` | Cancel the running test/round |

## Version history

Built iteratively from daily use — each version came from real feedback during practice sessions:

- **v1** — First working loop: Telegram voice → Whisper → LLM → TTS voice reply.
- **v2** — Reliability fixes: model fallback after Groq free-tier limits and a retired model returning 404; `GROQ_MODEL` moved to `.env`.
- **v3** — Session log (`session-log.md`) and `/report` so progress could be reviewed outside Telegram.
- **v4** — Structured corrections in a fixed order (said → correct → reason → reply) after feedback that corrections felt jumbled; typed Arabic questions about word meaning/pronunciation.
- **v5** — Error memory with categories, 5-words-a-day vocabulary with spaced review, CEFR level tracking per skill, daily core/secondary study axes with prepared topics, session timer + automatic report on `/end`, interview mode, and clearer configurable EN/AR voices.

- **v6** — Switched from Groq to Gemini after Groq returned 403 from the VPS IP; Gemini handles both transcription and tutoring. Note: Gemini 2.5 models are closed to new users — use `gemini-3.5-flash-lite`.
- **v7** — Speed and comfort: text reply sent first (no waiting for TTS), parallel voice generation, single Gemini call for voice turns, minimal thinking, retry on 429/5xx, natural Brian voice, Arabic correction written in Arabic script only and shown as text (Arabic TTS off by default), no session timer in replies, warmer private-teacher prompt (one correction, short reply, one easy question). Deployed 24/7 on a Hetzner VPS behind systemd.

- **v8** — `/streak`: consecutive study days, recorded when a session ends with `/end`.
- **v9** — Correction quality: correct only real errors (no invented corrections, full meaning preserved), useful new words only (no random word per reply), natural 3-5 sentence spoken replies, topic variety with no repeated questions, writing vs voice vs Arabic-question input modes, readable session report with duration capped at 3 hours.
- **v10** — Weekly `/leveltest` (12 fresh items: grammar/vocab MCQ, writing, listening, speaking, shadowing; per-skill scores incl. listening, CEFR estimate, week-over-week comparison), `/shadow` pronunciation rounds with per-sentence scoring, `/today` daily plan (25 min conversation + 10 shadowing + 10 word review with live checkboxes), structured correction explanations (why -> better -> word differences).
- **v11** — Automatic timed `/today` phases (conversation → shadowing → review → report), repeat-the-correction by voice, and separate pronunciation and grammar errors.
- **v12** — Fresh daily topics, short mini-lessons, level scores frozen between weekly tests, and more natural B1 conversation.
- **v13** — Strict repeat comparison, so a different sentence is not accepted as a correct repeat; pronunciation feedback shows how the word was said versus the correct CAPS-stress form.
- **v14** — Chat memory for recent messages, reply-to-old-message context for text and voice, a non-blocking repeat queue, `/memory`, and stronger Gemini retry handling.

## Roadmap

- [x] Deploy on a small VPS (24/7, no laptop needed) with systemd
- [ ] Weekly progress summary chart from session reports
- [ ] Pronunciation scoring against reference audio
- [ ] Multi-learner support (per-chat state) for language institutes
- [ ] Configurable learner profile (native language, target level, field) instead of a fixed prompt

## License

MIT — see [LICENSE](LICENSE).
