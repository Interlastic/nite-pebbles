"""Nite-Pebbles Persistent V2 Giveaways system.

Provides SQL-backed giveaways surviving bot restarts, Components V2 cards
with persistent Join/Leave buttons (no reaction spam), optional role & level
requirements, background auto-draw loop, /giveaway admin commands, /ask
helper (`list_active_giveaways`), and optional moderation_logs emission.
"""

from __future__ import annotations

import copy
from datetime import datetime, timezone
import json
import random
import re
import time
import uuid
from typing import Any, Dict, List, Optional, Set, Tuple

import discord
from discord import app_commands, ui
from discord.ext import commands, tasks

from core.db_manager import db
from locales import DISCORD_LOCALE_MAP, SUPPORTED_LANGUAGES, get_string, resolve_locale
from ui_templates import template

# Custom NiteBot emojis (no standard Unicode UI emojis)
EMOJI_SUCCESS = "<:ch:1481722599590334565>"
EMOJI_ERROR = "<:cr:1481722596327297177>"
EMOJI_WARN = "<:wn:1520360511039082537>"
EMOJI_GIFT = "<a:gift:1586105140686102661>"

JOIN_BUTTON_PREFIX = "nite_giveaway:join:"
REROLL_BUTTON_PREFIX = "nite_giveaway:reroll:"
MIN_DURATION_SECONDS = 10
MAX_DURATION_SECONDS = 30 * 24 * 3600  # 30 days

_DURATION_TOKEN_RE = re.compile(r"(\d+)\s*([smhdw])", re.IGNORECASE)
HEX_COLOR_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")
_UNIT_SECONDS = {
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
    "w": 604800,
}

DEFAULT_GIVEAWAYS_CONFIG: Dict[str, Any] = {
    "enabled": True,
    "default_channel_id": None,
    "default_winners": 1,
    "manager_role_ids": [],
    "button_label": "",
    "accent_color": "#5865F2",
    "dm_winners": True,
    "dm_host_on_end": False,
    "winner_message_template": "",
    "no_winner_message_template": "",
    "allow_host_entry": False,
    "bonus_role_entries": {},
    "blocked_role_ids": [],
    "min_account_age_days": 0,
    "ping_winners": True,
}


# ---------------------------------------------------------------------------
# Pure Helpers (Config, Duration, Eligibility, Winner Drawing)
# ---------------------------------------------------------------------------

def normalize_hex_color(raw: Optional[str], default: str = "#5865F2") -> str:
    """Normalize a hex color string to '#RRGGBB', or return `default` if invalid."""
    if not isinstance(raw, str):
        return default
    m = HEX_COLOR_RE.match(raw.strip())
    if not m:
        return default
    return f"#{m.group(1).upper()}"


def parse_hex_color(raw: Optional[str], default: str = "#5865F2") -> discord.Color:
    """Convert a hex color string into a discord.Color."""
    normalized = normalize_hex_color(raw, default=default)
    return discord.Color(int(normalized[1:], 16))


def _dedupe_int_list(raw_list: Any) -> List[int]:
    result: List[int] = []
    for item in raw_list or []:
        if str(item).isdigit():
            val = int(item)
            if val not in result:
                result.append(val)
    return result


def normalize_bonus_role_entries(raw: Any) -> Dict[str, int]:
    """Normalize bonus_role_entries mapping {role_id_str: extra_entries_int (1..20)}."""
    result: Dict[str, int] = {}
    if not isinstance(raw, dict):
        return result
    for k, v in raw.items():
        key = str(k).strip()
        if key.startswith("<@&") and key.endswith(">"):
            key = key[3:-1].strip()
        if not key.isdigit():
            continue
        try:
            bonus = max(1, min(20, int(v)))
        except (TypeError, ValueError):
            continue
        result[key] = bonus
    return result


def normalize_giveaways_config(raw: Any) -> Dict[str, Any]:
    """Merge a guild's raw giveaways config dict with safe defaults and clamping."""
    cfg = copy.deepcopy(DEFAULT_GIVEAWAYS_CONFIG)
    if not isinstance(raw, dict):
        return cfg

    cfg["enabled"] = bool(raw.get("enabled", cfg["enabled"]))

    ch_id = raw.get("default_channel_id")
    cfg["default_channel_id"] = int(ch_id) if ch_id is not None and str(ch_id).isdigit() else None

    try:
        cfg["default_winners"] = max(1, min(20, int(raw.get("default_winners", cfg["default_winners"]))))
    except (TypeError, ValueError):
        pass

    cfg["manager_role_ids"] = _dedupe_int_list(raw.get("manager_role_ids"))

    btn = raw.get("button_label")
    if isinstance(btn, str):
        cfg["button_label"] = btn.strip()[:80]

    cfg["accent_color"] = normalize_hex_color(
        raw.get("accent_color"), default=DEFAULT_GIVEAWAYS_CONFIG["accent_color"]
    )
    cfg["dm_winners"] = bool(raw.get("dm_winners", cfg["dm_winners"]))
    cfg["dm_host_on_end"] = bool(raw.get("dm_host_on_end", cfg["dm_host_on_end"]))

    win_tpl = raw.get("winner_message_template")
    if isinstance(win_tpl, str):
        cfg["winner_message_template"] = win_tpl.strip()[:500]

    no_win_tpl = raw.get("no_winner_message_template")
    if isinstance(no_win_tpl, str):
        cfg["no_winner_message_template"] = no_win_tpl.strip()[:500]

    cfg["allow_host_entry"] = bool(raw.get("allow_host_entry", cfg["allow_host_entry"]))
    cfg["bonus_role_entries"] = normalize_bonus_role_entries(raw.get("bonus_role_entries"))
    cfg["blocked_role_ids"] = _dedupe_int_list(raw.get("blocked_role_ids"))

    try:
        cfg["min_account_age_days"] = max(
            0, min(3650, int(raw.get("min_account_age_days", cfg["min_account_age_days"])))
        )
    except (TypeError, ValueError):
        pass

    cfg["ping_winners"] = bool(raw.get("ping_winners", cfg["ping_winners"]))
    return cfg


