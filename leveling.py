"""Nite-Pebbles Leveling & XP system.

Provides passive message XP with cooldowns, deterministic level curves,
role rewards (stacking or replacing), level-up announcements, paginated
leaderboards, V2 rank cards, /dashboard configuration, /ask settings
registry integration, and optional moderation_logs emission.
"""

from __future__ import annotations

import copy
import random
import time
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import discord
from discord import app_commands, ui
from discord.ext import commands

from core.db_manager import db
from locales import get_string, resolve_locale
from pebble_utils import register_dashboard_button, unregister_dashboard_button
from ui_templates import template

# Custom NiteBot emojis (no standard Unicode emojis)
EMOJI_SUCCESS = "<:ch:1481722599590334565>"
EMOJI_ERROR = "<:cr:1481722596327297177>"
EMOJI_WARN = "<:wn:1520360511039082537>"
EMOJI_STATS = "<:cb:1494012289601503324>"
EMOJI_CONFIG = "<:cobo:1493663694289371360>"
EMOJI_ROLES = "<:hub:1495443239237324922>"

ANNOUNCE_MODES: Tuple[str, ...] = ("current", "channel", "dm", "off")
COMMAND_PREFIXES: Tuple[str, ...] = ("/", "!", "?", ".")
DEFAULT_ACCENT_COLOR = "#5865F2"
LEADERBOARD_PAGE_SIZE = 10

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
    "level_up_message": "",
    "announce_delete_after_seconds": 0,
    "card_accent_color": DEFAULT_ACCENT_COLOR,
    "dm_on_reward": False,
    "reset_on_leave": False,
    "ignored_channel_ids": [],
    "ignored_role_ids": [],
    "role_rewards": {},
    "stack_rewards": True,
}


# ---------------------------------------------------------------------------
# Pure XP Curve, Progress Bar, Multiplier, Color & Role Reward Helpers
# ---------------------------------------------------------------------------

def xp_for_level(level: int) -> int:
    """XP required to advance from `level` to `level + 1`."""
    if level < 0:
        return 0
    return 5 * (level ** 2) + 50 * level + 100


def total_xp_for_level(level: int) -> int:
    """Total cumulative XP required to reach `level` from level 0."""
    if level <= 0:
        return 0
    return sum(xp_for_level(lvl) for lvl in range(level))


def level_from_xp(total_xp: int) -> Tuple[int, int, int]:
    """Return `(level, current_level_xp, needed_for_next_level)` for `total_xp`."""
    remaining = max(0, int(total_xp))
    level = 0
    while True:
        needed = xp_for_level(level)
        if remaining < needed:
            return level, remaining, needed
        remaining -= needed
        level += 1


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


