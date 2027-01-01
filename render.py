"""Turn one outbox payload into a Discord embed + link view (pure functions)."""
import discord

from embeds import (
    create_fresh_callout_embed,
    create_fresh_digest_embed,
    create_link_view,
    create_milestone_embed,
    create_migration_embed,
    create_rug_embed,
    create_test_embed,
    create_token_alert_embed,
    create_wallet_alert_embed,
    create_wallet_buy_alert_embed,
)


def payload_mint(kind, payload):
    if payload.get("mint"):
        return payload["mint"]
    for key in ("token_data", "callout", "coin", "fresh", "event"):
        block = payload.get(key)
        if isinstance(block, dict):
            mint = block.get("mint_address") or block.get("mint")
            if mint:
                return mint
    items = payload.get("items")
    if items:
        for item in items:
            mint = payload_mint("fresh", item)
            if mint:
                return mint
    return None


def render_discord(kind, payload):
    """Return (discord.Embed, discord.ui.View | None) for an outbox row."""
    caller = payload.get("caller")
    if caller and not caller.get("url"):
        caller = {k: v for k, v in caller.items() if k != "url"} or None

    if kind == "band":
        embed = create_token_alert_embed(payload["token_data"], payload["score_data"], None)
    elif kind == "fresh":
        embed = create_fresh_callout_embed(payload["callout"])
    elif kind == "migration":
        embed = create_migration_embed(payload["fresh"], payload["token_data"])
    elif kind == "milestone":
        embed = create_milestone_embed(
            payload["coin"], float(payload["multiplier"]),
            float(payload.get("price") or 0), float(payload.get("market_cap") or 0),
            caller=caller,
        )
    elif kind == "wallet_dev":
        embed = create_wallet_alert_embed(
            payload.get("wallet_address"), payload.get("label"), payload["token_data"]
        )
    elif kind == "wallet_buy":
        embed = create_wallet_buy_alert_embed(payload)
    elif kind == "rug":
        embed = create_rug_embed(payload)
    elif kind == "digest_fresh":
        embed = create_fresh_digest_embed(payload.get("items") or [])
    elif kind == "test":
        embed = create_test_embed()
    else:
        embed = discord.Embed(title="Alert", description="")

    mint = payload_mint(kind, payload)
    view = create_link_view(mint) if mint else None
    return embed, view