def parse_duration(raw: str) -> Optional[int]:
    """Parse a human duration string like '10m', '2h30m', '1d' into seconds.

    Returns None if the string is invalid or outside [10s, 30d].
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None

    # Allow bare integer seconds if desired, or token combinations
    if text.isdigit():
        total = int(text)
    else:
        pos = 0
        total = 0
        for match in _DURATION_TOKEN_RE.finditer(text):
            if text[pos : match.start()].strip():
                return None
            amount = int(match.group(1))
            unit = match.group(2).lower()
            total += amount * _UNIT_SECONDS[unit]
            pos = match.end()
        if pos == 0 or text[pos:].strip():
            return None

    if total < MIN_DURATION_SECONDS or total > MAX_DURATION_SECONDS:
        return None
    return total


def parse_giveaway_duration(
    raw: str,
    *,
    lang: str = "en",
    tz_offset_mins: int = 0,
    now_ts: Optional[int] = None,
) -> Optional[int]:
    """Parse compact durations ('2d 4h') or natural language via cmds.FUNC_timeUtils.parse_time_consume."""
    compact = parse_duration(raw)
    if compact is not None:
        return compact

    if not isinstance(raw, str) or not raw.strip():
        return None

    try:
        from cmds.FUNC_timeUtils import parse_time_consume
    except ImportError:
        return None

    try:
        target_ts, _remaining = parse_time_consume(raw.strip(), lang=lang, tz_offset_mins=tz_offset_mins)
    except Exception:
        return None

    if target_ts is None:
        return None

    base = int(now_ts if now_ts is not None else time.time())
    delta = int(target_ts) - base
    if delta < MIN_DURATION_SECONDS or delta > MAX_DURATION_SECONDS:
        return None
    return delta


def check_entry_eligibility(
    member_role_ids: Set[int],
    user_level: int,
    required_role_id: Optional[int] = None,
    min_level: int = 0,
    *,
    user_id: Optional[int] = None,
    host_id: Optional[int] = None,
    allow_host_entry: bool = True,
    blocked_role_ids: Optional[List[int]] = None,
    min_account_age_days: int = 0,
    account_age_days: Optional[float] = None,
) -> Tuple[bool, Optional[str]]:
    """Check whether a member satisfies giveaway eligibility rules.

    Returns `(eligible, failure_reason_key)` where `failure_reason_key` is
    `None`, `"host"`, `"blocked_role"`, `"account_age"`, `"role"`, or `"level"`.
    """
    if not allow_host_entry and user_id is not None and host_id is not None:
        if int(user_id) == int(host_id):
            return False, "host"

    roles_int = {int(r) for r in member_role_ids}
    blocked_int = {int(r) for r in (blocked_role_ids or [])}
    if blocked_int and (roles_int & blocked_int):
        return False, "blocked_role"

    if int(min_account_age_days or 0) > 0 and account_age_days is not None:
        if float(account_age_days) < float(min_account_age_days):
            return False, "account_age"

    if required_role_id is not None and int(required_role_id) not in roles_int:
        return False, "role"

    if int(min_level or 0) > 0 and int(user_level) < int(min_level):
        return False, "level"

    return True, None


def compute_entrant_weight(
    member_role_ids: Set[int],
    bonus_role_entries: Optional[Dict[str, int]] = None,
) -> int:
    """Compute total ticket weight for an entrant (base 1 + sum of matching role bonuses, max 50)."""
    weight = 1
    if not bonus_role_entries:
        return weight
    roles_str = {str(int(r)) for r in member_role_ids}
    for role_id_str, extra in bonus_role_entries.items():
        if str(role_id_str) in roles_str:
            try:
                weight += max(0, int(extra))
            except (TypeError, ValueError):
                continue
    return min(50, weight)


def draw_winners(
    entrants: List[int],
    winner_count: int,
    *,
    exclude: Optional[Set[int]] = None,
    rng: Optional[random.Random] = None,
    weights: Optional[Dict[int, int]] = None,
) -> List[int]:
    """Randomly sample up to `winner_count` unique winners from `entrants` (optionally weighted)."""
    excluded = {int(uid) for uid in (exclude or set())}
    pool = list(dict.fromkeys(int(uid) for uid in entrants if int(uid) not in excluded))
    if not pool or winner_count <= 0:
        return []
    count = min(int(winner_count), len(pool))
    chooser = rng if rng is not None else random

    if not weights:
        return chooser.sample(pool, count)

    # Weighted sampling without replacement
    remaining = list(pool)
    selected: List[int] = []
    for _ in range(count):
        w_list = [max(1, int(weights.get(uid, 1))) for uid in remaining]
        chosen = chooser.choices(remaining, weights=w_list, k=1)[0]
        selected.append(chosen)
        remaining.remove(chosen)
    return selected


def render_giveaway_template(
    custom_template: str,
    *,
    prize: str,
    winners: str = "",
    giveaway_id: str = "",
    host: str = "",
) -> str:
    """Render a custom winner/no-winner announcement template safely."""
    tpl = (custom_template or "").strip()
    if not tpl:
        return ""
    return (
        tpl.replace("{prize}", str(prize))
        .replace("{winners}", str(winners))
        .replace("{giveaway_id}", str(giveaway_id))
        .replace("{host}", str(host))
    )


# ---------------------------------------------------------------------------
# SQL-Backed Persistence (PostgreSQL via db.pool + db.global_data fallback)
# ---------------------------------------------------------------------------

class GiveawayStore:
    """SQL-only persistence layer for giveaways surviving bot restarts."""

    FALLBACK_KEY = "pebbles_giveaways_all"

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
                CREATE TABLE IF NOT EXISTS pebbles_giveaways (
                    id TEXT PRIMARY KEY,
                    guild_id BIGINT NOT NULL,
                    channel_id BIGINT NOT NULL,
                    message_id BIGINT,
                    host_id BIGINT NOT NULL,
                    prize TEXT NOT NULL,
                    winner_count INTEGER NOT NULL DEFAULT 1,
                    ends_at BIGINT NOT NULL,
                    ended BOOLEAN NOT NULL DEFAULT FALSE,
                    required_role_id BIGINT,
                    min_level INTEGER NOT NULL DEFAULT 0,
                    entrants_json TEXT NOT NULL DEFAULT '[]',
                    winners_json TEXT NOT NULL DEFAULT '[]',
                    options_json TEXT NOT NULL DEFAULT '{}',
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                ALTER TABLE pebbles_giveaways
                    ADD COLUMN IF NOT EXISTS options_json TEXT NOT NULL DEFAULT '{}';
                CREATE INDEX IF NOT EXISTS idx_pebbles_giveaways_guild_active
                    ON pebbles_giveaways (guild_id, ended, ends_at ASC);
                """
            )
        self._schema_ready = True

    @staticmethod
    def _row_to_dict(row: Any) -> Dict[str, Any]:
        entrants = json.loads(row["entrants_json"]) if isinstance(row["entrants_json"], str) else list(row["entrants_json"] or [])
        winners = json.loads(row["winners_json"]) if isinstance(row["winners_json"], str) else list(row["winners_json"] or [])
        raw_opts = None
        try:
            raw_opts = row["options_json"]
        except (KeyError, IndexError, TypeError):
            raw_opts = None
        if isinstance(raw_opts, str):
            try:
                options = json.loads(raw_opts)
            except ValueError:
                options = {}
        elif isinstance(raw_opts, dict):
            options = dict(raw_opts)
        else:
            options = {}
        return {
            "id": str(row["id"]),
            "guild_id": int(row["guild_id"]),
            "channel_id": int(row["channel_id"]),
            "message_id": int(row["message_id"]) if row["message_id"] is not None else None,
            "host_id": int(row["host_id"]),
            "prize": str(row["prize"]),
            "winner_count": int(row["winner_count"]),
            "ends_at": int(row["ends_at"]),
            "ended": bool(row["ended"]),
            "required_role_id": int(row["required_role_id"]) if row["required_role_id"] is not None else None,
            "min_level": int(row["min_level"] or 0),
            "entrants": [int(u) for u in entrants],
            "winners": [int(u) for u in winners],
            "options": options if isinstance(options, dict) else {},
        }

    async def _load_fallback_all(self) -> Dict[str, Dict[str, Any]]:
        raw = await self._db.get_global_data(self.FALLBACK_KEY)
        return dict(raw) if isinstance(raw, dict) else {}

    async def _save_fallback_all(self, data: Dict[str, Dict[str, Any]]) -> None:
        await self._db.save_global_data(self.FALLBACK_KEY, data)

    async def create_giveaway(
        self,
        *,
        guild_id: int,
        channel_id: int,
        host_id: int,
        prize: str,
        winner_count: int,
        ends_at: int,
        message_id: Optional[int] = None,
        required_role_id: Optional[int] = None,
        min_level: int = 0,
        giveaway_id: Optional[str] = None,
        options: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        gid = giveaway_id or uuid.uuid4().hex[:8]
        clean_options = normalize_giveaways_config(options) if isinstance(options, dict) else {}
        record: Dict[str, Any] = {
            "id": gid,
            "guild_id": int(guild_id),
            "channel_id": int(channel_id),
            "message_id": int(message_id) if message_id is not None else None,
            "host_id": int(host_id),
            "prize": str(prize).strip()[:200],
            "winner_count": max(1, min(25, int(winner_count))),
            "ends_at": int(ends_at),
            "ended": False,
            "required_role_id": int(required_role_id) if required_role_id is not None else None,
            "min_level": max(0, int(min_level or 0)),
            "entrants": [],
            "winners": [],
            "options": clean_options,
        }

        if self._has_pool():
            await self.ensure_schema()
            async with self._db.pool.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO pebbles_giveaways
                        (id, guild_id, channel_id, message_id, host_id, prize, winner_count,
                         ends_at, ended, required_role_id, min_level, entrants_json, winners_json, options_json)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, FALSE, $9, $10, '[]', '[]', $11)
                    """,
                    record["id"],
                    record["guild_id"],
                    record["channel_id"],
                    record["message_id"],
                    record["host_id"],
                    record["prize"],
                    record["winner_count"],
                    record["ends_at"],
                    record["required_role_id"],
                    record["min_level"],
                    json.dumps(clean_options),
                )
            return record

        all_data = await self._load_fallback_all()
        all_data[gid] = record
        await self._save_fallback_all(all_data)
        return record

    async def get_giveaway(self, giveaway_id: str) -> Optional[Dict[str, Any]]:
        gid = str(giveaway_id).strip()
        if self._has_pool():
            await self.ensure_schema()
            async with self._db.pool.acquire() as conn:
                row = await conn.fetchrow("SELECT * FROM pebbles_giveaways WHERE id = $1", gid)
            return self._row_to_dict(row) if row else None

        all_data = await self._load_fallback_all()
        rec = all_data.get(gid)
        return dict(rec) if isinstance(rec, dict) else None

    async def set_message_id(self, giveaway_id: str, message_id: int) -> None:
        gid = str(giveaway_id).strip()
        if self._has_pool():
            await self.ensure_schema()
            async with self._db.pool.acquire() as conn:
                await conn.execute(
                    "UPDATE pebbles_giveaways SET message_id = $1 WHERE id = $2",
                    int(message_id),
                    gid,
                )
            return

        all_data = await self._load_fallback_all()
        if gid in all_data:
            all_data[gid]["message_id"] = int(message_id)
            await self._save_fallback_all(all_data)

    async def toggle_entrant(self, giveaway_id: str, user_id: int) -> Tuple[Optional[Dict[str, Any]], bool]:
        """Toggle `user_id` in giveaway entrants. Returns `(updated_record, joined)`."""
        rec = await self.get_giveaway(giveaway_id)
        if not rec or rec["ended"]:
            return rec, False

        uid = int(user_id)
        entrants = list(rec["entrants"])
        if uid in entrants:
            entrants.remove(uid)
            joined = False
        else:
            entrants.append(uid)
            joined = True

        rec["entrants"] = entrants
        if self._has_pool():
            await self.ensure_schema()
            async with self._db.pool.acquire() as conn:
                await conn.execute(
                    "UPDATE pebbles_giveaways SET entrants_json = $1 WHERE id = $2",
                    json.dumps(entrants),
                    rec["id"],
                )
        else:
            all_data = await self._load_fallback_all()
            if rec["id"] in all_data:
                all_data[rec["id"]]["entrants"] = entrants
                await self._save_fallback_all(all_data)

        return rec, joined

    async def mark_ended(self, giveaway_id: str, winners: List[int]) -> Optional[Dict[str, Any]]:
        rec = await self.get_giveaway(giveaway_id)
        if not rec:
            return None

        clean_winners = [int(w) for w in winners]
        rec["ended"] = True
        rec["winners"] = clean_winners

        if self._has_pool():
            await self.ensure_schema()
            async with self._db.pool.acquire() as conn:
                await conn.execute(
                    "UPDATE pebbles_giveaways SET ended = TRUE, winners_json = $1 WHERE id = $2",
                    json.dumps(clean_winners),
                    rec["id"],
                )
        else:
            all_data = await self._load_fallback_all()
            if rec["id"] in all_data:
                all_data[rec["id"]]["ended"] = True
                all_data[rec["id"]]["winners"] = clean_winners
                await self._save_fallback_all(all_data)

        return rec

    async def list_active_for_guild(self, guild_id: int) -> List[Dict[str, Any]]:
        gid = int(guild_id)
        if self._has_pool():
            await self.ensure_schema()
            async with self._db.pool.acquire() as conn:
                rows = await conn.fetch(
                    """
                    SELECT * FROM pebbles_giveaways
                    WHERE guild_id = $1 AND ended = FALSE
                    ORDER BY ends_at ASC
                    """,
                    gid,
                )
            records = [self._row_to_dict(r) for r in rows]
        else:
            all_data = await self._load_fallback_all()
            records = [
                dict(v)
                for v in all_data.values()
                if isinstance(v, dict) and int(v.get("guild_id", 0)) == gid and not v.get("ended", False)
            ]
            records.sort(key=lambda r: int(r.get("ends_at", 0)))
        return records

    async def list_ended_for_guild(self, guild_id: int, limit: int = 25) -> List[Dict[str, Any]]:
        gid = int(guild_id)
        lim = max(1, min(100, int(limit)))
        if self._has_pool():
            await self.ensure_schema()
            async with self._db.pool.acquire() as conn:
                rows = await conn.fetch(
                    """
                    SELECT * FROM pebbles_giveaways
                    WHERE guild_id = $1 AND ended = TRUE
                    ORDER BY ends_at DESC
                    LIMIT $2
                    """,
                    gid,
                    lim,
                )
            return [self._row_to_dict(r) for r in rows]

        all_data = await self._load_fallback_all()
        records = [
            dict(v)
            for v in all_data.values()
            if isinstance(v, dict) and int(v.get("guild_id", 0)) == gid and bool(v.get("ended", False))
        ]
        records.sort(key=lambda r: int(r.get("ends_at", 0)), reverse=True)
        return records[:lim]

    async def list_due_giveaways(self, now_ts: Optional[int] = None) -> List[Dict[str, Any]]:
        now = int(now_ts if now_ts is not None else time.time())
        if self._has_pool():
            await self.ensure_schema()
            async with self._db.pool.acquire() as conn:
                rows = await conn.fetch(
                    """
                    SELECT * FROM pebbles_giveaways
                    WHERE ended = FALSE AND ends_at <= $1
                    ORDER BY ends_at ASC
                    """,
                    now,
                )
            return [self._row_to_dict(r) for r in rows]

        all_data = await self._load_fallback_all()
        due = [
            dict(v)
            for v in all_data.values()
            if isinstance(v, dict) and not v.get("ended", False) and int(v.get("ends_at", 0)) <= now
        ]
        due.sort(key=lambda r: int(r.get("ends_at", 0)))
        return due


giveaway_store = GiveawayStore(db)


async def list_active_giveaways(guild_id: int) -> List[Dict[str, Any]]:
    """Module-level helper for `/ask` (`get_active_giveaways`) returning active guild giveaways."""
    records = await giveaway_store.list_active_for_guild(guild_id)
    return [
        {
            "id": str(r["id"]),
            "prize": str(r["prize"]),
            "channel_id": int(r["channel_id"]),
            "ends_at": int(r["ends_at"]),
            "winner_count": int(r["winner_count"]),
            "entrant_count": len(r.get("entrants") or []),
            "host_id": int(r["host_id"]),
        }
        for r in records
    ]


# ---------------------------------------------------------------------------
# Optional Leveling & Modlog Integrations
# ---------------------------------------------------------------------------

async def _get_user_level(guild_id: int, user_id: int) -> int:
    """Safely query the user's server level from leveling.py if installed."""
    try:
        from leveling import level_from_xp, leveling_store
    except ImportError:
        return 0
    stats = await leveling_store.get_user_stats(guild_id, user_id)
    level, _, _ = level_from_xp(stats.get("xp", 0))
    return int(level)


