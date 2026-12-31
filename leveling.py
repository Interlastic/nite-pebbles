"""Nite-Pebbles Leveling & XP system.

Provides passive message XP with cooldowns, deterministic level curves,
role rewards (stacking or replacing), level-up announcements, paginated
leaderboards, V2 rank cards, /dashboard configuration, /ask settings
registry integration, and optional moderation_logs emission.
"""

from __future__ import annotations

import copy
import datetime
import io
import os
import random
import time
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import discord
from discord import app_commands, ui
from discord.ext import commands, tasks

from core.db_manager import db
from leveling_antispam import (
    AntiSpamTracker,
    DEFAULT_ANTISPAM_CONFIG,
    PENALTY_ACTIONS,
    normalize_antispam_config,
)
from leveling_curves import (
    CURVE_TYPES,
    DEFAULT_CURVE_CONFIG,
    format_curve_formula,
    get_bot_default_curve,
    get_bot_default_formula_text,
    level_from_xp,
    normalize_curve_config,
    render_curve_preview_png,
    total_xp_for_level,
    validate_custom_formula,
    xp_for_level,
)
from leveling_import import (
    API_SOURCES,
    IMPORT_STRATEGIES,
    IMPORT_VALUE_MODES,
    ImportRecord,
    ImportSourceError,
    ScreenshotMatchResult,
    apply_import_records,
    fetch_api_leaderboard,
    parse_export_bytes,
    parse_leaderboard_screenshot,
    parse_leaderboard_screenshots_batch,
)
from locales import get_string, resolve_locale
from pebble_utils import register_dashboard_button, unregister_dashboard_button
from ui_templates import template

try:
    from core.topgg import topgg as _topgg_client
except ImportError:
    _topgg_client = None

# Custom NiteBot emojis (no standard Unicode emojis)
EMOJI_SUCCESS = "<:ch:1481722599590334565>"
EMOJI_ERROR = "<:cr:1481722596327297177>"
EMOJI_WARN = "<:wn:1520360511039082537>"
EMOJI_LEVELS = "<a:levels:1586136999243284530>"
EMOJI_ANTI_SPAM = "<a:anti_spam:1586779388618346756>"
EMOJI_VOICE_MIC = "<a:voice_mic:1586779385602506903>"
EMOJI_VOTE_BOOST = "<a:vote_boost:1586779382331080774>"
EMOJI_XP_CURVE = "<a:xp_curve:1586779378832900096>"

ANNOUNCE_MODES: Tuple[str, ...] = ("current", "channel", "dm", "off")
DECAY_MODES: Tuple[str, ...] = ("percent", "flat")
LEADERBOARD_PERIODS: Tuple[str, ...] = ("all", "weekly", "monthly")
COMMAND_PREFIXES: Tuple[str, ...] = ("/", "!", "?", ".")
DEFAULT_ACCENT_COLOR = "#5865F2"
LEADERBOARD_PAGE_SIZE = 10

# Short-lived in-memory Top.gg voter cache: user_id -> (has_voted, expires_monotonic)
_VOTER_CACHE: Dict[int, Tuple[bool, float]] = {}
_VOTER_CACHE_TTL_POSITIVE = 300.0
_VOTER_CACHE_TTL_NEGATIVE = 120.0


def get_topgg_vote_url(bot: Optional[Any] = None) -> str:
    """Resolve the Top.gg vote URL from env, bot user ID, or fallback."""
    env_url = os.getenv("TOP_GG_VOTE_URL")
    if env_url and env_url.strip():
        return env_url.strip()
    bot_user = getattr(bot, "user", None)
    bot_id = getattr(bot_user, "id", None)
    if bot_id:
        return f"https://top.gg/bot/{bot_id}/vote"
    return "https://top.gg"


def mark_topgg_voter_active(user_id: int, ttl: float = _VOTER_CACHE_TTL_POSITIVE) -> None:
    """Immediately mark a user as an active Top.gg voter in cache."""
    _VOTER_CACHE[int(user_id)] = (True, time.monotonic() + max(10.0, float(ttl)))


async def is_topgg_voter(user_id: int, topgg_inst: Optional[Any] = None) -> bool:
    """Return True if the user has an active Top.gg vote (with caching)."""
    uid = int(user_id)
    now = time.monotonic()
    cached = _VOTER_CACHE.get(uid)
    if cached is not None and cached[1] > now:
        return cached[0]

    client = topgg_inst if topgg_inst is not None else _topgg_client
    if client is None or not getattr(client, "is_configured", False):
        return False
    try:
        voted = bool(await client.has_voted(uid))
    except Exception:
        return False

    ttl = _VOTER_CACHE_TTL_POSITIVE if voted else _VOTER_CACHE_TTL_NEGATIVE
    _VOTER_CACHE[uid] = (voted, now + ttl)
    return voted


def current_week_key(now: Optional[datetime.datetime] = None) -> str:
    dt = now or datetime.datetime.now(datetime.timezone.utc)
    iso = dt.isocalendar()
    return f"{iso.year:04d}-W{iso.week:02d}"


def current_month_key(now: Optional[datetime.datetime] = None) -> str:
    dt = now or datetime.datetime.now(datetime.timezone.utc)
    return f"{dt.year:04d}-{dt.month:02d}"


DEFAULT_LEVELING_CONFIG: Dict[str, Any] = {
    "enabled": False,
    "cooldown_seconds": 60,
    "xp_min": 15,
    "xp_max": 25,
    "min_message_length": 3,
    "ignore_commands": True,
    "global_multiplier": 1.0,
    "channel_multipliers": {},
    "role_multipliers": {},
    "announce_mode": "current",
    "announce_channel_id": None,
    "level_up_title": "",
    "level_up_message": "",
    "level_up_footer": "",
    "level_up_show_avatar": True,
    "level_up_show_progress": False,
    "level_up_image_url": "",
    "level_up_ping_user": True,
    "reward_level_up_title": "",
    "reward_level_up_message": "",
    "reward_level_up_footer": "",
    "reward_level_up_image_url": "",
    "announce_delete_after_seconds": 0,
    "card_accent_color": DEFAULT_ACCENT_COLOR,
    "dm_on_reward": False,
    "reset_on_leave": False,
    "ignored_channel_ids": [],
    "ignored_role_ids": [],
    "role_rewards": {},
    "stack_rewards": True,
    # Customizable XP curve
    "curve": copy.deepcopy(DEFAULT_CURVE_CONFIG),
    # Customizable anti-spam & behavior penalties
    "anti_spam": copy.deepcopy(DEFAULT_ANTISPAM_CONFIG),
    # Voice Chat XP
    "voice_enabled": False,
    "voice_xp_per_minute": 10,
    "voice_min_members": 2,
    "voice_ignore_muted": True,
    "voice_ignore_deafened": True,
    "voice_ignore_afk": True,
    "voice_ignored_channel_ids": [],
    # Thread, Forum, Attachment & Long-Message Bonuses
    "allow_threads": True,
    "allow_forums": True,
    "attachment_bonus_multiplier": 1.0,
    "long_message_threshold": 0,
    "long_message_bonus_multiplier": 1.0,
    # XP Decay / Inactivity (OFF by default)
    "decay_enabled": False,
    "decay_inactive_days": 14,
    "decay_mode": "percent",
    "decay_amount": 5.0,
    "decay_min_xp": 0,
    # Periodic Leaderboards (old periods auto-deleted)
    "track_weekly": True,
    "track_monthly": True,
    # Top.gg Voter XP Boost
    "voter_boost_enabled": True,
    "voter_boost_percent": 10,
    "advertise_voter_boost": True,
}


# ---------------------------------------------------------------------------
# Pure Progress Bar, Multiplier, Color & Role Reward Helpers
# ---------------------------------------------------------------------------


def build_progress_bar(current: int, needed: int, length: int = 12) -> str:
    """Render a clean text progress bar without Unicode emojis."""
    if needed <= 0:
        ratio = 1.0
    else:
        ratio = max(0.0, min(1.0, current / needed))
    filled = int(round(ratio * length))
    bar = "█" * filled + "░" * (length - filled)
    pct = int(round(ratio * 100))
    return f"`[{bar}] {pct}%`"


def validate_hex_color(value: Any) -> str:
    """Validate and normalize a hex color string to `#RRGGBB`."""
    if not isinstance(value, str):
        raise ValueError("Hex color must be a string like '#5865F2'.")
    cleaned = value.strip()
    if cleaned.startswith("#"):
        cleaned = cleaned[1:]
    if len(cleaned) != 6:
        raise ValueError(f"Invalid hex color '{value}'; expected 6 hex digits like '#5865F2'.")
    try:
        int(cleaned, 16)
    except ValueError as exc:
        raise ValueError(f"Invalid hex color '{value}'; expected 6 hex digits like '#5865F2'.") from exc
    return f"#{cleaned.upper()}"


def parse_hex_color(value: Optional[str], default: str = DEFAULT_ACCENT_COLOR) -> discord.Color:
    """Convert a hex color string to `discord.Color`, falling back safely."""
    try:
        normalized = validate_hex_color(value if value is not None else default)
        return discord.Color(int(normalized[1:], 16))
    except (ValueError, TypeError):
        return discord.Color.blurple()


def validate_multipliers_map(value: Any, *, kind: str = "channel") -> Dict[str, float]:
    """Validate a `{id_str: multiplier}` mapping with multipliers in `[0.25, 5.0]`."""
    if not isinstance(value, dict):
        raise ValueError(f"{kind}_multipliers must be a JSON object mapping {kind} IDs to multipliers.")
    cleaned: Dict[str, float] = {}
    prefix = "<#" if kind == "channel" else "<@&"
    for raw_id, raw_mult in value.items():
        id_str = str(raw_id).strip()
        if id_str.startswith(prefix) and id_str.endswith(">"):
            id_str = id_str[len(prefix):-1].strip()
        if not id_str.isdigit():
            raise ValueError(f"Invalid {kind} ID '{raw_id}' in {kind}_multipliers.")
        try:
            mult = float(raw_mult)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid multiplier '{raw_mult}' for {kind} {id_str}.") from exc
        if mult < 0.25 or mult > 5.0:
            raise ValueError(f"Multiplier for {kind} {id_str} must be between 0.25 and 5.0.")
        cleaned[str(int(id_str))] = round(mult, 2)
    return cleaned


def compute_effective_multiplier(
    config: Dict[str, Any],
    channel_id: Optional[int],
    role_ids: Iterable[int],
    *,
    parent_channel_id: Optional[int] = None,
) -> float:
    """Compute `global_multiplier * channel_multiplier * max_role_multiplier`."""
    try:
        global_mult = float(config.get("global_multiplier", 1.0))
    except (TypeError, ValueError):
        global_mult = 1.0
    global_mult = max(0.25, min(5.0, global_mult))

    ch_map = config.get("channel_multipliers") or {}
    ch_mult = 1.0
    if isinstance(ch_map, dict):
        if channel_id is not None and str(channel_id) in ch_map:
            ch_mult = float(ch_map[str(channel_id)])
        elif parent_channel_id is not None and str(parent_channel_id) in ch_map:
            ch_mult = float(ch_map[str(parent_channel_id)])

    role_map = config.get("role_multipliers") or {}
    role_mult = 1.0
    if isinstance(role_map, dict):
        matched = [float(role_map[str(rid)]) for rid in role_ids if str(rid) in role_map]
        if matched:
            role_mult = max(matched)

    return round(global_mult * ch_mult * role_mult, 4)


def apply_xp_multiplier(base_xp: int, multiplier: float) -> int:
    """Apply a multiplier to base XP, always awarding at least 1 XP."""
    return max(1, int(round(int(base_xp) * float(multiplier))))


def is_command_message(content: str) -> bool:
    """Return True if a message starts with a common bot command prefix."""
    stripped = (content or "").strip()
    return bool(stripped) and stripped.startswith(COMMAND_PREFIXES)


def validate_image_url(value: Any) -> str:
    """Validate an optional HTTP(S) image/GIF URL for level-up cards."""
    if value is None:
        return ""
    cleaned = str(value).strip()
    if not cleaned:
        return ""
    if len(cleaned) > 500 or not (cleaned.startswith("https://") or cleaned.startswith("http://")):
        raise ValueError("Image URL must start with http:// or https:// and be at most 500 characters.")
    if any(ch.isspace() for ch in cleaned):
        raise ValueError("Image URL must not contain spaces.")
    return cleaned


def format_next_reward(level: int, role_rewards: Optional[Dict[str, Any]], lang: str = "en") -> str:
    """Return the next upcoming role reward above `level` (e.g. `<@&id> (Level 10)`), or empty string."""
    upcoming: List[Tuple[int, int]] = []
    for lvl_str, rid in (role_rewards or {}).items():
        if str(lvl_str).isdigit() and str(rid).isdigit():
            lvl_i = int(lvl_str)
            if lvl_i > int(level):
                upcoming.append((lvl_i, int(rid)))
    if not upcoming:
        return ""
    upcoming.sort(key=lambda pair: pair[0])
    next_lvl, next_rid = upcoming[0]
    return get_string("leveling.level_up.next_reward_fmt", lang, role=f"<@&{next_rid}>", level=next_lvl)


def render_level_up_message(
    template_str: str,
    *,
    user: str,
    level: int,
    xp: int,
    total_xp: int,
    rewards: str = "",
    username: str = "",
    server: str = "",
    previous_level: Optional[int] = None,
    previous_xp: Optional[int] = None,
    next_level: Optional[int] = None,
    xp_to_next: Optional[int] = None,
    next_reward: str = "",
    channel: str = "",
    new_reward: Optional[str] = None,
) -> str:
    """Safely render a custom level-up text template with supported placeholders.

    Supported placeholders:
      - `{user}` / `{mention}`: Member mention (e.g. `<@123>`).
      - `{username}` / `{name}`: Member display name (no mention).
      - `{level}`: New level reached.
      - `{previous_level}`: Previous level before this level-up.
      - `{next_level}`: Next level after this one (`level + 1`).
      - `{xp}`: XP gained from the triggering message/voice tick.
      - `{previous_xp}`: Total XP right before this level-up.
      - `{total_xp}`: Total accumulated XP after this level-up.
      - `{xp_to_next}`: Remaining XP needed to reach `{next_level}`.
      - `{next_reward}`: Next upcoming role reward & level, or empty if none.
      - `{channel}`: Mention of the channel where the user leveled up, or empty.
      - `{server}`: Guild name.
      - `{rewards}`: Legacy reward summary line, or empty if none.
      - `{new_reward}`: (Separate Role Reward message only) Newly unlocked role mention(s).
    """
    raw = str(template_str)
    rewards_str = str(rewards or "").strip()
    next_reward_str = str(next_reward or "").strip()

    # Drop lines that consisted solely of an empty optional placeholder so no blank line remains.
    drop_tokens: Set[str] = set()
    if not rewards_str:
        drop_tokens.add("{rewards}")
    if not next_reward_str:
        drop_tokens.add("{next_reward}")
    if drop_tokens and any(tok in raw for tok in drop_tokens):
        kept_lines = [line for line in raw.splitlines() if line.strip() not in drop_tokens]
        rendered = "\n".join(kept_lines)
    else:
        rendered = raw

    prev_lvl_val = max(0, int(level) - 1) if previous_level is None else int(previous_level)
    prev_xp_val = max(0, int(total_xp) - int(xp)) if previous_xp is None else max(0, int(previous_xp))
    next_lvl_val = int(level) + 1 if next_level is None else int(next_level)
    xp_to_next_val = 0 if xp_to_next is None else max(0, int(xp_to_next))
    display_name = str(username or user)

    replacements: Dict[str, str] = {
        "{user}": str(user),
        "{mention}": str(user),
        "{username}": display_name,
        "{name}": display_name,
        "{level}": str(level),
        "{previous_level}": str(prev_lvl_val),
        "{next_level}": str(next_lvl_val),
        "{xp}": f"{int(xp):,}",
        "{previous_xp}": f"{prev_xp_val:,}",
        "{total_xp}": f"{int(total_xp):,}",
        "{xp_to_next}": f"{xp_to_next_val:,}",
        "{next_reward}": next_reward_str,
        "{channel}": str(channel or ""),
        "{rewards}": rewards_str,
        "{server}": str(server),
    }
    if new_reward is not None:
        replacements["{new_reward}"] = str(new_reward).strip()

    for token, val in replacements.items():
        rendered = rendered.replace(token, val)
    return rendered.strip()


def normalize_leveling_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Merge a guild's raw leveling config dict with safe defaults."""
    cfg = copy.deepcopy(DEFAULT_LEVELING_CONFIG)
    if not isinstance(raw, dict):
        return cfg

    cfg["enabled"] = bool(raw.get("enabled", cfg["enabled"]))

    try:
        cfg["cooldown_seconds"] = max(0, min(3600, int(raw.get("cooldown_seconds", cfg["cooldown_seconds"]))))
    except (TypeError, ValueError):
        pass

    try:
        xp_min = max(1, min(1000, int(raw.get("xp_min", cfg["xp_min"]))))
    except (TypeError, ValueError):
        xp_min = cfg["xp_min"]
    try:
        xp_max = max(1, min(1000, int(raw.get("xp_max", cfg["xp_max"]))))
    except (TypeError, ValueError):
        xp_max = cfg["xp_max"]
    if xp_min > xp_max:
        xp_min, xp_max = xp_max, xp_min
    cfg["xp_min"] = xp_min
    cfg["xp_max"] = xp_max

    try:
        cfg["min_message_length"] = max(0, min(100, int(raw.get("min_message_length", cfg["min_message_length"]))))
    except (TypeError, ValueError):
        pass

    cfg["ignore_commands"] = bool(raw.get("ignore_commands", cfg["ignore_commands"]))

    try:
        g_mult = float(raw.get("global_multiplier", cfg["global_multiplier"]))
        cfg["global_multiplier"] = round(max(0.25, min(5.0, g_mult)), 2)
    except (TypeError, ValueError):
        pass

    ch_mults: Dict[str, float] = {}
    raw_ch_mults = raw.get("channel_multipliers", {})
    if isinstance(raw_ch_mults, dict):
        for k, v in raw_ch_mults.items():
            if str(k).isdigit():
                try:
                    ch_mults[str(int(k))] = round(max(0.25, min(5.0, float(v))), 2)
                except (TypeError, ValueError):
                    continue
    cfg["channel_multipliers"] = ch_mults

    role_mults: Dict[str, float] = {}
    raw_role_mults = raw.get("role_multipliers", {})
    if isinstance(raw_role_mults, dict):
        for k, v in raw_role_mults.items():
            if str(k).isdigit():
                try:
                    role_mults[str(int(k))] = round(max(0.25, min(5.0, float(v))), 2)
                except (TypeError, ValueError):
                    continue
    cfg["role_multipliers"] = role_mults

    mode = str(raw.get("announce_mode", cfg["announce_mode"])).lower()
    if mode == "disabled":
        mode = "off"
    elif mode == "custom":
        mode = "channel"
    cfg["announce_mode"] = mode if mode in ANNOUNCE_MODES else "current"

    ch_id = raw.get("announce_channel_id")
    if ch_id is not None and str(ch_id).isdigit():
        cfg["announce_channel_id"] = int(ch_id)
    else:
        cfg["announce_channel_id"] = None

    raw_title = raw.get("level_up_title", cfg["level_up_title"])
    cfg["level_up_title"] = str(raw_title).strip()[:120] if raw_title is not None else ""

    raw_msg = raw.get("level_up_message", cfg["level_up_message"])
    cfg["level_up_message"] = str(raw_msg).strip()[:500] if raw_msg is not None else ""

    raw_footer = raw.get("level_up_footer", cfg["level_up_footer"])
    cfg["level_up_footer"] = str(raw_footer).strip()[:200] if raw_footer is not None else ""

    cfg["level_up_show_avatar"] = bool(raw.get("level_up_show_avatar", cfg["level_up_show_avatar"]))
    cfg["level_up_show_progress"] = bool(raw.get("level_up_show_progress", cfg["level_up_show_progress"]))
    try:
        cfg["level_up_image_url"] = validate_image_url(raw.get("level_up_image_url", cfg["level_up_image_url"]))
    except ValueError:
        cfg["level_up_image_url"] = ""
    cfg["level_up_ping_user"] = bool(raw.get("level_up_ping_user", cfg["level_up_ping_user"]))

    raw_r_title = raw.get("reward_level_up_title", cfg["reward_level_up_title"])
    cfg["reward_level_up_title"] = str(raw_r_title).strip()[:120] if raw_r_title is not None else ""

    raw_r_msg = raw.get("reward_level_up_message", cfg["reward_level_up_message"])
    cfg["reward_level_up_message"] = str(raw_r_msg).strip()[:500] if raw_r_msg is not None else ""

    raw_r_footer = raw.get("reward_level_up_footer", cfg["reward_level_up_footer"])
    cfg["reward_level_up_footer"] = str(raw_r_footer).strip()[:200] if raw_r_footer is not None else ""

    try:
        cfg["reward_level_up_image_url"] = validate_image_url(
            raw.get("reward_level_up_image_url", cfg["reward_level_up_image_url"])
        )
    except ValueError:
        cfg["reward_level_up_image_url"] = ""

    try:
        cfg["announce_delete_after_seconds"] = max(
            0, min(300, int(raw.get("announce_delete_after_seconds", cfg["announce_delete_after_seconds"])))
        )
    except (TypeError, ValueError):
        pass

    try:
        cfg["card_accent_color"] = validate_hex_color(raw.get("card_accent_color", cfg["card_accent_color"]))
    except ValueError:
        cfg["card_accent_color"] = DEFAULT_ACCENT_COLOR

    cfg["dm_on_reward"] = bool(raw.get("dm_on_reward", cfg["dm_on_reward"]))

    cfg["reset_on_leave"] = bool(raw.get("reset_on_leave", cfg["reset_on_leave"]))

    ignored_ch: List[int] = []
    for item in raw.get("ignored_channel_ids", []) or []:
        if str(item).isdigit():
            val = int(item)
            if val not in ignored_ch:
                ignored_ch.append(val)
    cfg["ignored_channel_ids"] = ignored_ch

    ignored_roles: List[int] = []
    for item in raw.get("ignored_role_ids", []) or []:
        if str(item).isdigit():
            val = int(item)
            if val not in ignored_roles:
                ignored_roles.append(val)
    cfg["ignored_role_ids"] = ignored_roles

    rewards: Dict[str, int] = {}
    raw_rewards = raw.get("role_rewards", {})
    if isinstance(raw_rewards, dict):
        for lvl_key, role_val in raw_rewards.items():
            if str(lvl_key).isdigit() and int(lvl_key) >= 1 and str(role_val).isdigit():
                rewards[str(int(lvl_key))] = int(role_val)
    cfg["role_rewards"] = rewards

    cfg["stack_rewards"] = bool(raw.get("stack_rewards", cfg["stack_rewards"]))

    # Curve & Anti-Spam
    cfg["curve"] = normalize_curve_config(raw.get("curve"))
    cfg["anti_spam"] = normalize_antispam_config(raw.get("anti_spam"))

    # Voice Chat XP
    cfg["voice_enabled"] = bool(raw.get("voice_enabled", cfg["voice_enabled"]))
    try:
        cfg["voice_xp_per_minute"] = max(1, min(500, int(raw.get("voice_xp_per_minute", cfg["voice_xp_per_minute"]))))
    except (TypeError, ValueError):
        pass
    try:
        cfg["voice_min_members"] = max(1, min(50, int(raw.get("voice_min_members", cfg["voice_min_members"]))))
    except (TypeError, ValueError):
        pass
    cfg["voice_ignore_muted"] = bool(raw.get("voice_ignore_muted", cfg["voice_ignore_muted"]))
    cfg["voice_ignore_deafened"] = bool(raw.get("voice_ignore_deafened", cfg["voice_ignore_deafened"]))
    cfg["voice_ignore_afk"] = bool(raw.get("voice_ignore_afk", cfg["voice_ignore_afk"]))
    voice_ign: List[int] = []
    for item in raw.get("voice_ignored_channel_ids", []) or []:
        if str(item).isdigit():
            val = int(item)
            if val not in voice_ign:
                voice_ign.append(val)
    cfg["voice_ignored_channel_ids"] = voice_ign

    # Thread / Forum / Attachment / Long-Message Bonuses
    cfg["allow_threads"] = bool(raw.get("allow_threads", cfg["allow_threads"]))
    cfg["allow_forums"] = bool(raw.get("allow_forums", cfg["allow_forums"]))
    try:
        cfg["attachment_bonus_multiplier"] = round(
            max(1.0, min(3.0, float(raw.get("attachment_bonus_multiplier", cfg["attachment_bonus_multiplier"])))), 2
        )
    except (TypeError, ValueError):
        pass
    try:
        cfg["long_message_threshold"] = max(
            0, min(2000, int(raw.get("long_message_threshold", cfg["long_message_threshold"])))
        )
    except (TypeError, ValueError):
        pass
    try:
        cfg["long_message_bonus_multiplier"] = round(
            max(1.0, min(3.0, float(raw.get("long_message_bonus_multiplier", cfg["long_message_bonus_multiplier"])))),
            2,
        )
    except (TypeError, ValueError):
        pass

    # XP Decay / Inactivity (OFF by default)
    cfg["decay_enabled"] = bool(raw.get("decay_enabled", cfg["decay_enabled"]))
    try:
        cfg["decay_inactive_days"] = max(1, min(365, int(raw.get("decay_inactive_days", cfg["decay_inactive_days"]))))
    except (TypeError, ValueError):
        pass
    dmode = str(raw.get("decay_mode", cfg["decay_mode"])).strip().lower()
    cfg["decay_mode"] = dmode if dmode in DECAY_MODES else "percent"
    try:
        d_amt = float(raw.get("decay_amount", cfg["decay_amount"]))
        if cfg["decay_mode"] == "percent":
            cfg["decay_amount"] = round(max(0.5, min(50.0, d_amt)), 2)
        else:
            cfg["decay_amount"] = round(max(1.0, min(100_000.0, d_amt)), 2)
    except (TypeError, ValueError):
        pass
    try:
        cfg["decay_min_xp"] = max(0, min(10_000_000, int(raw.get("decay_min_xp", cfg["decay_min_xp"]))))
    except (TypeError, ValueError):
        pass

    # Periodic Leaderboards
    cfg["track_weekly"] = bool(raw.get("track_weekly", cfg["track_weekly"]))
    cfg["track_monthly"] = bool(raw.get("track_monthly", cfg["track_monthly"]))

    # Top.gg Voter XP Boost
    cfg["voter_boost_enabled"] = bool(raw.get("voter_boost_enabled", cfg["voter_boost_enabled"]))
    try:
        cfg["voter_boost_percent"] = max(0, min(100, int(raw.get("voter_boost_percent", cfg["voter_boost_percent"]))))
    except (TypeError, ValueError):
        pass
    cfg["advertise_voter_boost"] = bool(raw.get("advertise_voter_boost", cfg["advertise_voter_boost"]))

    return cfg


def validate_role_rewards_map(value: Any) -> Dict[str, int]:
    """Validate a role_rewards mapping `{level_str: role_id}`."""
    if not isinstance(value, dict):
        raise ValueError("role_rewards must be a JSON object mapping level numbers to role IDs.")
    cleaned: Dict[str, int] = {}
    for raw_lvl, raw_role in value.items():
        lvl_str = str(raw_lvl).strip()
        if not lvl_str.isdigit() or int(lvl_str) < 1 or int(lvl_str) > 1000:
            raise ValueError(f"Invalid reward level '{raw_lvl}'; must be an integer between 1 and 1000.")
        role_str = str(raw_role).strip()
        if role_str.startswith("<@&") and role_str.endswith(">"):
            role_str = role_str[3:-1].strip()
        if not role_str.isdigit():
            raise ValueError(f"Invalid role ID '{raw_role}' for level {lvl_str}.")
        cleaned[str(int(lvl_str))] = int(role_str)
    return cleaned


def compute_role_reward_changes(
    level: int,
    role_rewards: Dict[str, int],
    stack_rewards: bool,
    current_role_ids: Iterable[int],
) -> Tuple[List[int], List[int]]:
    """Compute `(roles_to_add, roles_to_remove)` for a member at `level`."""
    current: Set[int] = {int(r) for r in current_role_ids}
    parsed: List[Tuple[int, int]] = []
    for lvl_str, role_id in (role_rewards or {}).items():
        if str(lvl_str).isdigit() and str(role_id).isdigit():
            parsed.append((int(lvl_str), int(role_id)))
    parsed.sort(key=lambda pair: pair[0])

    eligible = [(lvl, rid) for lvl, rid in parsed if lvl <= level]
    all_reward_ids = {rid for _, rid in parsed}

    if not eligible:
        return [], []

    if stack_rewards:
        target_ids = [rid for _, rid in eligible]
        to_add = [rid for rid in dict.fromkeys(target_ids) if rid not in current]
        return to_add, []

    # Replace mode: keep only the highest-level eligible reward role
    highest_role_id = eligible[-1][1]
    to_add = [highest_role_id] if highest_role_id not in current else []
    to_remove = sorted(rid for rid in all_reward_ids if rid != highest_role_id and rid in current)
    return to_add, to_remove


# ---------------------------------------------------------------------------
# SQL-Backed Persistence (PostgreSQL table via db.pool + db.global_data fallback)
# ---------------------------------------------------------------------------

