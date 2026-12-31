"""Nite-Pebbles Starboard system.

Provides SQL-backed starboard highlights with Components V2 cards,
jump-to-message link buttons, live reaction count updates, /starboard
admin commands, /dashboard integration, /ask settings registry, and
optional moderation_logs emission.
"""

from __future__ import annotations

import copy
from datetime import datetime, timezone
import re
from typing import Any, Dict, List, Optional, Set, Tuple

import discord
from discord import app_commands, ui
from discord.ext import commands

from core.db_manager import db
from locales import DISCORD_LOCALE_MAP, SUPPORTED_LANGUAGES, get_string, resolve_locale
from pebble_utils import register_dashboard_button, unregister_dashboard_button
from ui_templates import template

# Custom NiteBot emojis (no standard Unicode UI emojis)
EMOJI_SUCCESS = "<:ch:1481722599590334565>"
EMOJI_ERROR = "<:cr:1481722596327297177>"
EMOJI_WARN = "<:wn:1520360511039082537>"

CUSTOM_EMOJI_RE = re.compile(r"^<a?:(?P<name>[^:]+):(?P<id>\d+)>$")
HEX_COLOR_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")

DEFAULT_STARBOARD_CONFIG: Dict[str, Any] = {
    "enabled": False,
    "channel_id": None,
    "emoji": "⭐",
    "threshold": 3,
    "self_star": False,
    "ignored_channel_ids": [],
    "allow_bots": False,
    "allow_nsfw": False,
    "allow_threads": True,
    "ignored_role_ids": [],
    "remove_below_threshold": True,
    "min_account_age_days": 0,
    "show_author_avatar": True,
    "show_channel_link": True,
    "card_accent_color": "#F1C40F",
    "jump_button_label": "",
    "custom_header_template": "",
}


# ---------------------------------------------------------------------------
# Pure Config & Reaction Matching Helpers
# ---------------------------------------------------------------------------

def normalize_hex_color(raw: Optional[str], default: str = "#F1C40F") -> str:
    """Normalize a hex color string to '#RRGGBB', or return `default` if invalid."""
    if not isinstance(raw, str):
        return default
    m = HEX_COLOR_RE.match(raw.strip())
    if not m:
        return default
    return f"#{m.group(1).upper()}"


def parse_hex_color(raw: Optional[str], default: str = "#F1C40F") -> discord.Color:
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
    cfg["ignored_channel_ids"] = _dedupe_int_list(raw.get("ignored_channel_ids"))

    cfg["allow_bots"] = bool(raw.get("allow_bots", cfg["allow_bots"]))
    cfg["allow_nsfw"] = bool(raw.get("allow_nsfw", cfg["allow_nsfw"]))
    cfg["allow_threads"] = bool(raw.get("allow_threads", cfg["allow_threads"]))
    cfg["ignored_role_ids"] = _dedupe_int_list(raw.get("ignored_role_ids"))
    cfg["remove_below_threshold"] = bool(
        raw.get("remove_below_threshold", cfg["remove_below_threshold"])
    )

    try:
        cfg["min_account_age_days"] = max(
            0, min(3650, int(raw.get("min_account_age_days", cfg["min_account_age_days"])))
        )
    except (TypeError, ValueError):
        pass

    cfg["show_author_avatar"] = bool(raw.get("show_author_avatar", cfg["show_author_avatar"]))
    cfg["show_channel_link"] = bool(raw.get("show_channel_link", cfg["show_channel_link"]))
    cfg["card_accent_color"] = normalize_hex_color(
        raw.get("card_accent_color"), default=DEFAULT_STARBOARD_CONFIG["card_accent_color"]
    )

    jump_label = raw.get("jump_button_label")
    if isinstance(jump_label, str):
        cfg["jump_button_label"] = jump_label.strip()[:80]

    header_tpl = raw.get("custom_header_template")
    if isinstance(header_tpl, str):
        cfg["custom_header_template"] = header_tpl.strip()[:200]

    return cfg


def render_starboard_header(
    custom_template: str,
    *,
    star_count: int,
    channel_mention: str,
    author_name: str = "",
    emoji: str = "⭐",
    lang: str = "en",
    show_channel_link: bool = True,
) -> str:
    """Render the starboard card header using a custom template or localized default."""
    tpl = (custom_template or "").strip()
    if tpl:
        rendered = tpl
        replacements = {
            "{count}": str(star_count),
            "{emoji}": str(emoji),
            "{channel}": channel_mention if show_channel_link else "",
            "{author}": author_name,
        }
        for token, value in replacements.items():
            rendered = rendered.replace(token, value)
        rendered = re.sub(r"\s{2,}", " ", rendered).strip()
        if rendered:
            return rendered[:200]

    if show_channel_link:
        return get_string(
            "starboard.card.header",
            lang,
            count=star_count,
            channel=channel_mention,
        )
    return get_string(
        "starboard.card.header_no_channel",
        lang,
        count=star_count,
    )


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