def render_level_up_message(
    template_str: str,
    *,
    user: str,
    level: int,
    xp: int,
    total_xp: int,
    rewards: str = "",
) -> str:
    """Safely render a custom level-up message template with supported placeholders."""
    rendered = str(template_str)
    replacements = {
        "{user}": str(user),
        "{level}": str(level),
        "{xp}": f"{int(xp):,}",
        "{total_xp}": f"{int(total_xp):,}",
        "{rewards}": str(rewards),
    }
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

    raw_msg = raw.get("level_up_message", cfg["level_up_message"])
    cfg["level_up_message"] = str(raw_msg).strip()[:500] if raw_msg is not None else ""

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
    """SQL-only persistence layer for per-guild user XP and message counts."""

    def __init__(self, db_manager=db):
        self._db = db_manager
        self._schema_ready = False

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
                    PRIMARY KEY (guild_id, user_id)
                );
                CREATE INDEX IF NOT EXISTS idx_pebbles_leveling_guild_xp
                    ON pebbles_leveling_users (guild_id, xp DESC, user_id ASC);
                """
            )
        self._schema_ready = True

    @staticmethod
    def _fallback_key(guild_id: int) -> str:
        return f"leveling_guild_{int(guild_id)}"

    async def _load_fallback_guild(self, guild_id: int) -> Dict[str, Dict[str, int]]:
        raw = await self._db.get_global_data(self._fallback_key(guild_id))
        return dict(raw) if isinstance(raw, dict) else {}

    async def _save_fallback_guild(self, guild_id: int, data: Dict[str, Dict[str, int]]) -> None:
        await self._db.save_global_data(self._fallback_key(guild_id), data)

    async def get_user_stats(self, guild_id: int, user_id: int) -> Dict[str, int]:
        gid, uid = int(guild_id), int(user_id)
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
    ) -> Dict[str, int]:
        gid, uid = int(guild_id), int(user_id)
        msg_inc = 1 if increment_messages else 0
        if self._has_pool():
            await self.ensure_schema()
            async with self._db.pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    INSERT INTO pebbles_leveling_users (guild_id, user_id, xp, messages, updated_at)
                    VALUES ($1, $2, GREATEST(0, $3), $4, CURRENT_TIMESTAMP)
                    ON CONFLICT (guild_id, user_id) DO UPDATE SET
                        xp = GREATEST(0, pebbles_leveling_users.xp + $3),
                        messages = pebbles_leveling_users.messages + $4,
                        updated_at = CURRENT_TIMESTAMP
                    RETURNING xp, messages
                    """,
                    gid,
                    uid,
                    int(delta_xp),
                    msg_inc,
                )
            return {"xp": int(row["xp"]), "messages": int(row["messages"])}

        guild_data = await self._load_fallback_guild(gid)
        cur = guild_data.get(str(uid), {"xp": 0, "messages": 0})
        new_entry = {
            "xp": max(0, int(cur.get("xp", 0)) + int(delta_xp)),
            "messages": int(cur.get("messages", 0)) + msg_inc,
        }
        guild_data[str(uid)] = new_entry
        await self._save_fallback_guild(gid, guild_data)
        return new_entry

    async def set_xp(self, guild_id: int, user_id: int, xp: int) -> Dict[str, int]:
        gid, uid, clamped = int(guild_id), int(user_id), max(0, int(xp))
        if self._has_pool():
            await self.ensure_schema()
            async with self._db.pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    INSERT INTO pebbles_leveling_users (guild_id, user_id, xp, messages, updated_at)
                    VALUES ($1, $2, $3, 0, CURRENT_TIMESTAMP)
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
        new_entry = {"xp": clamped, "messages": int(cur.get("messages", 0))}
        guild_data[str(uid)] = new_entry
        await self._save_fallback_guild(gid, guild_data)
        return new_entry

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
            return

        guild_data = await self._load_fallback_guild(gid)
        if str(uid) in guild_data:
            del guild_data[str(uid)]
            await self._save_fallback_guild(gid, guild_data)

    async def get_leaderboard(
        self,
        guild_id: int,
        limit: int = LEADERBOARD_PAGE_SIZE,
        offset: int = 0,
    ) -> Tuple[List[Dict[str, int]], int]:
        gid = int(guild_id)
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

    async def get_user_rank(self, guild_id: int, user_id: int) -> Optional[int]:
        gid, uid = int(guild_id), int(user_id)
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
        avatar_url = member.display_avatar.url if getattr(member, "display_avatar", None) else None
        children: List[ui.Item] = [
            ui.TextDisplay(content=f"## {title}"),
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

        self.add_item(ui.Container(*children, accent_colour=accent_color or discord.Color.blurple()))


class LevelUpView(ui.LayoutView):
    """Components V2 container for level-up announcements."""

    def __init__(
        self,
        title: str,
        message: str,
        accent_color: Optional[discord.Color] = None,
    ):
        super().__init__(timeout=None)
        self.add_item(
            ui.Container(
                ui.TextDisplay(content=f"## {EMOJI_SUCCESS} {title}"),
                ui.Separator(visible=True),
                ui.TextDisplay(content=message),
                accent_colour=accent_color or discord.Color.blurple(),
            )
        )


class LeaderboardView(ui.LayoutView):
    """Paginated Components V2 leaderboard for /leaderboard."""

    def __init__(
        self,
        guild: discord.Guild,
        viewer: discord.abc.User,
        store: LevelingStore,
        lang: str,
        page: int = 0,
        accent_color: Optional[discord.Color] = None,
    ):
        super().__init__(timeout=180)
        self.guild = guild
        self.viewer = viewer
        self.store = store
        self.lang = lang
        self.page = max(0, page)
        self.total_pages = 1
        self.accent_color = accent_color or discord.Color.blurple()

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

    async def build(self) -> None:
        self.clear_items()
        offset = self.page * LEADERBOARD_PAGE_SIZE
        entries, total = await self.store.get_leaderboard(
            self.guild.id,
            limit=LEADERBOARD_PAGE_SIZE,
            offset=offset,
        )
        self.total_pages = max(1, (total + LEADERBOARD_PAGE_SIZE - 1) // LEADERBOARD_PAGE_SIZE)
        if self.page >= self.total_pages:
            self.page = self.total_pages - 1
            offset = self.page * LEADERBOARD_PAGE_SIZE
            entries, total = await self.store.get_leaderboard(
                self.guild.id,
                limit=LEADERBOARD_PAGE_SIZE,
                offset=offset,
            )

        title = get_string("leveling.leaderboard.title", self.lang)
        lines: List[str] = []
        if not entries:
            body_text = get_string("leveling.leaderboard.empty", self.lang)
        else:
            for idx, row in enumerate(entries, start=offset + 1):
                lvl, _, _ = level_from_xp(row["xp"])
                member = self.guild.get_member(row["user_id"])
                name = member.display_name if member else f"<@{row['user_id']}>"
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
            body_text = "\n".join(lines)

        viewer_rank = await self.store.get_user_rank(self.guild.id, self.viewer.id)
        if viewer_rank is not None:
            viewer_stats = await self.store.get_user_stats(self.guild.id, self.viewer.id)
            viewer_lvl, _, _ = level_from_xp(viewer_stats["xp"])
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
                "leveling.leaderboard.footer_unranked",
                self.lang,
                page=self.page + 1,
                pages=self.total_pages,
            )

        self.add_item(
            ui.Container(
                ui.TextDisplay(content=f"## {title}"),
                ui.Separator(visible=True),
                ui.TextDisplay(content=body_text),
                ui.Separator(visible=True),
                ui.TextDisplay(content=f"-# {footer_text}"),
                accent_colour=self.accent_color,
            )
        )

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
    """Modal for editing custom level-up message template and auto-delete timer."""

    def __init__(self, parent_view: "LevelingDashboardView", config: Dict[str, Any], lang: str):
        super().__init__(title=get_string("leveling.modal.template_title", lang))
        self.parent_view = parent_view
        self.lang = lang
        if hasattr(ui, "TextDisplay"):
            self.add_item(ui.TextDisplay(content=get_string("leveling.modal.template_help", lang)))
        self.template_input = ui.TextInput(
            label=get_string("leveling.modal.template_label", lang),
            placeholder=get_string("leveling.modal.template_placeholder", lang),
            default=config.get("level_up_message", ""),
            required=False,
            style=discord.TextStyle.paragraph,
            max_length=500,
        )
        self.delete_after_input = ui.TextInput(
            label=get_string("leveling.modal.delete_after_label", lang),
            default=str(config.get("announce_delete_after_seconds", 0)),
            required=True,
            max_length=3,
        )
        self.add_item(self.template_input)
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
        cfg["level_up_message"] = (self.template_input.value or "").strip()[:500]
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


# ---------------------------------------------------------------------------
# Multi-Tab Components V2 Dashboard
# ---------------------------------------------------------------------------

class LevelingDashboardView(ui.LayoutView):
    """Rich multi-tab Components V2 settings panel for /dashboard and /leveling settings."""

    TABS: Tuple[str, ...] = ("general", "multipliers", "announcements", "rewards", "ignores")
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
    ):
        super().__init__(timeout=None)
        self.bot = bot
        self.server_settings = server_settings
        self.guild = guild
        self.user = user
        self.active_tab = active_tab if active_tab in self.TABS else "general"
        self.from_dashboard = from_dashboard
        self._selected_mult_role_id: Optional[int] = None
        self._selected_mult_channel_id: Optional[int] = None
        self._selected_reward_role_id: Optional[int] = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        lang = await resolve_locale(interaction)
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

    def _build_tab_bar(self, lang: str) -> ui.ActionRow:
        tab_labels = {
            "general": get_string("leveling.dashboard.tab_general", lang),
            "multipliers": get_string("leveling.dashboard.tab_multipliers", lang),
            "announcements": get_string("leveling.dashboard.tab_announcements", lang),
            "rewards": get_string("leveling.dashboard.tab_rewards", lang),
            "ignores": get_string("leveling.dashboard.tab_ignores", lang),
        }
        buttons: List[ui.Button] = []
        for tab_id in self.TABS:
            btn = ui.Button(
                label=tab_labels[tab_id][:80],
                style=discord.ButtonStyle.primary if self.active_tab == tab_id else discord.ButtonStyle.secondary,
                disabled=self.active_tab == tab_id,
            )

            async def _switch(interaction: discord.Interaction, target_tab: str = tab_id):
                self.active_tab = target_tab
                await self.build()
                await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

            btn.callback = _switch
            buttons.append(btn)
        return ui.ActionRow(*buttons)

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

        # Custom Level-Up Message section
        tpl_preview = (cfg["level_up_message"] or get_string("leveling.dashboard.template_default", lang))[:80]

        async def _edit_tpl(interaction: discord.Interaction):
            cur = await get_leveling_config(self.server_settings, self.guild.id)
            await interaction.response.send_modal(LevelingAnnounceTemplateModal(self, cur, lang))

        items.append(
            self._make_edit_section(
                get_string("leveling.dashboard.custom_message_label", lang),
                tpl_preview,
                lang,
                _edit_tpl,
            )
        )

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
                    else f"Role {rid}"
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

    async def build(self) -> None:
        self.clear_items()
        settings = await self.server_settings.get_settings(self.guild.id)
        lang = settings.get("language", "en") if isinstance(settings, dict) else "en"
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
            ui.TextDisplay(content=f"# {get_string('leveling.settings.title', lang)}\n{subtitle}"),
            accessory=master_btn,
        )

        items: List[Any] = [
            header_section,
            ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            self._build_tab_bar(lang),
            ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
        ]

        if self.active_tab == "general":
            self._build_tab_general(items, cfg, lang)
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
        )
        await view.build()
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
        key="leveling.level_up_message",
        description="Custom level-up message template (placeholders: {user}, {level}, {xp}, {total_xp}, {rewards}).",
        value_type="str",
        default="",
        max_length=500,
        getter=_make_getter("level_up_message"),
        setter=_make_setter("level_up_message"),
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


