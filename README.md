# Media Downloader Bot 📥

A Telegram bot that downloads videos, photos and MP3s from public links
(YouTube, TikTok, Instagram, X and more) and sends them back to the user.

Built with **python-telegram-bot v20+ (async)** and **yt-dlp**. Storage is
**SQLite**. Payments are **Telegram Stars only** — no other payment method
is used anywhere.

## Features

- 📹 Video download in 360P / 480P / 720P / 1080P (inline buttons)
- 📷 Photo download (original quality)
- 🎵 MP3 download (ffmpeg conversion)
- 📦 Batch download — several links in one message (Pro)
- ✨ AI Upscale to 1080P (Pro) — see the honest note below
- 💎 2 tiers: FREE / PRO, with separate daily video & photo quotas
- ⭐ Telegram Stars packages: 7 / 30 / 90 days, one-time purchases with
  automatic Pro activation
- 🧾 Payment history (`/history`)
- 🗄️ SQLite database (users, quotas, payments)

## Plans

| | FREE (0 Ks) | PRO |
|---|---|---|
| Video quality | up to 720P | up to 1080P |
| Photo | Original | Original |
| Audio | MP3 | MP3 |
| Videos / day | 10 | 300 |
| Photos / day | 30 | 1,000 |
| Queue | Normal | Highest priority |
| AI Upscale to 1080P | ❌ | ✅ |
| Batch download | ❌ | ✅ |
| Ads | May see a short ad message | No ads |

Quotas reset every day at 00:00 UTC. A video or MP3 spends the **video**
quota; a photo spends the **photo** quota. If a download fails after the
quota was spent, the quota is refunded.

## Selling model — Stars packages (decided)

Pro is sold as **one-time Telegram Stars packages** (no monthly
subscription, no download credits, no Premium tier):

| Package | Price | What it buys |
|---|---|---|
| 7 days Pro | **49 ⭐** | Pro for 7 days |
| 30 days Pro | **149 ⭐** | Pro for 30 days |
| 90 days Pro | **399 ⭐** | Pro for 90 days |

Buying again while Pro is active **extends** the expiry date.

## AI Upscale — honest note

There is **no real AI upscaler wired in yet** — a real one needs a GPU
server and costs money. What runs today is a **basic ffmpeg upscale**
(lanczos scaling to 1080p height), and the bot labels it exactly that:
captions say "basic upscale", never "AI".

To plug in a real AI upscaler later (e.g. Real-ESRGAN), replace only the
body of `upscale_to_1080()` in `downloader.py`. Its contract is documented
there — input path → 1080p mp4 path. Nothing else needs to change.
If ffmpeg is missing on the server, the bot tells the user plainly that
upscale is not connected instead of pretending it worked.

## Setup

### 1. Create the bot

1. Open [@BotFather](https://t.me/BotFather) → `/newbot` → copy the token.
2. Telegram Stars payments need nothing extra in BotFather — Stars
   invoices work with an empty provider token.

### 2. Run locally

```bash
git clone <your-repo>
cd media-downloader-bot
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
# Edit .env: paste BOT_TOKEN, set MODE=polling
python bot.py
```

ffmpeg: if your system has no ffmpeg, the bot falls back to the static
binary bundled with `imageio-ffmpeg` (installed via requirements.txt),
so MP3 conversion and the basic upscale still work.

### 3. Deploy on Render (free tier)

1. Push this folder to a GitHub repo.
2. In [Render](https://dashboard.render.com/) → New → Web Service →
   pick the repo. `render.yaml` is included, so Render picks up the
   settings automatically.
3. Set the environment variables in the Render dashboard:
   - `BOT_TOKEN` (from BotFather)
   - `WEBHOOK_URL` — your Render URL, e.g. `https://media-downloader-bot.onrender.com`
   - `MODE=webhook`
   - Stars prices and quotas are already set in `render.yaml`; change them
     in the dashboard if you want different values.
4. Deploy. On startup the bot sets its Telegram webhook to
   `WEBHOOK_URL/telegram` and serves a health check at `/health`.

> **Render free-tier note:** free web services spin down after 15 minutes
> of no traffic. That is why this bot uses **webhooks** (not polling):
> Telegram wakes the service with a POST to `/telegram` whenever a user
> messages the bot, so it still works — the first message after a sleep
> just takes a few seconds longer. To keep it warm you can ping
> `https://your-app.onrender.com/health` every few minutes with a free
> uptime monitor (e.g. UptimeRobot).

## Commands

| Command | What it does |
|---|---|
| `/start` | Welcome + your plan and quotas left today |
| `/help` | How to use the bot + plan overview |
| `/plan` | Plan comparison + Stars package buttons (7/30/90 days) |
| `/premium` | Your plan status, expiry date, quotas used |
| `/history` | Your Stars payment history |

Just send a link to download — no command needed. Send several links in
one message for a batch download (Pro).

## Ads (Free users)

`AD_MESSAGE` in `.env` is a short text shown to **Free** users after a
download. It is **empty by default** (no ads). Set it to any text to
enable it. Pro users never see ads.

## Files

| File | What it is |
|---|---|
| `bot.py` | Entrypoint: builds the app, webhook server + `/health`, polling mode |
| `config.py` | Env-var config: tiers, Stars packages, quotas, prices |
| `database.py` | SQLite (aiosqlite): users, tier quotas, payments |
| `downloader.py` | yt-dlp downloads, MP3 conversion, thumbnail/photo, basic upscale |
| `handlers.py` | Commands, link detection, quality buttons, batch, ads |
| `payments.py` | Stars invoices, pre-checkout, auto-activation on payment |
| `requirements.txt` | Python dependencies |
| `.env.example` | All settings with defaults — copy to `.env` |
| `render.yaml` / `Procfile` | Render free-tier deployment |
| `README.md` | This file |

## Limits to know

- Telegram bots cannot send files bigger than **50 MB** (`MAX_FILE_MB`).
  The bot rejects oversized files and suggests a lower quality.
- yt-dlp works without an account for public videos. Some sites may
  block downloads occasionally (rate limits, login walls) — the bot
  reports failures honestly and refunds the quota.
- Render free RAM is 512 MB; very long videos may fail to convert.