class LevelingStore:
    """SQL-only persistence layer for per-guild user XP, periods, and decay."""

    def __init__(self, db_manager=db):
        self._db = db_manager
        self._schema_ready = False
        self._last_pruned_week: Optional[str] = None
        self._last_pruned_month: Optional[str] = None

    def _has_pool(self) -> bool:
        return bool(getattr(self._db, "enabled", False) and getattr(self._db, "pool", None) is not None)

    async def ensure_schema(self) -> None:
        if self._schema_ready or not self._has_pool():
            return
        async with self._db.pool.acquire() as conn:
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pebbles_leveling_users (
                    guild_id BIGINT NOT NULL,
                    user_id BIGINT NOT NULL,
                    xp BIGINT NOT NULL DEFAULT 0,
                    messages BIGINT NOT NULL DEFAULT 0,
                    updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    last_active_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    last_decay_at TIMESTAMP WITH TIME ZONE DEFAULT NULL,
                    PRIMARY KEY (guild_id, user_id)
                );
                ALTER TABLE pebbles_leveling_users
                    ADD COLUMN IF NOT EXISTS last_active_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP;
                ALTER TABLE pebbles_leveling_users
                    ADD COLUMN IF NOT EXISTS last_decay_at TIMESTAMP WITH TIME ZONE DEFAULT NULL;
                CREATE INDEX IF NOT EXISTS idx_pebbles_leveling_guild_xp
                    ON pebbles_leveling_users (guild_id, xp DESC, user_id ASC);

                CREATE TABLE IF NOT EXISTS pebbles_leveling_periods (
                    guild_id BIGINT NOT NULL,
                    user_id BIGINT NOT NULL,
                    period_type VARCHAR(16) NOT NULL,
                    period_key VARCHAR(16) NOT NULL,
                    xp BIGINT NOT NULL DEFAULT 0,
                    messages BIGINT NOT NULL DEFAULT 0,
                    updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (guild_id, user_id, period_type, period_key)
                );
                CREATE INDEX IF NOT EXISTS idx_pebbles_leveling_periods_rank
                    ON pebbles_leveling_periods (guild_id, period_type, period_key, xp DESC, user_id ASC);
                """
            )
        self._schema_ready = True

    @staticmethod
    def _fallback_key(guild_id: int) -> str:
        return f"leveling_guild_{int(guild_id)}"

    @staticmethod
    def _fallback_periods_key(guild_id: int) -> str:
        return f"leveling_periods_{int(guild_id)}"

    async def _load_fallback_guild(self, guild_id: int) -> Dict[str, Dict[str, Any]]:
        raw = await self._db.get_global_data(self._fallback_key(guild_id))
        return dict(raw) if isinstance(raw, dict) else {}

    async def _save_fallback_guild(self, guild_id: int, data: Dict[str, Dict[str, Any]]) -> None:
        await self._db.save_global_data(self._fallback_key(guild_id), data)

    async def _load_fallback_periods(self, guild_id: int) -> Dict[str, Dict[str, Dict[str, int]]]:
        raw = await self._db.get_global_data(self._fallback_periods_key(guild_id))
        return dict(raw) if isinstance(raw, dict) else {}

    async def _save_fallback_periods(self, guild_id: int, data: Dict[str, Dict[str, Dict[str, int]]]) -> None:
        await self._db.save_global_data(self._fallback_periods_key(guild_id), data)

    async def prune_expired_periods(
        self,
        *,
        guild_id: Optional[int] = None,
        now: Optional[datetime.datetime] = None,
    ) -> int:
        """Delete all expired weekly/monthly period rows so old data never wastes storage."""
        wk = current_week_key(now)
        mo = current_month_key(now)
        if self._has_pool():
            await self.ensure_schema()
            async with self._db.pool.acquire() as conn:
                if guild_id is not None:
                    res = await conn.execute(
                        """
                        DELETE FROM pebbles_leveling_periods
                        WHERE guild_id = $1 AND (
                            (period_type = 'weekly' AND period_key <> $2)
                            OR (period_type = 'monthly' AND period_key <> $3)
                        )
                        """,
                        int(guild_id),
                        wk,
                        mo,
                    )
                else:
                    res = await conn.execute(
                        """
                        DELETE FROM pebbles_leveling_periods
                        WHERE (period_type = 'weekly' AND period_key <> $1)
                           OR (period_type = 'monthly' AND period_key <> $2)
                        """,
                        wk,
                        mo,
                    )
            self._last_pruned_week = wk
            self._last_pruned_month = mo
            try:
                return int(str(res).split()[-1])
            except Exception:
                return 0

        if guild_id is None:
            return 0
        pdata = await self._load_fallback_periods(guild_id)
        removed = 0
        for ptype, cur_key in (("weekly", wk), ("monthly", mo)):
            bucket = pdata.get(ptype)
            if isinstance(bucket, dict):
                stale_keys = [k for k in list(bucket.keys()) if k != cur_key]
                for sk in stale_keys:
                    removed += len(bucket[sk]) if isinstance(bucket[sk], dict) else 1
                    del bucket[sk]
        if removed:
            await self._save_fallback_periods(guild_id, pdata)
        self._last_pruned_week = wk
        self._last_pruned_month = mo
        return removed

    async def _maybe_prune_on_rollover(
        self,
        guild_id: int,
        now: Optional[datetime.datetime] = None,
    ) -> None:
        wk = current_week_key(now)
        mo = current_month_key(now)
        if self._last_pruned_week != wk or self._last_pruned_month != mo:
            await self.prune_expired_periods(guild_id=guild_id, now=now)

    async def get_user_stats(
        self,
        guild_id: int,
        user_id: int,
        *,
        period: str = "all",
        now: Optional[datetime.datetime] = None,
    ) -> Dict[str, int]:
        gid, uid = int(guild_id), int(user_id)
        if period in ("weekly", "monthly"):
            pkey = current_week_key(now) if period == "weekly" else current_month_key(now)
            if self._has_pool():
                await self.ensure_schema()
                async with self._db.pool.acquire() as conn:
                    row = await conn.fetchrow(
                        """
                        SELECT xp, messages FROM pebbles_leveling_periods
                        WHERE guild_id = $1 AND user_id = $2 AND period_type = $3 AND period_key = $4
                        """,
                        gid,
                        uid,
                        period,
                        pkey,
                    )
                if not row:
                    return {"xp": 0, "messages": 0}
                return {"xp": int(row["xp"]), "messages": int(row["messages"])}

            pdata = await self._load_fallback_periods(gid)
            entry = pdata.get(period, {}).get(pkey, {}).get(str(uid), {})
            return {"xp": int(entry.get("xp", 0)), "messages": int(entry.get("messages", 0))}

        if self._has_pool():
            await self.ensure_schema()
            async with self._db.pool.acquire() as conn:
                row = await conn.fetchrow(
                    "SELECT xp, messages FROM pebbles_leveling_users WHERE guild_id = $1 AND user_id = $2",
                    gid,
                    uid,
                )
            if not row:
                return {"xp": 0, "messages": 0}
            return {"xp": int(row["xp"]), "messages": int(row["messages"])}

        guild_data = await self._load_fallback_guild(gid)
        entry = guild_data.get(str(uid), {})
        return {"xp": int(entry.get("xp", 0)), "messages": int(entry.get("messages", 0))}

    async def add_xp(
        self,
        guild_id: int,
        user_id: int,
        delta_xp: int,
        *,
        increment_messages: bool = True,
        track_weekly: bool = True,
        track_monthly: bool = True,
        track_periods: bool = True,
        now: Optional[datetime.datetime] = None,
    ) -> Dict[str, int]:
        gid, uid = int(guild_id), int(user_id)
        msg_inc = 1 if increment_messages else 0
        delta = int(delta_xp)
        now_dt = now or datetime.datetime.now(datetime.timezone.utc)

        if self._has_pool():
            await self.ensure_schema()
            async with self._db.pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    INSERT INTO pebbles_leveling_users (guild_id, user_id, xp, messages, updated_at, last_active_at)
                    VALUES ($1, $2, GREATEST(0, $3), $4, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                    ON CONFLICT (guild_id, user_id) DO UPDATE SET
                        xp = GREATEST(0, pebbles_leveling_users.xp + $3),
                        messages = pebbles_leveling_users.messages + $4,
                        updated_at = CURRENT_TIMESTAMP,
                        last_active_at = CASE WHEN $3 > 0 THEN CURRENT_TIMESTAMP ELSE pebbles_leveling_users.last_active_at END
                    RETURNING xp, messages
                    """,
                    gid,
                    uid,
                    delta,
                    msg_inc,
                )
                if track_periods and delta > 0:
                    if track_weekly:
                        wk = current_week_key(now_dt)
                        await conn.execute(
                            """
                            INSERT INTO pebbles_leveling_periods (guild_id, user_id, period_type, period_key, xp, messages, updated_at)
                            VALUES ($1, $2, 'weekly', $3, $4, $5, CURRENT_TIMESTAMP)
                            ON CONFLICT (guild_id, user_id, period_type, period_key) DO UPDATE SET
                                xp = pebbles_leveling_periods.xp + $4,
                                messages = pebbles_leveling_periods.messages + $5,
                                updated_at = CURRENT_TIMESTAMP
                            """,
                            gid,
                            uid,
                            wk,
                            delta,
                            msg_inc,
                        )
                    if track_monthly:
                        mo = current_month_key(now_dt)
                        await conn.execute(
                            """
                            INSERT INTO pebbles_leveling_periods (guild_id, user_id, period_type, period_key, xp, messages, updated_at)
                            VALUES ($1, $2, 'monthly', $3, $4, $5, CURRENT_TIMESTAMP)
                            ON CONFLICT (guild_id, user_id, period_type, period_key) DO UPDATE SET
                                xp = pebbles_leveling_periods.xp + $4,
                                messages = pebbles_leveling_periods.messages + $5,
                                updated_at = CURRENT_TIMESTAMP
                            """,
                            gid,
                            uid,
                            mo,
                            delta,
                            msg_inc,
                        )
            if track_periods and delta > 0:
                await self._maybe_prune_on_rollover(gid, now=now_dt)
            return {"xp": int(row["xp"]), "messages": int(row["messages"])}

        guild_data = await self._load_fallback_guild(gid)
        cur = guild_data.get(str(uid), {"xp": 0, "messages": 0})
        new_entry = {
            "xp": max(0, int(cur.get("xp", 0)) + delta),
            "messages": int(cur.get("messages", 0)) + msg_inc,
            "last_active_ts": now_dt.timestamp() if delta > 0 else float(cur.get("last_active_ts", now_dt.timestamp())),
            "last_decay_ts": cur.get("last_decay_ts"),
        }
        guild_data[str(uid)] = new_entry
        await self._save_fallback_guild(gid, guild_data)

        if track_periods and delta > 0 and (track_weekly or track_monthly):
            pdata = await self._load_fallback_periods(gid)
            if track_weekly:
                wk = current_week_key(now_dt)
                # Keep only current week bucket (auto-delete old weeks)
                cur_wk = pdata.get("weekly", {}).get(wk, {})
                prev_u = cur_wk.get(str(uid), {"xp": 0, "messages": 0})
                cur_wk[str(uid)] = {
                    "xp": int(prev_u.get("xp", 0)) + delta,
                    "messages": int(prev_u.get("messages", 0)) + msg_inc,
                }
                pdata["weekly"] = {wk: cur_wk}
            if track_monthly:
                mo = current_month_key(now_dt)
                # Keep only current month bucket (auto-delete old months)
                cur_mo = pdata.get("monthly", {}).get(mo, {})
                prev_u = cur_mo.get(str(uid), {"xp": 0, "messages": 0})
                cur_mo[str(uid)] = {
                    "xp": int(prev_u.get("xp", 0)) + delta,
                    "messages": int(prev_u.get("messages", 0)) + msg_inc,
                }
                pdata["monthly"] = {mo: cur_mo}
            await self._save_fallback_periods(gid, pdata)

        return {"xp": new_entry["xp"], "messages": new_entry["messages"]}

    async def set_xp(self, guild_id: int, user_id: int, xp: int) -> Dict[str, int]:
        gid, uid, clamped = int(guild_id), int(user_id), max(0, int(xp))
        if self._has_pool():
            await self.ensure_schema()
            async with self._db.pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    INSERT INTO pebbles_leveling_users (guild_id, user_id, xp, messages, updated_at, last_active_at)
                    VALUES ($1, $2, $3, 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                    ON CONFLICT (guild_id, user_id) DO UPDATE SET
                        xp = $3,
                        updated_at = CURRENT_TIMESTAMP
                    RETURNING xp, messages
                    """,
                    gid,
                    uid,
                    clamped,
                )
            return {"xp": int(row["xp"]), "messages": int(row["messages"])}

        guild_data = await self._load_fallback_guild(gid)
        cur = guild_data.get(str(uid), {"xp": 0, "messages": 0})
        new_entry = {
            "xp": clamped,
            "messages": int(cur.get("messages", 0)),
            "last_active_ts": cur.get("last_active_ts", time.time()),
            "last_decay_ts": cur.get("last_decay_ts"),
        }
        guild_data[str(uid)] = new_entry
        await self._save_fallback_guild(gid, guild_data)
        return {"xp": new_entry["xp"], "messages": new_entry["messages"]}

    async def reset_user(self, guild_id: int, user_id: int) -> None:
        gid, uid = int(guild_id), int(user_id)
        if self._has_pool():
            await self.ensure_schema()
            async with self._db.pool.acquire() as conn:
                await conn.execute(
                    "DELETE FROM pebbles_leveling_users WHERE guild_id = $1 AND user_id = $2",
                    gid,
                    uid,
                )
                await conn.execute(
                    "DELETE FROM pebbles_leveling_periods WHERE guild_id = $1 AND user_id = $2",
                    gid,
                    uid,
                )
            return

        guild_data = await self._load_fallback_guild(gid)
        if str(uid) in guild_data:
            del guild_data[str(uid)]
            await self._save_fallback_guild(gid, guild_data)
        pdata = await self._load_fallback_periods(gid)
        changed = False
        for ptype in ("weekly", "monthly"):
            for bucket in (pdata.get(ptype) or {}).values():
                if isinstance(bucket, dict) and str(uid) in bucket:
                    del bucket[str(uid)]
                    changed = True
        if changed:
            await self._save_fallback_periods(gid, pdata)

    async def bulk_modify_xp(
        self,
        guild_id: int,
        *,
        multiplier: float = 1.0,
        offset: int = 0,
    ) -> int:
        """Scale and/or offset XP for every tracked member in a guild.

        Formula per user: `new_xp = clamp(round(old_xp * multiplier + offset), 0, 100_000_000)`.
        Returns the number of affected users.
        """
        gid = int(guild_id)
        mult = max(0.0, min(1000.0, float(multiplier)))
        off = int(offset)

        if self._has_pool():
            await self.ensure_schema()
            async with self._db.pool.acquire() as conn:
                rows = await conn.fetch(
                    """
                    UPDATE pebbles_leveling_users
                    SET xp = LEAST(100000000, GREATEST(0, ROUND(xp * $2 + $3)::BIGINT)),
                        updated_at = CURRENT_TIMESTAMP
                    WHERE guild_id = $1 AND (xp > 0 OR $3 > 0)
                    RETURNING user_id
                    """,
                    gid,
                    mult,
                    off,
                )
            return len(rows)

        guild_data = await self._load_fallback_guild(gid)
        affected = 0
        for uid, entry in list(guild_data.items()):
            if not str(uid).isdigit() or not isinstance(entry, dict):
                continue
            old_xp = int(entry.get("xp", 0))
            if old_xp <= 0 and off <= 0:
                continue
            new_xp = max(0, min(100_000_000, int(round(old_xp * mult + off))))
            entry["xp"] = new_xp
            affected += 1
        if affected > 0:
            await self._save_fallback_guild(gid, guild_data)
        return affected

    async def get_leaderboard(
        self,
        guild_id: int,
        limit: int = LEADERBOARD_PAGE_SIZE,
        offset: int = 0,
        *,
        period: str = "all",
        now: Optional[datetime.datetime] = None,
    ) -> Tuple[List[Dict[str, int]], int]:
        gid = int(guild_id)
        if period in ("weekly", "monthly"):
            pkey = current_week_key(now) if period == "weekly" else current_month_key(now)
            if self._has_pool():
                await self.ensure_schema()
                async with self._db.pool.acquire() as conn:
                    total = await conn.fetchval(
                        """
                        SELECT COUNT(*) FROM pebbles_leveling_periods
                        WHERE guild_id = $1 AND period_type = $2 AND period_key = $3 AND xp > 0
                        """,
                        gid,
                        period,
                        pkey,
                    )
                    rows = await conn.fetch(
                        """
                        SELECT user_id, xp, messages
                        FROM pebbles_leveling_periods
                        WHERE guild_id = $1 AND period_type = $2 AND period_key = $3 AND xp > 0
                        ORDER BY xp DESC, user_id ASC
                        LIMIT $4 OFFSET $5
                        """,
                        gid,
                        period,
                        pkey,
                        int(limit),
                        int(offset),
                    )
                entries = [
                    {"user_id": int(r["user_id"]), "xp": int(r["xp"]), "messages": int(r["messages"])}
                    for r in rows
                ]
                return entries, int(total or 0)

            pdata = await self._load_fallback_periods(gid)
            bucket = pdata.get(period, {}).get(pkey, {})
            all_rows = [
                {"user_id": int(uid), "xp": int(v.get("xp", 0)), "messages": int(v.get("messages", 0))}
                for uid, v in bucket.items()
                if str(uid).isdigit() and int(v.get("xp", 0)) > 0
            ]
            all_rows.sort(key=lambda r: (-r["xp"], r["user_id"]))
            return all_rows[offset : offset + limit], len(all_rows)

        if self._has_pool():
            await self.ensure_schema()
            async with self._db.pool.acquire() as conn:
                total = await conn.fetchval(
                    "SELECT COUNT(*) FROM pebbles_leveling_users WHERE guild_id = $1 AND xp > 0",
                    gid,
                )
                rows = await conn.fetch(
                    """
                    SELECT user_id, xp, messages
                    FROM pebbles_leveling_users
                    WHERE guild_id = $1 AND xp > 0
                    ORDER BY xp DESC, user_id ASC
                    LIMIT $2 OFFSET $3
                    """,
                    gid,
                    int(limit),
                    int(offset),
                )
            entries = [
                {"user_id": int(r["user_id"]), "xp": int(r["xp"]), "messages": int(r["messages"])}
                for r in rows
            ]
            return entries, int(total or 0)

        guild_data = await self._load_fallback_guild(gid)
        all_rows = [
            {"user_id": int(uid), "xp": int(v.get("xp", 0)), "messages": int(v.get("messages", 0))}
            for uid, v in guild_data.items()
            if str(uid).isdigit() and int(v.get("xp", 0)) > 0
        ]
        all_rows.sort(key=lambda r: (-r["xp"], r["user_id"]))
        return all_rows[offset : offset + limit], len(all_rows)

    async def get_user_rank(
        self,
        guild_id: int,
        user_id: int,
        *,
        period: str = "all",
        now: Optional[datetime.datetime] = None,
    ) -> Optional[int]:
        gid, uid = int(guild_id), int(user_id)
        if period in ("weekly", "monthly"):
            pkey = current_week_key(now) if period == "weekly" else current_month_key(now)
            if self._has_pool():
                await self.ensure_schema()
                async with self._db.pool.acquire() as conn:
                    user_xp = await conn.fetchval(
                        """
                        SELECT xp FROM pebbles_leveling_periods
                        WHERE guild_id = $1 AND user_id = $2 AND period_type = $3 AND period_key = $4
                        """,
                        gid,
                        uid,
                        period,
                        pkey,
                    )
                    if user_xp is None or int(user_xp) <= 0:
                        return None
                    higher = await conn.fetchval(
                        """
                        SELECT COUNT(*)
                        FROM pebbles_leveling_periods
                        WHERE guild_id = $1 AND period_type = $2 AND period_key = $3
                          AND (xp > $4 OR (xp = $4 AND user_id < $5))
                        """,
                        gid,
                        period,
                        pkey,
                        int(user_xp),
                        uid,
                    )
                return int(higher or 0) + 1

            pdata = await self._load_fallback_periods(gid)
            bucket = pdata.get(period, {}).get(pkey, {})
            all_rows = [
                (int(u), int(v.get("xp", 0)))
                for u, v in bucket.items()
                if str(u).isdigit() and int(v.get("xp", 0)) > 0
            ]
            all_rows.sort(key=lambda pair: (-pair[1], pair[0]))
            for idx, (u, _) in enumerate(all_rows, start=1):
                if u == uid:
                    return idx
            return None

        if self._has_pool():
            await self.ensure_schema()
            async with self._db.pool.acquire() as conn:
                user_xp = await conn.fetchval(
                    "SELECT xp FROM pebbles_leveling_users WHERE guild_id = $1 AND user_id = $2",
                    gid,
                    uid,
                )
                if user_xp is None or int(user_xp) <= 0:
                    return None
                higher = await conn.fetchval(
                    """
                    SELECT COUNT(*)
                    FROM pebbles_leveling_users
                    WHERE guild_id = $1 AND (xp > $2 OR (xp = $2 AND user_id < $3))
                    """,
                    gid,
                    int(user_xp),
                    uid,
                )
            return int(higher or 0) + 1

        guild_data = await self._load_fallback_guild(gid)
        all_rows = [
            (int(u), int(v.get("xp", 0)))
            for u, v in guild_data.items()
            if str(u).isdigit() and int(v.get("xp", 0)) > 0
        ]
        all_rows.sort(key=lambda pair: (-pair[1], pair[0]))
        for idx, (u, _) in enumerate(all_rows, start=1):
            if u == uid:
                return idx
        return None

    async def apply_inactivity_decay(
        self,
        guild_id: int,
        *,
        inactive_days: int = 14,
        mode: str = "percent",
        amount: float = 5.0,
        min_xp: int = 0,
        now: Optional[datetime.datetime] = None,
    ) -> int:
        """Apply one daily decay step to users inactive for >= `inactive_days`.

        Returns the number of users decayed.
        """
        gid = int(guild_id)
        now_dt = now or datetime.datetime.now(datetime.timezone.utc)
        cutoff = now_dt - datetime.timedelta(days=max(1, int(inactive_days)))
        decay_cooldown = now_dt - datetime.timedelta(hours=23)
        floor_xp = max(0, int(min_xp))

        if self._has_pool():
            await self.ensure_schema()
            async with self._db.pool.acquire() as conn:
                if mode == "flat":
                    flat_drop = max(1, int(round(float(amount))))
                    res = await conn.execute(
                        """
                        UPDATE pebbles_leveling_users
                        SET xp = GREATEST($2, xp - $3),
                            last_decay_at = $4,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE guild_id = $1
                          AND xp > $2
                          AND COALESCE(last_active_at, updated_at) <= $5
                          AND (last_decay_at IS NULL OR last_decay_at <= $6)
                        """,
                        gid,
                        floor_xp,
                        flat_drop,
                        now_dt,
                        cutoff,
                        decay_cooldown,
                    )
                else:
                    pct = max(0.005, min(0.50, float(amount) / 100.0))
                    res = await conn.execute(
                        """
                        UPDATE pebbles_leveling_users
                        SET xp = GREATEST($2, FLOOR(xp * (1.0 - $3))::BIGINT),
                            last_decay_at = $4,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE guild_id = $1
                          AND xp > $2
                          AND COALESCE(last_active_at, updated_at) <= $5
                          AND (last_decay_at IS NULL OR last_decay_at <= $6)
                        """,
                        gid,
                        floor_xp,
                        pct,
                        now_dt,
                        cutoff,
                        decay_cooldown,
                    )
            try:
                return int(str(res).split()[-1])
            except Exception:
                return 0

        guild_data = await self._load_fallback_guild(gid)
        decayed = 0
        cutoff_ts = cutoff.timestamp()
        cooldown_ts = decay_cooldown.timestamp()
        now_ts = now_dt.timestamp()
        for uid, entry in guild_data.items():
            cur_xp = int(entry.get("xp", 0))
            if cur_xp <= floor_xp:
                continue
            last_active = float(entry.get("last_active_ts", now_ts))
            last_decay = entry.get("last_decay_ts")
            if last_active > cutoff_ts:
                continue
            if last_decay is not None and float(last_decay) > cooldown_ts:
                continue
            if mode == "flat":
                new_xp = max(floor_xp, cur_xp - max(1, int(round(float(amount)))))
            else:
                pct = max(0.005, min(0.50, float(amount) / 100.0))
                new_xp = max(floor_xp, int(cur_xp * (1.0 - pct)))
            entry["xp"] = new_xp
            entry["last_decay_ts"] = now_ts
            decayed += 1
        if decayed:
            await self._save_fallback_guild(gid, guild_data)
        return decayed


leveling_store = LevelingStore()


# ---------------------------------------------------------------------------
# Guild Config & Optional Modlog Helpers
# ---------------------------------------------------------------------------

async def get_leveling_config(server_settings, guild_id: int) -> Dict[str, Any]:
    settings = await server_settings.get_settings(guild_id)
    return normalize_leveling_config(settings.get("leveling"))


async def save_leveling_config(server_settings, guild_id: int, config: Dict[str, Any]) -> Dict[str, Any]:
    settings = await server_settings.get_settings(guild_id)
    normalized = normalize_leveling_config(config)
    settings["leveling"] = normalized
    await server_settings.update_settings(guild_id, settings)
    return normalized


async def _emit_modlog(
    bot: commands.Bot,
    guild_id: int,
    event_type: str,
    content_text: str,
    action_by: Optional[discord.abc.User] = None,
) -> None:
    """Safely emit an admin leveling action to moderation_logs if available."""
    try:
        from moderation_logs.handlers.base import send_log_message
    except ImportError:
        return
    try:
        await send_log_message(
            bot,
            guild_id,
            event_type,
            content_text,
            action_by=action_by,
        )
    except (discord.HTTPException, OSError, ValueError):
        return


async def apply_role_rewards_for_member(
    member: discord.Member,
    level: int,
    config: Dict[str, Any],
) -> List[discord.Role]:
    """Safely add/remove role rewards for `member` respecting role hierarchy.

    Returns the list of roles that were newly added.
    """
    guild = member.guild
    me = guild.me
    if not me or not me.guild_permissions.manage_roles:
        return []

    current_ids = {r.id for r in member.roles}
    to_add_ids, to_remove_ids = compute_role_reward_changes(
        level,
        config.get("role_rewards", {}),
        bool(config.get("stack_rewards", True)),
        current_ids,
    )

    roles_to_add = [
        role
        for rid in to_add_ids
        if (role := guild.get_role(rid)) is not None and not role.managed and role < me.top_role
    ]
    roles_to_remove = [
        role
        for rid in to_remove_ids
        if (role := guild.get_role(rid)) is not None and not role.managed and role < me.top_role
    ]

    added: List[discord.Role] = []
    if roles_to_add:
        try:
            await member.add_roles(*roles_to_add, reason=f"Leveling reward (Level {level})")
            added = list(roles_to_add)
        except (discord.Forbidden, discord.HTTPException):
            pass

    if roles_to_remove:
        try:
            await member.remove_roles(*roles_to_remove, reason=f"Leveling reward replace (Level {level})")
        except (discord.Forbidden, discord.HTTPException):
            pass

    return added


# ---------------------------------------------------------------------------
# Components V2 Views (Rank Card, Leaderboard, Level-Up, Dashboard)
# ---------------------------------------------------------------------------

class RankCardView(ui.LayoutView):
    """Components V2 rank card for /rank."""

    def __init__(
        self,
        member: discord.Member,
        level: int,
        current_xp: int,
        needed_xp: int,
        total_xp: int,
        rank: int,
        messages: int,
        lang: str,
        accent_color: Optional[discord.Color] = None,
        *,
        voter_boost_active: bool = False,
        voter_boost_percent: int = 10,
        vote_hint_text: Optional[str] = None,
        weekly_xp: Optional[int] = None,
        monthly_xp: Optional[int] = None,
    ):
        super().__init__(timeout=None)
        title = get_string("leveling.rank.title", lang, user=member.display_name)
        progress = build_progress_bar(current_xp, needed_xp)
        body = get_string(
            "leveling.rank.body",
            lang,
            level=level,
            rank=rank,
            total_xp=f"{total_xp:,}",
            current=f"{current_xp:,}",
            needed=f"{needed_xp:,}",
            progress=progress,
            messages=f"{messages:,}",
        )
        extra_lines: List[str] = []
        if weekly_xp is not None or monthly_xp is not None:
            parts: List[str] = []
            if weekly_xp is not None:
                parts.append(get_string("leveling.rank.weekly_stat", lang, xp=f"{weekly_xp:,}"))
            if monthly_xp is not None:
                parts.append(get_string("leveling.rank.monthly_stat", lang, xp=f"{monthly_xp:,}"))
            extra_lines.append(" • ".join(parts))
        if voter_boost_active and voter_boost_percent > 0:
            extra_lines.append(
                get_string("leveling.vote.active_badge", lang, percent=voter_boost_percent)
            )
        if extra_lines:
            body = f"{body}\n" + "\n".join(extra_lines)

        avatar_url = member.display_avatar.url if getattr(member, "display_avatar", None) else None
        children: List[ui.Item] = [
            ui.TextDisplay(content=f"## {EMOJI_LEVELS} {title}"),
            ui.Separator(visible=True),
        ]
        if avatar_url:
            children.append(
                ui.Section(
                    ui.TextDisplay(content=body),
                    accessory=ui.Thumbnail(avatar_url),
                )
            )
        else:
            children.append(ui.TextDisplay(content=body))

        if vote_hint_text:
            children.append(ui.Separator(visible=True))
            children.append(ui.TextDisplay(content=f"-# {vote_hint_text}"))

        self.add_item(ui.Container(*children, accent_colour=accent_color or discord.Color.blurple()))


class LevelUpView(ui.LayoutView):
    """Customizable Components V2 container for level-up announcements (no success checkmark)."""

    def __init__(
        self,
        title: str,
        message: str,
        accent_color: Optional[discord.Color] = None,
        *,
        avatar_url: Optional[str] = None,
        image_url: Optional[str] = None,
        footer: Optional[str] = None,
    ):
        super().__init__(timeout=None)
        children: List[ui.Item] = [
            ui.TextDisplay(content=f"## {title}"),
            ui.Separator(visible=True),
        ]
        if avatar_url and hasattr(ui, "Section") and hasattr(ui, "Thumbnail"):
            children.append(
                ui.Section(
                    ui.TextDisplay(content=message),
                    accessory=ui.Thumbnail(avatar_url),
                )
            )
        else:
            children.append(ui.TextDisplay(content=message))

        if image_url and hasattr(ui, "MediaGallery") and hasattr(discord, "MediaGalleryItem"):
            children.append(ui.MediaGallery(discord.MediaGalleryItem(media=image_url)))

        if footer:
            footer_lines = [f"-# {line}" for line in str(footer).splitlines() if line.strip()]
            if footer_lines:
                children.append(ui.Separator(visible=True))
                children.append(ui.TextDisplay(content="\n".join(footer_lines)))

        self.add_item(
            ui.Container(
                *children,
                accent_colour=accent_color or discord.Color.blurple(),
            )
        )


def build_level_up_allowed_mentions(config: Optional[Dict[str, Any]]) -> discord.AllowedMentions:
    """Return AllowedMentions for a level-up announcement based on `level_up_ping_user`."""
    cfg = config or {}
    if cfg.get("level_up_ping_user", True):
        return discord.AllowedMentions(users=True, roles=False, everyone=False)
    return discord.AllowedMentions.none()


def build_level_up_card(
    *,
    member: Any,
    guild: Any,
    new_level: int,
    config: Dict[str, Any],
    lang: str,
    xp_gained: int = 0,
    total_xp: int = 0,
    previous_level: Optional[int] = None,
    previous_xp: Optional[int] = None,
    rewards_text: str = "",
    new_reward_text: str = "",
    channel: Optional[Any] = None,
    vote_footer: Optional[str] = None,
) -> LevelUpView:
    """Build a customizable LevelUpView from a guild's leveling config.

    When `new_reward_text` is non-empty (one or more role rewards were unlocked),
    uses the separate `reward_level_up_*` card fields (with `{new_reward}` enabled)
    and falls back to the regular `level_up_*` fields for any reward field left blank.
    """
    cfg = config or {}
    user_mention = getattr(member, "mention", str(member))
    username = getattr(member, "display_name", None) or getattr(member, "name", None) or str(member)
    server_name = getattr(guild, "name", "") or ""
    channel_mention = getattr(channel, "mention", "") if channel is not None else ""

    curve_cfg = cfg.get("curve")
    _, xp_in_level, xp_needed = level_from_xp(max(0, int(total_xp)), curve_cfg)
    xp_to_next = max(0, int(xp_needed) - int(xp_in_level))
    next_level = int(new_level) + 1
    next_reward = format_next_reward(new_level, cfg.get("role_rewards"), lang)

    base_render_kwargs: Dict[str, Any] = {
        "user": user_mention,
        "username": username,
        "level": new_level,
        "previous_level": previous_level,
        "next_level": next_level,
        "xp": xp_gained,
        "previous_xp": previous_xp,
        "total_xp": total_xp,
        "xp_to_next": xp_to_next,
        "next_reward": next_reward,
        "channel": channel_mention,
        "rewards": rewards_text,
        "server": server_name,
    }

    has_reward = bool((new_reward_text or "").strip())
    reward_render_kwargs = {**base_render_kwargs, "new_reward": new_reward_text.strip()} if has_reward else base_render_kwargs

    # Title: reward_level_up_title (when reward earned) -> level_up_title -> default
    reward_title_tpl = (cfg.get("reward_level_up_title") or "").strip() if has_reward else ""
    base_title_tpl = (cfg.get("level_up_title") or "").strip()
    if reward_title_tpl:
        title = render_level_up_message(reward_title_tpl, **reward_render_kwargs) or get_string(
            "leveling.level_up.title", lang
        )
    elif base_title_tpl:
        title = render_level_up_message(base_title_tpl, **base_render_kwargs) or get_string(
            "leveling.level_up.title", lang
        )
    else:
        title = f"{EMOJI_LEVELS} {get_string('leveling.level_up.title', lang)}"

    # Body: reward_level_up_message (when reward earned) -> level_up_message -> default (+ rewards line)
    reward_msg_tpl = (cfg.get("reward_level_up_message") or "").strip() if has_reward else ""
    base_msg_tpl = (cfg.get("level_up_message") or "").strip()
    if reward_msg_tpl:
        body = render_level_up_message(reward_msg_tpl, **reward_render_kwargs)
        if not body:
            body = get_string("leveling.level_up.message", lang, user=user_mention, level=new_level)
    elif base_msg_tpl:
        body = render_level_up_message(base_msg_tpl, **base_render_kwargs)
        if not body:
            body = get_string("leveling.level_up.message", lang, user=user_mention, level=new_level)
    else:
        body = get_string("leveling.level_up.message", lang, user=user_mention, level=new_level)
        if rewards_text:
            body = f"{body}\n{rewards_text}"

    if cfg.get("level_up_show_progress", False):
        bar = build_progress_bar(xp_in_level, xp_needed)
        progress_line = get_string(
            "leveling.level_up.progress_line",
            lang,
            bar=bar,
            xp_in_level=f"{xp_in_level:,}",
            xp_needed=f"{xp_needed:,}",
            total_xp=f"{int(total_xp):,}",
        )
        body = f"{body}\n\n{progress_line}"

    # Footer: reward_level_up_footer (when reward earned) -> level_up_footer -> + optional vote_footer
    footer_parts: List[str] = []
    reward_footer_tpl = (cfg.get("reward_level_up_footer") or "").strip() if has_reward else ""
    base_footer_tpl = (cfg.get("level_up_footer") or "").strip()
    if reward_footer_tpl:
        rendered_footer = render_level_up_message(reward_footer_tpl, **reward_render_kwargs)
        if rendered_footer:
            footer_parts.append(rendered_footer)
    elif base_footer_tpl:
        rendered_footer = render_level_up_message(base_footer_tpl, **base_render_kwargs)
        if rendered_footer:
            footer_parts.append(rendered_footer)
    if vote_footer:
        footer_parts.append(vote_footer)
    combined_footer = "\n".join(footer_parts) if footer_parts else None

    avatar_url: Optional[str] = None
    if cfg.get("level_up_show_avatar", True):
        display_avatar = getattr(member, "display_avatar", None)
        avatar_url = getattr(display_avatar, "url", None) if display_avatar is not None else None

    reward_img = (cfg.get("reward_level_up_image_url") or "").strip() if has_reward else ""
    image_url = reward_img or (cfg.get("level_up_image_url") or "").strip() or None
    accent = parse_hex_color(cfg.get("card_accent_color"))

    return LevelUpView(
        title=title,
        message=body,
        accent_color=accent,
        avatar_url=avatar_url,
        image_url=image_url,
        footer=combined_footer,
    )


class LeaderboardView(ui.LayoutView):
    """Paginated Components V2 leaderboard for /leaderboard (All-Time, Weekly, Monthly)."""

    def __init__(
        self,
        guild: discord.Guild,
        viewer: discord.abc.User,
        store: LevelingStore,
        lang: str,
        page: int = 0,
        accent_color: Optional[discord.Color] = None,
        *,
        period: str = "all",
        curve_config: Optional[Dict[str, Any]] = None,
        track_weekly: bool = True,
        track_monthly: bool = True,
    ):
        super().__init__(timeout=180)
        self.guild = guild
        self.viewer = viewer
        self.store = store
        self.lang = lang
        self.page = max(0, page)
        self.total_pages = 1
        self.accent_color = accent_color or discord.Color.blurple()
        self.period = period if period in LEADERBOARD_PERIODS else "all"
        self.curve_config = curve_config
        self.track_weekly = bool(track_weekly)
        self.track_monthly = bool(track_monthly)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.viewer.id:
            await interaction.response.send_message(
                view=template.error(
                    get_string("leveling.error.no_perm_title", self.lang),
                    get_string("leveling.error.not_your_menu", self.lang),
                ),
                ephemeral=True,
            )
            return False
        return True

    def _period_title(self) -> str:
        if self.period == "weekly":
            return get_string("leveling.leaderboard.title_weekly", self.lang)
        if self.period == "monthly":
            return get_string("leveling.leaderboard.title_monthly", self.lang)
        return get_string("leveling.leaderboard.title", self.lang)

    async def build(self) -> None:
        self.clear_items()
        offset = self.page * LEADERBOARD_PAGE_SIZE
        entries, total = await self.store.get_leaderboard(
            self.guild.id,
            limit=LEADERBOARD_PAGE_SIZE,
            offset=offset,
            period=self.period,
        )
        self.total_pages = max(1, (total + LEADERBOARD_PAGE_SIZE - 1) // LEADERBOARD_PAGE_SIZE)
        if self.page >= self.total_pages:
            self.page = self.total_pages - 1
            offset = self.page * LEADERBOARD_PAGE_SIZE
            entries, total = await self.store.get_leaderboard(
                self.guild.id,
                limit=LEADERBOARD_PAGE_SIZE,
                offset=offset,
                period=self.period,
            )

        title = self._period_title()
        lines: List[str] = []
        if not entries:
            body_text = get_string("leveling.leaderboard.empty", self.lang)
        else:
            for idx, row in enumerate(entries, start=offset + 1):
                member = self.guild.get_member(row["user_id"])
                name = member.display_name if member else f"<@{row['user_id']}>"
                if self.period == "all":
                    lvl, _, _ = level_from_xp(row["xp"], self.curve_config)
                    lines.append(
                        get_string(
                            "leveling.leaderboard.row",
                            self.lang,
                            rank=idx,
                            user=name,
                            level=lvl,
                            xp=f"{row['xp']:,}",
                        )
                    )
                else:
                    lines.append(
                        get_string(
                            "leveling.leaderboard.row_period",
                            self.lang,
                            rank=idx,
                            user=name,
                            xp=f"{row['xp']:,}",
                            messages=f"{row['messages']:,}",
                        )
                    )
            body_text = "\n".join(lines)

        viewer_rank = await self.store.get_user_rank(self.guild.id, self.viewer.id, period=self.period)
        if viewer_rank is not None:
            viewer_stats = await self.store.get_user_stats(self.guild.id, self.viewer.id, period=self.period)
            if self.period == "all":
                viewer_lvl, _, _ = level_from_xp(viewer_stats["xp"], self.curve_config)
                footer_text = get_string(
                    "leveling.leaderboard.footer_ranked",
                    self.lang,
                    page=self.page + 1,
                    pages=self.total_pages,
                    rank=viewer_rank,
                    level=viewer_lvl,
                    xp=f"{viewer_stats['xp']:,}",
                )
            else:
                footer_text = get_string(
                    "leveling.leaderboard.footer_ranked_period",
                    self.lang,
                    page=self.page + 1,
                    pages=self.total_pages,
                    rank=viewer_rank,
                    xp=f"{viewer_stats['xp']:,}",
                )
        else:
            footer_text = get_string(
                "leveling.leaderboard.footer_unranked",
                self.lang,
                page=self.page + 1,
                pages=self.total_pages,
            )

        self.add_item(
            ui.Container(
                ui.TextDisplay(content=f"## {EMOJI_LEVELS} {title}"),
                ui.Separator(visible=True),
                ui.TextDisplay(content=body_text),
                ui.Separator(visible=True),
                ui.TextDisplay(content=f"-# {footer_text}"),
                accent_colour=self.accent_color,
            )
        )

        # Period switcher row (only show if weekly or monthly tracking is enabled)
        available_periods = ["all"]
        if self.track_weekly:
            available_periods.append("weekly")
        if self.track_monthly:
            available_periods.append("monthly")
        if len(available_periods) > 1:
            period_labels = {
                "all": get_string("leveling.leaderboard.period_all", self.lang),
                "weekly": get_string("leveling.leaderboard.period_weekly", self.lang),
                "monthly": get_string("leveling.leaderboard.period_monthly", self.lang),
            }
            p_btns: List[ui.Button] = []
            for p_id in available_periods:
                btn = ui.Button(
                    label=period_labels[p_id][:80],
                    style=discord.ButtonStyle.primary if self.period == p_id else discord.ButtonStyle.secondary,
                    disabled=self.period == p_id,
                )

                async def _switch_period(interaction: discord.Interaction, target_p: str = p_id):
                    self.period = target_p
                    self.page = 0
                    await self.build()
                    await interaction.response.edit_message(
                        view=self, allowed_mentions=discord.AllowedMentions.none()
                    )

                btn.callback = _switch_period
                p_btns.append(btn)
            self.add_item(ui.ActionRow(*p_btns))

        if self.total_pages > 1:
            prev_btn = ui.Button(
                label=get_string("leveling.leaderboard.prev", self.lang),
                style=discord.ButtonStyle.secondary,
                disabled=self.page <= 0,
            )
            next_btn = ui.Button(
                label=get_string("leveling.leaderboard.next", self.lang),
                style=discord.ButtonStyle.secondary,
                disabled=self.page >= self.total_pages - 1,
            )

            async def _prev(interaction: discord.Interaction):
                self.page = max(0, self.page - 1)
                await self.build()
                await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

            async def _next(interaction: discord.Interaction):
                self.page = min(self.total_pages - 1, self.page + 1)
                await self.build()
                await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

            prev_btn.callback = _prev
            next_btn.callback = _next
            self.add_item(ui.ActionRow(prev_btn, next_btn))


class ScreenshotImportConfirmView(ui.LayoutView):
    """Confirmation view before applying Vision-extracted leaderboard screenshot rows."""

    def __init__(
        self,
        *,
        guild: discord.Guild,
        user: discord.abc.User,
        store: LevelingStore,
        result: ScreenshotMatchResult,
        strategy: str,
        value_mode: str,
        curve_config: Dict[str, Any],
        lang: str,
    ):
        super().__init__(timeout=180)
        self.guild = guild
        self.user = user
        self.store = store
        self.result = result
        self.strategy = strategy
        self.value_mode = value_mode
        self.curve_config = curve_config
        self.lang = lang
        self._build_initial()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user.id:
            await interaction.response.send_message(
                view=template.error(
                    get_string("leveling.error.no_perm_title", self.lang),
                    get_string("leveling.error.not_your_menu", self.lang),
                ),
                ephemeral=True,
            )
            return False
        return True

    def _build_initial(self) -> None:
        self.clear_items()
        preview_lines: List[str] = []
        for rec in self.result.matched[:15]:
            lvl_str = str(rec.level) if rec.level is not None else "-"
            xp_str = f"{rec.xp:,}" if rec.xp is not None else "-"
            preview_lines.append(f"<@{rec.user_id}> — Lvl **{lvl_str}** | XP **{xp_str}**")
        if len(self.result.matched) > 15:
            preview_lines.append(
                get_string("leveling.import.more_rows", self.lang, count=len(self.result.matched) - 15)
            )

        body = get_string(
            "leveling.import.screenshot_preview_desc",
            self.lang,
            matched=len(self.result.matched),
            unmatched=len(self.result.unmatched),
            strategy=self.strategy,
            value_mode=self.value_mode,
            rows="\n".join(preview_lines) if preview_lines else "-",
        )

        confirm_btn = ui.Button(
            label=get_string("leveling.import.confirm_btn", self.lang)[:80],
            style=discord.ButtonStyle.success,
        )
        cancel_btn = ui.Button(
            label=get_string("leveling.import.cancel_btn", self.lang)[:80],
            style=discord.ButtonStyle.danger,
        )

        async def _confirm(interaction: discord.Interaction):
            summary = await apply_import_records(
                self.store,
                self.guild.id,
                self.result.matched,
                strategy=self.strategy,
                value_mode=self.value_mode,
                curve_config=self.curve_config,
            )
            done_view = template.success(
                get_string("leveling.import.done_title", self.lang),
                get_string(
                    "leveling.import.done_desc",
                    self.lang,
                    imported=summary["imported"],
                    skipped=summary["skipped"],
                    total=summary["total"],
                ),
            )
            await interaction.response.edit_message(view=done_view)

        async def _cancel(interaction: discord.Interaction):
            cancel_view = template.warning(
                get_string("leveling.import.cancelled_title", self.lang),
                get_string("leveling.import.cancelled_desc", self.lang),
            )
            await interaction.response.edit_message(view=cancel_view)

        confirm_btn.callback = _confirm
        cancel_btn.callback = _cancel

        self.add_item(
            ui.Container(
                ui.TextDisplay(content=f"## {EMOJI_LEVELS} {get_string('leveling.import.screenshot_preview_title', self.lang)}"),
                ui.Separator(visible=True),
                ui.TextDisplay(content=body),
                ui.ActionRow(confirm_btn, cancel_btn),
                accent_colour=discord.Color.blurple(),
            )
        )


MAX_IMPORT_ATTACHMENTS = 15


class LevelingImportUploadModal(ui.Modal):
    """Native Discord File Upload modal for /leveling import (up to 10 files per batch, 15 total)."""

    def __init__(self, wizard: "LevelingImportWizardView", lang: str):
        super().__init__(title=get_string("leveling.import.upload_modal_title", lang)[:45])
        self.wizard = wizard
        self.lang = lang
        remaining = max(1, MAX_IMPORT_ATTACHMENTS - wizard.files_processed)
        batch_max = min(10, remaining)
        self.file_upload = ui.FileUpload(
            min_values=1,
            max_values=batch_max,
            required=True,
        )
        self.add_item(
            ui.Label(
                text=get_string("leveling.import.upload_modal_label", lang)[:45],
                description=get_string(
                    "leveling.import.upload_modal_desc",
                    lang,
                    remaining=remaining,
                    limit=MAX_IMPORT_ATTACHMENTS,
                )[:100],
                component=self.file_upload,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        import asyncio

        uploaded = list(getattr(self.file_upload, "values", []) or [])
        total_batch = max(1, min(len(uploaded), max(0, MAX_IMPORT_ATTACHMENTS - self.wizard.files_processed)))
        started_at = time.monotonic()
        state = {"done": 0, "total": total_batch, "stage": "preparing"}

        # Immediately show a loading/progress card so the UI never looks frozen
        loading_view = self.wizard._build_progress_view(
            done=0, total=total_batch, elapsed_seconds=0, stage="preparing"
        )
        await interaction.response.edit_message(
            view=loading_view,
            allowed_mentions=discord.AllowedMentions.none(),
        )

        stop_heartbeat = asyncio.Event()

        async def _refresh_card() -> None:
            try:
                elapsed = int(time.monotonic() - started_at)
                prog_view = self.wizard._build_progress_view(
                    done=state["done"],
                    total=state["total"],
                    elapsed_seconds=elapsed,
                    stage=state["stage"],
                )
                await interaction.edit_original_response(
                    view=prog_view,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except Exception:
                pass

        async def _heartbeat() -> None:
            while not stop_heartbeat.is_set():
                try:
                    await asyncio.wait_for(stop_heartbeat.wait(), timeout=5.0)
                    break
                except asyncio.TimeoutError:
                    await _refresh_card()

        async def _on_progress(done: int, total: int, stage: str = "scanning") -> None:
            state["done"] = done
            state["total"] = total
            state["stage"] = stage
            await _refresh_card()

        hb_task = asyncio.create_task(_heartbeat())
        try:
            await self.wizard.ingest_attachments(uploaded, progress_callback=_on_progress)
        finally:
            stop_heartbeat.set()
            hb_task.cancel()
            try:
                await hb_task
            except (asyncio.CancelledError, Exception):
                pass

        # If every file in this batch failed with an unexpected error (e.g. timeout or malformed output),
        # route through NiteBot's centralized error handler so the user gets a proper Error ID.
        if self.wizard.files_processed == 0 and self.wizard.last_error is not None:
            err = self.wizard.last_error
            self.wizard.last_error = None
            try:
                from Nite import handle_error_centralized
                await handle_error_centralized(interaction, err, self.wizard.cog.bot)
                return
            except Exception:
                await interaction.edit_original_response(
                    view=template.error(
                        get_string("leveling.import.failed_title", self.lang),
                        get_string("leveling.import.scan_failed_generic", self.lang),
                    ),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return

        await interaction.edit_original_response(
            view=self.wizard,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class LevelingImportFormulaModal(ui.Modal):
    """Modal allowing admins to enter their custom XP-per-level formula during /leveling import."""

    def __init__(self, wizard: "LevelingImportWizardView", lang: str):
        super().__init__(title=get_string("leveling.import.formula_modal_title", lang)[:45])
        self.wizard = wizard
        self.lang = lang
        default_val = (
            wizard.custom_formula
            or get_bot_default_formula_text(wizard.selected_bot)
            or "100 * level + 75"
        )
        if hasattr(ui, "TextDisplay"):
            self.add_item(ui.TextDisplay(content=get_string("leveling.import.formula_modal_help", lang)))
        self.formula_input = ui.TextInput(
            label=get_string("leveling.import.formula_modal_label", lang)[:45],
            placeholder=get_string("leveling.import.formula_modal_placeholder", lang)[:100],
            default=default_val[:120],
            required=True,
            max_length=120,
        )
        self.add_item(self.formula_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        ok, cleaned_or_err = validate_custom_formula(self.formula_input.value)
        if not ok:
            await interaction.response.send_message(
                view=template.error(
                    get_string("leveling.error.invalid_title", self.lang),
                    get_string("leveling.import.formula_invalid", self.lang, detail=cleaned_or_err),
                ),
                ephemeral=True,
            )
            return
        self.wizard.formula_mode = "custom"
        self.wizard.custom_formula = cleaned_or_err
        self.wizard._build_view()
        await interaction.response.edit_message(
            view=self.wizard,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class LevelingImportWizardView(ui.LayoutView):
    """Interactive Components V2 wizard for /leveling import (auto API + native modal FileUpload)."""

    BOT_CHOICES: Tuple[Tuple[str, str], ...] = (
        ("mee6", "MEE6"),
        ("lurkr", "Lurkr"),
        ("arcane", "Arcane"),
        ("amari", "AmariBot"),
        ("other", "Other Bot"),
    )

    def __init__(
        self,
        *,
        cog: "LevelingCog",
        guild: discord.Guild,
        channel_id: int,
        user: discord.abc.User,
        lang: str,
    ):
        super().__init__(timeout=300)
        self.cog = cog
        self.guild = guild
        self.channel_id = int(channel_id)
        self.user = user
        self.lang = lang
        self.selected_bot: str = "mee6"
        self.selected_mode: str = "merge_max"
        self.formula_mode: str = "default"
        self.custom_formula: Optional[str] = None
        self.files_processed: int = 0
        self.files_failed: int = 0
        self.unmatched_count: int = 0
        self.ai_reasons: List[str] = []
        self.last_error: Optional[Exception] = None
        self.anchor_state: Dict[str, Any] = {}
        self.collected: Dict[int, ImportRecord] = {}
        self.message: Optional[discord.Message] = None
        self._build_view()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user.id:
            await interaction.response.send_message(
                view=template.error(
                    get_string("leveling.error.no_perm_title", self.lang),
                    get_string("leveling.error.not_your_menu", self.lang),
                ),
                ephemeral=True,
            )
            return False
        return True

    def _bot_display_name(self) -> str:
        if self.selected_bot == "other":
            return get_string("leveling.import.bot_other", self.lang)
        for val, label in self.BOT_CHOICES:
            if val == self.selected_bot:
                return label
        return self.selected_bot

    def _resolve_import_curve(self, current_cfg: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
        """Return `(curve_config, should_sync_server_curve)` based on the wizard's formula choice."""
        if self.formula_mode == "custom" and self.custom_formula:
            return normalize_curve_config({"type": "custom", "formula": self.custom_formula}), True
        bot_default = get_bot_default_curve(self.selected_bot)
        if bot_default is not None:
            return bot_default, True
        return normalize_curve_config(current_cfg.get("curve")), False

    def _build_progress_view(
        self,
        *,
        done: int,
        total: int,
        elapsed_seconds: int = 0,
        stage: str = "scanning",
    ) -> ui.LayoutView:
        """Build a live Components V2 progress card while reading uploaded files."""
        bar = build_progress_bar(done, max(1, total), length=14)
        stage_map = {
            "preparing": "leveling.import.stage_preparing",
            "verifying": "leveling.import.stage_verifying",
        }
        stage_key = stage_map.get(stage, "leveling.import.stage_scanning")
        stage_text = get_string(stage_key, self.lang)
        body = get_string(
            "leveling.import.processing_desc",
            self.lang,
            stage=stage_text,
            done=done,
            total=max(1, total),
            progress=bar,
            matched=len(self.collected),
            elapsed=elapsed_seconds,
        )
        v = ui.LayoutView(timeout=300)
        v.add_item(
            ui.Container(
                ui.TextDisplay(content=f"## {EMOJI_LEVELS} {get_string('leveling.import.processing_title', self.lang)}"),
                ui.Separator(visible=True),
                ui.TextDisplay(content=body),
                accent_colour=discord.Color.blurple(),
            )
        )
        return v

    async def ingest_attachments(
        self,
        attachments: List[discord.Attachment],
        *,
        progress_callback: Optional[Any] = None,
    ) -> None:
        """Process uploaded screenshots/export files concurrently up to MAX_IMPORT_ATTACHMENTS total."""
        import asyncio

        remaining = max(0, MAX_IMPORT_ATTACHMENTS - self.files_processed)
        batch = list(attachments[:remaining])
        total = len(batch)
        if total == 0:
            self._build_view()
            return

        # Ensure full guild member list is loaded before matching screenshot usernames
        guild_members = list(getattr(self.guild, "members", []) or [])
        if not getattr(self.guild, "chunked", True) and hasattr(self.guild, "chunk"):
            try:
                await asyncio.wait_for(self.guild.chunk(cache=True), timeout=10.0)
                guild_members = list(getattr(self.guild, "members", []) or [])
            except Exception:
                pass
        if len(guild_members) <= 1 and hasattr(self.guild, "fetch_members"):
            try:
                guild_members = [m async for m in self.guild.fetch_members(limit=2000)]
            except Exception:
                pass

        if progress_callback is not None:
            await progress_callback(0, total, "scanning")

        image_items: List[Tuple[str, str]] = []
        data_atts: List[discord.Attachment] = []
        for att in batch:
            ct = (att.content_type or "").lower()
            fname = (att.filename or "").lower()
            is_image = ct.startswith("image/") or fname.endswith((".png", ".jpg", ".jpeg", ".webp"))
            if is_image:
                image_items.append((att.url, ct if ct.startswith("image/") else "image/png"))
            else:
                data_atts.append(att)

        completed_data = 0

        if data_atts:
            for att in data_atts:
                try:
                    if att.size <= 5 * 1024 * 1024:
                        raw = await asyncio.wait_for(att.read(), timeout=15.0)
                        recs = parse_export_bytes(raw, filename=att.filename)
                        self.files_processed += 1
                        for rec in recs:
                            self.collected[rec.user_id] = rec
                    else:
                        self.files_failed += 1
                except Exception as exc:
                    self.files_failed += 1
                    self.last_error = exc
                finally:
                    completed_data += 1
                    if progress_callback is not None and (completed_data < total):
                        await progress_callback(completed_data, total, "scanning")

        if image_items:
            async def _img_progress(img_done: int, img_total: int, stage: str = "scanning") -> None:
                if progress_callback is not None:
                    await progress_callback(min(total, completed_data + img_done), total, stage)

            res, proc_cnt, fail_cnt, reasons, last_err = await parse_leaderboard_screenshots_batch(
                image_items,
                guild_members,
                bot_hint=self.selected_bot,
                progress_callback=_img_progress,
                anchor_state=self.anchor_state,
            )
            self.files_processed += proc_cnt
            self.files_failed += fail_cnt
            self.unmatched_count += len(res.unmatched)
            for reason in reasons:
                if reason not in self.ai_reasons:
                    self.ai_reasons.append(reason)
            if last_err is not None:
                self.last_error = last_err
            for rec in res.matched:
                self.collected[rec.user_id] = rec

        self._build_view()

    def _build_view(self) -> None:
        self.clear_items()
        title = get_string("leveling.import.wizard_title", self.lang)

        if self.files_processed > 0 or self.files_failed > 0:
            preview_lines: List[str] = []
            for rec in list(self.collected.values())[:10]:
                lvl_str = str(rec.level) if rec.level is not None else "-"
                xp_str = f"{rec.xp:,}" if rec.xp is not None else "-"
                preview_lines.append(f"<@{rec.user_id}> — Lvl **{lvl_str}** | XP **{xp_str}**")
            if len(self.collected) > 10:
                preview_lines.append(
                    get_string("leveling.import.more_rows", self.lang, count=len(self.collected) - 10)
                )

            extra_notes: List[str] = []
            if self.ai_reasons:
                reasons_str = "\n".join(f"- {r}" for r in self.ai_reasons[:3])
                extra_notes.append(
                    get_string("leveling.import.ai_reasons_block", self.lang, reasons=reasons_str)
                )
            if self.files_failed > 0:
                extra_notes.append(
                    get_string("leveling.import.partial_failed_note", self.lang, count=self.files_failed)
                )

            rows_block = "\n".join(preview_lines) if preview_lines else get_string("leveling.import.empty_desc", self.lang)
            if extra_notes:
                rows_block = f"{rows_block}\n\n" + "\n".join(extra_notes)

            body = get_string(
                "leveling.import.wizard_uploaded_desc",
                self.lang,
                bot=self._bot_display_name(),
                files=self.files_processed,
                limit=MAX_IMPORT_ATTACHMENTS,
                matched=len(self.collected),
                unmatched=self.unmatched_count,
                rows=rows_block,
            )

            row_btns: List[ui.Button] = []
            if self.files_processed < MAX_IMPORT_ATTACHMENTS:
                more_btn = ui.Button(
                    label=get_string(
                        "leveling.import.upload_more_btn",
                        self.lang,
                        count=self.files_processed,
                        limit=MAX_IMPORT_ATTACHMENTS,
                    )[:80],
                    style=discord.ButtonStyle.secondary,
                )

                async def _open_more_modal(interaction: discord.Interaction):
                    await interaction.response.send_modal(LevelingImportUploadModal(self, self.lang))

                more_btn.callback = _open_more_modal
                row_btns.append(more_btn)

            confirm_btn = ui.Button(
                label=get_string("leveling.import.confirm_btn", self.lang)[:80],
                style=discord.ButtonStyle.success,
                disabled=(len(self.collected) == 0),
            )
            cancel_btn = ui.Button(
                label=get_string("leveling.import.cancel_btn", self.lang)[:80],
                style=discord.ButtonStyle.danger,
            )

            async def _confirm_upload(interaction: discord.Interaction):
                cfg = await get_leveling_config(self.cog.bot.server_settings, self.guild.id)
                import_curve, sync_curve = self._resolve_import_curve(cfg)
                if sync_curve:
                    cfg["curve"] = import_curve
                    await save_leveling_config(self.cog.bot.server_settings, self.guild.id, cfg)
                records = list(self.collected.values())
                has_levels = any(r.level is not None for r in records)
                vmode = "level" if has_levels else "xp"
                summary = await apply_import_records(
                    self.cog.store,
                    self.guild.id,
                    records,
                    strategy=self.selected_mode,
                    value_mode=vmode,
                    curve_config=import_curve,
                )
                done_msg = get_string(
                    "leveling.import.done_desc",
                    self.lang,
                    imported=summary["imported"],
                    skipped=summary["skipped"],
                    total=summary["total"],
                )
                if sync_curve:
                    done_msg += "\n" + get_string(
                        "leveling.import.done_formula_note",
                        self.lang,
                        formula=format_curve_formula(import_curve),
                    )
                done_view = template.success(
                    get_string("leveling.import.done_title", self.lang),
                    done_msg,
                )
                await interaction.response.edit_message(view=done_view)

            async def _cancel_upload(interaction: discord.Interaction):
                cancel_view = template.warning(
                    get_string("leveling.import.cancelled_title", self.lang),
                    get_string("leveling.import.cancelled_desc", self.lang),
                )
                await interaction.response.edit_message(view=cancel_view)

            confirm_btn.callback = _confirm_upload
            cancel_btn.callback = _cancel_upload
            row_btns.extend([confirm_btn, cancel_btn])

            self.add_item(
                ui.Container(
                    ui.TextDisplay(content=f"## {EMOJI_LEVELS} {title}"),
                    ui.Separator(visible=True),
                    ui.TextDisplay(content=body),
                    ui.ActionRow(*row_btns),
                    accent_colour=discord.Color.blurple(),
                )
            )
            return

        # Step 1: Choose bot, merge mode & level formula
        can_auto = self.selected_bot in API_SOURCES
        desc_key = "leveling.import.wizard_desc_auto" if can_auto else "leveling.import.wizard_desc_upload"
        body = get_string(desc_key, self.lang, bot=self._bot_display_name(), limit=MAX_IMPORT_ATTACHMENTS)

        default_formula_txt = get_bot_default_formula_text(self.selected_bot)
        if self.formula_mode == "custom" and self.custom_formula:
            active_formula_label = f"`{self.custom_formula}`"
        elif default_formula_txt:
            active_formula_label = f"`{default_formula_txt}` ({self._bot_display_name()})"
        else:
            active_formula_label = get_string("leveling.import.formula_current_server", self.lang)
        body += "\n\n" + get_string(
            "leveling.import.formula_question_line",
            self.lang,
            formula=active_formula_label,
        )

        bot_select = ui.Select(
            placeholder=get_string("leveling.import.select_bot_placeholder", self.lang)[:100],
            options=[
                discord.SelectOption(
                    label=(get_string("leveling.import.bot_other", self.lang) if val == "other" else label)[:100],
                    value=val,
                    default=(val == self.selected_bot),
                )
                for val, label in self.BOT_CHOICES
            ],
        )

        async def _on_bot_select(interaction: discord.Interaction):
            self.selected_bot = bot_select.values[0]
            self._build_view()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        bot_select.callback = _on_bot_select

        mode_options = [
            discord.SelectOption(
                label=get_string("leveling.import.mode_merge", self.lang)[:100],
                value="merge_max",
                default=(self.selected_mode == "merge_max"),
            ),
            discord.SelectOption(
                label=get_string("leveling.import.mode_overwrite", self.lang)[:100],
                value="overwrite",
                default=(self.selected_mode == "overwrite"),
            ),
            discord.SelectOption(
                label=get_string("leveling.import.mode_add", self.lang)[:100],
                value="add",
                default=(self.selected_mode == "add"),
            ),
        ]
        mode_select = ui.Select(
            placeholder=get_string("leveling.import.select_mode_placeholder", self.lang)[:100],
            options=mode_options,
        )

        async def _on_mode_select(interaction: discord.Interaction):
            self.selected_mode = mode_select.values[0]
            self._build_view()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        mode_select.callback = _on_mode_select

        if default_formula_txt:
            default_opt_label = get_string(
                "leveling.import.formula_opt_default",
                self.lang,
                bot=self._bot_display_name(),
                formula=default_formula_txt,
            )
        else:
            default_opt_label = get_string("leveling.import.formula_opt_server_default", self.lang)

        custom_opt_label = (
            get_string("leveling.import.formula_opt_custom_set", self.lang, formula=self.custom_formula)
            if (self.formula_mode == "custom" and self.custom_formula)
            else get_string("leveling.import.formula_opt_custom", self.lang)
        )
        formula_select = ui.Select(
            placeholder=get_string("leveling.import.formula_question_placeholder", self.lang)[:100],
            options=[
                discord.SelectOption(
                    label=default_opt_label[:100],
                    value="default",
                    default=(self.formula_mode != "custom"),
                ),
                discord.SelectOption(
                    label=custom_opt_label[:100],
                    value="custom",
                    default=(self.formula_mode == "custom"),
                ),
            ],
        )

        async def _on_formula_select(interaction: discord.Interaction):
            choice = formula_select.values[0]
            if choice == "custom":
                await interaction.response.send_modal(LevelingImportFormulaModal(self, self.lang))
                return
            self.formula_mode = "default"
            self.custom_formula = None
            self._build_view()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        formula_select.callback = _on_formula_select

        action_buttons: List[ui.Button] = []
        if can_auto:
            auto_btn = ui.Button(
                label=get_string("leveling.import.auto_btn", self.lang, bot=self._bot_display_name())[:80],
                style=discord.ButtonStyle.primary,
            )

            async def _run_auto(interaction: discord.Interaction):
                await interaction.response.defer()
                cfg = await get_leveling_config(self.cog.bot.server_settings, self.guild.id)
                import_curve, sync_curve = self._resolve_import_curve(cfg)
                try:
                    records = await fetch_api_leaderboard(self.selected_bot, self.guild.id)
                except ImportSourceError as exc:
                    err_key = f"leveling.import.err_{exc.code}"
                    msg = get_string(err_key, self.lang, source=self._bot_display_name(), detail=exc.detail)
                    await interaction.edit_original_response(
                        view=template.error(get_string("leveling.import.failed_title", self.lang), msg)
                    )
                    return

                if not records:
                    await interaction.edit_original_response(
                        view=template.warning(
                            get_string("leveling.import.empty_title", self.lang),
                            get_string("leveling.import.empty_desc", self.lang),
                        )
                    )
                    return

                if sync_curve:
                    cfg["curve"] = import_curve
                    await save_leveling_config(self.cog.bot.server_settings, self.guild.id, cfg)

                summary = await apply_import_records(
                    self.cog.store,
                    self.guild.id,
                    records,
                    strategy=self.selected_mode,
                    value_mode="xp",
                    curve_config=import_curve,
                )
                done_msg = get_string(
                    "leveling.import.done_desc",
                    self.lang,
                    imported=summary["imported"],
                    skipped=summary["skipped"],
                    total=summary["total"],
                )
                if sync_curve:
                    done_msg += "\n" + get_string(
                        "leveling.import.done_formula_note",
                        self.lang,
                        formula=format_curve_formula(import_curve),
                    )
                await interaction.edit_original_response(
                    view=template.success(
                        get_string("leveling.import.done_title", self.lang),
                        done_msg,
                    )
                )

            auto_btn.callback = _run_auto
            action_buttons.append(auto_btn)

        upload_btn = ui.Button(
            label=get_string("leveling.import.upload_btn", self.lang)[:80],
            style=discord.ButtonStyle.secondary if can_auto else discord.ButtonStyle.primary,
        )

        async def _open_upload_modal(interaction: discord.Interaction):
            await interaction.response.send_modal(LevelingImportUploadModal(self, self.lang))

        upload_btn.callback = _open_upload_modal
        action_buttons.append(upload_btn)

        self.add_item(
            ui.Container(
                ui.TextDisplay(content=f"## {EMOJI_LEVELS} {title}"),
                ui.Separator(visible=True),
                ui.TextDisplay(content=body),
                ui.ActionRow(bot_select),
                ui.ActionRow(mode_select),
                ui.ActionRow(formula_select),
                ui.ActionRow(*action_buttons),
                accent_colour=discord.Color.blurple(),
            )
        )


# ---------------------------------------------------------------------------
# Dashboard Modals
# ---------------------------------------------------------------------------

class LevelingXPModal(ui.Modal):
    """Modal for editing XP min/max, cooldown, and min message length."""

    def __init__(self, parent_view: "LevelingDashboardView", config: Dict[str, Any], lang: str):
        super().__init__(title=get_string("leveling.modal.xp_title", lang))
        self.parent_view = parent_view
        self.lang = lang

        if hasattr(ui, "TextDisplay"):
            self.add_item(ui.TextDisplay(content=get_string("leveling.modal.xp_help", lang)))
        self.xp_min_input = ui.TextInput(
            label=get_string("leveling.modal.xp_min_label", lang),
            default=str(config["xp_min"]),
            required=True,
            max_length=4,
        )
        self.xp_max_input = ui.TextInput(
            label=get_string("leveling.modal.xp_max_label", lang),
            default=str(config["xp_max"]),
            required=True,
            max_length=4,
        )
        self.cooldown_input = ui.TextInput(
            label=get_string("leveling.modal.cooldown_label", lang),
            default=str(config["cooldown_seconds"]),
            required=True,
            max_length=4,
        )
        self.min_len_input = ui.TextInput(
            label=get_string("leveling.modal.min_length_label", lang),
            default=str(config["min_message_length"]),
            required=True,
            max_length=3,
        )
        self.add_item(self.xp_min_input)
        self.add_item(self.xp_max_input)
        self.add_item(self.cooldown_input)
        self.add_item(self.min_len_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            xp_min = int(self.xp_min_input.value.strip())
            xp_max = int(self.xp_max_input.value.strip())
            cooldown = int(self.cooldown_input.value.strip())
            min_len = int(self.min_len_input.value.strip())
            if xp_min < 1 or xp_max < 1 or cooldown < 0 or min_len < 0:
                raise ValueError("out of range")
        except ValueError:
            await interaction.response.send_message(
                view=template.error(
                    get_string("leveling.error.invalid_title", self.lang),
                    get_string("leveling.modal.invalid_number", self.lang),
                ),
                ephemeral=True,
            )
            return

        cfg = await get_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id)
        cfg["xp_min"] = min(xp_min, xp_max)
        cfg["xp_max"] = max(xp_min, xp_max)
        cfg["cooldown_seconds"] = min(3600, cooldown)
        cfg["min_message_length"] = min(100, min_len)
        await save_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id, cfg)

        await self.parent_view.build()
        await interaction.response.edit_message(view=self.parent_view, allowed_mentions=discord.AllowedMentions.none())


