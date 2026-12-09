"""Telegram handlers: commands, URL detection, quality buttons, batch, ads.

Flow
----
1. User sends a link -> bot checks the daily quota, fetches the video info
   with yt-dlp and shows quality buttons (360/480/720, +1080 for Pro,
   MP3, Photo, and Upscale for Pro).
2. User taps a button -> quota is spent, the file is downloaded with
   yt-dlp, sent back, and the temp files are deleted.
3. Free users see the optional ad message (env AD_MESSAGE) after a
   download. Pro users never see ads.

Quotas: a video or MP3 spends the video quota, a photo spends the photo
quota. If a download fails after the quota was spent, it is refunded.

Tiers: only FREE and PRO. Pro is bought with Telegram Stars packages
(7 / 30 / 90 days, one-time). There is no Premium tier and no credit system.
"""

import logging
import os
import uuid
from datetime import datetime, timezone

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    PreCheckoutQueryHandler,
    filters,
)

from downloader import (
    URL_RE,
    DownloadFailed,
    UpscaleUnavailable,
    cleanup,
    detect_platform,
    download_image_url,
    download_media,
    download_thumbnail,
    extract_info,
    extract_youtube_post_images,
    has_video,
    is_image_url,
    make_job_dir,
    upscale_to_1080,
)
from payments import (
    precheckout_handler,
    send_package_invoice,
    successful_payment_handler,
)

log = logging.getLogger(__name__)

# Pending downloads: job_id -> job dict. Jobs are single-use (popped on tap)
# so a double-tap cannot charge the quota twice.
JOBS: dict[str, dict] = {}
BATCHES: dict[str, dict] = {}

MAX_BATCH_URLS = 5
VIDEO_QUALITIES = ["360", "480", "720", "1080"]


# ----------------------------------------------------------------------
# small helpers
# ----------------------------------------------------------------------

def _cfg(context):
    return context.bot_data["cfg"]


def _db(context):
    return context.bot_data["db"]


def _fmt_date(ts: int | None) -> str:
    if not ts:
        return "—"
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%d %b %Y")


def _short(text: str, limit: int = 200) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _mb(path: str) -> float:
    return os.path.getsize(path) / (1024 * 1024)


def _quality_keyboard(tier, video: bool, thumb: bool, is_image: bool):
    """Buttons for one link, honouring the tier's max quality."""
    rows: list[list[InlineKeyboardButton]] = []
    if is_image:
        rows.append([InlineKeyboardButton("📷 Download Photo", callback_data="DL_PHOTO")])
        return InlineKeyboardMarkup(rows)
    if video:
        row: list[InlineKeyboardButton] = []
        for q in VIDEO_QUALITIES:
            if int(q) <= tier.max_quality:
                row.append(InlineKeyboardButton(f"{q}P", callback_data=f"DL_{q}"))
            if len(row) == 2:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        row = [InlineKeyboardButton("🎵 MP3", callback_data="DL_MP3")]
        if thumb:
            row.append(InlineKeyboardButton("📷 Photo", callback_data="DL_PHOTO"))
        rows.append(row)
        if tier.upscale:
            rows.append(
                [InlineKeyboardButton("✨ AI Upscale to 1080P", callback_data="DL_UP")]
            )
    else:
        rows.append([InlineKeyboardButton("🎵 MP3", callback_data="DL_MP3")])
        if thumb:
            rows.append([InlineKeyboardButton("📷 Photo", callback_data="DL_PHOTO")])
    return InlineKeyboardMarkup(rows)


async def _send_ad_if_free(context, chat_id: int, tier) -> None:
    """Free users may see a short ad after a download (env AD_MESSAGE)."""
    cfg = _cfg(context)
    if tier.ads and cfg.ad_message:
        await context.bot.send_message(chat_id=chat_id, text=cfg.ad_message)


def _quota_text(user: dict, tier) -> str:
    return (
        f"🎬 Videos today: {user['videos_today']}/{tier.video_limit}\n"
        f"📷 Photos today: {user['photos_today']}/{tier.photo_limit}"
    )