# ---------------------------------------------------------------------------
# Leveling Cog
# ---------------------------------------------------------------------------

class LevelingCog(commands.Cog):
    """Passive XP engine, /rank, /leaderboard, and /leveling admin commands."""

    leveling_group = app_commands.Group(
        name="leveling",
        description="Configure server leveling, XP, and role rewards",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    def __init__(self, bot: commands.Bot, store: LevelingStore = leveling_store):
        self.bot = bot
        self.store = store
        self._cooldowns: Dict[Tuple[int, int], float] = {}
        register_dashboard_button(LevelingDashButton)
        register_leveling_settings()

    def cog_unload(self) -> None:
        unregister_dashboard_button(LevelingDashButton)

    def _is_on_cooldown(self, guild_id: int, user_id: int, cooldown_seconds: int, now: Optional[float] = None) -> bool:
        if cooldown_seconds <= 0:
            return False
        current = time.monotonic() if now is None else now
        last = self._cooldowns.get((guild_id, user_id))
        if last is not None and (current - last) < cooldown_seconds:
            return True
        return False

    def _record_cooldown(self, guild_id: int, user_id: int, now: Optional[float] = None) -> None:
        self._cooldowns[(guild_id, user_id)] = time.monotonic() if now is None else now

    def _is_message_eligible(self, message: discord.Message, config: Dict[str, Any]) -> bool:
        if not config.get("enabled", False):
            return False
        if message.guild is None or message.author.bot:
            return False
        if not isinstance(message.author, discord.Member):
            return False

        raw_content = getattr(message, "content", None)
        content = raw_content.strip() if isinstance(raw_content, str) else ""
        if config.get("ignore_commands", True) and is_command_message(content):
            return False
        min_len = int(config.get("min_message_length", 3))
        if min_len > 0 and len(content) < min_len:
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

    async def _send_level_up_announcement(
        self,
        message: discord.Message,
        new_level: int,
        config: Dict[str, Any],
        lang: str,
        *,
        xp_gained: int = 0,
        total_xp: int = 0,
        rewards_text: str = "",
    ) -> None:
        mode = config.get("announce_mode", "current")
        if mode == "off":
            return

        title = get_string("leveling.level_up.title", lang)
        custom_tpl = (config.get("level_up_message") or "").strip()
        if custom_tpl:
            body = render_level_up_message(
                custom_tpl,
                user=message.author.mention,
                level=new_level,
                xp=xp_gained,
                total_xp=total_xp,
                rewards=rewards_text,
            )
        else:
            body = get_string("leveling.level_up.message", lang, user=message.author.mention, level=new_level)
            if rewards_text:
                body = f"{body}\n{rewards_text}"

        accent = parse_hex_color(config.get("card_accent_color"))
        view = LevelUpView(title=title, message=body, accent_color=accent)
        delete_after = int(config.get("announce_delete_after_seconds", 0) or 0)
        send_kwargs: Dict[str, Any] = {"view": view}
        if delete_after > 0:
            send_kwargs["delete_after"] = delete_after

        if mode == "current":
            try:
                await message.channel.send(**send_kwargs)
            except (discord.Forbidden, discord.HTTPException):
                pass
        elif mode == "channel":
            ch_id = config.get("announce_channel_id")
            target = message.guild.get_channel(int(ch_id)) if ch_id else None
            if target is not None:
                try:
                    await target.send(**send_kwargs)
                except (discord.Forbidden, discord.HTTPException):
                    pass
        elif mode == "dm":
            try:
                await message.author.send(view=view)
            except (discord.Forbidden, discord.HTTPException):
                pass

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None or message.author.bot:
            return
        if not hasattr(self.bot, "server_settings"):
            return

        settings = await self.bot.server_settings.get_settings(message.guild.id)
        config = normalize_leveling_config(settings.get("leveling"))
        if not self._is_message_eligible(message, config):
            return

        now = time.monotonic()
        if self._is_on_cooldown(message.guild.id, message.author.id, config["cooldown_seconds"], now=now):
            return
        self._record_cooldown(message.guild.id, message.author.id, now=now)

        before = await self.store.get_user_stats(message.guild.id, message.author.id)
        old_level, _, _ = level_from_xp(before["xp"])

        base_gain = random.randint(config["xp_min"], config["xp_max"])
        mult = compute_effective_multiplier(
            config,
            message.channel.id,
            [r.id for r in message.author.roles],
            parent_channel_id=getattr(message.channel, "parent_id", None),
        )
        gain = apply_xp_multiplier(base_gain, mult)
        after = await self.store.add_xp(message.guild.id, message.author.id, gain, increment_messages=True)
        new_level, _, _ = level_from_xp(after["xp"])

        if new_level > old_level:
            lang = settings.get("language", "en")
            added_roles = await apply_role_rewards_for_member(message.author, new_level, config)

            reward_parts: List[str] = []
            if added_roles:
                reward_parts.append(
                    get_string(
                        "leveling.level_up.reward_roles",
                        lang,
                        roles=", ".join(r.mention for r in added_roles),
                    )
                )
            rewards_text = " | ".join(reward_parts)

            if config.get("dm_on_reward", False) and reward_parts:
                dm_view = LevelUpView(
                    title=get_string("leveling.level_up.reward_dm_title", lang),
                    message=get_string(
                        "leveling.level_up.reward_dm_body",
                        lang,
                        guild=message.guild.name,
                        level=new_level,
                        rewards=rewards_text,
                    ),
                    accent_color=parse_hex_color(config.get("card_accent_color")),
                )
                try:
                    await message.author.send(view=dm_view)
                except (discord.Forbidden, discord.HTTPException):
                    pass

            await self._send_level_up_announcement(
                message,
                new_level,
                config,
                lang,
                xp_gained=gain,
                total_xp=after["xp"],
                rewards_text=rewards_text,
            )

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        if member.bot or not hasattr(self.bot, "server_settings"):
            return
        config = await get_leveling_config(self.bot.server_settings, member.guild.id)
        if config.get("reset_on_leave", False):
            await self.store.reset_user(member.guild.id, member.id)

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

        level, current_xp, needed_xp = level_from_xp(stats["xp"])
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
        )
        await interaction.response.send_message(view=view)

    @app_commands.command(name="leaderboard", description="View the server XP leaderboard")
    @app_commands.guild_only()
    async def leaderboard_cmd(self, interaction: discord.Interaction) -> None:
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

        view = LeaderboardView(
            interaction.guild,
            interaction.user,
            self.store,
            lang,
            accent_color=parse_hex_color(config.get("card_accent_color")),
        )
        await view.build()
        await interaction.response.send_message(view=view)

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
        updated = await self.store.set_xp(interaction.guild.id, member.id, xp)
        new_level, _, _ = level_from_xp(updated["xp"])

        cfg = await get_leveling_config(self.bot.server_settings, interaction.guild.id)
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

    @leveling_group.command(name="settings", description="Open the interactive leveling settings dashboard")
    async def leveling_settings(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        view = LevelingDashboardView(self.bot, self.bot.server_settings, interaction.guild, interaction.user)
        await view.build()
        await interaction.followup.send(view=view, ephemeral=True)


register_dashboard_button(LevelingDashButton)
register_leveling_settings()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(LevelingCog(bot))