class LevelingMultipliersModal(ui.Modal):
    """Modal for editing channel or role XP multipliers (`id:multiplier`, one per line)."""

    def __init__(self, parent_view: "LevelingDashboardView", config: Dict[str, Any], kind: str, lang: str):
        title_key = (
            "leveling.modal.channel_multipliers_title"
            if kind == "channel"
            else "leveling.modal.multipliers_title"
        )
        super().__init__(title=get_string(title_key, lang))
        self.parent_view = parent_view
        self.kind = kind
        self.lang = lang
        field = "channel_multipliers" if kind == "channel" else "role_multipliers"
        existing = "\n".join(f"{k}:{v}" for k, v in (config.get(field) or {}).items())

        if hasattr(ui, "TextDisplay"):
            help_key = (
                "leveling.modal.channel_multipliers_help"
                if kind == "channel"
                else "leveling.modal.multipliers_help"
            )
            self.add_item(ui.TextDisplay(content=get_string(help_key, lang)))
        label_key = (
            "leveling.modal.channel_multipliers_label"
            if kind == "channel"
            else "leveling.modal.multipliers_label"
        )
        self.entries_input = ui.TextInput(
            label=get_string(label_key, lang),
            placeholder=get_string("leveling.modal.multipliers_placeholder", lang),
            default=existing,
            required=False,
            style=discord.TextStyle.paragraph,
            max_length=1000,
        )
        self.add_item(self.entries_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw_map: Dict[str, str] = {}
        raw_text = (self.entries_input.value or "").strip()
        try:
            if raw_text:
                for line in raw_text.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    if ":" not in line:
                        raise ValueError("missing colon")
                    k, v = line.split(":", 1)
                    raw_map[k.strip()] = v.strip()
            validated = validate_multipliers_map(raw_map, kind=self.kind)
        except ValueError:
            await interaction.response.send_message(
                view=template.error(
                    get_string("leveling.error.invalid_title", self.lang),
                    get_string("leveling.modal.invalid_multipliers", self.lang),
                ),
                ephemeral=True,
            )
            return

        cfg = await get_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id)
        field = "channel_multipliers" if self.kind == "channel" else "role_multipliers"
        cfg[field] = validated
        await save_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id, cfg)

        await self.parent_view.build()
        await interaction.response.edit_message(view=self.parent_view, allowed_mentions=discord.AllowedMentions.none())


