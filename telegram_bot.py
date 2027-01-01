"""Telegram adapter: same engine, same database, different front-end.

Runs inside the same process as the Discord bot. Receives updates either by
webhook (POST /telegram/webhook/{secret} on the shared aiohttp server, used in
production) or by long polling (when PUBLIC_BASE_URL is empty, e.g. locally).

It never scans: alerts come from the shared outbox, commands read the shared
database. Each group/supergroup/channel is a `targets` row (platform=telegram).
"""
import asyncio
import contextlib
import html
import ssl
import time

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramBadRequest, TelegramForbiddenError, TelegramNotFound,
    TelegramRetryAfter, TelegramUnauthorizedError,
)
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand, CallbackQuery, ChatMemberUpdated, InlineKeyboardButton,
    InlineKeyboardMarkup, Message, Update,
)

import telegram_render as tr
from config import Config
from enricher import is_valid_solana_address, has_valid_identity
from history_filter import FilterError, parse_history_filter
from presets import PRESETS, PRESET_NAMES, preset_label
from telegram_render import esc, usd

COMMANDS = [
    BotCommand(command="start", description="How to add me to a group or channel"),
    BotCommand(command="help", description="Commands and tips"),
    BotCommand(command="status", description="This chat's settings and live stats"),
    BotCommand(command="checktoken", description="Deep dive on a token: /checktoken <mint>"),
    BotCommand(command="history", description="Recent alerts: /history [filters]"),
    BotCommand(command="top", description="Top tokens by score: /top [n]"),
    BotCommand(command="milestones", description="Latest milestones: /milestones [n]"),
    BotCommand(command="leaderboard", description="Best callers in this chat"),
    BotCommand(command="call", description="Record your call: /call <mint>"),
    BotCommand(command="setmode", description="Preset: safe, balanced or degen"),
    BotCommand(command="digest", description="Batch fresh launches: /digest 10 (0 = instant)"),
    BotCommand(command="quiet", description="Quiet hours: /quiet 23 7 Europe/London or /quiet off"),
    BotCommand(command="screen", description="Plain-English filter (AI): /screen mc under 80k"),
]

HELP_TEXT = (
    "<b>Commands</b>\n"
    "/status — this chat's settings and bot stats\n"
    "/checktoken &lt;mint&gt; — deep dive on a token\n"
    "/history [filters] — e.g. <code>volume&gt;5k band:high age&lt;30m</code>\n"
    "/top [n] · /milestones [n]\n"
    "/leaderboard [days] — best callers in this chat\n"
    "/call &lt;mint&gt; — record your call (first caller wins)\n"
    "/setmode — switch preset: 🟢 safe · 🟡 balanced · 🔴 degen\n"
    "/digest &lt;min&gt; — batch fresh launches every N minutes (0 = instant, admins)\n"
    "/quiet &lt;start&gt; &lt;end&gt; [timezone] or /quiet off — pause night alerts (admins)\n"
    "/screen &lt;plain English&gt; — AI filter (e.g. <i>mc under 80k, dev never rugged</i>)\n\n"
    "Alerts are posted by an admin enabling this chat from the onboarding button "
    "(re-add the bot or send /start here to get it again)."
)


def _coin_line_html(row):
    mint = row.get("mint_address") or ""
    band = (row.get("score_label") or "").upper()
    mc = usd(row.get("current_market_cap") or row.get("first_seen_market_cap"))
    parts = [p for p in (band, mc) if p]
    head = f"<b>{esc(row.get('name') or 'Unknown')}</b> (<code>{esc(row.get('symbol') or '???')}</code>)"
    meta = " · ".join(esc(p) for p in parts)
    url = f"https://dexscreener.com/solana/{mint}"
    return f"{head}\n{meta + ' · ' if meta else ''}<a href=\"{url}\">chart</a> · <code>{esc(mint)}</code>"


def _telegram_ssl_context():
    """System trust store first (works behind corporate/sandbox TLS proxies),
    plus certifi's public CA bundle (works in minimal containers without
    ca-certificates). aiogram's default only loads certifi."""
    ctx = ssl.create_default_context()
    with contextlib.suppress(Exception):
        import certifi
        ctx.load_verify_locations(cafile=certifi.where())
    return ctx


class _TelegramSession(AiohttpSession):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._connector_init["ssl"] = _telegram_ssl_context()


