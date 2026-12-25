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
from locales import get_string, resolve_locale
from pebble_utils import register_dashboard_button, unregister_dashboard_button
from ui_templates import template

# Custom NiteBot emojis (no standard Unicode UI emojis)
EMOJI_SUCCESS = "<:ch:1481722599590334565>"
EMOJI_ERROR = "<:cr:1481722596327297177>"
EMOJI_WARN = "<:wn:1520360511039082537>"
EMOJI_STATS = "<:cb:1494012289601503324>"
EMOJI_CONFIG = "<:cobo:1493663694289371360>"

JOIN_BUTTON_PREFIX = "nite_giveaway:join:"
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
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS idx_pebbles_giveaways_guild_active
                    ON pebbles_giveaways (guild_id, ended, ends_at ASC);
                """
            )
        self._schema_ready = True

    @staticmethod
    def _row_to_dict(row: Any) -> Dict[str, Any]:
        entrants = json.loads(row["entrants_json"]) if isinstance(row["entrants_json"], str) else list(row["entrants_json"] or [])
        winners = json.loads(row["winners_json"]) if isinstance(row["winners_json"], str) else list(row["winners_json"] or [])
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
    ) -> Dict[str, Any]:
        gid = giveaway_id or uuid.uuid4().hex[:8]
        record: Dict[str, Any] = {
            "id": gid,
            "guild_id": int(guild_id),
            "channel_id": int(channel_id),
            "message_id": int(message_id) if message_id is not None else None,
            "host_id": int(host_id),
            "prize": str(prize).strip()[:200],
            "winner_count": max(1, min(20, int(winner_count))),
            "ends_at": int(ends_at),
            "ended": False,
            "required_role_id": int(required_role_id) if required_role_id is not None else None,
            "min_level": max(0, int(min_level or 0)),
            "entrants": [],
            "winners": [],
        }

        if self._has_pool():
            await self.ensure_schema()
            async with self._db.pool.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO pebbles_giveaways
                        (id, guild_id, channel_id, message_id, host_id, prize, winner_count,
                         ends_at, ended, required_role_id, min_level, entrants_json, winners_json)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, FALSE, $9, $10, '[]', '[]')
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
        icon = EMOJI_SUCCESS if ended else EMOJI_STATS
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
        self.add_item(ui.ActionRow(join_btn))


def _render_dashboard_panel(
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
        children = list(items)
        if footer:
            children.append(ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
            children.append(ui.TextDisplay(content=f"-# {footer}"))
        view.add_item(ui.Container(*children, accent_colour=accent_colour))


class GiveawaysGeneralModal(ui.Modal):
    """Modal for editing default winners count."""

    def __init__(self, dashboard_view: "GiveawaysDashboardView", cfg: Dict[str, Any], lang: str):
        super().__init__(title=get_string("giveaways.dashboard.modal_general_title", lang)[:45])
        self.dashboard_view = dashboard_view
        self.lang = lang

        if hasattr(ui, "TextDisplay"):
            self.add_item(ui.TextDisplay(content=get_string("giveaways.dashboard.modal_general_help", lang)))
        self.winners_input = ui.TextInput(
            label=get_string("giveaways.dashboard.modal_default_winners_label", lang)[:45],
            default=str(cfg["default_winners"]),
            max_length=2,
            required=True,
        )
        self.add_item(self.winners_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = self.winners_input.value.strip()
        if not raw.isdigit() or not (1 <= int(raw) <= 20):
            await interaction.response.send_message(
                view=template.error(
                    get_string("giveaways.errors.invalid_winners_title", self.lang),
                    get_string("giveaways.errors.invalid_winners_desc", self.lang),
                ),
                ephemeral=True,
            )
            return

        cfg = await get_giveaways_config(self.dashboard_view.server_settings, self.dashboard_view.guild.id)
        cfg["default_winners"] = int(raw)
        await save_giveaways_config(self.dashboard_view.server_settings, self.dashboard_view.guild.id, cfg)
        await self.dashboard_view.build()
        await interaction.response.edit_message(view=self.dashboard_view, allowed_mentions=discord.AllowedMentions.none())


class GiveawaysMinAgeModal(ui.Modal):
    """Modal for editing minimum account age in days."""

    def __init__(self, dashboard_view: "GiveawaysDashboardView", cfg: Dict[str, Any], lang: str):
        super().__init__(title=get_string("giveaways.dashboard.modal_eligibility_title", lang)[:45])
        self.dashboard_view = dashboard_view
        self.lang = lang

        if hasattr(ui, "TextDisplay"):
            self.add_item(ui.TextDisplay(content=get_string("giveaways.dashboard.modal_eligibility_help", lang)))
        self.min_age_input = ui.TextInput(
            label=get_string("giveaways.dashboard.modal_min_age_label", lang)[:45],
            default=str(cfg["min_account_age_days"]),
            max_length=4,
            required=True,
        )
        self.add_item(self.min_age_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw_age = self.min_age_input.value.strip()
        if not raw_age.isdigit() or not (0 <= int(raw_age) <= 3650):
            await interaction.response.send_message(
                view=template.error(
                    get_string("giveaways.errors.invalid_min_age_title", self.lang),
                    get_string("giveaways.errors.invalid_min_age_desc", self.lang),
                ),
                ephemeral=True,
            )
            return

        cfg = await get_giveaways_config(self.dashboard_view.server_settings, self.dashboard_view.guild.id)
        cfg["min_account_age_days"] = int(raw_age)
        await save_giveaways_config(self.dashboard_view.server_settings, self.dashboard_view.guild.id, cfg)
        await self.dashboard_view.build()
        await interaction.response.edit_message(view=self.dashboard_view, allowed_mentions=discord.AllowedMentions.none())


class GiveawaysStyleModal(ui.Modal):
    """Modal for editing giveaway join button label."""

    def __init__(self, dashboard_view: "GiveawaysDashboardView", cfg: Dict[str, Any], lang: str):
        super().__init__(title=get_string("giveaways.dashboard.modal_style_title", lang)[:45])
        self.dashboard_view = dashboard_view
        self.lang = lang

        if hasattr(ui, "TextDisplay"):
            self.add_item(ui.TextDisplay(content=get_string("giveaways.dashboard.modal_style_help", lang)))
        self.btn_label_input = ui.TextInput(
            label=get_string("giveaways.dashboard.modal_button_label", lang)[:45],
            default=str(cfg["button_label"]),
            max_length=80,
            required=False,
        )
        self.add_item(self.btn_label_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        cfg = await get_giveaways_config(self.dashboard_view.server_settings, self.dashboard_view.guild.id)
        cfg["button_label"] = (self.btn_label_input.value or "").strip()[:80]
        await save_giveaways_config(self.dashboard_view.server_settings, self.dashboard_view.guild.id, cfg)
        await self.dashboard_view.build()
        await interaction.response.edit_message(view=self.dashboard_view, allowed_mentions=discord.AllowedMentions.none())


class GiveawaysCustomColorModal(ui.Modal):
    """Focused 1-field modal for setting a custom giveaway card accent hex color."""

    def __init__(self, dashboard_view: "GiveawaysDashboardView", cfg: Dict[str, Any], lang: str):
        super().__init__(title=get_string("common.colors.custom_modal_title", lang)[:45])
        self.dashboard_view = dashboard_view
        self.lang = lang

        if hasattr(ui, "TextDisplay"):
            self.add_item(ui.TextDisplay(content=get_string("common.colors.custom_modal_help", lang)))
        self.color_input = ui.TextInput(
            label=get_string("common.colors.hex_label", lang)[:45],
            default=str(cfg["accent_color"]),
            placeholder="#5865F2",
            max_length=7,
            required=True,
        )
        self.add_item(self.color_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw_color = self.color_input.value.strip()
        if not HEX_COLOR_RE.match(raw_color):
            await interaction.response.send_message(
                view=template.error(
                    get_string("giveaways.errors.invalid_color_title", self.lang),
                    get_string("giveaways.errors.invalid_color_desc", self.lang),
                ),
                ephemeral=True,
            )
            return

        cfg = await get_giveaways_config(self.dashboard_view.server_settings, self.dashboard_view.guild.id)
        cfg["accent_color"] = normalize_hex_color(raw_color)
        await save_giveaways_config(self.dashboard_view.server_settings, self.dashboard_view.guild.id, cfg)
        await self.dashboard_view.build()
        await interaction.response.edit_message(view=self.dashboard_view, allowed_mentions=discord.AllowedMentions.none())


class GiveawaysTemplatesModal(ui.Modal):
    """Modal for editing winner and no-winner message templates."""

    def __init__(self, dashboard_view: "GiveawaysDashboardView", cfg: Dict[str, Any], lang: str):
        super().__init__(title=get_string("giveaways.dashboard.modal_templates_title", lang)[:45])
        self.dashboard_view = dashboard_view
        self.lang = lang

        if hasattr(ui, "TextDisplay"):
            self.add_item(ui.TextDisplay(content=get_string("giveaways.dashboard.modal_templates_help", lang)))
        self.win_tpl_input = ui.TextInput(
            label=get_string("giveaways.dashboard.modal_winner_tpl_label", lang)[:45],
            default=str(cfg["winner_message_template"]),
            placeholder="Congrats {winners}! You won **{prize}**!",
            style=discord.TextStyle.paragraph,
            max_length=500,
            required=False,
        )
        self.no_win_tpl_input = ui.TextInput(
            label=get_string("giveaways.dashboard.modal_no_winner_tpl_label", lang)[:45],
            default=str(cfg["no_winner_message_template"]),
            style=discord.TextStyle.paragraph,
            max_length=500,
            required=False,
        )
        self.add_item(self.win_tpl_input)
        self.add_item(self.no_win_tpl_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        cfg = await get_giveaways_config(self.dashboard_view.server_settings, self.dashboard_view.guild.id)
        cfg["winner_message_template"] = (self.win_tpl_input.value or "").strip()[:500]
        cfg["no_winner_message_template"] = (self.no_win_tpl_input.value or "").strip()[:500]
        await save_giveaways_config(self.dashboard_view.server_settings, self.dashboard_view.guild.id, cfg)
        await self.dashboard_view.build()
        await interaction.response.edit_message(view=self.dashboard_view, allowed_mentions=discord.AllowedMentions.none())


class GiveawaysDashboardView(ui.LayoutView):
    """Tabbed Components V2 configuration dashboard for Giveaways."""

    _TABS = (
        ("general", "giveaways.dashboard.tab_general"),
        ("eligibility", "giveaways.dashboard.tab_eligibility"),
        ("style", "giveaways.dashboard.tab_style"),
    )

    def __init__(
        self,
        bot,
        server_settings,
        guild: discord.Guild,
        user: discord.abc.User,
        tab: str = "general",
        from_dashboard: bool = False,
    ):
        super().__init__(timeout=None)
        self.bot = bot
        self.server_settings = server_settings
        self.guild = guild
        self.user = user
        self.active_tab = tab if tab in ("general", "eligibility", "style") else "general"
        self.from_dashboard = from_dashboard
        self._selected_bonus_role_id: Optional[int] = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        lang = await resolve_locale(interaction)
        if interaction.user.id != self.user.id:
            await interaction.response.send_message(
                view=template.error(
                    get_string("giveaways.errors.not_your_menu_title", lang),
                    get_string("giveaways.errors.not_your_menu_desc", lang),
                ),
                ephemeral=True,
            )
            return False
        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message(
                view=template.error(
                    get_string("giveaways.errors.no_permission_title", lang),
                    get_string("giveaways.errors.no_permission_desc", lang),
                ),
                ephemeral=True,
            )
            return False
        return True

    def _on_off_button(self, enabled: bool, lang: str, callback) -> ui.Button:
        btn = ui.Button(
            label=get_string(
                "giveaways.dashboard.on_short" if enabled else "giveaways.dashboard.off_short",
                lang,
            )[:80],
            style=discord.ButtonStyle.success if enabled else discord.ButtonStyle.secondary,
        )
        btn.callback = callback
        return btn

    def _edit_button(self, lang: str, callback) -> ui.Button:
        btn = ui.Button(
            label=get_string("giveaways.dashboard.btn_edit", lang)[:80],
            style=discord.ButtonStyle.secondary,
        )
        btn.callback = callback
        return btn

    def _build_tab_navigation_row(self, lang: str) -> ui.ActionRow:
        buttons: List[ui.Button] = []
        for tab_key, label_key in self._TABS:
            is_active = self.active_tab == tab_key
            btn = ui.Button(
                label=get_string(label_key, lang)[:80],
                style=discord.ButtonStyle.primary if is_active else discord.ButtonStyle.secondary,
                disabled=is_active,
            )

            def _make_tab_cb(target: str):
                async def _cb(interaction: discord.Interaction):
                    self.active_tab = target
                    await self.build()
                    await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())
                return _cb

            btn.callback = _make_tab_cb(tab_key)
            buttons.append(btn)

        if self.from_dashboard:
            back_btn = ui.Button(
                label=get_string("giveaways.dashboard.btn_back", lang)[:80],
                style=discord.ButtonStyle.secondary,
            )

            async def back_cb(interaction: discord.Interaction):
                from dashboard import updateDashboard

                await interaction.response.defer()
                await updateDashboard(interaction.message, self.server_settings, self.bot)

            back_btn.callback = back_cb
            buttons.append(back_btn)

        return ui.ActionRow(*buttons)

    async def build(self) -> None:
        self.clear_items()
        settings = await self.server_settings.get_settings(self.guild.id)
        lang = settings.get("language", "en") if isinstance(settings, dict) else "en"
        cfg = normalize_giveaways_config(settings.get("giveaways") if isinstance(settings, dict) else None)
        enabled = cfg["enabled"]

        async def _toggle_master(interaction: discord.Interaction):
            cur = await get_giveaways_config(self.server_settings, self.guild.id)
            cur["enabled"] = not cur["enabled"]
            await save_giveaways_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        master_btn = self._on_off_button(enabled, lang, _toggle_master)
        status_label = get_string(
            "giveaways.dashboard.enabled" if enabled else "giveaways.dashboard.disabled",
            lang,
        )
        ch_text = (
            f"<#{cfg['default_channel_id']}>"
            if cfg["default_channel_id"]
            else get_string("giveaways.dashboard.not_set", lang)
        )
        subtitle = get_string(
            "giveaways.dashboard.subtitle",
            lang,
            status=status_label,
            channel=ch_text,
            winners=cfg["default_winners"],
        )

        header_section = ui.Section(
            ui.TextDisplay(content=f"# {get_string('giveaways.dashboard.title', lang)}\n{subtitle}"),
            accessory=master_btn,
        )

        items: List[Any] = [
            header_section,
            ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            self._build_tab_navigation_row(lang),
            ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
        ]

        if self.active_tab == "general":
            self._build_tab_general(items, cfg, lang)
            page_num = 1
        elif self.active_tab == "eligibility":
            self._build_tab_eligibility(items, cfg, lang)
            page_num = 2
        else:
            self._build_tab_style(items, cfg, lang)
            page_num = 3

        footer = get_string("giveaways.dashboard.footer", lang, page=page_num, total=len(self._TABS))
        accent = discord.Colour.green() if enabled else discord.Colour.red()
        _render_dashboard_panel(self, items, accent_colour=accent, footer=footer)

    def _build_tab_general(self, items: List[Any], cfg: Dict[str, Any], lang: str) -> None:
        # 1. Default Giveaway Channel
        items.append(
            ui.TextDisplay(
                content=(
                    f"**{get_string('giveaways.dashboard.default_channel_label', lang)}**\n"
                    f"-# {get_string('giveaways.dashboard.default_channel_desc', lang)}"
                )
            )
        )
        ch_select = ui.ChannelSelect(
            placeholder=get_string("giveaways.dashboard.default_channel_placeholder", lang)[:100],
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            min_values=0,
            max_values=1,
        )
        if cfg["default_channel_id"]:
            ch_select.default_values = [discord.Object(id=int(cfg["default_channel_id"]))]

        async def _ch_cb(interaction: discord.Interaction):
            cur = await get_giveaways_config(self.server_settings, self.guild.id)
            cur["default_channel_id"] = int(ch_select.values[0].id) if ch_select.values else None
            await save_giveaways_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        ch_select.callback = _ch_cb
        items.append(ui.ActionRow(ch_select))

        # 2. Default Winners
        async def _winners_cb(interaction: discord.Interaction):
            cur = await get_giveaways_config(self.server_settings, self.guild.id)
            await interaction.response.send_modal(GiveawaysGeneralModal(self, cur, lang))

        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('giveaways.dashboard.default_winners_label', lang)}**\n"
                        f"-# {get_string('giveaways.dashboard.default_winners_desc', lang, winners=cfg['default_winners'])}"
                    )
                ),
                accessory=self._edit_button(lang, _winners_cb),
            )
        )

        # 3. Allow Host Entry
        async def _host_cb(interaction: discord.Interaction):
            cur = await get_giveaways_config(self.server_settings, self.guild.id)
            cur["allow_host_entry"] = not cur["allow_host_entry"]
            await save_giveaways_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('giveaways.dashboard.allow_host_label', lang)}**\n"
                        f"-# {get_string('giveaways.dashboard.allow_host_desc', lang)}"
                    )
                ),
                accessory=self._on_off_button(cfg["allow_host_entry"], lang, _host_cb),
            )
        )

        # 4. Ping Winners
        async def _ping_cb(interaction: discord.Interaction):
            cur = await get_giveaways_config(self.server_settings, self.guild.id)
            cur["ping_winners"] = not cur["ping_winners"]
            await save_giveaways_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('giveaways.dashboard.ping_winners_label', lang)}**\n"
                        f"-# {get_string('giveaways.dashboard.ping_winners_desc', lang)}"
                    )
                ),
                accessory=self._on_off_button(cfg["ping_winners"], lang, _ping_cb),
            )
        )

        # 5. Manager Roles
        items.append(
            ui.TextDisplay(
                content=(
                    f"**{get_string('giveaways.dashboard.manager_roles_label', lang)}**\n"
                    f"-# {get_string('giveaways.dashboard.manager_roles_desc', lang)}"
                )
            )
        )
        mgr_select = ui.RoleSelect(
            placeholder=get_string("giveaways.dashboard.manager_roles_placeholder", lang)[:100],
            min_values=0,
            max_values=10,
        )
        if cfg["manager_role_ids"]:
            mgr_select.default_values = [discord.Object(id=int(rid)) for rid in cfg["manager_role_ids"][:10]]

        async def _mgr_cb(interaction: discord.Interaction):
            cur = await get_giveaways_config(self.server_settings, self.guild.id)
            cur["manager_role_ids"] = [int(r.id) for r in mgr_select.values if int(r.id) != self.guild.id]
            await save_giveaways_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        mgr_select.callback = _mgr_cb
        items.append(ui.ActionRow(mgr_select))

    def _build_tab_eligibility(self, items: List[Any], cfg: Dict[str, Any], lang: str) -> None:
        # 1. Blocked Roles
        items.append(
            ui.TextDisplay(
                content=(
                    f"**{get_string('giveaways.dashboard.blocked_roles_label', lang)}**\n"
                    f"-# {get_string('giveaways.dashboard.blocked_roles_desc', lang)}"
                )
            )
        )
        blocked_select = ui.RoleSelect(
            placeholder=get_string("giveaways.dashboard.blocked_roles_placeholder", lang)[:100],
            min_values=0,
            max_values=10,
        )
        if cfg["blocked_role_ids"]:
            blocked_select.default_values = [discord.Object(id=int(rid)) for rid in cfg["blocked_role_ids"][:10]]

        async def _blocked_cb(interaction: discord.Interaction):
            cur = await get_giveaways_config(self.server_settings, self.guild.id)
            cur["blocked_role_ids"] = [int(r.id) for r in blocked_select.values if int(r.id) != self.guild.id]
            await save_giveaways_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        blocked_select.callback = _blocked_cb
        items.append(ui.ActionRow(blocked_select))

        # 2. Min Account Age
        async def _age_cb(interaction: discord.Interaction):
            cur = await get_giveaways_config(self.server_settings, self.guild.id)
            await interaction.response.send_modal(GiveawaysMinAgeModal(self, cur, lang))

        min_age_val = (
            get_string("giveaways.dashboard.days_value", lang, days=cfg["min_account_age_days"])
            if cfg["min_account_age_days"] > 0
            else get_string("giveaways.dashboard.off_value", lang)
        )
        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('giveaways.dashboard.min_age_label', lang)}**\n"
                        f"-# {get_string('giveaways.dashboard.min_age_desc', lang, value=min_age_val)}"
                    )
                ),
                accessory=self._edit_button(lang, _age_cb),
            )
        )

        # 3. Interactive Bonus Entries Picker (ZERO raw role_id:bonus typing!)
        bonus_map: Dict[str, int] = cfg.get("bonus_role_entries") or {}
        if bonus_map:
            bonus_lines = ", ".join(f"<@&{rid}> (+{cnt})" for rid, cnt in bonus_map.items())
        else:
            bonus_lines = get_string("giveaways.dashboard.none", lang)

        selected_role_obj = (
            self.guild.get_role(int(self._selected_bonus_role_id))
            if self._selected_bonus_role_id and hasattr(self.guild, "get_role")
            else None
        )
        selected_role_name = (
            f"@{selected_role_obj.name}"
            if selected_role_obj
            else (f"<@&{self._selected_bonus_role_id}>" if self._selected_bonus_role_id else "")
        )
        selected_role_mention = f"<@&{self._selected_bonus_role_id}>" if self._selected_bonus_role_id else ""

        bonus_header_lines = [
            f"**{get_string('giveaways.dashboard.bonus_picker_label', lang)}**",
            f"-# {get_string('giveaways.dashboard.bonus_steps_hint', lang)}",
            f"-# {get_string('giveaways.dashboard.bonus_active_desc', lang, bonuses=bonus_lines)}",
        ]
        if self._selected_bonus_role_id:
            bonus_header_lines.append(
                f"-# {get_string('giveaways.dashboard.bonus_selected_hint', lang, role=selected_role_mention)}"
            )

        items.append(ui.TextDisplay(content="\n".join(bonus_header_lines)))

        bonus_role_select = ui.RoleSelect(
            placeholder=get_string("giveaways.dashboard.bonus_role_placeholder", lang)[:100],
            min_values=0,
            max_values=1,
        )
        if self._selected_bonus_role_id:
            bonus_role_select.default_values = [discord.Object(id=int(self._selected_bonus_role_id))]

        async def _bonus_role_cb(interaction: discord.Interaction):
            if bonus_role_select.values and int(bonus_role_select.values[0].id) != self.guild.id:
                self._selected_bonus_role_id = int(bonus_role_select.values[0].id)
            else:
                self._selected_bonus_role_id = None
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        bonus_role_select.callback = _bonus_role_cb
        items.append(ui.ActionRow(bonus_role_select))

        amount_placeholder = (
            get_string("giveaways.dashboard.bonus_amount_placeholder_for_role", lang, role=selected_role_name)
            if self._selected_bonus_role_id
            else get_string("giveaways.dashboard.bonus_amount_placeholder_locked", lang)
        )
        bonus_amount_select = ui.Select(
            placeholder=amount_placeholder[:100],
            min_values=1,
            max_values=1,
            disabled=(self._selected_bonus_role_id is None),
        )
        current_bonus = bonus_map.get(str(self._selected_bonus_role_id)) if self._selected_bonus_role_id else None
        for val, key in (
            ("1", "giveaways.dashboard.bonus_opt_1"),
            ("2", "giveaways.dashboard.bonus_opt_2"),
            ("3", "giveaways.dashboard.bonus_opt_3"),
            ("5", "giveaways.dashboard.bonus_opt_5"),
            ("10", "giveaways.dashboard.bonus_opt_10"),
            ("0", "giveaways.dashboard.bonus_opt_remove"),
        ):
            bonus_amount_select.add_option(
                label=get_string(key, lang)[:100],
                value=val,
                default=(current_bonus is not None and str(current_bonus) == val),
            )

        async def _bonus_amount_cb(interaction: discord.Interaction):
            if not self._selected_bonus_role_id or not bonus_amount_select.values:
                await interaction.response.defer()
                return
            chosen_val = int(bonus_amount_select.values[0])
            cur = await get_giveaways_config(self.server_settings, self.guild.id)
            bonuses = dict(cur.get("bonus_role_entries") or {})
            role_key = str(self._selected_bonus_role_id)
            if chosen_val <= 0:
                bonuses.pop(role_key, None)
            else:
                bonuses[role_key] = chosen_val
            cur["bonus_role_entries"] = bonuses
            await save_giveaways_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        bonus_amount_select.callback = _bonus_amount_cb
        items.append(ui.ActionRow(bonus_amount_select))

    def _build_tab_style(self, items: List[Any], cfg: Dict[str, Any], lang: str) -> None:
        # 1. DM Winners
        async def _dm_win_cb(interaction: discord.Interaction):
            cur = await get_giveaways_config(self.server_settings, self.guild.id)
            cur["dm_winners"] = not cur["dm_winners"]
            await save_giveaways_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('giveaways.dashboard.dm_winners_label', lang)}**\n"
                        f"-# {get_string('giveaways.dashboard.dm_winners_desc', lang)}"
                    )
                ),
                accessory=self._on_off_button(cfg["dm_winners"], lang, _dm_win_cb),
            )
        )

        # 2. DM Host on End
        async def _dm_host_cb(interaction: discord.Interaction):
            cur = await get_giveaways_config(self.server_settings, self.guild.id)
            cur["dm_host_on_end"] = not cur["dm_host_on_end"]
            await save_giveaways_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('giveaways.dashboard.dm_host_label', lang)}**\n"
                        f"-# {get_string('giveaways.dashboard.dm_host_desc', lang)}"
                    )
                ),
                accessory=self._on_off_button(cfg["dm_host_on_end"], lang, _dm_host_cb),
            )
        )

        # 3. Card Accent Color Preset Picker (+ Custom Hex)
        cur_color = str(cfg.get("accent_color") or DEFAULT_GIVEAWAYS_CONFIG["accent_color"]).upper()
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
            cur = await get_giveaways_config(self.server_settings, self.guild.id)
            if selected == "custom":
                await interaction.response.send_modal(GiveawaysCustomColorModal(self, cur, lang))
                return
            cur["accent_color"] = normalize_hex_color(selected)
            await save_giveaways_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        color_select.callback = _on_color_select
        items.append(ui.ActionRow(color_select))

        # 4. Button Label
        async def _style_cb(interaction: discord.Interaction):
            cur = await get_giveaways_config(self.server_settings, self.guild.id)
            await interaction.response.send_modal(GiveawaysStyleModal(self, cur, lang))

        default_val = get_string("giveaways.dashboard.default_value", lang)
        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('giveaways.dashboard.style_label', lang)}**\n"
                        f"-# {get_string('giveaways.dashboard.style_desc', lang, label=cfg['button_label'] or default_val, color=cfg['accent_color'])}"
                    )
                ),
                accessory=self._edit_button(lang, _style_cb),
            )
        )

        # 4. Winner & No-Winner Templates
        async def _templates_cb(interaction: discord.Interaction):
            cur = await get_giveaways_config(self.server_settings, self.guild.id)
            await interaction.response.send_modal(GiveawaysTemplatesModal(self, cur, lang))

        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('giveaways.dashboard.templates_label', lang)}**\n"
                        f"-# {get_string('giveaways.dashboard.templates_desc', lang)}"
                    )
                ),
                accessory=self._edit_button(lang, _templates_cb),
            )
        )


class GiveawaysDashButton(ui.Button):
    """Launcher button injected into NiteBot's main /dashboard."""

    def __init__(self, bot_instance, server_settings, lang: str = "en"):
        super().__init__(
            label=get_string("giveaways.dashboard.launcher_label", lang),
            style=discord.ButtonStyle.secondary,
            custom_id="giveaways_dash_btn",
        )
        self.bot = bot_instance
        self.server_settings = server_settings
        self.lang = lang

    async def callback(self, interaction: discord.Interaction) -> None:
        lang = await resolve_locale(interaction)
        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message(
                view=template.error(
                    get_string("giveaways.errors.no_permission_title", lang),
                    get_string("giveaways.errors.no_permission_desc", lang),
                ),
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        view = GiveawaysDashboardView(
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

def register_giveaways_settings() -> None:
    """Register all 15 giveaways.* settings into core.settings_registry."""
    try:
        from core.settings_registry import register_setting
    except ImportError:
        return

    def _make_getter(field: str):
        def _getter(settings_dict: dict, ctx: dict):
            raw = settings_dict.get("giveaways")
            cfg = normalize_giveaways_config(raw)
            is_set = isinstance(raw, dict) and field in raw and raw[field] is not None
            return cfg[field], is_set

        return _getter

    def _make_setter(field: str):
        def _setter(settings_dict: dict, new_val: Any, ctx: dict):
            cfg = normalize_giveaways_config(settings_dict.get("giveaways"))
            cfg[field] = new_val
            settings_dict["giveaways"] = normalize_giveaways_config(cfg)

        return _setter

    register_setting(
        key="giveaways.enabled",
        description="Enable or disable server giveaways.",
        value_type="bool",
        default=True,
        getter=_make_getter("enabled"),
        setter=_make_setter("enabled"),
        category="giveaways",
        source="giveaways",
    )
    register_setting(
        key="giveaways.default_channel_id",
        description="Default text channel ID for new giveaways.",
        value_type="channel_id",
        channel_types=("text",),
        default=None,
        nullable=True,
        getter=_make_getter("default_channel_id"),
        setter=_make_setter("default_channel_id"),
        category="giveaways",
        source="giveaways",
    )
    register_setting(
        key="giveaways.default_winners",
        description="Default number of winners for new giveaways (1-20).",
        value_type="int",
        default=1,
        min_value=1,
        max_value=20,
        getter=_make_getter("default_winners"),
        setter=_make_setter("default_winners"),
        category="giveaways",
        source="giveaways",
    )
    register_setting(
        key="giveaways.manager_role_ids",
        description="List of role IDs permitted to manage giveaways.",
        value_type="role_id_list",
        default=[],
        getter=_make_getter("manager_role_ids"),
        setter=_make_setter("manager_role_ids"),
        category="giveaways",
        source="giveaways",
    )
    register_setting(
        key="giveaways.button_label",
        description="Custom label for the giveaway Join/Leave button.",
        value_type="str",
        default="",
        getter=_make_getter("button_label"),
        setter=_make_setter("button_label"),
        category="giveaways",
        source="giveaways",
    )
    register_setting(
        key="giveaways.accent_color",
        description="Hex accent color (#RRGGBB) for active giveaway V2 cards.",
        value_type="str",
        default="#5865F2",
        getter=_make_getter("accent_color"),
        setter=_make_setter("accent_color"),
        category="giveaways",
        source="giveaways",
    )
    register_setting(
        key="giveaways.dm_winners",
        description="Send a DM to winners when a giveaway ends.",
        value_type="bool",
        default=True,
        getter=_make_getter("dm_winners"),
        setter=_make_setter("dm_winners"),
        category="giveaways",
        source="giveaways",
    )
    register_setting(
        key="giveaways.dm_host_on_end",
        description="Send a summary DM to the giveaway host when it ends.",
        value_type="bool",
        default=False,
        getter=_make_getter("dm_host_on_end"),
        setter=_make_setter("dm_host_on_end"),
        category="giveaways",
        source="giveaways",
    )
    register_setting(
        key="giveaways.winner_message_template",
        description="Custom winner announcement template ({prize}, {winners}, {giveaway_id}, {host}).",
        value_type="str",
        default="",
        getter=_make_getter("winner_message_template"),
        setter=_make_setter("winner_message_template"),
        category="giveaways",
        source="giveaways",
    )
    register_setting(
        key="giveaways.no_winner_message_template",
        description="Custom no-winner announcement template ({prize}, {giveaway_id}, {host}).",
        value_type="str",
        default="",
        getter=_make_getter("no_winner_message_template"),
        setter=_make_setter("no_winner_message_template"),
        category="giveaways",
        source="giveaways",
    )
    register_setting(
        key="giveaways.allow_host_entry",
        description="Allow the giveaway host to enter their own giveaway.",
        value_type="bool",
        default=False,
        getter=_make_getter("allow_host_entry"),
        setter=_make_setter("allow_host_entry"),
        category="giveaways",
        source="giveaways",
    )
    register_setting(
        key="giveaways.bonus_role_entries",
        description="Mapping of role ID strings to extra giveaway entry weights (1-20).",
        value_type="dict",
        default=dict,
        getter=_make_getter("bonus_role_entries"),
        setter=_make_setter("bonus_role_entries"),
        category="giveaways",
        source="giveaways",
    )
    register_setting(
        key="giveaways.blocked_role_ids",
        description="List of role IDs blocked from entering giveaways.",
        value_type="role_id_list",
        default=[],
        getter=_make_getter("blocked_role_ids"),
        setter=_make_setter("blocked_role_ids"),
        category="giveaways",
        source="giveaways",
    )
    register_setting(
        key="giveaways.min_account_age_days",
        description="Minimum Discord account age in days required to enter giveaways (0-3650).",
        value_type="int",
        default=0,
        min_value=0,
        max_value=3650,
        getter=_make_getter("min_account_age_days"),
        setter=_make_setter("min_account_age_days"),
        category="giveaways",
        source="giveaways",
    )
    register_setting(
        key="giveaways.ping_winners",
        description="Mention winners in the winner announcement message.",
        value_type="bool",
        default=True,
        getter=_make_getter("ping_winners"),
        setter=_make_setter("ping_winners"),
        category="giveaways",
        source="giveaways",
    )


# ---------------------------------------------------------------------------
# Giveaways Cog, Persistent Interaction Handler & Auto-Draw Loop
# ---------------------------------------------------------------------------

class GiveawaysCog(commands.Cog):
    """Handles persistent giveaways, Join/Leave button clicks, and auto-draw."""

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
        unregister_dashboard_button(GiveawaysDashButton)
        if self.auto_draw_loop.is_running():
            self.auto_draw_loop.cancel()

    async def _guild_lang(self, guild_id: int) -> str:
        settings = await self.bot.server_settings.get_settings(guild_id)
        return settings.get("language", "en") if isinstance(settings, dict) else "en"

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
        cfg = (
            await get_giveaways_config(self.bot.server_settings, rec["guild_id"])
            if hasattr(self.bot, "server_settings")
            else normalize_giveaways_config(None)
        )

        weights: Optional[Dict[int, int]] = None
        if guild is not None and cfg["bonus_role_entries"]:
            weights = {}
            for uid in rec["entrants"]:
                member = guild.get_member(int(uid))
                role_ids = {int(r.id) for r in getattr(member, "roles", [])} if member else set()
                weights[int(uid)] = compute_entrant_weight(role_ids, cfg["bonus_role_entries"])

        winners = draw_winners(rec["entrants"], rec["winner_count"], weights=weights)
        updated = await self.store.mark_ended(giveaway_id, winners)
        if not updated:
            return None

        if not guild:
            return updated

        lang = await self._guild_lang(guild.id)
        channel = guild.get_channel(updated["channel_id"])
        host_mention = f"<@{updated['host_id']}>"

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
                announce_view = template.success(
                    get_string("giveaways.announce.winners_title", lang),
                    desc,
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
                announce_view = template.warning(
                    get_string("giveaways.announce.no_entrants_title", lang),
                    desc,
                )

            try:
                await channel.send(view=announce_view)
            except (discord.Forbidden, discord.HTTPException):
                pass

        # Optional DMs to winners
        if winners and cfg["dm_winners"]:
            for uid in winners:
                member = guild.get_member(int(uid))
                if member is not None:
                    try:
                        await member.send(
                            view=template.success(
                                get_string("giveaways.dm.winner_title", lang),
                                get_string(
                                    "giveaways.dm.winner_desc",
                                    lang,
                                    prize=updated["prize"],
                                    server=guild.name,
                                    giveaway_id=updated["id"],
                                ),
                            )
                        )
                    except (discord.Forbidden, discord.HTTPException):
                        pass

        # Optional DM to host
        if cfg["dm_host_on_end"]:
            host_member = guild.get_member(int(updated["host_id"]))
            if host_member is not None:
                winners_str = (
                    ", ".join(f"<@{uid}>" for uid in winners)
                    if winners
                    else get_string("giveaways.card.no_winners", lang)
                )
                try:
                    await host_member.send(
                        view=template.message(
                            title=get_string("giveaways.dm.host_title", lang),
                            message=get_string(
                                "giveaways.dm.host_desc",
                                lang,
                                prize=updated["prize"],
                                server=guild.name,
                                winners=winners_str,
                                entrants=len(updated.get("entrants") or []),
                                giveaway_id=updated["id"],
                            ),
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

        cfg = (
            await get_giveaways_config(self.bot.server_settings, rec["guild_id"])
            if hasattr(self.bot, "server_settings")
            else normalize_giveaways_config(None)
        )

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

    @giveaway_group.command(name="create", description="Start a new persistent giveaway")
    @app_commands.describe(
        duration="Duration or end time (e.g. 10m, 2d 4h, tomorrow 6pm, in 2 hours)",
        prize="Prize description",
        winners="Number of winners (1-20, defaults to server setting)",
        channel="Target channel (defaults to configured giveaway channel or current channel)",
        required_role="Optional role required to enter",
        min_level="Optional minimum server level required to enter",
    )
    async def giveaway_create(
        self,
        interaction: discord.Interaction,
        duration: str,
        prize: str,
        winners: Optional[app_commands.Range[int, 1, 20]] = None,
        channel: Optional[discord.TextChannel] = None,
        required_role: Optional[discord.Role] = None,
        min_level: Optional[app_commands.Range[int, 0, 1000]] = 0,
    ) -> None:
        lang = await resolve_locale(interaction)
        cfg = await get_giveaways_config(self.bot.server_settings, interaction.guild.id)
        if not cfg["enabled"]:
            await interaction.response.send_message(
                view=template.warning(
                    get_string("giveaways.errors.disabled_title", lang),
                    get_string("giveaways.errors.disabled_desc", lang),
                ),
                ephemeral=True,
            )
            return

        seconds = parse_giveaway_duration(duration, lang=lang)
        if seconds is None:
            await interaction.response.send_message(
                view=template.error(
                    get_string("giveaways.errors.invalid_duration_title", lang),
                    get_string("giveaways.errors.invalid_duration_desc", lang),
                ),
                ephemeral=True,
            )
            return

        target_channel = channel
        if target_channel is None and cfg["default_channel_id"]:
            target_channel = interaction.guild.get_channel(cfg["default_channel_id"])
        if target_channel is None:
            target_channel = interaction.channel

        winner_count = int(winners) if winners is not None else cfg["default_winners"]
        ends_at = int(time.time()) + seconds
        rec = await self.store.create_giveaway(
            guild_id=interaction.guild.id,
            channel_id=target_channel.id,
            host_id=interaction.user.id,
            prize=prize,
            winner_count=winner_count,
            ends_at=ends_at,
            required_role_id=required_role.id if required_role else None,
            min_level=int(min_level or 0),
        )

        guild_lang = await self._guild_lang(interaction.guild.id)
        try:
            posted = await target_channel.send(
                view=GiveawayCardView(
                    rec,
                    lang=guild_lang,
                    accent_color=cfg["accent_color"],
                    button_label=cfg["button_label"],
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

        await _emit_modlog(
            self.bot,
            interaction.guild.id,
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

        await interaction.response.send_message(
            view=template.success(
                get_string("giveaways.create.title", lang),
                get_string(
                    "giveaways.create.desc",
                    lang,
                    prize=rec["prize"],
                    channel=target_channel.mention,
                    giveaway_id=rec["id"],
                ),
            ),
            ephemeral=True,
        )

    @giveaway_group.command(name="end", description="End an active giveaway immediately")
    @app_commands.describe(giveaway_id="The giveaway ID to end")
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
        giveaway_id="The ended giveaway ID",
        count="Number of new winners to draw (defaults to original winner count)",
    )
    async def giveaway_reroll(
        self,
        interaction: discord.Interaction,
        giveaway_id: str,
        count: Optional[app_commands.Range[int, 1, 20]] = None,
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

        draw_count = int(count) if count is not None else rec["winner_count"]
        new_winners = draw_winners(rec["entrants"], draw_count, exclude=set(rec["winners"]))
        if not new_winners:
            new_winners = draw_winners(rec["entrants"], draw_count)

        if not new_winners:
            await interaction.response.send_message(
                view=template.warning(
                    get_string("giveaways.reroll.empty_title", lang),
                    get_string("giveaways.reroll.empty_desc", lang),
                ),
                ephemeral=True,
            )
            return

        await self.store.mark_ended(giveaway_id, new_winners)
        winners_mentions = ", ".join(f"<@{uid}>" for uid in new_winners)

        await _emit_modlog(
            self.bot,
            interaction.guild.id,
            "giveaway_rerolled",
            get_string(
                "giveaways.modlog.rerolled",
                lang,
                moderator=interaction.user.mention,
                prize=rec["prize"],
                giveaway_id=rec["id"],
                winners=winners_mentions,
            ),
            action_by=interaction.user,
        )

        await interaction.response.send_message(
            view=template.success(
                get_string("giveaways.reroll.title", lang),
                get_string(
                    "giveaways.reroll.desc",
                    lang,
                    prize=rec["prize"],
                    winners=winners_mentions,
                ),
            ),
        )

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

    @giveaway_group.command(name="settings", description="Open the interactive giveaways settings dashboard")
    async def giveaway_settings(self, interaction: discord.Interaction) -> None:
        lang = await resolve_locale(interaction)
        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message(
                view=template.error(
                    get_string("giveaways.errors.no_permission_title", lang),
                    get_string("giveaways.errors.no_permission_desc", lang),
                ),
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        view = GiveawaysDashboardView(
            self.bot,
            self.bot.server_settings,
            interaction.guild,
            interaction.user,
            from_dashboard=False,
        )
        await view.build()
        await interaction.followup.send(view=view, ephemeral=True)


register_dashboard_button(GiveawaysDashButton)
register_giveaways_settings()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(GiveawaysCog(bot))
