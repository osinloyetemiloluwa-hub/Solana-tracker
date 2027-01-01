# Solana Meme Tracker — 3.0 (Discord + Telegram, one service)

Real-time Solana meme coin alerts for Discord servers **and** Telegram groups from a single process, a single scanner and a single Postgres database. Free for everyone who adds the bot; no wallet connection, no sign-up, no paywall.

The bot is designed to be added to **any** server or group: onboarding is one tap, every alert type can be switched on/off per server, and one shared scan feeds all of them.

---

## What's new in 3.0

- **Telegram, full parity for alerts** — same scanner, same scoring, same milestones, same rug follow-ups; one-click onboarding inside the group.
- **Postgres delivery outbox** (`alert_outbox`) — every alert is written to the database first and delivered by a worker. Restarts no longer lose alerts, slow channels no longer block other servers, per-chat rate limits are respected, failed sends retry with backoff and give up after 6 attempts (dead-letter, visible in `/status`).
- **Platform-neutral targets** — a server (Discord) or a chat (Telegram) is a row in `targets`; all per-server settings live in `guild_settings` keyed by `target_id` (Discord guilds keep their existing ids, nothing to migrate).
- **One-click onboarding + test alert** — `/setup` on Discord and the welcome message on Telegram: pick channel → preset → test alert.
- **Presets** — 🟢 Safe · 🟡 Balanced · 🔴 Degen (`presets.py`), plus the existing fine-grained filters.
- **New alerts** — ⚠️ rug / LP-pull follow-ups, 🏆 caller leaderboard, 🧺 fresh-launch digest, 🌙 quiet hours, 🔔 HIGH-band role ping.
- **AI** — one factual analyst line on MEDIUM/HIGH band cards and `/screen` (plain-English → filter).
- **Static homepage + docs + API** served from the same service: `/`, `/docs`, `/health`, `/api/*`.
- **Hardening** — admin commands require *Manage Server* (discord default_permissions + check), `on_guild_remove` deactivates a server, duplicate `render 2.yaml` removed, global command sync error is logged instead of crashing boot, a Postgres advisory lock stops two instances from double-posting during deploys.

---

## Fresh launch callouts (5-second smart scan)

A pump.fun token seen for the first time is held 5 seconds and re-checked. If its market cap dropped more than 25% or the dev sold during that window it is dropped silently; otherwise it is posted once. With digest enabled the callouts are batched: one message every N minutes.

## Alert types

| Kind | Trigger | Notes |
|---|---|---|
| `band` | Token enters LOW / MEDIUM / HIGH score band | HIGH re-alerts at most once per 30 min; optional role ping (Discord) |
| `fresh` | New token survives the T+5 verify | instant or digest |
| `migration` | pump.fun → Raydium graduation | |
| `milestone` | 2× 5× 10× 25× 50× 100× then every 100× from ATH | credits the server's first caller |
| `wallet_dev` | Dev wallet moves / sells | needs dev tracking |
| `wallet_buy` | 2+ tracked wallets buy the same token | smart-wallet signals |
| `rug` | Liquidity −70% (LP pull) or price −80% from ATH on a token you were alerted on | one per token |
| `digest_fresh` | Batched `fresh` callouts | |
| `test` | Onboarding test alert | |

Embed footers keep their original names: `Solana Meme Tracker | Alert`, `| Fresh launch`, `| Migrated`, `| Milestone`, `| Wallet`.

---

## Commands

There are **exactly 23 global slash commands** registered on Discord (plus two message context menus), and 13 Telegram commands. Admin commands require *Manage Server* (Discord) or group admin (Telegram).

