"""Scan presets shared by Discord and Telegram.

A preset is a named combination of scan_mode + per-target filters. Choosing a
preset overwrites the filters; /setmode can still fine-tune individual filters
afterwards (the stored `preset` column then simply shows the last preset used).
"""

PRESETS = {
    "safe": {
        "label": "Safe",
        "emoji": "🟢",
        "scan_mode": "high",
        "description": "High band only · LP ≥ $5k · dev with 0 rugs · ≤ 5 snipers · age ≥ 60s",
        "filters": {
            "min_liquidity_usd": 5000,
            "max_dev_rugs": 0,
            "max_snipers": 5,
            "min_age_seconds": 60,
        },
    },
    "balanced": {
        "label": "Balanced",
        "emoji": "🟡",
        "scan_mode": "medium",
        "description": "Medium + High bands · no extra filters",
        "filters": {},
    },
    "degen": {
        "label": "Degen",
        "emoji": "🔴",
        "scan_mode": "all",
        "description": "Every band · nothing filtered",
        "filters": {},
    },
}
PRESET_NAMES = tuple(PRESETS)
DEFAULT_PRESET = "balanced"


def preset_label(preset: str) -> str:
    spec = PRESETS.get(preset or DEFAULT_PRESET) or PRESETS[DEFAULT_PRESET]
    return f"{spec['emoji']} {spec['label']}"
