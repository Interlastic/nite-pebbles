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
LEADERBOARD_PAGE_SIZE = 10

DEFAULT_LEVELING_CONFIG: Dict[str, Any] = {
    "enabled": False,
    "cooldown_seconds": 60,
    "xp_min": 15,
    "xp_max": 25,
    "announce_mode": "current",
    "announce_channel_id": None,
    "ignored_channel_ids": [],
    "ignored_role_ids": [],
    "role_rewards": {},
    "stack_rewards": True,
}


# ---------------------------------------------------------------------------
# Pure XP Curve, Progress Bar & Role Reward Helpers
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
) -> None:
    """Safely add/remove role rewards for `member` respecting role hierarchy."""
    guild = member.guild
    me = guild.me
    if not me or not me.guild_permissions.manage_roles:
        return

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

    if roles_to_add:
        try:
            await member.add_roles(*roles_to_add, reason=f"Leveling reward (Level {level})")
        except (discord.Forbidden, discord.HTTPException):
            pass

    if roles_to_remove:
        try:
            await member.remove_roles(*roles_to_remove, reason=f"Leveling reward replace (Level {level})")
        except (discord.Forbidden, discord.HTTPException):
            pass


# ---------------------------------------------------------------------------
# Components V2 Views (Rank Card, Leaderboard, Dashboard)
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

        self.add_item(ui.Container(*children, accent_colour=discord.Color.blurple()))


class LeaderboardView(ui.LayoutView):
    """Paginated Components V2 leaderboard for /leaderboard."""

    def __init__(
        self,
        guild: discord.Guild,
        viewer: discord.abc.User,
        store: LevelingStore,
        lang: str,
        page: int = 0,
    ):
        super().__init__(timeout=180)
        self.guild = guild
        self.viewer = viewer
        self.store = store
        self.lang = lang
        self.page = max(0, page)
        self.total_pages = 1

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
                accent_colour=discord.Color.blurple(),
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
                await interaction.response.edit_message(view=self)

            async def _next(interaction: discord.Interaction):
                self.page = min(self.total_pages - 1, self.page + 1)
                await self.build()
                await interaction.response.edit_message(view=self)

            prev_btn.callback = _prev
            next_btn.callback = _next
            self.add_item(ui.ActionRow(prev_btn, next_btn))


