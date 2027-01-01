import discord


def _field(self, name):
    """Value of the embed field called `name` (helper used across the tests)."""
    for field in self.fields:
        if field.name == name:
            return field.value
    raise KeyError(name)


discord.Embed.f = _field


# ---------------------------------------------------------------- outbox fake
class FakeOutbox:
    """Records what the scanner/handlers publish. One entry per target, like
    the real Outbox (which writes one alert_outbox row per target)."""

    def __init__(self):
        self.rows = []

    async def publish(self, kind, payload, targets, *, coin_id=None, dedupe_key=None, destination=None):
        for t in targets or []:
            if destination is not None:
                dest = destination
            elif kind == "fresh" and t.get("fresh_channel_id"):
                dest = t.get("fresh_channel_id")
            else:
                dest = t.get("alert_channel_id") or t.get("destination_id")
            row = {
                "kind": kind, "payload": payload, "target": t, "coin_id": coin_id,
                "dedupe_key": dedupe_key, "destination": dest,
            }
            self.rows.append(row)
        return len(targets or [])

    def of(self, kind):
        return [r for r in self.rows if r["kind"] == kind]

    def kinds(self):
        return [r["kind"] for r in self.rows]

    def clear(self):
        self.rows.clear()


def render_row(row):
    """Discord embed for a recorded FakeOutbox row (what the sender would post)."""
    from render import render_discord
    embed, _view = render_discord(row["kind"], row["payload"])
    return embed


def discord_target(target_id=42, alert_channel_id=123, fresh_channel_id=None, scan_mode="all", **extra):
    t = {
        "target_id": target_id, "platform": "discord", "external_id": target_id,
        "kind": "guild", "alert_channel_id": alert_channel_id,
        "fresh_channel_id": fresh_channel_id, "scan_mode": scan_mode,
        "launch_alerts": False, "dev_tracking": False,
        "min_buy_volume_usd": None, "min_volume_5m_usd": None, "max_snipers": None,
        "min_age_seconds": None, "min_liquidity_usd": None, "max_dev_rugs": None,
        "quiet_start": None, "quiet_end": None, "timezone": None, "digest_minutes": 0,
        "ping_role_id": None, "ai_enabled": False, "preset": "degen",
    }
    t.update(extra)
    return t


def make_bot(outbox=None, **extra):
    """Minimal stand-in for MemeTrackerBot used by scanner-level tests."""
    from types import SimpleNamespace
    return SimpleNamespace(outbox=outbox if outbox is not None else FakeOutbox(), **extra)
