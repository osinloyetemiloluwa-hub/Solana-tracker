"""Discord front-end.

Delivery goes through the shared outbox (see outbox.py): this file only knows
how to turn an outbox payload into a Discord message and how to run the
gateway client. Web/API/Telegram wiring lives in main.py.
"""
import asyncio
import contextlib
import re
import time

import discord
from discord import app_commands
from discord.ext import commands

from config import Config
from db import Database
from outbox import Outbox
from render import render_discord
from scanner import Scanner
from telegram_bot import TelegramService
from wallets import WalletTracker
from wallet_monitor import WalletMonitor
from wallet_signals import WalletSignalEngine

SOLANA_RE = re.compile(r"\b[1-9A-HJ-NP-Za-km-z]{32,44}\b")
ETH_RE = re.compile(r"\b0x[a-fA-F0-9]{40}\b")


class MemeTrackerBot(commands.Bot):
    def __init__(self, intents=None):
        if intents is None:
            intents = discord.Intents.default()
            intents.message_content = Config.ENABLE_MESSAGE_SCANNING
            intents.guilds = True
        super().__init__(command_prefix="!", intents=intents, help_command=None)

        self.db = Database()
        self.started_at = time.time()
        self.scanner = None
        self.wallet_tracker = WalletTracker()
        self.wallet_monitor = None
        self.wallet_signals = None
        self.outbox = None
        self.telegram = None
        self.bg_task = None

    # ------------------------------------------------------------------ startup
    async def setup_hook(self):
        await self.db.connect()
        print("Database connected")

        self.outbox = Outbox(self.db)
        self.outbox.set_sender("discord", self._deliver_discord)

        self.scanner = Scanner(self, self.db)
        await self.scanner.initialize()

        self.wallet_monitor = WalletMonitor(self)
        self.wallet_signals = WalletSignalEngine(self)
        await self.wallet_monitor.start()

        await self.load_extension("commands")

        if Config.telegram_enabled():
            try:
                self.telegram = TelegramService(self.db, self.outbox)
                self.telegram.calls = self.scanner.calls
                self.outbox.set_sender("telegram", self.telegram.deliver)
                await self.telegram.start()
            except Exception as exc:
                print(f"Telegram failed to start (Discord continues without it): {type(exc).__name__}: {exc}")
                self.telegram = None

        await self.outbox.start()

        # ---------------------------- context menus (no message intent needed) ----
        @self.tree.context_menu(name="📋 Copy CA / Wallet")
        async def copy_ca_app(interaction: discord.Interaction, message: discord.Message):
            text = message.content or ""
            sol = SOLANA_RE.findall(text)
            eth = ETH_RE.findall(text)
            if not sol and not eth:
                return await interaction.response.send_message(
                    "No Solana or Ethereum address found in this message.", ephemeral=True
                )
            if sol:
                mint = sol[0]
                embed = discord.Embed(
                    title="🔗 Address detected", color=discord.Color.purple(),
                    description=f"`{mint}`",
                )
                embed.add_field(name="Chart", value=f"[DexScreener](https://dexscreener.com/solana/{mint})", inline=True)
                embed.add_field(name="Explorer", value=f"[Solscan](https://solscan.io/token/{mint})", inline=True)
            else:
                addr = eth[0]
                embed = discord.Embed(
                    title="🔗 Address detected", color=discord.Color.purple(),
                    description=f"`{addr}`",
                )
                embed.add_field(name="Explorer", value=f"[Etherscan](https://etherscan.io/address/{addr})", inline=True)
            await interaction.response.send_message(embed=embed, ephemeral=True)

        @self.tree.context_menu(name="🎯 Track as call")
        async def track_call_app(interaction: discord.Interaction, message: discord.Message):
            from callers import extract_mints
            mints = extract_mints(message.content or "")
            if not mints:
                return await interaction.response.send_message(
                    "No Solana contract address found in that message.", ephemeral=True
                )
            if message.author.bot or message.guild is None or self.scanner is None:
                return await interaction.response.send_message(
                    "Calls can only be recorded from a member's message in a server.", ephemeral=True
                )
            await interaction.response.defer(ephemeral=True)
            try:
                result = await self.scanner.calls.record_call(
                    message.guild.id, message.channel.id, message.id,
                    message.author.id,
                    getattr(message.author, "display_name", None) or str(message.author),
                    mints[0],
                )
            except Exception as exc:
                print(f"Track-as-call error: {type(exc).__name__}: {exc}")
                return await interaction.followup.send("Could not record that call.", ephemeral=True)
            status = (result or {}).get("status")
            if status == "recorded":
                msg = f"✅ Recorded as first call by {message.author.mention} on `{mints[0]}`."
            elif status == "duplicate":
                msg = "This server already has a first caller on that token."
            elif status == "not_tracked":
                msg = "No DexScreener market found for that address."
            else:
                msg = "That doesn't look like a Solana token mint."
            await interaction.followup.send(msg, ephemeral=True)
        # ---------------------------------------------------------------------------

        # Single global sync (public bots must use global commands).
        try:
            synced = await self.tree.sync()
            print(f"Global sync: {len(synced)} command(s) registered app-wide")
        except discord.HTTPException as exc:
            if exc.status == 429:
                print("Global command sync rate-limited (HTTP 429); will retry on next boot")
            else:
                print(f"Global command sync failed: HTTP {exc.status}: {exc}")
        except Exception as exc:
            print(f"Global command sync failed: {type(exc).__name__}: {exc}")

        self.bg_task = asyncio.create_task(self.scanner.start(), name="solana-scanner")

    # ------------------------------------------------------------------ events
    async def on_ready(self):
        print(f"Logged in as {self.user}")
        print(f"Connected to {len(self.guilds)} guilds")
        if self.telegram and self.telegram.username:
            print(f"Telegram @{self.telegram.username} is active")
        try:
            await self.change_presence(
                activity=discord.Activity(type=discord.ActivityType.watching, name="Solana memes")
            )
        except discord.HTTPException as exc:
            print(f"Presence update skipped: HTTP {exc.status}")

        for guild in self.guilds:
            try:
                await self.db.get_or_create_guild(guild.id)
            except Exception as exc:
                print(f"Guild initialization failed for {guild.id}: {exc}")

    async def on_message(self, message):
        # Silent first-caller tracking (needs the Message Content intent).
        if not Config.ENABLE_MESSAGE_SCANNING:
            return
        if self.scanner and getattr(self.scanner, "calls", None):
            await self.scanner.calls.handle_message(message)

    async def on_guild_join(self, guild):
        await self.db.get_or_create_guild(guild.id)
        print(f"Joined guild: {guild.name} ({guild.id})")
        try:
            channel = guild.system_channel
            if not (channel and channel.permissions_for(guild.me).send_messages):
                channel = next(
                    (c for c in guild.text_channels if c.permissions_for(guild.me).send_messages), None
                )
            if channel is None:
                return
            from commands import OnboardingView
            embed = discord.Embed(
                title=f"👋 Thanks for adding {Config.BRAND_NAME}!",
                description=(
                    "Real-time Solana meme coin alerts: ⚡ fresh launches · scored bands · "
                    "🔥 migrations · 📈 milestones · ⚠️ rug follow-ups.\n\n"
                    "Pick the alerts channel and a preset below — one tap each. "
                    "(Manage Server permission is required for these buttons.)"
                ),
                color=discord.Color.blurple(),
            )
            await channel.send(embed=embed, view=OnboardingView(self, guild.id))
        except Exception as exc:
            print(f"Onboarding message failed for {guild.id}: {type(exc).__name__}: {exc}")

    async def on_guild_remove(self, guild):
        print(f"Removed from guild: {guild.name} ({guild.id})")
        try:
            await self.db.mark_target_removed("discord", guild.id)
        except Exception as exc:
            print(f"Guild removal cleanup failed for {guild.id}: {exc}")

    async def on_app_command_error(self, interaction: discord.Interaction, error):
        original = getattr(error, "original", error)
        print(f"App command error: {type(original).__name__}: {original}")
        message = "The command could not be completed. Please try again."
        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except Exception as exc:
            print(f"Could not report app command error: {type(exc).__name__}: {exc}")

    # ------------------------------------------------------------------ delivery
    async def _deliver_discord(self, row):
        """Outbox sender for Discord. Returns the message id; raises on failure."""
        kind = row.get("kind") or "test"
        payload = row.get("payload") or {}
        try:
            embed, view = render_discord(kind, payload)
        except Exception as exc:
            # Renderers are pure: a malformed payload fails the same way on
            # every retry, so dead-letter it instead of burning attempts.
            err = RuntimeError(f"Render failed for {kind}: {exc}")
            err.permanent = True
            raise err
        channel_id = int(row["destination_id"])

        target = payload.get("_target") or {}
        ping_role = target.get("ping_role_id")
        band = str((payload.get("score_data") or {}).get("label") or "").lower()
        content, allowed = None, discord.AllowedMentions.none()
        if kind == "band" and ping_role and band == "high":
            try:
                role_id = int(ping_role)
            except (TypeError, ValueError):
                role_id = None
            if role_id:
                content = f"<@&{role_id}>"
                allowed = discord.AllowedMentions(
                    everyone=False, users=False, roles=[discord.Object(id=role_id)]
                )
        kwargs = {"embed": embed, "allowed_mentions": allowed}
        if view is not None:
            kwargs["view"] = view
        if content:
            kwargs["content"] = content
        try:
            channel = self.get_channel(channel_id) or await self.fetch_channel(channel_id)
            msg = await channel.send(**kwargs)
            return msg.id
        except (discord.Forbidden, discord.NotFound) as exc:
            # No access / channel deleted: retrying can never succeed.
            err = RuntimeError(f"{type(exc).__name__}: {exc}")
            err.permanent = True
            raise err
        except discord.HTTPException as exc:
            if 400 <= exc.status < 500 and exc.status != 429:
                # Client error (e.g. invalid embed): the same payload will
                # fail identically on every retry.
                err = RuntimeError(f"HTTP {exc.status}: {exc}")
                err.permanent = True
                raise err
            raise

    async def send_discord_alert(self, channel_id, *, embed=None, view=None, content=None,
                                 is_token_alert=False):
        """Direct one-off send used by scripts/tests; normal delivery uses the outbox."""
        channel = self.get_channel(int(channel_id)) or await self.fetch_channel(int(channel_id))
        return await channel.send(
            content=content, embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none()
        )

    async def close(self):
        if self.scanner:
            await self.scanner.stop()
        if self.bg_task:
            self.bg_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.bg_task
            self.bg_task = None
        if self.outbox:
            await self.outbox.stop()
        if self.telegram:
            await self.telegram.stop()
        if self.scanner:
            await self.scanner.close()
        if self.wallet_monitor:
            await self.wallet_monitor.close()
        await self.db.close()
        await super().close()


async def run_discord_forever(bot):
    delay = Config.DISCORD_LOGIN_RETRY_INITIAL
    while True:
        try:
            await bot.start(Config.DISCORD_TOKEN, reconnect=True)
            print("Discord connection ended; reconnecting in 15s")
            delay = Config.DISCORD_LOGIN_RETRY_INITIAL
            await asyncio.sleep(15)
        except discord.HTTPException as exc:
            if exc.status == 429:
                print(
                    "Discord/Cloudflare rate limit during login (HTTP 429/1015). "
                    f"Waiting {delay}s before trying again."
                )
                await asyncio.sleep(delay)
                delay = min(delay * 2, Config.DISCORD_LOGIN_RETRY_MAX)
                continue
            print(f"Discord HTTP error during startup: {exc}. Retrying in 30s")
            await asyncio.sleep(30)
        except (discord.LoginFailure, discord.PrivilegedIntentsRequired) as exc:
            print(f"Discord configuration error: {exc}")
            raise
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"Discord connection error: {type(exc).__name__}: {exc}. Retrying in 30s")
            await asyncio.sleep(30)
