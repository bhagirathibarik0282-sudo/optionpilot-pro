# Clean Master V3 Worker (`v2_FINAL`) — Quick Setup

## 1. Upload to GitHub Web (`optionpilot-pro`)
- Replace/upload the `master_v3_worker/` folder (`config.py`, `db.py`, `strategy.py`, `main.py`, `requirements.txt`, `Procfile`).
- Railway Root Directory = `master_v3_worker`.

## 2. Railway Variables (already set + optional new ones)
- Required: `EXECUTION_MODE=PAPER`, `DATABASE_URL`, `KITE_API_KEY`, `KITE_API_SECRET`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`
- Optional:
  - `PUBLIC_BASE_URL` = `https://<your-railway-domain>` *(adds clickable EOD link in 3:20 PM Telegram summary)*
  - `MAX_DAILY_LOSS_INR` = `3500` *(default)*
  - `SENSEX_LOTS` = `1`, `NIFTY_LOTS` = `1` *(default; lot sizes auto-read from Kite daily!)*

## 3. Enable 1-Tap 8:50 AM Kite Login (One-Time Setting)
- Open **Zerodha Kite Developer Console → Your App → Redirect URL** and set:
  `https://<your-railway-domain>/kite/callback`
- Every morning at **08:50 AM IST**, Telegram sends a 1-tap login link → tap → login → auto-connected!
- Commands: `/status`, `/login`, `/eod`, `/pause`, `/resume`, `/kill`, `/token <req_token>`.