class LevelingXPModal(ui.Modal):
    """Modal for editing XP min/max and cooldown from the dashboard."""

    def __init__(self, parent_view: "LevelingDashboardView", config: Dict[str, Any], lang: str):
        super().__init__(title=get_string("leveling.modal.xp_title", lang))
        self.parent_view = parent_view
        self.lang = lang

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
        self.add_item(self.xp_min_input)
        self.add_item(self.xp_max_input)
        self.add_item(self.cooldown_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            xp_min = int(self.xp_min_input.value.strip())
            xp_max = int(self.xp_max_input.value.strip())
            cooldown = int(self.cooldown_input.value.strip())
            if xp_min < 1 or xp_max < 1 or cooldown < 0:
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
        await save_leveling_config(self.parent_view.server_settings, self.parent_view.guild.id, cfg)

        await self.parent_view.build()
        await interaction.response.edit_message(view=self.parent_view)


class LevelingDashboardView(ui.LayoutView):
    """Components V2 sub-dashboard for /dashboard and /leveling settings."""

    def __init__(self, bot: commands.Bot, server_settings, guild: discord.Guild, user: discord.abc.User):
        super().__init__(timeout=None)
        self.bot = bot
        self.server_settings = server_settings
        self.guild = guild
        self.user = user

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

    async def build(self) -> None:
        self.clear_items()
        settings = await self.server_settings.get_settings(self.guild.id)
        lang = settings.get("language", "en")
        cfg = normalize_leveling_config(settings.get("leveling"))
        enabled = cfg["enabled"]

        status_str = get_string(
            "leveling.settings.enabled_yes" if enabled else "leveling.settings.enabled_no",
            lang,
        )
        announce_label = self._announce_mode_label(cfg["announce_mode"], lang)
        if cfg["announce_mode"] == "channel" and cfg["announce_channel_id"]:
            announce_label = f"{announce_label} (<#{cfg['announce_channel_id']}>)"

        stack_label = get_string(
            "leveling.dashboard.stack_yes" if cfg["stack_rewards"] else "leveling.dashboard.stack_no",
            lang,
        )
        rewards_count = len(cfg["role_rewards"])

        summary = get_string(
            "leveling.dashboard.summary",
            lang,
            status=status_str,
            xp_min=cfg["xp_min"],
            xp_max=cfg["xp_max"],
            cooldown=cfg["cooldown_seconds"],
            announce=announce_label,
            rewards_count=rewards_count,
            stack_mode=stack_label,
        )

        self.add_item(
            ui.Container(
                ui.TextDisplay(content=f"# {get_string('leveling.settings.title', lang)}"),
                ui.Separator(visible=True),
                ui.TextDisplay(content=summary),
                accent_colour=discord.Color.green() if enabled else discord.Color.red(),
            )
        )

        toggle_btn = ui.Button(
            label=get_string(
                "leveling.settings.toggle_disable" if enabled else "leveling.settings.toggle_enable",
                lang,
            ),
            style=discord.ButtonStyle.danger if enabled else discord.ButtonStyle.success,
        )

        async def _toggle(interaction: discord.Interaction):
            cur = await get_leveling_config(self.server_settings, self.guild.id)
            cur["enabled"] = not cur["enabled"]
            await save_leveling_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self)

        toggle_btn.callback = _toggle

        xp_btn = ui.Button(
            label=get_string("leveling.settings.xp_edit_btn", lang),
            style=discord.ButtonStyle.primary,
        )

        async def _edit_xp(interaction: discord.Interaction):
            cur = await get_leveling_config(self.server_settings, self.guild.id)
            await interaction.response.send_modal(LevelingXPModal(self, cur, lang))

        xp_btn.callback = _edit_xp

        announce_btn = ui.Button(
            label=get_string(
                "leveling.settings.announce_cycle_btn",
                lang,
                mode=self._announce_mode_label(cfg["announce_mode"], lang),
            ),
            style=discord.ButtonStyle.secondary,
        )

        async def _cycle_announce(interaction: discord.Interaction):
            cur = await get_leveling_config(self.server_settings, self.guild.id)
            idx = ANNOUNCE_MODES.index(cur["announce_mode"]) if cur["announce_mode"] in ANNOUNCE_MODES else 0
            cur["announce_mode"] = ANNOUNCE_MODES[(idx + 1) % len(ANNOUNCE_MODES)]
            await save_leveling_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self)

        announce_btn.callback = _cycle_announce

        stack_btn = ui.Button(
            label=get_string("leveling.dashboard.toggle_stack_btn", lang),
            style=discord.ButtonStyle.secondary,
        )

        async def _toggle_stack(interaction: discord.Interaction):
            cur = await get_leveling_config(self.server_settings, self.guild.id)
            cur["stack_rewards"] = not cur["stack_rewards"]
            await save_leveling_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self)

        stack_btn.callback = _toggle_stack

        back_btn = ui.Button(
            label=get_string("leveling.settings.nav_prev", lang),
            style=discord.ButtonStyle.secondary,
        )

        async def _back(interaction: discord.Interaction):
            try:
                from dashboard import updateDashboard
            except ImportError:
                await interaction.response.defer()
                return
            await interaction.response.defer()
            await updateDashboard(interaction.message, self.server_settings, self.bot)

        back_btn.callback = _back

        self.add_item(ui.ActionRow(toggle_btn, xp_btn, announce_btn))
        self.add_item(ui.ActionRow(stack_btn, back_btn))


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
        view = LevelingDashboardView(self.bot, self.server_settings, interaction.guild, interaction.user)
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
        value_type="json",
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
    ) -> None:
        mode = config.get("announce_mode", "current")
        if mode == "off":
            return

        title = get_string("leveling.level_up.title", lang)
        body = get_string("leveling.level_up.message", lang, user=message.author.mention, level=new_level)
        view = template.success(title=title, message=body)

        if mode == "current":
            try:
                await message.channel.send(view=view)
            except (discord.Forbidden, discord.HTTPException):
                pass
        elif mode == "channel":
            ch_id = config.get("announce_channel_id")
            target = message.guild.get_channel(int(ch_id)) if ch_id else None
            if target is not None:
                try:
                    await target.send(view=view)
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

        gain = random.randint(config["xp_min"], config["xp_max"])
        after = await self.store.add_xp(message.guild.id, message.author.id, gain, increment_messages=True)
        new_level, _, _ = level_from_xp(after["xp"])

        if new_level > old_level:
            await apply_role_rewards_for_member(message.author, new_level, config)
            lang = settings.get("language", "en")
            await self._send_level_up_announcement(message, new_level, config, lang)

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

        view = LeaderboardView(interaction.guild, interaction.user, self.store, lang)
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
