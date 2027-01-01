"""Static homepage/docs + shared config helpers."""
import base64
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from config import Config
import main
from render import render_discord

ROOT = Path(__file__).resolve().parent.parent
ALLOWED = {"BRAND", "DISCORD_CTA", "TELEGRAM_CTA", "TELEGRAM_USERNAME", "YEAR", "TELEGRAM_ADD"}


def placeholders(text):
    return set(re.findall(r"\{\{([A-Z_]+)\}\}", text))


def test_static_pages_exist_and_only_use_known_placeholders():
    index = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    docs = (ROOT / "web" / "docs.html").read_text(encoding="utf-8")
    for page in (index, docs):
        assert placeholders(page) <= ALLOWED
        assert page.lstrip().lower().startswith("<!doctype html>")
        assert "{{BRAND}}" in page and "{{YEAR}}" in page
    assert placeholders(index) == {"BRAND", "DISCORD_CTA", "TELEGRAM_CTA", "YEAR"}
    # "how the bot works" + docs links on the homepage
    for needle in ("How it works", 'href="/docs"', "Three steps"):
        assert needle in index, needle
    # docs mentions the real command set and the Telegram command list
    for cmd in ("/setup", "/quiet", "/digest", "/pingrole", "/leaderboard", "/screen", "/call"):
        assert cmd in docs, cmd
    for cmd in ("/start", "/leaderboard", "/digest", "/quiet"):
        assert cmd in docs, cmd


def test_fill_replaces_everything_and_builds_ctas():
    main._load_pages()
    bot = SimpleNamespace(telegram=SimpleNamespace(username="Emmac00LBot"))
    old_invite = Config.DISCORD_INVITE_URL
    Config.DISCORD_INVITE_URL = "https://discord.gg/example"
    try:
        html = main._fill(main.INDEX_HTML, bot)
        docs = main._fill(main.DOCS_HTML, bot)
    finally:
        Config.DISCORD_INVITE_URL = old_invite
    assert "{{" not in html and "{{" not in docs
    assert "https://discord.gg/example" in html and "Add to Discord" in html
    assert "https://t.me/Emmac00LBot?startgroup=true" in html and "Add to Telegram" in html
    assert "https://t.me/Emmac00LBot?startgroup=true" in docs
    # no Telegram configured → no dead link, explicit notice instead
    bare = main._fill(main.INDEX_HTML, SimpleNamespace(telegram=None))
    assert "Telegram — not configured yet" in bare and "startgroup" not in bare


def test_discord_invite_is_built_from_the_bot_token():
    cid = "123456789012345678"
    encoded = base64.urlsafe_b64encode(cid.encode()).decode().rstrip("=")
    old_token, old_invite = Config.DISCORD_TOKEN, Config.DISCORD_INVITE_URL
    try:
        Config.DISCORD_INVITE_URL = ""
        Config.DISCORD_TOKEN = encoded + ".abcdefghijklmnopqrstuvwxyz0123456789"
        assert Config.discord_client_id() == cid
        url = Config.discord_invite_url()
        assert url.startswith("https://discord.com/oauth2/authorize?client_id=" + cid)
        assert "permissions=117760" in url and "applications.commands" in url
        Config.DISCORD_INVITE_URL = "https://discord.gg/custom"
        assert Config.discord_invite_url() == "https://discord.gg/custom"
        Config.DISCORD_TOKEN = "not-a-token"
        Config.DISCORD_INVITE_URL = ""
        assert Config.discord_client_id() == "" and Config.discord_invite_url() == ""
    finally:
        Config.DISCORD_TOKEN, Config.DISCORD_INVITE_URL = old_token, old_invite


@pytest.mark.asyncio
async def test_render_discord_handles_new_alert_kinds():
    coin = {"mint_address": "So11111111111111111111111111111111111111112", "name": "Pepe",
            "symbol": "PEPE", "current_market_cap": 3000, "ath_market_cap": 40000,
            "first_seen_market_cap": 9000}
    rug, view = render_discord("rug", {"coin": coin, "reason": "LP pulled", "ath_market_cap": 40000,
                                       "current_market_cap": 3000, "prev_liquidity": 20000, "new_liquidity": 0,
                                       "caller": {"user_name": "ann", "mc_at_call": 9000}})
    assert "Rug" in rug.footer.text or "rug" in rug.title.lower()
    assert view is not None
    digest, dview = render_discord("digest_fresh", {"items": [
        {"mint_address": coin["mint_address"], "name": "Pepe", "symbol": "PEPE"},
        {"mint_address": coin["mint_address"], "name": "Wif", "symbol": "WIF"},
    ]})
    assert "(2)" in digest.title and dview is None
    test, tview = render_discord("test", {})
    assert "Test" in test.footer.text and tview is None