class LevelingAnnounceChannelModal(ui.Modal):
    """Modal for setting the custom announcement channel ID."""

    def __init__(self, parent_view: "LevelingDashboardView", config: Dict[str, Any], lang: str):
        super().__init__(title=get_string("leveling.modal.announce_channel_title", lang))
        self.parent_view = parent_view
        self.lang = lang
        if hasattr(ui, "TextDisplay"):
            self.add_item(ui.TextDisplay(content=get_string("leveling.modal.announce_channel_help", lang)))
        self.channel_input = ui.TextInput(
            label=get_string("leveling.modal.announce_channel_label", lang),
            placeholder=get_string("leveling.modal.announce_channel_placeholder", lang),
            default=str(config["announce_channel_id"]) if config.get("announce_channel_id") else "",
            required=False,
            max_length=32,
        )
        self.add_item(self.channel_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = (self.channel_input.value or "").strip()
        if raw.startswith("<#") and raw.endswith(">"):
            raw = raw[2:-1].strip()
        if raw and not raw.isdigit():
            await interaction.response.send_message(
                view=template.error(
                    get_string("leveling.error.invalid_title", self.lang),
                    get_string("leveling.modal.invalid_number", self.lang),
                ),
                ephemeral=True,
            )
            return

        cfg = await get_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id)
        cfg["announce_channel_id"] = int(raw) if raw else None
        await save_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id, cfg)

        await self.parent_view.build()
        await interaction.response.edit_message(view=self.parent_view, allowed_mentions=discord.AllowedMentions.none())


class LevelingAnnounceTemplateModal(ui.Modal):
    """Modal for customizing the level-up card title, message, footer, and banner image URL."""

    def __init__(self, parent_view: "LevelingDashboardView", config: Dict[str, Any], lang: str):
        super().__init__(title=get_string("leveling.modal.template_title", lang)[:45])
        self.parent_view = parent_view
        self.lang = lang
        if hasattr(ui, "TextDisplay"):
            self.add_item(ui.TextDisplay(content=get_string("leveling.modal.template_help", lang)))
        self.title_input = ui.TextInput(
            label=get_string("leveling.modal.card_title_label", lang)[:45],
            placeholder=get_string("leveling.modal.card_title_placeholder", lang)[:100],
            default=config.get("level_up_title", ""),
            required=False,
            max_length=120,
        )
        self.template_input = ui.TextInput(
            label=get_string("leveling.modal.template_label", lang)[:45],
            placeholder=get_string("leveling.modal.template_placeholder", lang)[:100],
            default=config.get("level_up_message", ""),
            required=False,
            style=discord.TextStyle.paragraph,
            max_length=500,
        )
        self.footer_input = ui.TextInput(
            label=get_string("leveling.modal.card_footer_label", lang)[:45],
            placeholder=get_string("leveling.modal.card_footer_placeholder", lang)[:100],
            default=config.get("level_up_footer", ""),
            required=False,
            max_length=200,
        )
        self.image_url_input = ui.TextInput(
            label=get_string("leveling.modal.card_image_label", lang)[:45],
            placeholder=get_string("leveling.modal.card_image_placeholder", lang)[:100],
            default=config.get("level_up_image_url", ""),
            required=False,
            max_length=500,
        )
        self.add_item(self.title_input)
        self.add_item(self.template_input)
        self.add_item(self.footer_input)
        self.add_item(self.image_url_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            image_url = validate_image_url(self.image_url_input.value)
        except ValueError:
            await interaction.response.send_message(
                view=template.error(
                    get_string("leveling.error.invalid_title", self.lang),
                    get_string("leveling.modal.invalid_image_url", self.lang),
                ),
                ephemeral=True,
            )
            return

        cfg = await get_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id)
        cfg["level_up_title"] = (self.title_input.value or "").strip()[:120]
        cfg["level_up_message"] = (self.template_input.value or "").strip()[:500]
        cfg["level_up_footer"] = (self.footer_input.value or "").strip()[:200]
        cfg["level_up_image_url"] = image_url
        await save_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id, cfg)

        await self.parent_view.build()
        await interaction.response.edit_message(view=self.parent_view, allowed_mentions=discord.AllowedMentions.none())


class LevelingRewardCardModal(ui.Modal):
    """Modal for customizing the separate Role Reward level-up card (shown when a role reward is unlocked)."""

    def __init__(self, parent_view: "LevelingDashboardView", config: Dict[str, Any], lang: str):
        super().__init__(title=get_string("leveling.modal.reward_card_title", lang)[:45])
        self.parent_view = parent_view
        self.lang = lang
        if hasattr(ui, "TextDisplay"):
            self.add_item(ui.TextDisplay(content=get_string("leveling.modal.reward_card_help", lang)))
        self.title_input = ui.TextInput(
            label=get_string("leveling.modal.reward_card_title_label", lang)[:45],
            placeholder=get_string("leveling.modal.reward_card_title_placeholder", lang)[:100],
            default=config.get("reward_level_up_title", ""),
            required=False,
            max_length=120,
        )
        self.message_input = ui.TextInput(
            label=get_string("leveling.modal.reward_card_msg_label", lang)[:45],
            placeholder=get_string("leveling.modal.reward_card_msg_placeholder", lang)[:100],
            default=config.get("reward_level_up_message", ""),
            required=False,
            style=discord.TextStyle.paragraph,
            max_length=500,
        )
        self.footer_input = ui.TextInput(
            label=get_string("leveling.modal.card_footer_label", lang)[:45],
            placeholder=get_string("leveling.modal.card_footer_placeholder", lang)[:100],
            default=config.get("reward_level_up_footer", ""),
            required=False,
            max_length=200,
        )
        self.image_url_input = ui.TextInput(
            label=get_string("leveling.modal.card_image_label", lang)[:45],
            placeholder=get_string("leveling.modal.card_image_placeholder", lang)[:100],
            default=config.get("reward_level_up_image_url", ""),
            required=False,
            max_length=500,
        )
        self.add_item(self.title_input)
        self.add_item(self.message_input)
        self.add_item(self.footer_input)
        self.add_item(self.image_url_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            image_url = validate_image_url(self.image_url_input.value)
        except ValueError:
            await interaction.response.send_message(
                view=template.error(
                    get_string("leveling.error.invalid_title", self.lang),
                    get_string("leveling.modal.invalid_image_url", self.lang),
                ),
                ephemeral=True,
            )
            return

        cfg = await get_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id)
        cfg["reward_level_up_title"] = (self.title_input.value or "").strip()[:120]
        cfg["reward_level_up_message"] = (self.message_input.value or "").strip()[:500]
        cfg["reward_level_up_footer"] = (self.footer_input.value or "").strip()[:200]
        cfg["reward_level_up_image_url"] = image_url
        await save_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id, cfg)

        await self.parent_view.build()
        await interaction.response.edit_message(view=self.parent_view, allowed_mentions=discord.AllowedMentions.none())


class LevelingDeleteAfterModal(ui.Modal):
    """Modal for editing the level-up announcement auto-delete timer."""

    def __init__(self, parent_view: "LevelingDashboardView", config: Dict[str, Any], lang: str):
        super().__init__(title=get_string("leveling.modal.delete_after_title", lang)[:45])
        self.parent_view = parent_view
        self.lang = lang
        if hasattr(ui, "TextDisplay"):
            self.add_item(ui.TextDisplay(content=get_string("leveling.modal.delete_after_help", lang)))
        self.delete_after_input = ui.TextInput(
            label=get_string("leveling.modal.delete_after_label", lang)[:45],
            default=str(config.get("announce_delete_after_seconds", 0)),
            required=True,
            max_length=3,
        )
        self.add_item(self.delete_after_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            delete_after = int(self.delete_after_input.value.strip())
            if delete_after < 0 or delete_after > 300:
                raise ValueError("out of range")
        except ValueError:
            await interaction.response.send_message(
                view=template.error(
                    get_string("leveling.error.invalid_title", self.lang),
                    get_string("leveling.modal.invalid_number", self.lang),
                ),
                ephemeral=True,
            )
            return

        cfg = await get_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id)
        cfg["announce_delete_after_seconds"] = delete_after
        await save_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id, cfg)

        await self.parent_view.build()
        await interaction.response.edit_message(view=self.parent_view, allowed_mentions=discord.AllowedMentions.none())


class LevelingAccentColorModal(ui.Modal):
    """Modal for editing the card accent hex color."""

    def __init__(self, parent_view: "LevelingDashboardView", config: Dict[str, Any], lang: str):
        super().__init__(title=get_string("leveling.modal.accent_color_title", lang))
        self.parent_view = parent_view
        self.lang = lang
        if hasattr(ui, "TextDisplay"):
            self.add_item(ui.TextDisplay(content=get_string("leveling.modal.accent_color_help", lang)))
        self.color_input = ui.TextInput(
            label=get_string("leveling.modal.accent_color_label", lang),
            placeholder="#5865F2",
            default=config.get("card_accent_color", DEFAULT_ACCENT_COLOR),
            required=True,
            max_length=7,
        )
        self.add_item(self.color_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            normalized = validate_hex_color(self.color_input.value)
        except ValueError:
            await interaction.response.send_message(
                view=template.error(
                    get_string("leveling.error.invalid_title", self.lang),
                    get_string("leveling.modal.invalid_hex_color", self.lang),
                ),
                ephemeral=True,
            )
            return

        cfg = await get_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id)
        cfg["card_accent_color"] = normalized
        await save_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id, cfg)

        await self.parent_view.build()
        await interaction.response.edit_message(view=self.parent_view, allowed_mentions=discord.AllowedMentions.none())


class LevelingRoleRewardModal(ui.Modal):
    """Tiny 1-field modal asking only for the level number to unlock a selected role."""

    def __init__(self, parent_view: "LevelingDashboardView", role_id: int, lang: str):
        super().__init__(title=get_string("leveling.modal.reward_level_title", lang)[:45])
        self.parent_view = parent_view
        self.role_id = int(role_id)
        self.lang = lang
        if hasattr(ui, "TextDisplay"):
            self.add_item(ui.TextDisplay(content=get_string("leveling.modal.reward_level_help", lang)))
        self.level_input = ui.TextInput(
            label=get_string("leveling.modal.reward_level_label", lang)[:45],
            placeholder=get_string("leveling.modal.reward_level_placeholder", lang)[:100],
            required=True,
            max_length=4,
        )
        self.add_item(self.level_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            level = int(self.level_input.value.strip())
            if level < 1 or level > 1000:
                raise ValueError("out of range")
        except ValueError:
            await interaction.response.send_message(
                view=template.error(
                    get_string("leveling.error.invalid_title", self.lang),
                    get_string("leveling.modal.invalid_reward_level", self.lang),
                ),
                ephemeral=True,
            )
            return

        cfg = await get_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id)
        cfg["role_rewards"][str(level)] = self.role_id
        await save_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id, cfg)
        self.parent_view._selected_reward_role_id = None

        await self.parent_view.build()
        await interaction.response.edit_message(view=self.parent_view, allowed_mentions=discord.AllowedMentions.none())


class LevelingIdListModal(ui.Modal):
    """Modal for editing ignored channel IDs or ignored role IDs."""

    def __init__(self, parent_view: "LevelingDashboardView", config: Dict[str, Any], kind: str, lang: str):
        title_key = "leveling.modal.channel_title" if kind == "channel" else "leveling.modal.ignored_roles_title"
        super().__init__(title=get_string(title_key, lang))
        self.parent_view = parent_view
        self.kind = kind
        self.lang = lang
        field = "ignored_channel_ids" if kind == "channel" else "ignored_role_ids"
        existing = " ".join(str(x) for x in (config.get(field) or []))

        if hasattr(ui, "TextDisplay"):
            help_key = "leveling.modal.channel_help" if kind == "channel" else "leveling.modal.ignored_roles_help"
            self.add_item(ui.TextDisplay(content=get_string(help_key, lang)))
        label_key = "leveling.modal.channel_label" if kind == "channel" else "leveling.modal.ignored_roles_label"
        ph_key = "leveling.modal.channel_placeholder" if kind == "channel" else "leveling.modal.roles_placeholder"
        self.ids_input = ui.TextInput(
            label=get_string(label_key, lang),
            placeholder=get_string(ph_key, lang),
            default=existing,
            required=False,
            style=discord.TextStyle.paragraph,
            max_length=1000,
        )
        self.add_item(self.ids_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = (self.ids_input.value or "").replace(",", " ").split()
        parsed: List[int] = []
        prefix = "<#" if self.kind == "channel" else "<@&"
        for token in raw:
            t = token.strip()
            if t.startswith(prefix) and t.endswith(">"):
                t = t[len(prefix):-1].strip()
            if not t.isdigit():
                await interaction.response.send_message(
                    view=template.error(
                        get_string("leveling.error.invalid_title", self.lang),
                        get_string("leveling.modal.invalid_number", self.lang),
                    ),
                    ephemeral=True,
                )
                return
            val = int(t)
            if val not in parsed:
                parsed.append(val)

        cfg = await get_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id)
        field = "ignored_channel_ids" if self.kind == "channel" else "ignored_role_ids"
        cfg[field] = parsed[:50]
        await save_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id, cfg)

        await self.parent_view.build()
        await interaction.response.edit_message(view=self.parent_view, allowed_mentions=discord.AllowedMentions.none())


class LevelingCurveModal(ui.Modal):
    """Modal for tuning the selected XP curve's numeric parameters (or custom formula) and max level cap."""

    def __init__(self, parent_view: "LevelingDashboardView", config: Dict[str, Any], lang: str):
        super().__init__(title=get_string("leveling.modal.curve_title", lang)[:45])
        self.parent_view = parent_view
        self.lang = lang
        curve = normalize_curve_config(config.get("curve"))
        ctype = curve["type"]
        self._is_custom = ctype == "custom"

        if self._is_custom:
            if hasattr(ui, "TextDisplay"):
                self.add_item(ui.TextDisplay(content=get_string("leveling.import.formula_modal_help", lang)))
            self.formula_input = ui.TextInput(
                label=get_string("leveling.import.formula_modal_label", lang)[:45],
                placeholder=get_string("leveling.import.formula_modal_placeholder", lang)[:100],
                default=str(curve.get("formula") or "100 * level + 75")[:120],
                required=True,
                max_length=120,
            )
            self.max_level_input = ui.TextInput(
                label=get_string("leveling.modal.curve_max_level_label", lang)[:45],
                default=str(curve["max_level"]),
                required=True,
                max_length=6,
            )
            self.add_item(self.formula_input)
            self.add_item(self.max_level_input)
            return

        self.base_input = ui.TextInput(
            label=get_string("leveling.modal.curve_base_label", lang)[:45],
            default=str(curve["base"]),
            required=True,
            max_length=10,
        )
        # Secondary parameter depends on curve type
        if ctype == "exponential":
            sec_label = get_string("leveling.modal.curve_factor_label", lang)
            sec_default = str(curve["factor"])
            self._sec_key = "factor"
        elif ctype in ("logarithmic", "power"):
            sec_label = get_string("leveling.modal.curve_scale_label", lang)
            sec_default = str(curve["scale"])
            self._sec_key = "scale"
        elif ctype == "s_curve":
            sec_label = get_string("leveling.modal.curve_max_xp_label", lang)
            sec_default = str(curve["max_xp"])
            self._sec_key = "max_xp"
        else:
            sec_label = get_string("leveling.modal.curve_step_label", lang)
            sec_default = str(curve["step"])
            self._sec_key = "step"

        self.sec_input = ui.TextInput(
            label=sec_label[:45],
            default=sec_default,
            required=True,
            max_length=12,
        )

        # Tertiary parameter depends on curve type
        if ctype == "quadratic":
            ter_label = get_string("leveling.modal.curve_quad_a_label", lang)
            ter_default = str(curve["quad_a"])
            self._ter_key = "quad_a"
        elif ctype == "power":
            ter_label = get_string("leveling.modal.curve_exponent_label", lang)
            ter_default = str(curve["exponent"])
            self._ter_key = "exponent"
        elif ctype == "stepped":
            ter_label = get_string("leveling.modal.curve_tier_size_label", lang)
            ter_default = str(curve["tier_size"])
            self._ter_key = "tier_size"
        elif ctype == "s_curve":
            ter_label = get_string("leveling.modal.curve_midpoint_label", lang)
            ter_default = str(curve["midpoint"])
            self._ter_key = "midpoint"
        else:
            ter_label = get_string("leveling.modal.curve_steepness_label", lang)
            ter_default = str(curve["steepness"])
            self._ter_key = "steepness"

        self.ter_input = ui.TextInput(
            label=ter_label[:45],
            default=ter_default,
            required=True,
            max_length=12,
        )

        self.max_level_input = ui.TextInput(
            label=get_string("leveling.modal.curve_max_level_label", lang)[:45],
            default=str(curve["max_level"]),
            required=True,
            max_length=6,
        )
        self.add_item(self.base_input)
        self.add_item(self.sec_input)
        self.add_item(self.ter_input)
        self.add_item(self.max_level_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if self._is_custom:
            ok, cleaned_or_err = validate_custom_formula(self.formula_input.value)
            if not ok:
                await interaction.response.send_message(
                    view=template.error(
                        get_string("leveling.error.invalid_title", self.lang),
                        get_string("leveling.import.formula_invalid", self.lang, detail=cleaned_or_err),
                    ),
                    ephemeral=True,
                )
                return
            try:
                max_lvl = int(self.max_level_input.value.strip())
            except ValueError:
                await interaction.response.send_message(
                    view=template.error(
                        get_string("leveling.error.invalid_title", self.lang),
                        get_string("leveling.modal.invalid_number", self.lang),
                    ),
                    ephemeral=True,
                )
                return
            cfg = await get_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id)
            curve = normalize_curve_config(cfg.get("curve"))
            curve["type"] = "custom"
            curve["formula"] = cleaned_or_err
            curve["max_level"] = max_lvl
            cfg["curve"] = normalize_curve_config(curve)
            await save_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id, cfg)
            await self.parent_view.build()
            await interaction.response.edit_message(view=self.parent_view, allowed_mentions=discord.AllowedMentions.none())
            return

        try:
            base_val = int(self.base_input.value.strip())
            sec_val = float(self.sec_input.value.strip())
            ter_val = float(self.ter_input.value.strip())
            max_lvl = int(self.max_level_input.value.strip())
        except ValueError:
            await interaction.response.send_message(
                view=template.error(
                    get_string("leveling.error.invalid_title", self.lang),
                    get_string("leveling.modal.invalid_number", self.lang),
                ),
                ephemeral=True,
            )
            return

        cfg = await get_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id)
        curve = normalize_curve_config(cfg.get("curve"))
        curve["base"] = base_val
        curve[self._sec_key] = sec_val
        curve[self._ter_key] = ter_val
        curve["max_level"] = max_lvl
        cfg["curve"] = normalize_curve_config(curve)
        await save_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id, cfg)

        await self.parent_view.build()
        await interaction.response.edit_message(view=self.parent_view, allowed_mentions=discord.AllowedMentions.none())


