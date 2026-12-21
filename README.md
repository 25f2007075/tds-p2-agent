# TDS Project 2 Telegram Agent

Plug-and-play Telegram userbot for IITM TDS Project 2 (`@tdsiitmbot`) — handles DM/group monitoring, Agent Relay fragment sharing & auto-submission, `/games` polling, and optional GA6 Night Chart automation.

> Never commit or share your `.env` or `TG_SESSION` — `TG_SESSION` gives full access to your Telegram account.

## 1. What You Need
- Python 3.11+ and [uv](https://docs.astral.sh/uv/)
- `TG_API_ID` & `TG_API_HASH` from [my.telegram.org](https://my.telegram.org) (*API development tools*)
- `LLM_API_KEY` from [Google AI Studio](https://aistudio.google.com/apikey) (or any OpenAI-compatible provider)
- Your P2 group chat ID (`P2_GROUP_ID`)

## 2. Install
```bash
git clone [https://github.com/25f2007075/tds-p2-agent.git](https://github.com/25f2007075/tds-p2-agent.git)
cd tds-p2-agent
uv sync
uv run playwright install chromium
# On Ubuntu/EC2, also run:
uv run playwright install-deps chromium
```

## 3. Generate Your `TG_SESSION`
Run once (enter your phone number + Telegram OTP when prompted):
```bash
uv run python -c '
import asyncio
from telethon import TelegramClient
from telethon.sessions import StringSession

api_id = int(input("TG_API_ID: ").strip())
api_hash = input("TG_API_HASH: ").strip()

async def main():
    async with TelegramClient(StringSession(), api_id, api_hash) as c:
        print("\nTG_SESSION=" + c.session.save())

asyncio.run(main())
'
```

## 4. Fill in `.env`
```bash
cp .env.example .env
nano .env
```
- `TG_API_ID`, `TG_API_HASH`, `TG_SESSION` — from steps 1 & 3
- `LLM_API_KEY` — your API key
- `LLM_BASE_URL` — e.g. `https://generativelanguage.googleapis.com/v1beta/openai/` for Gemini (optional if already set as needed in `config.py`)
- `LLM_MODEL` — optional; leave blank to use the default in `config.py`
- `P2_GROUP_ID` — your Telegram P2 group ID (supergroups start with `-100`)
- `GITHUB_TOKEN`, `GITHUB_REPO`, `GA6_STATUS_URL` — optional, only needed for GA6 Night Chart

## 5. Run
```bash
uv run python agent.py
```
To keep it running 24/7 on a VM (like EC2), run it inside `systemd`, `tmux`, or `screen`.