async def _emit_modlog(
    bot: commands.Bot,
    guild_id: int,
    event_type: str,
    content_text: str,
    action_by: Optional[discord.abc.User] = None,
) -> None:
    """Safely emit a giveaway admin action to moderation_logs if available."""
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


async def get_giveaways_config(server_settings, guild_id: int) -> Dict[str, Any]:
    settings = await server_settings.get_settings(guild_id)
    return normalize_giveaways_config(settings.get("giveaways") if isinstance(settings, dict) else None)


async def save_giveaways_config(server_settings, guild_id: int, config: Dict[str, Any]) -> Dict[str, Any]:
    settings = await server_settings.get_settings(guild_id)
    if not isinstance(settings, dict):
        settings = {}
    normalized = normalize_giveaways_config(config)
    settings["giveaways"] = normalized
    await server_settings.update_settings(guild_id, settings)
    return normalized


# ---------------------------------------------------------------------------
# Components V2 Giveaway Card & Dashboard Views
# ---------------------------------------------------------------------------

class GiveawayCardView(ui.LayoutView):
    """Components V2 giveaway card with persistent Join/Leave button."""

    def __init__(
        self,
        giveaway: Dict[str, Any],
        lang: str = "en",
        *,
        accent_color: Optional[str] = None,
        button_label: str = "",
    ):
        super().__init__(timeout=None)
        gid = giveaway["id"]
        ended = bool(giveaway.get("ended", False))
        entrants_count = len(giveaway.get("entrants") or [])
        winners = giveaway.get("winners") or []

        title_key = "giveaways.card.ended_title" if ended else "giveaways.card.active_title"
        icon = EMOJI_SUCCESS if ended else EMOJI_GIFT
        title = f"## {icon} {get_string(title_key, lang, prize=giveaway['prize'])}"

        req_parts: List[str] = []
        if giveaway.get("required_role_id"):
            req_parts.append(
                get_string("giveaways.card.req_role", lang, role=f"<@&{giveaway['required_role_id']}>")
            )
        if giveaway.get("min_level", 0) > 0:
            req_parts.append(
                get_string("giveaways.card.req_level", lang, level=giveaway["min_level"])
            )
        req_line = (
            "\n" + get_string("giveaways.card.requirements", lang, reqs=" | ".join(req_parts))
            if req_parts
            else ""
        )

        if ended:
            winners_str = (
                ", ".join(f"<@{uid}>" for uid in winners)
                if winners
                else get_string("giveaways.card.no_winners", lang)
            )
            body = get_string(
                "giveaways.card.ended_body",
                lang,
                host=f"<@{giveaway['host_id']}>",
                entrants=entrants_count,
                winners=winners_str,
                giveaway_id=gid,
            )
            accent = discord.Color.green() if winners else discord.Color.red()
        else:
            body = get_string(
                "giveaways.card.active_body",
                lang,
                host=f"<@{giveaway['host_id']}>",
                winners=giveaway["winner_count"],
                ends_at=f"<t:{giveaway['ends_at']}:R>",
                entrants=entrants_count,
                giveaway_id=gid,
            ) + req_line
            accent = parse_hex_color(accent_color, default=DEFAULT_GIVEAWAYS_CONFIG["accent_color"])

        self.add_item(
            ui.Container(
                ui.TextDisplay(content=title),
                ui.Separator(visible=True),
                ui.TextDisplay(content=body),
                accent_colour=accent,
            )
        )

        if ended:
            btn_text = get_string("giveaways.card.btn_ended", lang, count=entrants_count)
        elif (button_label or "").strip():
            btn_text = f"{button_label.strip()[:65]} ({entrants_count})"
        else:
            btn_text = get_string("giveaways.card.btn_join", lang, count=entrants_count)

        join_btn = ui.Button(
            label=btn_text[:80],
            style=discord.ButtonStyle.secondary if ended else discord.ButtonStyle.primary,
            custom_id=f"{JOIN_BUTTON_PREFIX}{gid}",
            disabled=ended,
        )
        row_items: List[ui.Item] = [join_btn]
        if ended:
            reroll_btn = ui.Button(
                label=get_string("giveaways.card.btn_reroll", lang)[:80],
                style=discord.ButtonStyle.secondary,
                custom_id=f"{REROLL_BUTTON_PREFIX}{gid}",
            )
            row_items.append(reroll_btn)
        self.add_item(ui.ActionRow(*row_items))


class GiveawayJumpView(ui.LayoutView):
    """Components V2 confirmation or announcement card with an optional jump-link button."""

    def __init__(
        self,
        *,
        title: str,
        description: str,
        jump_url: Optional[str] = None,
        jump_label: str = "Jump to Giveaway",
        accent_colour: discord.Colour = discord.Color.green(),
        icon: str = EMOJI_SUCCESS,
    ):
        super().__init__(timeout=None)
        self.add_item(
            ui.Container(
                ui.TextDisplay(content=f"## {icon} {title}"),
                ui.Separator(visible=True),
                ui.TextDisplay(content=description),
                accent_colour=accent_colour,
            )
        )
        if jump_url:
            self.add_item(
                ui.ActionRow(
                    ui.Button(
                        label=jump_label[:80],
                        style=discord.ButtonStyle.link,
                        url=jump_url,
                    )
                )
            )


def _render_builder_panel(
    view: ui.LayoutView,
    items: List[Any],
    *,
    accent_colour: discord.Colour,
    footer: str,
) -> None:
    """Populate a single unified V2 container via template.populate_panel with safe fallback."""
    if hasattr(template, "populate_panel"):
        template.populate_panel(view, items, accent_colour=accent_colour, footer=footer)
    else:
        items.append(ui.TextDisplay(content=f"-# {footer}"))
        view.add_item(ui.Container(*items, accent_colour=accent_colour))


def _get_giveaway_options(rec: Dict[str, Any]) -> Dict[str, Any]:
    """Return normalized per-giveaway options from a giveaway record."""
    return normalize_giveaways_config(rec.get("options") if isinstance(rec, dict) else None)


def _build_jump_url(guild_id: int, channel_id: int, message_id: Optional[int]) -> Optional[str]:
    if not message_id:
        return None
    return f"https://discord.com/channels/{int(guild_id)}/{int(channel_id)}/{int(message_id)}"


