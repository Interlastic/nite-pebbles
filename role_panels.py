"""
Nite-Pebbles Role Panels & Auto-Role.

Provides:
- Join Auto-Role (on_member_join) respecting ignore_bots, hierarchy, and verification.enabled.
- /rolepanel admin group (create, add-role, remove-role, post, list, delete) with persistent
  Components V2 button role panels surviving bot restarts via deterministic custom_id.
- /dashboard integration (RolesDashboardView + RolesDashButton).
- /ask settings_registry integration for autorole.enabled, autorole.role_ids, autorole.ignore_bots.
- Optional moderation_logs emission on config/panel changes.
"""

from __future__ import annotations

import asyncio
import copy
import html
import io
import os
import re
import uuid
from typing import Any, Dict, List, Optional, Set, Tuple

import discord
from discord import app_commands, ui
from discord.ext import commands

from locales import get_string, resolve_locale
try:
    from locales import DISCORD_LOCALE_MAP, SUPPORTED_LANGUAGES
except ImportError:
    DISCORD_LOCALE_MAP = {}
    SUPPORTED_LANGUAGES = ("en", "de", "pl", "it")


def _resolve_guild_lang(guild: Optional[discord.Guild], settings: Any) -> str:
    """Resolve effective locale for guild-wide role panels when no single user interaction applies."""
    raw = settings.get("language") if isinstance(settings, dict) else None
    if raw in SUPPORTED_LANGUAGES:
        return raw
    preferred = getattr(guild, "preferred_locale", None) if guild is not None else None
    return DISCORD_LOCALE_MAP.get(preferred, "en")
from pebble_utils import register_dashboard_button
from ui_templates import template

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

ROLE_PANEL_CUSTOM_ID_PREFIX = "nite_rolepanel:"
MAX_PANELS_PER_GUILD = 25
MAX_ROLES_PER_PANEL = 25
MAX_AUTOROLES = 10
VALID_PANEL_MODES = ("multi", "single", "unique")
HEX_COLOR_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")

ACCENT_COLOR_PRESETS: List[Tuple[str, str]] = [
    ("Blurple", "#5865F2"),
    ("Gold", "#F1C40F"),
    ("Emerald", "#2ECC71"),
    ("Coral Red", "#E74C3C"),
    ("Royal Purple", "#9B59B6"),
    ("Sky Blue", "#3498DB"),
    ("Rose Pink", "#E91E63"),
    ("Sunset Orange", "#E67E22"),
    ("Slate Gray", "#95A5A6"),
]

DEFAULT_AUTOROLE_CONFIG: Dict[str, Any] = {
    "enabled": False,
    "role_ids": [],
    "ignore_bots": True,
    "delay_seconds": 0,
    "require_verified": True,
    "dm_on_grant": False,
    "dm_message": "",
}

STYLE_MAP = {
    "primary": discord.ButtonStyle.primary,
    "secondary": discord.ButtonStyle.secondary,
    "success": discord.ButtonStyle.success,
    "danger": discord.ButtonStyle.danger,
}


# ---------------------------------------------------------------------------
# Pure Helpers (Unit-Testable)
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


def normalize_autorole_config(raw: Any) -> Dict[str, Any]:
    """Merge raw autorole config with safe defaults and clamping."""
    cfg = copy.deepcopy(DEFAULT_AUTOROLE_CONFIG)
    if not isinstance(raw, dict):
        return cfg

    cfg["enabled"] = bool(raw.get("enabled", cfg["enabled"]))
    cfg["ignore_bots"] = bool(raw.get("ignore_bots", cfg["ignore_bots"]))
    cfg["require_verified"] = bool(raw.get("require_verified", cfg["require_verified"]))
    cfg["dm_on_grant"] = bool(raw.get("dm_on_grant", cfg["dm_on_grant"]))

    try:
        cfg["delay_seconds"] = max(0, min(3600, int(raw.get("delay_seconds", cfg["delay_seconds"]))))
    except (TypeError, ValueError):
        cfg["delay_seconds"] = 0

    dm_msg = raw.get("dm_message")
    if isinstance(dm_msg, str):
        cfg["dm_message"] = dm_msg.strip()[:500]

    raw_ids = raw.get("role_ids")
    if isinstance(raw_ids, list):
        cleaned: List[str] = []
        for item in raw_ids:
            text = str(item).strip()
            if text.isdigit() and text not in cleaned:
                cleaned.append(text)
            if len(cleaned) >= MAX_AUTOROLES:
                break
        cfg["role_ids"] = cleaned

    return cfg