# ----------------------------------------------------------------------
# commands
# ----------------------------------------------------------------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    db = _db(context)
    cfg = _cfg(context)
    u = await db.fresh_user(user.id, user.username)
    tier = cfg.tier(u["tier"])
    until = _fmt_date(u["tier_until"]) if u["tier"] != "free" else "—"
    await update.message.reply_text(
        f"👋 Hi {user.first_name or ''}! I download videos, photos and MP3s "
        "from public links — YouTube, TikTok, Instagram, X and more.\n\n"
        f"Your plan: *{tier.name}*"
        + (f" (until {until})" if u["tier"] != "free" else "")
        + "\n"
        + _quota_text(u, tier)
        + "\n\n"
        "Just send me a link and pick a quality.\n"
        "/plan — see plans & buy Pro with ⭐\n"
        "/premium — your plan status\n"
        "/history — your payments\n"
        "/help — how to use me",
        parse_mode="Markdown",
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    cfg = _cfg(context)
    free = cfg.tiers["free"]
    pro = cfg.tiers["pro"]
    await update.message.reply_text(
        "📥 *How to use me*\n\n"
        "1. Send a public video/photo link (YouTube, TikTok, Instagram, X…).\n"
        "2. Pick a quality: 360P / 480P / 720P"
        + (" / 1080P" if pro.max_quality >= 1080 else "")
        + ", MP3 or Photo.\n"
        "3. I download it and send it back to you.\n\n"
        "📊 *Plans*\n"
        f"FREE — video up to {free.max_quality}P, {free.video_limit} videos/day, "
        f"{free.photo_limit} photos/day.\n"
        f"PRO — video up to {pro.max_quality}P, AI upscale, batch "
        f"download, highest priority, {pro.video_limit} videos/day, "
        f"{pro.photo_limit} photos/day, no ads.\n\n"
        "⭐ Pro is sold as one-time Stars packages: 7 / 30 / 90 days. "
        "See /plan to buy. MP3 downloads count towards your video quota.",
        parse_mode="Markdown",
    )


async def plan_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    cfg = _cfg(context)
    free, pro = cfg.tiers["free"], cfg.tiers["pro"]
    text = (
        "💎 *Plans*\n\n"
        f"*FREE — 0 Ks*\n"
        f"• Video up to {free.max_quality}P • Photo original • MP3\n"
        f"• {free.video_limit} videos/day • {free.photo_limit} photos/day\n"
        "• Normal queue • No AI upscale • No batch download\n\n"
        f"*PRO*\n"
        f"• Video up to {pro.max_quality}P • Photo original • MP3\n"
        f"• {pro.video_limit} videos/day • {pro.photo_limit} photos/day\n"
        "• Highest priority • AI Upscale to 1080P • Batch download • No ads\n\n"
        "⭐ *Buy Pro (one-time, Telegram Stars):*"
    )
    keyboard = [
        [InlineKeyboardButton(
            f"⭐ {pkg.days} days — {pkg.price_stars} Stars",
            callback_data=f"buy:{key}",
        )]
        for key, pkg in cfg.packages.items()
    ]
    await update.message.reply_text(
        text, parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def premium_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    db = _db(context)
    cfg = _cfg(context)
    u = await db.fresh_user(user.id, user.username)
    tier = cfg.tier(u["tier"])
    if u["tier"] == "free":
        await update.message.reply_text(
            "You are on the *FREE* plan.\n" + _quota_text(u, tier) +
            "\n\nUpgrade with /plan — Pro starts at "
            f"{cfg.packages['7'].price_stars} ⭐ for 7 days.",
            parse_mode="Markdown",
        )
        return
    await update.message.reply_text(
        f"💎 Your plan: *{tier.name}*\n"
        f"Valid until: {_fmt_date(u['tier_until'])}\n"
        + _quota_text(u, tier),
        parse_mode="Markdown",
    )


async def history_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    db = _db(context)
    rows = await db.payment_history(user.id, limit=10)
    if not rows:
        await update.message.reply_text(
            "🧾 No payments yet.\nBuy Pro with /plan — payments made "
            "with Telegram Stars will show up here."
        )
        return
    lines = ["🧾 *Payment history*\n"]
    for r in rows:
        date = _fmt_date(r["payment_date"])
        until = _fmt_date(r["tier_until"])
        lines.append(
            f"• {r['plan']} days {r['tier'].title()} — {r['amount_stars']} ⭐ — "
            f"{date} (valid until {until})"
        )
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


# ----------------------------------------------------------------------
# link handling
# ----------------------------------------------------------------------

async def on_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    urls = URL_RE.findall(message.text or "")
    if not urls:
        await message.reply_text(
            "Send me a public video or photo link (YouTube, TikTok, "
            "Instagram, X…) and I will download it for you. /help"
        )
        return

    user = update.effective_user
    db = _db(context)
    cfg = _cfg(context)
    u = await db.fresh_user(user.id, user.username)
    tier = cfg.tier(u["tier"])

    if len(urls) > 1:
        if not tier.batch:
            await message.reply_text(
                "You sent several links, but batch download is a "
                "Pro feature — I will take the first one only.\n"
                "Upgrade with /plan to download them all at once."
            )
            urls = urls[:1]
        else:
            urls = urls[:MAX_BATCH_URLS]
            await _start_batch(message, context, user, u, tier, urls)
            return

    await _start_single(message, context, user, u, tier, urls[0])


async def _start_single(message, context, user, u, tier, url: str) -> None:
    db = _db(context)
    cfg = _cfg(context)

    if is_image_url(url):
        remaining = await db.quota_remaining(user.id, "photo", tier.photo_limit)
        if remaining <= 0:
            await message.reply_text(
                f"📷 You have used all {tier.photo_limit} photos for today.\n"
                "Your photo quota resets tomorrow (UTC). Upgrade with /plan "
                "for a bigger daily limit."
            )
            return
        job_id = uuid.uuid4().hex[:12]
        JOBS[job_id] = {"user_id": user.id, "url": url, "title": "Photo",
                        "platform": "link", "info": None, "is_image": True}
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("📷 Download Photo", callback_data=f"dl:photo:{job_id}")
        ]])
        await message.reply_text(
            "📷 *Photo link*\nTap to download it in original quality.",
            parse_mode="Markdown", reply_markup=keyboard,
        )
        return

    if "youtu" in url and "/post/" in url:
        # YouTube community post — photos, not a video. yt-dlp cannot
        # read post URLs, so the photos are pulled from the post page.
        # One post costs 1 photo quota, however many photos it has.
        remaining = await db.quota_remaining(user.id, "photo", tier.photo_limit)
        if remaining <= 0:
            await message.reply_text(
                f"📷 You have used all {tier.photo_limit} photos for today.\n"
                "Your photo quota resets tomorrow (UTC). Upgrade with /plan "
                "for a bigger daily limit."
            )
            return
        wait = await message.reply_text("🔍 Reading the post…")
        try:
            images = await extract_youtube_post_images(url)
        except DownloadFailed as exc:
            await wait.edit_text(
                "❌ I could not read this post. It may be private, removed "
                "or unsupported.\n"
                f"Details: {_short(str(exc), 150)}"
            )
            return
        job_id = uuid.uuid4().hex[:12]
        JOBS[job_id] = {"user_id": user.id, "url": url,
                        "title": f"YouTube post — {len(images)} photo(s)",
                        "platform": "YouTube", "info": None, "is_image": False,
                        "image_urls": images}
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton(
                f"📷 Download Photo{'s' if len(images) > 1 else ''} ({len(images)})",
                callback_data=f"dl:photo:{job_id}")
        ]])
        await wait.edit_text(
            f"📷 *YouTube post — {len(images)} photo(s)*\n"
            "Tap to download them in original quality.",
            parse_mode="Markdown", reply_markup=keyboard,
        )
        return

    remaining = await db.quota_remaining(user.id, "video", tier.video_limit)
    if remaining <= 0:
        await message.reply_text(
            f"🎬 You have used all {tier.video_limit} videos for today.\n"
            "Your video quota resets tomorrow (UTC). Upgrade with /plan "
            "for a bigger daily limit."
        )
        return

    wait = await message.reply_text("🔍 Reading the link…")
    job_dir = make_job_dir(cfg.download_dir)
    try:
        # extract_info only reads metadata — nothing is downloaded here.
        info = await extract_info(url, job_dir, cfg.max_file_mb)
    except DownloadFailed as exc:
        await wait.edit_text(
            "❌ I could not read this link. It may be private, removed, "
            "region-locked or unsupported.\n"
            f"Details: {_short(str(exc), 150)}"
        )
        return
    finally:
        cleanup(job_dir)

    title = info.get("title") or "Video"
    platform = detect_platform(url)
    video = has_video(info)
    thumb = bool(info.get("thumbnail") or info.get("thumbnails"))
    job_id = uuid.uuid4().hex[:12]
    JOBS[job_id] = {"user_id": user.id, "url": url, "title": title,
                    "platform": platform, "info": info, "is_image": False}

    # Store the callback prefix in the button data itself (dl:<kind>:<job>).
    keyboard = _quality_keyboard(tier, video, thumb, is_image=False)
    # Rewrite callback data to include the job id.
    for row in keyboard.inline_keyboard:
        for button in row:
            kind = button.callback_data.replace("DL_", "").lower()
            button.callback_data = f"dl:{kind}:{job_id}"

    duration = info.get("duration")
    dur_text = f" • {int(duration) // 60}:{int(duration) % 60:02d}" if duration else ""
    await wait.edit_text(
        f"🎬 *{_short(title)}*\n"
        f"{platform}{dur_text}\n\n"
        f"Pick a quality ({tier.name} plan — up to {tier.max_quality}P):",
        parse_mode="Markdown", reply_markup=keyboard,
    )


