"""
Nite-Pebbles Utilities: SQL-backed AFK status & Persistent Reminders.

Provides:
- /afk [reason]: Per-guild AFK status with auto-clear, grace period, nickname prefix,
  ignore lists, custom templates, and mention notices.
- /remind <when> <message> [delivery] [repeat]: Persistent reminders powered by
  NiteBot's FUNC_timeUtils (natural language, EN/DE/PL, fuzzy, Discord timestamps)
  with Snooze buttons and recurring schedules.
- /reminders: Paginated Components V2 list with individual Cancel & Clear All buttons.
- Deep /ask settings_registry integration & tabbed UtilitiesDashboardView.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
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

try:
    from pebble_utils import register_dashboard_button, unregister_dashboard_button
except ImportError:  # pragma: no cover
    def register_dashboard_button(button_cls):  # type: ignore[misc]
        return button_cls

    def unregister_dashboard_button(button_cls):  # type: ignore[misc]
        return None

try:
    from cmds.FUNC_timeUtils import parse_time_consume as _nite_parse_time_consume
except ImportError:
    _nite_parse_time_consume = None


# ---------------------------------------------------------------------------
# Constants & Storage Keys (SQL via core.db_manager)
# ---------------------------------------------------------------------------

AFK_GLOBAL_KEY = "nite_pebbles_afk_records"
REMINDERS_GLOBAL_KEY = "nite_pebbles_reminders"
REMINDER_SNOOZE_KEY = "nite_pebbles_reminder_snooze_cache"

MIN_REMINDER_SECONDS = 30
MAX_REMINDER_DAYS = 365
MAX_REMINDER_SECONDS = MAX_REMINDER_DAYS * 86400
MAX_ACTIVE_REMINDERS_PER_USER = 25
MAX_REMINDER_MESSAGE_LENGTH = 500
MAX_AFK_REASON_LENGTH = 140
AFK_MENTION_COOLDOWN_SECONDS = 30
MAX_SNOOZE_CACHE_ENTRIES = 200
REMINDERS_PAGE_SIZE = 5

REPEAT_CHOICES = ("none", "hourly", "daily", "weekly", "monthly")
DELIVERY_CHOICES = ("dm", "channel")
SNOOZE_DURATIONS: Dict[str, int] = {
    "10m": 600,
    "1h": 3600,
    "1d": 86400,
}

DEFAULT_AFK_CONFIG: Dict[str, Any] = {
    "enabled": True,
    "show_duration": True,
    "nickname_prefix_enabled": False,
    "nickname_prefix": "[AFK] ",
    "auto_clear": True,
    "auto_clear_grace_seconds": 5,
    "mention_cooldown_seconds": 30,
    "mention_delete_after_seconds": 0,
    "welcome_back_delete_after_seconds": 15,
    "ignored_channel_ids": [],
    "ignored_role_ids": [],
    "allow_custom_reason": True,
    "max_reason_length": 140,
    "custom_set_message": "",
    "custom_return_message": "",
    "custom_mention_message": "",
}

DEFAULT_REMINDERS_CONFIG: Dict[str, Any] = {
    "enabled": True,
    "default_delivery": "dm",
    "allow_channel_fallback": True,
    "max_per_user": 25,
    "min_seconds": 30,
    "max_days": 365,
    "ping_user": True,
}

_DURATION_TOKEN_RE = re.compile(
    r"(\d+)\s*(weeks?|wks?|w|days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)",
    re.IGNORECASE,
)
_DISCORD_TS_RE = re.compile(r"^<t:(\d+)(?::[a-zA-Z])?>$")
_RAW_EPOCH_RE = re.compile(r"^(\d{10})$")
_SNOOZE_CID_PREFIX = "nite_remind:snooze:"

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


def parse_reminder_time(
    when: str,
    lang: str = "en",
    now: Optional[float] = None,
    tz_offset_mins: int = 0,
    time_parser: Any = None,
) -> Tuple[Optional[float], Optional[str]]:
    """
    Parse a reminder time expression using NiteBot's FUNC_timeUtils.parse_time_consume
    when available, falling back to Discord timestamps / compact durations.
    Returns (due_at_unix_float, error_locale_key).
    """
    if not isinstance(when, str) or not when.strip():
        return None, "reminders.errors.invalid_duration"

    text = when.strip()
    current = time.time() if now is None else float(now)

    # 1. Try NiteBot's FUNC_timeUtils.parse_time_consume
    parser = time_parser if time_parser is not None else _nite_parse_time_consume
    if parser is not None:
        try:
            ts, remaining = parser(text, lang=lang, tz_offset_mins=tz_offset_mins)
        except TypeError:
            ts, remaining = parser(text, lang)
        if ts is not None and not str(remaining or "").strip():
            due_at = float(ts)
            if due_at <= current:
                return None, "reminders.errors.in_past"
            return due_at, None

    # 2. Fallback: Discord timestamp <t:1234567890:R> or raw 10-digit epoch
    m_ts = _DISCORD_TS_RE.match(text) or _RAW_EPOCH_RE.match(text)
    if m_ts:
        due_at = float(int(m_ts.group(1)))
        if due_at <= current:
            return None, "reminders.errors.in_past"
        return due_at, None

    # 3. Fallback: compact duration (e.g. 10m, 2h30m, 1d 12h)
    seconds = parse_duration(text)
    if seconds is not None and seconds > 0:
        return current + seconds, None

    return None, "reminders.errors.invalid_duration"


def validate_reminder_duration(
    seconds: Optional[int],
    min_seconds: int = MIN_REMINDER_SECONDS,
    max_seconds: int = MAX_REMINDER_SECONDS,
) -> Tuple[bool, Optional[str]]:
    """
    Validate parsed reminder duration against min/max bounds.
    Returns (is_valid, error_locale_key).
    """
    if seconds is None or seconds <= 0:
        return False, "reminders.errors.invalid_duration"
    if seconds < min_seconds:
        return False, "reminders.errors.too_short"
    if seconds > max_seconds:
        return False, "reminders.errors.too_long"
    return True, None


def validate_reminder_due_at(
    due_at: Optional[float],
    now: Optional[float] = None,
    min_seconds: int = MIN_REMINDER_SECONDS,
    max_days: int = MAX_REMINDER_DAYS,
) -> Tuple[bool, Optional[str]]:
    """Validate a resolved unix timestamp against past/min/max bounds."""
    if due_at is None:
        return False, "reminders.errors.invalid_duration"
    current = time.time() if now is None else float(now)
    delta = float(due_at) - current
    if delta <= 0:
        return False, "reminders.errors.in_past"
    if delta < min_seconds:
        return False, "reminders.errors.too_short"
    if delta > max_days * 86400:
        return False, "reminders.errors.too_long"
    return True, None


def compute_next_repeat(
    due_at: float,
    repeat: Optional[str],
    now: Optional[float] = None,
) -> Optional[float]:
    """Compute the next unix timestamp for a repeating reminder, or None if non-repeating."""
    mode = str(repeat or "none").lower().strip()
    if mode not in REPEAT_CHOICES or mode == "none":
        return None
    current = time.time() if now is None else float(now)
    next_ts = float(due_at)

    if mode == "hourly":
        step = 3600.0
        while next_ts <= current:
            next_ts += step
        return next_ts
    if mode == "daily":
        step = 86400.0
        while next_ts <= current:
            next_ts += step
        return next_ts
    if mode == "weekly":
        step = 7 * 86400.0
        while next_ts <= current:
            next_ts += step
        return next_ts
    if mode == "monthly":
        dt = datetime.fromtimestamp(next_ts, tz=timezone.utc)
        now_dt = datetime.fromtimestamp(current, tz=timezone.utc)
        while dt <= now_dt:
            year = dt.year + (dt.month // 12)
            month = (dt.month % 12) + 1
            # Clamp day to last valid day of target month
            next_month_first = datetime(
                year + (month // 12), (month % 12) + 1, 1, tzinfo=timezone.utc
            )
            last_day = (next_month_first - timedelta(days=1)).day
            dt = dt.replace(year=year, month=month, day=min(dt.day, last_day))
        return dt.timestamp()
    return None


def make_snooze_custom_id(duration_key: str, reminder_id: str) -> str:
    """Build deterministic custom_id for reminder snooze buttons."""
    return f"{_SNOOZE_CID_PREFIX}{duration_key}:{reminder_id}"


def parse_snooze_custom_id(custom_id: str) -> Optional[Tuple[str, str]]:
    """Parse 'nite_remind:snooze:<duration>:<reminder_id>' into (duration_key, reminder_id)."""
    if not isinstance(custom_id, str) or not custom_id.startswith(_SNOOZE_CID_PREFIX):
        return None
    rest = custom_id[len(_SNOOZE_CID_PREFIX) :]
    parts = rest.split(":", 1)
    if len(parts) != 2:
        return None
    dur, rem_id = parts[0].strip(), parts[1].strip()
    if dur not in SNOOZE_DURATIONS or not rem_id:
        return None
    return dur, rem_id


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
        return cleaned[: max(1, max_len - 3)].rstrip() + "..."
    return cleaned


def _clamp_int(value: Any, default: int, lo: int, hi: int) -> int:
    try:
        iv = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, iv))


def _normalize_id_list(value: Any) -> List[int]:
    if not isinstance(value, (list, tuple, set)):
        return []
    out: List[int] = []
    seen = set()
    for item in value:
        try:
            iv = int(str(item).strip().strip("<#@&>"))
        except (TypeError, ValueError):
            continue
        if iv > 0 and iv not in seen:
            seen.add(iv)
            out.append(iv)
    return out


def normalize_afk_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Merge and validate guild AFK settings against defaults & bounds."""
    src = raw if isinstance(raw, dict) else {}
    prefix = str(src.get("nickname_prefix", DEFAULT_AFK_CONFIG["nickname_prefix"]))
    if len(prefix) > 16:
        prefix = prefix[:16]
    return {
        "enabled": bool(src.get("enabled", DEFAULT_AFK_CONFIG["enabled"])),
        "show_duration": bool(src.get("show_duration", DEFAULT_AFK_CONFIG["show_duration"])),
        "nickname_prefix_enabled": bool(
            src.get("nickname_prefix_enabled", DEFAULT_AFK_CONFIG["nickname_prefix_enabled"])
        ),
        "nickname_prefix": prefix,
        "auto_clear": bool(src.get("auto_clear", DEFAULT_AFK_CONFIG["auto_clear"])),
        "auto_clear_grace_seconds": _clamp_int(
            src.get("auto_clear_grace_seconds"),
            DEFAULT_AFK_CONFIG["auto_clear_grace_seconds"],
            0,
            300,
        ),
        "mention_cooldown_seconds": _clamp_int(
            src.get("mention_cooldown_seconds"),
            DEFAULT_AFK_CONFIG["mention_cooldown_seconds"],
            5,
            300,
        ),
        "mention_delete_after_seconds": _clamp_int(
            src.get("mention_delete_after_seconds"),
            DEFAULT_AFK_CONFIG["mention_delete_after_seconds"],
            0,
            300,
        ),
        "welcome_back_delete_after_seconds": _clamp_int(
            src.get("welcome_back_delete_after_seconds"),
            DEFAULT_AFK_CONFIG["welcome_back_delete_after_seconds"],
            0,
            300,
        ),
        "ignored_channel_ids": _normalize_id_list(src.get("ignored_channel_ids")),
        "ignored_role_ids": _normalize_id_list(src.get("ignored_role_ids")),
        "allow_custom_reason": bool(
            src.get("allow_custom_reason", DEFAULT_AFK_CONFIG["allow_custom_reason"])
        ),
        "max_reason_length": _clamp_int(
            src.get("max_reason_length"),
            DEFAULT_AFK_CONFIG["max_reason_length"],
            20,
            256,
        ),
        "custom_set_message": str(src.get("custom_set_message", "") or "")[:400],
        "custom_return_message": str(src.get("custom_return_message", "") or "")[:400],
        "custom_mention_message": str(src.get("custom_mention_message", "") or "")[:400],
    }


