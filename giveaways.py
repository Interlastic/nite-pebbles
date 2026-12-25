"""Nite-Pebbles Persistent V2 Giveaways system.

Provides SQL-backed giveaways surviving bot restarts, Components V2 cards
with persistent Join/Leave buttons (no reaction spam), optional role & level
requirements, background auto-draw loop, /giveaway admin commands, /ask
helper (`list_active_giveaways`), and optional moderation_logs emission.
"""

from __future__ import annotations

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
_UNIT_SECONDS = {
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
    "w": 604800,
}


# ---------------------------------------------------------------------------
# Pure Helpers (Duration, Eligibility, Winner Drawing)
# ---------------------------------------------------------------------------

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


def check_entry_eligibility(
    member_role_ids: Set[int],
    user_level: int,
    required_role_id: Optional[int] = None,
    min_level: int = 0,
) -> Tuple[bool, Optional[str]]:
    """Check whether a member satisfies optional role and level requirements.

    Returns `(eligible, failure_reason_key)` where `failure_reason_key` is
    `None`, `"role"`, or `"level"`.
    """
    if required_role_id is not None and int(required_role_id) not in {int(r) for r in member_role_ids}:
        return False, "role"
    if int(min_level or 0) > 0 and int(user_level) < int(min_level):
        return False, "level"
    return True, None


def draw_winners(
    entrants: List[int],
    winner_count: int,
    *,
    exclude: Optional[Set[int]] = None,
    rng: Optional[random.Random] = None,
) -> List[int]:
    """Randomly sample up to `winner_count` unique winners from `entrants`."""
    excluded = {int(uid) for uid in (exclude or set())}
    pool = list(dict.fromkeys(int(uid) for uid in entrants if int(uid) not in excluded))
    if not pool or winner_count <= 0:
        return []
    count = min(int(winner_count), len(pool))
    chooser = rng if rng is not None else random
    return chooser.sample(pool, count)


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


# ---------------------------------------------------------------------------
# Components V2 Giveaway Card & Announcement Views
# ---------------------------------------------------------------------------

class GiveawayCardView(ui.LayoutView):
    """Components V2 giveaway card with persistent Join/Leave button."""

    def __init__(self, giveaway: Dict[str, Any], lang: str = "en"):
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
            accent = discord.Color.blurple()

        self.add_item(
            ui.Container(
                ui.TextDisplay(content=title),
                ui.Separator(visible=True),
                ui.TextDisplay(content=body),
                accent_colour=accent,
            )
        )

        join_btn = ui.Button(
            label=get_string(
                "giveaways.card.btn_ended" if ended else "giveaways.card.btn_join",
                lang,
                count=entrants_count,
            ),
            style=discord.ButtonStyle.secondary if ended else discord.ButtonStyle.primary,
            custom_id=f"{JOIN_BUTTON_PREFIX}{gid}",
            disabled=ended,
        )
        self.add_item(ui.ActionRow(join_btn))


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
        if self.auto_draw_loop.is_running():
            self.auto_draw_loop.cancel()

    async def _guild_lang(self, guild_id: int) -> str:
        settings = await self.bot.server_settings.get_settings(guild_id)
        return settings.get("language", "en")

    async def finalize_giveaway(
        self,
        giveaway_id: str,
        *,
        ended_by: Optional[discord.abc.User] = None,
    ) -> Optional[Dict[str, Any]]:
        """Draw winners, mark giveaway ended in SQL, update card, and announce winners."""
        rec = await self.store.get_giveaway(giveaway_id)
        if not rec or rec["ended"]:
            return rec

        winners = draw_winners(rec["entrants"], rec["winner_count"])
        updated = await self.store.mark_ended(giveaway_id, winners)
        if not updated:
            return None

        guild = self.bot.get_guild(updated["guild_id"])
        if not guild:
            return updated

        lang = await self._guild_lang(guild.id)
        channel = guild.get_channel(updated["channel_id"])
        if channel is not None:
            if updated.get("message_id"):
                try:
                    msg = await channel.fetch_message(updated["message_id"])
                    await msg.edit(view=GiveawayCardView(updated, lang=lang))
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    pass

            if winners:
                winners_mentions = ", ".join(f"<@{uid}>" for uid in winners)
                announce_view = template.success(
                    get_string("giveaways.announce.winners_title", lang),
                    get_string(
                        "giveaways.announce.winners_desc",
                        lang,
                        prize=updated["prize"],
                        winners=winners_mentions,
                        giveaway_id=updated["id"],
                    ),
                )
            else:
                announce_view = template.warning(
                    get_string("giveaways.announce.no_entrants_title", lang),
                    get_string(
                        "giveaways.announce.no_entrants_desc",
                        lang,
                        prize=updated["prize"],
                        giveaway_id=updated["id"],
                    ),
                )

            try:
                await channel.send(view=announce_view)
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

        already_in = interaction.user.id in rec["entrants"]
        if not already_in:
            member_roles = {r.id for r in getattr(interaction.user, "roles", [])}
            user_level = 0
            if rec.get("min_level", 0) > 0 and interaction.guild:
                user_level = await _get_user_level(interaction.guild.id, interaction.user.id)

            eligible, reason = check_entry_eligibility(
                member_roles,
                user_level,
                required_role_id=rec.get("required_role_id"),
                min_level=rec.get("min_level", 0),
            )
            if not eligible:
                if reason == "role":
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
                await interaction.message.edit(view=GiveawayCardView(updated, lang=guild_lang))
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
        duration="Duration (e.g. 10m, 2h, 1d)",
        winners="Number of winners (1-20)",
        prize="Prize description",
        channel="Target channel (defaults to current channel)",
        required_role="Optional role required to enter",
        min_level="Optional minimum server level required to enter",
    )
    async def giveaway_create(
        self,
        interaction: discord.Interaction,
        duration: str,
        winners: app_commands.Range[int, 1, 20],
        prize: str,
        channel: Optional[discord.TextChannel] = None,
        required_role: Optional[discord.Role] = None,
        min_level: Optional[app_commands.Range[int, 0, 1000]] = 0,
    ) -> None:
        lang = await resolve_locale(interaction)
        seconds = parse_duration(duration)
        if seconds is None:
            await interaction.response.send_message(
                view=template.error(
                    get_string("giveaways.errors.invalid_duration_title", lang),
                    get_string("giveaways.errors.invalid_duration_desc", lang),
                ),
                ephemeral=True,
            )
            return

        target_channel = channel or interaction.channel
        ends_at = int(time.time()) + seconds
        rec = await self.store.create_giveaway(
            guild_id=interaction.guild.id,
            channel_id=target_channel.id,
            host_id=interaction.user.id,
            prize=prize,
            winner_count=int(winners),
            ends_at=ends_at,
            required_role_id=required_role.id if required_role else None,
            min_level=int(min_level or 0),
        )

        guild_lang = await self._guild_lang(interaction.guild.id)
        try:
            posted = await target_channel.send(view=GiveawayCardView(rec, lang=guild_lang))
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


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(GiveawaysCog(bot))
