"""Render outbox payloads into Telegram messages (HTML parse mode).

Pure functions: payload -> {"photo": url|None, "text": html, "buttons": [(label, url)]}
"""
import html
import re

TELEGRAM_CAPTION_LIMIT = 1024
TELEGRAM_TEXT_LIMIT = 4096
MAX_BUTTONS = 4

_TAG_RE = re.compile(r"<[^>]+>")


def truncate_html(text, limit=TELEGRAM_TEXT_LIMIT):
    """Truncate rendered HTML without slicing through a tag or entity.

    Telegram rejects messages whose HTML doesn't parse, and a naive
    ``text[:limit]`` can cut mid-tag (``<b>…</b``) — the alert would then
    fail every retry and dead-letter. Cut at a line boundary when possible,
    otherwise drop any incomplete trailing tag/entity.
    """
    text = text or ""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    newline = cut.rfind("\n")
    if newline > limit // 2:
        return cut[:newline].rstrip()
    lt = cut.rfind("<")
    if lt > cut.rfind(">"):
        cut = cut[:lt]
    amp = cut.rfind("&")
    if amp > cut.rfind(";") and amp > cut.rfind("<"):
        cut = cut[:amp]
    return cut.rstrip()


def strip_html(text):
    """Plain-text version of rendered HTML (fallback when parsing fails)."""
    return html.unescape(_TAG_RE.sub("", text or ""))


def esc(value):
    return html.escape(str(value if value is not None else ""), quote=False)