| Command | Who | What it does |
|---|---|---|
| `/setup` | admin | One-click onboarding: channel picker, presets, fresh toggle, test alert |
| `/setchannel` | admin | Set the alerts channel |
| `/setfreshchannel` | admin | Separate channel for fresh-launch callouts |
| `/togglelaunchalerts` | admin | Fresh launch callouts on/off |
| `/setmode` | admin | Pick a preset (`preset:`) or fine-tune `mode`, `min_buy_volume`, `min_volume_5m`, `max_snipers`, `min_age_minutes`, `min_liquidity`, `max_dev_rugs`, `reset_filters` |
| `/quiet` | admin | Quiet hours: `start`, `end` (0–23), `timezone`, `off` |
| `/digest` | admin | Batch fresh launches every `minutes` (0 = instant) |
| `/pingrole` | admin | Role pinged on HIGH-band alerts (empty clears) |
| `/devtrack` | admin | Dev-wallet tracking on/off |
| `/addwallet` | admin | Add a smart wallet to watch |
| `/removewallet` | admin | Remove a watched wallet |
| `/resetwallets` | admin | Remove all watched wallets |
| `/listwallets` | everyone | List watched wallets |
| `/importwallets` | admin | Import wallets from a text file attachment |
| `/checktoken` | everyone | Deep dive on a scanned token |
| `/history` | everyone | Browse history with filters (`volume>5k band:high`) |
| `/top` | everyone | Top tokens by score |
| `/milestones` | everyone | Recent milestone hits |
| `/leaderboard` | everyone | Best first callers in this server (7 days default) |
| `/call` | everyone | Record your call on a token (first caller is kept) |
| `/screen` | everyone | Plain-English filter via AI (`mc under 80k, dev never rugged`) |
| `/status` | everyone | Bot health, settings, preset, quiet/digest, 24h delivery counts |
| `/help` | everyone | What the bot does and how to set it up |

Context menus (right-click a message → Apps): **📋 Copy CA / Wallet** and **🎯 Track as call**. Both work without the Message Content intent.

Telegram commands: `/start` `/help` `/status` `/checktoken` `/history` `/top` `/milestones` `/leaderboard` `/call` `/setmode` `/digest` `/quiet` `/screen` — plus the inline onboarding buttons in the welcome message.

### Filter string (`/history`, `/screen`, `/api/history`)

```
volume>5k     buyvol>2k    vol24>50k    liq>3k    mc>5k mc<50k    mc:5k-20k
band:high     age<30m      age:10m-1h
```

Numbers accept `k`/`m`/`b` and an optional `$`; conditions are AND-ed; several band words are OR-ed.

### Score bands

LOW 35–54 · MEDIUM 55–74 · HIGH 75+. Scoring inputs: 1h volume, real buy-side volume, buyer quality, dev reputation, sniper count, age, red flags (`scoring.py`, `red_flags.py`, `trade_flow.py`).

### Presets (`presets.py`)

| Preset | scan_mode | Filters |
|---|---|---|
| 🟢 `safe` | high | min_liquidity_usd 5000, max_dev_rugs 0, max_snipers 5, min_age_seconds 60 |
| 🟡 `balanced` (default) | medium | — |
| 🔴 `degen` | all | — |

---

## Architecture

```
                    ┌───────────────────────── one process (main.py) ─────────────────────────┐
 DexScreener  ──►   │  Scanner ──► Outbox.publish ──► alert_outbox (Postgres) ──► workers      │
 PumpPortal WS      │     ▲                              │                                   │
 Solana RPC         │  CallTracker, WalletMonitor        ├─ sender "discord"  (bot.py)       │
 Telegram updates ──►  TelegramService (aiogram)         └─ sender "telegram" (telegram_bot) │
                    │  aiohttp: /  /docs  /health  /api/*  /webhook/helius  /telegram/webhook │
                    └──────────────────────────────────────────────────────────────────────────┘
```

- **Targets** — `targets(target_id, platform, external_id, kind, title, added_at, removed_at)`. Discord guilds keep `target_id = guild_id` (backfilled on first boot); Telegram chats get new ids. `guild_settings` is keyed by `target_id`.
- **Outbox** — `alert_outbox(id, kind, coin_id, target_id, platform, destination_id, dedupe_key, payload, status, attempts, next_attempt_at, locked_at, platform_message_id, error, created_at, sent_at)`. Unique `(dedupe_key, target_id)` gives idempotent delivery. `FOR UPDATE SKIP LOCKED` claims; stale locks (>120 s) are reclaimed; backoff 30 s → 60 → 120 … capped 900 s; dead after 6 attempts; Telegram `retry_after` is honoured. Per-chat pacing: Discord 5 msgs / 5 s, Telegram 18 msgs / 60 s.
- **Quiet hours** — rows published inside a quiet window are scheduled for the moment the window ends (per-target timezone); retries whose backoff lands inside a quiet window wait for the window to end too, so quiet hours never wake a chat.
- **Digest** — `fresh` rows for a target with `digest_minutes > 0` go to status `digest`; a digest worker bundles up to 8 into one `digest_fresh` message.
- **Rug follow-ups** — `scanner._maybe_rug_followup` runs on refreshed snapshots, only for tokens with a sent `band` row, one `rug` row per token (`dedupe_key = rug:{coin_id}`).
- **Leaderboard** — `calls` rows (first caller per guild/chat per mint) joined with `max_multiple`; `get_call_leaderboard(target_id, days)`.
- **Telegram transport** — webhook `POST {PUBLIC_BASE_URL}/telegram/webhook/{TELEGRAM_WEBHOOK_SECRET}` with `secret_token` header verified; if `PUBLIC_BASE_URL` is empty it long-polls (local/dev). `setWebhook` runs on boot.
- **Singleton lock** — `pg_try_advisory_lock(hashtext('solana-meme-tracker'))` held for the process lifetime; a second instance answers `/health` and waits.