class GiveawayDetailsModal(ui.Modal):
    """Modal for editing Prize, Duration, and Winner count in the giveaway builder."""

    def __init__(self, builder_view: "GiveawayBuilderView", lang: str):
        super().__init__(title=get_string("giveaways.builder.modal_details_title", lang)[:32])
        self.builder_view = builder_view
        self.lang = lang

        self.add_item(
            ui.TextDisplay(content=get_string("giveaways.builder.modal_details_help", lang))
        )

        self.prize_input = ui.TextInput(
            label=get_string("giveaways.builder.field_prize", lang)[:32],
            default=str(builder_view.draft.get("prize") or ""),
            placeholder=get_string("giveaways.builder.field_prize_ph", lang)[:100],
            required=True,
            max_length=200,
        )
        self.duration_input = ui.TextInput(
            label=get_string("giveaways.builder.field_duration", lang)[:32],
            default=str(builder_view.draft.get("duration_raw") or ""),
            placeholder=get_string("giveaways.builder.field_duration_ph", lang)[:100],
            required=True,
            max_length=64,
        )
        self.winners_input = ui.TextInput(
            label=get_string("giveaways.builder.field_winners", lang)[:32],
            default=str(builder_view.draft.get("winners", 1)),
            placeholder="1 - 25",
            required=True,
            max_length=2,
        )
        self.add_item(self.prize_input)
        self.add_item(self.duration_input)
        self.add_item(self.winners_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        prize = self.prize_input.value.strip()[:200]
        duration_raw = self.duration_input.value.strip()
        if not prize:
            await interaction.response.send_message(
                view=template.error(
                    get_string("giveaways.builder.err_title", self.lang),
                    get_string("giveaways.builder.err_prize_required", self.lang),
                ),
                ephemeral=True,
            )
            return

        seconds = parse_giveaway_duration(duration_raw, lang=self.lang)
        if seconds is None:
            await interaction.response.send_message(
                view=template.error(
                    get_string("giveaways.errors.invalid_duration_title", self.lang),
                    get_string("giveaways.errors.invalid_duration_desc", self.lang),
                ),
                ephemeral=True,
            )
            return

        try:
            winners = int(self.winners_input.value.strip())
        except ValueError:
            await interaction.response.send_message(
                view=template.error(
                    get_string("giveaways.builder.err_title", self.lang),
                    get_string("giveaways.builder.err_winners_range", self.lang),
                ),
                ephemeral=True,
            )
            return

        if not (1 <= winners <= 25):
            await interaction.response.send_message(
                view=template.error(
                    get_string("giveaways.builder.err_title", self.lang),
                    get_string("giveaways.builder.err_winners_range", self.lang),
                ),
                ephemeral=True,
            )
            return

        self.builder_view.draft["prize"] = prize
        self.builder_view.draft["duration_raw"] = duration_raw
        self.builder_view.draft["duration_seconds"] = seconds
        self.builder_view.draft["winners"] = winners
        self.builder_view.build()
        await interaction.response.edit_message(
            view=self.builder_view,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class GiveawayButtonLabelModal(ui.Modal):
    """Modal for editing the giveaway Join button label."""

    def __init__(self, builder_view: "GiveawayBuilderView", lang: str):
        super().__init__(title=get_string("giveaways.builder.modal_btn_title", lang)[:32])
        self.builder_view = builder_view
        self.lang = lang

        self.add_item(
            ui.TextDisplay(content=get_string("giveaways.builder.modal_btn_help", lang))
        )

        self.btn_input = ui.TextInput(
            label=get_string("giveaways.builder.field_btn_label", lang)[:32],
            default=str(builder_view.draft.get("button_label") or ""),
            placeholder=get_string("giveaways.builder.field_btn_ph", lang)[:100],
            required=False,
            max_length=50,
        )
        self.add_item(self.btn_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        self.builder_view.draft["button_label"] = self.btn_input.value.strip()[:50]
        self.builder_view.build()
        await interaction.response.edit_message(
            view=self.builder_view,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class GiveawayCustomColorModal(ui.Modal):
    """1-field modal for entering a custom hex accent color."""

    def __init__(self, builder_view: "GiveawayBuilderView", lang: str):
        super().__init__(title=get_string("giveaways.builder.modal_color_title", lang)[:32])
        self.builder_view = builder_view
        self.lang = lang

        self.add_item(
            ui.TextDisplay(content=get_string("giveaways.builder.modal_color_help", lang))
        )

        self.color_input = ui.TextInput(
            label=get_string("giveaways.builder.field_color", lang)[:32],
            default=str(builder_view.draft.get("accent_color") or DEFAULT_GIVEAWAYS_CONFIG["accent_color"]),
            placeholder="#5865F2",
            required=True,
            max_length=12,
        )
        self.add_item(self.color_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw_color = self.color_input.value.strip()
        if not HEX_COLOR_RE.match(raw_color):
            await interaction.response.send_message(
                view=template.error(
                    get_string("giveaways.builder.err_title", self.lang),
                    get_string("giveaways.builder.err_color_invalid", self.lang),
                ),
                ephemeral=True,
            )
            return

        self.builder_view.draft["accent_color"] = normalize_hex_color(raw_color)
        self.builder_view.build()
        await interaction.response.edit_message(
            view=self.builder_view,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class GiveawayEligibilityModal(ui.Modal):
    """Modal for editing minimum account age (days) and minimum server level."""

    def __init__(self, builder_view: "GiveawayBuilderView", lang: str):
        super().__init__(title=get_string("giveaways.builder.modal_elig_title", lang)[:32])
        self.builder_view = builder_view
        self.lang = lang

        self.add_item(
            ui.TextDisplay(content=get_string("giveaways.builder.modal_elig_help", lang))
        )

        self.min_age_input = ui.TextInput(
            label=get_string("giveaways.builder.field_min_age", lang)[:32],
            default=str(builder_view.draft.get("min_account_age_days", 0)),
            placeholder="0 - 3650",
            required=True,
            max_length=4,
        )
        self.min_level_input = ui.TextInput(
            label=get_string("giveaways.builder.field_min_level", lang)[:32],
            default=str(builder_view.draft.get("min_level", 0)),
            placeholder="0 - 1000",
            required=True,
            max_length=4,
        )
        self.add_item(self.min_age_input)
        self.add_item(self.min_level_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            days = int(self.min_age_input.value.strip())
            level = int(self.min_level_input.value.strip())
        except ValueError:
            await interaction.response.send_message(
                view=template.error(
                    get_string("giveaways.builder.err_title", self.lang),
                    get_string("giveaways.builder.err_elig_invalid", self.lang),
                ),
                ephemeral=True,
            )
            return

        if not (0 <= days <= 3650) or not (0 <= level <= 1000):
            await interaction.response.send_message(
                view=template.error(
                    get_string("giveaways.builder.err_title", self.lang),
                    get_string("giveaways.builder.err_elig_invalid", self.lang),
                ),
                ephemeral=True,
            )
            return

        self.builder_view.draft["min_account_age_days"] = days
        self.builder_view.draft["min_level"] = level
        self.builder_view.build()
        await interaction.response.edit_message(
            view=self.builder_view,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class GiveawayTemplateModal(ui.Modal):
    """Modal for editing Winner or No-Winner announcement message template."""

    def __init__(self, builder_view: "GiveawayBuilderView", lang: str, *, field: str):
        title_key = (
            "giveaways.builder.modal_win_tpl_title"
            if field == "winner_message_template"
            else "giveaways.builder.modal_nowin_tpl_title"
        )
        super().__init__(title=get_string(title_key, lang)[:32])
        self.builder_view = builder_view
        self.lang = lang
        self.field = field

        self.add_item(
            ui.TextDisplay(content=get_string("giveaways.builder.modal_tpl_help", lang))
        )

        label_key = (
            "giveaways.builder.field_win_tpl"
            if field == "winner_message_template"
            else "giveaways.builder.field_nowin_tpl"
        )
        self.tpl_input = ui.TextInput(
            label=get_string(label_key, lang)[:32],
            default=str(builder_view.draft.get(field) or ""),
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=400,
        )
        self.add_item(self.tpl_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        self.builder_view.draft[self.field] = self.tpl_input.value.strip()[:400]
        self.builder_view.build()
        await interaction.response.edit_message(
            view=self.builder_view,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class GiveawayBuilderView(ui.LayoutView):
    """Interactive 3-tab Components V2 giveaway creation builder opened by `/giveaway create`."""

    TABS = ("basics", "eligibility", "messages")

    COLOR_PRESETS = (
        ("common.colors.blurple", "#5865F2"),
        ("common.colors.gold", "#F1C40F"),
        ("common.colors.emerald", "#2ECC71"),
        ("common.colors.coral_red", "#E74C3C"),
        ("common.colors.royal_purple", "#9B59B6"),
        ("common.colors.sky_blue", "#3498DB"),
        ("common.colors.rose_pink", "#E91E63"),
        ("common.colors.sunset_orange", "#E67E22"),
        ("common.colors.slate_gray", "#95A5A6"),
    )

    def __init__(
        self,
        bot: commands.Bot,
        store: GiveawayStore,
        guild: discord.Guild,
        user: discord.abc.User,
        *,
        draft: Optional[Dict[str, Any]] = None,
        lang: str = "en",
        tab: str = "basics",
    ):
        super().__init__(timeout=600)
        self.bot = bot
        self.store = store
        self.guild = guild
        self.user = user
        self.lang = lang
        self.active_tab = tab if tab in self.TABS else "basics"
        self.selected_bonus_role_id: Optional[int] = None

        base: Dict[str, Any] = {
            "prize": "",
            "duration_raw": "",
            "duration_seconds": None,
            "winners": 1,
            "channel_id": None,
            "required_role_id": None,
            "min_level": 0,
            "button_label": "",
            "accent_color": DEFAULT_GIVEAWAYS_CONFIG["accent_color"],
            "dm_winners": True,
            "dm_host_on_end": False,
            "winner_message_template": "",
            "no_winner_message_template": "",
            "allow_host_entry": False,
            "bonus_role_entries": {},
            "blocked_role_ids": [],
            "min_account_age_days": 0,
            "ping_winners": True,
        }
        if isinstance(draft, dict):
            base.update(draft)
        self.draft = base

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user.id:
            await interaction.response.send_message(
                view=template.error(
                    get_string("giveaways.errors.no_permission_title", self.lang),
                    get_string("giveaways.errors.no_permission_desc", self.lang),
                ),
                ephemeral=True,
            )
            return False
        return True

    def _on_off_button(self, is_on: bool, callback) -> ui.Button:
        btn = ui.Button(
            label=get_string("giveaways.builder.on_short" if is_on else "giveaways.builder.off_short", self.lang)[:80],
            style=discord.ButtonStyle.success if is_on else discord.ButtonStyle.secondary,
        )
        btn.callback = callback
        return btn

    def _build_nav_row(self) -> ui.ActionRow:
        tab_keys = {
            "basics": "giveaways.builder.tab_basics",
            "eligibility": "giveaways.builder.tab_eligibility",
            "messages": "giveaways.builder.tab_messages",
        }
        buttons: List[ui.Button] = []
        for tab_id in self.TABS:
            btn = ui.Button(
                label=get_string(tab_keys[tab_id], self.lang)[:80],
                style=discord.ButtonStyle.primary if self.active_tab == tab_id else discord.ButtonStyle.secondary,
            )

            async def _switch_cb(interaction: discord.Interaction, target: str = tab_id):
                self.active_tab = target
                self.build()
                await interaction.response.edit_message(
                    view=self,
                    allowed_mentions=discord.AllowedMentions.none(),
                )

            btn.callback = _switch_cb
            buttons.append(btn)

        cancel_btn = ui.Button(
            label=get_string("giveaways.builder.btn_cancel", self.lang)[:80],
            style=discord.ButtonStyle.danger,
        )

        async def _cancel_cb(interaction: discord.Interaction):
            await interaction.response.edit_message(
                view=template.message(
                    title=get_string("giveaways.builder.cancelled_title", self.lang),
                    message=get_string("giveaways.builder.cancelled_desc", self.lang),
                ),
                allowed_mentions=discord.AllowedMentions.none(),
            )

        cancel_btn.callback = _cancel_cb
        buttons.append(cancel_btn)
        return ui.ActionRow(*buttons)

    async def _handle_start(self, interaction: discord.Interaction) -> None:
        lang = self.lang
        prize = str(self.draft.get("prize") or "").strip()
        if not prize:
            await interaction.response.send_message(
                view=template.error(
                    get_string("giveaways.builder.err_title", lang),
                    get_string("giveaways.builder.err_prize_required", lang),
                ),
                ephemeral=True,
            )
            return

        seconds = self.draft.get("duration_seconds")
        if seconds is None and self.draft.get("duration_raw"):
            seconds = parse_giveaway_duration(str(self.draft["duration_raw"]), lang=lang)
        if not seconds:
            await interaction.response.send_message(
                view=template.error(
                    get_string("giveaways.errors.invalid_duration_title", lang),
                    get_string("giveaways.errors.invalid_duration_desc", lang),
                ),
                ephemeral=True,
            )
            return

        channel_id = self.draft.get("channel_id")
        target_channel = self.guild.get_channel(int(channel_id)) if channel_id else interaction.channel
        if target_channel is None:
            await interaction.response.send_message(
                view=template.error(
                    get_string("giveaways.builder.err_title", lang),
                    get_string("giveaways.builder.err_channel_required", lang),
                ),
                ephemeral=True,
            )
            return

        winner_count = max(1, min(25, int(self.draft.get("winners") or 1)))
        ends_at = int(time.time()) + int(seconds)
        per_giveaway_options = {
            "button_label": str(self.draft.get("button_label") or "").strip()[:50],
            "accent_color": normalize_hex_color(self.draft.get("accent_color")),
            "dm_winners": bool(self.draft.get("dm_winners", True)),
            "dm_host_on_end": bool(self.draft.get("dm_host_on_end", False)),
            "winner_message_template": str(self.draft.get("winner_message_template") or "").strip()[:400],
            "no_winner_message_template": str(self.draft.get("no_winner_message_template") or "").strip()[:400],
            "allow_host_entry": bool(self.draft.get("allow_host_entry", False)),
            "bonus_role_entries": normalize_bonus_role_entries(self.draft.get("bonus_role_entries")),
            "blocked_role_ids": _dedupe_int_list(self.draft.get("blocked_role_ids")),
            "min_account_age_days": max(0, min(3650, int(self.draft.get("min_account_age_days") or 0))),
            "ping_winners": bool(self.draft.get("ping_winners", True)),
        }

        rec = await self.store.create_giveaway(
            guild_id=self.guild.id,
            channel_id=target_channel.id,
            host_id=interaction.user.id,
            prize=prize,
            winner_count=winner_count,
            ends_at=ends_at,
            required_role_id=self.draft.get("required_role_id"),
            min_level=int(self.draft.get("min_level") or 0),
            options=per_giveaway_options,
        )

        guild_lang = lang
        if hasattr(self.bot, "server_settings"):
            settings = await self.bot.server_settings.get_settings(self.guild.id)
            if isinstance(settings, dict):
                raw_lang = settings.get("language")
                if raw_lang in SUPPORTED_LANGUAGES:
                    guild_lang = raw_lang
                else:
                    guild_lang = DISCORD_LOCALE_MAP.get(getattr(self.guild, "preferred_locale", None), lang)

        try:
            posted = await target_channel.send(
                view=GiveawayCardView(
                    rec,
                    lang=guild_lang,
                    accent_color=per_giveaway_options["accent_color"],
                    button_label=per_giveaway_options["button_label"],
                )
            )
        except (discord.Forbidden, discord.HTTPException):
            await interaction.response.send_message(
                view=template.error(
                    get_string("giveaways.errors.send_failed_title", lang),
                    get_string("giveaways.errors.send_failed_desc", lang, channel=target_channel.mention),
                ),
                ephemeral=True,
            )
            return

        await self.store.set_message_id(rec["id"], posted.id)
        jump_url = getattr(posted, "jump_url", None) or _build_jump_url(self.guild.id, target_channel.id, posted.id)

        await _emit_modlog(
            self.bot,
            self.guild.id,
            "giveaway_created",
            get_string(
                "giveaways.modlog.created",
                lang,
                moderator=interaction.user.mention,
                prize=rec["prize"],
                channel=target_channel.mention,
                giveaway_id=rec["id"],
            ),
            action_by=interaction.user,
        )

        confirm_view = GiveawayJumpView(
            title=get_string("giveaways.create.title", lang),
            description=get_string(
                "giveaways.create.desc",
                lang,
                prize=rec["prize"],
                channel=target_channel.mention,
                giveaway_id=rec["id"],
            ),
            jump_url=jump_url,
            jump_label=get_string("giveaways.builder.btn_jump", lang),
            accent_colour=discord.Color.green(),
            icon=EMOJI_SUCCESS,
        )
        await interaction.response.edit_message(
            view=confirm_view,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    def _build_tab_basics(self, items: List[Any]) -> None:
        lang = self.lang
        prize_disp = self.draft["prize"] or get_string("giveaways.builder.not_set", lang)
        dur_disp = self.draft["duration_raw"] or get_string("giveaways.builder.not_set", lang)
        winners_disp = str(self.draft.get("winners", 1))

        # 1. Edit Details (Prize, Duration, Winners)
        details_btn = ui.Button(
            label=get_string("giveaways.builder.btn_edit", lang)[:80],
            style=discord.ButtonStyle.secondary,
        )

        async def _details_cb(interaction: discord.Interaction):
            await interaction.response.send_modal(GiveawayDetailsModal(self, lang))

        details_btn.callback = _details_cb
        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('giveaways.builder.details_label', lang)}**\n"
                        f"-# {get_string('giveaways.builder.details_desc', lang, prize=prize_disp, duration=dur_disp, winners=winners_disp)}"
                    )
                ),
                accessory=details_btn,
            )
        )

        # 2. Target Channel (native ChannelSelect)
        cur_ch = self.draft.get("channel_id")
        ch_select = ui.ChannelSelect(
            placeholder=get_string("giveaways.builder.channel_ph", lang)[:150],
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            min_values=1,
            max_values=1,
            default_values=[discord.Object(id=int(cur_ch))] if cur_ch else [],
        )

        async def _ch_cb(interaction: discord.Interaction):
            if ch_select.values:
                self.draft["channel_id"] = int(ch_select.values[0].id)
            self.build()
            await interaction.response.edit_message(
                view=self,
                allowed_mentions=discord.AllowedMentions.none(),
            )

        ch_select.callback = _ch_cb
        items.append(
            ui.TextDisplay(
                content=(
                    f"**{get_string('giveaways.builder.channel_label', lang)}**\n"
                    f"-# {get_string('giveaways.builder.channel_desc', lang)}"
                )
            )
        )
        items.append(ui.ActionRow(ch_select))

        # 3. Button Label
        btn_label_val = self.draft.get("button_label") or get_string("giveaways.builder.default_word", lang)
        btn_edit = ui.Button(
            label=get_string("giveaways.builder.btn_edit", lang)[:80],
            style=discord.ButtonStyle.secondary,
        )

        async def _btn_label_cb(interaction: discord.Interaction):
            await interaction.response.send_modal(GiveawayButtonLabelModal(self, lang))

        btn_edit.callback = _btn_label_cb
        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('giveaways.builder.btn_label_title', lang)}**\n"
                        f"-# {get_string('giveaways.builder.btn_label_desc', lang, label=btn_label_val)}"
                    )
                ),
                accessory=btn_edit,
            )
        )

        # 4. Card Color Select (9 curated presets + Custom Hex...)
        cur_color = normalize_hex_color(self.draft.get("accent_color")).upper()
        preset_hexes = {h for _, h in self.COLOR_PRESETS}
        color_options = [
            discord.SelectOption(
                label=get_string(key, lang)[:100],
                value=hex_val,
                description=hex_val,
                default=(cur_color == hex_val),
            )
            for key, hex_val in self.COLOR_PRESETS
        ]
        color_options.append(
            discord.SelectOption(
                label=get_string("common.colors.custom_hex", lang)[:100],
                value="__custom__",
                description=cur_color if cur_color not in preset_hexes else get_string("common.colors.custom_hex_desc", lang)[:100],
                default=(cur_color not in preset_hexes),
            )
        )
        color_select = ui.Select(
            placeholder=get_string("giveaways.builder.color_ph", lang)[:150],
            options=color_options,
        )

        async def _color_cb(interaction: discord.Interaction):
            chosen = color_select.values[0]
            if chosen == "__custom__":
                await interaction.response.send_modal(GiveawayCustomColorModal(self, lang))
                return
            self.draft["accent_color"] = normalize_hex_color(chosen)
            self.build()
            await interaction.response.edit_message(
                view=self,
                allowed_mentions=discord.AllowedMentions.none(),
            )

        color_select.callback = _color_cb
        items.append(
            ui.TextDisplay(
                content=(
                    f"**<a:color:1586144431835193436> {get_string('giveaways.builder.color_label', lang)}** (`{cur_color}`)\n"
                    f"-# {get_string('giveaways.builder.color_desc', lang)}"
                )
            )
        )
        items.append(ui.ActionRow(color_select))

    def _build_tab_eligibility(self, items: List[Any]) -> None:
        lang = self.lang

        # 1. Required Role (optional)
        req_role = self.draft.get("required_role_id")
        req_select = ui.RoleSelect(
            placeholder=get_string("giveaways.builder.req_role_ph", lang)[:150],
            min_values=0,
            max_values=1,
            default_values=[discord.Object(id=int(req_role))] if req_role else [],
        )

        async def _req_cb(interaction: discord.Interaction):
            self.draft["required_role_id"] = int(req_select.values[0].id) if req_select.values else None
            self.build()
            await interaction.response.edit_message(
                view=self,
                allowed_mentions=discord.AllowedMentions.none(),
            )

        req_select.callback = _req_cb
        items.append(
            ui.TextDisplay(
                content=(
                    f"**{get_string('giveaways.builder.req_role_label', lang)}**\n"
                    f"-# {get_string('giveaways.builder.req_role_desc', lang)}"
                )
            )
        )
        items.append(ui.ActionRow(req_select))

        # 2. Blocked Roles
        blocked_ids = _dedupe_int_list(self.draft.get("blocked_role_ids"))
        blocked_select = ui.RoleSelect(
            placeholder=get_string("giveaways.builder.blocked_roles_ph", lang)[:150],
            min_values=0,
            max_values=10,
            default_values=[discord.Object(id=rid) for rid in blocked_ids[:10]],
        )

        async def _blocked_cb(interaction: discord.Interaction):
            self.draft["blocked_role_ids"] = [int(r.id) for r in blocked_select.values]
            self.build()
            await interaction.response.edit_message(
                view=self,
                allowed_mentions=discord.AllowedMentions.none(),
            )

        blocked_select.callback = _blocked_cb
        items.append(
            ui.TextDisplay(
                content=(
                    f"**{get_string('giveaways.builder.blocked_roles_label', lang)}**\n"
                    f"-# {get_string('giveaways.builder.blocked_roles_desc', lang)}"
                )
            )
        )
        items.append(ui.ActionRow(blocked_select))

        # 3. Min Account Age & Level
        elig_btn = ui.Button(
            label=get_string("giveaways.builder.btn_edit", lang)[:80],
            style=discord.ButtonStyle.secondary,
        )

        async def _elig_cb(interaction: discord.Interaction):
            await interaction.response.send_modal(GiveawayEligibilityModal(self, lang))

        elig_btn.callback = _elig_cb
        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('giveaways.builder.min_age_level_label', lang)}**\n"
                        f"-# {get_string('giveaways.builder.min_age_level_desc', lang, days=self.draft.get('min_account_age_days', 0), level=self.draft.get('min_level', 0))}"
                    )
                ),
                accessory=elig_btn,
            )
        )

        # 4. Allow Host Entry
        async def _host_cb(interaction: discord.Interaction):
            self.draft["allow_host_entry"] = not bool(self.draft.get("allow_host_entry", False))
            self.build()
            await interaction.response.edit_message(
                view=self,
                allowed_mentions=discord.AllowedMentions.none(),
            )

        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('giveaways.builder.allow_host_label', lang)}**\n"
                        f"-# {get_string('giveaways.builder.allow_host_desc', lang)}"
                    )
                ),
                accessory=self._on_off_button(bool(self.draft.get("allow_host_entry", False)), _host_cb),
            )
        )

        # 5. 2-step Bonus Entries Picker
        bonus_map = normalize_bonus_role_entries(self.draft.get("bonus_role_entries"))
        bonus_summary = (
            ", ".join(f"<@&{rid}> (+{cnt})" for rid, cnt in bonus_map.items())
            if bonus_map
            else get_string("giveaways.builder.none_word", lang)
        )
        items.append(
            ui.TextDisplay(
                content=(
                    f"**{get_string('giveaways.builder.bonus_label', lang)}**\n"
                    f"-# {get_string('giveaways.builder.bonus_desc', lang, current=bonus_summary)}"
                )
            )
        )

        bonus_role_select = ui.RoleSelect(
            placeholder=get_string("giveaways.builder.bonus_role_ph", lang)[:150],
            min_values=0,
            max_values=1,
            default_values=[discord.Object(id=self.selected_bonus_role_id)] if self.selected_bonus_role_id else [],
        )

        async def _bonus_role_cb(interaction: discord.Interaction):
            self.selected_bonus_role_id = int(bonus_role_select.values[0].id) if bonus_role_select.values else None
            self.build()
            await interaction.response.edit_message(
                view=self,
                allowed_mentions=discord.AllowedMentions.none(),
            )

        bonus_role_select.callback = _bonus_role_cb
        items.append(ui.ActionRow(bonus_role_select))

        cur_bonus = bonus_map.get(str(self.selected_bonus_role_id), 0) if self.selected_bonus_role_id else 0
        bonus_options = [
            discord.SelectOption(
                label=get_string("giveaways.builder.bonus_remove", lang)[:100],
                value="0",
                default=(self.selected_bonus_role_id is not None and cur_bonus == 0),
            ),
            *[
                discord.SelectOption(
                    label=f"+{val}",
                    value=str(val),
                    default=(self.selected_bonus_role_id is not None and cur_bonus == val),
                )
                for val in (1, 2, 3, 5, 10)
            ],
        ]
        bonus_val_select = ui.Select(
            placeholder=(
                get_string("giveaways.builder.bonus_amount_ph", lang)[:150]
                if self.selected_bonus_role_id
                else get_string("giveaways.builder.bonus_pick_first_ph", lang)[:150]
            ),
            options=bonus_options,
            disabled=(self.selected_bonus_role_id is None),
        )

        async def _bonus_val_cb(interaction: discord.Interaction):
            if self.selected_bonus_role_id is None:
                await interaction.response.defer()
                return
            val = int(bonus_val_select.values[0])
            updated_map = dict(bonus_map)
            if val <= 0:
                updated_map.pop(str(self.selected_bonus_role_id), None)
            else:
                updated_map[str(self.selected_bonus_role_id)] = val
            self.draft["bonus_role_entries"] = updated_map
            self.build()
            await interaction.response.edit_message(
                view=self,
                allowed_mentions=discord.AllowedMentions.none(),
            )

        bonus_val_select.callback = _bonus_val_cb
        items.append(ui.ActionRow(bonus_val_select))

    def _build_tab_messages(self, items: List[Any]) -> None:
        lang = self.lang

        # 1. Ping Winners
        async def _ping_cb(interaction: discord.Interaction):
            self.draft["ping_winners"] = not bool(self.draft.get("ping_winners", True))
            self.build()
            await interaction.response.edit_message(
                view=self,
                allowed_mentions=discord.AllowedMentions.none(),
            )

        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('giveaways.builder.ping_winners_label', lang)}**\n"
                        f"-# {get_string('giveaways.builder.ping_winners_desc', lang)}"
                    )
                ),
                accessory=self._on_off_button(bool(self.draft.get("ping_winners", True)), _ping_cb),
            )
        )

        # 2. DM Winners
        async def _dm_win_cb(interaction: discord.Interaction):
            self.draft["dm_winners"] = not bool(self.draft.get("dm_winners", True))
            self.build()
            await interaction.response.edit_message(
                view=self,
                allowed_mentions=discord.AllowedMentions.none(),
            )

        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('giveaways.builder.dm_winners_label', lang)}**\n"
                        f"-# {get_string('giveaways.builder.dm_winners_desc', lang)}"
                    )
                ),
                accessory=self._on_off_button(bool(self.draft.get("dm_winners", True)), _dm_win_cb),
            )
        )

        # 3. DM Creator on End
        async def _dm_host_cb(interaction: discord.Interaction):
            self.draft["dm_host_on_end"] = not bool(self.draft.get("dm_host_on_end", False))
            self.build()
            await interaction.response.edit_message(
                view=self,
                allowed_mentions=discord.AllowedMentions.none(),
            )

        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('giveaways.builder.dm_host_label', lang)}**\n"
                        f"-# {get_string('giveaways.builder.dm_host_desc', lang)}"
                    )
                ),
                accessory=self._on_off_button(bool(self.draft.get("dm_host_on_end", False)), _dm_host_cb),
            )
        )

        # 4. Winner Message Template
        win_tpl_val = (
            get_string("giveaways.builder.custom_word", lang)
            if (self.draft.get("winner_message_template") or "").strip()
            else get_string("giveaways.builder.default_word", lang)
        )
        win_tpl_btn = ui.Button(
            label=get_string("giveaways.builder.btn_edit", lang)[:80],
            style=discord.ButtonStyle.secondary,
        )

        async def _win_tpl_cb(interaction: discord.Interaction):
            await interaction.response.send_modal(
                GiveawayTemplateModal(self, lang, field="winner_message_template")
            )

        win_tpl_btn.callback = _win_tpl_cb
        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('giveaways.builder.win_tpl_label', lang)}**\n"
                        f"-# {get_string('giveaways.builder.win_tpl_desc', lang, status=win_tpl_val)}"
                    )
                ),
                accessory=win_tpl_btn,
            )
        )

        # 5. No-Winner Message Template
        nowin_tpl_val = (
            get_string("giveaways.builder.custom_word", lang)
            if (self.draft.get("no_winner_message_template") or "").strip()
            else get_string("giveaways.builder.default_word", lang)
        )
        nowin_tpl_btn = ui.Button(
            label=get_string("giveaways.builder.btn_edit", lang)[:80],
            style=discord.ButtonStyle.secondary,
        )

        async def _nowin_tpl_cb(interaction: discord.Interaction):
            await interaction.response.send_modal(
                GiveawayTemplateModal(self, lang, field="no_winner_message_template")
            )

        nowin_tpl_btn.callback = _nowin_tpl_cb
        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('giveaways.builder.nowin_tpl_label', lang)}**\n"
                        f"-# {get_string('giveaways.builder.nowin_tpl_desc', lang, status=nowin_tpl_val)}"
                    )
                ),
                accessory=nowin_tpl_btn,
            )
        )

    def build(self) -> None:
        self.clear_items()
        lang = self.lang
        prize_disp = self.draft.get("prize") or get_string("giveaways.builder.not_set", lang)
        dur_disp = self.draft.get("duration_raw") or get_string("giveaways.builder.not_set", lang)
        winners_disp = str(self.draft.get("winners", 1))
        ch_id = self.draft.get("channel_id")
        ch_disp = f"<#{ch_id}>" if ch_id else get_string("giveaways.builder.not_set", lang)

        start_btn = ui.Button(
            label=get_string("giveaways.builder.btn_start", lang)[:80],
            style=discord.ButtonStyle.success,
        )
        start_btn.callback = self._handle_start

        items: List[Any] = [
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"# {EMOJI_GIFT} {get_string('giveaways.builder.title', lang)}\n"
                        f"-# {get_string('giveaways.builder.summary', lang, prize=prize_disp, duration=dur_disp, winners=winners_disp, channel=ch_disp)}"
                    )
                ),
                accessory=start_btn,
            ),
            self._build_nav_row(),
            ui.Separator(visible=True),
        ]

        if self.active_tab == "basics":
            self._build_tab_basics(items)
        elif self.active_tab == "eligibility":
            self._build_tab_eligibility(items)
        else:
            self._build_tab_messages(items)

        tab_idx = self.TABS.index(self.active_tab) + 1
        footer = get_string("giveaways.builder.footer", lang, page=tab_idx, total=len(self.TABS))
        accent = parse_hex_color(self.draft.get("accent_color"), default=DEFAULT_GIVEAWAYS_CONFIG["accent_color"])
        _render_builder_panel(self, items, accent_colour=accent, footer=footer)