async def _start_batch(message, context, user, u, tier, urls: list[str]) -> None:
    """Pro: several links in one message, one quality choice for all."""
    cfg = _cfg(context)
    db = _db(context)
    remaining = await db.quota_remaining(user.id, "video", tier.video_limit)
    if remaining <= 0:
        await message.reply_text(
            f"🎬 You have used all {tier.video_limit} videos for today.\n"
            "Your video quota resets tomorrow (UTC)."
        )
        return

    group_id = uuid.uuid4().hex[:12]
    BATCHES[group_id] = {"user_id": user.id, "urls": urls}
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"{q}P", callback_data=f"b:{q}:{group_id}")
         for q in VIDEO_QUALITIES if int(q) <= tier.max_quality],
        [InlineKeyboardButton("🎵 MP3 (all)", callback_data=f"b:mp3:{group_id}")],
    ])
    await message.reply_text(
        f"📦 *Batch download — {len(urls)} links*\n"
        f"Video quota left today: {remaining}.\n"
        "Pick one quality — it applies to all of them:",
        parse_mode="Markdown", reply_markup=keyboard,
    )


# ----------------------------------------------------------------------
# callbacks
# ----------------------------------------------------------------------

async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    data = query.data or ""
    if data.startswith("buy:"):
        await query.answer()
        await send_package_invoice(update, context, data.split(":")[1])
    elif data.startswith("dl:"):
        await _on_download_choice(update, context)
    elif data.startswith("b:"):
        await _on_batch_choice(update, context)
    else:
        await query.answer("Unknown button — send the link again.")


