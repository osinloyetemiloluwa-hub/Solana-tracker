"""Telegram adapter tests: renderer, service delivery, keyboards, AI helper."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from config import Config
from conftest import FakeOutbox
import telegram_render as tr
from telegram_bot import COMMANDS, HELP_TEXT, TelegramService

MINT = "So11111111111111111111111111111111111111112"
DEV = "7BNaxx6KdUYrjACNQZ9He26NBFoFxujQMAfNLnArLGH5"
FAKE_TOKEN = "123456789:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"


def token(**over):
    data = {
        "mint_address": MINT, "name": "Pepe <b>", "symbol": "PEPE", "program_type": "pumpfun",
        "market_cap": 18000, "liquidity": 6100, "volume_24h": 9000, "volume_1h": 4200,
        "first_seen_market_cap": 15000, "ath_market_cap": 20000, "current_multiple": 1.2,
        "max_multiple": 2.5, "dev_wallet": DEV, "age_seconds": 42, "image_url": None,
    }
    data.update(over)
    return data


def score(**over):
    data = {"score": 78, "label": "high", "band": "high", "reasons": ["Volume is strong"], "note": "Dev sold early."}
    data.update(over)
    return data


def buttons_of(rendered):
    return [url for _label, url in rendered.get("buttons") or []]


def test_render_band_escapes_html_and_has_link_buttons():
    rendered = tr.render_telegram("band", {"token_data": token(), "score_data": score()})
    text = rendered["text"]
    assert "Pepe &lt;b&gt;" in text and "<b>" in text
    assert "HIGH" in text
    urls = buttons_of(rendered)
    assert any(MINT in u and "dexscreener.com" in u for u in urls)
    assert any(MINT in u and "solscan.io" in u for u in urls)
    assert 1 <= len(urls) <= 3


def test_render_every_kind_returns_non_empty_text():
    coin = {"id": 1, "mint_address": MINT, "name": "Pepe", "symbol": "PEPE",
            "current_market_cap": 12000, "ath_market_cap": 40000, "first_seen_market_cap": 8000}
    callout = {"mint_address": MINT, "name": "Pepe", "symbol": "PEPE", "initial_mc": 3000,
               "current_mc": 3300, "mc_unit": "usd", "change_pct": 10.0, "dev_wallet": DEV}
    payloads = {
        "band": {"token_data": token(), "score_data": score(label="medium", score=60)},
        "fresh": {"callout": callout},
        "migration": {"fresh": coin, "token_data": token()},
        "milestone": {"coin": coin, "multiplier": 5.0, "price": 0.01, "market_cap": 50000,
                      "caller": {"user_name": "ann", "mc_at_call": 9000}},
        "wallet_dev": {"wallet_address": DEV, "label": "Alpha", "token_data": token()},
        "wallet_buy": {"event": {"mint": MINT, "name": "Pepe", "symbol": "PEPE"}, "recent": [],
                       "market": {"market_cap": 12000}, "signal": "STRONG", "wallet_count": 3,
                       "reasons": ["3 tracked wallets bought"]},
        "rug": {"coin": coin, "reason": "Liquidity pulled: $20,000 → $0 (−100%)", "prev_liquidity": 20000,
                "new_liquidity": 0, "ath_market_cap": 40000, "current_market_cap": 3000,
                "caller": {"user_name": "ann", "mc_at_call": 9000}},
        "digest_fresh": {"items": [callout, {**callout, "name": "Wif"}]},
        "test": {},
    }
    for kind, payload in payloads.items():
        rendered = tr.render_telegram(kind, payload)
        assert isinstance(rendered.get("text"), str) and rendered["text"].strip(), kind
        assert len(rendered["text"]) <= tr.TELEGRAM_TEXT_LIMIT + 200, kind


def test_render_milestone_includes_caller_and_rug_is_red_flag():
    coin = {"mint_address": MINT, "name": "Pepe", "symbol": "PEPE", "current_market_cap": 50000}
    ms = tr.render_telegram("milestone", {"coin": coin, "multiplier": 5.0, "price": 0.01,
                                          "market_cap": 50000, "caller": {"user_name": "ann", "mc_at_call": 9000}})
    assert "5x" in ms["text"] and "ann" in ms["text"] and "$9.0k" in ms["text"]
    rug = tr.render_telegram("rug", {"coin": coin, "reason": "Collapsed 92% from its all-time high",
                                     "ath_market_cap": 40000, "current_market_cap": 3000})
    assert "⚠️" in rug["text"] or "RUG" in rug["text"].upper()
    assert "92%" in rug["text"]


def test_render_digest_lists_every_item():
    callout = {"mint_address": MINT, "name": "Pepe", "symbol": "PEPE", "initial_mc": 3000,
               "current_mc": 3300, "mc_unit": "usd", "change_pct": 10.0}
    rendered = tr.render_telegram("digest_fresh", {"items": [callout, callout]})
    assert rendered["text"].count("Pepe") >= 2 and "(2)" in rendered["text"]
    assert len(buttons_of(rendered)) <= 3


def make_service():
    Config.TELEGRAM_BOT_TOKEN = FAKE_TOKEN
    db = SimpleNamespace(
        last_sent_message_id=AsyncMock(return_value=None),
        ensure_telegram_target=AsyncMock(return_value=9),
        get_guild_settings=AsyncMock(return_value={"alert_channel_id": None}),
        enable_target_alerts=AsyncMock(), apply_preset=AsyncMock(),
        update_target_prefs=AsyncMock(), set_launch_alerts=AsyncMock(),
        mark_target_removed=AsyncMock(), get_history=AsyncMock(return_value=[]),
        get_call_leaderboard=AsyncMock(return_value=[]),
    )
    outbox = FakeOutbox()
    svc = TelegramService(db, outbox)
    svc.api = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=55)),
        send_photo=AsyncMock(return_value=SimpleNamespace(message_id=56)),
        set_my_commands=AsyncMock(), set_webhook=AsyncMock(), delete_webhook=AsyncMock(),
        get_me=AsyncMock(return_value=SimpleNamespace(username="TestBot")),
        get_chat_member=AsyncMock(), session=SimpleNamespace(close=AsyncMock()),
    )
    return svc, db, outbox


@pytest.mark.asyncio
async def test_deliver_sends_html_message_with_keyboard():
    svc, db, _ = make_service()
    row = {"kind": "band", "target_id": 9, "destination_id": -100123, "coin_id": 3,
           "payload": {"token_data": token(), "score_data": score()}}
    mid = await svc.deliver(row)
    assert mid == 55
    kwargs = svc.api.send_message.await_args.kwargs
    assert kwargs["chat_id"] == -100123
    assert "HIGH" in kwargs["text"] and kwargs["reply_markup"] is not None
    assert kwargs["disable_web_page_preview"] is True
    # parse mode (HTML) comes from the Bot's DefaultBotProperties, so it is not passed per call


@pytest.mark.asyncio
async def test_deliver_uses_photo_when_image_fits_caption():
    svc, db, _ = make_service()
    row = {"kind": "fresh", "target_id": 9, "destination_id": -100, "coin_id": None,
           "payload": {"callout": {"mint_address": MINT, "name": "Pepe", "symbol": "PEPE",
                                   "initial_mc": 3000, "current_mc": 3300, "mc_unit": "usd",
                                   "change_pct": 10.0, "image_url": "https://img/x.png"}}}
    await svc.deliver(row)
    assert svc.api.send_photo.await_count == 1
    assert svc.api.send_photo.await_args.kwargs["photo"] == "https://img/x.png"


@pytest.mark.asyncio
async def test_deliver_milestone_replies_to_last_band_message():
    svc, db, _ = make_service()
    db.last_sent_message_id = AsyncMock(return_value=444)
    row = {"kind": "milestone", "target_id": 9, "destination_id": -100, "coin_id": 3,
           "payload": {"coin": {"mint_address": MINT, "name": "Pepe", "symbol": "PEPE", "current_market_cap": 50000},
                       "multiplier": 2.0, "price": 0.01, "market_cap": 50000, "caller": None}}
    await svc.deliver(row)
    db.last_sent_message_id.assert_awaited_with(9, 3, "band")
    assert svc.api.send_message.await_args.kwargs["reply_to_message_id"] == 444


@pytest.mark.asyncio
async def test_deliver_maps_telegram_errors_for_the_outbox():
    svc, db, _ = make_service()
    from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
    from aiogram.methods import SendMessage

    class FakeSession:
        def __init__(self, exc):
            self.exc = exc

        async def make_request(self, bot, method, timeout=None):
            raise self.exc

    real_send = TelegramService._send
    # aiogram exceptions need (method, message)
    forbidden = TelegramForbiddenError(SendMessage(chat_id=1, text="x"), "Forbidden: bot was blocked by the user")
    svc.api.send_message = AsyncMock(side_effect=forbidden)
    with pytest.raises(RuntimeError) as err:
        await svc.deliver({"kind": "test", "target_id": 9, "destination_id": -100, "payload": {}})
    assert getattr(err.value, "permanent", False) is True

    retry = TelegramRetryAfter(SendMessage(chat_id=1, text="x"), 7, retry_after=7)
    svc.api.send_message = AsyncMock(side_effect=retry)
    with pytest.raises(RuntimeError) as err:
        await svc.deliver({"kind": "test", "target_id": 9, "destination_id": -100, "payload": {}})
    assert err.value.retry_after == 7


def test_keyboards_carry_target_scoped_callbacks():
    ob = TelegramService._onboarding_keyboard(42)
    assert ob.inline_keyboard[0][0].callback_data == "tg:onboard:42"

    kb = TelegramService._settings_keyboard(42, {"preset": "safe", "launch_alerts": True})
    data = [b.callback_data for row in kb.inline_keyboard for b in row]
    assert data[:3] == ["tg:preset:42:safe", "tg:preset:42:balanced", "tg:preset:42:degen"]
    assert "tg:fresh:42:off" in data and "tg:test:42" in data
    labels = [b.text for row in kb.inline_keyboard for b in row]
    assert labels[0].startswith("• ")                             # marks the active preset
    assert "⚡ Fresh launches: ON" in labels


def test_add_keyboard_uses_bot_username():
    svc, _db, _ = make_service()
    svc.username = "Emmac00LBot"
    old = Config.PUBLIC_BASE_URL
    Config.PUBLIC_BASE_URL = "https://example.onrender.com"
    try:
        kb = svc._add_keyboard()
    finally:
        Config.PUBLIC_BASE_URL = old
    urls = [b.url for row in kb.inline_keyboard for b in row]
    assert "https://t.me/Emmac00LBot?startgroup=true" in urls
    assert "https://t.me/Emmac00LBot?startchannel=true" in urls
    assert "https://example.onrender.com/docs" in urls


def test_command_list_and_help_cover_every_handler():
    names = {c.command for c in COMMANDS}
    assert names == {"start", "help", "status", "checktoken", "history", "top", "milestones",
                     "leaderboard", "call", "setmode", "digest", "quiet", "screen"}
    for cmd in ("/status", "/checktoken", "/history", "/leaderboard", "/call", "/setmode", "/digest", "/quiet", "/screen"):
        assert cmd in HELP_TEXT


@pytest.mark.asyncio
async def test_handle_update_feeds_the_dispatcher():
    svc, _db, _ = make_service()
    svc.dp.feed_update = AsyncMock()
    update = {
        "update_id": 1,
        "message": {"message_id": 5, "date": int(datetime.now(timezone.utc).timestamp()),
                    "chat": {"id": 10, "type": "private"}, "from": {"id": 7, "is_bot": False, "first_name": "A"},
                    "text": "/start"},
    }
    await svc.handle_update(update)
    assert svc.dp.feed_update.await_count == 1
    sent_update = svc.dp.feed_update.await_args.args[1]
    assert sent_update.update_id == 1 and sent_update.message.text == "/start"


@pytest.mark.asyncio
async def test_ai_screen_parses_and_caches(monkeypatch):
    import ai
    ai._cache.clear()
    monkeypatch.setattr(Config, "AI_API_KEY", "test-key")
    calls = []

    async def fake_chat(messages, max_tokens=80, timeout=8):
        calls.append(messages)
        return "```mc<80k age<10m band:high```"

    monkeypatch.setattr(ai, "_chat", fake_chat)
    first = await ai.screen_to_filter("young high band tokens under 80k")
    assert first == "mc<80k age<10m band:high"
    second = await ai.screen_to_filter("young high band tokens under 80k")
    assert second == first and len(calls) == 1                  # cached

    monkeypatch.setattr(ai, "_chat", AsyncMock(return_value="NONE"))
    assert await ai.screen_to_filter("something impossible") is None
    monkeypatch.setattr(Config, "AI_API_KEY", "")
    assert await ai.screen_to_filter("anything") is None


@pytest.mark.asyncio
async def test_deliver_maps_not_found_and_unauthorized_as_permanent():
    svc, db, _ = make_service()
    from aiogram.exceptions import TelegramNotFound, TelegramUnauthorizedError
    from aiogram.methods import SendMessage

    not_found = TelegramNotFound(SendMessage(chat_id=1, text="x"), "Bad Request: chat not found")
    svc.api.send_message = AsyncMock(side_effect=not_found)
    with pytest.raises(RuntimeError) as err:
        await svc.deliver({"kind": "test", "target_id": 9, "destination_id": -100, "payload": {}})
    assert getattr(err.value, "permanent", False) is True

    unauthorized = TelegramUnauthorizedError(
        SendMessage(chat_id=1, text="x"), "Unauthorized: bot is not a member of the channel")
    svc.api.send_message = AsyncMock(side_effect=unauthorized)
    with pytest.raises(RuntimeError) as err:
        await svc.deliver({"kind": "test", "target_id": 9, "destination_id": -100, "payload": {}})
    assert getattr(err.value, "permanent", False) is True


@pytest.mark.asyncio
async def test_photo_failure_falls_back_to_text():
    """A dead image URL must not lose the alert: deliver the text instead."""
    svc, db, _ = make_service()
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import SendPhoto

    svc.api.send_photo = AsyncMock(side_effect=TelegramBadRequest(
        SendPhoto(chat_id=1, photo="https://img/dead.png"),
        "Bad Request: wrong file identifier/HTTP URL specified"))
    row = {"kind": "fresh", "target_id": 9, "destination_id": -100, "coin_id": None,
           "payload": {"callout": {"mint_address": MINT, "name": "Pepe", "symbol": "PEPE",
                                   "initial_mc": 3000, "current_mc": 3300, "mc_unit": "usd",
                                   "change_pct": 10.0, "image_url": "https://img/dead.png"}}}
    mid = await svc.deliver(row)
    assert mid == 55                                          # text-only send succeeded
    assert svc.api.send_photo.await_count == 1
    assert svc.api.send_message.await_count == 1


@pytest.mark.asyncio
async def test_parse_entities_failure_falls_back_to_plain_text():
    """HTML that Telegram can't parse (e.g. a sliced tag) is resent as plain
    text instead of failing every retry and dead-lettering."""
    svc, db, _ = make_service()
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import SendMessage

    svc.api.send_message = AsyncMock(side_effect=[
        TelegramBadRequest(SendMessage(chat_id=1, text="x"),
                           "Bad Request: can't parse entities: Unsupported start tag"),
        SimpleNamespace(message_id=88),
    ])
    mid = await svc.deliver({"kind": "test", "target_id": 9, "destination_id": -100, "payload": {}})
    assert mid == 88
    assert svc.api.send_message.await_count == 2
    fallback_kwargs = svc.api.send_message.await_args_list[1].kwargs
    assert fallback_kwargs["parse_mode"] is None
    assert "<" not in fallback_kwargs["text"]


def test_truncate_html_never_slices_a_tag_or_entity():
    # A naive [:4096] slice would end in "<b" / "&a" and Telegram would reject it.
    sliced_tag = "a" * 4094 + "<b>bold</b>"
    assert tr.truncate_html(sliced_tag) == "a" * 4094
    sliced_entity = "a" * 4094 + "&amp; rest"
    assert tr.truncate_html(sliced_entity) == "a" * 4094
    # Short text is untouched; long plain text is cut at the limit.
    assert tr.truncate_html("<b>hi</b>") == "<b>hi</b>"
    assert len(tr.truncate_html("x" * 9000)) == 4096


def test_strip_html_removes_tags_and_unescapes():
    assert tr.strip_html("<b>Pepe &amp; Co</b> <a href=\"https://x\">link</a>") == "Pepe & Co link"