def is_channel_eligible(
    config: Dict[str, Any],
    channel_id: int,
    *,
    is_nsfw: bool = False,
    is_thread: bool = False,
) -> bool:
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
    if is_nsfw and not config.get("allow_nsfw", False):
        return False
    if is_thread and not config.get("allow_threads", True):
        return False
    return True


def count_valid_star_reactors(
    reactor_ids: List[int],
    author_id: int,
    bot_ids: Optional[set] = None,
    *,
    self_star: bool = False,
    ignored_role_ids: Optional[List[int]] = None,
    reactor_role_map: Optional[Dict[int, Set[int]]] = None,
    min_account_age_days: int = 0,
    reactor_account_ages_days: Optional[Dict[int, float]] = None,
) -> int:
    """Count unique valid non-bot reactors respecting self-star, ignored roles, and account age."""
    bots = bot_ids or set()
    ignored_roles = {int(r) for r in (ignored_role_ids or [])}
    role_map = reactor_role_map or {}
    age_map = reactor_account_ages_days or {}
    min_age = max(0, int(min_account_age_days or 0))

    valid = set()
    for uid in reactor_ids:
        uid_int = int(uid)
        if uid_int in bots:
            continue
        if not self_star and uid_int == int(author_id):
            continue
        if ignored_roles:
            user_roles = {int(r) for r in role_map.get(uid_int, set())}
            if user_roles & ignored_roles:
                continue
        if min_age > 0 and uid_int in age_map:
            if float(age_map[uid_int]) < float(min_age):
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
        accent_color: Optional[str] = None,
        custom_header_template: str = "",
        jump_button_label: str = "",
        show_author_avatar: bool = True,
        show_channel_link: bool = True,
        emoji: str = "⭐",
    ):
        super().__init__(timeout=None)
        header = render_starboard_header(
            custom_header_template,
            star_count=star_count,
            channel_mention=channel_mention,
            author_name=author_name,
            emoji=emoji,
            lang=lang,
            show_channel_link=show_channel_link,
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
            ui.TextDisplay(content=f"### {header}"),
            ui.Separator(visible=True),
        ]

        if show_author_avatar and author_avatar_url:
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

        self.add_item(
            ui.Container(
                *children,
                accent_colour=parse_hex_color(accent_color, default=DEFAULT_STARBOARD_CONFIG["card_accent_color"]),
            )
        )

        btn_label = (jump_button_label or "").strip()[:80] or get_string("starboard.card.jump_button", lang)
        jump_btn = ui.Button(
            label=btn_label,
            style=discord.ButtonStyle.link,
            url=jump_url,
        )
        self.add_item(ui.ActionRow(jump_btn))


# ---------------------------------------------------------------------------
# /dashboard Integration (Components V2)
# ---------------------------------------------------------------------------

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


class StarboardConfigModal(ui.Modal):
    """Modal for editing starboard threshold and reaction trigger emoji."""

    def __init__(self, dashboard_view: "StarboardDashboardView", cfg: Dict[str, Any], lang: str):
        super().__init__(title=get_string("starboard.dashboard.modal_title", lang)[:45])
        self.dashboard_view = dashboard_view
        self.lang = lang

        if hasattr(ui, "TextDisplay"):
            self.add_item(ui.TextDisplay(content=get_string("starboard.dashboard.modal_rules_help", lang)))
        self.threshold_input = ui.TextInput(
            label=get_string("starboard.dashboard.modal_threshold_label", lang)[:45],
            default=str(cfg["threshold"]),
            max_length=3,
            required=True,
        )
        self.emoji_input = ui.TextInput(
            label=get_string("starboard.dashboard.modal_emoji_label", lang)[:45],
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
        await interaction.response.edit_message(view=self.dashboard_view, allowed_mentions=discord.AllowedMentions.none())


class StarboardFiltersModal(ui.Modal):
    """Modal for editing starboard min account age filter."""

    def __init__(self, dashboard_view: "StarboardDashboardView", cfg: Dict[str, Any], lang: str):
        super().__init__(title=get_string("starboard.dashboard.modal_filters_title", lang)[:45])
        self.dashboard_view = dashboard_view
        self.lang = lang

        if hasattr(ui, "TextDisplay"):
            self.add_item(ui.TextDisplay(content=get_string("starboard.dashboard.modal_filters_help", lang)))
        self.min_age_input = ui.TextInput(
            label=get_string("starboard.dashboard.modal_min_age_label", lang)[:45],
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
                    get_string("starboard.errors.invalid_min_age_title", self.lang),
                    get_string("starboard.errors.invalid_min_age_desc", self.lang),
                ),
                ephemeral=True,
            )
            return

        cfg = await get_starboard_config(self.dashboard_view.server_settings, self.dashboard_view.guild.id)
        cfg["min_account_age_days"] = int(raw_age)
        await save_starboard_config(self.dashboard_view.server_settings, self.dashboard_view.guild.id, cfg)
        await self.dashboard_view.build()
        await interaction.response.edit_message(view=self.dashboard_view, allowed_mentions=discord.AllowedMentions.none())


