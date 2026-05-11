# Solana Vanity Wallet Telegram Bot

Telegram bot that grinds Solana vanity wallets using multiprocessing across all available CPU cores.

## Commands

| Command | Description |
|---|---|
| `/start` | Show help |
| `/grind <prefix>` | Find address starting with prefix |
| `/grind <prefix> <suffix>` | Match both prefix and suffix |
| `/status` | Check current job progress |
| `/cancel` | Stop the current grind |

## Local Setup

1. Get a bot token from [@BotFather](https://t.me/BotFather) — send `/newbot` and follow prompts
2. Install deps:
   ```
   pip install -r requirements.txt
   ```
3. Create `.env`:
   ```
   TELEGRAM_BOT_TOKEN=your_token_here
   ```
4. Run:
   ```
   python bot.py
   ```

## Deploy to Railway

1. Push this folder to a GitHub repo
2. Create a new project on [railway.app](https://railway.app) and connect the repo
3. Add environment variables in the Railway dashboard:

| Variable | Required | Description |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | Yes | Bot token from BotFather |
| `ALLOWED_USER_IDS` | No | Comma-separated Telegram user IDs (empty = open access) |
| `MAX_WORKERS` | No | Override CPU worker count (default: auto-detect) |
| `JOB_TIMEOUT_SECONDS` | No | Max grind time per job in seconds (default: 3600) |

4. Deploy — Railway picks up the Dockerfile automatically via `railway.toml`

To find your Telegram user ID, message [@userinfobot](https://t.me/userinfobot).

## Notes

- Only base58 characters are valid in patterns (no `0`, `O`, `I`, `l`)
- Max combined pattern length: 8 characters
- Each additional character roughly 58x the search time
- Railway free tier has limited CPU — set `ALLOWED_USER_IDS` to avoid abuse
- Keypairs are sent over Telegram — import and transfer funds to a fresh wallet immediately
