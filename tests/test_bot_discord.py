"""Discord sender (_deliver_discord) and client wiring checks that need no gateway."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from bot import MemeTrackerBot

MINT = "So11111111111111111111111111111111111111112"


def token():
    return {"mint_address": MINT, "name": "Pepe", "symbol": "PEPE", "program_type": "pumpfun",
            "market_cap": 18000, "liquidity": 6100, "volume_24h": 9000, "volume_1h": 4200}


def band_row(label="high", ping_role_id=555):
    return {
        "kind": "band", "destination_id": 123, "coin_id": 1, "target_id": 42,
        "payload": {"token_data": token(), "score_data": {"score": 80, "label": label, "band": label, "reasons": []},
                    "_target": {"target_id": 42, "platform": "discord", "ping_role_id": ping_role_id}},
    }


@pytest.fixture
def bot_with_channel():
    bot = MemeTrackerBot(intents=discord.Intents.none())
    channel = SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(id=99)))
    bot.get_channel = lambda _cid: channel
    return bot, channel


@pytest.mark.asyncio
async def test_high_band_pings_the_role_and_nothing_else(bot_with_channel):
    bot, channel = bot_with_channel
    mid = await bot._deliver_discord(band_row("high"))
    assert mid == 99
    kwargs = channel.send.await_args.kwargs
    assert kwargs["content"] == "<@&555>"
    mentions = kwargs["allowed_mentions"]
    assert mentions.everyone is False and mentions.users is False
    assert [r.id for r in mentions.roles] == [555]
    assert kwargs["embed"].footer.text == "Solana Meme Tracker | Alert"
    assert kwargs["view"] is not None                              # link buttons (DexScreener / Solscan / …)


@pytest.mark.asyncio
async def test_medium_band_and_missing_role_send_without_ping(bot_with_channel):
    bot, channel = bot_with_channel
    await bot._deliver_discord(band_row("medium"))
    kwargs = channel.send.await_args.kwargs
    assert kwargs.get("content") is None
    mentions = kwargs["allowed_mentions"]
    assert mentions.everyone is False and mentions.roles is False and mentions.users is False
    await bot._deliver_discord(band_row("high", ping_role_id=None))
    assert channel.send.await_args.kwargs.get("content") is None


@pytest.mark.asyncio
async def test_forbidden_becomes_a_permanent_error_for_the_outbox(bot_with_channel):
    bot, channel = bot_with_channel
    response = SimpleNamespace(status=403, reason="Forbidden")
    channel.send = AsyncMock(side_effect=discord.Forbidden(response, "Missing Access"))
    with pytest.raises(RuntimeError) as err:
        await bot._deliver_discord(band_row())
    assert getattr(err.value, "permanent", False) is True


@pytest.mark.asyncio
async def test_fetch_channel_is_used_when_not_cached():
    bot = MemeTrackerBot(intents=discord.Intents.none())
    channel = SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(id=7)))
    bot.get_channel = lambda _cid: None
    bot.fetch_channel = AsyncMock(return_value=channel)
    row = {"kind": "test", "destination_id": 321, "payload": {}}
    assert await bot._deliver_discord(row) == 7
    bot.fetch_channel.assert_awaited_once_with(321)


@pytest.mark.asyncio
async def test_not_found_becomes_a_permanent_error_for_the_outbox(bot_with_channel):
    bot, channel = bot_with_channel
    response = SimpleNamespace(status=404, reason="Not Found")
    channel.send = AsyncMock(side_effect=discord.NotFound(response, "Unknown Channel"))
    with pytest.raises(RuntimeError) as err:
        await bot._deliver_discord(band_row())
    assert getattr(err.value, "permanent", False) is True


@pytest.mark.asyncio
async def test_fetch_channel_not_found_is_permanent():
    """A deleted channel must dead-letter immediately, not burn 6 retries."""
    bot = MemeTrackerBot(intents=discord.Intents.none())
    bot.get_channel = lambda _cid: None
    response = SimpleNamespace(status=404, reason="Not Found")
    bot.fetch_channel = AsyncMock(side_effect=discord.NotFound(response, "Unknown Channel"))
    row = {"kind": "test", "destination_id": 321, "payload": {}}
    with pytest.raises(RuntimeError) as err:
        await bot._deliver_discord(row)
    assert getattr(err.value, "permanent", False) is True


@pytest.mark.asyncio
async def test_http_400_is_permanent_but_500_is_transient(bot_with_channel):
    bot, channel = bot_with_channel
    bad = SimpleNamespace(status=400, reason="Bad Request")
    channel.send = AsyncMock(side_effect=discord.HTTPException(bad, "Invalid Form Body"))
    with pytest.raises(RuntimeError) as err:
        await bot._deliver_discord(band_row())
    assert getattr(err.value, "permanent", False) is True

    broken = SimpleNamespace(status=500, reason="Internal Server Error")
    channel.send = AsyncMock(side_effect=discord.HTTPException(broken, "oops"))
    with pytest.raises(discord.HTTPException):
        await bot._deliver_discord(band_row())


@pytest.mark.asyncio
async def test_render_error_is_permanent(bot_with_channel):
    bot, channel = bot_with_channel
    row = {"kind": "band", "destination_id": 123, "payload": {}}   # no token_data/score_data
    with pytest.raises(RuntimeError) as err:
        await bot._deliver_discord(row)
    assert getattr(err.value, "permanent", False) is True
    channel.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_bad_ping_role_id_sends_without_ping(bot_with_channel):
    bot, channel = bot_with_channel
    await bot._deliver_discord(band_row("high", ping_role_id="not-a-number"))
    kwargs = channel.send.await_args.kwargs
    assert kwargs.get("content") is None


def test_bot_module_wiring_is_static_and_sane():
    import inspect
    import bot as bot_mod
    src = inspect.getsource(bot_mod)
    assert "DiscordSendQueue" not in src and "send_discord_alert(" not in src.split("async def send_discord_alert")[0]
    assert "outbox.set_sender(\"discord\", self._deliver_discord)" in src
    assert "self.outbox.set_sender(\"telegram\", self.telegram.deliver)" in src
    assert "mark_target_removed(\"discord\", guild.id)" in src
    assert "OnboardingView(self, guild.id)" in src
    # moderation context menus are gone; the two useful ones remain
    assert "Nuke & Ban User" not in src and "Flag Scam" not in src and "Wipe Message" not in src
    assert "Track as call" in src and "Copy CA / Wallet" in src
    assert "Config.ENABLE_MESSAGE_SCANNING" in src
