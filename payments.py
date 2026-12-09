"""Telegram Stars payments.

Selling model (decided): 7 / 30 / 90 day packages, paid once in Stars.
One-time purchases — no monthly subscription, no download credits.
A successful payment automatically activates PRO for the package
duration and records the payment in SQLite (see /history).

Stars invoices use currency "XTR" and an empty provider_token — that is
how Telegram Stars payments work in the Bot API. No other payment method
(KBZPay etc.) is used anywhere in this bot.
"""

from datetime import datetime, timezone

from telegram import LabeledPrice, Update
from telegram.ext import ContextTypes


async def send_package_invoice(update: Update, context: ContextTypes.DEFAULT_TYPE, package_key: str) -> None:
    """Send a Stars invoice for one package (7 / 30 / 90 days of Pro)."""
    cfg = context.bot_data["cfg"]
    pkg = cfg.package(package_key)
    pro = cfg.tiers["pro"]
    user_id = update.effective_user.id
    await context.bot.send_invoice(
        chat_id=update.effective_chat.id,
        title=f"Pro — {pkg.days} days",
        description=(
            f"Pro access for {pkg.days} days: video up to 1080P, "
            "AI upscale, batch download, highest priority, "
            f"{pro.video_limit} videos/day, {pro.photo_limit} photos/day, "
            "no ads."
        ),
        payload=f"pro_{package_key}_{user_id}",
        provider_token="",  # Stars payments: provider_token must be empty.
        currency="XTR",
        prices=[LabeledPrice(f"Pro {pkg.days} days", pkg.price_stars)],
    )


async def precheckout_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Validate the invoice before Telegram charges the user."""
    query = update.pre_checkout_query
    cfg = context.bot_data["cfg"]
    parts = (query.invoice_payload or "").split("_")
    valid = (
        len(parts) == 3
        and parts[0] == "pro"
        and parts[1] in cfg.packages
        and parts[2] == str(query.from_user.id)
    )
    if not valid:
        await query.answer(ok=False, error_message="This invoice is not valid for you.")
        return
    await query.answer(ok=True)


async def successful_payment_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Auto-activate Pro after a successful Stars payment."""
    payment = update.message.successful_payment
    db = context.bot_data["db"]
    cfg = context.bot_data["cfg"]
    user = update.effective_user

    parts = (payment.invoice_payload or "").split("_")
    package_key = parts[1] if len(parts) >= 2 else None
    if package_key not in cfg.packages:
        await update.message.reply_text(
            "Payment received, but the package could not be recognised. "
            "Please contact support with your payment details."
        )
        return

    pkg = cfg.package(package_key)
    new_until = await db.set_tier(user.id, "pro", pkg.days)
    await db.add_payment(user.id, package_key, "pro", payment.total_amount, new_until)

    until_str = datetime.fromtimestamp(new_until, tz=timezone.utc).strftime("%d %b %Y")
    await update.message.reply_text(
        f"✅ Payment received — {payment.total_amount} ⭐\n\n"
        f"🎉 PRO is now active for {pkg.days} days (until {until_str}).\n"
        "• Video up to 1080P • AI Upscale to 1080P • Batch download\n"
        "• Highest priority • No ads\n\n"
        "Send any YouTube / TikTok link to start downloading.\n"
        "/history shows your payments."
    )
