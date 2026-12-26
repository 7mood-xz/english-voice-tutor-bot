# English Voice Tutor Bot 🎙️

A personal AI English teacher that lives in Telegram. Send a voice note in English — it transcribes you, corrects your mistakes (with the reason explained in Arabic), replies by voice, teaches you a new word, and tracks your level over time. Built by a B1 learner aiming for B2+/C1, for real daily practice — not a demo.

## Features

- **Voice conversation loop** — voice note → speech-to-text → AI tutor → spoken reply (English) + spoken correction explanation (Saudi Arabic)
- **Structured corrections** — what you said / the correct version / why, in a fixed order, max 2 corrections per turn so you are never overwhelmed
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
Groq Whisper (whisper-large-v3-turbo)   ← speech-to-text
      │
      ▼
Groq LLM (openai/gpt-oss-120b)          ← tutor brain, strict JSON output
      │   system prompt injects: level, today's axes/topic,
      │   repeated error categories, recent corrections, mode
      ▼
Edge TTS (en-US-GuyNeural / ar-SA-HamedNeural)  ← spoken reply + Arabic explanation
      │
      ▼
Telegram voice + structured text card
```

- **Single-file Python** (`bot.py`, ~320 lines), standard library only except `edge-tts`
- **No framework, no database** — Telegram Bot API via long polling with `urllib`; state persisted in a local `state.json` (errors, vocabulary, level, sessions)
- **Structured LLM output** — the model must reply in a fixed JSON schema (spoken reply, correction, Arabic reason, error category, new word, per-skill scores), parsed defensively with a plain-text fallback
- **Single-owner bot** — the first chat to message it becomes the owner; all other chats are ignored

## Setup

1. Create a bot with [@BotFather](https://t.me/BotFather) and copy the token.
2. Get a free API key from [Groq](https://console.groq.com).
3. Clone and configure:

```bash
git clone https://github.com/7mood-xz/english-voice-tutor-bot.git
cd english-voice-tutor-bot
cp .env.example .env   # fill in TELEGRAM_BOT_TOKEN and GROQ_API_KEY
pip install -r requirements.txt
python bot.py
```

On Windows, `run.bat` installs the dependency and starts the bot.

> ⚠️ Never commit your `.env`. It is already covered by `.gitignore`. Run only one instance per bot token.

### Configuration (`.env`)

| Variable | Default | Purpose |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | — | Bot token from BotFather (required) |
| `GROQ_API_KEY` | — | Groq API key (required) |
| `GROQ_MODEL` | `openai/gpt-oss-120b` | Tutor LLM |
| `TTS_VOICE_EN` | `en-US-GuyNeural` | English voice |
| `TTS_VOICE_AR` | `ar-SA-HamedNeural` | Arabic explanation voice |
| `TTS_ARABIC` | `1` | Speak the Arabic correction (`0` to disable) |
| `TTS_RATE` | `-10%` | Speech rate (slightly slow = clearer for B1) |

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

## Version history

Built iteratively from daily use — each version came from real feedback during practice sessions:

- **v1** — First working loop: Telegram voice → Whisper → LLM → TTS voice reply.
- **v2** — Reliability fixes: model fallback after Groq free-tier limits and a retired model returning 404; `GROQ_MODEL` moved to `.env`.
- **v3** — Session log (`session-log.md`) and `/report` so progress could be reviewed outside Telegram.
- **v4** — Structured corrections in a fixed order (said → correct → reason → reply) after feedback that corrections felt jumbled; typed Arabic questions about word meaning/pronunciation.
- **v5** — Error memory with categories, 5-words-a-day vocabulary with spaced review, CEFR level tracking per skill, daily core/secondary study axes with prepared topics, session timer + automatic report on `/end`, interview mode, and clearer configurable EN/AR voices.

## Roadmap

- [ ] Deploy on a small VPS (24/7, no laptop needed) with systemd/Docker
- [ ] Weekly progress summary chart from session reports
- [ ] Pronunciation scoring against reference audio
- [ ] Multi-learner support (per-chat state) for language institutes
- [ ] Configurable learner profile (native language, target level, field) instead of a fixed prompt

## License

MIT — see [LICENSE](LICENSE).