def normalize_panel_config(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Ensure a role panel dict has all modern fields with safe defaults."""
    panel = dict(raw) if isinstance(raw, dict) else {}
    mode = str(panel.get("mode") or "multi").lower().strip()
    panel["mode"] = mode if mode in VALID_PANEL_MODES else "multi"
    panel["accent_color"] = normalize_hex_color(panel.get("accent_color"), default="#5865F2")

    req = panel.get("required_role_id")
    panel["required_role_id"] = int(req) if req is not None and str(req).isdigit() else None

    blk = panel.get("blocked_role_id")
    panel["blocked_role_id"] = int(blk) if blk is not None and str(blk).isdigit() else None

    panel["ephemeral_feedback"] = bool(panel.get("ephemeral_feedback", True))
    panel["footer_text"] = str(panel.get("footer_text") or "").strip()[:200]
    panel["color_panel"] = bool(panel.get("color_panel", False))
    return panel


def evaluate_role_panel_click(
    panel: Dict[str, Any],
    member_role_ids: Set[int],
    clicked_role_id: int,
) -> Tuple[bool, Optional[str], List[int], List[int]]:
    """Evaluate a role panel button click against mode and role gates.

    Returns `(allowed, error_locale_key, role_ids_to_add, role_ids_to_remove)`.
    """
    norm = normalize_panel_config(panel)
    current = {int(r) for r in member_role_ids}
    target = int(clicked_role_id)

    blocked = norm["blocked_role_id"]
    if blocked is not None and blocked in current:
        return False, "role_panels.errors.blocked_role", [], []

    required = norm["required_role_id"]
    if required is not None and required not in current:
        return False, "role_panels.errors.required_role", [], []

    panel_role_ids = {int(r["role_id"]) for r in (norm.get("roles") or []) if "role_id" in r}
    mode = norm["mode"]

    if target in current:
        if mode == "unique":
            return False, "role_panels.errors.unique_locked", [], []
        return True, None, [], [target]

    if mode in ("single", "unique"):
        siblings_to_remove = sorted(rid for rid in panel_role_ids if rid != target and rid in current)
        return True, None, [target], siblings_to_remove

    return True, None, [target], []


def make_role_panel_custom_id(panel_id: str, role_id: int) -> str:
    """Build a deterministic custom_id for a persistent role panel button."""
    return f"{ROLE_PANEL_CUSTOM_ID_PREFIX}{panel_id}:{int(role_id)}"


def parse_role_panel_custom_id(custom_id: str) -> Optional[Tuple[str, int]]:
    """
    Parse a deterministic role panel custom_id ('nite_rolepanel:<panel_id>:<role_id>').
    Returns (panel_id, role_id) or None if malformed.
    """
    if not isinstance(custom_id, str) or not custom_id.startswith(ROLE_PANEL_CUSTOM_ID_PREFIX):
        return None
    rest = custom_id[len(ROLE_PANEL_CUSTOM_ID_PREFIX) :]
    parts = rest.split(":")
    if len(parts) != 2:
        return None
    panel_id, role_id_str = parts[0].strip(), parts[1].strip()
    if not panel_id or not role_id_str.isdigit():
        return None
    return panel_id, int(role_id_str)


def validate_assignable_role(
    role: Any,
    bot_member: Any,
    invoker: Any = None,
) -> Tuple[bool, Optional[str]]:
    """
    Validate that a role is safe and assignable by the bot (and optionally by an invoker).
    Returns (is_valid, error_locale_key).
    """
    if role is None:
        return False, "role_panels.errors.role_not_found"

    is_default = getattr(role, "is_default", None)
    if callable(is_default) and is_default():
        return False, "role_panels.errors.everyone_role"

    guild = getattr(role, "guild", None)
    if guild is not None and getattr(role, "id", None) == getattr(guild, "id", None):
        return False, "role_panels.errors.everyone_role"

    if getattr(role, "managed", False):
        return False, "role_panels.errors.managed_role"

    if bot_member is None:
        return False, "role_panels.errors.bot_hierarchy"

    bot_top = getattr(bot_member, "top_role", None)
    if bot_top is not None and role >= bot_top:
        return False, "role_panels.errors.bot_hierarchy"

    if invoker is not None:
        owner_id = getattr(guild, "owner_id", None) if guild is not None else None
        if owner_id is None or getattr(invoker, "id", None) != owner_id:
            invoker_top = getattr(invoker, "top_role", None)
            if invoker_top is not None and role >= invoker_top:
                return False, "role_panels.errors.user_hierarchy"

    return True, None


def is_verification_enabled(settings: Dict[str, Any]) -> bool:
    """Return True if the guild has verification enabled (to avoid auto-role clashes)."""
    if not isinstance(settings, dict):
        return False
    if settings.get("verification_enabled"):
        return True
    ver_cfg = settings.get("verification")
    if isinstance(ver_cfg, dict) and ver_cfg.get("enabled"):
        return True
    return False


def normalize_autorole_ids(raw: Any) -> List[str]:
    """Validate and normalize a list of Discord role ID strings for settings_registry."""
    if not isinstance(raw, list):
        raise ValueError("autorole.role_ids must be a list of role ID strings.")
    if len(raw) > MAX_AUTOROLES:
        raise ValueError(f"At most {MAX_AUTOROLES} auto-roles can be configured.")
    cleaned: List[str] = []
    seen = set()
    for item in raw:
        text = str(item).strip()
        if text.startswith("<@&") and text.endswith(">"):
            text = text[3:-1].strip()
        if not text.isdigit():
            raise ValueError(f"Invalid role ID: {item!r}")
        if text not in seen:
            seen.add(text)
            cleaned.append(text)
    return cleaned


# ---------------------------------------------------------------------------
# Optional Moderation Logs Helper
# ---------------------------------------------------------------------------

async def _emit_mod_log(
    bot: commands.Bot,
    guild_id: int,
    event_type: str,
    content_text: str,
    action_by: Optional[discord.abc.User] = None,
) -> None:
    try:
        from moderation_logs.handlers.base import send_log_message
    except ImportError:
        return
    await send_log_message(
        bot=bot,
        guild_id=guild_id,
        event_type=event_type,
        content_text=content_text,
        action_by=action_by,
    )


# ---------------------------------------------------------------------------
# High-Quality Transparent HTML Color Swatch Panel Renderer
# ---------------------------------------------------------------------------

def render_color_panel_html(panel_title: str, role_rows: List[Dict[str, str]]) -> str:
    """Render a minimal transparent HTML/CSS color swatch board (Option 3B: Bare Swatch & Text with soft color glow)."""
    count = len(role_rows)
    if count <= 4:
        cols = 1
        board_width = 280
        swatch_size = 20
        swatch_radius = 6
        name_size = 15
        row_gap = 12
    elif count <= 12:
        cols = 2
        board_width = 640
        swatch_size = 24
        swatch_radius = 7
        name_size = 16
        row_gap = 16
    else:
        cols = 3
        board_width = 840
        swatch_size = 22
        swatch_radius = 6
        name_size = 15
        row_gap = 14

    def _hex_to_rgb(hex_val: str) -> str:
        h = hex_val.lstrip("#")
        if len(h) != 6:
            return "153, 170, 181"
        try:
            return f"{int(h[0:2], 16)}, {int(h[2:4], 16)}, {int(h[4:6], 16)}"
        except ValueError:
            return "153, 170, 181"

    items_html: List[str] = []
    for row in role_rows:
        raw_name = str(row.get("name") or "Role").strip()[:64]
        raw_desc = str(row.get("description") or "").strip()[:140]
        raw_hex = str(row.get("hex") or "").strip().upper()
        is_default = (not raw_hex) or (raw_hex in ("#000000", "000000")) or bool(row.get("is_default"))

        if is_default or not HEX_COLOR_RE.match(raw_hex):
            swatch_hex = "#99AAB5"
            default_sub = "Default"
        else:
            swatch_hex = normalize_hex_color(raw_hex, default="#99AAB5")
            default_sub = ""

        rgb = _hex_to_rgb(swatch_hex)
        safe_name = html.escape(raw_name)
        sub_text = raw_desc or default_sub
        desc_block = (
            f'<div class="role-desc">{html.escape(sub_text)}</div>'
            if sub_text
            else ""
        )

        items_html.append(
            f"""
            <div class="swatch-item" style="--accent: {swatch_hex}; --accent-rgb: {rgb};">
                <div class="swatch-dot"></div>
                <div class="role-meta">
                    <span class="role-name">{safe_name}</span>
                    {desc_block}
                </div>
            </div>
            """
        )

    safe_title = html.escape(str(panel_title or "").strip()[:80])
    title_block = (
        f'<div class="board-title">{safe_title}</div>'
        if safe_title
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<style>
  * {{
    box-sizing: border-box;
  }}
  html, body {{
    background: transparent;
    margin: 0;
    padding: 0;
    font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    -webkit-font-smoothing: antialiased;
  }}
  .swatch-board {{
    width: {board_width}px;
    padding: 22px 24px 26px 24px;
    background: transparent;
  }}
  .board-title {{
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.09em;
    text-transform: uppercase;
    color: rgba(242, 243, 245, 0.82);
    margin: 0 0 14px 2px;
    text-shadow:
      0 1px 2px rgba(0, 0, 0, 0.80),
      0 0 8px rgba(0, 0, 0, 0.55);
  }}
  .swatch-grid {{
    display: grid;
    grid-template-columns: repeat({cols}, minmax(0, 1fr));
    column-gap: 24px;
    row-gap: {row_gap}px;
  }}
  .swatch-item {{
    display: flex;
    align-items: center;
    gap: 12px;
    background: transparent;
    border: none;
    padding: 2px 0;
  }}
  .swatch-dot {{
    flex-shrink: 0;
    width: {swatch_size}px;
    height: {swatch_size}px;
    border-radius: {swatch_radius}px;
    background: var(--accent);
    box-shadow:
      0 4px 14px rgba(var(--accent-rgb), 0.45),
      0 2px 5px rgba(0, 0, 0, 0.35);
  }}
  .role-meta {{
    min-width: 0;
    flex: 1;
    display: flex;
    flex-direction: column;
    gap: 2px;
  }}
  .role-name {{
    font-size: {name_size}px;
    font-weight: 700;
    line-height: 1.2;
    color: #F2F3F5;
    text-shadow:
      0 1px 2px rgba(0, 0, 0, 0.85),
      0 0 6px rgba(0, 0, 0, 0.72),
      0 0 14px rgba(0, 0, 0, 0.50);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }}
  .role-desc {{
    font-size: 12px;
    line-height: 1.25;
    color: rgba(230, 232, 238, 0.94);
    text-shadow:
      0 1px 2px rgba(0, 0, 0, 0.80),
      0 0 5px rgba(0, 0, 0, 0.65),
      0 0 12px rgba(0, 0, 0, 0.42);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }}
</style>
</head>
<body>
  <div class="swatch-board">
    {title_block}
    <div class="swatch-grid">
      {"".join(items_html)}
    </div>
  </div>
</body>
</html>"""


async def generate_color_panel_image(
    guild: Optional[discord.Guild],
    panel: Dict[str, Any],
) -> Optional[bytes]:
    """One-time render a transparent PNG color swatch card for a role panel."""
    norm = normalize_panel_config(panel)
    roles_entries: List[Dict[str, Any]] = list(norm.get("roles") or [])
    if not roles_entries:
        return None

    role_rows: List[Dict[str, str]] = []
    for entry in roles_entries[:20]:
        rid = int(entry["role_id"])
        role_obj = guild.get_role(rid) if guild is not None else None
        name = str(entry.get("label") or (role_obj.name if role_obj is not None else f"Role {rid}")).strip()
        color_val = 0
        if role_obj is not None:
            role_color = getattr(role_obj, "color", None) or getattr(role_obj, "colour", None)
            color_val = int(getattr(role_color, "value", 0) or 0)
        hex_code = f"#{color_val:06X}" if color_val > 0 else "#000000"
        role_rows.append(
            {
                "name": name,
                "hex": hex_code,
                "description": str(entry.get("description") or "").strip(),
            }
        )

    title = str(norm.get("title") or "").strip()
    html_doc = render_color_panel_html(title, role_rows)
    count = len(role_rows)
    width = 520 if count <= 4 else (720 if count <= 12 else 920)

    if os.getenv("HTML_PNG_ENDPOINT"):
        try:
            from core.image_render import html_to_png as remote_html_to_png

            png = await remote_html_to_png(
                html_doc,
                width=width,
                height=600,
                selector=".swatch-board",
                wait_for="load",
                scale=2.0,
            )
            if png:
                return png
        except Exception as exc:
            print(f"[RolePanels] Remote HTML_PNG_ENDPOINT render failed, falling back to local renderer: {exc}")

    try:
        from image_renderer import html_to_png as local_html_to_png

        png = await local_html_to_png(
            html_doc,
            width=width,
            height=600,
            selector=".swatch-board",
            wait_for="load",
            scale=2.0,
        )
        return png or None
    except Exception as exc:
        print(f"[RolePanels] Local color swatch image render failed: {exc}")
        return None


# ---------------------------------------------------------------------------
# Components V2 Role Panel Builder
# ---------------------------------------------------------------------------

def build_role_panel_view(
    panel: Dict[str, Any],
    guild: Optional[discord.Guild],
    lang: str,
    *,
    has_color_image: bool = False,
) -> ui.LayoutView:
    """Build a persistent Components V2 LayoutView for a role panel."""
    norm = normalize_panel_config(panel)
    view = ui.LayoutView(timeout=None)
    title = str(norm.get("title") or get_string("role_panels.panel.default_title", lang))
    description = str(norm.get("description") or "").strip()
    roles_entries: List[Dict[str, Any]] = list(norm.get("roles") or [])
    panel_id = str(norm.get("id", ""))

    children: List[Any] = [ui.TextDisplay(content=f"## {title}")]
    if description:
        children.append(ui.TextDisplay(content=description))
    children.append(ui.Separator(visible=True))

    if has_color_image and hasattr(ui, "MediaGallery") and hasattr(discord, "MediaGalleryItem"):
        children.append(
            ui.MediaGallery(discord.MediaGalleryItem(media="attachment://color_panel.png"))
        )

    if roles_entries:
        if has_color_image:
            # Avoid duplicating raw role lists when the color swatch card is attached;
            # only show concise descriptions if any role defines one.
            desc_lines = [
                f"• <@&{int(entry['role_id'])}> — {str(entry.get('description') or '').strip()}"
                for entry in roles_entries
                if str(entry.get("description") or "").strip()
            ]
            if desc_lines:
                children.append(ui.TextDisplay(content="\n".join(desc_lines)))
        else:
            role_lines: List[str] = []
            for entry in roles_entries:
                rid = int(entry["role_id"])
                role_desc = str(entry.get("description") or "").strip()
                if role_desc:
                    role_lines.append(f"• <@&{rid}> — {role_desc}")
                else:
                    role_lines.append(f"• <@&{rid}>")
            children.append(ui.TextDisplay(content="\n".join(role_lines)))
    else:
        children.append(
            ui.TextDisplay(content=get_string("role_panels.panel.no_roles_hint", lang))
        )

    custom_footer = norm["footer_text"]
    footer_line = (
        custom_footer
        if custom_footer
        else get_string("role_panels.panel.footer", lang, panel_id=panel_id)
    )
    children.append(ui.TextDisplay(content=f"-# {footer_line}"))

    view.add_item(
        ui.Container(
            *children,
            accent_colour=parse_hex_color(norm["accent_color"], default="#5865F2"),
        )
    )

    # Add up to 25 buttons (5 per ActionRow) with deterministic custom_ids
    for row_start in range(0, min(len(roles_entries), MAX_ROLES_PER_PANEL), 5):
        buttons: List[ui.Button] = []
        for entry in roles_entries[row_start : row_start + 5]:
            rid = int(entry["role_id"])
            role_obj = guild.get_role(rid) if guild is not None else None
            label = str(entry.get("label") or (role_obj.name if role_obj else f"Role {rid}"))[:80]
            style_name = str(entry.get("style", "secondary")).lower()
            style = STYLE_MAP.get(style_name, discord.ButtonStyle.secondary)
            buttons.append(
                ui.Button(
                    label=label,
                    style=style,
                    custom_id=make_role_panel_custom_id(panel_id, rid),
                )
            )
        if buttons:
            view.add_item(ui.ActionRow(*buttons))

    return view


# ---------------------------------------------------------------------------
# /dashboard Integration (V2 LayoutView + Launcher Button)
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


class AutoRoleDelayModal(ui.Modal):
    """Modal for editing auto-role join delay in seconds."""

    def __init__(self, dashboard_view: "RolesDashboardView", cfg: Dict[str, Any], lang: str):
        super().__init__(title=get_string("autorole.dashboard.modal_delay_title", lang)[:32])
        self.dashboard_view = dashboard_view
        self.lang = lang

        if hasattr(ui, "TextDisplay"):
            self.add_item(ui.TextDisplay(content=get_string("autorole.dashboard.modal_delay_hint", lang)))

        self.delay_input = ui.TextInput(
            label=get_string("autorole.dashboard.modal_delay_label", lang)[:32],
            default=str(cfg["delay_seconds"]),
            max_length=4,
            required=True,
        )
        self.add_item(self.delay_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw_delay = self.delay_input.value.strip()
        if not raw_delay.isdigit() or not (0 <= int(raw_delay) <= 3600):
            await interaction.response.send_message(
                view=template.error(
                    title=get_string("role_panels.errors.title", self.lang),
                    message=get_string("autorole.errors.invalid_delay", self.lang),
                ),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        cur_settings = await self.dashboard_view.server_settings.get_settings(self.dashboard_view.guild.id)
        cur_cfg = normalize_autorole_config(cur_settings.get("autorole"))
        cur_cfg["delay_seconds"] = int(raw_delay)
        cur_settings["autorole"] = cur_cfg
        await self.dashboard_view.server_settings.update_settings(self.dashboard_view.guild.id, cur_settings)
        await self.dashboard_view.build()
        await interaction.response.edit_message(view=self.dashboard_view, allowed_mentions=discord.AllowedMentions.none())


class AutoRoleDMModal(ui.Modal):
    """Modal for editing auto-role custom DM message."""

    def __init__(self, dashboard_view: "RolesDashboardView", cfg: Dict[str, Any], lang: str):
        super().__init__(title=get_string("autorole.dashboard.modal_dm_title", lang)[:32])
        self.dashboard_view = dashboard_view
        self.lang = lang

        if hasattr(ui, "TextDisplay"):
            self.add_item(ui.TextDisplay(content=get_string("autorole.dashboard.modal_dm_hint", lang)))

        self.dm_input = ui.TextInput(
            label=get_string("autorole.dashboard.modal_dm_label", lang)[:32],
            default=str(cfg["dm_message"]),
            placeholder=get_string("autorole.dashboard.modal_dm_placeholder", lang)[:100],
            style=discord.TextStyle.paragraph,
            max_length=500,
            required=False,
        )
        self.add_item(self.dm_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        cur_settings = await self.dashboard_view.server_settings.get_settings(self.dashboard_view.guild.id)
        cur_cfg = normalize_autorole_config(cur_settings.get("autorole"))
        cur_cfg["dm_message"] = (self.dm_input.value or "").strip()[:500]
        cur_settings["autorole"] = cur_cfg
        await self.dashboard_view.server_settings.update_settings(self.dashboard_view.guild.id, cur_settings)
        await self.dashboard_view.build()
        await interaction.response.edit_message(view=self.dashboard_view, allowed_mentions=discord.AllowedMentions.none())


def format_panel_choice_label(panel: Dict[str, Any], lang: str = "en") -> str:
    """Format a human-friendly label like 'Pronouns (3 roles)' for selects and autocomplete."""
    norm = normalize_panel_config(panel)
    title = str(norm.get("title") or get_string("role_panels.panel.default_title", lang)).strip()
    count = len(norm.get("roles") or [])
    key = "role_panels.dashboard.panel_option_one" if count == 1 else "role_panels.dashboard.panel_option_many"
    return get_string(key, lang, title=title, count=count)[:100]


def format_panel_mode_label(mode: str, lang: str = "en") -> str:
    """Return the localized plain-English label for a panel selection mode."""
    norm_mode = str(mode or "multi").lower().strip()
    if norm_mode not in VALID_PANEL_MODES:
        norm_mode = "multi"
    return get_string(f"role_panels.dashboard.mode_{norm_mode}_label", lang)


class RolePanelCreateModal(ui.Modal):
    """Modal for creating a new role panel directly from the dashboard."""

    def __init__(self, dashboard_view: "RolesDashboardView", lang: str):
        super().__init__(title=get_string("role_panels.dashboard.modal_create_title", lang)[:32])
        self.dashboard_view = dashboard_view
        self.lang = lang

        if hasattr(ui, "TextDisplay"):
            self.add_item(ui.TextDisplay(content=get_string("role_panels.dashboard.modal_create_hint", lang)))

        self.title_input = ui.TextInput(
            label=get_string("role_panels.dashboard.modal_title_label", lang)[:32],
            placeholder=get_string("role_panels.dashboard.modal_title_placeholder", lang)[:100],
            max_length=100,
            required=True,
        )
        self.desc_input = ui.TextInput(
            label=get_string("role_panels.dashboard.modal_desc_label", lang)[:32],
            placeholder=get_string("role_panels.dashboard.modal_desc_placeholder", lang)[:100],
            style=discord.TextStyle.paragraph,
            max_length=500,
            required=False,
        )
        self.footer_input = ui.TextInput(
            label=get_string("role_panels.dashboard.modal_footer_label", lang)[:32],
            placeholder=get_string("role_panels.dashboard.modal_footer_placeholder", lang)[:100],
            max_length=200,
            required=False,
        )
        self.add_item(self.title_input)
        self.add_item(self.desc_input)
        self.add_item(self.footer_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        cur_settings = await self.dashboard_view.server_settings.get_settings(self.dashboard_view.guild.id)
        if not isinstance(cur_settings, dict):
            cur_settings = {}
        panels = cur_settings.get("role_panels")
        if not isinstance(panels, dict):
            panels = {}
            cur_settings["role_panels"] = panels

        if len(panels) >= MAX_PANELS_PER_GUILD:
            await interaction.response.send_message(
                view=template.warning(
                    title=get_string("role_panels.errors.title", self.lang),
                    message=get_string("role_panels.errors.panel_limit", self.lang, limit=MAX_PANELS_PER_GUILD),
                ),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        title = self.title_input.value.strip()[:100]
        panel_id = uuid.uuid4().hex[:8]
        panels[panel_id] = normalize_panel_config(
            {
                "id": panel_id,
                "title": title,
                "description": (self.desc_input.value or "").strip()[:500],
                "footer_text": (self.footer_input.value or "").strip()[:200],
                "channel_id": None,
                "message_id": None,
                "roles": [],
                "mode": "multi",
            }
        )
        await self.dashboard_view.server_settings.update_settings(self.dashboard_view.guild.id, cur_settings)
        await _emit_mod_log(
            self.dashboard_view.bot,
            self.dashboard_view.guild.id,
            "rolepanel_update",
            get_string("role_panels.logs.created", self.lang, panel_id=panel_id, title=title),
            action_by=interaction.user,
        )
        self.dashboard_view.selected_panel_id = panel_id
        self.dashboard_view._target_channel_id = None
        self.dashboard_view.active_tab = "panels"
        await self.dashboard_view.build()
        await interaction.response.edit_message(view=self.dashboard_view, allowed_mentions=discord.AllowedMentions.none())


class RolePanelEditModal(ui.Modal):
    """Modal for editing an existing role panel's title, description, and footer."""

    def __init__(self, dashboard_view: "RolesDashboardView", panel_id: str, panel: Dict[str, Any], lang: str):
        super().__init__(title=get_string("role_panels.dashboard.modal_edit_title", lang)[:32])
        self.dashboard_view = dashboard_view
        self.panel_id = panel_id
        self.lang = lang
        norm = normalize_panel_config(panel)

        if hasattr(ui, "TextDisplay"):
            self.add_item(ui.TextDisplay(content=get_string("role_panels.dashboard.modal_edit_hint", lang)))

        self.title_input = ui.TextInput(
            label=get_string("role_panels.dashboard.modal_title_label", lang)[:32],
            default=str(norm.get("title") or "")[:100],
            max_length=100,
            required=True,
        )
        self.desc_input = ui.TextInput(
            label=get_string("role_panels.dashboard.modal_desc_label", lang)[:32],
            default=str(norm.get("description") or "")[:500],
            style=discord.TextStyle.paragraph,
            max_length=500,
            required=False,
        )
        self.footer_input = ui.TextInput(
            label=get_string("role_panels.dashboard.modal_footer_label", lang)[:32],
            default=str(norm.get("footer_text") or "")[:200],
            max_length=200,
            required=False,
        )
        self.add_item(self.title_input)
        self.add_item(self.desc_input)
        self.add_item(self.footer_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        cur_settings = await self.dashboard_view.server_settings.get_settings(self.dashboard_view.guild.id)
        panels = cur_settings.get("role_panels") if isinstance(cur_settings.get("role_panels"), dict) else {}
        panel = panels.get(self.panel_id)
        if not isinstance(panel, dict):
            await interaction.response.send_message(
                view=template.error(
                    title=get_string("role_panels.errors.title", self.lang),
                    message=get_string("role_panels.errors.panel_not_found", self.lang, panel_id=self.panel_id),
                ),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        updated = normalize_panel_config(panel)
        updated["title"] = self.title_input.value.strip()[:100]
        updated["description"] = (self.desc_input.value or "").strip()[:500]
        updated["footer_text"] = (self.footer_input.value or "").strip()[:200]
        panels[self.panel_id] = updated
        await self.dashboard_view.server_settings.update_settings(self.dashboard_view.guild.id, cur_settings)
        await _emit_mod_log(
            self.dashboard_view.bot,
            self.dashboard_view.guild.id,
            "rolepanel_update",
            get_string("role_panels.logs.edited", self.lang, panel_id=self.panel_id),
            action_by=interaction.user,
        )
        await self.dashboard_view.build()
        await interaction.response.edit_message(view=self.dashboard_view, allowed_mentions=discord.AllowedMentions.none())


class _PanelCustomColorModal(ui.Modal):
    """1-field modal for entering a custom #RRGGBB accent color."""

    def __init__(self, dashboard_view: "RolesDashboardView", panel_id: str, current_color: str, lang: str):
        super().__init__(title=get_string("role_panels.dashboard.modal_custom_color_title", lang)[:32])
        self.dashboard_view = dashboard_view
        self.panel_id = panel_id
        self.lang = lang

        if hasattr(ui, "TextDisplay"):
            self.add_item(ui.TextDisplay(content=get_string("role_panels.dashboard.modal_custom_color_hint", lang)))

        self.color_input = ui.TextInput(
            label=get_string("role_panels.dashboard.modal_color_label", lang)[:32],
            default=normalize_hex_color(current_color, default="#5865F2"),
            placeholder="#5865F2",
            max_length=7,
            required=True,
        )
        self.add_item(self.color_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw_color = (self.color_input.value or "").strip()
        if not HEX_COLOR_RE.match(raw_color):
            await interaction.response.send_message(
                view=template.error(
                    title=get_string("role_panels.errors.title", self.lang),
                    message=get_string("role_panels.errors.invalid_color", self.lang),
                ),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        cur_settings = await self.dashboard_view.server_settings.get_settings(self.dashboard_view.guild.id)
        panels = cur_settings.get("role_panels") if isinstance(cur_settings.get("role_panels"), dict) else {}
        panel = panels.get(self.panel_id)
        if isinstance(panel, dict):
            panel["accent_color"] = normalize_hex_color(raw_color)
            await self.dashboard_view.server_settings.update_settings(self.dashboard_view.guild.id, cur_settings)
            await _emit_mod_log(
                self.dashboard_view.bot,
                self.dashboard_view.guild.id,
                "rolepanel_update",
                get_string("role_panels.logs.edited", self.lang, panel_id=self.panel_id),
                action_by=interaction.user,
            )
        await self.dashboard_view.build()
        await interaction.response.edit_message(view=self.dashboard_view, allowed_mentions=discord.AllowedMentions.none())


class _EditRoleEntryModal(ui.Modal):
    """Modal for editing a single role entry's button label, description, and button style."""

    def __init__(
        self,
        dashboard_view: "RolesDashboardView",
        panel_id: str,
        role_entry: Dict[str, Any],
        lang: str,
    ):
        super().__init__(title=get_string("role_panels.dashboard.modal_edit_role_title", lang)[:32])
        self.dashboard_view = dashboard_view
        self.panel_id = panel_id
        self.role_id = int(role_entry["role_id"])
        self.lang = lang

        if hasattr(ui, "TextDisplay"):
            self.add_item(ui.TextDisplay(content=get_string("role_panels.dashboard.modal_edit_role_hint", lang)))

        self.label_input = ui.TextInput(
            label=get_string("role_panels.dashboard.modal_role_label_label", lang)[:32],
            default=str(role_entry.get("label") or "")[:80],
            max_length=80,
            required=True,
        )
        self.desc_input = ui.TextInput(
            label=get_string("role_panels.dashboard.modal_role_desc_label", lang)[:32],
            default=str(role_entry.get("description") or "")[:160],
            placeholder=get_string("role_panels.dashboard.modal_role_desc_placeholder", lang)[:100],
            max_length=160,
            required=False,
        )
        self.add_item(self.label_input)
        self.add_item(self.desc_input)

        current_style = str(role_entry.get("style") or "secondary").lower()
        if current_style not in STYLE_MAP:
            current_style = "secondary"

        self.style_select: Optional[ui.Select] = None
        self.style_input: Optional[ui.TextInput] = None
        if hasattr(ui, "Label"):
            self.style_select = ui.Select(
                options=[
                    discord.SelectOption(
                        label=get_string("role_panels.dashboard.style_primary", lang)[:100],
                        value="primary",
                        default=(current_style == "primary"),
                    ),
                    discord.SelectOption(
                        label=get_string("role_panels.dashboard.style_secondary", lang)[:100],
                        value="secondary",
                        default=(current_style == "secondary"),
                    ),
                    discord.SelectOption(
                        label=get_string("role_panels.dashboard.style_success", lang)[:100],
                        value="success",
                        default=(current_style == "success"),
                    ),
                    discord.SelectOption(
                        label=get_string("role_panels.dashboard.style_danger", lang)[:100],
                        value="danger",
                        default=(current_style == "danger"),
                    ),
                ],
                min_values=1,
                max_values=1,
            )
            self.add_item(
                ui.Label(
                    text=get_string("role_panels.dashboard.modal_role_style_label", lang)[:32],
                    component=self.style_select,
                )
            )
        else:
            self.style_input = ui.TextInput(
                label=get_string("role_panels.dashboard.modal_role_style_label", lang)[:32],
                default=current_style,
                placeholder="primary / secondary / success / danger",
                max_length=16,
                required=False,
            )
            self.add_item(self.style_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        new_label = self.label_input.value.strip()[:80]
        new_desc = (self.desc_input.value or "").strip()[:160]
        if self.style_select is not None and self.style_select.values:
            raw_style = str(self.style_select.values[0]).strip().lower()
        elif self.style_input is not None:
            raw_style = (self.style_input.value or "").strip().lower()
        else:
            raw_style = ""

        cur_settings = await self.dashboard_view.server_settings.get_settings(self.dashboard_view.guild.id)
        panels = cur_settings.get("role_panels") if isinstance(cur_settings.get("role_panels"), dict) else {}
        panel = panels.get(self.panel_id)
        if isinstance(panel, dict):
            for entry in panel.get("roles") or []:
                if int(entry.get("role_id", 0)) == self.role_id:
                    if new_label:
                        entry["label"] = new_label
                    entry["description"] = new_desc
                    if raw_style in STYLE_MAP:
                        entry["style"] = raw_style
                    break
            await self.dashboard_view.server_settings.update_settings(self.dashboard_view.guild.id, cur_settings)
            await _emit_mod_log(
                self.dashboard_view.bot,
                self.dashboard_view.guild.id,
                "rolepanel_update",
                get_string("role_panels.logs.edited", self.lang, panel_id=self.panel_id),
                action_by=interaction.user,
            )
        await self.dashboard_view.build()
        await interaction.response.edit_message(view=self.dashboard_view, allowed_mentions=discord.AllowedMentions.none())


class RolesDashboardView(ui.LayoutView):
    """Tabbed Components V2 sub-dashboard for managing Auto-Role and building Role Panels."""

    _TABS = (
        ("autorole", "autorole.dashboard.tab_autorole"),
        ("dm_timing", "autorole.dashboard.tab_dm"),
        ("panels", "autorole.dashboard.tab_panels"),
    )

    def __init__(
        self,
        bot: commands.Bot,
        server_settings: Any,
        guild: discord.Guild,
        user: discord.abc.User,
        tab: str = "autorole",
        from_dashboard: bool = False,
        selected_panel_id: Optional[str] = None,
        lang: Optional[str] = None,
    ):
        super().__init__(timeout=300)
        self.bot = bot
        self.server_settings = server_settings
        self.guild = guild
        self.user = user
        self.active_tab = (
            tab
            if tab in ("autorole", "dm_timing", "panels", "panel_gates", "panel_style")
            else "autorole"
        )
        self.from_dashboard = from_dashboard
        self.selected_panel_id: Optional[str] = selected_panel_id
        self._target_channel_id: Optional[int] = None
        self._lang: Optional[str] = lang if lang in SUPPORTED_LANGUAGES else None

    async def _resolve_lang(
        self,
        interaction: Optional[discord.Interaction] = None,
        lang: Optional[str] = None,
    ) -> str:
        if lang in SUPPORTED_LANGUAGES:
            self._lang = lang
            return lang
        if interaction is not None:
            resolved = await resolve_locale(interaction)
            self._lang = resolved
            return resolved
        if self._lang in SUPPORTED_LANGUAGES:
            return self._lang
        member = (self.guild.get_member(self.user.id) if self.guild and self.user else None) or self.user
        resolved = await resolve_locale(member)
        self._lang = resolved
        return resolved

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        lang = await self._resolve_lang(interaction)
        if interaction.user.id != self.user.id:
            view = template.error(
                title=get_string("role_panels.errors.not_yours_title", lang),
                message=get_string("role_panels.errors.not_yours_desc", lang),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return False
        if not interaction.user.guild_permissions.manage_guild or not interaction.user.guild_permissions.manage_roles:
            view = template.error(
                title=get_string("role_panels.errors.missing_perms_title", lang),
                message=get_string("role_panels.errors.missing_perms_desc", lang),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return False
        return True

    def _on_off_button(self, enabled: bool, lang: str, callback) -> ui.Button:
        btn = ui.Button(
            label=get_string(
                "autorole.dashboard.on_short" if enabled else "autorole.dashboard.off_short",
                lang,
            )[:80],
            style=discord.ButtonStyle.success if enabled else discord.ButtonStyle.secondary,
        )
        btn.callback = callback
        return btn

    def _edit_button(self, lang: str, callback) -> ui.Button:
        btn = ui.Button(
            label=get_string("autorole.dashboard.btn_edit", lang)[:80],
            style=discord.ButtonStyle.secondary,
        )
        btn.callback = callback
        return btn

    def _build_tab_navigation_row(self, lang: str) -> ui.ActionRow:
        buttons: List[ui.Button] = []
        is_panel_subtab = self.active_tab in ("panel_gates", "panel_style")
        effective_tab = "panels" if is_panel_subtab else self.active_tab
        for tab_key, label_key in self._TABS:
            is_active = effective_tab == tab_key and not is_panel_subtab
            is_highlighted = effective_tab == tab_key
            btn = ui.Button(
                label=get_string(label_key, lang)[:80],
                style=discord.ButtonStyle.primary if is_highlighted else discord.ButtonStyle.secondary,
                disabled=is_active,
            )

            def _make_tab_cb(target: str):
                async def _cb(interaction: discord.Interaction):
                    self.active_tab = target
                    await self.build()
                    await interaction.response.edit_message(
                        view=self, allowed_mentions=discord.AllowedMentions.none()
                    )
                return _cb

            btn.callback = _make_tab_cb(tab_key)
            buttons.append(btn)

        if self.from_dashboard:
            back_btn = ui.Button(
                label=get_string("autorole.dashboard.btn_back", lang)[:80],
                style=discord.ButtonStyle.secondary,
            )

            async def _back_cb(interaction: discord.Interaction):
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

            back_btn.callback = _back_cb
            buttons.append(back_btn)

        return ui.ActionRow(*buttons)

    async def build(self, lang: Optional[str] = None) -> None:
        self.clear_items()
        settings = await self.server_settings.get_settings(self.guild.id)
        if not isinstance(settings, dict):
            settings = {}
        lang = await self._resolve_lang(lang=lang)

        autorole_cfg = normalize_autorole_config(settings.get("autorole"))
        enabled = autorole_cfg["enabled"]
        role_ids: List[str] = autorole_cfg["role_ids"]
        panels: Dict[str, Any] = settings.get("role_panels") if isinstance(settings.get("role_panels"), dict) else {}

        async def _toggle_master(interaction: discord.Interaction):
            cur_settings = await self.server_settings.get_settings(self.guild.id)
            cur_cfg = normalize_autorole_config(cur_settings.get("autorole"))
            cur_cfg["enabled"] = not cur_cfg["enabled"]
            cur_settings["autorole"] = cur_cfg
            await self.server_settings.update_settings(self.guild.id, cur_settings)
            await _emit_mod_log(
                self.bot,
                self.guild.id,
                "autorole_update",
                get_string(
                    "autorole.logs.toggled_on" if cur_cfg["enabled"] else "autorole.logs.toggled_off",
                    lang,
                ),
                action_by=interaction.user,
            )
            await self.build()
            await interaction.response.edit_message(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )

        master_btn = self._on_off_button(enabled, lang, _toggle_master)
        status_label = get_string(
            "autorole.dashboard.status_enabled" if enabled else "autorole.dashboard.status_disabled",
            lang,
        )
        subtitle = get_string(
            "autorole.dashboard.subtitle",
            lang,
            status=status_label,
            role_count=len(role_ids),
            panel_count=len(panels),
        )

        header_section = ui.Section(
            ui.TextDisplay(content=f"# <a:roles:1586144449275232377> {get_string('autorole.dashboard.title', lang)}\n{subtitle}"),
            accessory=master_btn,
        )

        items: List[Any] = [
            header_section,
            self._build_tab_navigation_row(lang),
            ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
        ]

        if self.active_tab == "autorole":
            self._build_tab_autorole(items, autorole_cfg, lang)
            page_num = 1
        elif self.active_tab == "dm_timing":
            self._build_tab_dm(items, autorole_cfg, lang)
            page_num = 2
        elif self.active_tab == "panel_gates":
            self._build_tab_panel_gates(items, panels, lang)
            page_num = 3
        elif self.active_tab == "panel_style":
            self._build_tab_panel_style(items, panels, lang)
            page_num = 3
        else:
            self._build_tab_panels(items, panels, lang)
            page_num = 3

        footer = get_string("autorole.dashboard.footer", lang, page=page_num, total=len(self._TABS))
        if not enabled:
            accent = discord.Colour.red()
        elif role_ids:
            accent = discord.Colour.green()
        else:
            accent = discord.Colour.gold()

        _render_dashboard_panel(self, items, accent_colour=accent, footer=footer)

    def _build_tab_autorole(self, items: List[Any], cfg: Dict[str, Any], lang: str) -> None:
        role_ids: List[str] = cfg["role_ids"]

        # 1. Auto-assign roles selector
        items.append(
            ui.TextDisplay(
                content=(
                    f"**{get_string('autorole.dashboard.roles_select_label', lang)}**\n"
                    f"-# {get_string('autorole.dashboard.roles_select_desc', lang)}"
                )
            )
        )
        role_select = ui.RoleSelect(
            placeholder=get_string("autorole.dashboard.select_placeholder", lang)[:100],
            min_values=0,
            max_values=min(MAX_AUTOROLES, 10),
        )
        if role_ids:
            role_select.default_values = [discord.Object(id=int(rid)) for rid in role_ids[:10]]

        async def _on_roles_select(interaction: discord.Interaction):
            chosen_ids: List[str] = []
            for r in role_select.values:
                ok, err_key = validate_assignable_role(r, self.guild.me, interaction.user)
                if not ok:
                    err_lang = await resolve_locale(interaction)
                    err_view = template.error(
                        title=get_string("role_panels.errors.title", err_lang),
                        message=get_string(err_key or "role_panels.errors.bot_hierarchy", err_lang),
                    )
                    await interaction.response.send_message(view=err_view, ephemeral=True)
                    return
                chosen_ids.append(str(r.id))
            cur_settings = await self.server_settings.get_settings(self.guild.id)
            cur_cfg = normalize_autorole_config(cur_settings.get("autorole"))
            cur_cfg["role_ids"] = chosen_ids
            cur_settings["autorole"] = cur_cfg
            await self.server_settings.update_settings(self.guild.id, cur_settings)
            await _emit_mod_log(
                self.bot,
                self.guild.id,
                "autorole_update",
                get_string(
                    "autorole.logs.roles_updated",
                    lang,
                    roles=", ".join(f"<@&{rid}>" for rid in chosen_ids) or "-",
                ),
                action_by=interaction.user,
            )
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        role_select.callback = _on_roles_select
        items.append(ui.ActionRow(role_select))

        # 2. Ignore Bots
        async def _bots_cb(interaction: discord.Interaction):
            cur_settings = await self.server_settings.get_settings(self.guild.id)
            cur_cfg = normalize_autorole_config(cur_settings.get("autorole"))
            cur_cfg["ignore_bots"] = not cur_cfg["ignore_bots"]
            cur_settings["autorole"] = cur_cfg
            await self.server_settings.update_settings(self.guild.id, cur_settings)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('autorole.dashboard.ignore_bots_label', lang)}**\n"
                        f"-# {get_string('autorole.dashboard.ignore_bots_desc', lang)}"
                    )
                ),
                accessory=self._on_off_button(cfg["ignore_bots"], lang, _bots_cb),
            )
        )

        # 3. Wait for Verification
        async def _ver_cb(interaction: discord.Interaction):
            cur_settings = await self.server_settings.get_settings(self.guild.id)
            cur_cfg = normalize_autorole_config(cur_settings.get("autorole"))
            cur_cfg["require_verified"] = not cur_cfg["require_verified"]
            cur_settings["autorole"] = cur_cfg
            await self.server_settings.update_settings(self.guild.id, cur_settings)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('autorole.dashboard.require_verified_label', lang)}**\n"
                        f"-# {get_string('autorole.dashboard.require_verified_desc', lang)}"
                    )
                ),
                accessory=self._on_off_button(cfg["require_verified"], lang, _ver_cb),
            )
        )

        # 4. Join Delay (never display raw 0s)
        async def _delay_cb(interaction: discord.Interaction):
            cur_settings = await self.server_settings.get_settings(self.guild.id)
            cur_cfg = normalize_autorole_config(cur_settings.get("autorole"))
            await interaction.response.send_modal(AutoRoleDelayModal(self, cur_cfg, lang))

        delay_val = cfg["delay_seconds"]
        delay_desc = (
            get_string("autorole.dashboard.delay_desc_instant", lang)
            if delay_val <= 0
            else get_string("autorole.dashboard.delay_desc", lang, seconds=delay_val)
        )
        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('autorole.dashboard.delay_label', lang)}**\n"
                        f"-# {delay_desc}"
                    )
                ),
                accessory=self._edit_button(lang, _delay_cb),
            )
        )

    def _build_tab_dm(self, items: List[Any], cfg: Dict[str, Any], lang: str) -> None:
        # 1. DM New Members
        async def _dm_cb(interaction: discord.Interaction):
            cur_settings = await self.server_settings.get_settings(self.guild.id)
            cur_cfg = normalize_autorole_config(cur_settings.get("autorole"))
            cur_cfg["dm_on_grant"] = not cur_cfg["dm_on_grant"]
            cur_settings["autorole"] = cur_cfg
            await self.server_settings.update_settings(self.guild.id, cur_settings)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('autorole.dashboard.dm_grant_label', lang)}**\n"
                        f"-# {get_string('autorole.dashboard.dm_grant_desc', lang)}"
                    )
                ),
                accessory=self._on_off_button(cfg["dm_on_grant"], lang, _dm_cb),
            )
        )

        # 2. Custom DM Message
        async def _dm_msg_cb(interaction: discord.Interaction):
            cur_settings = await self.server_settings.get_settings(self.guild.id)
            cur_cfg = normalize_autorole_config(cur_settings.get("autorole"))
            await interaction.response.send_modal(AutoRoleDMModal(self, cur_cfg, lang))

        dm_preview = cfg["dm_message"] or get_string("autorole.dashboard.default_dm", lang)
        if len(dm_preview) > 120:
            dm_preview = dm_preview[:117] + "..."
        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('autorole.dashboard.dm_message_label', lang)}**\n"
                        f"-# {dm_preview}"
                    )
                ),
                accessory=self._edit_button(lang, _dm_msg_cb),
            )
        )

    def _build_tab_panels(self, items: List[Any], panels: Dict[str, Any], lang: str) -> None:
        # Top section: Role Panels header + Create Panel button
        create_btn = ui.Button(
            label=get_string("role_panels.dashboard.btn_create", lang)[:80],
            style=discord.ButtonStyle.primary,
        )

        async def _create_cb(interaction: discord.Interaction):
            await interaction.response.send_modal(RolePanelCreateModal(self, lang))

        create_btn.callback = _create_cb
        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('role_panels.dashboard.header_title', lang)}**\n"
                        f"-# {get_string('role_panels.dashboard.header_desc', lang)}"
                    )
                ),
                accessory=create_btn,
            )
        )

        valid_panels = {pid: p for pid, p in panels.items() if isinstance(p, dict)}
        if not valid_panels:
            self.selected_panel_id = None
            items.append(
                ui.TextDisplay(content=get_string("role_panels.dashboard.empty_hint", lang))
            )
            return

        if not self.selected_panel_id or self.selected_panel_id not in valid_panels:
            self.selected_panel_id = next(iter(valid_panels.keys()))
            self._target_channel_id = None

        selected_id = self.selected_panel_id
        panel = normalize_panel_config(valid_panels[selected_id])

        # 1. Panel selector dropdown (human Title + role count, never hex IDs)
        panel_options: List[discord.SelectOption] = []
        for pid, p_raw in list(valid_panels.items())[:25]:
            p_norm = normalize_panel_config(p_raw)
            opt_label = format_panel_choice_label(p_norm, lang)
            panel_options.append(
                discord.SelectOption(
                    label=opt_label[:100],
                    value=pid,
                    description=format_panel_mode_label(p_norm["mode"], lang)[:100],
                    default=(pid == selected_id),
                )
            )

        panel_select = ui.Select(
            placeholder=get_string("role_panels.dashboard.select_panel_placeholder", lang)[:100],
            options=panel_options,
            min_values=1,
            max_values=1,
        )

        async def _on_select_panel(interaction: discord.Interaction):
            if panel_select.values:
                self.selected_panel_id = panel_select.values[0]
                self._target_channel_id = None
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        panel_select.callback = _on_select_panel
        items.append(ui.ActionRow(panel_select))

        # 2. Panel Details Section + Edit Details button
        roles_list: List[Dict[str, Any]] = list(panel.get("roles") or [])
        roles_display = (
            ", ".join(f"<@&{int(r['role_id'])}>" for r in roles_list)
            if roles_list
            else get_string("role_panels.dashboard.no_roles_yet", lang)
        )
        ch_id = panel.get("channel_id")
        msg_id = panel.get("message_id")
        if ch_id and msg_id:
            posted_status = get_string("role_panels.dashboard.status_posted", lang, channel=f"<#{int(ch_id)}>")
        else:
            posted_status = get_string("role_panels.dashboard.status_not_posted", lang)

        details_lines = [
            f"**{panel.get('title') or get_string('role_panels.panel.default_title', lang)}**",
            f"-# {get_string('role_panels.dashboard.roles_line', lang, roles=roles_display)}",
            f"-# {posted_status}",
        ]
        gate_parts: List[str] = []
        if panel.get("required_role_id"):
            gate_parts.append(
                get_string("role_panels.dashboard.gate_required_short", lang, role=f"<@&{panel['required_role_id']}>")
            )
        if panel.get("blocked_role_id"):
            gate_parts.append(
                get_string("role_panels.dashboard.gate_blocked_short", lang, role=f"<@&{panel['blocked_role_id']}>")
            )
        if gate_parts:
            details_lines.append(f"-# {' | '.join(gate_parts)}")

        edit_details_btn = ui.Button(
            label=get_string("role_panels.dashboard.btn_edit_details", lang)[:80],
            style=discord.ButtonStyle.secondary,
        )

        async def _edit_details_cb(interaction: discord.Interaction):
            cur_settings = await self.server_settings.get_settings(self.guild.id)
            cur_panels = cur_settings.get("role_panels") if isinstance(cur_settings.get("role_panels"), dict) else {}
            cur_panel = cur_panels.get(selected_id)
            if isinstance(cur_panel, dict):
                await interaction.response.send_modal(RolePanelEditModal(self, selected_id, cur_panel, lang))

        edit_details_btn.callback = _edit_details_cb
        items.append(
            ui.Section(
                ui.TextDisplay(content="\n".join(details_lines)),
                accessory=edit_details_btn,
            )
        )

        # 3. Selection Mode dropdown
        mode_options = [
            discord.SelectOption(
                label=get_string("role_panels.dashboard.mode_multi_label", lang)[:100],
                value="multi",
                description=get_string("role_panels.dashboard.mode_multi_desc", lang)[:100],
                default=(panel["mode"] == "multi"),
            ),
            discord.SelectOption(
                label=get_string("role_panels.dashboard.mode_single_label", lang)[:100],
                value="single",
                description=get_string("role_panels.dashboard.mode_single_desc", lang)[:100],
                default=(panel["mode"] == "single"),
            ),
            discord.SelectOption(
                label=get_string("role_panels.dashboard.mode_unique_label", lang)[:100],
                value="unique",
                description=get_string("role_panels.dashboard.mode_unique_desc", lang)[:100],
                default=(panel["mode"] == "unique"),
            ),
        ]
        mode_select = ui.Select(
            placeholder=get_string("role_panels.dashboard.mode_placeholder", lang)[:100],
            options=mode_options,
            min_values=1,
            max_values=1,
        )

        async def _on_mode_change(interaction: discord.Interaction):
            new_mode = mode_select.values[0] if mode_select.values else "multi"
            cur_settings = await self.server_settings.get_settings(self.guild.id)
            cur_panels = cur_settings.get("role_panels") if isinstance(cur_settings.get("role_panels"), dict) else {}
            cur_panel = cur_panels.get(selected_id)
            if isinstance(cur_panel, dict) and new_mode in VALID_PANEL_MODES:
                cur_panel["mode"] = new_mode
                await self.server_settings.update_settings(self.guild.id, cur_settings)
            await self.build()
            await interaction.response.edit_message(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )

        mode_select.callback = _on_mode_change
        items.append(ui.ActionRow(mode_select))

        # 4. Add Role Button (native RoleSelect)
        add_role_select = ui.RoleSelect(
            placeholder=get_string("role_panels.dashboard.add_role_placeholder", lang)[:100],
            min_values=1,
            max_values=1,
        )

        async def _on_add_role(interaction: discord.Interaction):
            if not add_role_select.values:
                return
            role = add_role_select.values[0]
            ok, err_key = validate_assignable_role(role, self.guild.me, interaction.user)
            if not ok:
                await interaction.response.send_message(
                    view=template.error(
                        title=get_string("role_panels.errors.title", lang),
                        message=get_string(err_key or "role_panels.errors.bot_hierarchy", lang),
                    ),
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return

            cur_settings = await self.server_settings.get_settings(self.guild.id)
            cur_panels = cur_settings.get("role_panels") if isinstance(cur_settings.get("role_panels"), dict) else {}
            cur_panel = cur_panels.get(selected_id)
            if not isinstance(cur_panel, dict):
                return

            cur_roles: List[Dict[str, Any]] = cur_panel.setdefault("roles", [])
            if any(int(r.get("role_id", 0)) == role.id for r in cur_roles):
                await interaction.response.send_message(
                    view=template.warning(
                        title=get_string("role_panels.errors.title", lang),
                        message=get_string("role_panels.errors.role_duplicate", lang, role=role.mention),
                    ),
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return

            if len(cur_roles) >= 20:
                await interaction.response.send_message(
                    view=template.warning(
                        title=get_string("role_panels.errors.title", lang),
                        message=get_string("role_panels.errors.role_limit", lang, limit=20),
                    ),
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return

            cur_roles.append(
                {
                    "role_id": role.id,
                    "label": role.name[:80],
                    "style": "secondary",
                    "description": "",
                }
            )
            await self.server_settings.update_settings(self.guild.id, cur_settings)
            await _emit_mod_log(
                self.bot,
                self.guild.id,
                "rolepanel_update",
                get_string("role_panels.logs.role_added", lang, panel_id=selected_id, role=role.mention),
                action_by=interaction.user,
            )
            await self.build()
            await interaction.response.edit_message(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )

        add_role_select.callback = _on_add_role
        items.append(ui.ActionRow(add_role_select))

        # 5. Remove Role & Edit Role dropdowns (shown when panel has >= 1 role)
        if roles_list:
            rem_options: List[discord.SelectOption] = []
            edit_options: List[discord.SelectOption] = []
            for entry in roles_list[:25]:
                rid = int(entry["role_id"])
                role_obj = self.guild.get_role(rid) if self.guild is not None else None
                r_label = f"@{role_obj.name}" if role_obj is not None else str(entry.get("label") or get_string("role_panels.dashboard.role_fallback", lang, id=rid))
                rem_options.append(discord.SelectOption(label=r_label[:100], value=str(rid)))
                desc_preview = str(entry.get("description") or "").strip()[:100]
                edit_options.append(
                    discord.SelectOption(
                        label=r_label[:100],
                        value=str(rid),
                        description=desc_preview,
                    )
                )

            rem_select = ui.Select(
                placeholder=get_string("role_panels.dashboard.remove_role_placeholder", lang)[:100],
                options=rem_options,
                min_values=1,
                max_values=1,
            )

            async def _on_remove_role(interaction: discord.Interaction):
                if not rem_select.values:
                    return
                rid_to_remove = int(rem_select.values[0])
                cur_settings = await self.server_settings.get_settings(self.guild.id)
                cur_panels = cur_settings.get("role_panels") if isinstance(cur_settings.get("role_panels"), dict) else {}
                cur_panel = cur_panels.get(selected_id)
                if isinstance(cur_panel, dict):
                    cur_panel["roles"] = [
                        r for r in (cur_panel.get("roles") or []) if int(r.get("role_id", 0)) != rid_to_remove
                    ]
                    await self.server_settings.update_settings(self.guild.id, cur_settings)
                    await _emit_mod_log(
                        self.bot,
                        self.guild.id,
                        "rolepanel_update",
                        get_string(
                            "role_panels.logs.role_removed",
                            lang,
                            panel_id=selected_id,
                            role=f"<@&{rid_to_remove}>",
                        ),
                        action_by=interaction.user,
                    )
                await self.build()
                await interaction.response.edit_message(
                    view=self, allowed_mentions=discord.AllowedMentions.none()
                )

            rem_select.callback = _on_remove_role
            items.append(ui.ActionRow(rem_select))

            edit_role_select = ui.Select(
                placeholder=get_string("role_panels.dashboard.edit_role_placeholder", lang)[:100],
                options=edit_options,
                min_values=1,
                max_values=1,
            )

            async def _on_edit_role(interaction: discord.Interaction):
                if not edit_role_select.values:
                    return
                rid_to_edit = int(edit_role_select.values[0])
                cur_settings = await self.server_settings.get_settings(self.guild.id)
                cur_panels = cur_settings.get("role_panels") if isinstance(cur_settings.get("role_panels"), dict) else {}
                cur_panel = cur_panels.get(selected_id)
                if not isinstance(cur_panel, dict):
                    return
                target_entry = next(
                    (r for r in (cur_panel.get("roles") or []) if int(r.get("role_id", 0)) == rid_to_edit),
                    None,
                )
                if target_entry is not None:
                    await interaction.response.send_modal(
                        _EditRoleEntryModal(self, selected_id, target_entry, lang)
                    )

            edit_role_select.callback = _on_edit_role
            items.append(ui.ActionRow(edit_role_select))

        # 6. Post / Update Channel selector
        effective_ch_id = self._target_channel_id or panel.get("channel_id")
        ch_select = ui.ChannelSelect(
            placeholder=get_string("role_panels.dashboard.channel_placeholder", lang)[:100],
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            min_values=0,
            max_values=1,
        )
        if effective_ch_id:
            ch_select.default_values = [discord.Object(id=int(effective_ch_id))]

        async def _on_channel_select(interaction: discord.Interaction):
            if ch_select.values:
                self._target_channel_id = int(ch_select.values[0].id)
            else:
                self._target_channel_id = None
            await self.build()
            await interaction.response.edit_message(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )

        ch_select.callback = _on_channel_select
        items.append(ui.ActionRow(ch_select))

        # 7. Bottom ActionRow: Post / Update Panel, Style & Color, Role Gates, Delete Panel
        post_btn = ui.Button(
            label=get_string("role_panels.dashboard.btn_post_update", lang)[:80],
            style=discord.ButtonStyle.success,
        )

        async def _post_cb(interaction: discord.Interaction):
            cur_settings = await self.server_settings.get_settings(self.guild.id)
            cur_panels = cur_settings.get("role_panels") if isinstance(cur_settings.get("role_panels"), dict) else {}
            cur_panel = cur_panels.get(selected_id)
            if not isinstance(cur_panel, dict):
                await interaction.response.send_message(
                    view=template.error(
                        title=get_string("role_panels.errors.title", lang),
                        message=get_string("role_panels.errors.panel_not_found", lang, panel_id=selected_id),
                    ),
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return

            target_cid = self._target_channel_id or cur_panel.get("channel_id")
            target_channel = self.guild.get_channel(int(target_cid)) if target_cid else None
            if target_channel is None:
                target_channel = interaction.channel
            if target_channel is None:
                await interaction.response.send_message(
                    view=template.error(
                        title=get_string("role_panels.errors.title", lang),
                        message=get_string("role_panels.errors.send_failed", lang),
                    ),
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return

            guild_lang = _resolve_guild_lang(self.guild, cur_settings)
            norm_cur = normalize_panel_config(cur_panel)
            img_bytes: Optional[bytes] = None
            if norm_cur["color_panel"] and norm_cur.get("roles"):
                img_bytes = await generate_color_panel_image(self.guild, norm_cur)

            panel_view = build_role_panel_view(
                cur_panel, self.guild, guild_lang, has_color_image=bool(img_bytes)
            )
            no_mentions = discord.AllowedMentions.none()

            updated = False
            if cur_panel.get("message_id") and cur_panel.get("channel_id") == getattr(target_channel, "id", None):
                try:
                    existing_msg = await target_channel.fetch_message(int(cur_panel["message_id"]))
                    edit_kwargs: Dict[str, Any] = {
                        "view": panel_view,
                        "allowed_mentions": no_mentions,
                    }
                    if img_bytes:
                        edit_kwargs["attachments"] = [
                            discord.File(io.BytesIO(img_bytes), filename="color_panel.png")
                        ]
                    await existing_msg.edit(**edit_kwargs)
                    updated = True
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    updated = False

            if not updated:
                try:
                    send_kwargs: Dict[str, Any] = {
                        "view": panel_view,
                        "allowed_mentions": no_mentions,
                    }
                    if img_bytes:
                        send_kwargs["file"] = discord.File(
                            io.BytesIO(img_bytes), filename="color_panel.png"
                        )
                    sent = await target_channel.send(**send_kwargs)
                except (discord.Forbidden, discord.HTTPException):
                    await interaction.response.send_message(
                        view=template.error(
                            title=get_string("role_panels.errors.title", lang),
                            message=get_string("role_panels.errors.send_failed", lang),
                        ),
                        ephemeral=True,
                        allowed_mentions=no_mentions,
                    )
                    return
                cur_panel["channel_id"] = target_channel.id
                cur_panel["message_id"] = sent.id
                await self.server_settings.update_settings(self.guild.id, cur_settings)

            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=no_mentions)
            await interaction.followup.send(
                view=template.success(
                    title=get_string("role_panels.post.title", lang),
                    message=get_string(
                        "role_panels.dashboard.post_updated" if updated else "role_panels.dashboard.post_sent",
                        lang,
                        title=cur_panel.get("title") or get_string("role_panels.panel.default_title", lang),
                        channel=target_channel.mention,
                    ),
                ),
                ephemeral=True,
                allowed_mentions=no_mentions,
            )

        post_btn.callback = _post_cb

        style_btn = ui.Button(
            label=get_string("role_panels.dashboard.btn_style_color", lang)[:80],
            style=discord.ButtonStyle.secondary,
        )

        async def _style_cb(interaction: discord.Interaction):
            self.active_tab = "panel_style"
            await self.build()
            await interaction.response.edit_message(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )

        style_btn.callback = _style_cb

        gates_btn = ui.Button(
            label=get_string("role_panels.dashboard.btn_role_gates", lang)[:80],
            style=discord.ButtonStyle.secondary,
        )

        async def _gates_cb(interaction: discord.Interaction):
            self.active_tab = "panel_gates"
            await self.build()
            await interaction.response.edit_message(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )

        gates_btn.callback = _gates_cb

        delete_btn = ui.Button(
            label=get_string("role_panels.dashboard.btn_delete", lang)[:80],
            style=discord.ButtonStyle.danger,
        )

        async def _delete_cb(interaction: discord.Interaction):
            cur_settings = await self.server_settings.get_settings(self.guild.id)
            cur_panels = cur_settings.get("role_panels") if isinstance(cur_settings.get("role_panels"), dict) else {}
            removed = cur_panels.pop(selected_id, None)
            if removed is not None:
                await self.server_settings.update_settings(self.guild.id, cur_settings)
                await _emit_mod_log(
                    self.bot,
                    self.guild.id,
                    "rolepanel_update",
                    get_string("role_panels.logs.deleted", lang, panel_id=selected_id),
                    action_by=interaction.user,
                )
            self.selected_panel_id = None
            self._target_channel_id = None
            await self.build()
            await interaction.response.edit_message(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )

        delete_btn.callback = _delete_cb

        items.append(ui.ActionRow(post_btn, style_btn, gates_btn, delete_btn))

    def _build_tab_panel_style(self, items: List[Any], panels: Dict[str, Any], lang: str) -> None:
        selected_id = self.selected_panel_id
        raw_panel = panels.get(selected_id) if selected_id else None
        if not isinstance(raw_panel, dict):
            self.active_tab = "panels"
            self._build_tab_panels(items, panels, lang)
            return

        panel = normalize_panel_config(raw_panel)
        panel_title = str(panel.get("title") or get_string("role_panels.panel.default_title", lang))

        back_panel_btn = ui.Button(
            label=get_string("role_panels.dashboard.btn_back_panel", lang)[:80],
            style=discord.ButtonStyle.secondary,
        )

        async def _back_panel_cb(interaction: discord.Interaction):
            self.active_tab = "panels"
            await self.build()
            await interaction.response.edit_message(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )

        back_panel_btn.callback = _back_panel_cb
        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('role_panels.dashboard.style_title', lang, title=panel_title)}**\n"
                        f"-# {get_string('role_panels.dashboard.style_desc', lang)}"
                    )
                ),
                accessory=back_panel_btn,
            )
        )

        # 1. Accent Color Preset Picker + Custom Hex
        cur_color = panel["accent_color"]
        items.append(
            ui.TextDisplay(
                content=(
                    f"**<a:color:1586144431835193436> {get_string('role_panels.dashboard.accent_color_label', lang)}**\n"
                    f"-# {get_string('role_panels.dashboard.accent_color_desc', lang, color=cur_color)}"
                )
            )
        )
        color_options: List[discord.SelectOption] = []
        matched_preset = False
        for preset_name, preset_hex in ACCENT_COLOR_PRESETS:
            is_def = cur_color.upper() == preset_hex.upper()
            if is_def:
                matched_preset = True
            color_key = preset_name.lower().replace(" ", "_")
            loc_name = get_string(f"common.colors.{color_key}", lang)
            if loc_name == f"[common.colors.{color_key}]":
                loc_name = preset_name
            color_options.append(
                discord.SelectOption(
                    label=f"{loc_name} {preset_hex}"[:100],
                    value=preset_hex,
                    default=is_def,
                )
            )
        color_options.append(
            discord.SelectOption(
                label=get_string("role_panels.dashboard.color_custom_option", lang)[:100],
                value="__custom__",
                description=get_string("role_panels.dashboard.color_custom_desc", lang)[:100],
                default=(not matched_preset),
            )
        )

        color_select = ui.Select(
            placeholder=get_string("role_panels.dashboard.accent_color_placeholder", lang)[:100],
            options=color_options,
            min_values=1,
            max_values=1,
        )

        async def _on_color_select(interaction: discord.Interaction):
            if not color_select.values:
                return
            chosen = color_select.values[0]
            if chosen == "__custom__":
                await interaction.response.send_modal(
                    _PanelCustomColorModal(self, selected_id, cur_color, lang)
                )
                return
            cur_settings = await self.server_settings.get_settings(self.guild.id)
            cur_panels = cur_settings.get("role_panels") if isinstance(cur_settings.get("role_panels"), dict) else {}
            cur_panel = cur_panels.get(selected_id)
            if isinstance(cur_panel, dict):
                cur_panel["accent_color"] = normalize_hex_color(chosen)
                await self.server_settings.update_settings(self.guild.id, cur_settings)
            await self.build()
            await interaction.response.edit_message(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )

        color_select.callback = _on_color_select
        items.append(ui.ActionRow(color_select))

        # 2. Color Swatch Image inline toggle
        async def _toggle_color_panel(interaction: discord.Interaction):
            cur_settings = await self.server_settings.get_settings(self.guild.id)
            cur_panels = cur_settings.get("role_panels") if isinstance(cur_settings.get("role_panels"), dict) else {}
            cur_panel = cur_panels.get(selected_id)
            if isinstance(cur_panel, dict):
                cur_panel["color_panel"] = not bool(cur_panel.get("color_panel", False))
                await self.server_settings.update_settings(self.guild.id, cur_settings)
            await self.build()
            await interaction.response.edit_message(
                view=self, allowed_mentions=discord.AllowedMentions.none()
            )

        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('role_panels.dashboard.color_panel_label', lang)}**\n"
                        f"-# {get_string('role_panels.dashboard.color_panel_desc', lang)}"
                    )
                ),
                accessory=self._on_off_button(panel["color_panel"], lang, _toggle_color_panel),
            )
        )

    def _build_tab_panel_gates(self, items: List[Any], panels: Dict[str, Any], lang: str) -> None:
        selected_id = self.selected_panel_id
        raw_panel = panels.get(selected_id) if selected_id else None
        if not isinstance(raw_panel, dict):
            self.active_tab = "panels"
            self._build_tab_panels(items, panels, lang)
            return

        panel = normalize_panel_config(raw_panel)
        panel_title = str(panel.get("title") or get_string("role_panels.panel.default_title", lang))

        back_panel_btn = ui.Button(
            label=get_string("role_panels.dashboard.btn_back_panel", lang)[:80],
            style=discord.ButtonStyle.secondary,
        )

        async def _back_panel_cb(interaction: discord.Interaction):
            self.active_tab = "panels"
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        back_panel_btn.callback = _back_panel_cb
        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('role_panels.dashboard.gates_title', lang, title=panel_title)}**\n"
                        f"-# {get_string('role_panels.dashboard.gates_desc', lang)}"
                    )
                ),
                accessory=back_panel_btn,
            )
        )

        # Required Role
        req_id = panel["required_role_id"]
        req_display = f"<@&{req_id}>" if req_id else get_string("role_panels.dashboard.gate_none", lang)
        clear_req_btn = ui.Button(
            label=get_string("role_panels.dashboard.btn_clear", lang)[:80],
            style=discord.ButtonStyle.secondary,
            disabled=(req_id is None),
        )

        async def _clear_req_cb(interaction: discord.Interaction):
            cur_settings = await self.server_settings.get_settings(self.guild.id)
            cur_panels = cur_settings.get("role_panels") if isinstance(cur_settings.get("role_panels"), dict) else {}
            cur_panel = cur_panels.get(selected_id)
            if isinstance(cur_panel, dict):
                cur_panel["required_role_id"] = None
                await self.server_settings.update_settings(self.guild.id, cur_settings)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        clear_req_btn.callback = _clear_req_cb
        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('role_panels.dashboard.required_role_label', lang)}**\n"
                        f"-# {get_string('role_panels.dashboard.required_role_desc', lang, role=req_display)}"
                    )
                ),
                accessory=clear_req_btn,
            )
        )

        req_select = ui.RoleSelect(
            placeholder=get_string("role_panels.dashboard.required_role_placeholder", lang)[:100],
            min_values=0,
            max_values=1,
        )
        if req_id:
            req_select.default_values = [discord.Object(id=int(req_id))]

        async def _on_req_select(interaction: discord.Interaction):
            cur_settings = await self.server_settings.get_settings(self.guild.id)
            cur_panels = cur_settings.get("role_panels") if isinstance(cur_settings.get("role_panels"), dict) else {}
            cur_panel = cur_panels.get(selected_id)
            if isinstance(cur_panel, dict):
                cur_panel["required_role_id"] = int(req_select.values[0].id) if req_select.values else None
                await self.server_settings.update_settings(self.guild.id, cur_settings)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        req_select.callback = _on_req_select
        items.append(ui.ActionRow(req_select))

        # Blocked Role
        blk_id = panel["blocked_role_id"]
        blk_display = f"<@&{blk_id}>" if blk_id else get_string("role_panels.dashboard.gate_none", lang)
        clear_blk_btn = ui.Button(
            label=get_string("role_panels.dashboard.btn_clear", lang)[:80],
            style=discord.ButtonStyle.secondary,
            disabled=(blk_id is None),
        )

        async def _clear_blk_cb(interaction: discord.Interaction):
            cur_settings = await self.server_settings.get_settings(self.guild.id)
            cur_panels = cur_settings.get("role_panels") if isinstance(cur_settings.get("role_panels"), dict) else {}
            cur_panel = cur_panels.get(selected_id)
            if isinstance(cur_panel, dict):
                cur_panel["blocked_role_id"] = None
                await self.server_settings.update_settings(self.guild.id, cur_settings)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        clear_blk_btn.callback = _clear_blk_cb
        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('role_panels.dashboard.blocked_role_label', lang)}**\n"
                        f"-# {get_string('role_panels.dashboard.blocked_role_desc', lang, role=blk_display)}"
                    )
                ),
                accessory=clear_blk_btn,
            )
        )

        blk_select = ui.RoleSelect(
            placeholder=get_string("role_panels.dashboard.blocked_role_placeholder", lang)[:100],
            min_values=0,
            max_values=1,
        )
        if blk_id:
            blk_select.default_values = [discord.Object(id=int(blk_id))]

        async def _on_blk_select(interaction: discord.Interaction):
            cur_settings = await self.server_settings.get_settings(self.guild.id)
            cur_panels = cur_settings.get("role_panels") if isinstance(cur_settings.get("role_panels"), dict) else {}
            cur_panel = cur_panels.get(selected_id)
            if isinstance(cur_panel, dict):
                cur_panel["blocked_role_id"] = int(blk_select.values[0].id) if blk_select.values else None
                await self.server_settings.update_settings(self.guild.id, cur_settings)
            await self.build()
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())

        blk_select.callback = _on_blk_select
        items.append(ui.ActionRow(blk_select))


