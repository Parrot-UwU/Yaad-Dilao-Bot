# Yaad Dilao

A Telegram bot that remembers yearly dates (birthdays, anniversaries) and reminds you in time. The interface is Hinglish and almost entirely tap-buttons.

<!-- Add a screenshot of the bot chat here -->

## Features
- Add events with buttons; typing only for names and notes.
- Reminders on the day and in advance, daily **digest**, snooze, quiet hours, pin and tags.
- **AI-written wishes** (Gemini) in your chosen language.
- Per-user timezone, restricted to allowed Telegram IDs.
- Weekly **CSV backup** sent in chat, and an Import button (`import-builder.html` helps prepare the text).
- Local SQLite for development, Supabase Postgres in production.

## Tech
Python, python-telegram-bot (job queue), httpx, SQLite or PostgreSQL (psycopg2), Gemini API. Deployed on Render, kept awake with an uptime monitor.

## Run it
```bash
pip install -r requirements.txt
cp .env.example .env     # fill in BOT_TOKEN and optional keys
python bot.py
```
Create the bot with [@BotFather](https://t.me/BotFather). Send `/id` to the bot to get your Telegram ID for `ALLOWED_IDS`.

## Deploy (Render)
Build: `pip install -r requirements.txt`, Start: `python bot.py`. Set `BOT_TOKEN`, `GEMINI_API_KEY`, `DATABASE_URL`, `ALLOWED_IDS`, `PYTHON_VERSION=3.12.7` as environment variables. Never upload `.env`.

## About
Built by **Ansh**, founder of [Ansh Infotech](https://anshinfotech.odoo.com), a laptop and PC repair shop in Ghaziabad. I design the product, test it on real devices and make the decisions; AI coding tools help me write the code.

<!-- CHECK: draft text, edit so it is true for you -->
## Why I built it
I kept forgetting family birthdays. A bot in an app I already use all day works better than a calendar I never open.

## Disclaimer
This project is provided "as is", without warranty of any kind. It is made by an individual for learning and personal use. If anything goes wrong, including bugs, data loss, device or account problems, or misuse, the author is not responsible. Use it at your own risk and keep backups of anything important.
