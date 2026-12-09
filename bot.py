"""Entrypoint: builds the python-telegram-bot application and runs it.

Two modes (env MODE):
- webhook (default, for Render): an aiohttp server with
  POST /telegram (Telegram webhook) and GET /health (Render health check).
  The bot sets its webhook to WEBHOOK_URL + "/telegram" on startup.
- polling: long polling, for local development.
"""

import asyncio
import logging

from aiohttp import web
from telegram import Update
from telegram.ext import Application
from telegram.request import HTTPXRequest

from config import load_config
from database import Database
from handlers import register_handlers

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
log = logging.getLogger(__name__)


def build_application(cfg, db) -> Application:
    async def post_init(application: Application) -> None:
        await db.init()

    app = (
        Application.builder()
        .token(cfg.bot_token)
        .request(
            HTTPXRequest(
                connection_pool_size=8,
                connect_timeout=30.0,
                read_timeout=30.0,
                write_timeout=30.0,
                pool_timeout=30.0,
            )
        )
        .post_init(post_init)
        .build()
    )
    app.bot_data["cfg"] = cfg
    app.bot_data["db"] = db
    register_handlers(app)
    return app


async def run_webhook(app: Application, cfg, db: Database) -> None:
    """Serve Telegram updates on /telegram and a health check on /health."""

    async def handle_update(request: web.Request) -> web.Response:
        data = await request.json()
        update = Update.de_json(data, app.bot)
        await app.process_update(update)
        return web.Response(text="ok")

    async def health(request: web.Request) -> web.Response:
        return web.json_response({"status": "ok"})

    async def on_startup(web_app: web.Application) -> None:
        await app.initialize()
        await app.start()
        url = f"{cfg.webhook_url}/telegram"
        await app.bot.set_webhook(url, drop_pending_updates=True)
        me = await app.bot.get_me()
        log.info("Webhook set to %s for @%s", url, me.username)

    async def on_cleanup(web_app: web.Application) -> None:
        await app.bot.delete_webhook()
        await app.stop()
        await app.shutdown()
        await db.close()

    web_app = web.Application()
    web_app.router.add_post("/telegram", handle_update)
    web_app.router.add_get("/", health)
    web_app.router.add_get("/health", health)
    web_app.on_startup.append(on_startup)
    web_app.on_cleanup.append(on_cleanup)

    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", cfg.port)
    await site.start()
    log.info("Listening on 0.0.0.0:%d (webhook mode)", cfg.port)
    await asyncio.Event().wait()


def main() -> None:
    cfg = load_config()
    db = Database(cfg.database_path)
    app = build_application(cfg, db)
    if cfg.mode == "polling":
        log.info("Starting in polling mode (local dev)")
        app.run_polling(drop_pending_updates=True)
    else:
        asyncio.run(run_webhook(app, cfg, db))


if __name__ == "__main__":
    main()