class StarboardAppearanceModal(ui.Modal):
    """Modal for editing starboard jump button label."""

    def __init__(self, dashboard_view: "StarboardDashboardView", cfg: Dict[str, Any], lang: str):
        super().__init__(title=get_string("starboard.dashboard.modal_appearance_title", lang)[:45])
        self.dashboard_view = dashboard_view
        self.lang = lang

        if hasattr(ui, "TextDisplay"):
            self.add_item(ui.TextDisplay(content=get_string("starboard.dashboard.modal_appearance_help", lang)))
        self.jump_input = ui.TextInput(
            label=get_string("starboard.dashboard.modal_jump_label", lang)[:45],
            default=str(cfg["jump_button_label"]),
            max_length=80,
            required=False,
        )
        self.add_item(self.jump_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        cfg = await get_starboard_config(self.dashboard_view.server_settings, self.dashboard_view.guild.id)
        cfg["jump_button_label"] = (self.jump_input.value or "").strip()[:80]
        await save_starboard_config(self.dashboard_view.server_settings, self.dashboard_view.guild.id, cfg)
        await self.dashboard_view.build()
        await interaction.response.edit_message(view=self.dashboard_view, allowed_mentions=discord.AllowedMentions.none())


class StarboardCustomColorModal(ui.Modal):
    """Focused 1-field modal for setting a custom starboard card accent hex color."""

    def __init__(self, dashboard_view: "StarboardDashboardView", cfg: Dict[str, Any], lang: str):
        super().__init__(title=get_string("common.colors.custom_modal_title", lang)[:45])
        self.dashboard_view = dashboard_view
        self.lang = lang

        if hasattr(ui, "TextDisplay"):
            self.add_item(ui.TextDisplay(content=get_string("common.colors.custom_modal_help", lang)))
        self.color_input = ui.TextInput(
            label=get_string("common.colors.hex_label", lang)[:45],
            default=str(cfg["card_accent_color"]),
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
                    get_string("starboard.errors.invalid_color_title", self.lang),
                    get_string("starboard.errors.invalid_color_desc", self.lang),
                ),
                ephemeral=True,
            )
            return

        cfg = await get_starboard_config(self.dashboard_view.server_settings, self.dashboard_view.guild.id)
        cfg["card_accent_color"] = normalize_hex_color(raw_color)
        await save_starboard_config(self.dashboard_view.server_settings, self.dashboard_view.guild.id, cfg)
        await self.dashboard_view.build()
        await interaction.response.edit_message(view=self.dashboard_view, allowed_mentions=discord.AllowedMentions.none())


