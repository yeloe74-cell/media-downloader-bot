"""Configuration for the media downloader bot.

All secrets and tunables come from environment variables.
Copy `.env.example` to `.env` and fill in your values.
Nothing secret is ever hardcoded here.

Tiers (decided by the user — only TWO tiers, no Premium tier)
------------------------------------------------------------
FREE — 0 Ks. Video up to 720P, photo original quality, MP3.
       10 videos/day, 30 photos/day, normal queue, no AI upscale.
PRO  — bought ONLY with Telegram Stars packages (7/30/90 days, one-time).
       Video up to 1080P, photo original, MP3. 300 videos/day,
       1,000 photos/day, highest priority, AI upscale, batch download,
       no ads.

Selling model: 7 / 30 / 90 day packages via Telegram Stars, one-time
purchases. No monthly subscription, no download credits.
Confirmed Stars prices: 7 days = 49, 30 days = 149, 90 days = 399.
"""

import os
from dataclasses import dataclass, field

from dotenv import load_dotenv


@dataclass
class Tier:
    """One access tier and what it may do."""

    key: str
    name: str
    video_limit: int  # videos per day
    photo_limit: int  # photos per day
    max_quality: int  # max video height (360/480/720/1080)
    upscale: bool  # AI upscale to 1080P
    batch: bool  # send several URLs in one message
    priority: bool  # priority download queue
    ads: bool  # may see the ad message after a download


@dataclass
class Package:
    """One Telegram Stars package — buys PRO for N days."""

    key: str
    days: int
    price_stars: int
    tier: str = "pro"


@dataclass
class Config:
    bot_token: str
    mode: str = "webhook"  # "webhook" (Render) or "polling" (local dev)
    webhook_url: str = ""  # e.g. https://your-app.onrender.com (no trailing slash)
    port: int = 10000
    # Confirmed Stars prices (user-confirmed, not placeholders).
    stars_price_7_days: int = 49
    stars_price_30_days: int = 149
    stars_price_90_days: int = 399
    # Ad message shown to FREE users after a download. Empty = no ads.
    ad_message: str = ""
    admin_id: int | None = None
    database_path: str = "data/bot.db"
    download_dir: str = "downloads"
    max_file_mb: int = 50  # Telegram Bot API limit for sending files
    max_concurrent_downloads: int = 3
    # Daily quotas (per tier).
    free_video_limit: int = 10
    free_photo_limit: int = 30
    pro_video_limit: int = 300
    pro_photo_limit: int = 1000
    tiers: dict = field(default_factory=dict)
    packages: dict = field(default_factory=dict)

    def tier(self, key: str) -> Tier:
        return self.tiers[key]

    def package(self, key: str) -> Package:
        return self.packages[key]


def load_config() -> Config:
    """Load config from environment (.env file is supported)."""
    load_dotenv()

    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError(
            "BOT_TOKEN is not set. Copy .env.example to .env and paste the "
            "token you got from @BotFather."
        )

    admin_raw = os.getenv("ADMIN_ID", "").strip()
    admin_id = int(admin_raw) if admin_raw.isdigit() else None

    cfg = Config(
        bot_token=token,
        mode=os.getenv("MODE", "webhook").strip().lower(),
        webhook_url=os.getenv("WEBHOOK_URL", "").strip().rstrip("/"),
        port=int(os.getenv("PORT", "10000")),
        stars_price_7_days=int(os.getenv("STARS_PRICE_7_DAYS", "49")),
        stars_price_30_days=int(os.getenv("STARS_PRICE_30_DAYS", "149")),
        stars_price_90_days=int(os.getenv("STARS_PRICE_90_DAYS", "399")),
        ad_message=os.getenv("AD_MESSAGE", "").strip(),
        admin_id=admin_id,
        database_path=os.getenv("DATABASE_PATH", "data/bot.db"),
        download_dir=os.getenv("DOWNLOAD_DIR", "downloads"),
        max_file_mb=int(os.getenv("MAX_FILE_MB", "50")),
        max_concurrent_downloads=int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "3")),
        free_video_limit=int(os.getenv("FREE_VIDEO_LIMIT", "10")),
        free_photo_limit=int(os.getenv("FREE_PHOTO_LIMIT", "30")),
        pro_video_limit=int(os.getenv("PRO_VIDEO_LIMIT", "300")),
        pro_photo_limit=int(os.getenv("PRO_PHOTO_LIMIT", "1000")),
    )

    cfg.tiers = {
        "free": Tier("free", "FREE", cfg.free_video_limit, cfg.free_photo_limit,
                     max_quality=720, upscale=False, batch=False,
                     priority=False, ads=True),
        "pro": Tier("pro", "PRO", cfg.pro_video_limit, cfg.pro_photo_limit,
                    max_quality=1080, upscale=True, batch=True,
                    priority=True, ads=False),
    }

    # Stars packages — one-time purchases that activate PRO.
    cfg.packages = {
        "7": Package("7", 7, cfg.stars_price_7_days),
        "30": Package("30", 30, cfg.stars_price_30_days),
        "90": Package("90", 90, cfg.stars_price_90_days),
    }

    if cfg.mode == "webhook" and not cfg.webhook_url:
        raise RuntimeError(
            "MODE=webhook but WEBHOOK_URL is not set. Set it to your public "
            "URL (e.g. https://your-app.onrender.com) or use MODE=polling."
        )

    return cfg