class TelegramService:
    def __init__(self, db, outbox):
        self.db = db
        self.outbox = outbox
        self.api = Bot(
            token=Config.TELEGRAM_BOT_TOKEN,
            session=_TelegramSession(),
            default=DefaultBotProperties(
                parse_mode=ParseMode.HTML, link_preview_is_disabled=True
            ),
        )
        self.dp = Dispatcher()
        self.username = ""
        self.calls = None  # CallTracker, injected by the bot after the scanner starts
        self._polling_task = None
        self._register_handlers()

    # ------------------------------------------------------------------ lifecycle
    async def start(self):
        me = await self.api.get_me()
        self.username = me.username or ""
        try:
            await self.api.set_my_commands(COMMANDS)
        except Exception as exc:
            print(f"Telegram set_my_commands failed: {type(exc).__name__}: {exc}")
        if Config.PUBLIC_BASE_URL:
            secret = Config.TELEGRAM_WEBHOOK_SECRET or "hook"
            url = f"{Config.PUBLIC_BASE_URL}/telegram/webhook/{secret}"
            await self.api.set_webhook(
                url=url,
                secret_token=Config.TELEGRAM_WEBHOOK_SECRET or None,
                allowed_updates=["message", "callback_query", "my_chat_member"],
                drop_pending_updates=False,
            )
            print(f"Telegram webhook set (path /telegram/webhook/…) for @{self.username}")
        else:
            try:
                await self.api.delete_webhook(drop_pending_updates=False)
            except Exception:
                pass
            self._polling_task = asyncio.create_task(
                self.dp.start_polling(
                    self.api, handle_signals=False,
                    allowed_updates=["message", "callback_query", "my_chat_member"],
                ),
                name="telegram-polling",
            )
            print(f"Telegram long polling started for @{self.username} (no PUBLIC_BASE_URL)")

    async def stop(self):
        if self._polling_task:
            self._polling_task.cancel()
            try:
                await self._polling_task
            except (asyncio.CancelledError, Exception):
                pass
        try:
            await self.api.session.close()
        except Exception:
            pass

    async def handle_update(self, data: dict):
        update = Update.model_validate(data, context={"bot": self.api})
        await self.dp.feed_update(self.api, update)

    # ------------------------------------------------------------------ outbox sender
    async def deliver(self, row):
        """Outbox sender: row (kind, payload, destination_id, target_id, coin_id) -> message id."""
        kind = row.get("kind") or "test"
        payload = row.get("payload") or {}
        chat_id = int(row["destination_id"])
        reply_to = None
        if kind == "milestone" and row.get("coin_id"):
            try:
                mid = await self.db.last_sent_message_id(int(row["target_id"]), int(row["coin_id"]), "band")
                if mid:
                    reply_to = int(mid)
            except Exception:
                reply_to = None
        try:
            rendered = tr.render_telegram(kind, payload)
        except Exception as exc:
            # Renderers are pure: a malformed payload fails identically on
            # every retry, so dead-letter it instead of burning attempts.
            err = RuntimeError(f"Render failed for {kind}: {exc}")
            err.permanent = True
            raise err
        return await self._send(chat_id, rendered, reply_to=reply_to)

    async def _send(self, chat_id, rendered, reply_to=None):
        buttons = (rendered.get("buttons") or [])[:3]
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=label, url=url) for label, url in buttons
        ]]) if buttons else None
        text, photo = rendered.get("text") or "", rendered.get("photo")
        try:
            if photo and len(text) <= tr.TELEGRAM_CAPTION_LIMIT:
                try:
                    msg = await self.api.send_photo(
                        chat_id=chat_id, photo=photo, caption=text,
                        reply_markup=kb, reply_to_message_id=reply_to,
                    )
                except TelegramBadRequest:
                    # Broken image URL: deliver the text instead of losing
                    # the whole alert to a dead photo link.
                    msg = await self._send_text(chat_id, text, kb, reply_to)
            else:
                msg = await self._send_text(chat_id, text, kb, reply_to)
            return msg.message_id
        except TelegramRetryAfter as exc:
            err = RuntimeError(f"Telegram retry_after={exc.retry_after}")
            err.retry_after = exc.retry_after
            raise err
        except (TelegramForbiddenError, TelegramNotFound, TelegramUnauthorizedError) as exc:
            # Kicked / blocked / chat gone / bad token: retrying cannot help.
            err = RuntimeError(f"Telegram {type(exc).__name__}: {exc}")
            err.permanent = True
            raise err

    async def _send_text(self, chat_id, text, kb, reply_to):
        try:
            return await self.api.send_message(
                chat_id=chat_id, text=text[:tr.TELEGRAM_TEXT_LIMIT] or "…",
                reply_markup=kb, reply_to_message_id=reply_to,
                disable_web_page_preview=True,
            )
        except TelegramBadRequest as exc:
            if "parse entities" not in str(exc).lower():
                raise
            # The HTML in the text broke parsing (e.g. truncation sliced a
            # tag): resend as plain text rather than losing the alert.
            return await self.api.send_message(
                chat_id=chat_id, text=tr.strip_html(text)[:tr.TELEGRAM_TEXT_LIMIT] or "…",
                reply_markup=kb, reply_to_message_id=reply_to,
                parse_mode=None, disable_web_page_preview=True,
            )

    # ------------------------------------------------------------------ onboarding
    def _add_keyboard(self):
        user = self.username or "your_bot"
        kb = []
        if self.username:
            kb.append([
                InlineKeyboardButton(text="➕ Add to a group", url=f"https://t.me/{user}?startgroup=true"),
                InlineKeyboardButton(text="➕ Add to a channel", url=f"https://t.me/{user}?startchannel=true"),
            ])
        if Config.PUBLIC_BASE_URL:
            kb.append([InlineKeyboardButton(text="📖 Docs", url=f"{Config.PUBLIC_BASE_URL}/docs")])
        return InlineKeyboardMarkup(inline_keyboard=kb) if kb else None

    @staticmethod
    def _onboarding_keyboard(target_id):
        return InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ Use this chat for alerts", callback_data=f"tg:onboard:{target_id}")
        ]])

    @staticmethod
    def _settings_keyboard(target_id, settings):
        preset = (settings or {}).get("preset") or "balanced"
        launch_on = bool((settings or {}).get("launch_alerts"))
        rows = [[
            InlineKeyboardButton(
                text=("• " if p == preset else "") + preset_label(p),
                callback_data=f"tg:preset:{target_id}:{p}",
            ) for p in PRESET_NAMES
        ], [
            InlineKeyboardButton(
                text=f"⚡ Fresh launches: {'ON' if launch_on else 'OFF'}",
                callback_data=f"tg:fresh:{target_id}:{'off' if launch_on else 'on'}",
            ),
            InlineKeyboardButton(text="🔔 Send test alert", callback_data=f"tg:test:{target_id}"),
        ]]
        return InlineKeyboardMarkup(inline_keyboard=rows)

    async def _is_admin(self, chat_id, user_id):
        try:
            member = await self.api.get_chat_member(chat_id, user_id)
            return str(member.status) in ("administrator", "creator")
        except Exception:
            return False

    async def _target_for_chat(self, chat):
        return await self.db.ensure_telegram_target(chat.id, kind=chat.type, title=chat.title)

    # ------------------------------------------------------------------ handlers
    def _register_handlers(self):
        dp = self.dp

        @dp.message(CommandStart())
        async def on_start(message: Message, command: CommandObject):
            if message.chat.type == "private":
                await message.answer(
                    "👋 <b>Real-time Solana meme coin alerts</b> — free, no wallet needed.\n\n"
                    "1) Add me to a group or channel\n"
                    "2) An admin taps <b>“Use this chat for alerts”</b>\n"
                    "3) Pick a preset — fresh launches, scored bands, migrations, milestones "
                    "and rug follow-ups arrive automatically.\n\n"
                    "<i>Not financial advice.</i>",
                    reply_markup=self._add_keyboard(),
                )
                return
            target_id = await self._target_for_chat(message.chat)
            settings = await self.db.get_guild_settings(target_id)
            if settings and settings["alert_channel_id"]:
                await message.answer(
                    "Alerts are <b>ON</b> in this chat. /help lists every command, /status shows "
                    "current settings.", reply_markup=self._settings_keyboard(target_id, settings),
                )
            else:
                await message.answer(
                    "👋 Thanks for adding me! Tap below — an admin needs to confirm before alerts start.",
                    reply_markup=self._onboarding_keyboard(target_id),
                )

        @dp.my_chat_member()
        async def on_member(event: ChatMemberUpdated):
            status = str(event.new_chat_member.status)
            chat = event.chat
            if chat.type not in ("group", "supergroup", "channel"):
                return
            if status in ("member", "administrator"):
                target_id = await self.db.ensure_telegram_target(chat.id, kind=chat.type, title=chat.title)
                settings = await self.db.get_guild_settings(target_id)
                if settings and settings["alert_channel_id"]:
                    return
                await self.api.send_message(
                    chat_id=chat.id,
                    text=("👋 <b>Thanks for adding me!</b>\nI post real-time Solana meme coin alerts: "
                          "fresh launches, scored bands, migrations, milestones and rug follow-ups.\n\n"
                          "Tap below to switch alerts on in this chat."),
                    reply_markup=self._onboarding_keyboard(target_id),
                )
            elif status in ("left", "kicked"):
                await self.db.mark_target_removed("telegram", chat.id)

        @dp.callback_query(F.data.startswith("tg:"))
        async def on_callback(cq: CallbackQuery):
            parts = (cq.data or "").split(":")
            action = parts[1] if len(parts) > 1 else ""
            try:
                target_id = int(parts[2])
            except (IndexError, ValueError):
                await cq.answer("Bad button", show_alert=True)
                return
            chat_id = cq.message.chat.id if cq.message else None
            if chat_id is None or not await self._is_admin(chat_id, cq.from_user.id):
                await cq.answer("Only group admins can change alert settings.", show_alert=True)
                return

            if action == "onboard":
                await self.db.enable_target_alerts(target_id, chat_id)
                await self.db.apply_preset(target_id, "balanced")
                settings = await self.db.get_guild_settings(target_id)
                await cq.message.edit_text(
                    "✅ <b>Alerts are ON in this chat.</b>\n"
                    "🟡 Balanced preset: Medium + High bands.\n\n"
                    "Choose a preset or turn on fresh-launch callouts:",
                    reply_markup=self._settings_keyboard(target_id, settings),
                )
            elif action == "preset" and len(parts) > 3 and parts[3] in PRESETS:
                await self.db.apply_preset(target_id, parts[3])
                settings = await self.db.get_guild_settings(target_id)
                await cq.message.edit_text(
                    f"✅ Preset set to <b>{esc(preset_label(parts[3]))}</b> — {esc(PRESETS[parts[3]]['description'])}",
                    reply_markup=self._settings_keyboard(target_id, settings),
                )
            elif action == "fresh" and len(parts) > 3:
                on = parts[3] == "on"
                await self.db.set_launch_alerts(target_id, on)
                if on:
                    await self.db.set_fresh_channel(target_id, chat_id)
                settings = await self.db.get_guild_settings(target_id)
                await cq.message.edit_text(
                    f"⚡ Fresh launches (T+5 verified) are {'<b>ON</b>' if on else 'OFF'} in this chat.",
                    reply_markup=self._settings_keyboard(target_id, settings),
                )
            elif action == "test":
                rendered = tr.render_telegram("test", {})
                await self._send(chat_id, rendered)
            await cq.answer()

        @dp.message(Command("help"))
        async def on_help(message: Message):
            await message.answer(HELP_TEXT, reply_markup=self._add_keyboard() if message.chat.type == "private" else None)

        @dp.message(Command("status"))
        async def on_status(message: Message):
            if message.chat.type == "private":
                await message.answer("Use /status inside a group where alerts are enabled.")
                return
            target_id = await self._target_for_chat(message.chat)
            settings = await self.db.get_guild_settings(target_id) or {}
            try:
                active = await self.db.count_tracked_tokens()
            except Exception:
                active = 0
            mode = settings.get("scan_mode") or Config.DEFAULT_SCAN_MODE
            preset = settings.get("preset") or "balanced"
            channel_on = bool(settings.get("alert_channel_id"))
            lines = [
                f"<b>{esc(Config.BRAND_NAME)} — status</b>",
                f"Alerts: {'✅ ON' if channel_on else '❌ OFF'}",
                f"Preset: {esc(preset_label(preset))} · mode <code>{esc(mode)}</code>",
                f"Fresh launches: {'ON' if settings.get('launch_alerts') else 'OFF'}"
                + (f" · digest {settings.get('digest_minutes')}m" if settings.get('digest_minutes') else " · instant"),
                f"Tokens tracked right now: <b>{active}</b>",
            ]
            if settings.get("quiet_start") is not None and settings.get("quiet_end") is not None:
                lines.append(f"Quiet hours: {settings['quiet_start'] // 60:02d}:{settings['quiet_start'] % 60:02d}–"
                             f"{settings['quiet_end'] // 60:02d}:{settings['quiet_end'] % 60:02d} ({esc(settings.get('timezone') or 'UTC')})")
            await message.answer("\n".join(lines), reply_markup=self._settings_keyboard(target_id, settings) if message.chat.type != "channel" else None)

        @dp.message(Command("setmode"))
        async def on_setmode(message: Message, command: CommandObject):
            if message.chat.type == "private":
                await message.answer("Use /setmode in the group whose alerts you want to change.")
                return
            target_id = await self._target_for_chat(message.chat)
            arg = (command.args or "").strip().lower()
            if arg in PRESETS:
                if not await self._is_admin(message.chat.id, message.from_user.id):
                    await message.answer("Only group admins can change the preset.")
                    return
                await self.db.apply_preset(target_id, arg)
                await message.answer(f"✅ Preset: <b>{esc(preset_label(arg))}</b> — {esc(PRESETS[arg]['description'])}")
                return
            settings = await self.db.get_guild_settings(target_id) or {}
            await message.answer(
                "Choose a preset (admins only):\n"
                + "\n".join(f"{preset_label(p)} — {esc(PRESETS[p]['description'])}" for p in PRESET_NAMES),
                reply_markup=self._settings_keyboard(target_id, settings),
            )

        @dp.message(Command("digest"))
        async def on_digest(message: Message, command: CommandObject):
            if message.chat.type == "private":
                await message.answer("Use /digest inside a group whose alerts you want to change.")
                return
            if not await self._is_admin(message.chat.id, message.from_user.id):
                await message.answer("Only group admins can change digest settings.")
                return
            arg = (command.args or "").strip().lower()
            target_id = await self._target_for_chat(message.chat)
            if arg in ("off", "0", "instant"):
                await self.db.update_target_prefs(target_id, digest_minutes=0)
                await message.answer("⚡ Fresh launches will post instantly again.")
                return
            try:
                minutes = int(arg)
            except ValueError:
                minutes = -1
            if minutes < 1 or minutes > 120:
                await message.answer("Usage: <code>/digest 10</code> (1–120 minutes) or <code>/digest off</code>")
                return
            await self.db.update_target_prefs(target_id, digest_minutes=minutes)
            await message.answer(f"🧺 Fresh launches are now batched into one digest every <b>{minutes} minutes</b>.")

        @dp.message(Command("quiet"))
        async def on_quiet(message: Message, command: CommandObject):
            if message.chat.type == "private":
                await message.answer("Use /quiet inside a group whose alerts you want to change.")
                return
            if not await self._is_admin(message.chat.id, message.from_user.id):
                await message.answer("Only group admins can change quiet hours.")
                return
            args = (command.args or "").strip().split()
            target_id = await self._target_for_chat(message.chat)
            if args and args[0].lower() in ("off", "0"):
                await self.db.update_target_prefs(target_id, quiet_start=None, quiet_end=None)
                await message.answer("🌙 Quiet hours are off — alerts arrive around the clock.")
                return
            if len(args) < 2:
                await message.answer("Usage: <code>/quiet 23 7 Europe/London</code> or <code>/quiet off</code>")
                return
            try:
                start, end = int(args[0]), int(args[1])
            except ValueError:
                start = end = -1
            if not (0 <= start <= 23 and 0 <= end <= 23) or start == end:
                await message.answer("Hours must be 0–23 and different from each other, e.g. <code>/quiet 23 7</code>")
                return
            tz_name = args[2] if len(args) > 2 else "UTC"
            try:
                from zoneinfo import ZoneInfo
                ZoneInfo(tz_name)
            except Exception:
                await message.answer(f"Unknown timezone <code>{esc(tz_name)}</code>. Use an IANA name like Europe/London or America/New_York.")
                return
            await self.db.update_target_prefs(target_id, quiet_start=start * 60, quiet_end=end * 60, timezone=tz_name)
            await message.answer(f"🌙 Quiet hours set: <b>{start:02d}:00–{end:02d}:00</b> ({esc(tz_name)}). Alerts raised during that window arrive when it ends.")

        @dp.message(Command("history"))
        async def on_history(message: Message, command: CommandObject):
            try:
                conditions = parse_history_filter((command.args or "").strip() or None)
            except FilterError as exc:
                await message.answer(f"Filter syntax: {esc(str(exc))}\nExample: <code>volume&gt;5k band:high age&lt;30m</code>")
                return
            rows = await self.db.get_history(conditions, 8)
            rows = [r for r in (rows or []) if has_valid_identity(r.get("name"), r.get("symbol"), r.get("mint_address"))]
            if not rows:
                await message.answer("No tokens match that filter yet.")
                return
            await message.answer("\n\n".join(_coin_line_html(r) for r in rows[:8])[:4000])

        @dp.message(Command("top"))
        async def on_top(message: Message, command: CommandObject):
            try:
                limit = max(1, min(int((command.args or "5").strip()), 10))
            except ValueError:
                limit = 5
            rows = await self.db.get_top_coins(limit)
            rows = [r for r in (rows or []) if has_valid_identity(r.get("name"), r.get("symbol"), r.get("mint_address"))]
            if not rows:
                await message.answer("Nothing tracked yet.")
                return
            await message.answer("🏆 <b>Top by score</b>\n\n" + "\n\n".join(_coin_line_html(r) for r in rows)[:3900])

        @dp.message(Command("milestones"))
        async def on_milestones(message: Message, command: CommandObject):
            try:
                limit = max(1, min(int((command.args or "5").strip()), 10))
            except ValueError:
                limit = 5
            rows = await self.db.get_recent_milestones(limit)
            if not rows:
                await message.answer("No milestones yet.")
                return
            lines = ["📈 <b>Recent milestones</b>"]
            for r in rows:
                mint = r.get("mint_address") or ""
                lines.append(
                    f"• <b>{esc(r.get('name') or 'Unknown')}</b> (<code>{esc(r.get('symbol') or '???')}</code>) "
                    f"— <b>{float(r.get('multiplier') or 0):g}x</b> · MC {usd(r.get('market_cap_at_milestone')) or '—'} · "
                    f"<a href=\"https://dexscreener.com/solana/{esc(mint)}\">chart</a>"
                )
            await message.answer("\n".join(lines)[:3900])

        @dp.message(Command("checktoken"))
        async def on_checktoken(message: Message, command: CommandObject):
            mint = (command.args or "").strip().split()[0] if (command.args or "").strip() else ""
            if not mint or not is_valid_solana_address(mint):
                await message.answer("Usage: <code>/checktoken &lt;mint address&gt;</code>")
                return
            row = await self.db.get_coin_by_mint(mint)
            if not row or not has_valid_identity(row.get("name"), row.get("symbol"), mint):
                await message.answer("I don't track that token. Post its CA (or /call it) and I'll pick it up.")
                return
            lines = [
                f"🔍 <b>{esc(row.get('name'))}</b> (<code>{esc(row.get('symbol'))}</code>) · "
                f"<b>{esc((row.get('score_label') or 'low').upper())}</b> · score {int(row.get('score') or 0)}/100",
                f"Market cap: {usd(row.get('current_market_cap')) or '—'} · Initial: {usd(row.get('first_seen_market_cap')) or '—'} · ATH: {usd(row.get('ath_market_cap')) or '—'}",
                f"Liquidity: {usd(row.get('liquidity')) or '—'} · Vol 24h: {usd(row.get('volume_24h')) or '—'} · Vol 1h: {usd(row.get('volume_1h')) or '—'}",
            ]
            if row.get("current_multiple") and row.get("max_multiple"):
                lines.append(f"Multiple: {float(row['current_multiple']):.2f}x now · best {float(row['max_multiple']):g}x")
            dev = row.get("dev_wallet")
            if dev:
                rep = await self.db.get_dev_reputation(dev)
                rep_txt = f" · {rep['launched']} launched / {rep['rugged']} rugged" if rep else ""
                lines.append(f"Dev: <a href=\"https://solscan.io/account/{esc(dev)}\">{esc(dev[:6])}…{esc(dev[-4:])}</a>{esc(rep_txt)}")
            if row.get("red_flags"):
                lines.append(f"Flags: {esc(str(row['red_flags'])[:200])}")
            if row.get("rugged"):
                lines.append(f"⚠️ Rugged: {esc(str(row.get('rug_reason') or '')[:160])}")
            lines.append(f"<code>{esc(mint)}</code>")
            await message.answer("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="📊 DexScreener", url=f"https://dexscreener.com/solana/{mint}"),
                InlineKeyboardButton(text="🔍 Solscan", url=f"https://solscan.io/token/{mint}"),
            ]]))

        @dp.message(Command("leaderboard"))
        async def on_leaderboard(message: Message, command: CommandObject):
            if message.chat.type == "private":
                await message.answer("Use /leaderboard inside a group.")
                return
            target_id = await self._target_for_chat(message.chat)
            try:
                days = max(1, min(int((command.args or "7").strip()), 90))
            except ValueError:
                days = Config.LEADERBOARD_DEFAULT_DAYS
            rows = await self.db.get_call_leaderboard(target_id, days, Config.LEADERBOARD_MAX_ROWS)
            if not rows:
                await message.answer("No calls recorded in this chat yet. Be the first: /call &lt;mint&gt;")
                return
            lines = [f"🏆 <b>Top callers — last {days}d</b>"]
            medals = ["🥇", "🥈", "🥉"]
            for i, r in enumerate(rows):
                best = f"{float(r['best_multiple']):g}x" if r.get("best_multiple") else "—"
                lines.append(
                    f"{medals[i] if i < 3 else f'{i + 1}.'} <b>{esc(r.get('user_name') or 'anon')}</b> — "
                    f"best <b>{best}</b> · {int(r.get('calls') or 0)} calls"
                )
            await message.answer("\n".join(lines))

        @dp.message(Command("call"))
        async def on_call(message: Message, command: CommandObject):
            if message.chat.type == "private":
                await message.answer("Use /call &lt;mint&gt; inside a group.")
                return
            mint = (command.args or "").strip().split()[0] if (command.args or "").strip() else ""
            if not mint or not is_valid_solana_address(mint):
                await message.answer("Usage: <code>/call &lt;mint address&gt;</code>")
                return
            if self.calls is None:
                await message.answer("Call tracking is not available right now.")
                return
            target_id = await self._target_for_chat(message.chat)
            result = await self.calls.record_call(
                target_id, message.chat.id, message.message_id,
                message.from_user.id, message.from_user.full_name or "anon", mint,
            )
            await self._answer_call(message, result, mint)

        @dp.message(Command("screen"))
        async def on_screen(message: Message, command: CommandObject):
            text = (command.args or "").strip()
            if not text:
                await message.answer(
                    "Describe what you want in plain English, e.g.\n"
                    "<i>tokens younger than 5 minutes, dev never rugged, mc between 20k and 80k, buy volume over 10k</i>"
                )
                return
            try:
                from ai import screen_to_filter
                flt = await screen_to_filter(text)
            except Exception as exc:
                print(f"AI screen error: {type(exc).__name__}: {exc}")
                flt = None
            if not flt:
                await message.answer("AI filter is not configured right now. Try /history with the filter syntax instead.")
                return
            try:
                conditions = parse_history_filter(flt)
            except FilterError:
                await message.answer(f"I translated that to <code>{esc(flt)}</code> but it isn't valid syntax. Try /history instead.")
                return
            rows = await self.db.get_history(conditions, 8)
            rows = [r for r in (rows or []) if has_valid_identity(r.get("name"), r.get("symbol"), r.get("mint_address"))]
            header = f"🤖 <code>{esc(flt)}</code>\n\n"
            if not rows:
                await message.answer(header + "No tokens match right now.")
                return
            await message.answer(header + "\n\n".join(_coin_line_html(r) for r in rows)[:3400])

    async def _answer_call(self, message, result, mint):
        status = (result or {}).get("status")
        if status == "recorded":
            entry = usd((result or {}).get("entry_mc"))
            await message.reply(
                f"✅ <b>Call recorded</b> for <code>{esc(mint)}</code>" + (f" at {entry}" if entry else "")
                + ". Milestones measured from your call will credit you here."
            )
        elif status == "duplicate":
            await message.reply("Someone in this chat already made the first call on this token.")
        elif status == "not_tracked":
            await message.reply("I couldn't find a market for that address on DexScreener.")
        else:
            await message.reply("That address doesn't look like a Solana token mint.")