async def _on_download_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    _, kind, job_id = query.data.split(":")
    job = JOBS.pop(job_id, None)
    user = update.effective_user
    if job is None or job["user_id"] != user.id:
        await query.answer("This link expired — please send it again.", show_alert=True)
        return
    await query.answer()

    db = _db(context)
    cfg = _cfg(context)
    u = await db.fresh_user(user.id, user.username)
    tier = cfg.tier(u["tier"])

    # Tier gates (also enforced server-side, not just by hiding buttons).
    if kind.isdigit() and int(kind) > tier.max_quality:
        await query.edit_message_text(
            f"⚠️ {kind}P is not included in your {tier.name} plan "
            f"(max {tier.max_quality}P).\nUpgrade with /plan for 1080P."
        )
        return
    if kind == "up" and not tier.upscale:
        await query.edit_message_text(
            "✨ AI Upscale is a Pro feature.\n"
            "Upgrade with /plan to upscale videos to 1080P."
        )
        return

    quota_kind = "photo" if kind == "photo" else "video"
    limit = tier.photo_limit if quota_kind == "photo" else tier.video_limit
    allowed, remaining = await db.use_quota(user.id, quota_kind, limit)
    if not allowed:
        await query.edit_message_text(
            f"⛔ Your daily {quota_kind} quota is used up "
            f"({limit}/{limit} today).\n"
            "It resets tomorrow (UTC). Upgrade with /plan for more."
        )
        return

    job_dir = make_job_dir(cfg.download_dir)
    try:
        await query.edit_message_text("⬇️ Downloading…")
        url, title, info = job["url"], job["title"], job["info"]
        priority = tier.priority

        if kind == "photo":
            if job.get("image_urls"):
                # YouTube community post: several photos, 1 photo quota.
                paths = []
                for img_url in job["image_urls"][:10]:
                    paths.append(await download_image_url(img_url, job_dir))
                for i, path in enumerate(paths):
                    await _check_size(path, cfg)
                    with open(path, "rb") as f:
                        await context.bot.send_photo(
                            chat_id=query.message.chat_id, photo=f,
                            filename=os.path.basename(path),
                            caption=f"📷 {_short(title)} ({i + 1}/{len(paths)})"
                            if i == 0 else None,
                        )
            elif job["is_image"]:
                path = await download_image_url(url, job_dir)
                await _check_size(path, cfg)
                with open(path, "rb") as f:
                    await context.bot.send_photo(
                        chat_id=query.message.chat_id, photo=f,
                        filename=os.path.basename(path),
                        caption=f"📷 {_short(title)}",
                    )
            else:
                path = await download_thumbnail(info, job_dir)
                if path is None:
                    raise DownloadFailed("No photo found for this link.")
                await _check_size(path, cfg)
                with open(path, "rb") as f:
                    await context.bot.send_photo(
                        chat_id=query.message.chat_id, photo=f,
                        filename=os.path.basename(path),
                        caption=f"📷 {_short(title)}",
                    )
        elif kind == "mp3":
            path = await download_media(url, "mp3", job_dir, cfg.max_file_mb, priority)
            await _check_size(path, cfg)
            with open(path, "rb") as f:
                await context.bot.send_audio(
                    chat_id=query.message.chat_id, audio=f,
                    filename=os.path.basename(path),
                    caption=f"🎵 {_short(title)}", title=_short(title, 100),
                )
        elif kind == "up":
            # Download the best source we have (up to 720P, else best
            # available), then upscale it to 1080P.
            src = await download_media(url, "upsrc", job_dir, cfg.max_file_mb, priority)
            await query.edit_message_text("✨ Upscaling to 1080P… (basic upscale)")
            path = await upscale_to_1080(src, job_dir)
            await _check_size(path, cfg)
            with open(path, "rb") as f:
                await context.bot.send_video(
                    chat_id=query.message.chat_id, video=f,
                    filename=os.path.basename(path),
                    caption=f"🎬 {_short(title)}\n⬆️ Upscaled to 1080P (basic upscale)",
                    supports_streaming=True,
                )
        else:  # video quality
            path = await download_media(url, kind, job_dir, cfg.max_file_mb, priority)
            await _check_size(path, cfg)
            with open(path, "rb") as f:
                await context.bot.send_video(
                    chat_id=query.message.chat_id, video=f,
                    filename=os.path.basename(path),
                    caption=f"🎬 {_short(title)}\n📺 {kind}P • {_mb(path):.1f} MB",
                    supports_streaming=True,
                )

        await query.edit_message_text(
            f"✅ Done — {_short(title)}\n"
            f"{quota_kind.title()} quota left today: {remaining}"
        )
        await _send_ad_if_free(context, query.message.chat_id, tier)
    except UpscaleUnavailable as exc:
        await db.refund_quota(user.id, quota_kind)
        await query.edit_message_text(f"⚠️ {exc}")
    except (DownloadFailed, OSError) as exc:
        await db.refund_quota(user.id, quota_kind)
        await query.edit_message_text(
            "❌ Download failed. Your quota was refunded — send the link "
            f"again to retry.\nDetails: {_short(str(exc), 200)}"
        )
    finally:
        cleanup(job_dir)


