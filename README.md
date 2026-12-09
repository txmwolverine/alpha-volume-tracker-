# Binance Alpha Volume & Cutoff Telegram Bot

Hosted on **GitHub** and executed automatically in the cloud by **GitHub Actions** (every 15 minutes, no server or open PC required), using only Python's standard library.

## Telegram Commands (Send directly to `@zero0alphabot`)

- `/watch STABLE` (or a `0x...` contract address) — Add a coin to your watchlist and get alerted the moment it becomes tradable.
- `/unwatch XDP` — Remove a finished competition coin.
- `/log XDP 16000 16:00` and `/log XDP 34000 17:00` — Log leaderboard cutoffs. Once two checkpoints are logged, the bot automatically calibrates the cutoff-per-dollar ratio, saves it to `state.json` history, and projects future cutoffs (even for new competitions using your historical average).
- **Send a Leaderboard Screenshot** *(optional caption like `XDP`)* — The bot reads the coin, cutoff number, and timestamp using **Gemini Vision** (if `GEMINI_API_KEY` secret is set) or built-in **Tesseract OCR** (no key required), then asks you to reply `/confirm` (or `yes`) before saving.
- `/confirm` / `/cancel` — Confirm or discard detected screenshot values.
- `/list` — Show your active watchlist and latest checkpoints.
- `/help` — Show available commands.

## Setup

1. Push this folder (`alpha_telegram_bot.py`, `state.json`, `.github/workflows/alpha_notify.yml`) to a GitHub repository.
2. In your GitHub repo: **Settings → Secrets and variables → Actions → Secrets**, add:
   - `TELEGRAM_BOT_TOKEN`
   - `TELEGRAM_CHAT_ID`
3. In **Actions → Binance Alpha Telegram Notifier**, enable workflows (and click **Run workflow** to test immediately).