def normalize_reminders_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Merge and validate guild Reminders settings against defaults & bounds."""
    src = raw if isinstance(raw, dict) else {}
    delivery = str(src.get("default_delivery", DEFAULT_REMINDERS_CONFIG["default_delivery"])).lower()
    if delivery not in DELIVERY_CHOICES:
        delivery = "dm"
    return {
        "enabled": bool(src.get("enabled", DEFAULT_REMINDERS_CONFIG["enabled"])),
        "default_delivery": delivery,
        "allow_channel_fallback": bool(
            src.get("allow_channel_fallback", DEFAULT_REMINDERS_CONFIG["allow_channel_fallback"])
        ),
        "max_per_user": _clamp_int(
            src.get("max_per_user"), DEFAULT_REMINDERS_CONFIG["max_per_user"], 1, 100
        ),
        "min_seconds": _clamp_int(
            src.get("min_seconds"), DEFAULT_REMINDERS_CONFIG["min_seconds"], 10, 3600
        ),
        "max_days": _clamp_int(
            src.get("max_days"), DEFAULT_REMINDERS_CONFIG["max_days"], 1, 730
        ),
        "ping_user": bool(src.get("ping_user", DEFAULT_REMINDERS_CONFIG["ping_user"])),
    }


def format_afk_template(
    template_str: str,
    *,
    user: str = "",
    reason: str = "",
    duration: str = "",
    since: str = "",
) -> str:
    """Safely render a custom AFK template with {user}, {reason}, {duration}, {since}."""
    result = str(template_str)
    replacements = {
        "{user}": str(user),
        "{reason}": str(reason),
        "{duration}": str(duration),
        "{since}": str(since),
    }
    for token, val in replacements.items():
        result = result.replace(token, val)
    return result


def compute_afk_nickname(
    current_nick: Optional[str], display_name: str, prefix: str
) -> Optional[str]:
    """Return a prefixed nickname (max 32 chars) or None if no change is needed."""
    if not prefix:
        return None
    base = current_nick if current_nick else display_name
    if base.startswith(prefix):
        return None
    combined = f"{prefix}{base}"
    return combined[:32]


def strip_afk_nickname(
    current_nick: Optional[str], prefix: str, original_nick: Optional[str] = None
) -> Tuple[bool, Optional[str]]:
    """
    Determine if a nickname should be restored.
    Returns (should_update, target_nick).
    """
    if original_nick is not None:
        if current_nick != original_nick:
            return True, original_nick
        return False, current_nick
    if current_nick and prefix and current_nick.startswith(prefix):
        restored = current_nick[len(prefix) :].strip()
        return True, (restored or None)
    return False, current_nick


def can_manage_member_nickname(bot_member: Any, target_member: Any, guild: Any) -> bool:
    """Check whether the bot can safely edit target_member's nickname."""
    if bot_member is None or target_member is None or guild is None:
        return False
    if getattr(target_member, "id", None) == getattr(guild, "owner_id", None):
        return False
    perms = getattr(bot_member, "guild_permissions", None)
    if perms is None or not getattr(perms, "manage_nicknames", False):
        return False
    bot_top = getattr(bot_member, "top_role", None)
    target_top = getattr(target_member, "top_role", None)
    if bot_top is not None and target_top is not None:
        try:
            if target_top >= bot_top:
                return False
        except TypeError:
            if getattr(target_top, "position", 0) >= getattr(bot_top, "position", 0):
                return False
    return True


def is_afk_ignored(
    channel_id: Optional[int], member_role_ids: List[int], afk_cfg: Dict[str, Any]
) -> bool:
    """Return True if channel or any of member's roles are in AFK ignore lists."""
    if channel_id is not None and int(channel_id) in afk_cfg.get("ignored_channel_ids", []):
        return True
    ignored_roles = set(afk_cfg.get("ignored_role_ids", []))
    if ignored_roles and any(int(rid) in ignored_roles for rid in member_role_ids):
        return True
    return False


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
# Components V2 Reminder Delivery View (with Persistent Snooze Buttons)
# ---------------------------------------------------------------------------

class ReminderDeliveryView(ui.LayoutView):
    """Components V2 delivered reminder card with persistent Snooze buttons."""

    def __init__(self, rem: Dict[str, Any], lang: str):
        super().__init__(timeout=None)
        rem_id = str(rem.get("id", ""))
        created_ts = int(float(rem.get("created_at", time.time())))
        msg_text = str(rem.get("message", ""))
        repeat = str(rem.get("repeat", "none") or "none")

        title = get_string("reminders.delivery.title", lang)
        desc = get_string(
            "reminders.delivery.desc",
            lang,
            message=msg_text,
            created=f"<t:{created_ts}:R>",
        )
        items: List[Any] = [
            ui.TextDisplay(content=f"## {title}"),
            ui.Separator(visible=True),
            ui.TextDisplay(content=desc),
        ]
        if repeat != "none":
            rep_label = get_string(f"reminders.repeat.{repeat}", lang)
            items.append(ui.Separator(visible=True))
            items.append(
                ui.TextDisplay(
                    content=f"-# {get_string('reminders.delivery.repeating_note', lang, repeat=rep_label)}"
                )
            )

        self.add_item(ui.Container(*items, accent_colour=discord.Color.blurple()))

        if rem_id:
            snooze_buttons = [
                ui.Button(
                    label=get_string(f"reminders.snooze.btn_{dur}", lang),
                    style=discord.ButtonStyle.secondary,
                    custom_id=make_snooze_custom_id(dur, rem_id),
                )
                for dur in ("10m", "1h", "1d")
            ]
            self.add_item(ui.ActionRow(*snooze_buttons))


# ---------------------------------------------------------------------------
# Components V2 Interactive Paginated Reminders List
# ---------------------------------------------------------------------------

