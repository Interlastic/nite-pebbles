"""
Nite-Pebbles Utilities: SQL-backed AFK status & Persistent Reminders.

Provides:
- /afk [reason]: Per-guild AFK status with auto-clear on message and mention notices.
- /remind <when> <message>: Persistent reminders surviving bot restarts.
- /reminders: Interactive Components V2 list with cancel buttons.
- /ask settings_registry integration for afk.enabled and afk.show_duration.
"""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

import discord
from discord import app_commands, ui
from discord.ext import commands, tasks

from core.db_manager import db
from locales import get_string, resolve_locale
from ui_templates import template

# ---------------------------------------------------------------------------
# Constants & Storage Keys (SQL via core.db_manager)
# ---------------------------------------------------------------------------

AFK_GLOBAL_KEY = "nite_pebbles_afk_records"
REMINDERS_GLOBAL_KEY = "nite_pebbles_reminders"

MIN_REMINDER_SECONDS = 30
MAX_REMINDER_SECONDS = 365 * 86400  # 365 days
MAX_ACTIVE_REMINDERS_PER_USER = 25
MAX_REMINDER_MESSAGE_LENGTH = 500
MAX_AFK_REASON_LENGTH = 200
AFK_MENTION_COOLDOWN_SECONDS = 30

_DURATION_TOKEN_RE = re.compile(
    r"(\d+)\s*(weeks?|wks?|w|days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)",
    re.IGNORECASE,
)

_UNIT_MULTIPLIERS = {
    "s": 1,
    "sec": 1,
    "secs": 1,
    "second": 1,
    "seconds": 1,
    "m": 60,
    "min": 60,
    "mins": 60,
    "minute": 60,
    "minutes": 60,
    "h": 3600,
    "hr": 3600,
    "hrs": 3600,
    "hour": 3600,
    "hours": 3600,
    "d": 86400,
    "day": 86400,
    "days": 86400,
    "w": 604800,
    "wk": 604800,
    "wks": 604800,
    "week": 604800,
    "weeks": 604800,
}


# ---------------------------------------------------------------------------
# Pure Helpers (Unit-Testable)
# ---------------------------------------------------------------------------

def parse_duration(raw: str) -> Optional[int]:
    """
    Parse a human-readable duration string (e.g. '10m', '2h30m', '1d 12h', '45s')
    into total seconds. Returns None if invalid or zero.
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None

    pos = 0
    total = 0
    matched_any = False
    for match in _DURATION_TOKEN_RE.finditer(text):
        # Ensure nothing except whitespace appears between tokens
        gap = text[pos : match.start()]
        if gap.strip():
            return None
        amount = int(match.group(1))
        unit = match.group(2).lower()
        multiplier = _UNIT_MULTIPLIERS.get(unit)
        if multiplier is None:
            return None
        total += amount * multiplier
        matched_any = True
        pos = match.end()

    if not matched_any or text[pos:].strip():
        return None
    if total <= 0:
        return None
    return total


def validate_reminder_duration(seconds: Optional[int]) -> Tuple[bool, Optional[str]]:
    """
    Validate parsed reminder duration against min/max bounds.
    Returns (is_valid, error_locale_key).
    """
    if seconds is None or seconds <= 0:
        return False, "reminders.errors.invalid_duration"
    if seconds < MIN_REMINDER_SECONDS:
        return False, "reminders.errors.too_short"
    if seconds > MAX_REMINDER_SECONDS:
        return False, "reminders.errors.too_long"
    return True, None


def format_duration(seconds: float) -> str:
    """Format a duration in seconds into a compact human-readable string."""
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)

    parts: List[str] = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if secs or not parts:
        parts.append(f"{secs}s")
    return " ".join(parts[:3])


def normalize_afk_reason(reason: Optional[str], max_len: int = MAX_AFK_REASON_LENGTH) -> str:
    """Trim and bound an AFK reason string."""
    if not reason:
        return ""
    cleaned = " ".join(str(reason).split()).strip()
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


def get_due_reminders(
    reminders: List[Dict[str, Any]], now: Optional[float] = None
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Split reminders into (due, remaining) based on due_at <= now."""
    current = time.time() if now is None else float(now)
    due: List[Dict[str, Any]] = []
    remaining: List[Dict[str, Any]] = []
    for item in reminders:
        if not isinstance(item, dict):
            continue
        try:
            due_at = float(item.get("due_at", 0))
        except (TypeError, ValueError):
            continue
        if due_at <= current:
            due.append(item)
        else:
            remaining.append(item)
    return due, remaining