class LevelingBulkXPConfirmView(ui.LayoutView):
    """Confirmation view showing a before/after preview before scaling all server XP."""

    def __init__(
        self,
        *,
        guild_id: int,
        user_id: int,
        store: LevelingStore,
        multiplier: float,
        offset: int,
        preview_lines: List[str],
        total_members: int,
        lang: str,
    ):
        super().__init__(timeout=120)
        self.guild_id = int(guild_id)
        self.user_id = int(user_id)
        self.store = store
        self.multiplier = float(multiplier)
        self.offset = int(offset)
        self.lang = lang

        offset_str = f"+{self.offset:,}" if self.offset > 0 else f"{self.offset:,}"
        body = get_string(
            "leveling.bulk_xp.confirm_desc",
            lang,
            multiplier=f"{self.multiplier:g}x",
            offset=offset_str,
            count=total_members,
            preview="\n".join(preview_lines) if preview_lines else "-",
        )

        confirm_btn = ui.Button(
            label=get_string("leveling.bulk_xp.confirm_btn", lang)[:80],
            style=discord.ButtonStyle.danger,
        )
        cancel_btn = ui.Button(
            label=get_string("leveling.import.cancel_btn", lang)[:80],
            style=discord.ButtonStyle.secondary,
        )

        async def _confirm(interaction: discord.Interaction):
            affected = await self.store.bulk_modify_xp(
                self.guild_id,
                multiplier=self.multiplier,
                offset=self.offset,
            )
            done = template.success(
                get_string("leveling.bulk_xp.done_title", self.lang),
                get_string(
                    "leveling.bulk_xp.done_desc",
                    self.lang,
                    count=affected,
                    multiplier=f"{self.multiplier:g}x",
                    offset=offset_str,
                ),
            )
            await interaction.response.edit_message(view=done, allowed_mentions=discord.AllowedMentions.none())

        async def _cancel(interaction: discord.Interaction):
            cancelled = template.warning(
                get_string("leveling.bulk_xp.cancelled_title", self.lang),
                get_string("leveling.bulk_xp.cancelled_desc", self.lang),
            )
            await interaction.response.edit_message(view=cancelled, allowed_mentions=discord.AllowedMentions.none())

        confirm_btn.callback = _confirm
        cancel_btn.callback = _cancel

        self.add_item(
            ui.Container(
                ui.TextDisplay(content=f"## {EMOJI_WARN} {get_string('leveling.bulk_xp.confirm_title', lang)}"),
                ui.Separator(visible=True),
                ui.TextDisplay(content=body),
                ui.ActionRow(confirm_btn, cancel_btn),
                accent_colour=discord.Color.orange(),
            )
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                view=template.error(
                    get_string("leveling.error.no_perm_title", self.lang),
                    get_string("leveling.error.not_your_menu", self.lang),
                ),
                ephemeral=True,
            )
            return False
        return True


class LevelingBulkXPModal(ui.Modal):
    """Modal for multiplying and/or offsetting XP for every member in the server."""

    def __init__(self, parent_view: "LevelingDashboardView", lang: str):
        super().__init__(title=get_string("leveling.bulk_xp.modal_title", lang)[:45])
        self.parent_view = parent_view
        self.lang = lang
        if hasattr(ui, "TextDisplay"):
            self.add_item(ui.TextDisplay(content=get_string("leveling.bulk_xp.modal_help", lang)))
        self.mult_input = ui.TextInput(
            label=get_string("leveling.bulk_xp.mult_label", lang)[:45],
            placeholder=get_string("leveling.bulk_xp.mult_placeholder", lang)[:100],
            default="1",
            required=True,
            max_length=12,
        )
        self.offset_input = ui.TextInput(
            label=get_string("leveling.bulk_xp.offset_label", lang)[:45],
            placeholder=get_string("leveling.bulk_xp.offset_placeholder", lang)[:100],
            default="0",
            required=False,
            max_length=12,
        )
        self.add_item(self.mult_input)
        self.add_item(self.offset_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw_mult = (self.mult_input.value or "").strip().lower().rstrip("x").replace(",", ".")
        raw_off = (self.offset_input.value or "0").strip().replace(",", "")
        try:
            mult = float(raw_mult)
            offset = int(raw_off) if raw_off else 0
            if not (0.0 <= mult <= 1000.0) or not (-100_000_000 <= offset <= 100_000_000):
                raise ValueError("out of range")
        except ValueError:
            await interaction.response.send_message(
                view=template.error(
                    get_string("leveling.error.invalid_title", self.lang),
                    get_string("leveling.bulk_xp.invalid_input", self.lang),
                ),
                ephemeral=True,
            )
            return

        if abs(mult - 1.0) < 1e-9 and offset == 0:
            await interaction.response.send_message(
                view=template.warning(
                    get_string("leveling.bulk_xp.noop_title", self.lang),
                    get_string("leveling.bulk_xp.noop_desc", self.lang),
                ),
                ephemeral=True,
            )
            return

        cog = self.parent_view.bot.get_cog("LevelingCog") if hasattr(self.parent_view.bot, "get_cog") else None
        store = getattr(cog, "store", None) or LevelingStore()
        cfg = await get_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id)
        curve = normalize_curve_config(cfg.get("curve"))
        top_entries, total_members = await store.get_leaderboard(self.parent_view.guild.id, limit=5, offset=0)

        preview_lines: List[str] = []
        for entry in top_entries:
            uid = entry["user_id"]
            old_xp = int(entry["xp"])
            new_xp = max(0, min(100_000_000, int(round(old_xp * mult + offset))))
            old_lvl, _, _ = level_from_xp(old_xp, curve)
            new_lvl, _, _ = level_from_xp(new_xp, curve)
            preview_lines.append(
                f"<@{uid}>: **{old_xp:,} XP** (Lvl {old_lvl}) → **{new_xp:,} XP** (Lvl {new_lvl})"
            )

        confirm_view = LevelingBulkXPConfirmView(
            guild_id=self.parent_view.guild.id,
            user_id=interaction.user.id,
            store=store,
            multiplier=mult,
            offset=offset,
            preview_lines=preview_lines,
            total_members=total_members,
            lang=self.lang,
        )
        await interaction.response.send_message(
            view=confirm_view,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class LevelingAntiSpamDupModal(ui.Modal):
    """Modal for editing duplicate message penalty parameters."""

    def __init__(self, parent_view: "LevelingDashboardView", config: Dict[str, Any], lang: str):
        super().__init__(title=get_string("leveling.modal.antispam_dup_title", lang)[:45])
        self.parent_view = parent_view
        self.lang = lang
        sp = normalize_antispam_config(config.get("anti_spam"))

        self.window_input = ui.TextInput(
            label=get_string("leveling.modal.dup_window_label", lang)[:45],
            default=str(sp["duplicate_window_seconds"]),
            required=True,
            max_length=6,
        )
        self.history_input = ui.TextInput(
            label=get_string("leveling.modal.dup_history_label", lang)[:45],
            default=str(sp["duplicate_history_size"]),
            required=True,
            max_length=4,
        )
        self.sim_input = ui.TextInput(
            label=get_string("leveling.modal.dup_sim_label", lang)[:45],
            default=str(sp["duplicate_similarity"]),
            required=True,
            max_length=6,
        )
        self.action_input = ui.TextInput(
            label=get_string("leveling.modal.penalty_action_label", lang)[:45],
            default=str(sp["duplicate_action"]),
            placeholder="reduce_xp | zero_xp | subtract_xp | extend_cooldown",
            required=True,
            max_length=20,
        )
        self.value_input = ui.TextInput(
            label=get_string("leveling.modal.penalty_value_label", lang)[:45],
            default=str(sp["duplicate_penalty_value"]),
            required=True,
            max_length=6,
        )
        for item in (self.window_input, self.history_input, self.sim_input, self.action_input, self.value_input):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            win = int(self.window_input.value.strip())
            hist = int(self.history_input.value.strip())
            sim = float(self.sim_input.value.strip())
            val = int(self.value_input.value.strip())
        except ValueError:
            await interaction.response.send_message(
                view=template.error(
                    get_string("leveling.error.invalid_title", self.lang),
                    get_string("leveling.modal.invalid_number", self.lang),
                ),
                ephemeral=True,
            )
            return

        action = self.action_input.value.strip().lower()
        if action not in PENALTY_ACTIONS:
            await interaction.response.send_message(
                view=template.error(
                    get_string("leveling.error.invalid_title", self.lang),
                    get_string("leveling.modal.invalid_action", self.lang),
                ),
                ephemeral=True,
            )
            return

        cfg = await get_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id)
        sp = normalize_antispam_config(cfg.get("anti_spam"))
        sp["duplicate_window_seconds"] = win
        sp["duplicate_history_size"] = hist
        sp["duplicate_similarity"] = sim
        sp["duplicate_action"] = action
        sp["duplicate_penalty_value"] = val
        cfg["anti_spam"] = normalize_antispam_config(sp)
        await save_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id, cfg)

        await self.parent_view.build()
        await interaction.response.edit_message(view=self.parent_view, allowed_mentions=discord.AllowedMentions.none())


class LevelingAntiSpamCharModal(ui.Modal):
    """Modal for editing character / symbol / caps spam penalty parameters."""

    def __init__(self, parent_view: "LevelingDashboardView", config: Dict[str, Any], lang: str):
        super().__init__(title=get_string("leveling.modal.antispam_char_title", lang)[:45])
        self.parent_view = parent_view
        self.lang = lang
        sp = normalize_antispam_config(config.get("anti_spam"))

        self.rep_input = ui.TextInput(
            label=get_string("leveling.modal.char_rep_label", lang)[:45],
            default=str(sp["max_repeated_chars"]),
            required=True,
            max_length=4,
        )
        self.uniq_input = ui.TextInput(
            label=get_string("leveling.modal.char_uniq_label", lang)[:45],
            default=str(sp["min_unique_ratio"]),
            required=True,
            max_length=6,
        )
        self.caps_input = ui.TextInput(
            label=get_string("leveling.modal.char_caps_label", lang)[:45],
            default=str(sp["max_caps_ratio"]),
            required=True,
            max_length=6,
        )
        self.action_input = ui.TextInput(
            label=get_string("leveling.modal.penalty_action_label", lang)[:45],
            default=str(sp["char_spam_action"]),
            placeholder="reduce_xp | zero_xp | subtract_xp | extend_cooldown",
            required=True,
            max_length=20,
        )
        self.value_input = ui.TextInput(
            label=get_string("leveling.modal.penalty_value_label", lang)[:45],
            default=str(sp["char_spam_penalty_value"]),
            required=True,
            max_length=6,
        )
        for item in (self.rep_input, self.uniq_input, self.caps_input, self.action_input, self.value_input):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            rep = int(self.rep_input.value.strip())
            uniq = float(self.uniq_input.value.strip())
            caps = float(self.caps_input.value.strip())
            val = int(self.value_input.value.strip())
        except ValueError:
            await interaction.response.send_message(
                view=template.error(
                    get_string("leveling.error.invalid_title", self.lang),
                    get_string("leveling.modal.invalid_number", self.lang),
                ),
                ephemeral=True,
            )
            return

        action = self.action_input.value.strip().lower()
        if action not in PENALTY_ACTIONS:
            await interaction.response.send_message(
                view=template.error(
                    get_string("leveling.error.invalid_title", self.lang),
                    get_string("leveling.modal.invalid_action", self.lang),
                ),
                ephemeral=True,
            )
            return

        cfg = await get_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id)
        sp = normalize_antispam_config(cfg.get("anti_spam"))
        sp["max_repeated_chars"] = rep
        sp["min_unique_ratio"] = uniq
        sp["max_caps_ratio"] = caps
        sp["char_spam_action"] = action
        sp["char_spam_penalty_value"] = val
        cfg["anti_spam"] = normalize_antispam_config(sp)
        await save_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id, cfg)

        await self.parent_view.build()
        await interaction.response.edit_message(view=self.parent_view, allowed_mentions=discord.AllowedMentions.none())


class LevelingAntiSpamBurstModal(ui.Modal):
    """Modal for editing low-effort word count & cooldown-burst settings."""

    def __init__(self, parent_view: "LevelingDashboardView", config: Dict[str, Any], lang: str):
        super().__init__(title=get_string("leveling.modal.antispam_burst_title", lang)[:45])
        self.parent_view = parent_view
        self.lang = lang
        sp = normalize_antispam_config(config.get("anti_spam"))

        self.words_input = ui.TextInput(
            label=get_string("leveling.modal.min_words_label", lang)[:45],
            default=str(sp["min_word_count"]),
            required=True,
            max_length=4,
        )
        self.le_action_input = ui.TextInput(
            label=get_string("leveling.modal.penalty_action_label", lang)[:45],
            default=str(sp["low_effort_action"]),
            placeholder="reduce_xp | zero_xp | subtract_xp | extend_cooldown",
            required=True,
            max_length=20,
        )
        self.le_value_input = ui.TextInput(
            label=get_string("leveling.modal.penalty_value_label", lang)[:45],
            default=str(sp["low_effort_penalty_value"]),
            required=True,
            max_length=6,
        )
        self.burst_thresh_input = ui.TextInput(
            label=get_string("leveling.modal.burst_thresh_label", lang)[:45],
            default=str(sp["burst_threshold"]),
            required=True,
            max_length=4,
        )
        self.burst_cd_input = ui.TextInput(
            label=get_string("leveling.modal.burst_cd_label", lang)[:45],
            default=str(sp["burst_extra_cooldown"]),
            required=True,
            max_length=6,
        )
        for item in (
            self.words_input,
            self.le_action_input,
            self.le_value_input,
            self.burst_thresh_input,
            self.burst_cd_input,
        ):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            words = int(self.words_input.value.strip())
            le_val = int(self.le_value_input.value.strip())
            b_thresh = int(self.burst_thresh_input.value.strip())
            b_cd = int(self.burst_cd_input.value.strip())
        except ValueError:
            await interaction.response.send_message(
                view=template.error(
                    get_string("leveling.error.invalid_title", self.lang),
                    get_string("leveling.modal.invalid_number", self.lang),
                ),
                ephemeral=True,
            )
            return

        action = self.le_action_input.value.strip().lower()
        if action not in PENALTY_ACTIONS:
            await interaction.response.send_message(
                view=template.error(
                    get_string("leveling.error.invalid_title", self.lang),
                    get_string("leveling.modal.invalid_action", self.lang),
                ),
                ephemeral=True,
            )
            return

        cfg = await get_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id)
        sp = normalize_antispam_config(cfg.get("anti_spam"))
        sp["min_word_count"] = words
        sp["low_effort_action"] = action
        sp["low_effort_penalty_value"] = le_val
        sp["burst_threshold"] = b_thresh
        sp["burst_extra_cooldown"] = b_cd
        cfg["anti_spam"] = normalize_antispam_config(sp)
        await save_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id, cfg)

        await self.parent_view.build()
        await interaction.response.edit_message(view=self.parent_view, allowed_mentions=discord.AllowedMentions.none())


class LevelingVoiceModal(ui.Modal):
    """Modal for editing Voice Chat XP rate and minimum members."""

    def __init__(self, parent_view: "LevelingDashboardView", config: Dict[str, Any], lang: str):
        super().__init__(title=get_string("leveling.modal.voice_title", lang)[:45])
        self.parent_view = parent_view
        self.lang = lang

        self.xp_min_input = ui.TextInput(
            label=get_string("leveling.modal.voice_xp_label", lang)[:45],
            default=str(config["voice_xp_per_minute"]),
            required=True,
            max_length=5,
        )
        self.min_members_input = ui.TextInput(
            label=get_string("leveling.modal.voice_min_members_label", lang)[:45],
            default=str(config["voice_min_members"]),
            required=True,
            max_length=4,
        )
        self.add_item(self.xp_min_input)
        self.add_item(self.min_members_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            vc_xp = int(self.xp_min_input.value.strip())
            min_m = int(self.min_members_input.value.strip())
        except ValueError:
            await interaction.response.send_message(
                view=template.error(
                    get_string("leveling.error.invalid_title", self.lang),
                    get_string("leveling.modal.invalid_number", self.lang),
                ),
                ephemeral=True,
            )
            return

        cfg = await get_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id)
        cfg["voice_xp_per_minute"] = vc_xp
        cfg["voice_min_members"] = min_m
        await save_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id, cfg)

        await self.parent_view.build()
        await interaction.response.edit_message(view=self.parent_view, allowed_mentions=discord.AllowedMentions.none())


class LevelingBonusesModal(ui.Modal):
    """Modal for editing attachment & long-message bonus multipliers."""

    def __init__(self, parent_view: "LevelingDashboardView", config: Dict[str, Any], lang: str):
        super().__init__(title=get_string("leveling.modal.bonuses_title", lang)[:45])
        self.parent_view = parent_view
        self.lang = lang

        self.att_mult_input = ui.TextInput(
            label=get_string("leveling.modal.att_mult_label", lang)[:45],
            default=str(config["attachment_bonus_multiplier"]),
            required=True,
            max_length=6,
        )
        self.long_thresh_input = ui.TextInput(
            label=get_string("leveling.modal.long_thresh_label", lang)[:45],
            default=str(config["long_message_threshold"]),
            required=True,
            max_length=6,
        )
        self.long_mult_input = ui.TextInput(
            label=get_string("leveling.modal.long_mult_label", lang)[:45],
            default=str(config["long_message_bonus_multiplier"]),
            required=True,
            max_length=6,
        )
        self.add_item(self.att_mult_input)
        self.add_item(self.long_thresh_input)
        self.add_item(self.long_mult_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            att_m = float(self.att_mult_input.value.strip())
            long_t = int(self.long_thresh_input.value.strip())
            long_m = float(self.long_mult_input.value.strip())
        except ValueError:
            await interaction.response.send_message(
                view=template.error(
                    get_string("leveling.error.invalid_title", self.lang),
                    get_string("leveling.modal.invalid_number", self.lang),
                ),
                ephemeral=True,
            )
            return

        cfg = await get_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id)
        cfg["attachment_bonus_multiplier"] = att_m
        cfg["long_message_threshold"] = long_t
        cfg["long_message_bonus_multiplier"] = long_m
        await save_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id, cfg)

        await self.parent_view.build()
        await interaction.response.edit_message(view=self.parent_view, allowed_mentions=discord.AllowedMentions.none())


class LevelingDecayModal(ui.Modal):
    """Modal for editing inactivity XP decay parameters."""

    def __init__(self, parent_view: "LevelingDashboardView", config: Dict[str, Any], lang: str):
        super().__init__(title=get_string("leveling.modal.decay_title", lang)[:45])
        self.parent_view = parent_view
        self.lang = lang

        self.days_input = ui.TextInput(
            label=get_string("leveling.modal.decay_days_label", lang)[:45],
            default=str(config["decay_inactive_days"]),
            required=True,
            max_length=5,
        )
        self.mode_input = ui.TextInput(
            label=get_string("leveling.modal.decay_mode_label", lang)[:45],
            default=str(config["decay_mode"]),
            placeholder="percent | flat",
            required=True,
            max_length=10,
        )
        self.amount_input = ui.TextInput(
            label=get_string("leveling.modal.decay_amount_label", lang)[:45],
            default=str(config["decay_amount"]),
            required=True,
            max_length=10,
        )
        self.min_xp_input = ui.TextInput(
            label=get_string("leveling.modal.decay_min_xp_label", lang)[:45],
            default=str(config["decay_min_xp"]),
            required=True,
            max_length=10,
        )
        for item in (self.days_input, self.mode_input, self.amount_input, self.min_xp_input):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            days = int(self.days_input.value.strip())
            amt = float(self.amount_input.value.strip())
            min_xp = int(self.min_xp_input.value.strip())
        except ValueError:
            await interaction.response.send_message(
                view=template.error(
                    get_string("leveling.error.invalid_title", self.lang),
                    get_string("leveling.modal.invalid_number", self.lang),
                ),
                ephemeral=True,
            )
            return

        dmode = self.mode_input.value.strip().lower()
        if dmode not in DECAY_MODES:
            dmode = "percent"

        cfg = await get_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id)
        cfg["decay_inactive_days"] = days
        cfg["decay_mode"] = dmode
        cfg["decay_amount"] = amt
        cfg["decay_min_xp"] = min_xp
        await save_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id, cfg)

        await self.parent_view.build()
        await interaction.response.edit_message(view=self.parent_view, allowed_mentions=discord.AllowedMentions.none())


# ---------------------------------------------------------------------------
# Multi-Tab Components V2 Dashboard
# ---------------------------------------------------------------------------