class RolesDashButton(ui.Button):
    """Launcher button registered into NiteBot's main /dashboard."""

    def __init__(self, bot_instance: commands.Bot, server_settings: Any, lang: str = "en"):
        super().__init__(
            label=get_string("autorole.dashboard.launcher_label", lang),
            style=discord.ButtonStyle.secondary,
            custom_id="roles_dash_btn",
        )
        self.bot = bot_instance
        self.server_settings = server_settings
        self.lang = lang

    async def callback(self, interaction: discord.Interaction) -> None:
        lang = await resolve_locale(interaction)
        if interaction.guild is None or not (
            interaction.user.guild_permissions.manage_guild
            and interaction.user.guild_permissions.manage_roles
        ):
            view = template.error(
                title=get_string("role_panels.errors.missing_perms_title", lang),
                message=get_string("role_panels.errors.missing_perms_desc", lang),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        view = RolesDashboardView(
            self.bot,
            self.server_settings,
            interaction.guild,
            interaction.user,
            from_dashboard=True,
            lang=lang,
        )
        await view.build(lang=lang)
        await interaction.followup.send(view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


register_dashboard_button(RolesDashButton)


# ---------------------------------------------------------------------------
# Cog Implementation
# ---------------------------------------------------------------------------

class RolePanels(commands.Cog):
    """Join Auto-Role and persistent Components V2 Button Role Panels."""

    rolepanel_group = app_commands.Group(
        name="rolepanel",
        description="Create and manage persistent self-assignable role panels",
        default_permissions=discord.Permissions(manage_roles=True, manage_guild=True),
        guild_only=True,
    )

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    # -- Settings Helpers ---------------------------------------------------

    async def _get_panels(self, guild_id: int) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        settings = await self.bot.server_settings.get_settings(guild_id)
        if not isinstance(settings, dict):
            settings = {}
        panels = settings.get("role_panels")
        if not isinstance(panels, dict):
            panels = {}
            settings["role_panels"] = panels
        return settings, panels

    async def _panel_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> List[app_commands.Choice[str]]:
        if interaction.guild is None:
            return []
        settings, panels = await self._get_panels(interaction.guild.id)
        lang = await resolve_locale(interaction)
        needle = (current or "").strip().lower()
        choices: List[app_commands.Choice[str]] = []
        for pid, panel in panels.items():
            if not isinstance(panel, dict):
                continue
            label = format_panel_choice_label(panel, lang)
            title = str(panel.get("title") or "").lower()
            if needle and needle not in title and needle not in str(pid).lower() and needle not in label.lower():
                continue
            choices.append(app_commands.Choice(name=label[:100], value=str(pid)))
            if len(choices) >= 25:
                break
        return choices

    # -- Join Auto-Role Listener --------------------------------------------

    @commands.Cog.listener("on_member_join")
    async def on_member_join_autorole(self, member: discord.Member) -> None:
        guild = member.guild
        if guild is None:
            return

        settings = await self.bot.server_settings.get_settings(guild.id)
        if not isinstance(settings, dict):
            return

        autorole_cfg = normalize_autorole_config(settings.get("autorole"))
        if not autorole_cfg["enabled"]:
            return

        # Avoid clashing with unverified members if verification is enabled and require_verified is True
        if autorole_cfg["require_verified"] and is_verification_enabled(settings):
            return

        if member.bot and autorole_cfg["ignore_bots"]:
            return

        delay = autorole_cfg["delay_seconds"]
        if delay > 0:
            await asyncio.sleep(delay)
            refreshed = guild.get_member(member.id)
            if refreshed is None:
                return
            member = refreshed

        me = guild.me
        if me is None or not me.guild_permissions.manage_roles:
            return

        role_ids = autorole_cfg["role_ids"]
        roles_to_add: List[discord.Role] = []
        for raw_id in role_ids:
            try:
                rid = int(raw_id)
            except (TypeError, ValueError):
                continue
            role = guild.get_role(rid)
            if role is None:
                continue
            ok, _ = validate_assignable_role(role, me)
            if ok and role not in member.roles:
                roles_to_add.append(role)

        if roles_to_add:
            try:
                await member.add_roles(*roles_to_add, reason="NiteBot Auto-Role")
            except (discord.Forbidden, discord.HTTPException):
                return

            if autorole_cfg["dm_on_grant"] and not member.bot:
                lang = await resolve_locale(member)
                role_names = ", ".join(r.name for r in roles_to_add)
                raw_dm = autorole_cfg["dm_message"]
                if raw_dm:
                    dm_text = (
                        raw_dm.replace("{user}", member.mention)
                        .replace("{server}", guild.name)
                        .replace("{roles}", role_names)
                    )
                else:
                    dm_text = get_string(
                        "autorole.dm.default_body",
                        lang,
                        server=guild.name,
                        roles=role_names,
                    )
                try:
                    await member.send(
                        view=template.message(
                            title=get_string("autorole.dm.title", lang, server=guild.name),
                            message=dm_text,
                        )
                    )
                except (discord.Forbidden, discord.HTTPException):
                    pass

    # -- Persistent Button Interaction Handler ------------------------------

    @commands.Cog.listener("on_interaction")
    async def on_role_panel_interaction(self, interaction: discord.Interaction) -> None:
        if interaction.type != discord.InteractionType.component:
            return
        data = interaction.data or {}
        custom_id = data.get("custom_id")
        parsed = parse_role_panel_custom_id(custom_id)
        if parsed is None:
            return

        panel_id, role_id = parsed
        lang = await resolve_locale(interaction)

        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            view = template.error(
                title=get_string("role_panels.errors.title", lang),
                message=get_string("role_panels.errors.guild_only", lang),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        _, panels = await self._get_panels(interaction.guild.id)
        panel = panels.get(panel_id)
        if not isinstance(panel, dict):
            view = template.error(
                title=get_string("role_panels.errors.title", lang),
                message=get_string("role_panels.errors.panel_not_found", lang, panel_id=panel_id),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        norm_panel = normalize_panel_config(panel)
        ephemeral = norm_panel["ephemeral_feedback"]

        configured_ids = {int(r["role_id"]) for r in (norm_panel.get("roles") or []) if "role_id" in r}
        if role_id not in configured_ids:
            view = template.error(
                title=get_string("role_panels.errors.title", lang),
                message=get_string("role_panels.errors.role_not_in_panel", lang),
            )
            await interaction.response.send_message(view=view, ephemeral=ephemeral, allowed_mentions=discord.AllowedMentions.none())
            return

        role = interaction.guild.get_role(role_id)
        ok, err_key = validate_assignable_role(role, interaction.guild.me)
        if not ok or role is None:
            view = template.error(
                title=get_string("role_panels.errors.title", lang),
                message=get_string(err_key or "role_panels.errors.bot_hierarchy", lang),
            )
            await interaction.response.send_message(view=view, ephemeral=ephemeral, allowed_mentions=discord.AllowedMentions.none())
            return

        member: discord.Member = interaction.user
        member_role_ids = {int(r.id) for r in member.roles}
        allowed, gate_err_key, to_add_ids, to_remove_ids = evaluate_role_panel_click(
            norm_panel, member_role_ids, role_id
        )
        if not allowed:
            err_kwargs: Dict[str, Any] = {}
            if gate_err_key == "role_panels.errors.required_role" and norm_panel["required_role_id"]:
                err_kwargs["role"] = f"<@&{norm_panel['required_role_id']}>"
            elif gate_err_key == "role_panels.errors.blocked_role" and norm_panel["blocked_role_id"]:
                err_kwargs["role"] = f"<@&{norm_panel['blocked_role_id']}>"
            view = template.error(
                title=get_string("role_panels.errors.title", lang),
                message=get_string(gate_err_key or "role_panels.errors.bot_hierarchy", lang, **err_kwargs),
            )
            await interaction.response.send_message(view=view, ephemeral=ephemeral, allowed_mentions=discord.AllowedMentions.none())
            return

        try:
            if to_remove_ids:
                rem_roles = [
                    r for rid in to_remove_ids
                    if (r := interaction.guild.get_role(rid)) is not None and r in member.roles
                ]
                if rem_roles:
                    await member.remove_roles(*rem_roles, reason=f"Role panel {panel_id}")
            if to_add_ids:
                add_roles = [
                    r for rid in to_add_ids
                    if (r := interaction.guild.get_role(rid)) is not None and r not in member.roles
                ]
                if add_roles:
                    await member.add_roles(*add_roles, reason=f"Role panel {panel_id}")

            if to_add_ids:
                view = template.success(
                    title=get_string("role_panels.toggle.added_title", lang),
                    message=get_string("role_panels.toggle.added_desc", lang, role=role.mention),
                )
            else:
                view = template.success(
                    title=get_string("role_panels.toggle.removed_title", lang),
                    message=get_string("role_panels.toggle.removed_desc", lang, role=role.mention),
                )
        except (discord.Forbidden, discord.HTTPException):
            view = template.error(
                title=get_string("role_panels.errors.title", lang),
                message=get_string("role_panels.errors.bot_hierarchy", lang),
            )

        await interaction.response.send_message(view=view, ephemeral=ephemeral, allowed_mentions=discord.AllowedMentions.none())

    # -- /rolepanel Slash Commands ------------------------------------------

    @rolepanel_group.command(name="create", description="Create a new persistent V2 role panel")
    @app_commands.describe(
        title="Title displayed on the role panel",
        description="Optional description text",
        channel="Optional default channel for posting this panel",
        mode="Selection mode: multi (default), single (at most 1), or unique (pick 1, cannot unselect)",
    )
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="Multi (pick any)", value="multi"),
            app_commands.Choice(name="Single (at most 1)", value="single"),
            app_commands.Choice(name="Unique (pick 1, swap only)", value="unique"),
        ]
    )
    async def rolepanel_create(
        self,
        interaction: discord.Interaction,
        title: str,
        description: Optional[str] = None,
        channel: Optional[discord.TextChannel] = None,
        mode: Optional[app_commands.Choice[str]] = None,
    ) -> None:
        lang = await resolve_locale(interaction)
        settings, panels = await self._get_panels(interaction.guild.id)

        if len(panels) >= MAX_PANELS_PER_GUILD:
            view = template.warning(
                title=get_string("role_panels.errors.title", lang),
                message=get_string("role_panels.errors.panel_limit", lang, limit=MAX_PANELS_PER_GUILD),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        panel_id = uuid.uuid4().hex[:8]
        panels[panel_id] = normalize_panel_config(
            {
                "id": panel_id,
                "title": title.strip()[:100],
                "description": (description or "").strip()[:500],
                "channel_id": channel.id if channel else None,
                "message_id": None,
                "roles": [],
                "mode": mode.value if mode else "multi",
            }
        )
        await self.bot.server_settings.update_settings(interaction.guild.id, settings)

        await _emit_mod_log(
            self.bot,
            interaction.guild.id,
            "rolepanel_update",
            get_string("role_panels.logs.created", lang, panel_id=panel_id, title=title.strip()),
            action_by=interaction.user,
        )

        view = template.success(
            title=get_string("role_panels.create.title", lang),
            message=get_string("role_panels.create.desc", lang, panel_id=panel_id, title=title.strip()),
        )
        await interaction.response.send_message(view=view, ephemeral=True)

    @rolepanel_group.command(name="edit", description="Edit a role panel's title, mode, style, or role gates")
    @app_commands.describe(
        panel_id="The ID of the role panel to edit",
        title="New title for the panel",
        description="New description text",
        mode="Selection mode (multi, single, unique)",
        accent_color="Hex accent color (#RRGGBB)",
        required_role="Role required to use this panel",
        blocked_role="Role blocked from using this panel",
        footer="Custom footer text",
    )
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="Multi (pick any)", value="multi"),
            app_commands.Choice(name="Single (at most 1)", value="single"),
            app_commands.Choice(name="Unique (pick 1, swap only)", value="unique"),
        ]
    )
    @app_commands.autocomplete(panel_id=_panel_autocomplete)
    async def rolepanel_edit(
        self,
        interaction: discord.Interaction,
        panel_id: str,
        title: Optional[str] = None,
        description: Optional[str] = None,
        mode: Optional[app_commands.Choice[str]] = None,
        accent_color: Optional[str] = None,
        required_role: Optional[discord.Role] = None,
        blocked_role: Optional[discord.Role] = None,
        footer: Optional[str] = None,
    ) -> None:
        lang = await resolve_locale(interaction)
        settings, panels = await self._get_panels(interaction.guild.id)
        panel = panels.get(panel_id)
        if not isinstance(panel, dict):
            view = template.error(
                title=get_string("role_panels.errors.title", lang),
                message=get_string("role_panels.errors.panel_not_found", lang, panel_id=panel_id),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        if accent_color is not None and not HEX_COLOR_RE.match(accent_color.strip()):
            view = template.error(
                title=get_string("role_panels.errors.title", lang),
                message=get_string("role_panels.errors.invalid_color", lang),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        updated = normalize_panel_config(panel)
        if title is not None:
            updated["title"] = title.strip()[:100]
        if description is not None:
            updated["description"] = description.strip()[:500]
        if mode is not None:
            updated["mode"] = mode.value
        if accent_color is not None:
            updated["accent_color"] = normalize_hex_color(accent_color)
        if required_role is not None:
            updated["required_role_id"] = required_role.id
        if blocked_role is not None:
            updated["blocked_role_id"] = blocked_role.id
        if footer is not None:
            updated["footer_text"] = footer.strip()[:200]

        panels[panel_id] = updated
        await self.bot.server_settings.update_settings(interaction.guild.id, settings)

        await _emit_mod_log(
            self.bot,
            interaction.guild.id,
            "rolepanel_update",
            get_string("role_panels.logs.edited", lang, panel_id=panel_id),
            action_by=interaction.user,
        )

        view = template.success(
            title=get_string("role_panels.edit.title", lang),
            message=get_string("role_panels.edit.desc", lang, panel_id=panel_id),
        )
        await interaction.response.send_message(view=view, ephemeral=True)

    @rolepanel_group.command(name="add-role", description="Add a toggleable role button to a panel")
    @app_commands.describe(
        panel_id="The ID of the role panel",
        role="The role to assign/remove",
        label="Optional custom button label",
        style="Button color style",
        description="Optional short description shown next to this role",
    )
    @app_commands.choices(
        style=[
            app_commands.Choice(name="Primary (Blurple)", value="primary"),
            app_commands.Choice(name="Secondary (Grey)", value="secondary"),
            app_commands.Choice(name="Success (Green)", value="success"),
            app_commands.Choice(name="Danger (Red)", value="danger"),
        ]
    )
    @app_commands.autocomplete(panel_id=_panel_autocomplete)
    async def rolepanel_add_role(
        self,
        interaction: discord.Interaction,
        panel_id: str,
        role: discord.Role,
        label: Optional[str] = None,
        style: Optional[app_commands.Choice[str]] = None,
        description: Optional[str] = None,
    ) -> None:
        lang = await resolve_locale(interaction)
        settings, panels = await self._get_panels(interaction.guild.id)
        panel = panels.get(panel_id)
        if not isinstance(panel, dict):
            view = template.error(
                title=get_string("role_panels.errors.title", lang),
                message=get_string("role_panels.errors.panel_not_found", lang, panel_id=panel_id),
            )
            await interaction.response.send_message(
                view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
            )
            return

        ok, err_key = validate_assignable_role(role, interaction.guild.me, interaction.user)
        if not ok:
            view = template.error(
                title=get_string("role_panels.errors.title", lang),
                message=get_string(err_key or "role_panels.errors.bot_hierarchy", lang),
            )
            await interaction.response.send_message(
                view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
            )
            return

        roles_list: List[Dict[str, Any]] = panel.setdefault("roles", [])
        if any(int(r.get("role_id", 0)) == role.id for r in roles_list):
            view = template.warning(
                title=get_string("role_panels.errors.title", lang),
                message=get_string("role_panels.errors.role_duplicate", lang, role=role.mention),
            )
            await interaction.response.send_message(
                view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
            )
            return

        if len(roles_list) >= MAX_ROLES_PER_PANEL:
            view = template.warning(
                title=get_string("role_panels.errors.title", lang),
                message=get_string("role_panels.errors.role_limit", lang, limit=MAX_ROLES_PER_PANEL),
            )
            await interaction.response.send_message(
                view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
            )
            return

        roles_list.append(
            {
                "role_id": role.id,
                "label": (label.strip()[:80] if label else role.name[:80]),
                "style": style.value if style else "secondary",
                "description": (description or "").strip()[:160],
            }
        )
        await self.bot.server_settings.update_settings(interaction.guild.id, settings)

        await _emit_mod_log(
            self.bot,
            interaction.guild.id,
            "rolepanel_update",
            get_string("role_panels.logs.role_added", lang, panel_id=panel_id, role=role.mention),
            action_by=interaction.user,
        )

        view = template.success(
            title=get_string("role_panels.add_role.title", lang),
            message=get_string("role_panels.add_role.desc", lang, role=role.mention, panel_id=panel_id),
        )
        await interaction.response.send_message(
            view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )

    @rolepanel_group.command(name="remove-role", description="Remove a role button from a panel")
    @app_commands.describe(panel_id="The ID of the role panel", role="The role to remove")
    @app_commands.autocomplete(panel_id=_panel_autocomplete)
    async def rolepanel_remove_role(
        self, interaction: discord.Interaction, panel_id: str, role: discord.Role
    ) -> None:
        lang = await resolve_locale(interaction)
        settings, panels = await self._get_panels(interaction.guild.id)
        panel = panels.get(panel_id)
        if not isinstance(panel, dict):
            view = template.error(
                title=get_string("role_panels.errors.title", lang),
                message=get_string("role_panels.errors.panel_not_found", lang, panel_id=panel_id),
            )
            await interaction.response.send_message(
                view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
            )
            return

        roles_list: List[Dict[str, Any]] = panel.get("roles") or []
        new_roles = [r for r in roles_list if int(r.get("role_id", 0)) != role.id]
        if len(new_roles) == len(roles_list):
            view = template.warning(
                title=get_string("role_panels.errors.title", lang),
                message=get_string("role_panels.errors.role_not_in_panel", lang),
            )
            await interaction.response.send_message(
                view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
            )
            return

        panel["roles"] = new_roles
        await self.bot.server_settings.update_settings(interaction.guild.id, settings)

        await _emit_mod_log(
            self.bot,
            interaction.guild.id,
            "rolepanel_update",
            get_string("role_panels.logs.role_removed", lang, panel_id=panel_id, role=role.mention),
            action_by=interaction.user,
        )

        view = template.success(
            title=get_string("role_panels.remove_role.title", lang),
            message=get_string("role_panels.remove_role.desc", lang, role=role.mention, panel_id=panel_id),
        )
        await interaction.response.send_message(
            view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )

    @rolepanel_group.command(name="post", description="Post or refresh a role panel message")
    @app_commands.describe(
        panel_id="The ID of the role panel",
        channel="Target channel (defaults to panel's channel or current channel)",
    )
    @app_commands.autocomplete(panel_id=_panel_autocomplete)
    async def rolepanel_post(
        self,
        interaction: discord.Interaction,
        panel_id: str,
        channel: Optional[discord.TextChannel] = None,
    ) -> None:
        lang = await resolve_locale(interaction)
        settings, panels = await self._get_panels(interaction.guild.id)
        panel = panels.get(panel_id)
        if not isinstance(panel, dict):
            view = template.error(
                title=get_string("role_panels.errors.title", lang),
                message=get_string("role_panels.errors.panel_not_found", lang, panel_id=panel_id),
            )
            await interaction.response.send_message(
                view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
            )
            return

        target_channel = channel
        if target_channel is None and panel.get("channel_id"):
            target_channel = interaction.guild.get_channel(int(panel["channel_id"]))
        if target_channel is None:
            target_channel = interaction.channel

        guild_lang = _resolve_guild_lang(interaction.guild, settings)
        norm_panel = normalize_panel_config(panel)
        img_bytes: Optional[bytes] = None
        if norm_panel["color_panel"] and norm_panel.get("roles"):
            img_bytes = await generate_color_panel_image(interaction.guild, norm_panel)

        panel_view = build_role_panel_view(
            panel, interaction.guild, guild_lang, has_color_image=bool(img_bytes)
        )
        no_mentions = discord.AllowedMentions.none()

        # Try updating existing message if posting in the same channel
        updated = False
        if panel.get("message_id") and panel.get("channel_id") == getattr(target_channel, "id", None):
            try:
                existing_msg = await target_channel.fetch_message(int(panel["message_id"]))
                edit_kwargs: Dict[str, Any] = {
                    "view": panel_view,
                    "allowed_mentions": no_mentions,
                }
                if img_bytes:
                    edit_kwargs["attachments"] = [
                        discord.File(io.BytesIO(img_bytes), filename="color_panel.png")
                    ]
                await existing_msg.edit(**edit_kwargs)
                updated = True
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                updated = False

        if not updated:
            try:
                send_kwargs: Dict[str, Any] = {
                    "view": panel_view,
                    "allowed_mentions": no_mentions,
                }
                if img_bytes:
                    send_kwargs["file"] = discord.File(
                        io.BytesIO(img_bytes), filename="color_panel.png"
                    )
                sent = await target_channel.send(**send_kwargs)
            except (discord.Forbidden, discord.HTTPException):
                view = template.error(
                    title=get_string("role_panels.errors.title", lang),
                    message=get_string("role_panels.errors.send_failed", lang),
                )
                await interaction.response.send_message(
                    view=view, ephemeral=True, allowed_mentions=no_mentions
                )
                return
            panel["channel_id"] = target_channel.id
            panel["message_id"] = sent.id
            await self.bot.server_settings.update_settings(interaction.guild.id, settings)

        view = template.success(
            title=get_string("role_panels.post.title", lang),
            message=get_string(
                "role_panels.post.updated" if updated else "role_panels.post.posted",
                lang,
                panel_id=panel_id,
                channel=target_channel.mention,
            ),
        )
        await interaction.response.send_message(
            view=view, ephemeral=True, allowed_mentions=no_mentions
        )

    @rolepanel_group.command(name="list", description="List all configured role panels on this server")
    async def rolepanel_list(self, interaction: discord.Interaction) -> None:
        lang = await resolve_locale(interaction)
        _, panels = await self._get_panels(interaction.guild.id)

        if not panels:
            view = template.message(
                title=get_string("role_panels.list.title", lang),
                message=get_string("role_panels.list.empty", lang),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        lines: List[str] = []
        for pid, panel in panels.items():
            if not isinstance(panel, dict):
                continue
            lines.append(
                get_string(
                    "role_panels.list.entry",
                    lang,
                    panel_id=pid,
                    title=panel.get("title", pid),
                    count=len(panel.get("roles") or []),
                )
            )

        view = template.message(
            title=get_string("role_panels.list.title", lang),
            message="\n".join(lines),
        )
        await interaction.response.send_message(view=view, ephemeral=True)

    @rolepanel_group.command(name="delete", description="Delete a role panel configuration")
    @app_commands.describe(panel_id="The ID of the role panel to delete")
    @app_commands.autocomplete(panel_id=_panel_autocomplete)
    async def rolepanel_delete(self, interaction: discord.Interaction, panel_id: str) -> None:
        lang = await resolve_locale(interaction)
        settings, panels = await self._get_panels(interaction.guild.id)
        removed = panels.pop(panel_id, None)
        if removed is None:
            view = template.error(
                title=get_string("role_panels.errors.title", lang),
                message=get_string("role_panels.errors.panel_not_found", lang, panel_id=panel_id),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        await self.bot.server_settings.update_settings(interaction.guild.id, settings)

        await _emit_mod_log(
            self.bot,
            interaction.guild.id,
            "rolepanel_update",
            get_string("role_panels.logs.deleted", lang, panel_id=panel_id),
            action_by=interaction.user,
        )

        view = template.success(
            title=get_string("role_panels.delete.title", lang),
            message=get_string("role_panels.delete.desc", lang, panel_id=panel_id),
        )
        await interaction.response.send_message(view=view, ephemeral=True)

    @rolepanel_group.command(name="settings", description="Open the interactive auto-role and role panels settings dashboard")
    async def rolepanel_settings(self, interaction: discord.Interaction) -> None:
        lang = await resolve_locale(interaction)
        if interaction.guild is None or not (
            interaction.user.guild_permissions.manage_guild
            and interaction.user.guild_permissions.manage_roles
        ):
            view = template.error(
                title=get_string("role_panels.errors.missing_perms_title", lang),
                message=get_string("role_panels.errors.missing_perms_desc", lang),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        view = RolesDashboardView(
            self.bot,
            self.bot.server_settings,
            interaction.guild,
            interaction.user,
            from_dashboard=False,
            lang=lang,
        )
        await view.build(lang=lang)
        await interaction.followup.send(view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


# ---------------------------------------------------------------------------
# /ask Settings Registry Integration
# ---------------------------------------------------------------------------

def _register_role_panel_settings() -> None:
    try:
        from core.settings_registry import SettingValidationError, register_setting
    except ImportError:
        return

    def _from_ai_role_ids(ai_val: Any, _current_raw: Any, _ctx: dict) -> List[str]:
        try:
            return normalize_autorole_ids(ai_val)
        except ValueError as exc:
            raise SettingValidationError(str(exc), key="autorole.role_ids") from exc

    register_setting(
        key="autorole.enabled",
        description="Enable or disable automatic role assignment when new members join.",
        value_type="bool",
        default=False,
        category="roles",
        storage_path=("autorole", "enabled"),
        source="role_panels",
    )
    register_setting(
        key="autorole.role_ids",
        description="List of Discord role ID strings to automatically grant to new members on join.",
        value_type="role_id_list",
        default=list,
        category="roles",
        storage_path=("autorole", "role_ids"),
        max_items=MAX_AUTOROLES,
        from_ai=_from_ai_role_ids,
        source="role_panels",
    )
    register_setting(
        key="autorole.ignore_bots",
        description="Whether to skip bot accounts when granting join auto-roles.",
        value_type="bool",
        default=True,
        category="roles",
        storage_path=("autorole", "ignore_bots"),
        source="role_panels",
    )
    register_setting(
        key="autorole.delay_seconds",
        description="Seconds to wait after a member joins before granting auto-roles (0-3600).",
        value_type="int",
        default=0,
        min_value=0,
        max_value=3600,
        category="roles",
        storage_path=("autorole", "delay_seconds"),
        source="role_panels",
    )
    register_setting(
        key="autorole.require_verified",
        description="If true, skip join auto-roles while server verification is enabled.",
        value_type="bool",
        default=True,
        category="roles",
        storage_path=("autorole", "require_verified"),
        source="role_panels",
    )
    register_setting(
        key="autorole.dm_on_grant",
        description="Send a DM to new members when auto-roles are granted.",
        value_type="bool",
        default=False,
        category="roles",
        storage_path=("autorole", "dm_on_grant"),
        source="role_panels",
    )
    register_setting(
        key="autorole.dm_message",
        description="Custom DM message template when auto-roles are granted ({user}, {server}, {roles}).",
        value_type="str",
        default="",
        category="roles",
        storage_path=("autorole", "dm_message"),
        source="role_panels",
    )


_register_role_panel_settings()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(RolePanels(bot))