### Database

`guilds` (legacy, still updated), `guild_settings`, `coins`, `calls`, `milestones` are unchanged in meaning. Additive in 3.0: `targets`, `alert_outbox`, and on `guild_settings`: `preset`, `timezone`, `quiet_start`, `quiet_end`, `digest_minutes`, `ping_role_id`, `ai_enabled`. `init_tables()` runs on every boot and is idempotent.

---

## Homepage, docs and API

Served by the same service (static files in `web/`, no build step):

- `GET /` — homepage: how the bot works, features, commands, add-to-Discord / add-to-Telegram buttons
- `GET /docs` — full documentation
- `GET /health` — `{"status":"ok","discord":true,"telegram":"@…"}`
- `GET /api/tokens?sort=score|market_cap&limit=&offset=` · `GET /api/tokens/{mint}` · `GET /api/milestones?limit=` · `GET /api/history?filter=&limit=` · `GET /api/stats` — read-only JSON, rate-limited (see `api.py`)
- `POST /webhook/helius` — Helius wallet webhook (unchanged)
- `POST /telegram/webhook/{secret}` — Telegram updates

---

## Run on Render (one service, both bots)

1. Push this folder to a Git repo and in Render choose **New → Blueprint** (uses `render.yaml`) or **New → Web Service** with
   - Build: `pip install -r requirements.txt`
   - Start: `python -u main.py`
   - Health check path: `/health`
2. Fill the env vars marked `sync: false` (at minimum `DISCORD_TOKEN`, `DATABASE_URL`).
3. Telegram: set `TELEGRAM_BOT_TOKEN` to the BotFather token and `PUBLIC_BASE_URL` to `https://<your-service>.onrender.com`. `TELEGRAM_WEBHOOK_SECRET` is auto-generated by the blueprint (or set any long random string). On the next boot the bot calls `setWebhook` itself — nothing to click.
4. Deploy. The logs should show `Database connected`, `HTTP server … listening`, `Global sync: 25 command(s)` (23 slash + 2 context menus), `Telegram @… is active`, `Logged in as …`.

**Free plan caveat:** Render's free web services sleep after 15 minutes without inbound HTTP traffic — a sleeping bot sends no alerts. Either use the Starter plan (always on), or keep it awake with an external uptime monitor pinging `https://<your-service>.onrender.com/health` every 5 minutes. One always-on service fits in the 750 free instance-hours per workspace per month. Render's free Postgres expires after 30 days → use an external Postgres (Neon, Supabase, …).

**Discord developer portal:** the bot requests the Server Members and Message Content intents. Message Content is only needed for automatic first-caller detection — set `ENABLE_MESSAGE_SCANNING=false` to drop it (`/call`, "Track as call" and "Copy CA" still work). Discord's verification applies once the app is in 100+ servers; the privileged-intent review applies to larger apps.

### Telegram setup (once)

1. BotFather → `/newbot` (or reuse your bot) → put the token into `TELEGRAM_BOT_TOKEN`. A token that has ever been pasted into a chat should be rotated with `/revoke` before going public.
2. Nothing else: with `PUBLIC_BASE_URL` set, the webhook is registered on boot; commands are registered via `setMyCommands`.
3. Group privacy mode can stay ON (default): commands and button taps work. For automatic CA detection from ordinary messages make the bot a group admin and disable privacy with `/setprivacy`.

---

## Environment variables (25)