class _LocaleContext:
    """Lightweight context object compatible with locales.resolve_locale()."""

    def __init__(self, user_id: int, guild_id: Optional[int] = None):
        self.user = type("User", (), {"id": user_id})()
        self.author = self.user
        self.guild_id = guild_id
        self.guild = type("Guild", (), {"id": guild_id})() if guild_id else None


# ---------------------------------------------------------------------------
# Components V2 Interactive Reminders List
# ---------------------------------------------------------------------------

class RemindersListView(ui.LayoutView):
    """Components V2 interactive view listing a user's active reminders with cancel buttons."""

    def __init__(self, cog: "Utilities", user_id: int, lang: str, reminders: List[Dict[str, Any]]):
        super().__init__(timeout=300)
        self.cog = cog
        self.user_id = user_id
        self.lang = lang
        self.reminders = reminders
        self._build()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            err_lang = await resolve_locale(interaction)
            view = template.error(
                title=get_string("reminders.errors.not_yours_title", err_lang),
                message=get_string("reminders.errors.not_yours_desc", err_lang),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return False
        return True

    def _build(self) -> None:
        self.clear_items()
        title = get_string("reminders.list.title", self.lang)
        if not self.reminders:
            body = get_string("reminders.list.empty", self.lang)
            self.add_item(
                ui.Container(
                    ui.TextDisplay(content=f"## {title}"),
                    ui.Separator(visible=True),
                    ui.TextDisplay(content=body),
                    accent_colour=discord.Color.blurple(),
                )
            )
            return

        shown = self.reminders[:10]
        lines: List[str] = []
        for idx, rem in enumerate(shown, start=1):
            due_ts = int(rem.get("due_at", 0))
            msg = str(rem.get("message", ""))
            if len(msg) > 80:
                msg = msg[:77].rstrip() + "..."
            lines.append(
                get_string(
                    "reminders.list.entry",
                    self.lang,
                    index=idx,
                    timestamp=f"<t:{due_ts}:R>",
                    full_time=f"<t:{due_ts}:f>",
                    message=msg,
                )
            )

        footer = get_string(
            "reminders.list.footer",
            self.lang,
            count=len(self.reminders),
            limit=MAX_ACTIVE_REMINDERS_PER_USER,
        )

        self.add_item(
            ui.Container(
                ui.TextDisplay(content=f"## {title}"),
                ui.Separator(visible=True),
                ui.TextDisplay(content="\n".join(lines)),
                ui.Separator(visible=True),
                ui.TextDisplay(content=f"-# {footer}"),
                accent_colour=discord.Color.blurple(),
            )
        )

        # Up to 5 cancel buttons per row, max 2 rows (10 reminders shown)
        for row_start in range(0, len(shown), 5):
            row_buttons: List[ui.Button] = []
            for offset, rem in enumerate(shown[row_start : row_start + 5]):
                idx = row_start + offset + 1
                rem_id = str(rem.get("id", ""))
                btn = ui.Button(
                    label=get_string("reminders.list.cancel_btn", self.lang, index=idx),
                    style=discord.ButtonStyle.danger,
                )

                async def _cancel_cb(interaction: discord.Interaction, target_id: str = rem_id):
                    removed = await self.cog.cancel_reminder(self.user_id, target_id)
                    if not removed:
                        err_view = template.warning(
                            title=get_string("reminders.errors.already_gone_title", self.lang),
                            message=get_string("reminders.errors.already_gone_desc", self.lang),
                        )
                        await interaction.response.send_message(view=err_view, ephemeral=True)
                        return
                    self.reminders = await self.cog.get_user_reminders(self.user_id)
                    self._build()
                    await interaction.response.edit_message(view=self)

                btn.callback = _cancel_cb
                row_buttons.append(btn)
            if row_buttons:
                self.add_item(ui.ActionRow(*row_buttons))


# ---------------------------------------------------------------------------
# Cog Implementation
# ---------------------------------------------------------------------------

class Utilities(commands.Cog):
    """SQL-backed AFK status and persistent reminders."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._afk_lock = asyncio.Lock()
        self._reminder_lock = asyncio.Lock()
        self._afk_mention_cooldowns: Dict[Tuple[int, int], float] = {}

    async def cog_load(self) -> None:
        if not self.reminder_loop.is_running():
            self.reminder_loop.start()

    async def cog_unload(self) -> None:
        if self.reminder_loop.is_running():
            self.reminder_loop.cancel()

    # -- AFK SQL Helpers ----------------------------------------------------

    async def _load_afk_records(self) -> Dict[str, Dict[str, Dict[str, Any]]]:
        raw = await db.get_global_data(AFK_GLOBAL_KEY)
        return raw if isinstance(raw, dict) else {}

    async def _save_afk_records(self, records: Dict[str, Dict[str, Dict[str, Any]]]) -> None:
        await db.save_global_data(AFK_GLOBAL_KEY, records)

    async def set_afk(self, guild_id: int, user_id: int, reason: str, since: Optional[float] = None) -> Dict[str, Any]:
        entry = {
            "reason": normalize_afk_reason(reason),
            "since": float(time.time() if since is None else since),
        }
        async with self._afk_lock:
            records = await self._load_afk_records()
            guild_map = records.setdefault(str(guild_id), {})
            guild_map[str(user_id)] = entry
            await self._save_afk_records(records)
        return entry

    async def clear_afk(self, guild_id: int, user_id: int) -> Optional[Dict[str, Any]]:
        async with self._afk_lock:
            records = await self._load_afk_records()
            guild_map = records.get(str(guild_id))
            if not isinstance(guild_map, dict):
                return None
            removed = guild_map.pop(str(user_id), None)
            if removed is not None:
                if not guild_map:
                    records.pop(str(guild_id), None)
                await self._save_afk_records(records)
            return removed

    async def get_guild_afk_map(self, guild_id: int) -> Dict[str, Dict[str, Any]]:
        records = await self._load_afk_records()
        guild_map = records.get(str(guild_id))
        return dict(guild_map) if isinstance(guild_map, dict) else {}

    # -- Reminder SQL Helpers -----------------------------------------------

    async def _load_reminders(self) -> List[Dict[str, Any]]:
        raw = await db.get_global_data(REMINDERS_GLOBAL_KEY)
        return list(raw) if isinstance(raw, list) else []

    async def _save_reminders(self, reminders: List[Dict[str, Any]]) -> None:
        await db.save_global_data(REMINDERS_GLOBAL_KEY, reminders)

    async def get_user_reminders(self, user_id: int) -> List[Dict[str, Any]]:
        all_reminders = await self._load_reminders()
        mine = [r for r in all_reminders if isinstance(r, dict) and int(r.get("user_id", 0)) == user_id]
        mine.sort(key=lambda r: float(r.get("due_at", 0)))
        return mine

    async def add_reminder(
        self,
        user_id: int,
        message: str,
        due_at: float,
        guild_id: Optional[int] = None,
        channel_id: Optional[int] = None,
    ) -> Tuple[Optional[Dict[str, Any]], bool]:
        """Add a reminder if under the per-user cap. Returns (reminder, cap_reached)."""
        async with self._reminder_lock:
            all_reminders = await self._load_reminders()
            user_count = sum(
                1 for r in all_reminders if isinstance(r, dict) and int(r.get("user_id", 0)) == user_id
            )
            if user_count >= MAX_ACTIVE_REMINDERS_PER_USER:
                return None, True
            entry = {
                "id": uuid.uuid4().hex[:10],
                "user_id": int(user_id),
                "guild_id": int(guild_id) if guild_id is not None else None,
                "channel_id": int(channel_id) if channel_id is not None else None,
                "message": str(message)[:MAX_REMINDER_MESSAGE_LENGTH],
                "created_at": time.time(),
                "due_at": float(due_at),
            }
            all_reminders.append(entry)
            await self._save_reminders(all_reminders)
            return entry, False

    async def cancel_reminder(self, user_id: int, reminder_id: str) -> bool:
        async with self._reminder_lock:
            all_reminders = await self._load_reminders()
            kept = [
                r
                for r in all_reminders
                if not (
                    isinstance(r, dict)
                    and int(r.get("user_id", 0)) == user_id
                    and str(r.get("id", "")) == str(reminder_id)
                )
            ]
            if len(kept) == len(all_reminders):
                return False
            await self._save_reminders(kept)
            return True

    # -- Guild AFK Config Helper --------------------------------------------

    async def _get_afk_config(self, guild_id: int) -> Tuple[bool, bool]:
        settings = await self.bot.server_settings.get_settings(guild_id)
        afk_cfg = settings.get("afk") if isinstance(settings, dict) else None
        if not isinstance(afk_cfg, dict):
            return True, True
        return bool(afk_cfg.get("enabled", True)), bool(afk_cfg.get("show_duration", True))

    # -- Slash Commands -----------------------------------------------------

    @app_commands.command(name="afk", description="Set your AFK status on this server")
    @app_commands.describe(reason="Optional reason for being AFK")
    async def afk_command(self, interaction: discord.Interaction, reason: Optional[str] = None) -> None:
        lang = await resolve_locale(interaction)
        if interaction.guild is None:
            view = template.error(
                title=get_string("afk.errors.guild_only_title", lang),
                message=get_string("afk.errors.guild_only_desc", lang),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        enabled, _ = await self._get_afk_config(interaction.guild.id)
        if not enabled:
            view = template.warning(
                title=get_string("afk.errors.disabled_title", lang),
                message=get_string("afk.errors.disabled_desc", lang),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        cleaned_reason = normalize_afk_reason(reason)
        await self.set_afk(interaction.guild.id, interaction.user.id, cleaned_reason)

        if cleaned_reason:
            msg = get_string("afk.set.with_reason", lang, reason=cleaned_reason)
        else:
            msg = get_string("afk.set.no_reason", lang)

        view = template.success(
            title=get_string("afk.set.title", lang),
            message=msg,
        )
        await interaction.response.send_message(view=view)

    @app_commands.command(name="remind", description="Set a persistent reminder")
    @app_commands.describe(
        when="When to remind you (e.g. 10m, 2h30m, 1d)",
        message="What you want to be reminded about",
    )
    async def remind_command(
        self, interaction: discord.Interaction, when: str, message: str
    ) -> None:
        lang = await resolve_locale(interaction)
        seconds = parse_duration(when)
        is_valid, err_key = validate_reminder_duration(seconds)
        if not is_valid or seconds is None:
            view = template.error(
                title=get_string("reminders.errors.title", lang),
                message=get_string(err_key or "reminders.errors.invalid_duration", lang),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        cleaned_msg = message.strip()
        if not cleaned_msg:
            view = template.error(
                title=get_string("reminders.errors.title", lang),
                message=get_string("reminders.errors.empty_message", lang),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        due_at = time.time() + seconds
        entry, cap_reached = await self.add_reminder(
            user_id=interaction.user.id,
            message=cleaned_msg,
            due_at=due_at,
            guild_id=interaction.guild.id if interaction.guild else None,
            channel_id=interaction.channel.id if interaction.channel else None,
        )
        if cap_reached or entry is None:
            view = template.warning(
                title=get_string("reminders.errors.limit_title", lang),
                message=get_string(
                    "reminders.errors.limit_desc", lang, limit=MAX_ACTIVE_REMINDERS_PER_USER
                ),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        due_ts = int(due_at)
        view = template.success(
            title=get_string("reminders.created.title", lang),
            message=get_string(
                "reminders.created.desc",
                lang,
                message=entry["message"],
                relative=f"<t:{due_ts}:R>",
                full_time=f"<t:{due_ts}:f>",
            ),
        )
        await interaction.response.send_message(view=view, ephemeral=True)

    @app_commands.command(name="reminders", description="View and manage your active reminders")
    async def reminders_command(self, interaction: discord.Interaction) -> None:
        lang = await resolve_locale(interaction)
        mine = await self.get_user_reminders(interaction.user.id)
        view = RemindersListView(self, interaction.user.id, lang, mine)
        await interaction.response.send_message(view=view, ephemeral=True)

    # -- AFK Message Listener -----------------------------------------------

    @commands.Cog.listener("on_message")
    async def on_message_afk(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is None:
            return

        guild_id = message.guild.id
        enabled, show_duration = await self._get_afk_config(guild_id)
        if not enabled:
            return

        guild_afk = await self.get_guild_afk_map(guild_id)
        if not guild_afk:
            return

        now = time.time()

        # 1. Auto-clear sender's AFK status
        sender_key = str(message.author.id)
        if sender_key in guild_afk:
            cleared = await self.clear_afk(guild_id, message.author.id)
            if cleared is not None:
                lang = await resolve_locale(message)
                since = float(cleared.get("since", now))
                if show_duration:
                    desc = get_string(
                        "afk.cleared.with_duration",
                        lang,
                        user=message.author.mention,
                        duration=format_duration(now - since),
                    )
                else:
                    desc = get_string("afk.cleared.simple", lang, user=message.author.mention)
                view = template.message(
                    title=get_string("afk.cleared.title", lang),
                    message=desc,
                )
                try:
                    await message.channel.send(view=view)
                except (discord.Forbidden, discord.HTTPException):
                    pass

        # 2. Notify when mentioning AFK user(s)
        if not message.mentions:
            return

        afk_lines: List[str] = []
        seen_ids = set()
        lang: Optional[str] = None

        for target in message.mentions:
            if target.bot or target.id == message.author.id or target.id in seen_ids:
                continue
            seen_ids.add(target.id)
            entry = guild_afk.get(str(target.id))
            if not entry:
                continue

            cd_key = (message.channel.id, target.id)
            last_notified = self._afk_mention_cooldowns.get(cd_key, 0.0)
            if now - last_notified < AFK_MENTION_COOLDOWN_SECONDS:
                continue
            self._afk_mention_cooldowns[cd_key] = now

            if lang is None:
                lang = await resolve_locale(message)

            reason = entry.get("reason", "")
            since_ts = int(float(entry.get("since", now)))
            if reason and show_duration:
                line = get_string(
                    "afk.mention.with_reason_and_time",
                    lang,
                    user=target.display_name,
                    reason=reason,
                    since=f"<t:{since_ts}:R>",
                )
            elif reason:
                line = get_string(
                    "afk.mention.with_reason",
                    lang,
                    user=target.display_name,
                    reason=reason,
                )
            elif show_duration:
                line = get_string(
                    "afk.mention.with_time",
                    lang,
                    user=target.display_name,
                    since=f"<t:{since_ts}:R>",
                )
            else:
                line = get_string("afk.mention.simple", lang, user=target.display_name)
            afk_lines.append(line)

        if afk_lines and lang is not None:
            view = template.message(
                title=get_string("afk.mention.title", lang),
                message="\n".join(afk_lines),
            )
            try:
                await message.channel.send(view=view)
            except (discord.Forbidden, discord.HTTPException):
                pass

    # -- Background Reminder Delivery Loop ----------------------------------

    @tasks.loop(seconds=30)
    async def reminder_loop(self) -> None:
        async with self._reminder_lock:
            all_reminders = await self._load_reminders()
            if not all_reminders:
                return
            due, remaining = get_due_reminders(all_reminders)
            if not due:
                return
            await self._save_reminders(remaining)

        for rem in due:
            await self._deliver_reminder(rem)

    @reminder_loop.before_loop
    async def before_reminder_loop(self) -> None:
        await self.bot.wait_until_ready()

    async def _deliver_reminder(self, rem: Dict[str, Any]) -> None:
        user_id = int(rem["user_id"])
        guild_id = rem.get("guild_id")
        channel_id = rem.get("channel_id")
        created_ts = int(float(rem.get("created_at", time.time())))
        msg_text = str(rem.get("message", ""))

        lang = await resolve_locale(_LocaleContext(user_id, guild_id))
        view = template.message(
            title=get_string("reminders.delivery.title", lang),
            message=get_string(
                "reminders.delivery.desc",
                lang,
                message=msg_text,
                created=f"<t:{created_ts}:R>",
            ),
        )

        # Primary delivery: DM
        user = self.bot.get_user(user_id)
        if user is None:
            try:
                user = await self.bot.fetch_user(user_id)
            except (discord.NotFound, discord.HTTPException):
                user = None

        if user is not None:
            try:
                await user.send(view=view)
                return
            except (discord.Forbidden, discord.HTTPException):
                pass

        # Fallback: original channel
        if channel_id is not None:
            channel = self.bot.get_channel(int(channel_id))
            if channel is not None and hasattr(channel, "send"):
                try:
                    await channel.send(content=f"<@{user_id}>", view=view)
                except (discord.Forbidden, discord.HTTPException):
                    pass


# ---------------------------------------------------------------------------
# /ask Settings Registry Integration
# ---------------------------------------------------------------------------

def _register_utilities_settings() -> None:
    try:
        from core.settings_registry import register_setting
    except ImportError:
        return

    register_setting(
        key="afk.enabled",
        description="Enable or disable the /afk status system on this server.",
        value_type="bool",
        default=True,
        category="utilities",
        storage_path=("afk", "enabled"),
        source="utilities",
    )
    register_setting(
        key="afk.show_duration",
        description="Whether to show how long a user has been AFK in mention notices and welcome-back messages.",
        value_type="bool",
        default=True,
        category="utilities",
        storage_path=("afk", "show_duration"),
        source="utilities",
    )


_register_utilities_settings()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Utilities(bot))