def usd(value):
    """Compact USD: $950, $18.4k, $1.2M, $3.1B. None when missing/zero."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v <= 0:
        return None
    if v >= 1e9:
        return f"${v / 1e9:.1f}B"
    if v >= 1e6:
        return f"${v / 1e6:.1f}M"
    if v >= 1000:
        return f"${v / 1000:.1f}k"
    return f"${v:,.0f}"


def age(seconds):
    try:
        s = float(seconds)
    except (TypeError, ValueError):
        return None
    if s < 60:
        return f"{int(s)}s"
    if s < 3600:
        return f"{int(s / 60)}m"
    if s < 86400:
        return f"{int(s / 3600)}h"
    return f"{int(s / 86400)}d"


def _short(addr, head=6, tail=4):
    addr = str(addr or "")
    return f"{addr[:head]}…{addr[-tail:]}" if len(addr) > head + tail else addr


def _links(mint):
    if not mint:
        return []
    return [
        ("📊 DexScreener", f"https://dexscreener.com/solana/{mint}"),
        ("🔍 Solscan", f"https://solscan.io/token/{mint}"),
        ("⚡ Buy", f"https://jup.ag/swap/SOL-{mint}"),
    ]


def _dev_rep(rep):
    if not rep:
        return None
    try:
        launched, rugged = int(rep.get("launched") or 0), int(rep.get("rugged") or 0)
    except (TypeError, ValueError, AttributeError):
        return None
    if launched <= 0:
        return None
    return f"Dev: {launched} launched · {rugged} rugged"


def _caller_line(caller):
    if not caller:
        return None
    name = caller.get("user_name") or "someone"
    uid = caller.get("user_id")
    who = f'<a href="tg://user?id={int(uid)}">{esc(name)}</a>' if uid else esc(name)
    called_at = usd(caller.get("mc_at_call"))
    return f"First caller: {who}" + (f" at {called_at}" if called_at else "")


def _join(parts, sep=" · "):
    return sep.join(p for p in parts if p)


def render_band(payload):
    td = payload.get("token_data") or {}
    sd = payload.get("score_data") or {}
    mint = td.get("mint_address", "")
    band = (sd.get("band") or sd.get("label") or "low").lower()
    badge = {"high": "🟢 HIGH", "medium": "🟡 MEDIUM", "low": "⚪ LOW"}.get(band, band.upper())
    score = sd.get("score")
    head = f"🚀 <b>{esc(td.get('name', 'Unknown'))}</b> <code>{esc(td.get('symbol', '???'))}</code>"
    meta = _join([badge + (f" {score}/100" if score is not None else ""),
                  age(td.get("age_seconds")) and age(td["age_seconds"]) + " old"])
    stats = _join([
        usd(td.get("market_cap")) and f"MC {usd(td['market_cap'])}",
        usd(td.get("liquidity")) and f"LP {usd(td['liquidity'])}",
        usd(td.get("volume_24h")) and f"Vol24h {usd(td['volume_24h'])}",
    ])
    extras = _join([
        td.get("launch_sol") and f"Dev buy {float(td['launch_sol']):.2f} SOL",
        _dev_rep(td.get("dev_rep")),
        (td.get("red_flags") or "").strip() and f"Flags: {esc(str(td['red_flags'])[:140])}",
    ])
    lines = [head, esc(meta) if meta else "", esc(stats) if stats else "", esc(extras) if extras else ""]
    if payload.get("ai_note"):
        lines.append(f"<i>{esc(payload['ai_note'])}</i>")
    lines.append(f"<code>{esc(mint)}</code>")
    text = "\n".join(line for line in lines if line)
    return {"photo": td.get("image_url"), "text": truncate_html(text), "buttons": _links(mint)}


def _fmt_mc(value, unit):
    if value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return f"{v:,.1f} SOL" if unit == "sol" else (usd(v) or f"${v:,.0f}")


def render_fresh(payload):
    c = payload.get("callout") or {}
    mint = c.get("mint_address", "")
    unit = c.get("mc_unit") or "usd"
    initial, current = _fmt_mc(c.get("initial_mc"), unit), _fmt_mc(c.get("current_mc"), unit)
    pct = c.get("change_pct")
    move = f"{initial} → {current}" if initial and current else ""
    if pct is not None:
        try:
            move += f" ({float(pct):+.0f}%)"
        except (TypeError, ValueError):
            pass
    lines = [
        f"⚡ <b>Fresh launch — {esc(c.get('name', 'Unknown'))}</b> <code>{esc(c.get('symbol', '???'))}</code>",
        esc(move) if move else "",
        esc(_join([usd(c.get("liquidity")) and f"LP {usd(c['liquidity'])}",
                   usd(c.get("volume")) and f"Vol {usd(c['volume'])}",
                   c.get("launch_sol") and f"Dev buy {float(c['launch_sol']):.2f} SOL"])),
        esc(_dev_rep(c.get("dev_rep")) or ""),
        f"<code>{esc(mint)}</code>",
    ]
    text = "\n".join(line for line in lines if line)
    return {"photo": c.get("image_url"), "text": truncate_html(text), "buttons": _links(mint)}


def render_migration(payload):
    fresh = payload.get("fresh") or {}
    td = payload.get("token_data") or {}
    mint = fresh.get("mint_address") or td.get("mint_address", "")
    lines = [
        f"🔥 <b>Migrated — {esc(fresh.get('name', 'Unknown'))}</b> <code>{esc(fresh.get('symbol', '???'))}</code>",
        esc(_join([usd(fresh.get("market_cap")) and f"MC {usd(fresh['market_cap'])}",
                   usd(fresh.get("liquidity")) and f"LP {usd(fresh['liquidity'])}",
                   usd(fresh.get("volume_24h")) and f"Vol24h {usd(fresh['volume_24h'])}"])),
        f"<code>{esc(mint)}</code>",
    ]
    text = "\n".join(line for line in lines if line)
    return {"photo": fresh.get("image_url"), "text": truncate_html(text), "buttons": _links(mint)}


def render_milestone(payload):
    coin = payload.get("coin") or {}
    mint = coin.get("mint_address", "")
    mult = payload.get("multiplier")
    try:
        mult_txt = f"{float(mult):g}x"
        gain = f"+{(float(mult) - 1) * 100:,.0f}%"
    except (TypeError, ValueError):
        mult_txt, gain = "?", ""
    lines = [
        f"📈 <b>{esc(mult_txt)} milestone — {esc(coin.get('name', 'Unknown'))}</b> <code>{esc(coin.get('symbol', '???'))}</code>",
        esc(_join([usd(payload.get("market_cap")) and f"MC {usd(payload['market_cap'])}", gain])),
        esc(_caller_line(payload.get("caller")) or ""),
        f"<code>{esc(mint)}</code>",
    ]
    text = "\n".join(line for line in lines if line)
    return {"photo": coin.get("image_url"), "text": truncate_html(text), "buttons": _links(mint)}


def render_wallet_dev(payload):
    td = payload.get("token_data") or {}
    mint = td.get("mint_address", "")
    lines = [
        f"👀 <b>Tracked wallet is the dev of {esc(td.get('name', 'Unknown'))}</b> <code>{esc(td.get('symbol', '???'))}</code>",
        esc(f"{payload.get('label') or _short(payload.get('wallet_address'))} · MC {usd(td.get('market_cap')) or '—'} · LP {usd(td.get('liquidity')) or '—'}"),
        f"<code>{esc(mint)}</code>",
    ]
    return {"photo": td.get("image_url"), "text": truncate_html("\n".join(lines)), "buttons": _links(mint)}


def render_wallet_buy(payload):
    event = payload.get("event") or {}
    market = payload.get("market") or {}
    mint = event.get("mint", "")
    name = event.get("name") or market.get("name") or "Unknown"
    symbol = event.get("symbol") or "???"
    reasons = payload.get("reasons") or []
    lines = [
        f"🚨 <b>Tracked wallet buy — {esc(name)}</b> <code>{esc(symbol)}</code>",
        esc(_join([payload.get("signal") and f"Signal: {payload['signal']}",
                   usd(market.get("market_cap")) and f"MC {usd(market['market_cap'])}",
                   usd(market.get("liquidity")) and f"LP {usd(market['liquidity'])}"])),
        esc("\n".join(f"• {r}" for r in reasons[:4])),
        f"<code>{esc(mint)}</code>",
    ]
    text = "\n".join(line for line in lines if line)
    return {"photo": market.get("image_url"), "text": truncate_html(text), "buttons": _links(mint)}


def render_rug(payload):
    coin = payload.get("coin") or {}
    mint = coin.get("mint_address", "")
    lines = [
        f"⚠️ <b>Rug alert — {esc(coin.get('name', 'Unknown'))}</b> <code>{esc(coin.get('symbol', '???'))}</code>",
        esc(payload.get("reason") or "The market collapsed after the alert"),
    ]
    prev_liq, new_liq = payload.get("prev_liquidity"), payload.get("new_liquidity")
    if prev_liq and new_liq is not None:
        try:
            drop = (1 - float(new_liq) / float(prev_liq)) * 100
            lines.append(esc(f"Liquidity: {usd(prev_liq)} → {usd(new_liq)} (−{drop:,.0f}%)"))
        except (TypeError, ValueError, ZeroDivisionError):
            pass
    ath, mc = payload.get("ath_market_cap"), payload.get("current_market_cap")
    if ath and mc:
        try:
            drop = (1 - float(mc) / float(ath)) * 100
            lines.append(esc(f"Market cap: ATH {usd(ath)} → {usd(mc)} (−{drop:,.0f}%)"))
        except (TypeError, ValueError, ZeroDivisionError):
            pass
    caller = _caller_line(payload.get("caller"))
    if caller:
        lines.append(caller)
    lines.append(f"<code>{esc(mint)}</code>")
    text = "\n".join(line for line in lines if line)
    return {"photo": coin.get("image_url"), "text": truncate_html(text), "buttons": _links(mint)}


def render_digest_fresh(payload):
    items = payload.get("items") or []
    lines = [f"⚡ <b>Fresh launches ({len(items)})</b>"]
    for c in items:
        unit = c.get("mc_unit") or "usd"
        initial, current = _fmt_mc(c.get("initial_mc"), unit), _fmt_mc(c.get("current_mc"), unit)
        pct = c.get("change_pct")
        move = ""
        if initial and current:
            move = f" {initial} → {current}"
            if pct is not None:
                try:
                    move += f" ({float(pct):+.0f}%)"
                except (TypeError, ValueError):
                    pass
        mint = c.get("mint_address", "")
        lines.append(
            f"• <b>{esc(c.get('name', 'Unknown'))}</b> (<code>{esc(c.get('symbol', '???'))}</code>)"
            f"{esc(move)} · <a href=\"https://dexscreener.com/solana/{esc(mint)}\">chart</a>"
        )
    return {"photo": None, "text": truncate_html("\n".join(lines)), "buttons": []}


def render_test(payload):
    text = (
        "✅ <b>Test alert — everything is wired up</b>\n"
        "This is a sample <b>HIGH</b> band card. Real alerts look like this and are sent the "
        "moment a token passes your filters.\n"
        "MC $18.4k · LP $6.1k · Vol24h $90k"
    )
    return {"photo": None, "text": text, "buttons": []}


RENDERERS = {
    "band": render_band,
    "fresh": render_fresh,
    "migration": render_migration,
    "milestone": render_milestone,
    "wallet_dev": render_wallet_dev,
    "wallet_buy": render_wallet_buy,
    "rug": render_rug,
    "digest_fresh": render_digest_fresh,
    "test": render_test,
}


def render_telegram(kind, payload):
    renderer = RENDERERS.get(kind, render_test)
    return renderer(payload or {})
