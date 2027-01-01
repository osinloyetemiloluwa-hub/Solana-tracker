"""Optional AI helpers (OpenAI-compatible chat completions).

Everything here degrades to None when AI_API_KEY is missing or the call fails —
no alert, command or page ever depends on AI being available.
"""
import time

import aiohttp

from config import Config

_FILTER_SYSTEM = (
    "You translate a user's plain-English request into one compact filter string for a "
    "Solana token screener. Allowed tokens, separated by spaces (all AND-ed):\n"
    "volume>X | volume<X | volume:X-Y  (1h USD volume)\n"
    "buyvol>X  (1h buy-side USD volume)\n"
    "vol24>X  (24h USD volume)\n"
    "liq>X  (liquidity USD)\n"
    "mc>X | mc<X | mc:X-Y  (market cap USD)\n"
    "band:high | band:medium | band:low  (maturity band)\n"
    "age<30m | age>2h | age:10m-1h  (token age; s/m/h/d suffixes)\n"
    "Numbers accept k/m/b suffixes (5k, 20k, 1.5m).\n"
    "Reply with ONLY the filter string (no quotes, no explanation). "
    "If the request cannot be expressed with these tokens, reply exactly: NONE"
)

_cache = {}


async def _chat(messages, max_tokens=80, timeout=8):
    if not Config.AI_API_KEY:
        return None
    url = f"{Config.AI_BASE_URL}/chat/completions"
    payload = {
        "model": Config.AI_MODEL,
        "messages": messages,
        "temperature": 0,
        "max_tokens": max_tokens,
    }
    headers = {"Authorization": f"Bearer {Config.AI_API_KEY}", "Content-Type": "application/json"}
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(url, json=payload, headers=headers,
                                    timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
                if resp.status != 200:
                    print(f"[ai] HTTP {resp.status}: {(await resp.text())[:200]}")
                    return None
                data = await resp.json()
        return (data["choices"][0]["message"]["content"] or "").strip()
    except Exception as exc:
        print(f"[ai] call failed: {type(exc).__name__}: {exc}")
        return None


async def screen_to_filter(text: str):
    """Plain English -> history_filter grammar string, or None."""
    text = (text or "").strip()[:300]
    if not text or not Config.AI_API_KEY:
        return None
    now = time.monotonic()
    cached = _cache.get(text)
    if cached and now - cached[0] < 300:
        return cached[1]
    answer = await _chat([
        {"role": "system", "content": _FILTER_SYSTEM},
        {"role": "user", "content": text},
    ], max_tokens=60)
    if not answer:
        return None
    answer = answer.strip().strip("`").strip()
    if not answer or answer.upper().startswith("NONE"):
        return None
    _cache[text] = (now, answer)
    if len(_cache) > 500:
        _cache.pop(next(iter(_cache)))
    return answer