class LevelingDashboardView(ui.LayoutView):
    """Rich multi-tab Components V2 settings panel for /dashboard and /leveling settings."""

    TABS: Tuple[str, ...] = (
        "general",
        "curve",
        "antispam",
        "voice",
        "multipliers",
        "announcements",
        "rewards",
        "ignores",
    )
    GLOBAL_MULT_OPTIONS: Tuple[float, ...] = (0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 2.5, 3.0, 5.0)
    TARGET_MULT_OPTIONS: Tuple[float, ...] = (0.5, 0.75, 1.25, 1.5, 2.0, 2.5, 3.0, 5.0)

    def __init__(
        self,
        bot: commands.Bot,
        server_settings,
        guild: discord.Guild,
        user: discord.abc.User,
        active_tab: str = "general",
        from_dashboard: bool = False,
        lang: Optional[str] = None,
    ):
        super().__init__(timeout=None)
        self.bot = bot
        self.server_settings = server_settings
        self.guild = guild
        self.user = user
        self.active_tab = active_tab if active_tab in self.TABS else "general"
        self.from_dashboard = from_dashboard
        self._lang: Optional[str] = lang
        self._selected_mult_role_id: Optional[int] = None
        self._selected_mult_channel_id: Optional[int] = None
        self._selected_reward_role_id: Optional[int] = None

    async def _resolve_lang(self, interaction: Optional[discord.Interaction] = None) -> str:
        if interaction is not None:
            self._lang = await resolve_locale(interaction)
            return self._lang
        if self._lang:
            return self._lang
        member = (
            self.guild.get_member(self.user.id)
            if hasattr(self.guild, "get_member")
            else None
        )
        self._lang = await resolve_locale(member or self.user)
        return self._lang

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        lang = await resolve_locale(interaction)
        self._lang = lang
        if interaction.user.id != self.user.id:
            await interaction.response.send_message(
                view=template.error(
                    get_string("leveling.error.no_perm_title", lang),
                    get_string("leveling.error.not_your_menu", lang),
                ),
                ephemeral=True,
            )
            return False
        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message(
                view=template.error(
                    get_string("leveling.error.no_perm_title", lang),
                    get_string("leveling.error.manage_guild_required", lang),
                ),
                ephemeral=True,
            )
            return False
        return True

    def _announce_mode_label(self, mode: str, lang: str) -> str:
        mapping = {
            "off": "leveling.settings.announce_mode_disabled",
            "current": "leveling.settings.announce_mode_current",
            "channel": "leveling.settings.announce_mode_custom",
            "dm": "leveling.settings.announce_mode_dm",
        }
        return get_string(mapping.get(mode, "leveling.settings.announce_mode_current"), lang)

    def _on_off_label(self, val: bool, lang: str) -> str:
        return get_string("leveling.dashboard.on_short" if val else "leveling.dashboard.off_short", lang)[:80]

    def _format_cooldown(self, seconds: int, lang: str) -> str:
        if int(seconds) <= 0:
            return get_string("leveling.dashboard.off_word", lang)
        return f"{int(seconds)}s"

    def _format_min_length(self, length: int, lang: str) -> str:
        if int(length) <= 0:
            return get_string("leveling.dashboard.any_length", lang)
        return get_string("leveling.dashboard.min_chars_fmt", lang, count=int(length))

    def _build_tab_rows(self, lang: str) -> List[ui.ActionRow]:
        tab_labels = {
            "general": get_string("leveling.dashboard.tab_general", lang),
            "curve": get_string("leveling.dashboard.tab_curve", lang),
            "antispam": get_string("leveling.dashboard.tab_antispam", lang),
            "voice": get_string("leveling.dashboard.tab_voice", lang),
            "multipliers": get_string("leveling.dashboard.tab_multipliers", lang),
            "announcements": get_string("leveling.dashboard.tab_announcements", lang),
            "rewards": get_string("leveling.dashboard.tab_rewards", lang),
            "ignores": get_string("leveling.dashboard.tab_ignores", lang),
        }
        tab_emojis = {
            "curve": EMOJI_XP_CURVE,
            "antispam": EMOJI_ANTI_SPAM,
            "voice": EMOJI_VOICE_MIC,
        }
        options = [
            discord.SelectOption(
                label=tab_labels[tab_id][:100],
                value=tab_id,
                emoji=tab_emojis.get(tab_id),
                default=(self.active_tab == tab_id),
            )
            for tab_id in self.TABS
        ]
        tab_select = ui.Select(
            placeholder=tab_labels.get(self.active_tab, tab_labels["general"])[:100],
            options=options,
            min_values=1,
            max_values=1,
        )

        async def _switch(interaction: discord.Interaction):
            self.active_tab = tab_select.values[0]
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        tab_select.callback = _switch
        return [ui.ActionRow(tab_select)]

    def _make_toggle_section(self, title: str, desc: str, enabled: bool, lang: str, field: str) -> ui.Section:
        btn = ui.Button(
            label=self._on_off_label(enabled, lang),
            style=discord.ButtonStyle.success if enabled else discord.ButtonStyle.secondary,
        )

        async def _toggle_cb(interaction: discord.Interaction, target_field: str = field):
            cur = await get_leveling_config(self.server_settings, self.guild.id)
            cur[target_field] = not bool(cur[target_field])
            await save_leveling_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        btn.callback = _toggle_cb
        return ui.Section(
            ui.TextDisplay(content=f"**{title}**\n-# {desc}"),
            accessory=btn,
        )

    def _make_nested_toggle_section(
        self,
        title: str,
        desc: str,
        enabled: bool,
        lang: str,
        section_key: str,
        field: str,
    ) -> ui.Section:
        btn = ui.Button(
            label=self._on_off_label(enabled, lang),
            style=discord.ButtonStyle.success if enabled else discord.ButtonStyle.secondary,
        )

        async def _toggle_cb(
            interaction: discord.Interaction,
            s_key: str = section_key,
            t_field: str = field,
        ):
            cur = await get_leveling_config(self.server_settings, self.guild.id)
            nested = dict(cur.get(s_key) or {})
            nested[t_field] = not bool(nested.get(t_field, False))
            cur[s_key] = nested
            await save_leveling_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        btn.callback = _toggle_cb
        return ui.Section(
            ui.TextDisplay(content=f"**{title}**\n-# {desc}"),
            accessory=btn,
        )

    def _make_edit_section(self, title: str, desc: str, lang: str, callback) -> ui.Section:
        btn = ui.Button(
            label=get_string("leveling.dashboard.edit_btn", lang)[:80],
            style=discord.ButtonStyle.secondary,
        )
        btn.callback = callback
        return ui.Section(
            ui.TextDisplay(content=f"**{title}**\n-# {desc}"),
            accessory=btn,
        )

    def _build_tab_curve(self, items: List[Any], cfg: Dict[str, Any], lang: str) -> None:
        curve = normalize_curve_config(cfg.get("curve"))
        ctype = curve["type"]
        formula = format_curve_formula(curve)
        max_lvl = int(curve.get("max_level", 0))
        cap_str = (
            get_string("leveling.curve.cap_label", lang, max_level=max_lvl)
            if max_lvl > 0
            else get_string("leveling.curve.no_cap", lang)
        )
        sample = ", ".join(
            f"L{m}: {total_xp_for_level(m, curve):,} XP" for m in (1, 5, 10, 25)
        )
        items.append(
            ui.TextDisplay(
                content=get_string(
                    "leveling.dashboard.curve_summary",
                    lang,
                    curve=get_string(f"leveling.curve.type_{ctype}", lang),
                    formula=formula,
                    cap=cap_str,
                    sample=sample,
                )
            )
        )

        # Curve type selector
        options = [
            discord.SelectOption(
                label=get_string(f"leveling.curve.type_{t}", lang)[:100],
                value=t,
                description=get_string(f"leveling.curve.desc_{t}", lang)[:100],
                default=(t == ctype),
            )
            for t in CURVE_TYPES
        ]
        curve_sel = ui.Select(
            placeholder=get_string("leveling.dashboard.curve_select_placeholder", lang)[:150],
            options=options,
        )

        async def _on_curve_select(interaction: discord.Interaction):
            chosen = curve_sel.values[0]
            cur = await get_leveling_config(self.server_settings, self.guild.id)
            cur["curve"]["type"] = chosen
            await save_leveling_config(self.server_settings, self.guild.id, cur)
            if chosen == "custom":
                await interaction.response.send_modal(LevelingCurveModal(self, cur, lang))
                return
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        curve_sel.callback = _on_curve_select
        items.append(ui.ActionRow(curve_sel))

        edit_btn = ui.Button(
            label=get_string("leveling.dashboard.curve_edit_btn", lang)[:80],
            style=discord.ButtonStyle.secondary,
        )
        preview_btn = ui.Button(
            label=get_string("leveling.dashboard.curve_preview_btn", lang)[:80],
            style=discord.ButtonStyle.primary,
        )
        bulk_xp_btn = ui.Button(
            label=get_string("leveling.bulk_xp.btn_label", lang)[:80],
            style=discord.ButtonStyle.danger,
        )

        async def _edit_curve(interaction: discord.Interaction):
            cur = await get_leveling_config(self.server_settings, self.guild.id)
            await interaction.response.send_modal(LevelingCurveModal(self, cur, lang))

        async def _bulk_edit_xp(interaction: discord.Interaction):
            await interaction.response.send_modal(LevelingBulkXPModal(self, lang))

        async def _preview_curve(interaction: discord.Interaction):
            await interaction.response.defer(ephemeral=True)
            cur = await get_leveling_config(self.server_settings, self.guild.id)
            c_cfg = normalize_curve_config(cur.get("curve"))
            c_label = get_string(f"leveling.curve.type_{c_cfg['type']}", lang)
            m_lvl = int(c_cfg.get("max_level", 0))
            m_label = (
                get_string("leveling.curve.cap_label", lang, max_level=m_lvl)
                if m_lvl > 0
                else get_string("leveling.curve.no_cap", lang)
            )
            png_bytes = await render_curve_preview_png(
                c_cfg,
                title=get_string("leveling.curve.preview_title", lang),
                curve_label=c_label,
                per_level_label=get_string("leveling.curve.chart_per_level", lang),
                cumulative_label=get_string("leveling.curve.chart_cumulative", lang),
                milestones_label=get_string("leveling.curve.milestones", lang),
                max_level_label=m_label,
                accent_color=cur.get("card_accent_color", DEFAULT_ACCENT_COLOR),
            )
            file = discord.File(io.BytesIO(png_bytes), filename="xp_curve_preview.png")
            p_view = template.message(
                title=get_string("leveling.curve.preview_title", lang),
                message=get_string(
                    "leveling.curve.preview_desc",
                    lang,
                    curve=c_label,
                    formula=format_curve_formula(c_cfg),
                ),
            )
            await interaction.followup.send(view=p_view, file=file, ephemeral=True)

        edit_btn.callback = _edit_curve
        preview_btn.callback = _preview_curve
        bulk_xp_btn.callback = _bulk_edit_xp
        items.append(ui.ActionRow(edit_btn, preview_btn, bulk_xp_btn))

    def _build_tab_antispam(self, items: List[Any], cfg: Dict[str, Any], lang: str) -> None:
        sp = normalize_antispam_config(cfg.get("anti_spam"))
        items.append(
            self._make_nested_toggle_section(
                get_string("leveling.dashboard.antispam_master_label", lang),
                get_string("leveling.dashboard.antispam_master_desc", lang),
                sp["enabled"],
                lang,
                "anti_spam",
                "enabled",
            )
        )
        items.append(
            self._make_nested_toggle_section(
                get_string("leveling.dashboard.antispam_dup_label", lang),
                get_string(
                    "leveling.dashboard.antispam_dup_desc",
                    lang,
                    window=sp["duplicate_window_seconds"],
                    sim=int(round(sp["duplicate_similarity"] * 100)),
                    action=sp["duplicate_action"],
                    val=sp["duplicate_penalty_value"],
                ),
                sp["duplicate_enabled"],
                lang,
                "anti_spam",
                "duplicate_enabled",
            )
        )
        items.append(
            self._make_nested_toggle_section(
                get_string("leveling.dashboard.antispam_char_label", lang),
                get_string(
                    "leveling.dashboard.antispam_char_desc",
                    lang,
                    rep=sp["max_repeated_chars"],
                    uniq=int(round(sp["min_unique_ratio"] * 100)),
                    caps=int(round(sp["max_caps_ratio"] * 100)),
                    action=sp["char_spam_action"],
                    val=sp["char_spam_penalty_value"],
                ),
                sp["char_spam_enabled"],
                lang,
                "anti_spam",
                "char_spam_enabled",
            )
        )
        items.append(
            self._make_nested_toggle_section(
                get_string("leveling.dashboard.antispam_low_effort_label", lang),
                get_string(
                    "leveling.dashboard.antispam_low_effort_desc",
                    lang,
                    words=sp["min_word_count"],
                    action=sp["low_effort_action"],
                    val=sp["low_effort_penalty_value"],
                ),
                sp["low_effort_enabled"],
                lang,
                "anti_spam",
                "low_effort_enabled",
            )
        )
        items.append(
            self._make_nested_toggle_section(
                get_string("leveling.dashboard.antispam_burst_label", lang),
                get_string(
                    "leveling.dashboard.antispam_burst_desc",
                    lang,
                    thresh=sp["burst_threshold"],
                    extra=sp["burst_extra_cooldown"],
                ),
                sp["burst_enabled"],
                lang,
                "anti_spam",
                "burst_enabled",
            )
        )

        dup_btn = ui.Button(
            label=get_string("leveling.dashboard.antispam_edit_dup_btn", lang)[:80],
            style=discord.ButtonStyle.secondary,
        )
        char_btn = ui.Button(
            label=get_string("leveling.dashboard.antispam_edit_char_btn", lang)[:80],
            style=discord.ButtonStyle.secondary,
        )
        burst_btn = ui.Button(
            label=get_string("leveling.dashboard.antispam_edit_burst_btn", lang)[:80],
            style=discord.ButtonStyle.secondary,
        )

        async def _edit_dup(interaction: discord.Interaction):
            cur = await get_leveling_config(self.server_settings, self.guild.id)
            await interaction.response.send_modal(LevelingAntiSpamDupModal(self, cur, lang))

        async def _edit_char(interaction: discord.Interaction):
            cur = await get_leveling_config(self.server_settings, self.guild.id)
            await interaction.response.send_modal(LevelingAntiSpamCharModal(self, cur, lang))

        async def _edit_burst(interaction: discord.Interaction):
            cur = await get_leveling_config(self.server_settings, self.guild.id)
            await interaction.response.send_modal(LevelingAntiSpamBurstModal(self, cur, lang))

        dup_btn.callback = _edit_dup
        char_btn.callback = _edit_char
        burst_btn.callback = _edit_burst
        items.append(ui.ActionRow(dup_btn, char_btn, burst_btn))

    def _build_tab_voice(self, items: List[Any], cfg: Dict[str, Any], lang: str) -> None:
        items.append(
            self._make_toggle_section(
                get_string("leveling.dashboard.voice_enabled_label", lang),
                get_string(
                    "leveling.dashboard.voice_enabled_desc",
                    lang,
                    xp=cfg["voice_xp_per_minute"],
                    min_members=cfg["voice_min_members"],
                ),
                cfg["voice_enabled"],
                lang,
                "voice_enabled",
            )
        )
        items.append(
            self._make_toggle_section(
                get_string("leveling.dashboard.voice_ignore_muted_label", lang),
                get_string("leveling.dashboard.voice_ignore_muted_desc", lang),
                cfg["voice_ignore_muted"],
                lang,
                "voice_ignore_muted",
            )
        )
        items.append(
            self._make_toggle_section(
                get_string("leveling.dashboard.voice_ignore_deafened_label", lang),
                get_string("leveling.dashboard.voice_ignore_deafened_desc", lang),
                cfg["voice_ignore_deafened"],
                lang,
                "voice_ignore_deafened",
            )
        )
        items.append(
            self._make_toggle_section(
                get_string("leveling.dashboard.allow_threads_label", lang),
                get_string("leveling.dashboard.allow_threads_desc", lang),
                cfg["allow_threads"],
                lang,
                "allow_threads",
            )
        )
        items.append(
            self._make_toggle_section(
                get_string("leveling.dashboard.allow_forums_label", lang),
                get_string("leveling.dashboard.allow_forums_desc", lang),
                cfg["allow_forums"],
                lang,
                "allow_forums",
            )
        )

        voice_btn = ui.Button(
            label=get_string("leveling.dashboard.voice_edit_btn", lang)[:80],
            style=discord.ButtonStyle.secondary,
        )
        bonus_btn = ui.Button(
            label=get_string("leveling.dashboard.bonuses_edit_btn", lang)[:80],
            style=discord.ButtonStyle.secondary,
        )
        afk_btn = ui.Button(
            label=get_string(
                "leveling.dashboard.voice_afk_btn",
                lang,
                state=self._on_off_label(cfg["voice_ignore_afk"], lang),
            )[:80],
            style=discord.ButtonStyle.success if cfg["voice_ignore_afk"] else discord.ButtonStyle.secondary,
        )

        async def _edit_voice(interaction: discord.Interaction):
            cur = await get_leveling_config(self.server_settings, self.guild.id)
            await interaction.response.send_modal(LevelingVoiceModal(self, cur, lang))

        async def _edit_bonuses(interaction: discord.Interaction):
            cur = await get_leveling_config(self.server_settings, self.guild.id)
            await interaction.response.send_modal(LevelingBonusesModal(self, cur, lang))

        async def _toggle_afk(interaction: discord.Interaction):
            cur = await get_leveling_config(self.server_settings, self.guild.id)
            cur["voice_ignore_afk"] = not bool(cur["voice_ignore_afk"])
            await save_leveling_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        voice_btn.callback = _edit_voice
        bonus_btn.callback = _edit_bonuses
        afk_btn.callback = _toggle_afk
        items.append(ui.ActionRow(voice_btn, bonus_btn, afk_btn))

    def _build_tab_general(self, items: List[Any], cfg: Dict[str, Any], lang: str) -> None:
        xp_desc = get_string(
            "leveling.dashboard.xp_range_desc",
            lang,
            xp_min=cfg["xp_min"],
            xp_max=cfg["xp_max"],
            cooldown=self._format_cooldown(cfg["cooldown_seconds"], lang),
            min_length=self._format_min_length(cfg["min_message_length"], lang),
        )

        async def _edit_xp(interaction: discord.Interaction):
            cur = await get_leveling_config(self.server_settings, self.guild.id)
            await interaction.response.send_modal(LevelingXPModal(self, cur, lang))

        items.append(
            self._make_edit_section(
                get_string("leveling.dashboard.xp_range_label", lang),
                xp_desc,
                lang,
                _edit_xp,
            )
        )
        items.append(
            self._make_toggle_section(
                get_string("leveling.dashboard.ignore_commands_label", lang),
                get_string("leveling.dashboard.ignore_commands_desc", lang),
                cfg["ignore_commands"],
                lang,
                "ignore_commands",
            )
        )
        items.append(
            self._make_toggle_section(
                get_string("leveling.dashboard.reset_on_leave_label", lang),
                get_string("leveling.dashboard.reset_on_leave_desc", lang),
                cfg["reset_on_leave"],
                lang,
                "reset_on_leave",
            )
        )

        # Global XP Multiplier native select
        items.append(
            ui.TextDisplay(
                content=(
                    f"**{get_string('leveling.dashboard.global_mult_label', lang)}**\n"
                    f"-# {get_string('leveling.dashboard.global_mult_desc', lang)}"
                )
            )
        )
        cur_mult = round(float(cfg["global_multiplier"]), 2)
        mult_select = ui.Select(
            placeholder=get_string("leveling.dashboard.global_mult_placeholder", lang)[:100],
            min_values=1,
            max_values=1,
        )
        for val in self.GLOBAL_MULT_OPTIONS:
            mult_select.add_option(
                label=f"{val:g}x",
                value=str(val),
                default=(abs(cur_mult - val) < 0.01),
            )

        async def _global_mult_cb(interaction: discord.Interaction):
            cur = await get_leveling_config(self.server_settings, self.guild.id)
            cur["global_multiplier"] = round(float(mult_select.values[0]), 2)
            await save_leveling_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        mult_select.callback = _global_mult_cb
        items.append(ui.ActionRow(mult_select))

        # Periodic Leaderboards & Top.gg Voter Boost
        items.append(ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
        items.append(
            self._make_toggle_section(
                get_string("leveling.dashboard.track_weekly_label", lang),
                get_string("leveling.dashboard.track_weekly_desc", lang),
                cfg["track_weekly"],
                lang,
                "track_weekly",
            )
        )
        items.append(
            self._make_toggle_section(
                get_string("leveling.dashboard.track_monthly_label", lang),
                get_string("leveling.dashboard.track_monthly_desc", lang),
                cfg["track_monthly"],
                lang,
                "track_monthly",
            )
        )

    def _build_tab_multipliers(self, items: List[Any], cfg: Dict[str, Any], lang: str) -> None:
        none_txt = get_string("leveling.settings.roles_none", lang)
        role_mult_str = (
            ", ".join(f"<@&{k}> -> `{v:g}x`" for k, v in cfg["role_multipliers"].items())
            if cfg["role_multipliers"]
            else none_txt
        )
        ch_mult_str = (
            ", ".join(f"<#{k}> -> `{v:g}x`" for k, v in cfg["channel_multipliers"].items())
            if cfg["channel_multipliers"]
            else none_txt
        )
        items.append(
            ui.TextDisplay(
                content=get_string(
                    "leveling.dashboard.multipliers_summary",
                    lang,
                    role_mults=role_mult_str,
                    channel_mults=ch_mult_str,
                )
            )
        )

        # Interactive Role Multiplier Picker (2-step flow)
        selected_role_obj = (
            self.guild.get_role(int(self._selected_mult_role_id))
            if self._selected_mult_role_id and hasattr(self.guild, "get_role")
            else None
        )
        selected_role_name = (
            f"@{selected_role_obj.name}"
            if selected_role_obj is not None and getattr(selected_role_obj, "name", None)
            else None
        )
        items.append(
            ui.TextDisplay(
                content=(
                    f"**{get_string('leveling.dashboard.role_mult_picker_label', lang)}**\n"
                    f"-# {get_string('leveling.dashboard.role_mult_steps_desc', lang)}"
                )
            )
        )
        role_select = ui.RoleSelect(
            placeholder=get_string("leveling.dashboard.role_mult_select_placeholder", lang)[:100],
            min_values=0,
            max_values=1,
        )
        if self._selected_mult_role_id:
            role_select.default_values = [discord.Object(id=int(self._selected_mult_role_id))]

        async def _pick_role_cb(interaction: discord.Interaction):
            self._selected_mult_role_id = int(role_select.values[0].id) if role_select.values else None
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        role_select.callback = _pick_role_cb
        items.append(ui.ActionRow(role_select))

        cur_role_mult = (
            cfg["role_multipliers"].get(str(self._selected_mult_role_id))
            if self._selected_mult_role_id
            else None
        )
        if self._selected_mult_role_id:
            role_mult_placeholder = (
                get_string("leveling.dashboard.mult_value_for_target", lang, target=selected_role_name)
                if selected_role_name
                else get_string("leveling.dashboard.mult_value_placeholder", lang)
            )
        else:
            role_mult_placeholder = get_string("leveling.dashboard.pick_role_first_placeholder", lang)

        role_mult_select = ui.Select(
            placeholder=role_mult_placeholder[:100],
            min_values=1,
            max_values=1,
            disabled=(self._selected_mult_role_id is None),
        )
        for val in self.TARGET_MULT_OPTIONS:
            role_mult_select.add_option(
                label=f"{val:g}x",
                value=str(val),
                default=(cur_role_mult is not None and abs(float(cur_role_mult) - val) < 0.01),
            )
        role_mult_select.add_option(
            label=get_string("leveling.dashboard.remove_multiplier_option", lang)[:100],
            value="remove",
        )

        async def _set_role_mult_cb(interaction: discord.Interaction):
            if not self._selected_mult_role_id:
                await interaction.response.defer()
                return
            cur = await get_leveling_config(self.server_settings, self.guild.id)
            choice = role_mult_select.values[0]
            key = str(self._selected_mult_role_id)
            if choice == "remove":
                cur["role_multipliers"].pop(key, None)
            else:
                cur["role_multipliers"][key] = round(float(choice), 2)
            await save_leveling_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        role_mult_select.callback = _set_role_mult_cb
        items.append(ui.ActionRow(role_mult_select))

        # Interactive Channel Multiplier Picker (2-step flow)
        selected_ch_obj = (
            self.guild.get_channel(int(self._selected_mult_channel_id))
            if self._selected_mult_channel_id and hasattr(self.guild, "get_channel")
            else None
        )
        selected_ch_name = (
            f"#{selected_ch_obj.name}"
            if selected_ch_obj is not None and getattr(selected_ch_obj, "name", None)
            else None
        )
        items.append(
            ui.TextDisplay(
                content=(
                    f"**{get_string('leveling.dashboard.channel_mult_picker_label', lang)}**\n"
                    f"-# {get_string('leveling.dashboard.channel_mult_steps_desc', lang)}"
                )
            )
        )
        if hasattr(ui, "ChannelSelect"):
            ch_select = ui.ChannelSelect(
                placeholder=get_string("leveling.dashboard.channel_mult_select_placeholder", lang)[:100],
                channel_types=[discord.ChannelType.text],
                min_values=0,
                max_values=1,
            )
            if self._selected_mult_channel_id:
                ch_select.default_values = [discord.Object(id=int(self._selected_mult_channel_id))]

            async def _pick_ch_cb(interaction: discord.Interaction):
                self._selected_mult_channel_id = int(ch_select.values[0].id) if ch_select.values else None
                await self.build()
                await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

            ch_select.callback = _pick_ch_cb
            items.append(ui.ActionRow(ch_select))

        cur_ch_mult = (
            cfg["channel_multipliers"].get(str(self._selected_mult_channel_id))
            if self._selected_mult_channel_id
            else None
        )
        if self._selected_mult_channel_id:
            ch_mult_placeholder = (
                get_string("leveling.dashboard.mult_value_for_target", lang, target=selected_ch_name)
                if selected_ch_name
                else get_string("leveling.dashboard.mult_value_placeholder", lang)
            )
        else:
            ch_mult_placeholder = get_string("leveling.dashboard.pick_channel_first_placeholder", lang)

        ch_mult_select = ui.Select(
            placeholder=ch_mult_placeholder[:100],
            min_values=1,
            max_values=1,
            disabled=(self._selected_mult_channel_id is None),
        )
        for val in self.TARGET_MULT_OPTIONS:
            ch_mult_select.add_option(
                label=f"{val:g}x",
                value=str(val),
                default=(cur_ch_mult is not None and abs(float(cur_ch_mult) - val) < 0.01),
            )
        ch_mult_select.add_option(
            label=get_string("leveling.dashboard.remove_multiplier_option", lang)[:100],
            value="remove",
        )

        async def _set_ch_mult_cb(interaction: discord.Interaction):
            if not self._selected_mult_channel_id:
                await interaction.response.defer()
                return
            cur = await get_leveling_config(self.server_settings, self.guild.id)
            choice = ch_mult_select.values[0]
            key = str(self._selected_mult_channel_id)
            if choice == "remove":
                cur["channel_multipliers"].pop(key, None)
            else:
                cur["channel_multipliers"][key] = round(float(choice), 2)
            await save_leveling_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        ch_mult_select.callback = _set_ch_mult_cb
        items.append(ui.ActionRow(ch_mult_select))

    def _build_tab_announcements(self, items: List[Any], cfg: Dict[str, Any], lang: str) -> None:
        # Announce Mode native select
        items.append(
            ui.TextDisplay(
                content=(
                    f"**{get_string('leveling.dashboard.announce_mode_label', lang)}**\n"
                    f"-# {get_string('leveling.dashboard.announce_mode_desc', lang)}"
                )
            )
        )
        mode_select = ui.Select(
            placeholder=get_string("leveling.dashboard.announce_mode_placeholder", lang)[:100],
            min_values=1,
            max_values=1,
        )
        for mode in ANNOUNCE_MODES:
            mode_select.add_option(
                label=self._announce_mode_label(mode, lang)[:100],
                value=mode,
                default=(cfg["announce_mode"] == mode),
            )

        async def _mode_cb(interaction: discord.Interaction):
            cur = await get_leveling_config(self.server_settings, self.guild.id)
            cur["announce_mode"] = mode_select.values[0]
            await save_leveling_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        mode_select.callback = _mode_cb
        items.append(ui.ActionRow(mode_select))

        # Announce Channel native ChannelSelect
        items.append(
            ui.TextDisplay(
                content=(
                    f"**{get_string('leveling.dashboard.announce_channel_label', lang)}**\n"
                    f"-# {get_string('leveling.dashboard.announce_channel_desc', lang)}"
                )
            )
        )
        if hasattr(ui, "ChannelSelect"):
            ch_select = ui.ChannelSelect(
                placeholder=get_string("leveling.dashboard.announce_channel_placeholder", lang)[:100],
                channel_types=[discord.ChannelType.text],
                min_values=0,
                max_values=1,
            )
            if cfg["announce_channel_id"]:
                ch_select.default_values = [discord.Object(id=int(cfg["announce_channel_id"]))]

            async def _ch_cb(interaction: discord.Interaction):
                cur = await get_leveling_config(self.server_settings, self.guild.id)
                cur["announce_channel_id"] = int(ch_select.values[0].id) if ch_select.values else None
                await save_leveling_config(self.server_settings, self.guild.id, cur)
                await self.build()
                await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

            ch_select.callback = _ch_cb
            items.append(ui.ActionRow(ch_select))

        # Level-Up Card & Separate Role Reward Card summary + ActionRow
        card_parts: List[str] = []
        if cfg.get("level_up_title"):
            card_parts.append(f"{get_string('leveling.dashboard.card_part_title', lang)}: {cfg['level_up_title'][:25]}")
        if cfg.get("level_up_message"):
            card_parts.append(cfg["level_up_message"][:40])
        if cfg.get("level_up_footer"):
            card_parts.append(f"{get_string('leveling.dashboard.card_part_footer', lang)}: {cfg['level_up_footer'][:20]}")
        if cfg.get("level_up_image_url"):
            card_parts.append(get_string("leveling.dashboard.card_part_image_set", lang))
        tpl_preview = (
            " • ".join(card_parts)[:95]
            if card_parts
            else get_string("leveling.dashboard.template_default", lang)
        )

        reward_parts: List[str] = []
        if cfg.get("reward_level_up_title"):
            reward_parts.append(
                f"{get_string('leveling.dashboard.card_part_title', lang)}: {cfg['reward_level_up_title'][:25]}"
            )
        if cfg.get("reward_level_up_message"):
            reward_parts.append(cfg["reward_level_up_message"][:40])
        if cfg.get("reward_level_up_footer"):
            reward_parts.append(
                f"{get_string('leveling.dashboard.card_part_footer', lang)}: {cfg['reward_level_up_footer'][:20]}"
            )
        if cfg.get("reward_level_up_image_url"):
            reward_parts.append(get_string("leveling.dashboard.card_part_image_set", lang))
        reward_preview = (
            " • ".join(reward_parts)[:95]
            if reward_parts
            else get_string("leveling.dashboard.reward_card_default", lang)
        )

        items.append(
            ui.TextDisplay(
                content=(
                    f"**{get_string('leveling.dashboard.custom_message_label', lang)}**\n"
                    f"-# {tpl_preview}\n"
                    f"**{get_string('leveling.dashboard.reward_card_label', lang)}**\n"
                    f"-# {reward_preview}"
                )
            )
        )

        edit_card_btn = ui.Button(
            label=get_string("leveling.dashboard.edit_card_btn", lang)[:80],
            style=discord.ButtonStyle.secondary,
        )

        async def _edit_tpl(interaction: discord.Interaction):
            cur = await get_leveling_config(self.server_settings, self.guild.id)
            await interaction.response.send_modal(LevelingAnnounceTemplateModal(self, cur, lang))

        edit_card_btn.callback = _edit_tpl

        edit_reward_btn = ui.Button(
            label=get_string("leveling.dashboard.edit_reward_card_btn", lang)[:80],
            style=discord.ButtonStyle.secondary,
        )

        async def _edit_reward_tpl(interaction: discord.Interaction):
            cur = await get_leveling_config(self.server_settings, self.guild.id)
            await interaction.response.send_modal(LevelingRewardCardModal(self, cur, lang))

        edit_reward_btn.callback = _edit_reward_tpl

        delete_secs = int(cfg.get("announce_delete_after_seconds", 0) or 0)
        delete_label = get_string(
            "leveling.dashboard.auto_delete_btn",
            lang,
            value=f"{delete_secs}s" if delete_secs > 0 else get_string("leveling.dashboard.off_word", lang),
        )[:80]
        delete_btn = ui.Button(label=delete_label, style=discord.ButtonStyle.secondary)

        async def _edit_delete_after(interaction: discord.Interaction):
            cur = await get_leveling_config(self.server_settings, self.guild.id)
            await interaction.response.send_modal(LevelingDeleteAfterModal(self, cur, lang))

        delete_btn.callback = _edit_delete_after

        preview_btn = ui.Button(
            label=get_string("leveling.dashboard.preview_card_btn", lang)[:80],
            style=discord.ButtonStyle.primary,
        )

        async def _preview_card(interaction: discord.Interaction):
            cur = await get_leveling_config(self.server_settings, self.guild.id)
            sample_level = 5
            sample_xp = total_xp_for_level(sample_level, cur.get("curve")) + 25
            preview_view = build_level_up_card(
                member=interaction.user,
                guild=self.guild,
                new_level=sample_level,
                previous_level=sample_level - 1,
                previous_xp=max(0, sample_xp - 20),
                config=cur,
                lang=lang,
                xp_gained=20,
                total_xp=sample_xp,
                channel=interaction.channel,
            )
            await interaction.response.send_message(
                view=preview_view,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )

        preview_btn.callback = _preview_card

        preview_reward_btn = ui.Button(
            label=get_string("leveling.dashboard.preview_reward_btn", lang)[:80],
            style=discord.ButtonStyle.primary,
        )

        async def _preview_reward_card(interaction: discord.Interaction):
            cur = await get_leveling_config(self.server_settings, self.guild.id)
            sample_level = 5
            sample_xp = total_xp_for_level(sample_level, cur.get("curve")) + 25
            sample_role = get_string("leveling.dashboard.preview_sample_role", lang)
            sample_rewards = get_string("leveling.level_up.reward_roles", lang, roles=sample_role)
            preview_view = build_level_up_card(
                member=interaction.user,
                guild=self.guild,
                new_level=sample_level,
                previous_level=sample_level - 1,
                previous_xp=max(0, sample_xp - 20),
                config=cur,
                lang=lang,
                xp_gained=20,
                total_xp=sample_xp,
                rewards_text=sample_rewards,
                new_reward_text=sample_role,
                channel=interaction.channel,
            )
            await interaction.response.send_message(
                view=preview_view,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )

        preview_reward_btn.callback = _preview_reward_card
        items.append(ui.ActionRow(edit_card_btn, edit_reward_btn, delete_btn, preview_btn, preview_reward_btn))

        # Card Accent Color Preset Picker (+ Custom Hex)
        cur_color = str(cfg.get("card_accent_color") or DEFAULT_ACCENT_COLOR).upper()
        color_presets = [
            ("common.colors.blurple", "#5865F2"),
            ("common.colors.gold", "#F1C40F"),
            ("common.colors.emerald", "#2ECC71"),
            ("common.colors.coral_red", "#E74C3C"),
            ("common.colors.royal_purple", "#9B59B6"),
            ("common.colors.sky_blue", "#3498DB"),
            ("common.colors.rose_pink", "#E91E63"),
            ("common.colors.sunset_orange", "#E67E22"),
            ("common.colors.slate_gray", "#95A5A6"),
        ]
        preset_hexes = {h for _, h in color_presets}
        color_options = [
            discord.SelectOption(
                label=get_string(key, lang),
                value=hex_val,
                description=hex_val,
                default=(cur_color == hex_val),
            )
            for key, hex_val in color_presets
        ]
        color_options.append(
            discord.SelectOption(
                label=get_string("common.colors.custom_hex", lang),
                value="custom",
                description=(
                    cur_color
                    if cur_color not in preset_hexes
                    else get_string("common.colors.custom_hex_desc", lang)
                ),
                default=(cur_color not in preset_hexes),
            )
        )
        color_select = ui.Select(
            placeholder=get_string("common.colors.placeholder", lang),
            options=color_options,
        )

        async def _on_color_select(interaction: discord.Interaction):
            selected = color_select.values[0]
            cur = await get_leveling_config(self.server_settings, self.guild.id)
            if selected == "custom":
                await interaction.response.send_modal(LevelingAccentColorModal(self, cur, lang))
                return
            cur["card_accent_color"] = validate_hex_color(selected)
            await save_leveling_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        color_select.callback = _on_color_select
        items.append(ui.ActionRow(color_select))

        # Ping User on Level-Up toggle (controls allowed_mentions)
        items.append(
            self._make_toggle_section(
                get_string("leveling.dashboard.ping_user_label", lang),
                get_string("leveling.dashboard.ping_user_desc", lang),
                cfg["level_up_ping_user"],
                lang,
                "level_up_ping_user",
            )
        )

        # Show User Avatar toggle
        items.append(
            self._make_toggle_section(
                get_string("leveling.dashboard.show_avatar_label", lang),
                get_string("leveling.dashboard.show_avatar_desc", lang),
                cfg["level_up_show_avatar"],
                lang,
                "level_up_show_avatar",
            )
        )

        # Show XP Progress Bar toggle
        items.append(
            self._make_toggle_section(
                get_string("leveling.dashboard.show_progress_label", lang),
                get_string("leveling.dashboard.show_progress_desc", lang),
                cfg["level_up_show_progress"],
                lang,
                "level_up_show_progress",
            )
        )

        # DM on Reward toggle section
        items.append(
            self._make_toggle_section(
                get_string("leveling.dashboard.dm_reward_label", lang),
                get_string("leveling.dashboard.dm_reward_desc", lang),
                cfg["dm_on_reward"],
                lang,
                "dm_on_reward",
            )
        )

    def _build_tab_rewards(self, items: List[Any], cfg: Dict[str, Any], lang: str) -> None:
        sorted_rewards = sorted(
            ((int(lvl), int(rid)) for lvl, rid in (cfg.get("role_rewards") or {}).items()),
            key=lambda pair: pair[0],
        )
        if sorted_rewards:
            reward_lines = [
                get_string("leveling.dashboard.reward_list_row", lang, level=lvl, role=f"<@&{rid}>")
                for lvl, rid in sorted_rewards
            ]
            rewards_summary = "\n".join(reward_lines)
        else:
            rewards_summary = f"-# {get_string('leveling.dashboard.rewards_empty_hint', lang)}"

        items.append(
            ui.TextDisplay(
                content=f"**{get_string('leveling.dashboard.rewards_list_title', lang)}**\n{rewards_summary}"
            )
        )

        # Keep Previous Role Rewards toggle
        items.append(
            self._make_toggle_section(
                get_string("leveling.dashboard.stack_rewards_label", lang),
                get_string("leveling.dashboard.stack_rewards_desc", lang),
                cfg["stack_rewards"],
                lang,
                "stack_rewards",
            )
        )

        # Step 1: Pick a role to award at a level
        reward_role_select = ui.RoleSelect(
            placeholder=get_string("leveling.dashboard.reward_role_select_placeholder", lang)[:100],
            min_values=1,
            max_values=1,
        )
        if self._selected_reward_role_id:
            reward_role_select.default_values = [discord.Object(id=int(self._selected_reward_role_id))]

        async def _pick_reward_role_cb(interaction: discord.Interaction):
            if not reward_role_select.values:
                self._selected_reward_role_id = None
                await self.build()
                await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())
                return

            role = reward_role_select.values[0]
            me = getattr(self.guild, "me", None)
            if getattr(role, "is_default", lambda: False)() or getattr(role, "managed", False):
                await interaction.response.send_message(
                    view=template.error(
                        get_string("leveling.error.invalid_title", lang),
                        get_string("leveling.dashboard.reward_role_unassignable", lang),
                    ),
                    ephemeral=True,
                )
                return
            if me is not None and getattr(me, "top_role", None) is not None and role >= me.top_role:
                await interaction.response.send_message(
                    view=template.error(
                        get_string("leveling.error.invalid_title", lang),
                        get_string("leveling.dashboard.reward_role_above_bot", lang),
                    ),
                    ephemeral=True,
                )
                return
            is_owner = getattr(self.guild, "owner_id", None) == interaction.user.id
            invoker_top = getattr(interaction.user, "top_role", None)
            if not is_owner and invoker_top is not None and role >= invoker_top:
                await interaction.response.send_message(
                    view=template.error(
                        get_string("leveling.error.invalid_title", lang),
                        get_string("leveling.dashboard.reward_role_above_user", lang),
                    ),
                    ephemeral=True,
                )
                return

            self._selected_reward_role_id = int(role.id)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        reward_role_select.callback = _pick_reward_role_cb
        items.append(ui.ActionRow(reward_role_select))

        # Step 2: Set Level button section
        if self._selected_reward_role_id:
            step2_desc = get_string(
                "leveling.dashboard.reward_selected_hint",
                lang,
                role=f"<@&{self._selected_reward_role_id}>",
            )
        else:
            step2_desc = get_string("leveling.dashboard.reward_pick_first_hint", lang)

        set_level_btn = ui.Button(
            label=get_string("leveling.dashboard.set_level_btn", lang)[:80],
            style=discord.ButtonStyle.primary if self._selected_reward_role_id else discord.ButtonStyle.secondary,
            disabled=(self._selected_reward_role_id is None),
        )

        async def _open_level_modal(interaction: discord.Interaction):
            if not self._selected_reward_role_id:
                await interaction.response.defer()
                return
            await interaction.response.send_modal(
                LevelingRoleRewardModal(self, self._selected_reward_role_id, lang)
            )

        set_level_btn.callback = _open_level_modal
        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=f"**{get_string('leveling.dashboard.add_reward_label', lang)}**\n-# {step2_desc}"
                ),
                accessory=set_level_btn,
            )
        )

        # 1-Click Remove Reward dropdown (only when rewards exist)
        if sorted_rewards:
            remove_select = ui.Select(
                placeholder=get_string("leveling.dashboard.remove_reward_placeholder", lang)[:100],
                min_values=1,
                max_values=1,
            )
            for lvl, rid in sorted_rewards[:25]:
                role_obj = self.guild.get_role(rid) if hasattr(self.guild, "get_role") else None
                role_label = (
                    f"@{role_obj.name}"
                    if role_obj is not None and getattr(role_obj, "name", None)
                    else get_string("leveling.dashboard.unknown_role", lang, id=rid)
                )
                remove_select.add_option(
                    label=get_string(
                        "leveling.dashboard.remove_reward_option",
                        lang,
                        level=lvl,
                        role=role_label,
                    )[:100],
                    value=str(lvl),
                )

            async def _remove_reward_cb(interaction: discord.Interaction):
                lvl_key = str(remove_select.values[0])
                cur = await get_leveling_config(self.server_settings, self.guild.id)
                cur["role_rewards"].pop(lvl_key, None)
                await save_leveling_config(self.server_settings, self.guild.id, cur)
                await self.build()
                await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

            remove_select.callback = _remove_reward_cb
            items.append(ui.ActionRow(remove_select))

    def _build_tab_ignores(self, items: List[Any], cfg: Dict[str, Any], lang: str) -> None:
        # Ignored Channels native ChannelSelect
        items.append(
            ui.TextDisplay(
                content=(
                    f"**{get_string('leveling.dashboard.ignored_channels_label', lang)}**\n"
                    f"-# {get_string('leveling.dashboard.ignored_channels_desc', lang)}"
                )
            )
        )
        if hasattr(ui, "ChannelSelect"):
            ign_ch_select = ui.ChannelSelect(
                placeholder=get_string("leveling.dashboard.ignored_channels_placeholder", lang)[:100],
                channel_types=[discord.ChannelType.text],
                min_values=0,
                max_values=10,
            )
            if cfg["ignored_channel_ids"]:
                ign_ch_select.default_values = [
                    discord.Object(id=int(cid)) for cid in cfg["ignored_channel_ids"][:10]
                ]

            async def _ign_ch_cb(interaction: discord.Interaction):
                cur = await get_leveling_config(self.server_settings, self.guild.id)
                cur["ignored_channel_ids"] = [int(c.id) for c in ign_ch_select.values]
                await save_leveling_config(self.server_settings, self.guild.id, cur)
                await self.build()
                await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

            ign_ch_select.callback = _ign_ch_cb
            items.append(ui.ActionRow(ign_ch_select))

        # Ignored Roles native RoleSelect
        items.append(
            ui.TextDisplay(
                content=(
                    f"**{get_string('leveling.dashboard.ignored_roles_label', lang)}**\n"
                    f"-# {get_string('leveling.dashboard.ignored_roles_desc', lang)}"
                )
            )
        )
        ign_role_select = ui.RoleSelect(
            placeholder=get_string("leveling.dashboard.ignored_roles_placeholder", lang)[:100],
            min_values=0,
            max_values=10,
        )
        if cfg["ignored_role_ids"]:
            ign_role_select.default_values = [
                discord.Object(id=int(rid)) for rid in cfg["ignored_role_ids"][:10]
            ]

        async def _ign_role_cb(interaction: discord.Interaction):
            cur = await get_leveling_config(self.server_settings, self.guild.id)
            cur["ignored_role_ids"] = [int(r.id) for r in ign_role_select.values]
            await save_leveling_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        ign_role_select.callback = _ign_role_cb
        items.append(ui.ActionRow(ign_role_select))

        # Inactivity XP Decay (OFF by default)
        items.append(ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
        decay_unit = "%" if cfg["decay_mode"] == "percent" else " XP"
        items.append(
            self._make_toggle_section(
                get_string("leveling.dashboard.decay_label", lang),
                get_string(
                    "leveling.dashboard.decay_desc",
                    lang,
                    days=cfg["decay_inactive_days"],
                    amount=f"{cfg['decay_amount']:g}{decay_unit}",
                    min_xp=f"{cfg['decay_min_xp']:,}",
                ),
                cfg["decay_enabled"],
                lang,
                "decay_enabled",
            )
        )

        async def _edit_decay(interaction: discord.Interaction):
            cur = await get_leveling_config(self.server_settings, self.guild.id)
            await interaction.response.send_modal(LevelingDecayModal(self, cur, lang))

        items.append(
            self._make_edit_section(
                get_string("leveling.dashboard.decay_params_label", lang),
                get_string("leveling.dashboard.decay_params_desc", lang),
                lang,
                _edit_decay,
            )
        )

    async def build(self, lang: Optional[str] = None) -> None:
        self.clear_items()
        settings = await self.server_settings.get_settings(self.guild.id)
        if lang is not None:
            self._lang = lang
        lang = await self._resolve_lang()
        cfg = normalize_leveling_config(settings.get("leveling") if isinstance(settings, dict) else None)
        enabled = cfg["enabled"]

        master_btn = ui.Button(
            label=self._on_off_label(enabled, lang),
            style=discord.ButtonStyle.success if enabled else discord.ButtonStyle.secondary,
        )

        async def _toggle_master(interaction: discord.Interaction):
            cur = await get_leveling_config(self.server_settings, self.guild.id)
            cur["enabled"] = not cur["enabled"]
            await save_leveling_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        master_btn.callback = _toggle_master

        subtitle = get_string(
            "leveling.dashboard.subtitle",
            lang,
            xp_min=cfg["xp_min"],
            xp_max=cfg["xp_max"],
            cooldown=self._format_cooldown(cfg["cooldown_seconds"], lang),
            global_mult=f"{cfg['global_multiplier']:g}x",
        )
        header_section = ui.Section(
            ui.TextDisplay(content=f"# {EMOJI_LEVELS} {get_string('leveling.settings.title', lang)}\n{subtitle}"),
            accessory=master_btn,
        )

        items: List[Any] = [
            header_section,
            ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            *self._build_tab_rows(lang),
            ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
        ]

        if self.active_tab == "general":
            self._build_tab_general(items, cfg, lang)
        elif self.active_tab == "curve":
            self._build_tab_curve(items, cfg, lang)
        elif self.active_tab == "antispam":
            self._build_tab_antispam(items, cfg, lang)
        elif self.active_tab == "voice":
            self._build_tab_voice(items, cfg, lang)
        elif self.active_tab == "multipliers":
            self._build_tab_multipliers(items, cfg, lang)
        elif self.active_tab == "announcements":
            self._build_tab_announcements(items, cfg, lang)
        elif self.active_tab == "rewards":
            self._build_tab_rewards(items, cfg, lang)
        else:
            self._build_tab_ignores(items, cfg, lang)

        if self.from_dashboard:
            back_btn = ui.Button(
                label=get_string("leveling.dashboard.btn_back", lang)[:80],
                style=discord.ButtonStyle.secondary,
            )

            async def _back(interaction: discord.Interaction):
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

            back_btn.callback = _back
            items.append(ui.ActionRow(back_btn))

        accent = parse_hex_color(cfg["card_accent_color"]) if enabled else discord.Color.red()
        tab_idx = self.TABS.index(self.active_tab) + 1
        footer = get_string("leveling.dashboard.footer", lang, page=tab_idx, total=len(self.TABS))
        if hasattr(template, "populate_panel"):
            template.populate_panel(self, items, accent_colour=accent, footer=footer)
        else:
            items.append(ui.TextDisplay(content=f"-# {footer}"))
            self.add_item(ui.Container(*items, accent_colour=accent))


class LevelingDashButton(ui.Button):
    """Launcher button injected into NiteBot's /dashboard."""

    def __init__(self, bot_instance, server_settings, lang: str = "en"):
        super().__init__(
            label=get_string("leveling.dashboard.button_label", lang),
            style=discord.ButtonStyle.secondary,
            custom_id="leveling_dash_btn",
        )
        self.bot = bot_instance
        self.server_settings = server_settings
        self.lang = lang

    async def callback(self, interaction: discord.Interaction) -> None:
        lang = await resolve_locale(interaction)
        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message(
                view=template.error(
                    get_string("leveling.error.no_perm_title", lang),
                    get_string("leveling.error.manage_guild_required", lang),
                ),
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        view = LevelingDashboardView(
            self.bot,
            self.server_settings,
            interaction.guild,
            interaction.user,
            from_dashboard=True,
            lang=lang,
        )
        await view.build(lang=lang)
        await interaction.followup.send(view=view, ephemeral=True)


# ---------------------------------------------------------------------------
# /ask Settings Registry Integration
# ---------------------------------------------------------------------------

def register_leveling_settings() -> None:
    """Register all leveling.* settings into core.settings_registry."""
    try:
        from core.settings_registry import register_setting
    except ImportError:
        return

    def _make_getter(field: str):
        def _getter(settings_dict: dict, ctx: dict):
            raw = settings_dict.get("leveling")
            cfg = normalize_leveling_config(raw)
            is_set = isinstance(raw, dict) and field in raw and raw[field] is not None
            return cfg[field], is_set

        return _getter

    def _make_setter(field: str):
        def _setter(settings_dict: dict, new_val: Any, ctx: dict):
            cfg = normalize_leveling_config(settings_dict.get("leveling"))
            cfg[field] = new_val
            settings_dict["leveling"] = normalize_leveling_config(cfg)

        return _setter

    def _from_ai_role_rewards(val: Any, current: Any, ctx: dict):
        return validate_role_rewards_map(val)

    def _from_ai_channel_multipliers(val: Any, current: Any, ctx: dict):
        return validate_multipliers_map(val, kind="channel")

    def _from_ai_role_multipliers(val: Any, current: Any, ctx: dict):
        return validate_multipliers_map(val, kind="role")

    def _from_ai_hex_color(val: Any, current: Any, ctx: dict):
        return validate_hex_color(val)

    def _from_ai_image_url(val: Any, current: Any, ctx: dict):
        return validate_image_url(val)

    register_setting(
        key="leveling.enabled",
        description="Enable or disable the server XP & leveling system.",
        value_type="bool",
        default=False,
        getter=_make_getter("enabled"),
        setter=_make_setter("enabled"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.cooldown_seconds",
        description="Minimum seconds between XP-earning messages per user (0-3600).",
        value_type="int",
        default=60,
        min_value=0,
        max_value=3600,
        getter=_make_getter("cooldown_seconds"),
        setter=_make_setter("cooldown_seconds"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.xp_min",
        description="Minimum XP awarded per eligible message (1-1000).",
        value_type="int",
        default=15,
        min_value=1,
        max_value=1000,
        getter=_make_getter("xp_min"),
        setter=_make_setter("xp_min"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.xp_max",
        description="Maximum XP awarded per eligible message (1-1000).",
        value_type="int",
        default=25,
        min_value=1,
        max_value=1000,
        getter=_make_getter("xp_max"),
        setter=_make_setter("xp_max"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.min_message_length",
        description="Minimum trimmed message character length required to earn XP (0-100).",
        value_type="int",
        default=3,
        min_value=0,
        max_value=100,
        getter=_make_getter("min_message_length"),
        setter=_make_setter("min_message_length"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.ignore_commands",
        description="Skip XP for messages starting with common bot command prefixes (/, !, ?, .).",
        value_type="bool",
        default=True,
        getter=_make_getter("ignore_commands"),
        setter=_make_setter("ignore_commands"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.global_multiplier",
        description="Server-wide XP multiplier applied to all eligible messages (0.25-5.0).",
        value_type="float",
        default=1.0,
        min_value=0.25,
        max_value=5.0,
        getter=_make_getter("global_multiplier"),
        setter=_make_setter("global_multiplier"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.channel_multipliers",
        description="JSON object mapping channel IDs to XP multipliers (0.25-5.0).",
        value_type="dict",
        default={},
        from_ai=_from_ai_channel_multipliers,
        getter=_make_getter("channel_multipliers"),
        setter=_make_setter("channel_multipliers"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.role_multipliers",
        description="JSON object mapping role IDs to XP multipliers (0.25-5.0; highest matching role applies).",
        value_type="dict",
        default={},
        from_ai=_from_ai_role_multipliers,
        getter=_make_getter("role_multipliers"),
        setter=_make_setter("role_multipliers"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.announce_mode",
        description="Where level-up announcements are sent: current, channel, dm, or off.",
        value_type="enum",
        choices=list(ANNOUNCE_MODES),
        default="current",
        getter=_make_getter("announce_mode"),
        setter=_make_setter("announce_mode"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.announce_channel_id",
        description="Text channel ID used when leveling.announce_mode is 'channel'.",
        value_type="channel_id",
        channel_types=("text",),
        default=None,
        nullable=True,
        getter=_make_getter("announce_channel_id"),
        setter=_make_setter("announce_channel_id"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.level_up_title",
        description="Custom heading on the level-up card (blank = default). Supports placeholders: {user}, {username}, {level}, {xp}, {total_xp}, {rewards}, {server}.",
        value_type="str",
        default="",
        max_length=120,
        getter=_make_getter("level_up_title"),
        setter=_make_setter("level_up_title"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.level_up_message",
        description=(
            "Custom level-up card message template (blank = default). Placeholders: "
            "{user} (member mention), {username} (display name without ping), {level} (new level), "
            "{xp} (XP gained on this message/tick), {total_xp} (total XP), "
            "{rewards} (role rewards unlocked at this level, or empty if none), {server} (server name)."
        ),
        value_type="str",
        default="",
        max_length=500,
        getter=_make_getter("level_up_message"),
        setter=_make_setter("level_up_message"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.level_up_footer",
        description="Optional custom footer line on the level-up card. Supports the same placeholders as level_up_message.",
        value_type="str",
        default="",
        max_length=200,
        getter=_make_getter("level_up_footer"),
        setter=_make_setter("level_up_footer"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.level_up_show_avatar",
        description="Show the member's profile picture as a thumbnail on the level-up card.",
        value_type="bool",
        default=True,
        getter=_make_getter("level_up_show_avatar"),
        setter=_make_setter("level_up_show_avatar"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.level_up_show_progress",
        description="Show a compact XP progress bar toward the next level on the level-up card.",
        value_type="bool",
        default=False,
        getter=_make_getter("level_up_show_progress"),
        setter=_make_setter("level_up_show_progress"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.level_up_image_url",
        description="Optional HTTP(S) banner image or GIF URL displayed inside the level-up card (empty = none).",
        value_type="str",
        default="",
        max_length=500,
        from_ai=_from_ai_image_url,
        getter=_make_getter("level_up_image_url"),
        setter=_make_setter("level_up_image_url"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.level_up_ping_user",
        description="Whether level-up announcements actually ping/notify the user via allowed_mentions (true = ping user, false = silent mention; roles are never pinged).",
        value_type="bool",
        default=True,
        getter=_make_getter("level_up_ping_user"),
        setter=_make_setter("level_up_ping_user"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.reward_level_up_title",
        description="Optional separate card heading used when a member unlocks a role reward on level-up (blank = fallback to level_up_title). Supports {new_reward} plus all standard placeholders.",
        value_type="str",
        default="",
        max_length=120,
        getter=_make_getter("reward_level_up_title"),
        setter=_make_setter("reward_level_up_title"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.reward_level_up_message",
        description=(
            "Separate level-up message used INSTEAD of level_up_message when a member unlocks a role reward "
            "(blank = fallback to regular message). Supports {new_reward} (unlocked role mention(s), exclusive to this message) "
            "plus {user}, {username}, {level}, {previous_level}, {next_level}, {xp}, {previous_xp}, {total_xp}, {xp_to_next}, {next_reward}, {channel}, {server}."
        ),
        value_type="str",
        default="",
        max_length=500,
        getter=_make_getter("reward_level_up_message"),
        setter=_make_setter("reward_level_up_message"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.reward_level_up_footer",
        description="Optional separate footer line on the Role Reward level-up card (blank = fallback to level_up_footer). Supports {new_reward} and all standard placeholders.",
        value_type="str",
        default="",
        max_length=200,
        getter=_make_getter("reward_level_up_footer"),
        setter=_make_setter("reward_level_up_footer"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.reward_level_up_image_url",
        description="Optional separate HTTP(S) banner image or GIF URL shown when a member unlocks a role reward (blank = fallback to level_up_image_url).",
        value_type="str",
        default="",
        max_length=500,
        from_ai=_from_ai_image_url,
        getter=_make_getter("reward_level_up_image_url"),
        setter=_make_setter("reward_level_up_image_url"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.announce_delete_after_seconds",
        description="Auto-delete level-up announcements after N seconds (0 disables auto-delete, max 300).",
        value_type="int",
        default=0,
        min_value=0,
        max_value=300,
        getter=_make_getter("announce_delete_after_seconds"),
        setter=_make_setter("announce_delete_after_seconds"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.card_accent_color",
        description="Hex accent color (#RRGGBB) used on /rank, /leaderboard, and level-up cards.",
        value_type="str",
        default=DEFAULT_ACCENT_COLOR,
        from_ai=_from_ai_hex_color,
        getter=_make_getter("card_accent_color"),
        setter=_make_setter("card_accent_color"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.dm_on_reward",
        description="Send a DM to members when they unlock a role reward on level-up.",
        value_type="bool",
        default=False,
        getter=_make_getter("dm_on_reward"),
        setter=_make_setter("dm_on_reward"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.reset_on_leave",
        description="If true, clear a member's XP and level when they leave the server.",
        value_type="bool",
        default=False,
        getter=_make_getter("reset_on_leave"),
        setter=_make_setter("reset_on_leave"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.ignored_channel_ids",
        description="List of channel IDs where messages do not award XP.",
        value_type="channel_id_list",
        default=[],
        max_items=50,
        getter=_make_getter("ignored_channel_ids"),
        setter=_make_setter("ignored_channel_ids"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.ignored_role_ids",
        description="List of role IDs that are excluded from earning XP.",
        value_type="role_id_list",
        default=[],
        max_items=50,
        getter=_make_getter("ignored_role_ids"),
        setter=_make_setter("ignored_role_ids"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.role_rewards",
        description="JSON object mapping level numbers (as strings) to Discord role IDs awarded on level-up.",
        value_type="dict",
        default={},
        from_ai=_from_ai_role_rewards,
        getter=_make_getter("role_rewards"),
        setter=_make_setter("role_rewards"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.stack_rewards",
        description="If true, users keep previous level reward roles; if false, only the highest reward role is kept.",
        value_type="bool",
        default=True,
        getter=_make_getter("stack_rewards"),
        setter=_make_setter("stack_rewards"),
        category="leveling",
        source="leveling",
    )
    def _make_nested_getter(section_key: str, field: str):
        def _getter(settings_dict: dict, ctx: dict):
            cfg = normalize_leveling_config(settings_dict.get("leveling"))
            return cfg[section_key][field]
        return _getter

    def _make_nested_setter(section_key: str, field: str):
        def _setter(settings_dict: dict, new_val: Any, ctx: dict):
            cfg = normalize_leveling_config(settings_dict.get("leveling"))
            nested = dict(cfg[section_key])
            nested[field] = new_val
            cfg[section_key] = nested
            settings_dict["leveling"] = normalize_leveling_config(cfg)
        return _setter

    # XP Curve settings (flat keys so /ask can configure every curve parameter directly)
    register_setting(
        key="leveling.curve_type",
        description="XP curve preset: quadratic, flat, linear, exponential, logarithmic, power, stepped, s_curve, or custom.",
        value_type="str",
        default="quadratic",
        choices=list(CURVE_TYPES),
        getter=_make_nested_getter("curve", "type"),
        setter=_make_nested_setter("curve", "type"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.curve_formula",
        description="Custom math formula for XP per level when curve_type is 'custom' (e.g. '100 * level + 75').",
        value_type="str",
        default="100 * level + 75",
        getter=_make_nested_getter("curve", "formula"),
        setter=_make_nested_setter("curve", "formula"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.curve_base",
        description="Base XP required for level 1 (10-1000000).",
        value_type="int",
        default=100,
        min_value=10,
        max_value=1_000_000,
        getter=_make_nested_getter("curve", "base"),
        setter=_make_nested_setter("curve", "base"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.curve_step",
        description="XP added per level or tier for linear, quadratic, and stepped curves (0-1000000).",
        value_type="int",
        default=50,
        min_value=0,
        max_value=1_000_000,
        getter=_make_nested_getter("curve", "step"),
        setter=_make_nested_setter("curve", "step"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.curve_factor",
        description="Growth multiplier per level for exponential curves (1.01-3.0).",
        value_type="float",
        default=1.15,
        min_value=1.01,
        max_value=3.0,
        getter=_make_nested_getter("curve", "factor"),
        setter=_make_nested_setter("curve", "factor"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.curve_exponent",
        description="Exponent for power/sqrt curves (0.2-4.0, e.g. 0.5 for square root).",
        value_type="float",
        default=1.5,
        min_value=0.2,
        max_value=4.0,
        getter=_make_nested_getter("curve", "exponent"),
        setter=_make_nested_setter("curve", "exponent"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.curve_max_level",
        description="Maximum level cap (0 for unlimited, 1-1000 to cap).",
        value_type="int",
        default=0,
        min_value=0,
        max_value=1000,
        getter=_make_nested_getter("curve", "max_level"),
        setter=_make_nested_setter("curve", "max_level"),
        category="leveling",
        source="leveling",
    )

    # Anti-spam penalty settings (flat keys for /ask)
    register_setting(
        key="leveling.antispam_enabled",
        description="Enable anti-spam XP penalties for repetitive or spammy messages.",
        value_type="bool",
        default=False,
        getter=_make_nested_getter("anti_spam", "enabled"),
        setter=_make_nested_setter("anti_spam", "enabled"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.antispam_duplicate_enabled",
        description="Penalize users who send the same or near-identical message repeatedly.",
        value_type="bool",
        default=True,
        getter=_make_nested_getter("anti_spam", "duplicate_enabled"),
        setter=_make_nested_setter("anti_spam", "duplicate_enabled"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.antispam_duplicate_action",
        description="Penalty action for duplicate messages: reduce_xp, zero_xp, subtract_xp, or extend_cooldown.",
        value_type="str",
        default="zero_xp",
        choices=list(PENALTY_ACTIONS),
        getter=_make_nested_getter("anti_spam", "duplicate_action"),
        setter=_make_nested_setter("anti_spam", "duplicate_action"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.antispam_char_spam_enabled",
        description="Penalize messages with repeated characters or excessive all-caps.",
        value_type="bool",
        default=True,
        getter=_make_nested_getter("anti_spam", "char_spam_enabled"),
        setter=_make_nested_setter("anti_spam", "char_spam_enabled"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.antispam_char_spam_action",
        description="Penalty action for character spam: reduce_xp, zero_xp, subtract_xp, or extend_cooldown.",
        value_type="str",
        default="reduce_xp",
        choices=list(PENALTY_ACTIONS),
        getter=_make_nested_getter("anti_spam", "char_spam_action"),
        setter=_make_nested_setter("anti_spam", "char_spam_action"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.antispam_low_effort_enabled",
        description="Penalize very short messages below the minimum word count.",
        value_type="bool",
        default=False,
        getter=_make_nested_getter("anti_spam", "low_effort_enabled"),
        setter=_make_nested_setter("anti_spam", "low_effort_enabled"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.antispam_burst_enabled",
        description="Add extra cooldown when a user spams messages during cooldown.",
        value_type="bool",
        default=False,
        getter=_make_nested_getter("anti_spam", "burst_enabled"),
        setter=_make_nested_setter("anti_spam", "burst_enabled"),
        category="leveling",
        source="leveling",
    )

    # Voice Chat XP settings
    register_setting(
        key="leveling.voice_enabled",
        description="Enable passive Voice Chat XP.",
        value_type="bool",
        default=False,
        getter=_make_getter("voice_enabled"),
        setter=_make_setter("voice_enabled"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.voice_xp_per_minute",
        description="Base XP awarded per minute in eligible voice channels (1-500).",
        value_type="int",
        default=10,
        min_value=1,
        max_value=500,
        getter=_make_getter("voice_xp_per_minute"),
        setter=_make_setter("voice_xp_per_minute"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.voice_min_members",
        description="Minimum human members required in a voice channel to earn Voice XP (1-50).",
        value_type="int",
        default=2,
        min_value=1,
        max_value=50,
        getter=_make_getter("voice_min_members"),
        setter=_make_setter("voice_min_members"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.voice_ignore_muted",
        description="Do not award Voice XP while muted.",
        value_type="bool",
        default=True,
        getter=_make_getter("voice_ignore_muted"),
        setter=_make_setter("voice_ignore_muted"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.voice_ignore_deafened",
        description="Do not award Voice XP while deafened.",
        value_type="bool",
        default=True,
        getter=_make_getter("voice_ignore_deafened"),
        setter=_make_setter("voice_ignore_deafened"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.voice_ignore_afk",
        description="Do not award Voice XP in the server AFK channel.",
        value_type="bool",
        default=True,
        getter=_make_getter("voice_ignore_afk"),
        setter=_make_setter("voice_ignore_afk"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.allow_threads",
        description="Whether messages in threads earn XP.",
        value_type="bool",
        default=True,
        getter=_make_getter("allow_threads"),
        setter=_make_setter("allow_threads"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.allow_forums",
        description="Whether messages in forum channels earn XP.",
        value_type="bool",
        default=True,
        getter=_make_getter("allow_forums"),
        setter=_make_setter("allow_forums"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.attachment_bonus_multiplier",
        description="XP multiplier bonus for messages with attachments (1.0-3.0).",
        value_type="float",
        default=1.0,
        min_value=1.0,
        max_value=3.0,
        getter=_make_getter("attachment_bonus_multiplier"),
        setter=_make_setter("attachment_bonus_multiplier"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.long_message_threshold",
        description="Character count threshold for long-message XP bonus (0 disables).",
        value_type="int",
        default=0,
        min_value=0,
        max_value=2000,
        getter=_make_getter("long_message_threshold"),
        setter=_make_setter("long_message_threshold"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.long_message_bonus_multiplier",
        description="XP multiplier bonus for messages meeting long_message_threshold (1.0-3.0).",
        value_type="float",
        default=1.0,
        min_value=1.0,
        max_value=3.0,
        getter=_make_getter("long_message_bonus_multiplier"),
        setter=_make_setter("long_message_bonus_multiplier"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.decay_enabled",
        description="Enable automatic XP decay for inactive members (OFF by default).",
        value_type="bool",
        default=False,
        getter=_make_getter("decay_enabled"),
        setter=_make_setter("decay_enabled"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.decay_inactive_days",
        description="Days of inactivity before XP decay begins (1-365).",
        value_type="int",
        default=14,
        min_value=1,
        max_value=365,
        getter=_make_getter("decay_inactive_days"),
        setter=_make_setter("decay_inactive_days"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.decay_mode",
        description="XP decay mode: 'percent' or 'flat'.",
        value_type="str",
        default="percent",
        choices=list(DECAY_MODES),
        getter=_make_getter("decay_mode"),
        setter=_make_setter("decay_mode"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.decay_amount",
        description="Daily XP decay amount (% when mode='percent', flat XP when mode='flat').",
        value_type="float",
        default=5.0,
        getter=_make_getter("decay_amount"),
        setter=_make_setter("decay_amount"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.decay_min_xp",
        description="Minimum XP floor that inactivity decay will never drop below.",
        value_type="int",
        default=0,
        min_value=0,
        max_value=10_000_000,
        getter=_make_getter("decay_min_xp"),
        setter=_make_setter("decay_min_xp"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.track_weekly",
        description="Track weekly XP leaderboard (expired weeks are automatically deleted).",
        value_type="bool",
        default=True,
        getter=_make_getter("track_weekly"),
        setter=_make_setter("track_weekly"),
        category="leveling",
        source="leveling",
    )
    register_setting(
        key="leveling.track_monthly",
        description="Track monthly XP leaderboard (expired months are automatically deleted).",
        value_type="bool",
        default=True,
        getter=_make_getter("track_monthly"),
        setter=_make_setter("track_monthly"),
        category="leveling",
        source="leveling",
    )


# ---------------------------------------------------------------------------
# Leveling Cog
# ---------------------------------------------------------------------------

class LevelingCog(commands.Cog):
    """Passive XP engine, voice XP, decay, /rank, /leaderboard, and /leveling admin commands."""

    leveling_group = app_commands.Group(
        name="leveling",
        description="Configure server leveling, XP curves, anti-spam, imports, and rewards",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    def __init__(self, bot: commands.Bot, store: LevelingStore = leveling_store):
        self.bot = bot
        self.store = store
        self._cooldowns: Dict[Tuple[int, int], float] = {}
        self._extra_cooldowns: Dict[Tuple[int, int], float] = {}
        self._antispam = AntiSpamTracker()
        self._import_sessions: Dict[Tuple[int, int, int], LevelingImportWizardView] = {}
        register_dashboard_button(LevelingDashButton)
        register_leveling_settings()
        if _topgg_client is not None:
            try:
                _topgg_client.add_vote_handler(self._on_topgg_vote)
            except Exception:
                pass

    def _start_import_session(
        self,
        guild_id: int,
        channel_id: int,
        user_id: int,
        view: LevelingImportWizardView,
    ) -> None:
        self._import_sessions[(int(guild_id), int(channel_id), int(user_id))] = view

    def _end_import_session(self, guild_id: int, channel_id: int, user_id: int) -> None:
        self._import_sessions.pop((int(guild_id), int(channel_id), int(user_id)), None)

    async def cog_load(self) -> None:
        if not self.voice_xp_loop.is_running():
            self.voice_xp_loop.start()
        if not self.maintenance_loop.is_running():
            self.maintenance_loop.start()

    def cog_unload(self) -> None:
        unregister_dashboard_button(LevelingDashButton)
        if self.voice_xp_loop.is_running():
            self.voice_xp_loop.cancel()
        if self.maintenance_loop.is_running():
            self.maintenance_loop.cancel()
        if _topgg_client is not None:
            try:
                _topgg_client.remove_vote_handler(self._on_topgg_vote)
            except Exception:
                pass

    async def _on_topgg_vote(self, vote: Any) -> None:
        uid = getattr(vote, "discord_id", None)
        if uid is None:
            pid = getattr(vote, "platform_id", None)
            if pid is not None and str(pid).isdigit():
                uid = int(str(pid))
        if uid is not None:
            mark_topgg_voter_active(int(uid))

    def _is_on_cooldown(self, guild_id: int, user_id: int, cooldown_seconds: int, now: Optional[float] = None) -> bool:
        current = time.monotonic() if now is None else now
        key = (guild_id, user_id)
        extra_until = self._extra_cooldowns.get(key)
        if extra_until is not None and current < extra_until:
            return True
        if cooldown_seconds <= 0:
            return False
        last = self._cooldowns.get(key)
        if last is not None and (current - last) < cooldown_seconds:
            return True
        return False

    def _record_cooldown(
        self,
        guild_id: int,
        user_id: int,
        now: Optional[float] = None,
        extra_seconds: int = 0,
    ) -> None:
        current = time.monotonic() if now is None else now
        key = (guild_id, user_id)
        self._cooldowns[key] = current
        if extra_seconds > 0:
            prev_until = self._extra_cooldowns.get(key, current)
            self._extra_cooldowns[key] = max(prev_until, current) + extra_seconds

    def _extend_cooldown(self, guild_id: int, user_id: int, extra_seconds: int, now: Optional[float] = None) -> None:
        if extra_seconds <= 0:
            return
        current = time.monotonic() if now is None else now
        key = (guild_id, user_id)
        prev_until = self._extra_cooldowns.get(key, current)
        self._extra_cooldowns[key] = max(prev_until, current) + extra_seconds

    def _is_message_eligible(self, message: discord.Message, config: Dict[str, Any]) -> bool:
        if not config.get("enabled", False):
            return False
        if message.guild is None or message.author.bot:
            return False
        if not isinstance(message.author, discord.Member):
            return False

        # Thread / Forum channel toggles
        ch = message.channel
        ch_type = getattr(ch, "type", None)
        is_thread = isinstance(ch, getattr(discord, "Thread", ())) or str(ch_type) in (
            "public_thread",
            "private_thread",
            "news_thread",
            "ChannelType.public_thread",
            "ChannelType.private_thread",
            "ChannelType.news_thread",
        )
        parent = getattr(ch, "parent", None)
        parent_type = getattr(parent, "type", None) if parent is not None else None
        is_forum = (
            parent_type == getattr(discord.ChannelType, "forum", "forum")
            or ch_type == getattr(discord.ChannelType, "forum", "forum")
        )
        if is_forum and not config.get("allow_forums", True):
            return False
        if is_thread and not is_forum and not config.get("allow_threads", True):
            return False

        raw_content = getattr(message, "content", None)
        content = raw_content.strip() if isinstance(raw_content, str) else ""
        if config.get("ignore_commands", True) and is_command_message(content):
            return False
        min_len = int(config.get("min_message_length", 3))
        raw_attachments = getattr(message, "attachments", None)
        has_attachments = isinstance(raw_attachments, (list, tuple)) and len(raw_attachments) > 0
        if min_len > 0 and len(content) < min_len and not has_attachments:
            return False

        ignored_channels = set(config.get("ignored_channel_ids", []))
        if message.channel.id in ignored_channels:
            return False
        parent_id = getattr(message.channel, "parent_id", None)
        if parent_id is not None and parent_id in ignored_channels:
            return False

        ignored_roles = set(config.get("ignored_role_ids", []))
        if ignored_roles and any(role.id in ignored_roles for role in message.author.roles):
            return False

        return True

    async def _compute_voter_boost_multiplier(self, user_id: int, config: Dict[str, Any]) -> Tuple[float, bool]:
        """Return `(1.1, True)` for active Top.gg voters (fixed +10% boost), else `(1.0, False)`."""
        voted = await is_topgg_voter(user_id)
        if voted:
            return 1.1, True
        return 1.0, False

    def _build_vote_hint(self, config: Dict[str, Any], lang: str, *, voted: bool) -> Optional[str]:
        if voted:
            return None
        url = get_topgg_vote_url(self.bot)
        return get_string("leveling.vote.hint", lang, percent=10, url=url)

    async def _handle_level_up(
        self,
        *,
        guild: discord.Guild,
        member: discord.Member,
        new_level: int,
        config: Dict[str, Any],
        lang: str,
        xp_gained: int,
        total_xp: int,
        previous_level: Optional[int] = None,
        previous_xp: Optional[int] = None,
        channel: Optional[discord.abc.Messageable] = None,
        voted: bool = False,
    ) -> None:
        added_roles = await apply_role_rewards_for_member(member, new_level, config)

        new_reward_text = ", ".join(r.mention for r in added_roles) if added_roles else ""
        reward_parts: List[str] = []
        if added_roles:
            reward_parts.append(
                get_string(
                    "leveling.level_up.reward_roles",
                    lang,
                    roles=new_reward_text,
                )
            )
        rewards_text = " | ".join(reward_parts)

        if config.get("dm_on_reward", False) and reward_parts:
            dm_avatar = (
                getattr(getattr(member, "display_avatar", None), "url", None)
                if config.get("level_up_show_avatar", True)
                else None
            )
            dm_view = LevelUpView(
                title=f"{EMOJI_LEVELS} {get_string('leveling.level_up.reward_dm_title', lang)}",
                message=get_string(
                    "leveling.level_up.reward_dm_body",
                    lang,
                    guild=guild.name,
                    level=new_level,
                    rewards=rewards_text,
                ),
                accent_color=parse_hex_color(config.get("card_accent_color")),
                avatar_url=dm_avatar,
            )
            try:
                await member.send(view=dm_view, allowed_mentions=discord.AllowedMentions.none())
            except (discord.Forbidden, discord.HTTPException):
                pass

        await self._send_level_up_announcement(
            guild=guild,
            member=member,
            channel=channel,
            new_level=new_level,
            config=config,
            lang=lang,
            xp_gained=xp_gained,
            total_xp=total_xp,
            previous_level=previous_level,
            previous_xp=previous_xp,
            rewards_text=rewards_text,
            new_reward_text=new_reward_text,
            voted=voted,
        )

    async def _send_level_up_announcement(
        self,
        message: Optional[discord.Message] = None,
        new_level: int = 1,
        config: Optional[Dict[str, Any]] = None,
        lang: str = "en",
        *,
        guild: Optional[discord.Guild] = None,
        member: Optional[discord.Member] = None,
        channel: Optional[discord.abc.Messageable] = None,
        xp_gained: int = 0,
        total_xp: int = 0,
        previous_level: Optional[int] = None,
        previous_xp: Optional[int] = None,
        rewards_text: str = "",
        new_reward_text: str = "",
        voted: bool = False,
    ) -> None:
        cfg = config or {}
        target_guild = guild or (message.guild if message is not None else None)
        target_member = member or (message.author if message is not None else None)
        target_channel = channel or (message.channel if message is not None else None)
        if target_guild is None or target_member is None:
            return

        mode = cfg.get("announce_mode", "current")
        if mode == "off":
            return

        vote_footer = self._build_vote_hint(cfg, lang, voted=voted)
        view = build_level_up_card(
            member=target_member,
            guild=target_guild,
            new_level=new_level,
            config=cfg,
            lang=lang,
            xp_gained=xp_gained,
            total_xp=total_xp,
            previous_level=previous_level,
            previous_xp=previous_xp,
            rewards_text=rewards_text,
            new_reward_text=new_reward_text,
            channel=target_channel,
            vote_footer=vote_footer,
        )
        delete_after = int(cfg.get("announce_delete_after_seconds", 0) or 0)
        send_kwargs: Dict[str, Any] = {
            "view": view,
            "allowed_mentions": build_level_up_allowed_mentions(cfg),
        }
        if delete_after > 0:
            send_kwargs["delete_after"] = delete_after

        if mode == "current" and target_channel is not None:
            try:
                await target_channel.send(**send_kwargs)
            except (discord.Forbidden, discord.HTTPException):
                pass
        elif mode == "channel":
            ch_id = cfg.get("announce_channel_id")
            target = target_guild.get_channel(int(ch_id)) if ch_id else None
            if target is not None:
                try:
                    await target.send(**send_kwargs)
                except (discord.Forbidden, discord.HTTPException):
                    pass
        elif mode == "dm":
            try:
                await target_member.send(view=view, allowed_mentions=discord.AllowedMentions.none())
            except (discord.Forbidden, discord.HTTPException):
                pass

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None or message.author.bot:
            return

        # If this user has an active /leveling import upload session in this channel, ingest attachments
        session_key = (int(message.guild.id), int(message.channel.id), int(message.author.id))
        active_wizard = self._import_sessions.get(session_key)
        if active_wizard is not None and active_wizard.listening:
            raw_atts = getattr(message, "attachments", None)
            if isinstance(raw_atts, (list, tuple)) and len(raw_atts) > 0:
                await active_wizard.ingest_attachments(list(raw_atts))
                return

        if not hasattr(self.bot, "server_settings"):
            return

        settings = await self.bot.server_settings.get_settings(message.guild.id)
        config = normalize_leveling_config(settings.get("leveling"))
        if not self._is_message_eligible(message, config):
            return

        now = time.monotonic()
        if self._is_on_cooldown(message.guild.id, message.author.id, config["cooldown_seconds"], now=now):
            extra_burst = self._antispam.record_cooldown_burst(
                message.guild.id, message.author.id, config["anti_spam"]
            )
            if extra_burst > 0:
                self._extend_cooldown(message.guild.id, message.author.id, extra_burst, now=now)
            return

        self._antispam.reset_burst(message.guild.id, message.author.id)
        self._record_cooldown(message.guild.id, message.author.id, now=now)

        curve_cfg = config["curve"]
        before = await self.store.get_user_stats(message.guild.id, message.author.id)
        old_level, _, _ = level_from_xp(before["xp"], curve_cfg)

        base_gain = random.randint(config["xp_min"], config["xp_max"])
        mult = compute_effective_multiplier(
            config,
            message.channel.id,
            [r.id for r in message.author.roles],
            parent_channel_id=getattr(message.channel, "parent_id", None),
        )

        # Attachment & long-message bonuses
        if getattr(message, "attachments", None) and float(config.get("attachment_bonus_multiplier", 1.0)) > 1.0:
            mult *= float(config["attachment_bonus_multiplier"])
        content_text = (getattr(message, "content", "") or "").strip()
        long_thresh = int(config.get("long_message_threshold", 0))
        if long_thresh > 0 and len(content_text) >= long_thresh:
            mult *= float(config.get("long_message_bonus_multiplier", 1.0))

        # Top.gg voter boost
        voter_mult, is_voter = await self._compute_voter_boost_multiplier(message.author.id, config)
        mult *= voter_mult

        gain = apply_xp_multiplier(base_gain, mult)

        # Customizable anti-spam & behavior penalties
        spam_result = self._antispam.evaluate(
            message.guild.id,
            message.author.id,
            content_text,
            gain,
            config["anti_spam"],
            now=now,
        )
        if spam_result.extra_cooldown > 0:
            self._extend_cooldown(message.guild.id, message.author.id, spam_result.extra_cooldown, now=now)
        if spam_result.xp_delta == 0:
            return

        after = await self.store.add_xp(
            message.guild.id,
            message.author.id,
            spam_result.xp_delta,
            increment_messages=spam_result.xp_delta > 0,
            track_weekly=bool(config.get("track_weekly", True)),
            track_monthly=bool(config.get("track_monthly", True)),
        )
        new_level, _, _ = level_from_xp(after["xp"], curve_cfg)

        if new_level > old_level:
            lang = await resolve_locale(message)
            await self._handle_level_up(
                guild=message.guild,
                member=message.author,
                new_level=new_level,
                config=config,
                lang=lang,
                xp_gained=spam_result.xp_delta,
                total_xp=after["xp"],
                previous_level=old_level,
                previous_xp=before["xp"],
                channel=message.channel,
                voted=is_voter,
            )

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        if member.bot or not hasattr(self.bot, "server_settings"):
            return
        config = await get_leveling_config(self.bot.server_settings, member.guild.id)
        if config.get("reset_on_leave", False):
            await self.store.reset_user(member.guild.id, member.id)

    # ------------------------------------------------------------------
    # Background Tasks: Voice Chat XP & Maintenance (Decay + Period Pruning)
    # ------------------------------------------------------------------

    async def process_voice_tick_for_guild(self, guild: discord.Guild) -> int:
        """Award one minute of Voice Chat XP to eligible members in `guild`."""
        if not hasattr(self.bot, "server_settings"):
            return 0
        settings = await self.bot.server_settings.get_settings(guild.id)
        config = normalize_leveling_config(settings.get("leveling"))
        if not config["enabled"] or not config["voice_enabled"]:
            return 0

        ignored_vc = set(config.get("voice_ignored_channel_ids", [])) | set(config.get("ignored_channel_ids", []))
        ignored_roles = set(config.get("ignored_role_ids", []))
        afk_ch_id = getattr(getattr(guild, "afk_channel", None), "id", None)
        min_members = int(config.get("voice_min_members", 2))
        base_vc_xp = int(config.get("voice_xp_per_minute", 10))
        curve_cfg = config["curve"]
        awarded = 0

        for vc in getattr(guild, "voice_channels", []) or []:
            if vc.id in ignored_vc:
                continue
            if config.get("voice_ignore_afk", True) and afk_ch_id is not None and vc.id == afk_ch_id:
                continue
            humans = [m for m in getattr(vc, "members", []) or [] if not getattr(m, "bot", False)]
            if len(humans) < min_members:
                continue

            for member in humans:
                vs = getattr(member, "voice", None)
                if vs is None:
                    continue
                if config.get("voice_ignore_muted", True) and (getattr(vs, "self_mute", False) or getattr(vs, "mute", False)):
                    continue
                if config.get("voice_ignore_deafened", True) and (getattr(vs, "self_deaf", False) or getattr(vs, "deaf", False)):
                    continue
                if ignored_roles and any(r.id in ignored_roles for r in getattr(member, "roles", [])):
                    continue

                mult = compute_effective_multiplier(
                    config,
                    vc.id,
                    [r.id for r in getattr(member, "roles", [])],
                    parent_channel_id=getattr(vc, "category_id", None),
                )
                voter_mult, is_voter = await self._compute_voter_boost_multiplier(member.id, config)
                gain = apply_xp_multiplier(base_vc_xp, mult * voter_mult)

                before = await self.store.get_user_stats(guild.id, member.id)
                old_level, _, _ = level_from_xp(before["xp"], curve_cfg)
                after = await self.store.add_xp(
                    guild.id,
                    member.id,
                    gain,
                    increment_messages=False,
                    track_weekly=bool(config.get("track_weekly", True)),
                    track_monthly=bool(config.get("track_monthly", True)),
                )
                new_level, _, _ = level_from_xp(after["xp"], curve_cfg)
                awarded += 1

                if new_level > old_level:
                    lang = await resolve_locale(member)
                    announce_ch = vc if config.get("announce_mode") == "current" else None
                    await self._handle_level_up(
                        guild=guild,
                        member=member,
                        new_level=new_level,
                        config=config,
                        lang=lang,
                        xp_gained=gain,
                        total_xp=after["xp"],
                        previous_level=old_level,
                        previous_xp=before["xp"],
                        channel=announce_ch,
                        voted=is_voter,
                    )

        return awarded

    @tasks.loop(minutes=1)
    async def voice_xp_loop(self) -> None:
        for guild in list(getattr(self.bot, "guilds", []) or []):
            try:
                await self.process_voice_tick_for_guild(guild)
            except Exception:
                continue

    @voice_xp_loop.before_loop
    async def _before_voice_xp_loop(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(hours=6)
    async def maintenance_loop(self) -> None:
        # 1. Always delete expired weekly/monthly period rows so old data never wastes storage
        try:
            await self.store.prune_expired_periods()
        except Exception:
            pass

        # 2. Apply inactivity XP decay for guilds that explicitly enabled it
        if not hasattr(self.bot, "server_settings"):
            return
        for guild in list(getattr(self.bot, "guilds", []) or []):
            try:
                config = await get_leveling_config(self.bot.server_settings, guild.id)
                if not config["enabled"] or not config["decay_enabled"]:
                    continue
                await self.store.apply_inactivity_decay(
                    guild.id,
                    inactive_days=config["decay_inactive_days"],
                    mode=config["decay_mode"],
                    amount=config["decay_amount"],
                    min_xp=config["decay_min_xp"],
                )
            except Exception:
                continue

    @maintenance_loop.before_loop
    async def _before_maintenance_loop(self) -> None:
        await self.bot.wait_until_ready()

    # ------------------------------------------------------------------
    # Public Slash Commands: /rank, /leaderboard
    # ------------------------------------------------------------------

    @app_commands.command(name="rank", description="View your or another member's level and XP progress")
    @app_commands.guild_only()
    @app_commands.describe(member="Member to check rank for (defaults to yourself)")
    async def rank_cmd(
        self,
        interaction: discord.Interaction,
        member: Optional[discord.Member] = None,
    ) -> None:
        lang = await resolve_locale(interaction)
        config = await get_leveling_config(self.bot.server_settings, interaction.guild.id)
        if not config["enabled"]:
            await interaction.response.send_message(
                view=template.error(
                    get_string("leveling.error.disabled_title", lang),
                    get_string("leveling.error.disabled", lang),
                ),
                ephemeral=True,
            )
            return

        target = member or interaction.user
        stats = await self.store.get_user_stats(interaction.guild.id, target.id)
        rank = await self.store.get_user_rank(interaction.guild.id, target.id)
        if stats["xp"] <= 0 or rank is None:
            await interaction.response.send_message(
                view=template.warning(
                    get_string("leveling.error.no_data_title", lang),
                    get_string("leveling.error.no_data", lang, user=target.display_name),
                ),
                ephemeral=True,
            )
            return

        level, current_xp, needed_xp = level_from_xp(stats["xp"], config["curve"])
        weekly_xp = None
        monthly_xp = None
        if config.get("track_weekly", True):
            wk_stats = await self.store.get_user_stats(interaction.guild.id, target.id, period="weekly")
            weekly_xp = wk_stats["xp"]
        if config.get("track_monthly", True):
            mo_stats = await self.store.get_user_stats(interaction.guild.id, target.id, period="monthly")
            monthly_xp = mo_stats["xp"]

        _, is_voter = await self._compute_voter_boost_multiplier(target.id, config)
        vote_hint = self._build_vote_hint(config, lang, voted=is_voter)

        view = RankCardView(
            member=target,
            level=level,
            current_xp=current_xp,
            needed_xp=needed_xp,
            total_xp=stats["xp"],
            rank=rank,
            messages=stats["messages"],
            lang=lang,
            accent_color=parse_hex_color(config.get("card_accent_color")),
            voter_boost_active=is_voter,
            voter_boost_percent=10,
            vote_hint_text=vote_hint,
            weekly_xp=weekly_xp,
            monthly_xp=monthly_xp,
        )
        await interaction.response.send_message(view=view)

    @app_commands.command(name="leaderboard", description="View the server XP leaderboard")
    @app_commands.guild_only()
    @app_commands.describe(period="Leaderboard timeframe (all-time, weekly, or monthly)")
    @app_commands.choices(
        period=[
            app_commands.Choice(name="All-Time", value="all"),
            app_commands.Choice(name="Weekly", value="weekly"),
            app_commands.Choice(name="Monthly", value="monthly"),
        ]
    )
    async def leaderboard_cmd(
        self,
        interaction: discord.Interaction,
        period: Optional[str] = "all",
    ) -> None:
        lang = await resolve_locale(interaction)
        config = await get_leveling_config(self.bot.server_settings, interaction.guild.id)
        if not config["enabled"]:
            await interaction.response.send_message(
                view=template.error(
                    get_string("leveling.error.disabled_title", lang),
                    get_string("leveling.error.disabled", lang),
                ),
                ephemeral=True,
            )
            return

        chosen_period = period if period in LEADERBOARD_PERIODS else "all"
        if chosen_period == "weekly" and not config.get("track_weekly", True):
            chosen_period = "all"
        if chosen_period == "monthly" and not config.get("track_monthly", True):
            chosen_period = "all"

        view = LeaderboardView(
            interaction.guild,
            interaction.user,
            self.store,
            lang,
            accent_color=parse_hex_color(config.get("card_accent_color")),
            period=chosen_period,
            curve_config=config["curve"],
            track_weekly=bool(config.get("track_weekly", True)),
            track_monthly=bool(config.get("track_monthly", True)),
        )
        await view.build()
        await interaction.response.send_message(
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    # ------------------------------------------------------------------
    # Admin Slash Command Group: /leveling
    # ------------------------------------------------------------------

    @leveling_group.command(name="toggle", description="Enable or disable leveling in this server")
    async def leveling_toggle(self, interaction: discord.Interaction) -> None:
        lang = await resolve_locale(interaction)
        cfg = await get_leveling_config(self.bot.server_settings, interaction.guild.id)
        cfg["enabled"] = not cfg["enabled"]
        await save_leveling_config(self.bot.server_settings, interaction.guild.id, cfg)

        status_key = "leveling.settings.enabled_yes" if cfg["enabled"] else "leveling.settings.enabled_no"
        await interaction.response.send_message(
            view=template.success(
                get_string("leveling.admin.toggle_title", lang),
                get_string("leveling.admin.toggle_desc", lang, status=get_string(status_key, lang)),
            ),
            ephemeral=True,
        )

    @leveling_group.command(name="reward-add", description="Add a role reward for reaching a specific level")
    @app_commands.describe(level="Level required to earn the role (1-1000)", role="Role to award")
    async def leveling_reward_add(
        self,
        interaction: discord.Interaction,
        level: app_commands.Range[int, 1, 1000],
        role: discord.Role,
    ) -> None:
        lang = await resolve_locale(interaction)
        cfg = await get_leveling_config(self.bot.server_settings, interaction.guild.id)
        cfg["role_rewards"][str(level)] = role.id
        await save_leveling_config(self.bot.server_settings, interaction.guild.id, cfg)

        await interaction.response.send_message(
            view=template.success(
                get_string("leveling.admin.reward_added_title", lang),
                get_string("leveling.admin.reward_added_desc", lang, level=level, role=role.mention),
            ),
            ephemeral=True,
        )

    @leveling_group.command(name="reward-remove", description="Remove a level role reward")
    @app_commands.describe(level="Level whose role reward should be removed")
    async def leveling_reward_remove(
        self,
        interaction: discord.Interaction,
        level: app_commands.Range[int, 1, 1000],
    ) -> None:
        lang = await resolve_locale(interaction)
        cfg = await get_leveling_config(self.bot.server_settings, interaction.guild.id)
        if str(level) not in cfg["role_rewards"]:
            await interaction.response.send_message(
                view=template.error(
                    get_string("leveling.admin.reward_missing_title", lang),
                    get_string("leveling.admin.reward_missing_desc", lang, level=level),
                ),
                ephemeral=True,
            )
            return

        del cfg["role_rewards"][str(level)]
        await save_leveling_config(self.bot.server_settings, interaction.guild.id, cfg)

        await interaction.response.send_message(
            view=template.success(
                get_string("leveling.admin.reward_removed_title", lang),
                get_string("leveling.admin.reward_removed_desc", lang, level=level),
            ),
            ephemeral=True,
        )

    @leveling_group.command(name="rewards", description="List configured level role rewards")
    async def leveling_rewards(self, interaction: discord.Interaction) -> None:
        lang = await resolve_locale(interaction)
        cfg = await get_leveling_config(self.bot.server_settings, interaction.guild.id)
        rewards = cfg["role_rewards"]
        if not rewards:
            body = get_string("leveling.settings.level_roles_empty", lang)
        else:
            lines = [
                get_string("leveling.admin.reward_row", lang, level=int(lvl), role=f"<@&{rid}>")
                for lvl, rid in sorted(rewards.items(), key=lambda kv: int(kv[0]))
            ]
            body = "\n".join(lines)

        await interaction.response.send_message(
            view=template.message(
                title=get_string("leveling.settings.level_roles_title", lang),
                message=get_string("leveling.settings.level_roles_desc", lang, roles=body),
            ),
            ephemeral=True,
        )

    @leveling_group.command(name="set-xp", description="Set a member's total XP")
    @app_commands.describe(member="Target member", xp="New total XP value (0 or higher)")
    async def leveling_set_xp(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        xp: app_commands.Range[int, 0, 100_000_000],
    ) -> None:
        lang = await resolve_locale(interaction)
        cfg = await get_leveling_config(self.bot.server_settings, interaction.guild.id)
        updated = await self.store.set_xp(interaction.guild.id, member.id, xp)
        new_level, _, _ = level_from_xp(updated["xp"], cfg["curve"])

        await apply_role_rewards_for_member(member, new_level, cfg)

        await _emit_modlog(
            self.bot,
            interaction.guild.id,
            "leveling_set_xp",
            get_string(
                "leveling.modlog.set_xp",
                lang,
                moderator=interaction.user.mention,
                user=member.mention,
                xp=f"{updated['xp']:,}",
                level=new_level,
            ),
            action_by=interaction.user,
        )

        await interaction.response.send_message(
            view=template.success(
                get_string("leveling.admin.set_xp_title", lang),
                get_string(
                    "leveling.admin.set_xp_desc",
                    lang,
                    user=member.mention,
                    xp=f"{updated['xp']:,}",
                    level=new_level,
                ),
            ),
            ephemeral=True,
        )

    @leveling_group.command(name="reset", description="Reset a member's XP and level")
    @app_commands.describe(member="Target member to reset")
    async def leveling_reset(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
    ) -> None:
        lang = await resolve_locale(interaction)
        await self.store.reset_user(interaction.guild.id, member.id)

        await _emit_modlog(
            self.bot,
            interaction.guild.id,
            "leveling_reset",
            get_string(
                "leveling.modlog.reset",
                lang,
                moderator=interaction.user.mention,
                user=member.mention,
            ),
            action_by=interaction.user,
        )

        await interaction.response.send_message(
            view=template.success(
                get_string("leveling.reset_xp.title", lang),
                get_string("leveling.reset_xp.user_desc", lang, user=member.mention),
            ),
            ephemeral=True,
        )

    @leveling_group.command(name="import", description="Import levels and XP from another bot")
    async def leveling_import(self, interaction: discord.Interaction) -> None:
        lang = await resolve_locale(interaction)
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(
                view=template.error(
                    get_string("leveling.error.no_perm_title", lang),
                    get_string("leveling.error.manage_guild_required", lang),
                ),
                ephemeral=True,
            )
            return

        cfg = await get_leveling_config(self.bot.server_settings, interaction.guild.id)
        if not cfg["enabled"]:
            await interaction.response.send_message(
                view=template.error(
                    get_string("leveling.error.disabled_title", lang),
                    get_string("leveling.error.disabled", lang),
                ),
                ephemeral=True,
            )
            return

        view = LevelingImportWizardView(
            cog=self,
            guild=interaction.guild,
            channel_id=interaction.channel_id,
            user=interaction.user,
            lang=lang,
        )
        await interaction.response.send_message(view=view, ephemeral=True)
        try:
            view.message = await interaction.original_response()
        except Exception:
            pass

    @leveling_group.command(name="settings", description="Open the interactive leveling settings dashboard")
    async def leveling_settings(self, interaction: discord.Interaction) -> None:
        lang = await resolve_locale(interaction)
        await interaction.response.defer(ephemeral=True)
        view = LevelingDashboardView(
            self.bot,
            self.bot.server_settings,
            interaction.guild,
            interaction.user,
            lang=lang,
        )
        await view.build(lang=lang)
        await interaction.followup.send(view=view, ephemeral=True)


register_dashboard_button(LevelingDashButton)
register_leveling_settings()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(LevelingCog(bot))
