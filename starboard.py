"""Nite-Pebbles Starboard system.

Provides SQL-backed starboard highlights with Components V2 cards,
jump-to-message link buttons, live reaction count updates, /starboard
admin commands, /dashboard integration, /ask settings registry, and
optional moderation_logs emission.
"""

from __future__ import annotations

import copy
import re
from typing import Any, Dict, List, Optional, Tuple

import discord
from discord import app_commands, ui
from discord.ext import commands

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

CUSTOM_EMOJI_RE = re.compile(r"^<a?:(?P<name>[^:]+):(?P<id>\d+)>$")

DEFAULT_STARBOARD_CONFIG: Dict[str, Any] = {
    "enabled": False,
    "channel_id": None,
    "emoji": "⭐",
    "threshold": 3,
    "self_star": False,
    "ignored_channel_ids": [],
}


# ---------------------------------------------------------------------------
# Pure Config & Reaction Matching Helpers
# ---------------------------------------------------------------------------

def normalize_starboard_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Merge a guild's raw starboard config dict with safe defaults."""
    cfg = copy.deepcopy(DEFAULT_STARBOARD_CONFIG)
    if not isinstance(raw, dict):
        return cfg

    cfg["enabled"] = bool(raw.get("enabled", cfg["enabled"]))

    ch_id = raw.get("channel_id")
    if ch_id is not None and str(ch_id).isdigit():
        cfg["channel_id"] = int(ch_id)
    else:
        cfg["channel_id"] = None

    emoji_val = raw.get("emoji")
    if isinstance(emoji_val, str) and emoji_val.strip():
        cfg["emoji"] = emoji_val.strip()[:64]

    try:
        cfg["threshold"] = max(1, min(50, int(raw.get("threshold", cfg["threshold"]))))
    except (TypeError, ValueError):
        pass

    cfg["self_star"] = bool(raw.get("self_star", cfg["self_star"]))

    ignored: List[int] = []
    for item in raw.get("ignored_channel_ids", []) or []:
        if str(item).isdigit():
            val = int(item)
            if val not in ignored:
                ignored.append(val)
    cfg["ignored_channel_ids"] = ignored

    return cfg


def reaction_matches_emoji(payload_emoji: Any, configured_emoji: str) -> bool:
    """Return True if a Discord PartialEmoji / Emoji / str matches `configured_emoji`."""
    target = (configured_emoji or "⭐").strip()
    if not target:
        target = "⭐"

    if isinstance(payload_emoji, str):
        return payload_emoji.strip() == target

    emoji_id = getattr(payload_emoji, "id", None)
    emoji_name = getattr(payload_emoji, "name", None)
    emoji_str = str(payload_emoji)

    if emoji_str == target:
        return True

    match = CUSTOM_EMOJI_RE.match(target)
    if match:
        target_id = int(match.group("id"))
        return emoji_id is not None and int(emoji_id) == target_id

    if target.isdigit() and emoji_id is not None:
        return int(target) == int(emoji_id)

    if emoji_id is None and emoji_name is not None:
        return emoji_name == target

    return False


def is_channel_eligible(config: Dict[str, Any], channel_id: int) -> bool:
    """Return True if `channel_id` can produce starboard entries."""
    if not config.get("enabled"):
        return False
    sb_channel_id = config.get("channel_id")
    if not sb_channel_id:
        return False
    if int(channel_id) == int(sb_channel_id):
        return False
    if int(channel_id) in (config.get("ignored_channel_ids") or []):
        return False
    return True


def count_valid_star_reactors(
    reactor_ids: List[int],
    author_id: int,
    bot_ids: Optional[set] = None,
    *,
    self_star: bool = False,
) -> int:
    """Count unique non-bot reactors, optionally excluding the message author."""
    bots = bot_ids or set()
    valid = set()
    for uid in reactor_ids:
        uid_int = int(uid)
        if uid_int in bots:
            continue
        if not self_star and uid_int == int(author_id):
            continue
        valid.add(uid_int)
    return len(valid)


# ---------------------------------------------------------------------------
# SQL-Backed Persistence (PostgreSQL via db.pool + db.global_data fallback)
# ---------------------------------------------------------------------------