class StarboardHeaderTemplateModal(ui.Modal):
    """Modal for editing starboard custom header template."""

    def __init__(self, dashboard_view: "StarboardDashboardView", cfg: Dict[str, Any], lang: str):
        super().__init__(title=get_string("starboard.dashboard.modal_header_title", lang)[:45])
        self.dashboard_view = dashboard_view
        self.lang = lang

        if hasattr(ui, "TextDisplay"):
            self.add_item(ui.TextDisplay(content=get_string("starboard.dashboard.modal_header_help", lang)))
        self.header_input = ui.TextInput(
            label=get_string("starboard.dashboard.modal_header_label", lang)[:45],
            default=str(cfg["custom_header_template"]),
            placeholder="{emoji} {count} | {channel}",
            max_length=200,
            required=False,
        )
        self.add_item(self.header_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        cfg = await get_starboard_config(self.dashboard_view.server_settings, self.dashboard_view.guild.id)
        cfg["custom_header_template"] = (self.header_input.value or "").strip()[:200]
        await save_starboard_config(self.dashboard_view.server_settings, self.dashboard_view.guild.id, cfg)
        await self.dashboard_view.build()
        await interaction.response.edit_message(view=self.dashboard_view, allowed_mentions=discord.AllowedMentions.none())


class StarboardDashboardView(ui.LayoutView):
    """Interactive tabbed Components V2 configuration view for Starboard."""

    _TABS = (
        ("general", "starboard.dashboard.tab_general"),
        ("filters", "starboard.dashboard.tab_filters"),
        ("appearance", "starboard.dashboard.tab_appearance"),
    )

    def __init__(
        self,
        bot,
        server_settings,
        guild: discord.Guild,
        user: discord.abc.User,
        tab: str = "general",
        from_dashboard: bool = False,
        lang: Optional[str] = None,
    ):
        super().__init__(timeout=None)
        self.bot = bot
        self.server_settings = server_settings
        self.guild = guild
        self.user = user
        self.active_tab = tab if tab in ("general", "filters", "appearance") else "general"
        self.from_dashboard = from_dashboard
        self._lang = lang if lang in SUPPORTED_LANGUAGES else None

    async def _resolve_lang(
        self,
        interaction: Optional[discord.Interaction] = None,
        explicit_lang: Optional[str] = None,
    ) -> str:
        if explicit_lang in SUPPORTED_LANGUAGES:
            self._lang = explicit_lang
            return explicit_lang
        if interaction is not None:
            resolved = await resolve_locale(interaction)
            if resolved in SUPPORTED_LANGUAGES:
                self._lang = resolved
                return resolved
        if self._lang in SUPPORTED_LANGUAGES:
            return self._lang
        member = self.guild.get_member(self.user.id) if self.guild and hasattr(self.guild, "get_member") else None
        resolved = await resolve_locale(member or self.user)
        if resolved in SUPPORTED_LANGUAGES:
            self._lang = resolved
            return resolved
        return DISCORD_LOCALE_MAP.get(getattr(self.guild, "preferred_locale", None), "en")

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
        self._lang = lang
        return True

    def _on_off_button(self, enabled: bool, lang: str, callback) -> ui.Button:
        btn = ui.Button(
            label=get_string(
                "starboard.dashboard.on_short" if enabled else "starboard.dashboard.off_short",
                lang,
            )[:80],
            style=discord.ButtonStyle.success if enabled else discord.ButtonStyle.secondary,
        )
        btn.callback = callback
        return btn

    def _edit_button(self, lang: str, callback) -> ui.Button:
        btn = ui.Button(
            label=get_string("starboard.dashboard.btn_edit", lang)[:80],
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
                label=get_string("starboard.dashboard.btn_back", lang)[:80],
                style=discord.ButtonStyle.secondary,
            )

            async def back_cb(interaction: discord.Interaction):
                from dashboard import updateDashboard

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

            back_btn.callback = back_cb
            buttons.append(back_btn)

        return ui.ActionRow(*buttons)

    async def build(self, lang: Optional[str] = None) -> None:
        self.clear_items()
        settings = await self.server_settings.get_settings(self.guild.id)
        lang = await self._resolve_lang(explicit_lang=lang)
        cfg = normalize_starboard_config(settings.get("starboard"))
        enabled = cfg["enabled"]

        async def _toggle_master(interaction: discord.Interaction):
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
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        master_btn = self._on_off_button(enabled, lang, _toggle_master)
        channel_text = (
            f"<#{cfg['channel_id']}>"
            if cfg["channel_id"]
            else get_string("starboard.dashboard.not_set", lang)
        )
        status_label = get_string(
            "starboard.dashboard.enabled" if enabled else "starboard.dashboard.disabled",
            lang,
        )
        subtitle = get_string(
            "starboard.dashboard.subtitle",
            lang,
            status=status_label,
            channel=channel_text,
            threshold=cfg["threshold"],
        )

        header_section = ui.Section(
            ui.TextDisplay(content=f"# <a:star:1586144464941096960> {get_string('starboard.dashboard.title', lang)}\n{subtitle}"),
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
        elif self.active_tab == "filters":
            self._build_tab_filters(items, cfg, lang)
            page_num = 2
        else:
            self._build_tab_appearance(items, cfg, lang)
            page_num = 3

        footer = get_string("starboard.dashboard.footer", lang, page=page_num, total=len(self._TABS))
        if not enabled:
            accent = discord.Colour.red()
        elif cfg["channel_id"]:
            accent = discord.Colour.green()
        else:
            accent = discord.Colour.gold()

        _render_dashboard_panel(self, items, accent_colour=accent, footer=footer)

    def _build_tab_general(self, items: List[Any], cfg: Dict[str, Any], lang: str) -> None:
        # 1. Starboard channel selector
        items.append(
            ui.TextDisplay(content=f"**{get_string('starboard.dashboard.channel_label', lang)}**")
        )
        ch_select = ui.ChannelSelect(
            placeholder=get_string("starboard.dashboard.channel_placeholder", lang)[:100],
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            min_values=0,
            max_values=1,
        )
        if cfg["channel_id"]:
            ch_select.default_values = [discord.Object(id=int(cfg["channel_id"]))]

        async def _ch_cb(interaction: discord.Interaction):
            cur = await get_starboard_config(self.server_settings, self.guild.id)
            cur["channel_id"] = int(ch_select.values[0].id) if ch_select.values else None
            await save_starboard_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        ch_select.callback = _ch_cb
        items.append(ui.ActionRow(ch_select))

        # 2. Threshold & Emoji
        async def _edit_rules_cb(interaction: discord.Interaction):
            cur = await get_starboard_config(self.server_settings, self.guild.id)
            await interaction.response.send_modal(StarboardConfigModal(self, cur, lang))

        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('starboard.dashboard.rules_label', lang)}**\n"
                        f"-# {get_string('starboard.dashboard.rules_desc', lang, emoji=cfg['emoji'], threshold=cfg['threshold'])}"
                    )
                ),
                accessory=self._edit_button(lang, _edit_rules_cb),
            )
        )

        # 3. Self-Star
        async def _self_star_cb(interaction: discord.Interaction):
            cur = await get_starboard_config(self.server_settings, self.guild.id)
            cur["self_star"] = not cur["self_star"]
            await save_starboard_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('starboard.dashboard.self_star_label', lang)}**\n"
                        f"-# {get_string('starboard.dashboard.self_star_desc', lang)}"
                    )
                ),
                accessory=self._on_off_button(cfg["self_star"], lang, _self_star_cb),
            )
        )

        # 4. Remove Below Threshold
        async def _remove_cb(interaction: discord.Interaction):
            cur = await get_starboard_config(self.server_settings, self.guild.id)
            cur["remove_below_threshold"] = not cur["remove_below_threshold"]
            await save_starboard_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('starboard.dashboard.remove_below_label', lang)}**\n"
                        f"-# {get_string('starboard.dashboard.remove_below_desc', lang)}"
                    )
                ),
                accessory=self._on_off_button(cfg["remove_below_threshold"], lang, _remove_cb),
            )
        )

    def _build_tab_filters(self, items: List[Any], cfg: Dict[str, Any], lang: str) -> None:
        # 1. Allow Bots
        async def _bots_cb(interaction: discord.Interaction):
            cur = await get_starboard_config(self.server_settings, self.guild.id)
            cur["allow_bots"] = not cur["allow_bots"]
            await save_starboard_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('starboard.dashboard.allow_bots_label', lang)}**\n"
                        f"-# {get_string('starboard.dashboard.allow_bots_desc', lang)}"
                    )
                ),
                accessory=self._on_off_button(cfg["allow_bots"], lang, _bots_cb),
            )
        )

        # 2. Allow NSFW
        async def _nsfw_cb(interaction: discord.Interaction):
            cur = await get_starboard_config(self.server_settings, self.guild.id)
            cur["allow_nsfw"] = not cur["allow_nsfw"]
            await save_starboard_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('starboard.dashboard.allow_nsfw_label', lang)}**\n"
                        f"-# {get_string('starboard.dashboard.allow_nsfw_desc', lang)}"
                    )
                ),
                accessory=self._on_off_button(cfg["allow_nsfw"], lang, _nsfw_cb),
            )
        )

        # 3. Allow Threads
        async def _threads_cb(interaction: discord.Interaction):
            cur = await get_starboard_config(self.server_settings, self.guild.id)
            cur["allow_threads"] = not cur["allow_threads"]
            await save_starboard_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('starboard.dashboard.allow_threads_label', lang)}**\n"
                        f"-# {get_string('starboard.dashboard.allow_threads_desc', lang)}"
                    )
                ),
                accessory=self._on_off_button(cfg["allow_threads"], lang, _threads_cb),
            )
        )

        # 4. Min Account Age
        async def _age_cb(interaction: discord.Interaction):
            cur = await get_starboard_config(self.server_settings, self.guild.id)
            await interaction.response.send_modal(StarboardFiltersModal(self, cur, lang))

        min_age_val = (
            get_string("starboard.dashboard.days_value", lang, days=cfg["min_account_age_days"])
            if cfg["min_account_age_days"] > 0
            else get_string("starboard.dashboard.off_value", lang)
        )
        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('starboard.dashboard.min_age_label', lang)}**\n"
                        f"-# {get_string('starboard.dashboard.min_age_desc', lang, value=min_age_val)}"
                    )
                ),
                accessory=self._edit_button(lang, _age_cb),
            )
        )

        # 5. Ignored Channels
        items.append(
            ui.TextDisplay(content=f"**{get_string('starboard.dashboard.ignored_channels_label', lang)}**")
        )
        ign_ch_select = ui.ChannelSelect(
            placeholder=get_string("starboard.dashboard.ignored_channels_placeholder", lang)[:100],
            channel_types=[discord.ChannelType.text, discord.ChannelType.news, discord.ChannelType.forum],
            min_values=0,
            max_values=10,
        )
        if cfg["ignored_channel_ids"]:
            ign_ch_select.default_values = [discord.Object(id=int(cid)) for cid in cfg["ignored_channel_ids"][:10]]

        async def _ign_ch_cb(interaction: discord.Interaction):
            cur = await get_starboard_config(self.server_settings, self.guild.id)
            cur["ignored_channel_ids"] = [int(ch.id) for ch in ign_ch_select.values]
            await save_starboard_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        ign_ch_select.callback = _ign_ch_cb
        items.append(ui.ActionRow(ign_ch_select))

        # 6. Ignored Roles
        items.append(
            ui.TextDisplay(content=f"**{get_string('starboard.dashboard.ignored_roles_label', lang)}**")
        )
        ign_role_select = ui.RoleSelect(
            placeholder=get_string("starboard.dashboard.ignored_roles_placeholder", lang)[:100],
            min_values=0,
            max_values=10,
        )
        if cfg["ignored_role_ids"]:
            ign_role_select.default_values = [discord.Object(id=int(rid)) for rid in cfg["ignored_role_ids"][:10]]

        async def _ign_role_cb(interaction: discord.Interaction):
            cur = await get_starboard_config(self.server_settings, self.guild.id)
            cur["ignored_role_ids"] = [int(r.id) for r in ign_role_select.values if int(r.id) != self.guild.id]
            await save_starboard_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        ign_role_select.callback = _ign_role_cb
        items.append(ui.ActionRow(ign_role_select))

    def _build_tab_appearance(self, items: List[Any], cfg: Dict[str, Any], lang: str) -> None:
        # 1. Show Author Avatar
        async def _avatar_cb(interaction: discord.Interaction):
            cur = await get_starboard_config(self.server_settings, self.guild.id)
            cur["show_author_avatar"] = not cur["show_author_avatar"]
            await save_starboard_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('starboard.dashboard.show_avatar_label', lang)}**\n"
                        f"-# {get_string('starboard.dashboard.show_avatar_desc', lang)}"
                    )
                ),
                accessory=self._on_off_button(cfg["show_author_avatar"], lang, _avatar_cb),
            )
        )

        # 2. Show Channel Link
        async def _ch_link_cb(interaction: discord.Interaction):
            cur = await get_starboard_config(self.server_settings, self.guild.id)
            cur["show_channel_link"] = not cur["show_channel_link"]
            await save_starboard_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('starboard.dashboard.show_channel_label', lang)}**\n"
                        f"-# {get_string('starboard.dashboard.show_channel_desc', lang)}"
                    )
                ),
                accessory=self._on_off_button(cfg["show_channel_link"], lang, _ch_link_cb),
            )
        )

        # 3. Card Accent Color Preset Picker (+ Custom Hex)
        cur_color = str(cfg.get("card_accent_color") or DEFAULT_STARBOARD_CONFIG["card_accent_color"]).upper()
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
            cur = await get_starboard_config(self.server_settings, self.guild.id)
            if selected == "custom":
                await interaction.response.send_modal(StarboardCustomColorModal(self, cur, lang))
                return
            cur["card_accent_color"] = normalize_hex_color(selected)
            await save_starboard_config(self.server_settings, self.guild.id, cur)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        color_select.callback = _on_color_select
        items.append(ui.ActionRow(color_select))

        # 4. Jump Button Label
        async def _style_cb(interaction: discord.Interaction):
            cur = await get_starboard_config(self.server_settings, self.guild.id)
            await interaction.response.send_modal(StarboardAppearanceModal(self, cur, lang))

        jump_display = cfg["jump_button_label"] or get_string("starboard.dashboard.default_value", lang)
        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('starboard.dashboard.style_label', lang)}**\n"
                        f"-# {get_string('starboard.dashboard.style_desc', lang, color=cfg['card_accent_color'], jump=jump_display)}"
                    )
                ),
                accessory=self._edit_button(lang, _style_cb),
            )
        )

        # 4. Custom Header Template
        async def _header_cb(interaction: discord.Interaction):
            cur = await get_starboard_config(self.server_settings, self.guild.id)
            await interaction.response.send_modal(StarboardHeaderTemplateModal(self, cur, lang))

        header_display = cfg["custom_header_template"] or get_string("starboard.dashboard.default_value", lang)
        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('starboard.dashboard.header_tpl_label', lang)}**\n"
                        f"-# {get_string('starboard.dashboard.header_tpl_desc', lang, template=header_display)}"
                    )
                ),
                accessory=self._edit_button(lang, _header_cb),
            )
        )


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
        view = StarboardDashboardView(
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
    register_setting(
        key="starboard.allow_bots",
        description="Allow bot messages to appear on the starboard.",
        value_type="bool",
        default=False,
        getter=_make_getter("allow_bots"),
        setter=_make_setter("allow_bots"),
        category="starboard",
        source="starboard",
    )
    register_setting(
        key="starboard.allow_nsfw",
        description="Allow messages from NSFW channels to appear on the starboard.",
        value_type="bool",
        default=False,
        getter=_make_getter("allow_nsfw"),
        setter=_make_setter("allow_nsfw"),
        category="starboard",
        source="starboard",
    )
    register_setting(
        key="starboard.allow_threads",
        description="Allow messages from threads to appear on the starboard.",
        value_type="bool",
        default=True,
        getter=_make_getter("allow_threads"),
        setter=_make_setter("allow_threads"),
        category="starboard",
        source="starboard",
    )
    register_setting(
        key="starboard.ignored_role_ids",
        description="List of role IDs whose reactions do not count toward the starboard.",
        value_type="role_id_list",
        default=[],
        getter=_make_getter("ignored_role_ids"),
        setter=_make_setter("ignored_role_ids"),
        category="starboard",
        source="starboard",
    )
    register_setting(
        key="starboard.remove_below_threshold",
        description="Delete the starboard post if stars drop below the threshold.",
        value_type="bool",
        default=True,
        getter=_make_getter("remove_below_threshold"),
        setter=_make_setter("remove_below_threshold"),
        category="starboard",
        source="starboard",
    )
    register_setting(
        key="starboard.min_account_age_days",
        description="Minimum Discord account age in days for a reactor's star to count (0-3650).",
        value_type="int",
        default=0,
        min_value=0,
        max_value=3650,
        getter=_make_getter("min_account_age_days"),
        setter=_make_setter("min_account_age_days"),
        category="starboard",
        source="starboard",
    )
    register_setting(
        key="starboard.show_author_avatar",
        description="Display the message author's avatar thumbnail on starboard cards.",
        value_type="bool",
        default=True,
        getter=_make_getter("show_author_avatar"),
        setter=_make_setter("show_author_avatar"),
        category="starboard",
        source="starboard",
    )
    register_setting(
        key="starboard.show_channel_link",
        description="Include the source channel mention in the starboard card header.",
        value_type="bool",
        default=True,
        getter=_make_getter("show_channel_link"),
        setter=_make_setter("show_channel_link"),
        category="starboard",
        source="starboard",
    )
    register_setting(
        key="starboard.card_accent_color",
        description="Hex accent color (#RRGGBB) for starboard V2 cards.",
        value_type="str",
        default="#F1C40F",
        getter=_make_getter("card_accent_color"),
        setter=_make_setter("card_accent_color"),
        category="starboard",
        source="starboard",
    )
    register_setting(
        key="starboard.jump_button_label",
        description="Custom label for the Jump to Message link button (empty for localized default).",
        value_type="str",
        default="",
        getter=_make_getter("jump_button_label"),
        setter=_make_setter("jump_button_label"),
        category="starboard",
        source="starboard",
    )
    register_setting(
        key="starboard.custom_header_template",
        description="Custom header template supporting {count}, {emoji}, {channel}, {author}.",
        value_type="str",
        default="",
        getter=_make_getter("custom_header_template"),
        setter=_make_setter("custom_header_template"),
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
        if not reaction_matches_emoji(payload.emoji, cfg["emoji"]):
            return

        src_channel = guild.get_channel(payload.channel_id)
        if src_channel is None and hasattr(guild, "get_thread"):
            src_channel = guild.get_thread(payload.channel_id)
        if src_channel is None:
            return

        is_thread = isinstance(src_channel, discord.Thread)
        parent = getattr(src_channel, "parent", None) if is_thread else None
        is_nsfw_fn = getattr(src_channel, "is_nsfw", None)
        is_nsfw = bool(is_nsfw_fn()) if callable(is_nsfw_fn) else bool(getattr(src_channel, "nsfw", False))
        if parent is not None:
            parent_nsfw_fn = getattr(parent, "is_nsfw", None)
            if (callable(parent_nsfw_fn) and parent_nsfw_fn()) or getattr(parent, "nsfw", False):
                is_nsfw = True

        if not is_channel_eligible(cfg, payload.channel_id, is_nsfw=is_nsfw, is_thread=is_thread):
            return

        sb_channel = guild.get_channel(cfg["channel_id"])
        if sb_channel is None:
            return

        try:
            message = await src_channel.fetch_message(payload.message_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return

        if message.author.bot and not cfg["allow_bots"]:
            return

        reactor_ids: List[int] = []
        bot_ids: set = set()
        reactor_role_map: Dict[int, Set[int]] = {}
        reactor_account_ages_days: Dict[int, float] = {}
        now_utc = datetime.now(timezone.utc)

        for reaction in message.reactions:
            if reaction_matches_emoji(reaction.emoji, cfg["emoji"]):
                async for user in reaction.users():
                    uid = int(user.id)
                    reactor_ids.append(uid)
                    if getattr(user, "bot", False):
                        bot_ids.add(uid)
                    member = user if hasattr(user, "roles") else guild.get_member(uid)
                    if member is not None and hasattr(member, "roles"):
                        reactor_role_map[uid] = {int(r.id) for r in getattr(member, "roles", [])}
                    created_at = getattr(user, "created_at", None)
                    if created_at is not None:
                        if created_at.tzinfo is None:
                            created_at = created_at.replace(tzinfo=timezone.utc)
                        reactor_account_ages_days[uid] = max(0.0, (now_utc - created_at).total_seconds() / 86400.0)
                break

        star_count = count_valid_star_reactors(
            reactor_ids,
            message.author.id,
            bot_ids=bot_ids,
            self_star=cfg["self_star"],
            ignored_role_ids=cfg["ignored_role_ids"],
            reactor_role_map=reactor_role_map,
            min_account_age_days=cfg["min_account_age_days"],
            reactor_account_ages_days=reactor_account_ages_days,
        )

        existing = await self.store.get_entry(guild.id, message.id)
        settings = await self.bot.server_settings.get_settings(guild.id)
        raw_lang = settings.get("language") if isinstance(settings, dict) else None
        if raw_lang in SUPPORTED_LANGUAGES:
            lang = raw_lang
        else:
            lang = DISCORD_LOCALE_MAP.get(getattr(guild, "preferred_locale", None), "en")

        if star_count < cfg["threshold"]:
            if existing and cfg["remove_below_threshold"]:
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
            accent_color=cfg["card_accent_color"],
            custom_header_template=cfg["custom_header_template"],
            jump_button_label=cfg["jump_button_label"],
            show_author_avatar=cfg["show_author_avatar"],
            show_channel_link=cfg["show_channel_link"],
            emoji=cfg["emoji"],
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
        lang = await resolve_locale(interaction)
        await interaction.response.defer(ephemeral=True)
        view = StarboardDashboardView(
            self.bot,
            self.bot.server_settings,
            interaction.guild,
            interaction.user,
            lang=lang,
        )
        await view.build(lang=lang)
        await interaction.followup.send(view=view, ephemeral=True)

    @starboard_group.command(name="top", description="View the top starred messages in this server")
    async def starboard_top(self, interaction: discord.Interaction) -> None:
        lang = await resolve_locale(interaction)
        cfg = await get_starboard_config(self.bot.server_settings, interaction.guild.id)
        top_title = f"<a:star:1586144464941096960> {get_string('starboard.top.title', lang)}"
        entries = await self.store.get_top_entries(interaction.guild.id, limit=10)
        if not entries:
            await interaction.response.send_message(
                view=template.message(
                    title=top_title,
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
                title=top_title,
                message="\n".join(lines),
            ),
            ephemeral=True,
        )


register_dashboard_button(StarboardDashButton)
register_starboard_settings()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(StarboardCog(bot))