# ---------------------------------------------------------------------------
# Giveaways Cog, Persistent Interaction Handler & Auto-Draw Loop
# ---------------------------------------------------------------------------

class GiveawaysCog(commands.Cog):
    """Handles persistent giveaways, Join/Leave & Reroll buttons, and auto-draw."""

    giveaway_group = app_commands.Group(
        name="giveaway",
        description="Create and manage server giveaways",
        default_permissions=discord.Permissions(manage_guild=True),
        guild_only=True,
    )

    def __init__(self, bot: commands.Bot, store: GiveawayStore = giveaway_store):
        self.bot = bot
        self.store = store

    async def cog_load(self) -> None:
        if not self.auto_draw_loop.is_running():
            self.auto_draw_loop.start()

    async def cog_unload(self) -> None:
        if self.auto_draw_loop.is_running():
            self.auto_draw_loop.cancel()

    async def _guild_lang(self, guild_id: int) -> str:
        raw_lang = None
        if hasattr(self.bot, "server_settings"):
            settings = await self.bot.server_settings.get_settings(guild_id)
            if isinstance(settings, dict):
                raw_lang = settings.get("language")
        if raw_lang in SUPPORTED_LANGUAGES:
            return raw_lang
        guild = self.bot.get_guild(guild_id) if hasattr(self.bot, "get_guild") else None
        return DISCORD_LOCALE_MAP.get(getattr(guild, "preferred_locale", None), "en")

    async def _dm_winners_and_notify_host_on_failure(
        self,
        guild: discord.Guild,
        rec: Dict[str, Any],
        winners: List[int],
        cfg: Dict[str, Any],
        lang: str,
        *,
        is_reroll: bool = False,
    ) -> List[int]:
        """DM winners when enabled; if any winner DM fails, notify the giveaway creator."""
        failed_dm_winners: List[int] = []
        if not winners or not cfg.get("dm_winners", True):
            return failed_dm_winners

        jump_url = _build_jump_url(guild.id, rec["channel_id"], rec.get("message_id"))
        for uid in winners:
            member = guild.get_member(int(uid))
            if member is None:
                failed_dm_winners.append(int(uid))
                continue
            try:
                await member.send(
                    view=GiveawayJumpView(
                        title=get_string("giveaways.dm.winner_title", lang),
                        description=get_string(
                            "giveaways.dm.winner_desc",
                            lang,
                            prize=rec["prize"],
                            server=guild.name,
                            giveaway_id=rec["id"],
                        ),
                        jump_url=jump_url,
                        jump_label=get_string("giveaways.builder.btn_jump", lang),
                        accent_colour=discord.Color.green(),
                        icon=EMOJI_SUCCESS,
                    )
                )
            except (discord.Forbidden, discord.HTTPException):
                failed_dm_winners.append(int(uid))

        if failed_dm_winners:
            host_user = guild.get_member(int(rec["host_id"]))
            if host_user is None and hasattr(self.bot, "get_user"):
                host_user = self.bot.get_user(int(rec["host_id"]))
            if host_user is not None:
                failed_mentions = ", ".join(f"<@{uid}>" for uid in failed_dm_winners)
                title_key = (
                    "giveaways.dm.failed_reroll_title"
                    if is_reroll
                    else "giveaways.dm.failed_end_title"
                )
                try:
                    await host_user.send(
                        view=GiveawayJumpView(
                            title=get_string(title_key, lang),
                            description=get_string(
                                "giveaways.dm.failed_desc",
                                lang,
                                prize=rec["prize"],
                                server=guild.name,
                                winners=failed_mentions,
                                giveaway_id=rec["id"],
                            ),
                            jump_url=jump_url,
                            jump_label=get_string("giveaways.builder.btn_jump", lang),
                            accent_colour=discord.Color.orange(),
                            icon=EMOJI_WARN,
                        )
                    )
                except (discord.Forbidden, discord.HTTPException):
                    pass

        return failed_dm_winners

    def _compute_weights(
        self,
        guild: Optional[discord.Guild],
        entrants: List[int],
        cfg: Dict[str, Any],
    ) -> Optional[Dict[int, int]]:
        if guild is None or not cfg.get("bonus_role_entries"):
            return None
        weights: Dict[int, int] = {}
        for uid in entrants:
            member = guild.get_member(int(uid))
            role_ids = {int(r.id) for r in getattr(member, "roles", [])} if member else set()
            weights[int(uid)] = compute_entrant_weight(role_ids, cfg["bonus_role_entries"])
        return weights

    async def finalize_giveaway(
        self,
        giveaway_id: str,
        *,
        ended_by: Optional[discord.abc.User] = None,
    ) -> Optional[Dict[str, Any]]:
        """Draw winners (with optional role bonus weights), mark ended in SQL, update card, announce, and DM."""
        rec = await self.store.get_giveaway(giveaway_id)
        if not rec or rec["ended"]:
            return rec

        guild = self.bot.get_guild(rec["guild_id"])
        cfg = _get_giveaway_options(rec)
        weights = self._compute_weights(guild, rec["entrants"], cfg)

        winners = draw_winners(rec["entrants"], rec["winner_count"], weights=weights)
        updated = await self.store.mark_ended(giveaway_id, winners)
        if not updated:
            return None

        if not guild:
            return updated

        lang = await self._guild_lang(guild.id)
        channel = guild.get_channel(updated["channel_id"])
        host_mention = f"<@{updated['host_id']}>"
        jump_url = _build_jump_url(guild.id, updated["channel_id"], updated.get("message_id"))

        if channel is not None:
            if updated.get("message_id"):
                try:
                    msg = await channel.fetch_message(updated["message_id"])
                    await msg.edit(
                        view=GiveawayCardView(
                            updated,
                            lang=lang,
                            accent_color=cfg["accent_color"],
                            button_label=cfg["button_label"],
                        )
                    )
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    pass

            if winners:
                winners_mentions = ", ".join(f"<@{uid}>" for uid in winners)
                custom_win = render_giveaway_template(
                    cfg["winner_message_template"],
                    prize=updated["prize"],
                    winners=winners_mentions,
                    giveaway_id=updated["id"],
                    host=host_mention,
                )
                desc = custom_win or get_string(
                    "giveaways.announce.winners_desc",
                    lang,
                    prize=updated["prize"],
                    winners=winners_mentions,
                    giveaway_id=updated["id"],
                )
                announce_view = GiveawayJumpView(
                    title=get_string("giveaways.announce.winners_title", lang),
                    description=desc,
                    jump_url=jump_url,
                    jump_label=get_string("giveaways.builder.btn_jump", lang),
                    accent_colour=discord.Color.green(),
                    icon=EMOJI_SUCCESS,
                )
                allowed = (
                    discord.AllowedMentions(users=True, roles=False, everyone=False)
                    if cfg.get("ping_winners", True)
                    else discord.AllowedMentions.none()
                )
            else:
                custom_no_win = render_giveaway_template(
                    cfg["no_winner_message_template"],
                    prize=updated["prize"],
                    giveaway_id=updated["id"],
                    host=host_mention,
                )
                desc = custom_no_win or get_string(
                    "giveaways.announce.no_entrants_desc",
                    lang,
                    prize=updated["prize"],
                    giveaway_id=updated["id"],
                )
                announce_view = GiveawayJumpView(
                    title=get_string("giveaways.announce.no_entrants_title", lang),
                    description=desc,
                    jump_url=jump_url,
                    jump_label=get_string("giveaways.builder.btn_jump", lang),
                    accent_colour=discord.Color.orange(),
                    icon=EMOJI_WARN,
                )
                allowed = discord.AllowedMentions.none()

            try:
                await channel.send(view=announce_view, allowed_mentions=allowed)
            except (discord.Forbidden, discord.HTTPException):
                pass

        # DM winners (+ notify creator if any winner DM fails)
        await self._dm_winners_and_notify_host_on_failure(
            guild, updated, winners, cfg, lang, is_reroll=False
        )

        # Optional summary DM to creator on end
        if cfg.get("dm_host_on_end", False):
            host_member = guild.get_member(int(updated["host_id"]))
            if host_member is not None:
                winners_str = (
                    ", ".join(f"<@{uid}>" for uid in winners)
                    if winners
                    else get_string("giveaways.card.no_winners", lang)
                )
                try:
                    await host_member.send(
                        view=GiveawayJumpView(
                            title=get_string("giveaways.dm.host_title", lang),
                            description=get_string(
                                "giveaways.dm.host_desc",
                                lang,
                                prize=updated["prize"],
                                server=guild.name,
                                winners=winners_str,
                                entrants=len(updated.get("entrants") or []),
                                giveaway_id=updated["id"],
                            ),
                            jump_url=jump_url,
                            jump_label=get_string("giveaways.builder.btn_jump", lang),
                            accent_colour=discord.Color.blurple(),
                            icon=EMOJI_GIFT,
                        )
                    )
                except (discord.Forbidden, discord.HTTPException):
                    pass

        if ended_by is not None:
            await _emit_modlog(
                self.bot,
                guild.id,
                "giveaway_ended",
                get_string(
                    "giveaways.modlog.ended",
                    lang,
                    moderator=ended_by.mention,
                    prize=updated["prize"],
                    giveaway_id=updated["id"],
                    winner_count=len(winners),
                ),
                action_by=ended_by,
            )

        return updated

    async def _perform_reroll(
        self,
        interaction: discord.Interaction,
        rec: Dict[str, Any],
        lang: str,
        *,
        count: Optional[int] = None,
    ) -> None:
        """Shared reroll logic for both persistent Reroll button and `/giveaway reroll`."""
        cfg = _get_giveaway_options(rec)
        guild = interaction.guild
        weights = self._compute_weights(guild, rec["entrants"], cfg)
        draw_count = int(count) if count is not None else rec["winner_count"]

        new_winners = draw_winners(
            rec["entrants"],
            draw_count,
            exclude=set(rec["winners"]),
            weights=weights,
        )
        if not new_winners:
            await interaction.response.send_message(
                view=template.warning(
                    get_string("giveaways.reroll.empty_title", lang),
                    get_string("giveaways.reroll.no_more_entrants_desc", lang),
                ),
                ephemeral=True,
            )
            return

        updated = await self.store.mark_ended(rec["id"], new_winners) or rec
        winners_mentions = ", ".join(f"<@{uid}>" for uid in new_winners)
        jump_url = _build_jump_url(updated["guild_id"], updated["channel_id"], updated.get("message_id"))

        # Update original giveaway card message if present
        if guild is not None and updated.get("message_id"):
            ch = guild.get_channel(updated["channel_id"])
            if ch is not None:
                try:
                    msg = await ch.fetch_message(updated["message_id"])
                    guild_lang = await self._guild_lang(guild.id)
                    await msg.edit(
                        view=GiveawayCardView(
                            updated,
                            lang=guild_lang,
                            accent_color=cfg["accent_color"],
                            button_label=cfg["button_label"],
                        )
                    )
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    pass

        await _emit_modlog(
            self.bot,
            updated["guild_id"],
            "giveaway_rerolled",
            get_string(
                "giveaways.modlog.rerolled",
                lang,
                moderator=interaction.user.mention,
                prize=updated["prize"],
                giveaway_id=updated["id"],
                winners=winners_mentions,
            ),
            action_by=interaction.user,
        )

        allowed = (
            discord.AllowedMentions(users=True, roles=False, everyone=False)
            if cfg.get("ping_winners", True)
            else discord.AllowedMentions.none()
        )
        await interaction.response.send_message(
            view=GiveawayJumpView(
                title=get_string("giveaways.reroll.title", lang),
                description=get_string(
                    "giveaways.reroll.desc",
                    lang,
                    prize=updated["prize"],
                    winners=winners_mentions,
                ),
                jump_url=jump_url,
                jump_label=get_string("giveaways.builder.btn_jump", lang),
                accent_colour=discord.Color.green(),
                icon=EMOJI_SUCCESS,
            ),
            allowed_mentions=allowed,
        )

        if guild is not None:
            await self._dm_winners_and_notify_host_on_failure(
                guild, updated, new_winners, cfg, lang, is_reroll=True
            )

    @tasks.loop(seconds=30)
    async def auto_draw_loop(self) -> None:
        due = await self.store.list_due_giveaways()
        for rec in due:
            await self.finalize_giveaway(rec["id"])

    @auto_draw_loop.before_loop
    async def _before_auto_draw(self) -> None:
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction) -> None:
        if interaction.type != discord.InteractionType.component:
            return
        data = interaction.data or {}
        custom_id = str(data.get("custom_id", ""))

        if custom_id.startswith(REROLL_BUTTON_PREFIX):
            giveaway_id = custom_id[len(REROLL_BUTTON_PREFIX) :]
            lang = await resolve_locale(interaction)
            rec = await self.store.get_giveaway(giveaway_id)
            if not rec:
                await interaction.response.send_message(
                    view=template.error(
                        get_string("giveaways.errors.not_found_title", lang),
                        get_string("giveaways.errors.not_found_desc", lang, giveaway_id=giveaway_id),
                    ),
                    ephemeral=True,
                )
                return

            if not rec["ended"]:
                await interaction.response.send_message(
                    view=template.warning(
                        get_string("giveaways.errors.not_ended_title", lang),
                        get_string("giveaways.errors.not_ended_desc", lang),
                    ),
                    ephemeral=True,
                )
                return

            perms = getattr(interaction.user, "guild_permissions", None)
            is_manager = bool(getattr(perms, "manage_guild", False))
            is_host = int(interaction.user.id) == int(rec["host_id"])
            if not (is_manager or is_host):
                await interaction.response.send_message(
                    view=template.error(
                        get_string("giveaways.errors.no_permission_title", lang),
                        get_string("giveaways.errors.reroll_permission_desc", lang),
                    ),
                    ephemeral=True,
                )
                return

            await self._perform_reroll(interaction, rec, lang)
            return

        if not custom_id.startswith(JOIN_BUTTON_PREFIX):
            return

        giveaway_id = custom_id[len(JOIN_BUTTON_PREFIX) :]
        lang = await resolve_locale(interaction)
        rec = await self.store.get_giveaway(giveaway_id)
        if not rec:
            await interaction.response.send_message(
                view=template.error(
                    get_string("giveaways.errors.not_found_title", lang),
                    get_string("giveaways.errors.not_found_desc", lang, giveaway_id=giveaway_id),
                ),
                ephemeral=True,
            )
            return

        if rec["ended"]:
            await interaction.response.send_message(
                view=template.warning(
                    get_string("giveaways.errors.already_ended_title", lang),
                    get_string("giveaways.errors.already_ended_desc", lang),
                ),
                ephemeral=True,
            )
            return

        cfg = _get_giveaway_options(rec)

        already_in = interaction.user.id in rec["entrants"]
        if not already_in:
            member_roles = {r.id for r in getattr(interaction.user, "roles", [])}
            user_level = 0
            if rec.get("min_level", 0) > 0 and interaction.guild:
                user_level = await _get_user_level(interaction.guild.id, interaction.user.id)

            account_age_days: Optional[float] = None
            created_at = getattr(interaction.user, "created_at", None)
            if created_at is not None:
                if created_at.tzinfo is None:
                    created_at = created_at.replace(tzinfo=timezone.utc)
                account_age_days = max(0.0, (datetime.now(timezone.utc) - created_at).total_seconds() / 86400.0)

            eligible, reason = check_entry_eligibility(
                member_roles,
                user_level,
                required_role_id=rec.get("required_role_id"),
                min_level=rec.get("min_level", 0),
                user_id=interaction.user.id,
                host_id=rec.get("host_id"),
                allow_host_entry=cfg["allow_host_entry"],
                blocked_role_ids=cfg["blocked_role_ids"],
                min_account_age_days=cfg["min_account_age_days"],
                account_age_days=account_age_days,
            )
            if not eligible:
                if reason == "host":
                    msg = get_string("giveaways.errors.host_cannot_enter_desc", lang)
                elif reason == "blocked_role":
                    msg = get_string("giveaways.errors.blocked_role_desc", lang)
                elif reason == "account_age":
                    msg = get_string(
                        "giveaways.errors.account_age_desc",
                        lang,
                        days=cfg["min_account_age_days"],
                    )
                elif reason == "role":
                    msg = get_string(
                        "giveaways.errors.missing_role_desc",
                        lang,
                        role=f"<@&{rec['required_role_id']}>",
                    )
                else:
                    msg = get_string(
                        "giveaways.errors.min_level_desc",
                        lang,
                        level=rec["min_level"],
                        current=user_level,
                    )
                await interaction.response.send_message(
                    view=template.error(
                        get_string("giveaways.errors.ineligible_title", lang),
                        msg,
                    ),
                    ephemeral=True,
                )
                return

        updated, joined = await self.store.toggle_entrant(giveaway_id, interaction.user.id)
        if not updated:
            return

        guild_lang = await self._guild_lang(updated["guild_id"])
        if interaction.message is not None:
            try:
                await interaction.message.edit(
                    view=GiveawayCardView(
                        updated,
                        lang=guild_lang,
                        accent_color=cfg["accent_color"],
                        button_label=cfg["button_label"],
                    )
                )
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass

        if joined:
            await interaction.response.send_message(
                view=template.success(
                    get_string("giveaways.entry.joined_title", lang),
                    get_string("giveaways.entry.joined_desc", lang, prize=updated["prize"]),
                ),
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                view=template.message(
                    title=get_string("giveaways.entry.left_title", lang),
                    message=get_string("giveaways.entry.left_desc", lang, prize=updated["prize"]),
                ),
                ephemeral=True,
            )

    async def _active_giveaway_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> List[app_commands.Choice[str]]:
        if not interaction.guild:
            return []
        records = await self.store.list_active_for_guild(interaction.guild.id)
        needle = (current or "").strip().lower()
        choices: List[app_commands.Choice[str]] = []
        for rec in records:
            label = f"{rec['prize'][:80]} (#{rec['id']})"
            if not needle or needle in label.lower() or needle in rec["id"].lower():
                choices.append(app_commands.Choice(name=label[:100], value=rec["id"]))
            if len(choices) >= 25:
                break
        return choices

    async def _ended_giveaway_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> List[app_commands.Choice[str]]:
        if not interaction.guild:
            return []
        records = await self.store.list_ended_for_guild(interaction.guild.id, limit=25)
        needle = (current or "").strip().lower()
        choices: List[app_commands.Choice[str]] = []
        for rec in records:
            label = f"{rec['prize'][:80]} (#{rec['id']})"
            if not needle or needle in label.lower() or needle in rec["id"].lower():
                choices.append(app_commands.Choice(name=label[:100], value=rec["id"]))
            if len(choices) >= 25:
                break
        return choices

    @giveaway_group.command(name="create", description="Open the interactive giveaway builder")
    @app_commands.describe(
        prize="Optional prize description to pre-fill",
        duration="Optional duration or end time (e.g. 10m, 2d 4h, tomorrow 6pm, in 2 hours)",
        winners="Optional number of winners (1-25)",
        channel="Optional target channel (defaults to current channel)",
        required_role="Optional role required to enter",
        min_level="Optional minimum server level required to enter",
    )
    async def giveaway_create(
        self,
        interaction: discord.Interaction,
        prize: Optional[str] = None,
        duration: Optional[str] = None,
        winners: Optional[app_commands.Range[int, 1, 25]] = None,
        channel: Optional[discord.TextChannel] = None,
        required_role: Optional[discord.Role] = None,
        min_level: Optional[app_commands.Range[int, 0, 1000]] = None,
    ) -> None:
        lang = await resolve_locale(interaction)
        duration_seconds: Optional[int] = None
        duration_raw = (duration or "").strip()
        if duration_raw:
            duration_seconds = parse_giveaway_duration(duration_raw, lang=lang)
            if duration_seconds is None:
                await interaction.response.send_message(
                    view=template.error(
                        get_string("giveaways.errors.invalid_duration_title", lang),
                        get_string("giveaways.errors.invalid_duration_desc", lang),
                    ),
                    ephemeral=True,
                )
                return

        target_channel_id = channel.id if channel else getattr(interaction.channel, "id", None)
        draft = {
            "prize": (prize or "").strip()[:200],
            "duration_raw": duration_raw,
            "duration_seconds": duration_seconds,
            "winners": int(winners) if winners is not None else 1,
            "channel_id": target_channel_id,
            "required_role_id": required_role.id if required_role else None,
            "min_level": int(min_level) if min_level is not None else 0,
        }
        builder = GiveawayBuilderView(
            self.bot,
            self.store,
            interaction.guild,
            interaction.user,
            draft=draft,
            lang=lang,
        )
        builder.build()
        await interaction.response.send_message(
            view=builder,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @giveaway_group.command(name="end", description="End an active giveaway immediately")
    @app_commands.describe(giveaway_id="The giveaway to end")
    @app_commands.autocomplete(giveaway_id=_active_giveaway_autocomplete)
    async def giveaway_end(self, interaction: discord.Interaction, giveaway_id: str) -> None:
        lang = await resolve_locale(interaction)
        rec = await self.store.get_giveaway(giveaway_id)
        if not rec or rec["guild_id"] != interaction.guild.id:
            await interaction.response.send_message(
                view=template.error(
                    get_string("giveaways.errors.not_found_title", lang),
                    get_string("giveaways.errors.not_found_desc", lang, giveaway_id=giveaway_id),
                ),
                ephemeral=True,
            )
            return

        if rec["ended"]:
            await interaction.response.send_message(
                view=template.warning(
                    get_string("giveaways.errors.already_ended_title", lang),
                    get_string("giveaways.errors.already_ended_desc", lang),
                ),
                ephemeral=True,
            )
            return

        await self.finalize_giveaway(giveaway_id, ended_by=interaction.user)
        await interaction.response.send_message(
            view=template.success(
                get_string("giveaways.end.title", lang),
                get_string("giveaways.end.desc", lang, giveaway_id=giveaway_id),
            ),
            ephemeral=True,
        )

    @giveaway_group.command(name="reroll", description="Reroll winners for an ended giveaway")
    @app_commands.describe(
        giveaway_id="The ended giveaway to reroll",
        count="Number of new winners to draw (defaults to original winner count)",
    )
    @app_commands.autocomplete(giveaway_id=_ended_giveaway_autocomplete)
    async def giveaway_reroll(
        self,
        interaction: discord.Interaction,
        giveaway_id: str,
        count: Optional[app_commands.Range[int, 1, 25]] = None,
    ) -> None:
        lang = await resolve_locale(interaction)
        rec = await self.store.get_giveaway(giveaway_id)
        if not rec or rec["guild_id"] != interaction.guild.id:
            await interaction.response.send_message(
                view=template.error(
                    get_string("giveaways.errors.not_found_title", lang),
                    get_string("giveaways.errors.not_found_desc", lang, giveaway_id=giveaway_id),
                ),
                ephemeral=True,
            )
            return

        if not rec["ended"]:
            await interaction.response.send_message(
                view=template.warning(
                    get_string("giveaways.errors.not_ended_title", lang),
                    get_string("giveaways.errors.not_ended_desc", lang),
                ),
                ephemeral=True,
            )
            return

        await self._perform_reroll(interaction, rec, lang, count=count)

    @giveaway_group.command(name="list", description="List active giveaways in this server")
    async def giveaway_list(self, interaction: discord.Interaction) -> None:
        lang = await resolve_locale(interaction)
        active = await list_active_giveaways(interaction.guild.id)
        if not active:
            await interaction.response.send_message(
                view=template.message(
                    title=get_string("giveaways.list.title", lang),
                    message=get_string("giveaways.list.empty", lang),
                ),
                ephemeral=True,
            )
            return

        lines = [
            get_string(
                "giveaways.list.row",
                lang,
                giveaway_id=g["id"],
                prize=g["prize"],
                channel=f"<#{g['channel_id']}>",
                ends_at=f"<t:{g['ends_at']}:R>",
                entrants=g["entrant_count"],
            )
            for g in active
        ]
        await interaction.response.send_message(
            view=template.message(
                title=get_string("giveaways.list.title", lang),
                message="\n".join(lines),
            ),
            ephemeral=True,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(GiveawaysCog(bot))
