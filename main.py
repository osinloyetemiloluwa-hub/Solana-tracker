"""Single entrypoint: one Render Web Service runs Discord + Telegram + scanner + API.

    python -u main.py

- aiohttp on $PORT: / (homepage), /docs, /health, /api/*, /webhook/helius,
  /telegram/webhook/{secret}
- Discord gateway (bot.py) and Telegram (telegram_bot.py, webhook or polling)
- ONE scanner, ONE outbox; a Postgres advisory lock makes sure only one
  instance runs the bots during deploy overlaps.
"""
import asyncio
import contextlib
import hmac
import html
import signal
import time
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()  # local runs: read .env next to this file (no-op on Render)

from aiohttp import web

import api
from bot import MemeTrackerBot, run_discord_forever
from config import Config

ROOT = Path(__file__).resolve().parent
WEB_DIR = ROOT / "web"

INDEX_HTML = None
DOCS_HTML = None


def _load_pages():
    global INDEX_HTML, DOCS_HTML
    if INDEX_HTML is None:
        INDEX_HTML = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        DOCS_HTML = (WEB_DIR / "docs.html").read_text(encoding="utf-8")


async def _get_pages():
    if INDEX_HTML is None:
        await asyncio.to_thread(_load_pages)


def _discord_cta():
    url = Config.discord_invite_url()
    if not url:
        return '<span class="btn btn-ghost">Discord invite link — set DISCORD_INVITE_URL</span>'
    return f'<a class="btn btn-discord" href="{html.escape(url)}" target="_blank" rel="noopener">➕ Add to Discord</a>'


def _telegram_cta(bot):
    username = getattr(getattr(bot, "telegram", None), "username", "") or ""
    if not username:
        return '<span class="btn btn-ghost">Telegram — not configured yet</span>'
    add = f"https://t.me/{html.escape(username)}?startgroup=true"
    return f'<a class="btn btn-telegram" href="{add}" target="_blank" rel="noopener">➕ Add to Telegram</a>'


def _fill(template: str, bot) -> str:
    username = getattr(getattr(bot, "telegram", None), "username", "") or ""
    telegram_add = f"https://t.me/{html.escape(username)}?startgroup=true" if username else "#"
    values = {
        "{{BRAND}}": html.escape(Config.BRAND_NAME),
        "{{DISCORD_CTA}}": _discord_cta(),
        "{{TELEGRAM_CTA}}": _telegram_cta(bot),
        "{{TELEGRAM_USERNAME}}": html.escape(username),
        "{{TELEGRAM_ADD}}": telegram_add,
        "{{YEAR}}": str(time.gmtime().tm_year),
    }
    for key, value in values.items():
        template = template.replace(key, value)
    return template


async def page_home(request):
    await _get_pages()
    return web.Response(text=_fill(INDEX_HTML, request.app["bot"]), content_type="text/html")


async def page_docs(request):
    await _get_pages()
    return web.Response(text=_fill(DOCS_HTML, request.app["bot"]), content_type="text/html")


async def health(request):
    bot = request.app["bot"]
    telegram = getattr(getattr(bot, "telegram", None), "username", "") or ""
    return web.json_response({
        "status": "ok",
        "service": "solana-meme-tracker",
        "discord": bool(bot.is_ready()) if hasattr(bot, "is_ready") else False,
        "telegram": telegram or None,
        "standby": bool(request.app.get("standby")),
    })


async def webhook_handler(request):
    bot = request.app.get("bot")
    if not bot or not bot.wallet_monitor:
        return web.json_response({"status": "ignored"}, status=200)
    if Config.HELIUS_WEBHOOK_SECRET:
        supplied = request.headers.get("Authorization", "")
        if not hmac.compare_digest(supplied, Config.HELIUS_WEBHOOK_SECRET):
            return web.json_response({"status": "unauthorized"}, status=401)
    try:
        data = await request.json()
        await bot.wallet_monitor.process_webhook(data)
    except Exception as e:
        print(f"Webhook handler error: {type(e).__name__}: {e}")
        return web.json_response({"status": "error"}, status=500)
    return web.json_response({"status": "ok"})


async def telegram_webhook(request):
    bot = request.app.get("bot")
    service = getattr(bot, "telegram", None) if bot else None
    if service is None:
        return web.json_response({"status": "telegram_disabled"}, status=404)
    expected = Config.TELEGRAM_WEBHOOK_SECRET or "hook"
    supplied_path = request.match_info.get("secret", "")
    header_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not hmac.compare_digest(supplied_path, expected):
        return web.json_response({"status": "forbidden"}, status=403)
    if Config.TELEGRAM_WEBHOOK_SECRET and header_secret and not hmac.compare_digest(header_secret, Config.TELEGRAM_WEBHOOK_SECRET):
        return web.json_response({"status": "forbidden"}, status=403)
    try:
        data = await request.json()
        await service.handle_update(data)
    except Exception as e:
        # Log and 200: a non-2xx makes Telegram redeliver the same update repeatedly.
        print(f"Telegram update error: {type(e).__name__}: {e}")
    return web.json_response({"status": "ok"})


async def start_web_server(bot):
    app = web.Application(middlewares=[api.api_middleware])
    app["bot"] = bot
    app["standby"] = False
    api.setup_api(app)
    app.router.add_get("/", page_home)
    app.router.add_get("/docs", page_docs)
    app.router.add_get("/health", health)
    app.router.add_get("/healthz", health)
    app.router.add_post("/webhook/helius", webhook_handler)
    app.router.add_post("/telegram/webhook/{secret}", telegram_webhook)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", Config.PORT)
    await site.start()
    print(f"HTTP server (home, docs, health, API, webhooks) listening on 0.0.0.0:{Config.PORT}")
    return runner, app


async def acquire_singleton_lock(db):
    """Hold a Postgres advisory lock for the process lifetime. Returns the
    connection holding it, or None when another instance already owns it."""
    conn = await db.pool.acquire()
    got = await conn.fetchval("SELECT pg_try_advisory_lock(hashtext('solana-meme-tracker'))")
    if got:
        return conn
    await db.pool.release(conn)
    return None


async def main():
    Config.validate()
    bot = MemeTrackerBot()
    await bot.db.connect()

    lock_conn = await acquire_singleton_lock(bot.db)
    web_runner, app = await start_web_server(bot)
    app["standby"] = lock_conn is None

    while lock_conn is None:
        # Deploy overlap: the previous instance is still shutting down. Serve
        # /health (200, "standby": true) and wait for the lock instead of
        # running a second scanner / gateway.
        print("Another instance holds the singleton lock — standing by…")
        await asyncio.sleep(3)
        lock_conn = await acquire_singleton_lock(bot.db)
    app["standby"] = False

    try:
        await run_discord_forever(bot)
    except asyncio.CancelledError:
        print("Shutdown signal received — closing cleanly")
    finally:
        with contextlib.suppress(Exception):
            await bot.close()
        with contextlib.suppress(Exception):
            await web_runner.cleanup()
        with contextlib.suppress(Exception):
            await bot.db.pool.release(lock_conn)


def _run():
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    task = loop.create_task(main())

    def _cancel(*_args):
        task.cancel()

    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, _cancel)
    try:
        loop.run_until_complete(task)
    except asyncio.CancelledError:
        pass
    finally:
        with contextlib.suppress(Exception):
            pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
            for t in pending:
                t.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        loop.close()


if __name__ == "__main__":
    _run()
