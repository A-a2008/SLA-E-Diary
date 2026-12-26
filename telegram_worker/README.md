# SLA E-Diary Telegram Worker (Option A)

Standalone Linux worker that owns Telegram long-polling, NVIDIA NIM parsing (`nvidia/nemotron-3.5-lightning-30b-a3b`), inline confirmation buttons, local SQLite state (`bot_state.db`), 6:30 PM IST reminder dispatch, and website outbox draining.

No Django installation is required on the worker machine.

## 1. PythonAnywhere (once)
Pull the latest code and reload the web app so `/api/telegram/...` endpoints are live.
No new migrations are required for this upgrade.

## 2. Linux Host Setup
```bash
cd ~/SLA-E-Diary/telegram_worker
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Fill in TELEGRAM_BOT_TOKEN, TELEGRAM_GROUP_CHAT_ID, API_BASE_URL, API_TOKEN, NVIDIA_API_KEY
```

Test in the foreground:
```bash
python bot.py
```

## 3. Run 24/7 with systemd
```bash
sudo cp sla-telegram-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now sla-telegram-bot
sudo journalctl -u sla-telegram-bot -f
```
