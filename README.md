# Running Plan Bot

WhatsApp plan photo → Telegram → Gemini parse → Intervals.icu / Suunto.

- **GitHub** — source of truth  
- **Render.com** — free web service (webhook + `/health`)  
- **Secrets** — set in Render dashboard (never commit keys)

## Phone flow

1. WhatsApp → open plan image → **Share → Telegram → this bot**  
2. Bot replies with parsed workouts and uploads them  
3. After a run syncs to Intervals: `/analyze` for the **most recent** run (or `/analyze YYYY-MM-DD` / `today` / `yesterday` / `monday`)

## Local analysis (no Telegram)

```bash
export INTERVALS_API_KEY=...
export INTERVALS_ATHLETE_ID=...
python3 analyze.py              # most recent run
python3 analyze.py 2026-11-30   # specific date
```  

## Deploy

See **[docs/DEPLOY_RENDER.md](docs/DEPLOY_RENDER.md)**.

## Local

```bash
export TELEGRAM_BOT_TOKEN=...
export GEMINI_API_KEY=...
export INTERVALS_API_KEY=...
export INTERVALS_ATHLETE_ID=your_athlete_id
export RUNNER_NAME="Your Name"
pip install -r requirements.txt
python3 bot_server.py
```