| Variable | Default | Needed for |
|---|---|---|
| `DISCORD_TOKEN` | — | **required** Discord bot |
| `DATABASE_URL` | — | **required** Postgres (Neon / Supabase pooler / Render PG) |
| `TELEGRAM_BOT_TOKEN` | — | Telegram (optional) |
| `TELEGRAM_WEBHOOK_SECRET` | — | Telegram webhook path + header secret (recommended; auto-generated in render.yaml) |
| `PUBLIC_BASE_URL` | — | Public URL of this service; enables the Telegram webhook. Empty → long polling |
| `ENABLE_MESSAGE_SCANNING` | `true` | Discord Message Content intent for first-caller detection |
| `BRAND_NAME` | `Solana Meme Tracker` | Footer / homepage brand |
| `DISCORD_INVITE_URL` | — | Homepage "Add to Discord" button (auto-built from the token when empty) |
| `AI_API_KEY` | — | Analyst notes + `/screen` (optional) |
| `AI_BASE_URL` | `https://api.openai.com/v1` | Any OpenAI-compatible endpoint |
| `AI_MODEL` | `gpt-4o-mini` | Model name |
| `HELIUS_API_KEY` | — | Enrichment / wallet webhooks |
| `HELIUS_WEBHOOK_SECRET` | — | `Authorization` header check for `/webhook/helius` |
| `WEBHOOK_BASE_URL` | — | Public URL registered with Helius for wallet webhooks |
| `SOLANA_RPC_URL` | public mainnet | RPC endpoint |
| `SOLANA_RPC_FALLBACK_URL` | — | Fallback RPC |
| `MADEONSOL_API_KEY` | — | madeonsol enrichment |
| `PORT` | `10000` | HTTP port (Render sets it) |
| `DEFAULT_SCAN_MODE` | `medium` | Default band mode for new servers |
| `SCAN_INTERVAL_SECONDS` | `30` | Snapshot refresh interval |
| `TRACKING_WINDOW_HOURS` | `24` | How long a token stays tracked |
| `RPC_DAILY_REQUEST_BUDGET` | `2000` | RPC request budget |
| `RPC_MIN_GAP_SECONDS` | `1.0` | Min spacing between RPC calls |
| `DEAD_TOKEN_MINUTES` | `60` | Inactivity before a token is marked dead |
| `DEAD_DELETE_HOURS` | `24` | Cleanup age for dead tokens |

`.env.example` lists all of them for local runs (`python-dotenv`).

---

## Run locally

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # fill DISCORD_TOKEN + DATABASE_URL (+ Telegram if you want)
python -u main.py             # http://127.0.0.1:10000/
```

Without `PUBLIC_BASE_URL` Telegram runs in long-polling mode; without `TELEGRAM_BOT_TOKEN` the bot is Discord-only; without `AI_API_KEY` AI features are silently skipped.

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

Covers the scanner, embeds, callers, history filter, the outbox (claim / retry / dead / quiet / digest / pacing), both renderers, the Telegram service (update parsing, onboarding, callbacks), AI filter parsing/cache, the API and the docs/manifest consistency checks.

## Project layout

| File | Role |
|---|---|
| `main.py` | Single entrypoint: aiohttp site/API/webhooks, singleton lock, runs Discord + Telegram |
| `bot.py` | Discord client: events, onboarding on join, context menus, `_deliver_discord` outbox sender |
| `telegram_bot.py` | `TelegramService`: aiogram dispatcher, onboarding buttons, commands, `deliver` outbox sender |
| `outbox.py` | Postgres outbox: publish, workers, digest, quiet hours, pacing, retry/backoff |
| `render.py` / `telegram_render.py` | payload → Discord embed+view / Telegram HTML+keyboard (pure functions) |
| `presets.py` | Safe / Balanced / Degen |
| `scanner.py` | Discovery, verification, scoring, bands, migrations, milestones, rug follow-ups |
| `callers.py` | First-caller tracking (message scan + `/call` + "Track as call") |
| `wallet_monitor.py`, `wallet_signals.py`, `wallets.py` | Smart-wallet webhook and buy clustering |
| `ai.py` | OpenAI-compatible analyst note + plain-English filter |
| `commands.py` | Discord slash commands + onboarding view |
| `embeds.py` | Discord embeds |
| `api.py` | Read-only JSON API + rate limit middleware |
| `db.py`, `config.py` | Database access + schema, configuration |
| `web/index.html`, `web/docs.html` | Static homepage and docs |
| `render.yaml`, `.env.example` | Deployment blueprint and env template |

## Sensible next improvements

- Web dashboard for server admins (OAuth) using the existing targets/settings tables
- Telegram `/settings` inline keyboard for filters, quiet hours and digest (currently commands)
- Outcome cohorts (median multiple of HIGH vs MEDIUM over 7 days) in `/stats`
- Discord components-v2 cards (buttons under the embed) once discord.py ships them
- Prometheus-style `/metrics` endpoint for uptime monitoring