class StarboardStore:
    """SQL-only persistence layer for per-guild starboard message mappings."""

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
                CREATE TABLE IF NOT EXISTS pebbles_starboard_entries (
                    guild_id BIGINT NOT NULL,
                    orig_msg_id BIGINT NOT NULL,
                    starboard_msg_id BIGINT NOT NULL,
                    channel_id BIGINT NOT NULL,
                    author_id BIGINT NOT NULL,
                    star_count INTEGER NOT NULL DEFAULT 0,
                    updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (guild_id, orig_msg_id)
                );
                CREATE INDEX IF NOT EXISTS idx_pebbles_starboard_guild_stars
                    ON pebbles_starboard_entries (guild_id, star_count DESC, orig_msg_id ASC);
                """
            )
        self._schema_ready = True

    @staticmethod
    def _fallback_key(guild_id: int) -> str:
        return f"starboard_guild_{int(guild_id)}"

    async def _load_fallback_guild(self, guild_id: int) -> Dict[str, Dict[str, int]]:
        raw = await self._db.get_global_data(self._fallback_key(guild_id))
        return dict(raw) if isinstance(raw, dict) else {}

    async def _save_fallback_guild(self, guild_id: int, data: Dict[str, Dict[str, int]]) -> None:
        await self._db.save_global_data(self._fallback_key(guild_id), data)

    async def get_entry(self, guild_id: int, orig_msg_id: int) -> Optional[Dict[str, int]]:
        gid, mid = int(guild_id), int(orig_msg_id)
        if self._has_pool():
            await self.ensure_schema()
            async with self._db.pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    SELECT orig_msg_id, starboard_msg_id, channel_id, author_id, star_count
                    FROM pebbles_starboard_entries
                    WHERE guild_id = $1 AND orig_msg_id = $2
                    """,
                    gid,
                    mid,
                )
            if not row:
                return None
            return {
                "orig_msg_id": int(row["orig_msg_id"]),
                "starboard_msg_id": int(row["starboard_msg_id"]),
                "channel_id": int(row["channel_id"]),
                "author_id": int(row["author_id"]),
                "star_count": int(row["star_count"]),
            }

        guild_data = await self._load_fallback_guild(gid)
        entry = guild_data.get(str(mid))
        if not isinstance(entry, dict):
            return None
        return {
            "orig_msg_id": mid,
            "starboard_msg_id": int(entry["starboard_msg_id"]),
            "channel_id": int(entry["channel_id"]),
            "author_id": int(entry["author_id"]),
            "star_count": int(entry["star_count"]),
        }

    async def upsert_entry(
        self,
        guild_id: int,
        orig_msg_id: int,
        starboard_msg_id: int,
        channel_id: int,
        author_id: int,
        star_count: int,
    ) -> Dict[str, int]:
        gid = int(guild_id)
        mid = int(orig_msg_id)
        sb_mid = int(starboard_msg_id)
        cid = int(channel_id)
        aid = int(author_id)
        stars = max(0, int(star_count))

        if self._has_pool():
            await self.ensure_schema()
            async with self._db.pool.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO pebbles_starboard_entries
                        (guild_id, orig_msg_id, starboard_msg_id, channel_id, author_id, star_count, updated_at)
                    VALUES ($1, $2, $3, $4, $5, $6, CURRENT_TIMESTAMP)
                    ON CONFLICT (guild_id, orig_msg_id) DO UPDATE SET
                        starboard_msg_id = EXCLUDED.starboard_msg_id,
                        channel_id = EXCLUDED.channel_id,
                        author_id = EXCLUDED.author_id,
                        star_count = EXCLUDED.star_count,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    gid,
                    mid,
                    sb_mid,
                    cid,
                    aid,
                    stars,
                )
        else:
            guild_data = await self._load_fallback_guild(gid)
            guild_data[str(mid)] = {
                "starboard_msg_id": sb_mid,
                "channel_id": cid,
                "author_id": aid,
                "star_count": stars,
            }
            await self._save_fallback_guild(gid, guild_data)

        return {
            "orig_msg_id": mid,
            "starboard_msg_id": sb_mid,
            "channel_id": cid,
            "author_id": aid,
            "star_count": stars,
        }

    async def delete_entry(self, guild_id: int, orig_msg_id: int) -> bool:
        gid, mid = int(guild_id), int(orig_msg_id)
        if self._has_pool():
            await self.ensure_schema()
            async with self._db.pool.acquire() as conn:
                res = await conn.execute(
                    "DELETE FROM pebbles_starboard_entries WHERE guild_id = $1 AND orig_msg_id = $2",
                    gid,
                    mid,
                )
            return res != "DELETE 0"

        guild_data = await self._load_fallback_guild(gid)
        if str(mid) not in guild_data:
            return False
        del guild_data[str(mid)]
        await self._save_fallback_guild(gid, guild_data)
        return True

    async def get_top_entries(self, guild_id: int, limit: int = 10) -> List[Dict[str, int]]:
        gid = int(guild_id)
        lim = max(1, min(25, int(limit)))
        if self._has_pool():
            await self.ensure_schema()
            async with self._db.pool.acquire() as conn:
                rows = await conn.fetch(
                    """
                    SELECT orig_msg_id, starboard_msg_id, channel_id, author_id, star_count
                    FROM pebbles_starboard_entries
                    WHERE guild_id = $1
                    ORDER BY star_count DESC, orig_msg_id ASC
                    LIMIT $2
                    """,
                    gid,
                    lim,
                )
            return [
                {
                    "orig_msg_id": int(r["orig_msg_id"]),
                    "starboard_msg_id": int(r["starboard_msg_id"]),
                    "channel_id": int(r["channel_id"]),
                    "author_id": int(r["author_id"]),
                    "star_count": int(r["star_count"]),
                }
                for r in rows
            ]

        guild_data = await self._load_fallback_guild(gid)
        items = [
            {
                "orig_msg_id": int(mid),
                "starboard_msg_id": int(v["starboard_msg_id"]),
                "channel_id": int(v["channel_id"]),
                "author_id": int(v["author_id"]),
                "star_count": int(v["star_count"]),
            }
            for mid, v in guild_data.items()
            if isinstance(v, dict)
        ]
        items.sort(key=lambda e: (-e["star_count"], e["orig_msg_id"]))
        return items[:lim]

    async def get_guild_summary(self, guild_id: int) -> Dict[str, int]:
        gid = int(guild_id)
        if self._has_pool():
            await self.ensure_schema()
            async with self._db.pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    SELECT COUNT(*) AS total_entries, COALESCE(MAX(star_count), 0) AS top_stars
                    FROM pebbles_starboard_entries
                    WHERE guild_id = $1
                    """,
                    gid,
                )
            if not row:
                return {"total_entries": 0, "top_stars": 0}
            return {
                "total_entries": int(row["total_entries"]),
                "top_stars": int(row["top_stars"]),
            }

        guild_data = await self._load_fallback_guild(gid)
        if not guild_data:
            return {"total_entries": 0, "top_stars": 0}
        counts = [int(v.get("star_count", 0)) for v in guild_data.values() if isinstance(v, dict)]
        return {
            "total_entries": len(counts),
            "top_stars": max(counts) if counts else 0,
        }


starboard_store = StarboardStore(db)


async def get_guild_starboard_summary(guild_id: int) -> Dict[str, int]:
    """Module-level helper for `/ask` (`get_starboard_status`) to query starboard stats."""
    return await starboard_store.get_guild_summary(guild_id)


# ---------------------------------------------------------------------------
# Guild Config & Optional Modlog Helpers
# ---------------------------------------------------------------------------

async def get_starboard_config(server_settings, guild_id: int) -> Dict[str, Any]:
    settings = await server_settings.get_settings(guild_id)
    return normalize_starboard_config(settings.get("starboard"))


async def save_starboard_config(server_settings, guild_id: int, config: Dict[str, Any]) -> Dict[str, Any]:
    settings = await server_settings.get_settings(guild_id)
    normalized = normalize_starboard_config(config)
    settings["starboard"] = normalized
    await server_settings.update_settings(guild_id, settings)
    return normalized


async def _emit_modlog(
    bot: commands.Bot,
    guild_id: int,
    event_type: str,
    content_text: str,
    action_by: Optional[discord.abc.User] = None,
) -> None:
    """Safely emit a starboard configuration change to moderation_logs if available."""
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
# Components V2 Starboard Card
# ---------------------------------------------------------------------------

class StarboardCardView(ui.LayoutView):
    """Components V2 highlight card posted in the starboard channel."""

    def __init__(
        self,
        *,
        author_mention: str,
        author_name: str,
        author_avatar_url: Optional[str],
        channel_mention: str,
        content: str,
        star_count: int,
        jump_url: str,
        lang: str = "en",
        image_url: Optional[str] = None,
        attachment_count: int = 0,
    ):
        super().__init__(timeout=None)
        header = get_string(
            "starboard.card.header",
            lang,
            count=star_count,
            channel=channel_mention,
        )
        author_line = get_string(
            "starboard.card.author",
            lang,
            author=author_mention,
            name=author_name,
        )
        body = (content or "").strip()
        if len(body) > 1800:
            body = body[:1797] + "..."
        if not body and attachment_count > 0:
            body = get_string("starboard.card.attachment_only", lang, count=attachment_count)
        elif not body:
            body = get_string("starboard.card.empty_content", lang)

        children: List[Any] = [
            ui.TextDisplay(content=f"### {EMOJI_STATS} {header}"),
            ui.Separator(visible=True),
        ]

        if author_avatar_url:
            children.append(
                ui.Section(
                    ui.TextDisplay(content=f"{author_line}\n\n{body}"),
                    accessory=ui.Thumbnail(media=author_avatar_url),
                )
            )
        else:
            children.append(ui.TextDisplay(content=f"{author_line}\n\n{body}"))

        if image_url:
            children.append(
                ui.TextDisplay(
                    content=get_string("starboard.card.image_link", lang, url=image_url)
                )
            )

        self.add_item(ui.Container(*children, accent_colour=discord.Color.blurple()))

        jump_btn = ui.Button(
            label=get_string("starboard.card.jump_button", lang),
            style=discord.ButtonStyle.link,
            url=jump_url,
        )
        self.add_item(ui.ActionRow(jump_btn))


# ---------------------------------------------------------------------------
# /dashboard Integration (Components V2)
# ---------------------------------------------------------------------------

class StarboardConfigModal(ui.Modal):
    """Modal for editing starboard threshold and reaction trigger emoji."""

    def __init__(self, dashboard_view: "StarboardDashboardView", cfg: Dict[str, Any], lang: str):
        super().__init__(title=get_string("starboard.dashboard.modal_title", lang))
        self.dashboard_view = dashboard_view
        self.lang = lang

        self.threshold_input = ui.TextInput(
            label=get_string("starboard.dashboard.modal_threshold_label", lang),
            default=str(cfg["threshold"]),
            max_length=3,
            required=True,
        )
        self.emoji_input = ui.TextInput(
            label=get_string("starboard.dashboard.modal_emoji_label", lang),
            default=str(cfg["emoji"]),
            max_length=64,
            required=True,
        )
        self.add_item(self.threshold_input)
        self.add_item(self.emoji_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw_threshold = self.threshold_input.value.strip()
        raw_emoji = self.emoji_input.value.strip()
        if not raw_threshold.isdigit() or not (1 <= int(raw_threshold) <= 50):
            await interaction.response.send_message(
                view=template.error(
                    get_string("starboard.errors.invalid_threshold_title", self.lang),
                    get_string("starboard.errors.invalid_threshold_desc", self.lang),
                ),
                ephemeral=True,
            )
            return

        cfg = await get_starboard_config(self.dashboard_view.server_settings, self.dashboard_view.guild.id)
        cfg["threshold"] = int(raw_threshold)
        if raw_emoji:
            cfg["emoji"] = raw_emoji
        saved = await save_starboard_config(self.dashboard_view.server_settings, self.dashboard_view.guild.id, cfg)

        await _emit_modlog(
            self.dashboard_view.bot,
            self.dashboard_view.guild.id,
            "starboard_config_updated",
            get_string(
                "starboard.modlog.config_updated",
                self.lang,
                moderator=interaction.user.mention,
                threshold=saved["threshold"],
                emoji=saved["emoji"],
            ),
            action_by=interaction.user,
        )

        await self.dashboard_view.build()
        await interaction.response.edit_message(view=self.dashboard_view)


class StarboardDashboardView(ui.LayoutView):
    """Interactive Components V2 configuration view for Starboard."""

    def __init__(self, bot, server_settings, guild: discord.Guild, user: discord.abc.User):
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
                    get_string("starboard.errors.not_your_menu_title", lang),
                    get_string("starboard.errors.not_your_menu_desc", lang),
                ),
                ephemeral=True,
            )
            return False
        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message(
                view=template.error(
                    get_string("starboard.errors.no_permission_title", lang),
                    get_string("starboard.errors.no_permission_desc", lang),
                ),
                ephemeral=True,
            )
            return False
        return True

    async def build(self) -> None:
        self.clear_items()
        settings = await self.server_settings.get_settings(self.guild.id)
        lang = settings.get("language", "en")
        cfg = normalize_starboard_config(settings.get("starboard"))
        enabled = cfg["enabled"]

        status_text = (
            f"{EMOJI_SUCCESS} {get_string('starboard.dashboard.enabled', lang)}"
            if enabled
            else f"{EMOJI_ERROR} {get_string('starboard.dashboard.disabled', lang)}"
        )
        channel_text = (
            f"<#{cfg['channel_id']}>"
            if cfg["channel_id"]
            else get_string("starboard.dashboard.not_set", lang)
        )
        self_star_text = (
            get_string("starboard.dashboard.yes", lang)
            if cfg["self_star"]
            else get_string("starboard.dashboard.no", lang)
        )
        ignored_text = (
            ", ".join(f"<#{cid}>" for cid in cfg["ignored_channel_ids"])
            if cfg["ignored_channel_ids"]
            else get_string("starboard.dashboard.none", lang)
        )

        summary_text = get_string(
            "starboard.dashboard.summary",
            lang,
            status=status_text,
            channel=channel_text,
            emoji=cfg["emoji"],
            threshold=cfg["threshold"],
            self_star=self_star_text,
            ignored=ignored_text,
        )

        self.add_item(
            ui.Container(
                ui.TextDisplay(content=f"# {EMOJI_CONFIG} {get_string('starboard.dashboard.title', lang)}"),
                ui.Separator(visible=True),
                ui.TextDisplay(content=summary_text),
                accent_colour=discord.Color.green() if enabled else discord.Color.red(),
            )
        )

        toggle_btn = ui.Button(
            label=get_string(
                "starboard.dashboard.btn_disable" if enabled else "starboard.dashboard.btn_enable",
                lang,
            ),
            style=discord.ButtonStyle.danger if enabled else discord.ButtonStyle.success,
        )

        async def toggle_cb(interaction: discord.Interaction):
            cur = await get_starboard_config(self.server_settings, self.guild.id)
            cur["enabled"] = not cur["enabled"]
            await save_starboard_config(self.server_settings, self.guild.id, cur)
            await _emit_modlog(
                self.bot,
                self.guild.id,
                "starboard_toggled",
                get_string(
                    "starboard.modlog.toggled",
                    lang,
                    moderator=interaction.user.mention,
                    state=get_string(
                        "starboard.dashboard.enabled" if cur["enabled"] else "starboard.dashboard.disabled",
                        lang,
                    ),
                ),
                action_by=interaction.user,
            )
            await self.build()
            await interaction.response.edit_message(view=self)

        toggle_btn.callback = toggle_cb

        self_star_btn = ui.Button(
            label=get_string("starboard.dashboard.btn_toggle_self_star", lang),
            style=discord.ButtonStyle.secondary,
        )

        async def self_star_cb(interaction: discord.Interaction):
            cur = await get_starboard_config(self.server_settings, self.guild.id)
            cur["self_star"] = not cur["self_star"]
            await save_starboard_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self)

        self_star_btn.callback = self_star_cb

        edit_btn = ui.Button(
            label=get_string("starboard.dashboard.btn_edit_rules", lang),
            style=discord.ButtonStyle.primary,
        )

        async def edit_cb(interaction: discord.Interaction):
            cur = await get_starboard_config(self.server_settings, self.guild.id)
            await interaction.response.send_modal(StarboardConfigModal(self, cur, lang))

        edit_btn.callback = edit_cb

        back_btn = ui.Button(
            label=get_string("starboard.dashboard.btn_back", lang),
            style=discord.ButtonStyle.secondary,
        )

        async def back_cb(interaction: discord.Interaction):
            from dashboard import updateDashboard

            await interaction.response.defer()
            await updateDashboard(interaction.message, self.server_settings, self.bot)

        back_btn.callback = back_cb

        self.add_item(ui.ActionRow(toggle_btn, self_star_btn, edit_btn, back_btn))


class StarboardDashButton(ui.Button):
    """Launcher button injected into NiteBot's main /dashboard."""

    def __init__(self, bot_instance, server_settings, lang: str = "en"):
        super().__init__(
            label=get_string("starboard.dashboard.launcher_label", lang),
            style=discord.ButtonStyle.secondary,
            custom_id="starboard_dash_btn",
        )
        self.bot = bot_instance
        self.server_settings = server_settings
        self.lang = lang

    async def callback(self, interaction: discord.Interaction) -> None:
        lang = await resolve_locale(interaction)
        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message(
                view=template.error(
                    get_string("starboard.errors.no_permission_title", lang),
                    get_string("starboard.errors.no_permission_desc", lang),
                ),
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        view = StarboardDashboardView(self.bot, self.server_settings, interaction.guild, interaction.user)
        await view.build()
        await interaction.followup.send(view=view, ephemeral=True)


# ---------------------------------------------------------------------------
# /ask Settings Registry Integration
# ---------------------------------------------------------------------------

def register_starboard_settings() -> None:
    """Register all 6 starboard.* settings into core.settings_registry."""
    try:
        from core.settings_registry import register_setting
    except ImportError:
        return

    def _make_getter(field: str):
        def _getter(settings_dict: dict, ctx: dict):
            raw = settings_dict.get("starboard")
            cfg = normalize_starboard_config(raw)
            is_set = isinstance(raw, dict) and field in raw and raw[field] is not None
            return cfg[field], is_set

        return _getter

    def _make_setter(field: str):
        def _setter(settings_dict: dict, new_val: Any, ctx: dict):
            cfg = normalize_starboard_config(settings_dict.get("starboard"))
            cfg[field] = new_val
            settings_dict["starboard"] = normalize_starboard_config(cfg)

        return _setter

    register_setting(
        key="starboard.enabled",
        description="Enable or disable the server starboard.",
        value_type="bool",
        default=False,
        getter=_make_getter("enabled"),
        setter=_make_setter("enabled"),
        category="starboard",
        source="starboard",
    )
    register_setting(
        key="starboard.channel_id",
        description="Text channel ID where starred messages are posted.",
        value_type="channel_id",
        channel_types=("text",),
        default=None,
        nullable=True,
        getter=_make_getter("channel_id"),
        setter=_make_setter("channel_id"),
        category="starboard",
        source="starboard",
    )
    register_setting(
        key="starboard.emoji",
        description="Reaction emoji that triggers the starboard (default: ⭐).",
        value_type="str",
        default="⭐",
        getter=_make_getter("emoji"),
        setter=_make_setter("emoji"),
        category="starboard",
        source="starboard",
    )
    register_setting(
        key="starboard.threshold",
        description="Minimum reactions required to post a message on the starboard (1-50).",
        value_type="int",
        default=3,
        min_value=1,
        max_value=50,
        getter=_make_getter("threshold"),
        setter=_make_setter("threshold"),
        category="starboard",
        source="starboard",
    )
    register_setting(
        key="starboard.self_star",
        description="Allow message authors to star their own messages.",
        value_type="bool",
        default=False,
        getter=_make_getter("self_star"),
        setter=_make_setter("self_star"),
        category="starboard",
        source="starboard",
    )
    register_setting(
        key="starboard.ignored_channel_ids",
        description="List of channel IDs excluded from the starboard.",
        value_type="channel_id_list",
        channel_types=("text",),
        default=[],
        getter=_make_getter("ignored_channel_ids"),
        setter=_make_setter("ignored_channel_ids"),
        category="starboard",
        source="starboard",
    )


# ---------------------------------------------------------------------------
# Starboard Cog & /starboard Admin Commands
# ---------------------------------------------------------------------------

class StarboardCog(commands.Cog):
    """Handles starboard reaction tracking and /starboard admin commands."""

    starboard_group = app_commands.Group(
        name="starboard",
        description="Configure and view the server starboard",
        default_permissions=discord.Permissions(manage_guild=True),
        guild_only=True,
    )

    def __init__(self, bot: commands.Bot, store: StarboardStore = starboard_store):
        self.bot = bot
        self.store = store

    async def cog_unload(self) -> None:
        unregister_dashboard_button(StarboardDashButton)

    async def _sync_starboard_message(
        self,
        payload: discord.RawReactionActionEvent,
    ) -> None:
        if not payload.guild_id:
            return
        guild = self.bot.get_guild(payload.guild_id)
        if not guild:
            return

        cfg = await get_starboard_config(self.bot.server_settings, guild.id)
        if not is_channel_eligible(cfg, payload.channel_id):
            return
        if not reaction_matches_emoji(payload.emoji, cfg["emoji"]):
            return

        src_channel = guild.get_channel(payload.channel_id)
        if src_channel is None:
            return
        sb_channel = guild.get_channel(cfg["channel_id"])
        if sb_channel is None:
            return

        try:
            message = await src_channel.fetch_message(payload.message_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return

        if message.author.bot:
            return

        reactor_ids: List[int] = []
        bot_ids: set = set()
        for reaction in message.reactions:
            if reaction_matches_emoji(reaction.emoji, cfg["emoji"]):
                async for user in reaction.users():
                    reactor_ids.append(user.id)
                    if getattr(user, "bot", False):
                        bot_ids.add(user.id)
                break

        star_count = count_valid_star_reactors(
            reactor_ids,
            message.author.id,
            bot_ids=bot_ids,
            self_star=cfg["self_star"],
        )

        existing = await self.store.get_entry(guild.id, message.id)
        settings = await self.bot.server_settings.get_settings(guild.id)
        lang = settings.get("language", "en")

        if star_count < cfg["threshold"]:
            if existing:
                try:
                    sb_msg = await sb_channel.fetch_message(existing["starboard_msg_id"])
                    await sb_msg.delete()
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    pass
                await self.store.delete_entry(guild.id, message.id)
            return

        image_url = None
        for att in getattr(message, "attachments", []) or []:
            ctype = getattr(att, "content_type", "") or ""
            if ctype.startswith("image/"):
                image_url = att.url
                break

        avatar_url = None
        display_avatar = getattr(message.author, "display_avatar", None)
        if display_avatar is not None:
            avatar_url = getattr(display_avatar, "url", None)

        card = StarboardCardView(
            author_mention=message.author.mention,
            author_name=getattr(message.author, "display_name", str(message.author)),
            author_avatar_url=avatar_url,
            channel_mention=src_channel.mention,
            content=message.content or "",
            star_count=star_count,
            jump_url=message.jump_url,
            lang=lang,
            image_url=image_url,
            attachment_count=len(getattr(message, "attachments", []) or []),
        )

        if existing:
            try:
                sb_msg = await sb_channel.fetch_message(existing["starboard_msg_id"])
                await sb_msg.edit(view=card)
                await self.store.upsert_entry(
                    guild.id,
                    message.id,
                    sb_msg.id,
                    src_channel.id,
                    message.author.id,
                    star_count,
                )
                return
            except discord.NotFound:
                pass
            except (discord.Forbidden, discord.HTTPException):
                return

        try:
            posted = await sb_channel.send(view=card)
        except (discord.Forbidden, discord.HTTPException):
            return

        await self.store.upsert_entry(
            guild.id,
            message.id,
            posted.id,
            src_channel.id,
            message.author.id,
            star_count,
        )

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        await self._sync_starboard_message(payload)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent) -> None:
        await self._sync_starboard_message(payload)

    @starboard_group.command(name="setup", description="Set the starboard channel and optional star threshold")
    @app_commands.describe(
        channel="Text channel where starred messages will be posted",
        threshold="Minimum stars required (1-50)",
    )
    async def starboard_setup(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        threshold: Optional[app_commands.Range[int, 1, 50]] = None,
    ) -> None:
        lang = await resolve_locale(interaction)
        cfg = await get_starboard_config(self.bot.server_settings, interaction.guild.id)
        cfg["enabled"] = True
        cfg["channel_id"] = channel.id
        if threshold is not None:
            cfg["threshold"] = int(threshold)
        saved = await save_starboard_config(self.bot.server_settings, interaction.guild.id, cfg)

        await _emit_modlog(
            self.bot,
            interaction.guild.id,
            "starboard_setup",
            get_string(
                "starboard.modlog.setup",
                lang,
                moderator=interaction.user.mention,
                channel=channel.mention,
                threshold=saved["threshold"],
            ),
            action_by=interaction.user,
        )

        await interaction.response.send_message(
            view=template.success(
                get_string("starboard.setup.title", lang),
                get_string(
                    "starboard.setup.desc",
                    lang,
                    channel=channel.mention,
                    threshold=saved["threshold"],
                    emoji=saved["emoji"],
                ),
            ),
            ephemeral=True,
        )

    @starboard_group.command(name="toggle", description="Enable or disable the starboard")
    async def starboard_toggle(self, interaction: discord.Interaction) -> None:
        lang = await resolve_locale(interaction)
        cfg = await get_starboard_config(self.bot.server_settings, interaction.guild.id)
        cfg["enabled"] = not cfg["enabled"]
        saved = await save_starboard_config(self.bot.server_settings, interaction.guild.id, cfg)

        state_label = get_string(
            "starboard.dashboard.enabled" if saved["enabled"] else "starboard.dashboard.disabled",
            lang,
        )
        await _emit_modlog(
            self.bot,
            interaction.guild.id,
            "starboard_toggled",
            get_string(
                "starboard.modlog.toggled",
                lang,
                moderator=interaction.user.mention,
                state=state_label,
            ),
            action_by=interaction.user,
        )

        await interaction.response.send_message(
            view=template.success(
                get_string("starboard.toggle.title", lang),
                get_string("starboard.toggle.desc", lang, state=state_label),
            ),
            ephemeral=True,
        )

    @starboard_group.command(name="settings", description="Open the interactive starboard settings dashboard")
    async def starboard_settings(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        view = StarboardDashboardView(self.bot, self.bot.server_settings, interaction.guild, interaction.user)
        await view.build()
        await interaction.followup.send(view=view, ephemeral=True)

    @starboard_group.command(name="top", description="View the top starred messages in this server")
    async def starboard_top(self, interaction: discord.Interaction) -> None:
        lang = await resolve_locale(interaction)
        entries = await self.store.get_top_entries(interaction.guild.id, limit=10)
        if not entries:
            await interaction.response.send_message(
                view=template.message(
                    title=get_string("starboard.top.title", lang),
                    message=get_string("starboard.top.empty", lang),
                ),
                ephemeral=True,
            )
            return

        lines = []
        for idx, entry in enumerate(entries, start=1):
            jump_url = (
                f"https://discord.com/channels/{interaction.guild.id}/"
                f"{entry['channel_id']}/{entry['orig_msg_id']}"
            )
            lines.append(
                get_string(
                    "starboard.top.row",
                    lang,
                    rank=idx,
                    stars=entry["star_count"],
                    author=f"<@{entry['author_id']}>",
                    url=jump_url,
                )
            )

        await interaction.response.send_message(
            view=template.message(
                title=get_string("starboard.top.title", lang),
                message="\n".join(lines),
            ),
            ephemeral=True,
        )


register_dashboard_button(StarboardDashButton)
register_starboard_settings()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(StarboardCog(bot))