async def _on_batch_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    _, kind, group_id = query.data.split(":")
    group = BATCHES.pop(group_id, None)
    user = update.effective_user
    if group is None or group["user_id"] != user.id:
        await query.answer("This batch expired — please send the links again.",
                           show_alert=True)
        return
    await query.answer()

    db = _db(context)
    cfg = _cfg(context)
    u = await db.fresh_user(user.id, user.username)
    tier = cfg.tier(u["tier"])
    if kind.isdigit() and int(kind) > tier.max_quality:
        await query.edit_message_text(
            f"⚠️ {kind}P is not included in your {tier.name} plan."
        )
        return

    urls = group["urls"]
    total = len(urls)
    sent = 0
    await query.edit_message_text(f"📦 Batch download started — 0/{total} done…")
    for index, url in enumerate(urls, start=1):
        allowed, _ = await db.use_quota(user.id, "video", tier.video_limit)
        if not allowed:
            await context.bot.send_message(
                chat_id=query.message.chat_id,
                text=f"⛔ Video quota ran out after {sent}/{total} downloads. "
                     "The rest will have to wait until tomorrow (UTC).",
            )
            break
        job_dir = make_job_dir(cfg.download_dir)
        try:
            info = await extract_info(url, job_dir, cfg.max_file_mb)
            title = info.get("title") or f"Video {index}"
            path = await download_media(url, kind, job_dir, cfg.max_file_mb,
                                        priority=tier.priority)
            await _check_size(path, cfg)
            with open(path, "rb") as f:
                if kind == "mp3":
                    await context.bot.send_audio(
                        chat_id=query.message.chat_id, audio=f,
                        filename=os.path.basename(path),
                        caption=f"🎵 {_short(title)}", title=_short(title, 100),
                    )
                else:
                    await context.bot.send_video(
                        chat_id=query.message.chat_id, video=f,
                        filename=os.path.basename(path),
                        caption=f"🎬 {_short(title)}\n📺 {kind.upper()}",
                        supports_streaming=True,
                    )
            sent += 1
            await query.edit_message_text(
                f"📦 Batch download — {sent}/{total} done…"
            )
        except (DownloadFailed, OSError) as exc:
            await db.refund_quota(user.id, "video")
            await context.bot.send_message(
                chat_id=query.message.chat_id,
                text=f"❌ Failed: {_short(url, 80)}\n{_short(str(exc), 150)}",
            )
        finally:
            cleanup(job_dir)

    await query.edit_message_text(f"✅ Batch done — {sent}/{total} sent.")
    await _send_ad_if_free(context, query.message.chat_id, tier)


async def _check_size(path: str, cfg) -> None:
    """Telegram bots cannot send files bigger than MAX_FILE_MB."""
    if os.path.getsize(path) > cfg.max_file_mb * 1024 * 1024:
        raise DownloadFailed(
            f"This file is over {cfg.max_file_mb} MB, which Telegram does not "
            "let bots send. Try a lower quality."
        )


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.exception("Update caused an error", exc_info=context.error)


def register_handlers(app) -> None:
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("plan", plan_cmd))
    app.add_handler(CommandHandler("premium", premium_cmd))
    app.add_handler(CommandHandler("history", history_cmd))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text_message))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(PreCheckoutQueryHandler(precheckout_handler))
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, successful_payment_handler))
    app.add_error_handler(on_error)