class RemindersListView(ui.LayoutView):
    """Components V2 paginated view listing a user's active reminders with Cancel & Clear All."""

    def __init__(
        self,
        cog: "Utilities",
        user_id: int,
        lang: str,
        reminders: List[Dict[str, Any]],
        max_per_user: int = MAX_ACTIVE_REMINDERS_PER_USER,
        page: int = 0,
    ):
        super().__init__(timeout=300)
        self.cog = cog
        self.user_id = user_id
        self.lang = lang
        self.reminders = reminders
        self.max_per_user = max_per_user
        self.page = max(0, page)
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
        title = f"<a:reminder:1586144452576153711> {get_string('reminders.list.title', self.lang)}"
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

        total_pages = max(1, (len(self.reminders) + REMINDERS_PAGE_SIZE - 1) // REMINDERS_PAGE_SIZE)
        self.page = min(self.page, total_pages - 1)
        start = self.page * REMINDERS_PAGE_SIZE
        shown = self.reminders[start : start + REMINDERS_PAGE_SIZE]

        lines: List[str] = []
        for offset, rem in enumerate(shown):
            idx = start + offset + 1
            due_ts = int(rem.get("due_at", 0))
            msg = str(rem.get("message", ""))
            if len(msg) > 80:
                msg = msg[:77].rstrip() + "..."
            delivery = str(rem.get("delivery", "dm") or "dm")
            repeat = str(rem.get("repeat", "none") or "none")
            line = get_string(
                "reminders.list.entry",
                self.lang,
                index=idx,
                timestamp=f"<t:{due_ts}:R>",
                full_time=f"<t:{due_ts}:f>",
                message=msg,
            )
            tags: List[str] = [get_string(f"reminders.delivery_mode.{delivery}", self.lang)]
            if repeat != "none":
                tags.append(get_string(f"reminders.repeat.{repeat}", self.lang))
            lines.append(f"{line} `{' · '.join(tags)}`")

        footer = get_string(
            "reminders.list.footer_paginated",
            self.lang,
            count=len(self.reminders),
            limit=self.max_per_user,
            page=self.page + 1,
            pages=total_pages,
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

        # Row 1: Individual Cancel buttons for current page (up to 5)
        cancel_buttons: List[ui.Button] = []
        for offset, rem in enumerate(shown):
            idx = start + offset + 1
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
                await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

            btn.callback = _cancel_cb
            cancel_buttons.append(btn)
        if cancel_buttons:
            self.add_item(ui.ActionRow(*cancel_buttons))

        # Row 2: Pagination + Clear All
        nav_buttons: List[ui.Button] = []
        if total_pages > 1:
            prev_btn = ui.Button(
                label=get_string("reminders.list.prev_btn", self.lang),
                style=discord.ButtonStyle.secondary,
                disabled=self.page <= 0,
            )

            async def _prev_cb(interaction: discord.Interaction):
                self.page = max(0, self.page - 1)
                self._build()
                await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

            prev_btn.callback = _prev_cb
            nav_buttons.append(prev_btn)

            next_btn = ui.Button(
                label=get_string("reminders.list.next_btn", self.lang),
                style=discord.ButtonStyle.secondary,
                disabled=self.page >= total_pages - 1,
            )

            async def _next_cb(interaction: discord.Interaction):
                self.page = min(total_pages - 1, self.page + 1)
                self._build()
                await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

            next_btn.callback = _next_cb
            nav_buttons.append(next_btn)

        clear_all_btn = ui.Button(
            label=get_string("reminders.list.clear_all_btn", self.lang),
            style=discord.ButtonStyle.danger,
        )

        async def _clear_all_cb(interaction: discord.Interaction):
            await self.cog.clear_all_reminders(self.user_id)
            self.reminders = []
            self.page = 0
            self._build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        clear_all_btn.callback = _clear_all_cb
        nav_buttons.append(clear_all_btn)
        self.add_item(ui.ActionRow(*nav_buttons))


# ---------------------------------------------------------------------------
# Tabbed V2 Utilities Dashboard & Modals
# ---------------------------------------------------------------------------

class _AfkTimersModal(ui.Modal):
    def __init__(self, dash_view: "UtilitiesDashboardView", afk_cfg: Dict[str, Any], lang: str):
        super().__init__(title=get_string("utilities.dashboard.modal_afk_timers_title", lang))
        self.dash_view = dash_view
        self.lang = lang
        if hasattr(ui, "TextDisplay"):
            self.add_item(ui.TextDisplay(content=get_string("utilities.dashboard.modal_afk_timers_help", lang)))
        self.grace_input = ui.TextInput(
            label=get_string("utilities.dashboard.field_grace_seconds", lang),
            default=str(afk_cfg["auto_clear_grace_seconds"]),
            max_length=4,
            required=True,
        )
        self.cooldown_input = ui.TextInput(
            label=get_string("utilities.dashboard.field_mention_cooldown", lang),
            default=str(afk_cfg["mention_cooldown_seconds"]),
            max_length=4,
            required=True,
        )
        self.mention_del_input = ui.TextInput(
            label=get_string("utilities.dashboard.field_mention_delete_after", lang),
            default=str(afk_cfg["mention_delete_after_seconds"]),
            max_length=4,
            required=True,
        )
        self.return_del_input = ui.TextInput(
            label=get_string("utilities.dashboard.field_return_delete_after", lang),
            default=str(afk_cfg["welcome_back_delete_after_seconds"]),
            max_length=4,
            required=True,
        )
        self.max_reason_input = ui.TextInput(
            label=get_string("utilities.dashboard.field_max_reason_length", lang),
            default=str(afk_cfg["max_reason_length"]),
            max_length=4,
            required=True,
        )
        for item in (
            self.grace_input,
            self.cooldown_input,
            self.mention_del_input,
            self.return_del_input,
            self.max_reason_input,
        ):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        settings = await self.dash_view.server_settings.get_settings(self.dash_view.guild.id)
        afk_cfg = normalize_afk_config(settings.get("afk"))
        afk_cfg["auto_clear_grace_seconds"] = _clamp_int(self.grace_input.value, afk_cfg["auto_clear_grace_seconds"], 0, 300)
        afk_cfg["mention_cooldown_seconds"] = _clamp_int(self.cooldown_input.value, afk_cfg["mention_cooldown_seconds"], 5, 300)
        afk_cfg["mention_delete_after_seconds"] = _clamp_int(self.mention_del_input.value, afk_cfg["mention_delete_after_seconds"], 0, 300)
        afk_cfg["welcome_back_delete_after_seconds"] = _clamp_int(self.return_del_input.value, afk_cfg["welcome_back_delete_after_seconds"], 0, 300)
        afk_cfg["max_reason_length"] = _clamp_int(self.max_reason_input.value, afk_cfg["max_reason_length"], 20, 256)
        settings["afk"] = afk_cfg
        await self.dash_view.server_settings.update_settings(self.dash_view.guild.id, settings)
        await self.dash_view.build()
        await interaction.response.edit_message(view=self.dash_view, allowed_mentions=discord.AllowedMentions.none())


class _AfkMessagesModal(ui.Modal):
    def __init__(self, dash_view: "UtilitiesDashboardView", afk_cfg: Dict[str, Any], lang: str):
        super().__init__(title=get_string("utilities.dashboard.modal_afk_messages_title", lang))
        self.dash_view = dash_view
        self.lang = lang
        if hasattr(ui, "TextDisplay"):
            self.add_item(ui.TextDisplay(content=get_string("utilities.dashboard.modal_afk_messages_help", lang)))
        self.prefix_input = ui.TextInput(
            label=get_string("utilities.dashboard.field_nickname_prefix", lang),
            default=afk_cfg["nickname_prefix"],
            max_length=16,
            required=False,
        )
        self.set_msg_input = ui.TextInput(
            label=get_string("utilities.dashboard.field_custom_set_msg", lang),
            default=afk_cfg["custom_set_message"],
            max_length=400,
            required=False,
        )
        self.return_msg_input = ui.TextInput(
            label=get_string("utilities.dashboard.field_custom_return_msg", lang),
            default=afk_cfg["custom_return_message"],
            max_length=400,
            required=False,
        )
        self.mention_msg_input = ui.TextInput(
            label=get_string("utilities.dashboard.field_custom_mention_msg", lang),
            default=afk_cfg["custom_mention_message"],
            max_length=400,
            required=False,
        )
        for item in (
            self.prefix_input,
            self.set_msg_input,
            self.return_msg_input,
            self.mention_msg_input,
        ):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        settings = await self.dash_view.server_settings.get_settings(self.dash_view.guild.id)
        afk_cfg = normalize_afk_config(settings.get("afk"))
        afk_cfg["nickname_prefix"] = str(self.prefix_input.value or "")[:16]
        afk_cfg["custom_set_message"] = str(self.set_msg_input.value or "").strip()[:400]
        afk_cfg["custom_return_message"] = str(self.return_msg_input.value or "").strip()[:400]
        afk_cfg["custom_mention_message"] = str(self.mention_msg_input.value or "").strip()[:400]
        settings["afk"] = afk_cfg
        await self.dash_view.server_settings.update_settings(self.dash_view.guild.id, settings)
        await self.dash_view.build()
        await interaction.response.edit_message(view=self.dash_view, allowed_mentions=discord.AllowedMentions.none())


class _RemindersLimitsModal(ui.Modal):
    def __init__(self, dash_view: "UtilitiesDashboardView", rem_cfg: Dict[str, Any], lang: str):
        super().__init__(title=get_string("utilities.dashboard.modal_rem_limits_title", lang))
        self.dash_view = dash_view
        self.lang = lang
        if hasattr(ui, "TextDisplay"):
            self.add_item(ui.TextDisplay(content=get_string("utilities.dashboard.modal_rem_limits_help", lang)))
        self.max_per_user_input = ui.TextInput(
            label=get_string("utilities.dashboard.field_max_per_user", lang),
            default=str(rem_cfg["max_per_user"]),
            max_length=4,
            required=True,
        )
        self.min_seconds_input = ui.TextInput(
            label=get_string("utilities.dashboard.field_min_seconds", lang),
            default=str(rem_cfg["min_seconds"]),
            max_length=5,
            required=True,
        )
        self.max_days_input = ui.TextInput(
            label=get_string("utilities.dashboard.field_max_days", lang),
            default=str(rem_cfg["max_days"]),
            max_length=4,
            required=True,
        )
        for item in (self.max_per_user_input, self.min_seconds_input, self.max_days_input):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        settings = await self.dash_view.server_settings.get_settings(self.dash_view.guild.id)
        rem_cfg = normalize_reminders_config(settings.get("reminders"))
        rem_cfg["max_per_user"] = _clamp_int(self.max_per_user_input.value, rem_cfg["max_per_user"], 1, 100)
        rem_cfg["min_seconds"] = _clamp_int(self.min_seconds_input.value, rem_cfg["min_seconds"], 10, 3600)
        rem_cfg["max_days"] = _clamp_int(self.max_days_input.value, rem_cfg["max_days"], 1, 730)
        settings["reminders"] = rem_cfg
        await self.dash_view.server_settings.update_settings(self.dash_view.guild.id, settings)
        await self.dash_view.build()
        await interaction.response.edit_message(view=self.dash_view, allowed_mentions=discord.AllowedMentions.none())


class _AfkSingleFieldModal(ui.Modal):
    """Focused modal for editing a single AFK text setting (prefix or custom message)."""

    def __init__(
        self,
        dash_view: "UtilitiesDashboardView",
        afk_cfg: Dict[str, Any],
        field: str,
        title: str,
        label: str,
        max_length: int,
        lang: str,
    ):
        super().__init__(title=title[:45])
        self.dash_view = dash_view
        self.field = field
        self.max_length = max_length
        self.lang = lang
        if hasattr(ui, "TextDisplay"):
            help_key = (
                "utilities.dashboard.modal_afk_prefix_help"
                if field == "nickname_prefix"
                else "utilities.dashboard.modal_afk_messages_help"
            )
            self.add_item(ui.TextDisplay(content=get_string(help_key, lang)))
        self.value_input = ui.TextInput(
            label=label[:45],
            default=str(afk_cfg.get(field) or ""),
            max_length=max_length,
            required=False,
            style=discord.TextStyle.paragraph if max_length > 64 else discord.TextStyle.short,
        )
        self.add_item(self.value_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        settings = await self.dash_view.server_settings.get_settings(self.dash_view.guild.id)
        afk_cfg = normalize_afk_config(settings.get("afk"))
        raw = str(self.value_input.value or "")
        if self.field == "nickname_prefix":
            afk_cfg[self.field] = raw[: self.max_length]
        else:
            afk_cfg[self.field] = raw.strip()[: self.max_length]
        settings["afk"] = afk_cfg
        await self.dash_view.server_settings.update_settings(self.dash_view.guild.id, settings)
        await self.dash_view.build()
        await interaction.response.edit_message(view=self.dash_view, allowed_mentions=discord.AllowedMentions.none())


class UtilitiesDashboardView(ui.LayoutView):
    """Tabbed Components V2 configuration dashboard for AFK & Reminders."""

    TABS = ("afk_settings", "afk_messages", "reminders", "ignore_lists")

    def __init__(
        self,
        bot_instance: commands.Bot,
        server_settings: Any,
        guild: discord.Guild,
        user: discord.abc.User,
        active_tab: str = "afk_settings",
        from_dashboard: bool = False,
    ):
        super().__init__(timeout=300)
        self.bot = bot_instance
        self.server_settings = server_settings
        self.guild = guild
        self.user = user
        self.active_tab = active_tab if active_tab in self.TABS else "afk_settings"
        self.from_dashboard = from_dashboard

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user.id:
            lang = await resolve_locale(interaction)
            view = template.error(
                title=get_string("utilities.dashboard.not_yours_title", lang),
                message=get_string("utilities.dashboard.not_yours_desc", lang),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return False
        return True

    def _on_off_label(self, val: bool, lang: str) -> str:
        return get_string("utilities.dashboard.on_short" if val else "utilities.dashboard.off_short", lang)[:80]

    async def _toggle_afk_bool(self, interaction: discord.Interaction, field: str) -> None:
        settings = await self.server_settings.get_settings(self.guild.id)
        afk_cfg = normalize_afk_config(settings.get("afk"))
        afk_cfg[field] = not afk_cfg[field]
        settings["afk"] = afk_cfg
        await self.server_settings.update_settings(self.guild.id, settings)
        await self.build()
        await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

    async def _toggle_rem_bool(self, interaction: discord.Interaction, field: str) -> None:
        settings = await self.server_settings.get_settings(self.guild.id)
        rem_cfg = normalize_reminders_config(settings.get("reminders"))
        rem_cfg[field] = not rem_cfg[field]
        settings["reminders"] = rem_cfg
        await self.server_settings.update_settings(self.guild.id, settings)
        await self.build()
        await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

    def _make_toggle_section(
        self, title: str, desc: str, enabled: bool, lang: str, callback
    ) -> ui.Section:
        btn = ui.Button(
            label=self._on_off_label(enabled, lang),
            style=discord.ButtonStyle.success if enabled else discord.ButtonStyle.secondary,
        )
        btn.callback = callback
        return ui.Section(
            ui.TextDisplay(content=f"**{title}**\n-# {desc}"),
            accessory=btn,
        )

    def _make_edit_section(self, title: str, desc: str, lang: str, callback) -> ui.Section:
        btn = ui.Button(
            label=get_string("utilities.dashboard.edit_btn", lang)[:80],
            style=discord.ButtonStyle.secondary,
        )
        btn.callback = callback
        return ui.Section(
            ui.TextDisplay(content=f"**{title}**\n-# {desc}"),
            accessory=btn,
        )

    def _build_tab_bar(self, lang: str) -> ui.ActionRow:
        buttons: List[ui.Button] = []
        for tab in self.TABS:
            t_btn = ui.Button(
                label=get_string(f"utilities.dashboard.tab_{tab}", lang)[:80],
                style=discord.ButtonStyle.primary if tab == self.active_tab else discord.ButtonStyle.secondary,
                disabled=(tab == self.active_tab),
            )

            async def _tab_cb(interaction: discord.Interaction, target_tab: str = tab):
                self.active_tab = target_tab
                await self.build()
                await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

            t_btn.callback = _tab_cb
            buttons.append(t_btn)
        return ui.ActionRow(*buttons)

    def _build_tab_afk_settings(self, items: List[Any], afk_cfg: Dict[str, Any], lang: str) -> None:
        items.append(
            self._make_toggle_section(
                get_string("utilities.dashboard.show_duration_label", lang),
                get_string("utilities.dashboard.show_duration_desc", lang),
                afk_cfg["show_duration"],
                lang,
                lambda inter: self._toggle_afk_bool(inter, "show_duration"),
            )
        )
        def _fmt_sec(val: int) -> str:
            return f"{val}s" if int(val) > 0 else get_string("utilities.dashboard.off_value", lang)

        items.append(
            self._make_toggle_section(
                get_string("utilities.dashboard.auto_clear_label", lang),
                get_string(
                    "utilities.dashboard.auto_clear_desc",
                    lang,
                    grace=_fmt_sec(afk_cfg["auto_clear_grace_seconds"]),
                ),
                afk_cfg["auto_clear"],
                lang,
                lambda inter: self._toggle_afk_bool(inter, "auto_clear"),
            )
        )
        items.append(
            self._make_toggle_section(
                get_string("utilities.dashboard.allow_reason_label", lang),
                get_string("utilities.dashboard.allow_reason_desc", lang, max_reason=afk_cfg["max_reason_length"]),
                afk_cfg["allow_custom_reason"],
                lang,
                lambda inter: self._toggle_afk_bool(inter, "allow_custom_reason"),
            )
        )
        items.append(
            self._make_toggle_section(
                get_string("utilities.dashboard.nick_prefix_label", lang),
                get_string(
                    "utilities.dashboard.nick_prefix_desc",
                    lang,
                    prefix=afk_cfg["nickname_prefix"] or get_string("utilities.dashboard.default_value", lang),
                ),
                afk_cfg["nickname_prefix_enabled"],
                lang,
                lambda inter: self._toggle_afk_bool(inter, "nickname_prefix_enabled"),
            )
        )

        timers_desc = get_string(
            "utilities.dashboard.timers_limits_desc",
            lang,
            grace=_fmt_sec(afk_cfg["auto_clear_grace_seconds"]),
            cooldown=_fmt_sec(afk_cfg["mention_cooldown_seconds"]),
            mention_del=_fmt_sec(afk_cfg["mention_delete_after_seconds"]),
            return_del=_fmt_sec(afk_cfg["welcome_back_delete_after_seconds"]),
            max_reason=afk_cfg["max_reason_length"],
        )
        items.append(
            self._make_edit_section(
                get_string("utilities.dashboard.timers_limits_label", lang),
                timers_desc,
                lang,
                lambda inter: inter.response.send_modal(_AfkTimersModal(self, afk_cfg, lang)),
            )
        )

    def _build_tab_afk_messages(self, items: List[Any], afk_cfg: Dict[str, Any], lang: str) -> None:
        default_lbl = get_string("utilities.dashboard.default_value", lang)

        def _preview(val: str) -> str:
            return (val or default_lbl)[:80]

        items.append(
            self._make_edit_section(
                get_string("utilities.dashboard.nick_prefix_text_label", lang),
                _preview(afk_cfg["nickname_prefix"]),
                lang,
                lambda inter: inter.response.send_modal(
                    _AfkSingleFieldModal(
                        self,
                        afk_cfg,
                        "nickname_prefix",
                        get_string("utilities.dashboard.nick_prefix_text_label", lang),
                        get_string("utilities.dashboard.field_nickname_prefix", lang),
                        16,
                        lang,
                    )
                ),
            )
        )
        items.append(
            self._make_edit_section(
                get_string("utilities.dashboard.custom_set_msg_label", lang),
                _preview(afk_cfg["custom_set_message"]),
                lang,
                lambda inter: inter.response.send_modal(
                    _AfkSingleFieldModal(
                        self,
                        afk_cfg,
                        "custom_set_message",
                        get_string("utilities.dashboard.custom_set_msg_label", lang),
                        get_string("utilities.dashboard.field_custom_set_msg", lang),
                        400,
                        lang,
                    )
                ),
            )
        )
        items.append(
            self._make_edit_section(
                get_string("utilities.dashboard.custom_return_msg_label", lang),
                _preview(afk_cfg["custom_return_message"]),
                lang,
                lambda inter: inter.response.send_modal(
                    _AfkSingleFieldModal(
                        self,
                        afk_cfg,
                        "custom_return_message",
                        get_string("utilities.dashboard.custom_return_msg_label", lang),
                        get_string("utilities.dashboard.field_custom_return_msg", lang),
                        400,
                        lang,
                    )
                ),
            )
        )
        items.append(
            self._make_edit_section(
                get_string("utilities.dashboard.custom_mention_msg_label", lang),
                _preview(afk_cfg["custom_mention_message"]),
                lang,
                lambda inter: inter.response.send_modal(
                    _AfkSingleFieldModal(
                        self,
                        afk_cfg,
                        "custom_mention_message",
                        get_string("utilities.dashboard.custom_mention_msg_label", lang),
                        get_string("utilities.dashboard.field_custom_mention_msg", lang),
                        400,
                        lang,
                    )
                ),
            )
        )

        reset_btn = ui.Button(
            label=get_string("utilities.dashboard.btn_reset_messages", lang)[:80],
            style=discord.ButtonStyle.danger,
        )

        async def _reset_msgs_cb(interaction: discord.Interaction):
            cur = await self.server_settings.get_settings(self.guild.id)
            cur_afk = normalize_afk_config(cur.get("afk"))
            cur_afk["nickname_prefix"] = DEFAULT_AFK_CONFIG["nickname_prefix"]
            cur_afk["custom_set_message"] = ""
            cur_afk["custom_return_message"] = ""
            cur_afk["custom_mention_message"] = ""
            cur["afk"] = cur_afk
            await self.server_settings.update_settings(self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        reset_btn.callback = _reset_msgs_cb
        items.append(ui.ActionRow(reset_btn))

    def _build_tab_reminders(self, items: List[Any], rem_cfg: Dict[str, Any], lang: str) -> None:
        items.append(
            self._make_toggle_section(
                get_string("utilities.dashboard.reminders_enabled_label", lang),
                get_string("utilities.dashboard.reminders_enabled_desc", lang),
                rem_cfg["enabled"],
                lang,
                lambda inter: self._toggle_rem_bool(inter, "enabled"),
            )
        )
        items.append(
            self._make_toggle_section(
                get_string("utilities.dashboard.channel_fallback_label", lang),
                get_string("utilities.dashboard.channel_fallback_desc", lang),
                rem_cfg["allow_channel_fallback"],
                lang,
                lambda inter: self._toggle_rem_bool(inter, "allow_channel_fallback"),
            )
        )
        items.append(
            self._make_toggle_section(
                get_string("utilities.dashboard.ping_user_label", lang),
                get_string("utilities.dashboard.ping_user_desc", lang),
                rem_cfg["ping_user"],
                lang,
                lambda inter: self._toggle_rem_bool(inter, "ping_user"),
            )
        )
        limits_desc = get_string(
            "utilities.dashboard.reminders_limits_desc",
            lang,
            max_per_user=rem_cfg["max_per_user"],
            min_seconds=rem_cfg["min_seconds"],
            max_days=rem_cfg["max_days"],
        )
        items.append(
            self._make_edit_section(
                get_string("utilities.dashboard.reminders_limits_label", lang),
                limits_desc,
                lang,
                lambda inter: inter.response.send_modal(_RemindersLimitsModal(self, rem_cfg, lang)),
            )
        )

        # Default Delivery native select
        items.append(
            ui.TextDisplay(
                content=(
                    f"**{get_string('utilities.dashboard.default_delivery_label', lang)}**\n"
                    f"-# {get_string('utilities.dashboard.default_delivery_desc', lang)}"
                )
            )
        )
        deliv_select = ui.Select(
            placeholder=get_string("utilities.dashboard.default_delivery_placeholder", lang)[:100],
            min_values=1,
            max_values=1,
        )
        for mode in ("dm", "channel"):
            deliv_select.add_option(
                label=get_string(f"reminders.delivery_mode.{mode}", lang)[:100],
                value=mode,
                default=(rem_cfg["default_delivery"] == mode),
            )

        async def _deliv_cb(interaction: discord.Interaction):
            cur = await self.server_settings.get_settings(self.guild.id)
            cur_rem = normalize_reminders_config(cur.get("reminders"))
            cur_rem["default_delivery"] = deliv_select.values[0]
            cur["reminders"] = cur_rem
            await self.server_settings.update_settings(self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        deliv_select.callback = _deliv_cb
        items.append(ui.ActionRow(deliv_select))

    def _build_tab_ignore_lists(self, items: List[Any], afk_cfg: Dict[str, Any], lang: str) -> None:
        items.append(
            ui.TextDisplay(
                content=(
                    f"**{get_string('utilities.dashboard.ignored_channels_label', lang)}**\n"
                    f"-# {get_string('utilities.dashboard.ignored_channels_desc', lang)}"
                )
            )
        )
        if hasattr(ui, "ChannelSelect"):
            ch_select = ui.ChannelSelect(
                placeholder=get_string("utilities.dashboard.select_ignored_channels", lang)[:100],
                min_values=0,
                max_values=10,
            )
            if afk_cfg["ignored_channel_ids"]:
                ch_select.default_values = [
                    discord.Object(id=int(cid)) for cid in afk_cfg["ignored_channel_ids"][:10]
                ]

            async def _ch_cb(interaction: discord.Interaction):
                cur = await self.server_settings.get_settings(self.guild.id)
                cur_afk = normalize_afk_config(cur.get("afk"))
                cur_afk["ignored_channel_ids"] = [int(c.id) for c in ch_select.values]
                cur["afk"] = cur_afk
                await self.server_settings.update_settings(self.guild.id, cur)
                await self.build()
                await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

            ch_select.callback = _ch_cb
            items.append(ui.ActionRow(ch_select))

        items.append(
            ui.TextDisplay(
                content=(
                    f"**{get_string('utilities.dashboard.ignored_roles_label', lang)}**\n"
                    f"-# {get_string('utilities.dashboard.ignored_roles_desc', lang)}"
                )
            )
        )
        role_select = ui.RoleSelect(
            placeholder=get_string("utilities.dashboard.select_ignored_roles", lang)[:100],
            min_values=0,
            max_values=10,
        )
        if afk_cfg["ignored_role_ids"]:
            role_select.default_values = [
                discord.Object(id=int(rid)) for rid in afk_cfg["ignored_role_ids"][:10]
            ]

        async def _role_cb(interaction: discord.Interaction):
            cur = await self.server_settings.get_settings(self.guild.id)
            cur_afk = normalize_afk_config(cur.get("afk"))
            cur_afk["ignored_role_ids"] = [int(r.id) for r in role_select.values]
            cur["afk"] = cur_afk
            await self.server_settings.update_settings(self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        role_select.callback = _role_cb
        items.append(ui.ActionRow(role_select))

        clear_ign_btn = ui.Button(
            label=get_string("utilities.dashboard.btn_clear_ignores", lang)[:80],
            style=discord.ButtonStyle.danger,
        )

        async def _clear_ign_cb(interaction: discord.Interaction):
            cur = await self.server_settings.get_settings(self.guild.id)
            cur_afk = normalize_afk_config(cur.get("afk"))
            cur_afk["ignored_channel_ids"] = []
            cur_afk["ignored_role_ids"] = []
            cur["afk"] = cur_afk
            await self.server_settings.update_settings(self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        clear_ign_btn.callback = _clear_ign_cb
        items.append(ui.ActionRow(clear_ign_btn))

    async def build(self) -> None:
        self.clear_items()
        lang = await resolve_locale(_LocaleContext(self.user.id, self.guild.id))
        settings = await self.server_settings.get_settings(self.guild.id)
        afk_cfg = normalize_afk_config(settings.get("afk") if isinstance(settings, dict) else None)
        rem_cfg = normalize_reminders_config(settings.get("reminders") if isinstance(settings, dict) else None)

        afk_enabled = bool(afk_cfg["enabled"])
        master_btn = ui.Button(
            label=self._on_off_label(afk_enabled, lang),
            style=discord.ButtonStyle.success if afk_enabled else discord.ButtonStyle.secondary,
        )
        master_btn.callback = lambda inter: self._toggle_afk_bool(inter, "enabled")

        on_lbl = get_string("utilities.dashboard.state_on", lang)
        off_lbl = get_string("utilities.dashboard.state_off", lang)
        subtitle = get_string(
            "utilities.dashboard.subtitle",
            lang,
            afk_status=on_lbl if afk_enabled else off_lbl,
            rem_status=on_lbl if rem_cfg["enabled"] else off_lbl,
        )
        header_section = ui.Section(
            ui.TextDisplay(content=f"# <a:afk:1586144459215872071> <a:reminder:1586144452576153711> {get_string('utilities.dashboard.title', lang)}\n{subtitle}"),
            accessory=master_btn,
        )

        items: List[Any] = [
            header_section,
            ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            self._build_tab_bar(lang),
            ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
        ]

        if self.active_tab == "afk_settings":
            self._build_tab_afk_settings(items, afk_cfg, lang)
        elif self.active_tab == "afk_messages":
            self._build_tab_afk_messages(items, afk_cfg, lang)
        elif self.active_tab == "reminders":
            self._build_tab_reminders(items, rem_cfg, lang)
        else:
            self._build_tab_ignore_lists(items, afk_cfg, lang)

        if self.from_dashboard:
            back_btn = ui.Button(
                label=get_string("utilities.dashboard.btn_back", lang)[:80],
                style=discord.ButtonStyle.secondary,
            )

            async def _back_cb(interaction: discord.Interaction):
                try:
                    from dashboard import updateDashboard
                except ImportError:
                    await interaction.response.defer()
                    return
                await interaction.response.defer()
                try:
                    await updateDashboard(
                        interaction.message,
                        self.server_settings,
                        self.bot,
                        interaction=interaction,
                        user=self.user,
                    )
                except TypeError:
                    await updateDashboard(interaction.message, self.server_settings, self.bot)

            back_btn.callback = _back_cb
            items.append(ui.ActionRow(back_btn))

        accent = discord.Color.blurple() if afk_enabled or rem_cfg["enabled"] else discord.Color.red()
        tab_idx = self.TABS.index(self.active_tab) + 1
        footer = get_string("utilities.dashboard.footer", lang, page=tab_idx, total=len(self.TABS))
        if hasattr(template, "populate_panel"):
            template.populate_panel(self, items, accent_colour=accent, footer=footer)
        else:
            items.append(ui.TextDisplay(content=f"-# {footer}"))
            self.add_item(ui.Container(*items, accent_colour=accent))


class UtilitiesDashButton(ui.Button):
    """Launcher button registered into NiteBot's main /dashboard."""

    def __init__(self, bot_instance: commands.Bot, server_settings: Any, lang: str = "en"):
        super().__init__(
            label=get_string("utilities.dashboard.launcher_label", lang),
            style=discord.ButtonStyle.secondary,
            custom_id="utilities_dash_btn",
        )
        self.bot = bot_instance
        self.server_settings = server_settings
        self.lang = lang

    async def callback(self, interaction: discord.Interaction) -> None:
        lang = await resolve_locale(interaction)
        if interaction.guild is None or not interaction.user.guild_permissions.manage_guild:
            view = template.error(
                title=get_string("utilities.dashboard.missing_perms_title", lang),
                message=get_string("utilities.dashboard.missing_perms_desc", lang),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        view = UtilitiesDashboardView(
            self.bot,
            self.server_settings,
            interaction.guild,
            interaction.user,
            from_dashboard=True,
        )
        await view.build()
        await interaction.followup.send(view=view, ephemeral=True)


register_dashboard_button(UtilitiesDashButton)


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
        register_dashboard_button(UtilitiesDashButton)
        if not self.reminder_loop.is_running():
            self.reminder_loop.start()

    async def cog_unload(self) -> None:
        unregister_dashboard_button(UtilitiesDashButton)
        if self.reminder_loop.is_running():
            self.reminder_loop.cancel()

    # -- Guild Settings Helpers ---------------------------------------------

    async def _get_guild_settings(self, guild_id: Optional[int]) -> Dict[str, Any]:
        if guild_id is None:
            return {}
        server_settings = getattr(self.bot, "server_settings", None)
        if server_settings is None:
            return {}
        raw = await server_settings.get_settings(guild_id)
        return raw if isinstance(raw, dict) else {}

    async def _get_afk_config(self, guild_id: int) -> Dict[str, Any]:
        settings = await self._get_guild_settings(guild_id)
        return normalize_afk_config(settings.get("afk"))

    async def _get_reminders_config(self, guild_id: Optional[int]) -> Dict[str, Any]:
        settings = await self._get_guild_settings(guild_id)
        return normalize_reminders_config(settings.get("reminders"))

    # -- AFK SQL Helpers ----------------------------------------------------

    async def _load_afk_records(self) -> Dict[str, Dict[str, Dict[str, Any]]]:
        raw = await db.get_global_data(AFK_GLOBAL_KEY)
        return raw if isinstance(raw, dict) else {}

    async def _save_afk_records(self, records: Dict[str, Dict[str, Dict[str, Any]]]) -> None:
        await db.save_global_data(AFK_GLOBAL_KEY, records)

    async def set_afk(
        self,
        guild_id: int,
        user_id: int,
        reason: str,
        since: Optional[float] = None,
        original_nick: Optional[str] = None,
        max_len: int = MAX_AFK_REASON_LENGTH,
    ) -> Dict[str, Any]:
        entry: Dict[str, Any] = {
            "reason": normalize_afk_reason(reason, max_len=max_len),
            "since": float(time.time() if since is None else since),
        }
        if original_nick is not None:
            entry["original_nick"] = original_nick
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

    async def _record_snooze_metadata(self, rem: Dict[str, Any]) -> None:
        rem_id = str(rem.get("id", ""))
        if not rem_id:
            return
        raw = await db.get_global_data(REMINDER_SNOOZE_KEY)
        cache = dict(raw) if isinstance(raw, dict) else {}
        cache[rem_id] = {
            "user_id": int(rem["user_id"]),
            "guild_id": rem.get("guild_id"),
            "channel_id": rem.get("channel_id"),
            "message": str(rem.get("message", "")),
            "delivery": str(rem.get("delivery", "dm") or "dm"),
            "stored_at": time.time(),
        }
        if len(cache) > MAX_SNOOZE_CACHE_ENTRIES:
            oldest = sorted(cache.items(), key=lambda kv: float(kv[1].get("stored_at", 0)))
            for k, _ in oldest[: len(cache) - MAX_SNOOZE_CACHE_ENTRIES]:
                cache.pop(k, None)
        await db.save_global_data(REMINDER_SNOOZE_KEY, cache)

    async def _get_snooze_metadata(self, reminder_id: str) -> Optional[Dict[str, Any]]:
        raw = await db.get_global_data(REMINDER_SNOOZE_KEY)
        if not isinstance(raw, dict):
            return None
        item = raw.get(str(reminder_id))
        return dict(item) if isinstance(item, dict) else None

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
        delivery: str = "dm",
        repeat: str = "none",
        max_per_user: int = MAX_ACTIVE_REMINDERS_PER_USER,
    ) -> Tuple[Optional[Dict[str, Any]], bool]:
        """Add a reminder if under the per-user cap. Returns (reminder, cap_reached)."""
        async with self._reminder_lock:
            all_reminders = await self._load_reminders()
            user_count = sum(
                1 for r in all_reminders if isinstance(r, dict) and int(r.get("user_id", 0)) == user_id
            )
            if user_count >= max_per_user:
                return None, True
            entry = {
                "id": uuid.uuid4().hex[:10],
                "user_id": int(user_id),
                "guild_id": int(guild_id) if guild_id is not None else None,
                "channel_id": int(channel_id) if channel_id is not None else None,
                "message": str(message)[:MAX_REMINDER_MESSAGE_LENGTH],
                "delivery": delivery if delivery in DELIVERY_CHOICES else "dm",
                "repeat": repeat if repeat in REPEAT_CHOICES else "none",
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

    async def clear_all_reminders(self, user_id: int) -> int:
        async with self._reminder_lock:
            all_reminders = await self._load_reminders()
            kept = [
                r for r in all_reminders if not (isinstance(r, dict) and int(r.get("user_id", 0)) == user_id)
            ]
            removed_count = len(all_reminders) - len(kept)
            if removed_count > 0:
                await self._save_reminders(kept)
            return removed_count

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

        afk_cfg = await self._get_afk_config(interaction.guild.id)
        if not afk_cfg["enabled"]:
            view = template.warning(
                title=get_string("afk.errors.disabled_title", lang),
                message=get_string("afk.errors.disabled_desc", lang),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        if reason and not afk_cfg["allow_custom_reason"]:
            cleaned_reason = ""
        else:
            cleaned_reason = normalize_afk_reason(reason, max_len=afk_cfg["max_reason_length"])

        now = time.time()
        original_nick: Optional[str] = None
        if afk_cfg["nickname_prefix_enabled"] and afk_cfg["nickname_prefix"]:
            bot_member = getattr(interaction.guild, "me", None)
            if can_manage_member_nickname(bot_member, interaction.user, interaction.guild):
                cur_nick = getattr(interaction.user, "nick", None)
                new_nick = compute_afk_nickname(
                    cur_nick,
                    getattr(interaction.user, "display_name", ""),
                    afk_cfg["nickname_prefix"],
                )
                if new_nick is not None and hasattr(interaction.user, "edit"):
                    try:
                        await interaction.user.edit(nick=new_nick)
                        original_nick = cur_nick if cur_nick is not None else ""
                    except (discord.Forbidden, discord.HTTPException):
                        pass

        await self.set_afk(
            interaction.guild.id,
            interaction.user.id,
            cleaned_reason,
            since=now,
            original_nick=original_nick,
            max_len=afk_cfg["max_reason_length"],
        )

        if afk_cfg["custom_set_message"]:
            msg = format_afk_template(
                afk_cfg["custom_set_message"],
                user=getattr(interaction.user, "mention", str(interaction.user.display_name)),
                reason=cleaned_reason,
                duration="0s",
                since=f"<t:{int(now)}:R>",
            )
        elif cleaned_reason:
            msg = get_string("afk.set.with_reason", lang, reason=cleaned_reason)
        else:
            msg = get_string("afk.set.no_reason", lang)

        ann_hint = None
        try:
            from core.announcements import (
                maybe_get_announcement_command_hint,
                user_can_manage_announcements,
            )
            ann_hint = await maybe_get_announcement_command_hint(
                guild_id=interaction.guild_id,
                user_id=interaction.user.id,
                can_manage_announcements=user_can_manage_announcements(
                    interaction.user, interaction.channel
                ),
                lang=lang,
                command_name="afk",
                channel_id=getattr(interaction.channel, "id", None),
            )
        except ImportError:
            pass

        view = template.success(
            title=f"<a:afk:1586144459215872071> {get_string('afk.set.title', lang)}",
            message=msg,
            footer=ann_hint,
        )
        await interaction.response.send_message(view=view)

    @app_commands.command(name="remind", description="Set a persistent reminder")
    @app_commands.describe(
        when="When to remind you (e.g. 10m, 2h30m, tomorrow 6pm, friday 15:00)",
        message="What you want to be reminded about",
        delivery="Where to deliver the reminder (defaults to server setting)",
        repeat="Optional recurring schedule",
    )
    @app_commands.choices(
        delivery=[
            app_commands.Choice(name="Direct Message (DM)", value="dm"),
            app_commands.Choice(name="This Channel", value="channel"),
        ],
        repeat=[
            app_commands.Choice(name="No repeat", value="none"),
            app_commands.Choice(name="Hourly", value="hourly"),
            app_commands.Choice(name="Daily", value="daily"),
            app_commands.Choice(name="Weekly", value="weekly"),
            app_commands.Choice(name="Monthly", value="monthly"),
        ],
    )
    async def remind_command(
        self,
        interaction: discord.Interaction,
        when: str,
        message: str,
        delivery: Optional[app_commands.Choice[str]] = None,
        repeat: Optional[app_commands.Choice[str]] = None,
    ) -> None:
        lang = await resolve_locale(interaction)
        guild_id = interaction.guild.id if interaction.guild else None
        rem_cfg = await self._get_reminders_config(guild_id)

        if guild_id is not None and not rem_cfg["enabled"]:
            view = template.warning(
                title=get_string("reminders.errors.disabled_title", lang),
                message=get_string("reminders.errors.disabled_desc", lang),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        now = time.time()
        due_at, parse_err = parse_reminder_time(when, lang=lang, now=now)
        if parse_err or due_at is None:
            view = template.error(
                title=get_string("reminders.errors.title", lang),
                message=get_string(parse_err or "reminders.errors.invalid_duration", lang),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        is_valid, bound_err = validate_reminder_due_at(
            due_at,
            now=now,
            min_seconds=rem_cfg["min_seconds"],
            max_days=rem_cfg["max_days"],
        )
        if not is_valid:
            view = template.error(
                title=get_string("reminders.errors.title", lang),
                message=get_string(
                    bound_err or "reminders.errors.invalid_duration",
                    lang,
                    min_seconds=rem_cfg["min_seconds"],
                    max_days=rem_cfg["max_days"],
                ),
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

        chosen_delivery = (
            delivery.value if delivery is not None else rem_cfg["default_delivery"]
        )
        chosen_repeat = repeat.value if repeat is not None else "none"

        entry, cap_reached = await self.add_reminder(
            user_id=interaction.user.id,
            message=cleaned_msg,
            due_at=due_at,
            guild_id=guild_id,
            channel_id=interaction.channel.id if interaction.channel else None,
            delivery=chosen_delivery,
            repeat=chosen_repeat,
            max_per_user=rem_cfg["max_per_user"],
        )
        if cap_reached or entry is None:
            view = template.warning(
                title=get_string("reminders.errors.limit_title", lang),
                message=get_string(
                    "reminders.errors.limit_desc", lang, limit=rem_cfg["max_per_user"]
                ),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        due_ts = int(due_at)
        desc = get_string(
            "reminders.created.desc",
            lang,
            message=entry["message"],
            relative=f"<t:{due_ts}:R>",
            full_time=f"<t:{due_ts}:f>",
        )
        meta_parts = [get_string(f"reminders.delivery_mode.{chosen_delivery}", lang)]
        if chosen_repeat != "none":
            meta_parts.append(get_string(f"reminders.repeat.{chosen_repeat}", lang))
        desc = f"{desc}\n-# {' · '.join(meta_parts)}"

        ann_hint = None
        try:
            from core.announcements import (
                maybe_get_announcement_command_hint,
                user_can_manage_announcements,
            )
            ann_hint = await maybe_get_announcement_command_hint(
                guild_id=interaction.guild_id,
                user_id=interaction.user.id,
                can_manage_announcements=user_can_manage_announcements(
                    interaction.user, interaction.channel
                ),
                lang=lang,
                command_name="remind",
                channel_id=getattr(interaction.channel, "id", None),
            )
        except ImportError:
            pass

        view = template.success(
            title=f"<a:reminder:1586144452576153711> {get_string('reminders.created.title', lang)}",
            message=desc,
            footer=ann_hint,
        )
        await interaction.response.send_message(view=view, ephemeral=True)

    @app_commands.command(name="reminders", description="View and manage your active reminders")
    async def reminders_command(self, interaction: discord.Interaction) -> None:
        lang = await resolve_locale(interaction)
        guild_id = interaction.guild.id if interaction.guild else None
        rem_cfg = await self._get_reminders_config(guild_id)
        mine = await self.get_user_reminders(interaction.user.id)
        view = RemindersListView(
            self,
            interaction.user.id,
            lang,
            mine,
            max_per_user=rem_cfg["max_per_user"],
        )
        await interaction.response.send_message(view=view, ephemeral=True)

    # -- Persistent Snooze Button Listener ----------------------------------

    @commands.Cog.listener("on_interaction")
    async def on_interaction_snooze(self, interaction: discord.Interaction) -> None:
        if getattr(interaction, "type", None) != discord.InteractionType.component:
            return
        data = getattr(interaction, "data", None) or {}
        custom_id = data.get("custom_id", "") if isinstance(data, dict) else ""
        parsed = parse_snooze_custom_id(custom_id)
        if parsed is None:
            return

        dur_key, rem_id = parsed
        lang = await resolve_locale(interaction)
        meta = await self._get_snooze_metadata(rem_id)
        if meta is None:
            view = template.warning(
                title=get_string("reminders.snooze.expired_title", lang),
                message=get_string("reminders.snooze.expired_desc", lang),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        if int(meta["user_id"]) != interaction.user.id:
            view = template.error(
                title=get_string("reminders.errors.not_yours_title", lang),
                message=get_string("reminders.errors.not_yours_desc", lang),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        guild_id = meta.get("guild_id")
        rem_cfg = await self._get_reminders_config(guild_id)
        due_at = time.time() + SNOOZE_DURATIONS[dur_key]
        entry, cap_reached = await self.add_reminder(
            user_id=interaction.user.id,
            message=meta["message"],
            due_at=due_at,
            guild_id=guild_id,
            channel_id=meta.get("channel_id"),
            delivery=meta.get("delivery", "dm"),
            repeat="none",
            max_per_user=rem_cfg["max_per_user"],
        )
        if cap_reached or entry is None:
            view = template.warning(
                title=get_string("reminders.errors.limit_title", lang),
                message=get_string(
                    "reminders.errors.limit_desc", lang, limit=rem_cfg["max_per_user"]
                ),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        due_ts = int(due_at)
        view = template.success(
            title=get_string("reminders.snooze.success_title", lang),
            message=get_string(
                "reminders.snooze.success_desc",
                lang,
                relative=f"<t:{due_ts}:R>",
                full_time=f"<t:{due_ts}:f>",
                message=entry["message"],
            ),
        )
        await interaction.response.send_message(view=view, ephemeral=True)

    # -- AFK Message Listener -----------------------------------------------

    @commands.Cog.listener("on_message")
    async def on_message_afk(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is None:
            return

        guild_id = message.guild.id
        afk_cfg = await self._get_afk_config(guild_id)
        if not afk_cfg["enabled"]:
            return

        author_roles = [r.id for r in getattr(message.author, "roles", [])]
        channel_id = getattr(message.channel, "id", None)
        if is_afk_ignored(channel_id, author_roles, afk_cfg):
            return

        guild_afk = await self.get_guild_afk_map(guild_id)
        if not guild_afk:
            return

        now = time.time()
        show_duration = afk_cfg["show_duration"]

        # 1. Auto-clear sender's AFK status (respecting auto_clear & grace period)
        sender_key = str(message.author.id)
        if afk_cfg["auto_clear"] and sender_key in guild_afk:
            entry = guild_afk[sender_key]
            since = float(entry.get("since", now))
            if (now - since) >= afk_cfg["auto_clear_grace_seconds"]:
                cleared = await self.clear_afk(guild_id, message.author.id)
                if cleared is not None:
                    # Restore nickname if prefix enabled
                    if afk_cfg["nickname_prefix_enabled"]:
                        bot_member = getattr(message.guild, "me", None)
                        if can_manage_member_nickname(bot_member, message.author, message.guild):
                            orig = cleared.get("original_nick")
                            target_orig = None if orig == "" else orig
                            should_update, restored = strip_afk_nickname(
                                getattr(message.author, "nick", None),
                                afk_cfg["nickname_prefix"],
                                target_orig if "original_nick" in cleared else None,
                            )
                            if should_update and hasattr(message.author, "edit"):
                                try:
                                    await message.author.edit(nick=restored)
                                except (discord.Forbidden, discord.HTTPException):
                                    pass

                    lang = await resolve_locale(message)
                    dur_str = format_duration(now - since)
                    if afk_cfg["custom_return_message"]:
                        desc = format_afk_template(
                            afk_cfg["custom_return_message"],
                            user=message.author.mention,
                            reason=str(cleared.get("reason", "")),
                            duration=dur_str,
                            since=f"<t:{int(since)}:R>",
                        )
                    elif show_duration:
                        desc = get_string(
                            "afk.cleared.with_duration",
                            lang,
                            user=message.author.mention,
                            duration=dur_str,
                        )
                    else:
                        desc = get_string("afk.cleared.simple", lang, user=message.author.mention)
                    view = template.message(
                        title=get_string("afk.cleared.title", lang),
                        message=desc,
                    )
                    send_kwargs: Dict[str, Any] = {"view": view}
                    if afk_cfg["welcome_back_delete_after_seconds"] > 0:
                        send_kwargs["delete_after"] = afk_cfg["welcome_back_delete_after_seconds"]
                    try:
                        await message.channel.send(**send_kwargs)
                    except (discord.Forbidden, discord.HTTPException):
                        pass

        # 2. Notify when mentioning AFK user(s)
        if not message.mentions:
            return

        afk_lines: List[str] = []
        seen_ids = set()
        lang_mention: Optional[str] = None
        cooldown_secs = afk_cfg["mention_cooldown_seconds"]

        for target in message.mentions:
            if target.bot or target.id == message.author.id or target.id in seen_ids:
                continue
            seen_ids.add(target.id)
            entry = guild_afk.get(str(target.id))
            if not entry:
                continue

            cd_key = (message.channel.id, target.id)
            last_notified = self._afk_mention_cooldowns.get(cd_key, 0.0)
            if now - last_notified < cooldown_secs:
                continue
            self._afk_mention_cooldowns[cd_key] = now

            if lang_mention is None:
                lang_mention = await resolve_locale(message)

            reason = entry.get("reason", "")
            since_val = float(entry.get("since", now))
            since_ts = int(since_val)
            if afk_cfg["custom_mention_message"]:
                line = format_afk_template(
                    afk_cfg["custom_mention_message"],
                    user=target.display_name,
                    reason=reason,
                    duration=format_duration(now - since_val),
                    since=f"<t:{since_ts}:R>",
                )
            elif reason and show_duration:
                line = get_string(
                    "afk.mention.with_reason_and_time",
                    lang_mention,
                    user=target.display_name,
                    reason=reason,
                    since=f"<t:{since_ts}:R>",
                )
            elif reason:
                line = get_string(
                    "afk.mention.with_reason",
                    lang_mention,
                    user=target.display_name,
                    reason=reason,
                )
            elif show_duration:
                line = get_string(
                    "afk.mention.with_time",
                    lang_mention,
                    user=target.display_name,
                    since=f"<t:{since_ts}:R>",
                )
            else:
                line = get_string("afk.mention.simple", lang_mention, user=target.display_name)
            afk_lines.append(line)

        if afk_lines and lang_mention is not None:
            view = template.message(
                title=get_string("afk.mention.title", lang_mention),
                message="\n".join(afk_lines),
            )
            send_kwargs = {"view": view}
            if afk_cfg["mention_delete_after_seconds"] > 0:
                send_kwargs["delete_after"] = afk_cfg["mention_delete_after_seconds"]
            try:
                await message.channel.send(**send_kwargs)
            except (discord.Forbidden, discord.HTTPException):
                pass

    # -- Background Reminder Delivery Loop ----------------------------------

    @tasks.loop(seconds=30)
    async def reminder_loop(self) -> None:
        now = time.time()
        async with self._reminder_lock:
            all_reminders = await self._load_reminders()
            if not all_reminders:
                return
            due, remaining = get_due_reminders(all_reminders, now=now)
            if not due:
                return
            # Reschedule repeating reminders
            for rem in due:
                next_due = compute_next_repeat(float(rem.get("due_at", now)), rem.get("repeat"), now=now)
                if next_due is not None:
                    rescheduled = dict(rem)
                    rescheduled["due_at"] = next_due
                    remaining.append(rescheduled)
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
        delivery = str(rem.get("delivery", "dm") or "dm")

        await self._record_snooze_metadata(rem)
        rem_cfg = await self._get_reminders_config(guild_id)
        lang = await resolve_locale(_LocaleContext(user_id, guild_id))
        view = ReminderDeliveryView(rem, lang)

        async def _send_channel() -> bool:
            if channel_id is None:
                return False
            channel = self.bot.get_channel(int(channel_id))
            if channel is None or not hasattr(channel, "send"):
                return False
            kwargs: Dict[str, Any] = {"view": view}
            if rem_cfg["ping_user"]:
                kwargs["content"] = f"<@{user_id}>"
            try:
                await channel.send(**kwargs)
                return True
            except (discord.Forbidden, discord.HTTPException):
                return False

        async def _send_dm() -> bool:
            user = self.bot.get_user(user_id)
            if user is None:
                try:
                    user = await self.bot.fetch_user(user_id)
                except (discord.NotFound, discord.HTTPException):
                    user = None
            if user is None:
                return False
            try:
                await user.send(view=view)
                return True
            except (discord.Forbidden, discord.HTTPException):
                return False

        if delivery == "channel":
            if await _send_channel():
                return
            await _send_dm()
        else:
            if await _send_dm():
                return
            if rem_cfg["allow_channel_fallback"]:
                await _send_channel()


# ---------------------------------------------------------------------------
# /ask Settings Registry Integration
# ---------------------------------------------------------------------------

def _register_utilities_settings() -> None:
    try:
        from core.settings_registry import register_setting
    except ImportError:
        return

    # AFK Settings (16)
    afk_specs = [
        ("afk.enabled", "Enable or disable the /afk status system on this server.", "bool", True, {}),
        ("afk.show_duration", "Show how long a user has been AFK in mention notices and welcome-back messages.", "bool", True, {}),
        ("afk.nickname_prefix_enabled", "Prepend a prefix to a member's nickname while AFK.", "bool", False, {}),
        ("afk.nickname_prefix", "Nickname prefix applied while AFK (max 16 chars).", "str", "[AFK] ", {}),
        ("afk.auto_clear", "Automatically clear AFK status when the user sends a message.", "bool", True, {}),
        ("afk.auto_clear_grace_seconds", "Seconds after setting AFK before messages auto-clear it (0-300).", "int", 5, {"min_value": 0, "max_value": 300}),
        ("afk.mention_cooldown_seconds", "Cooldown in seconds between AFK mention notices per channel/user (5-300).", "int", 30, {"min_value": 5, "max_value": 300}),
        ("afk.mention_delete_after_seconds", "Auto-delete AFK mention notices after N seconds (0 = never, max 300).", "int", 0, {"min_value": 0, "max_value": 300}),
        ("afk.welcome_back_delete_after_seconds", "Auto-delete welcome-back messages after N seconds (0 = never, max 300).", "int", 15, {"min_value": 0, "max_value": 300}),
        ("afk.ignored_channel_ids", "Channel IDs where AFK auto-clear and mention notices are ignored.", "channel_id_list", [], {}),
        ("afk.ignored_role_ids", "Role IDs whose members are ignored by AFK auto-clear.", "role_id_list", [], {}),
        ("afk.allow_custom_reason", "Allow members to provide a custom AFK reason.", "bool", True, {}),
        ("afk.max_reason_length", "Maximum allowed AFK reason length (20-256).", "int", 140, {"min_value": 20, "max_value": 256}),
        ("afk.custom_set_message", "Custom AFK set message template ({user}, {reason}, {duration}, {since}).", "str", "", {}),
        ("afk.custom_return_message", "Custom AFK welcome-back message template ({user}, {reason}, {duration}, {since}).", "str", "", {}),
        ("afk.custom_mention_message", "Custom AFK mention notice template ({user}, {reason}, {duration}, {since}).", "str", "", {}),
    ]
    for key, desc, vtype, default, extra in afk_specs:
        field = key.split(".", 1)[1]
        register_setting(
            key=key,
            description=desc,
            value_type=vtype,
            default=default,
            category="utilities",
            storage_path=("afk", field),
            source="utilities",
            **extra,
        )

    # Reminders Settings (7)
    rem_specs = [
        ("reminders.enabled", "Enable or disable /remind on this server.", "bool", True, {}),
        ("reminders.default_delivery", "Default reminder delivery target ('dm' or 'channel').", "enum", "dm", {"choices": ("dm", "channel")}),
        ("reminders.allow_channel_fallback", "Fallback to the original channel if a DM cannot be delivered.", "bool", True, {}),
        ("reminders.max_per_user", "Maximum active reminders allowed per user (1-100).", "int", 25, {"min_value": 1, "max_value": 100}),
        ("reminders.min_seconds", "Minimum reminder lead time in seconds (10-3600).", "int", 30, {"min_value": 10, "max_value": 3600}),
        ("reminders.max_days", "Maximum reminder horizon in days (1-730).", "int", 365, {"min_value": 1, "max_value": 730}),
        ("reminders.ping_user", "Ping the user when delivering a reminder in a server channel.", "bool", True, {}),
    ]
    for key, desc, vtype, default, extra in rem_specs:
        field = key.split(".", 1)[1]
        register_setting(
            key=key,
            description=desc,
            value_type=vtype,
            default=default,
            category="utilities",
            storage_path=("reminders", field),
            source="utilities",
            **extra,
        )


_register_utilities_settings()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Utilities(bot))
