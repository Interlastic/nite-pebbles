"""Private-thread support ticket system for NiteBot with SQL persistence and /ask AI integration."""

from __future__ import annotations

import asyncio
import datetime
import html
import io
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

import discord
from discord import app_commands, ui
from discord.ext import commands, tasks

from core.db_manager import db
from locales import DISCORD_LOCALE_MAP, SUPPORTED_LANGUAGES, get_string, resolve_locale
from ui_templates import template

try:
    from pebble_utils import register_dashboard_button, unregister_dashboard_button
except ImportError:
    def register_dashboard_button(button_cls):
        pass

    def unregister_dashboard_button(button_cls):
        pass

DEFAULT_MAX_OPEN_PER_USER = 1
DEFAULT_MAX_OPEN_PER_GUILD = 50
DEFAULT_COOLDOWN_SECONDS = 60
DEFAULT_INACTIVITY_WARN_HOURS = 48
DEFAULT_INACTIVITY_CLOSE_HOURS = 72
DISCORD_ACTIVE_THREAD_SAFE_CAP = 980
MAX_USER_LIMIT = 10
MAX_GUILD_LIMIT = 500
MAX_COOLDOWN_SECONDS = 86400
MAX_INACTIVITY_WARN_HOURS = 720
MAX_INACTIVITY_CLOSE_HOURS = 1440
MAX_CATEGORIES = 25
MAX_SUBCATEGORIES = 25
MAX_FORM_FIELDS = 4
MAX_ROUTING_ROLES = 10
MAX_SNIPPETS = 25
MAX_TRANSCRIPT_BYTES = 7_500_000
DEFAULT_TRANSCRIPT_FORMAT = "txt"
VALID_TRANSCRIPT_FORMATS = ("txt", "html")
RATING_CUSTOM_ID_RE = re.compile(r"^ticket:rate:(\d+):([1-5])$")
RATING_COMMENT_CUSTOM_ID_RE = re.compile(r"^ticket:ratecomment:(\d+)$")
LOG_RATING_MERGE_WINDOW_HOURS = 24

REQUIRED_BOT_THREAD_PERMS = (
    "view_channel",
    "send_messages",
    "read_message_history",
    "manage_messages",
    "create_private_threads",
    "manage_threads",
    "send_messages_in_threads",
)


async def _defer_if_needed(
    interaction: discord.Interaction,
    *,
    ephemeral: bool = False,
    thinking: bool = False,
) -> None:
    """Acknowledge an interaction early so DB/API latency never hits Discord's 3s timeout."""
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=ephemeral, thinking=thinking)


async def _edit_interaction_view(interaction: discord.Interaction, view: ui.LayoutView) -> None:
    """Update the interaction's message whether or not it has already been deferred."""
    if not interaction.response.is_done():
        await interaction.response.edit_message(view=view)
    else:
        await interaction.edit_original_response(view=view)


def default_ticket_config(guild_id: int) -> dict:
    """Returns a fresh default ticket configuration dictionary for a guild."""
    return {
        "guild_id": int(guild_id),
        "enabled": False,
        "panel_channel_id": None,
        "panel_message_id": None,
        "log_channel_id": None,
        "support_role_ids": [],
        "panel_title": "",
        "panel_description": "",
        "panel_footer": "",
        "panel_footer_enabled": True,
        "button_label": "",
        "welcome_message": "",
        "max_open_per_user": DEFAULT_MAX_OPEN_PER_USER,
        "max_open_per_guild": DEFAULT_MAX_OPEN_PER_GUILD,
        "cooldown_seconds": DEFAULT_COOLDOWN_SECONDS,
        "next_ticket_number": 1,
        "categories": [],
        "auto_add_owner": True,
        "auto_close_enabled": False,
        "inactivity_warn_hours": DEFAULT_INACTIVITY_WARN_HOURS,
        "inactivity_close_hours": DEFAULT_INACTIVITY_CLOSE_HOURS,
        "dm_transcript_enabled": False,
        "transcript_format": DEFAULT_TRANSCRIPT_FORMAT,
        "rating_enabled": False,
        "rating_comment_enabled": True,
        "log_ratings_enabled": True,
    }


def normalize_transcript_format(raw: Any) -> str:
    """Normalizes transcript format setting to 'txt' (default) or 'html'."""
    val = str(raw or "").strip().lower().lstrip(".")
    return val if val in VALID_TRANSCRIPT_FORMATS else DEFAULT_TRANSCRIPT_FORMAT


def normalize_snippet_name(raw: str) -> str:
    """Normalizes and validates a staff snippet shortcut slug (1-32 chars, a-z0-9_-)."""
    cleaned = re.sub(r"\s+", "-", str(raw or "").strip().lower())
    if not re.match(r"^[a-z0-9][a-z0-9_-]{0,31}$", cleaned):
        raise ValueError(
            "Snippet name must be 1-32 characters using letters, digits, hyphens, or underscores."
        )
    return cleaned


def _format_duration(start: Any, end: Any) -> str:
    """Formats the elapsed time between two datetimes concisely."""
    if not isinstance(start, datetime.datetime) or not isinstance(end, datetime.datetime):
        return ""
    s_dt = start if start.tzinfo else start.replace(tzinfo=datetime.timezone.utc)
    e_dt = end if end.tzinfo else end.replace(tzinfo=datetime.timezone.utc)
    secs = max(0, int((e_dt - s_dt).total_seconds()))
    days, rem = divmod(secs, 86400)
    hours, rem = divmod(rem, 3600)
    mins, rem_secs = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if mins:
        parts.append(f"{mins}m")
    if not parts:
        parts.append(f"{rem_secs}s")
    return " ".join(parts)


def sanitize_thread_slug(name: str) -> str:
    """Converts a label or username into a safe lowercase slug."""
    cleaned = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    return (cleaned[:32].strip("-") or "user")


def format_category_path(category: str = "", subcategory: str = "") -> str:
    """Formats a category and optional subcategory into a single display path."""
    cat = (category or "").strip()
    sub = (subcategory or "").strip()
    if cat and sub:
        return f"{cat} › {sub}"
    return cat or sub


def _unique_slug(name: str, seen: set[str], fallback: str = "item") -> str:
    base = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")[:32].strip("-") or fallback
    candidate = base
    idx = 2
    while candidate in seen:
        suffix = f"-{idx}"
        candidate = f"{base[: 32 - len(suffix)]}{suffix}"
        idx += 1
    seen.add(candidate)
    return candidate


def normalize_role_id_list(raw: Any, *, field_name: str = "support_role_ids") -> List[int]:
    """Validates and normalizes a list of Discord role IDs (max 10)."""
    if raw is None or raw == "" or raw == []:
        return []
    if isinstance(raw, str):
        import json as _json

        try:
            raw = _json.loads(raw)
        except Exception:
            raw = [s.strip() for s in re.split(r"[\s,]+", raw) if s.strip()]
    if not isinstance(raw, list):
        raise ValueError(f"{field_name} must be a list of role IDs.")
    if len(raw) > MAX_ROUTING_ROLES:
        raise ValueError(f"{field_name} cannot have more than {MAX_ROUTING_ROLES} roles.")
    out: List[int] = []
    seen: set[int] = set()
    for item in raw:
        sval = str(item).strip()
        if sval.startswith("<@&") and sval.endswith(">"):
            sval = sval[3:-1]
        if not sval.isdigit():
            raise ValueError(f"Invalid role ID {item!r} in {field_name}.")
        rid = int(sval)
        if rid <= 0:
            raise ValueError(f"Invalid role ID {item!r} in {field_name}.")
        if rid not in seen:
            seen.add(rid)
            out.append(rid)
    return out


def normalize_form_fields(raw: Any) -> List[dict]:
    """
    Validates and normalizes up to 4 custom modal form fields for a category or sub-category.
    Accepts strings ('App Version') or dicts ({label, placeholder?, required?, style?}).
    """
    if raw is None or raw == "" or raw == []:
        return []
    if isinstance(raw, str):
        import json as _json

        try:
            raw = _json.loads(raw)
        except Exception:
            return parse_form_fields_text(raw)
    if not isinstance(raw, list):
        raise ValueError("form_fields must be a list of field objects or strings.")
    if len(raw) > MAX_FORM_FIELDS:
        raise ValueError(f"Maximum {MAX_FORM_FIELDS} custom form fields allowed (got {len(raw)}).")

    normalized: List[dict] = []
    for item in raw:
        if isinstance(item, str):
            label = item.strip()
            placeholder = ""
            required = True
            style = "short"
        elif isinstance(item, dict):
            label = str(item.get("label") or "").strip()
            placeholder = str(item.get("placeholder") or "").strip()[:100]
            required = bool(item.get("required", True))
            raw_style = str(item.get("style") or "short").strip().lower()
            if raw_style not in ("short", "paragraph", "long"):
                raise ValueError(f"Invalid form field style {raw_style!r}; use 'short' or 'paragraph'.")
            style = "paragraph" if raw_style in ("paragraph", "long") else "short"
        else:
            raise ValueError("Each form field must be a string or an object with 'label'.")

        if not label:
            raise ValueError("Each custom form field must have a non-empty 'label'.")
        if len(label) > 45:
            raise ValueError(f"Form field label {label!r} exceeds 45 characters.")
        normalized.append(
            {
                "label": label,
                "placeholder": placeholder,
                "required": required,
                "style": style,
            }
        )
    return normalized


def parse_form_fields_text(raw_text: str) -> List[dict]:
    """
    Parses multi-line modal text into normalized form_fields.
    Line format: Label | Placeholder | required/optional | short/paragraph
    """
    lines = [ln.strip() for ln in (raw_text or "").splitlines() if ln.strip()]
    if len(lines) > MAX_FORM_FIELDS:
        raise ValueError(f"Maximum {MAX_FORM_FIELDS} custom form fields allowed.")
    parsed: List[dict] = []
    for line in lines:
        parts = [p.strip() for p in line.split("|")]
        label = parts[0] if len(parts) > 0 else ""
        placeholder = parts[1] if len(parts) > 1 else ""
        req_token = (parts[2].lower() if len(parts) > 2 and parts[2] else "required")
        style_token = (parts[3].lower() if len(parts) > 3 and parts[3] else "short")
        if req_token in ("required", "req", "true", "yes", "y", "1"):
            required = True
        elif req_token in ("optional", "opt", "false", "no", "n", "0"):
            required = False
        else:
            raise ValueError(f"Invalid requirement flag {req_token!r}; use 'required' or 'optional'.")
        if style_token not in ("short", "paragraph", "long"):
            raise ValueError(f"Invalid field style {style_token!r}; use 'short' or 'paragraph'.")
        parsed.append(
            {
                "label": label,
                "placeholder": placeholder,
                "required": required,
                "style": "paragraph" if style_token in ("paragraph", "long") else "short",
            }
        )
    return normalize_form_fields(parsed)


def format_form_fields_text(fields: Optional[List[dict]]) -> str:
    """Formats form_fields back into editable line-per-field modal text."""
    lines: List[str] = []
    for f in (fields or [])[:MAX_FORM_FIELDS]:
        label = str(f.get("label") or "").strip()
        if not label:
            continue
        placeholder = str(f.get("placeholder") or "").strip()
        req = "required" if f.get("required", True) else "optional"
        style = "paragraph" if f.get("style") == "paragraph" else "short"
        if placeholder or not f.get("required", True) or style != "short":
            lines.append(f"{label} | {placeholder} | {req} | {style}")
        else:
            lines.append(label)
    return "\n".join(lines)


def normalize_ticket_categories(raw: Any) -> List[dict]:
    """
    Validates and normalizes ticket categories, subcategories, routing roles, and custom form fields.
    Accepts either:
      - list of dicts/strings: [{"name": ..., "description": ..., "support_role_ids": [...], "form_fields": [...], "subcategories": [...]}]
      - dict shorthand: {"Report a bug": ["App", "Website", "Backend"], ...}
    """
    if raw is None or raw == "" or raw == []:
        return []
    if isinstance(raw, str):
        import json as _json

        try:
            raw = _json.loads(raw)
        except Exception as exc:
            raise ValueError(f"categories must be a list or dictionary: {exc}") from exc

    entries: List[dict] = []
    if isinstance(raw, dict):
        for cat_name, subs in raw.items():
            entries.append({"name": str(cat_name), "description": "", "subcategories": subs})
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, str):
                entries.append({"name": item, "description": "", "subcategories": []})
            elif isinstance(item, dict):
                entries.append(item)
            else:
                raise ValueError("Each category must be a string or an object with 'name'.")
    else:
        raise ValueError("categories must be a list of category objects or a {category: [subcategories]} dictionary.")

    if len(entries) > MAX_CATEGORIES:
        raise ValueError(f"Maximum {MAX_CATEGORIES} ticket categories allowed (got {len(entries)}).")

    seen_cat_ids: set[str] = set()
    normalized: List[dict] = []
    for entry in entries:
        name = str(entry.get("name") or "").strip()
        if not name:
            raise ValueError("Each category must have a non-empty 'name'.")
        if len(name) > 80:
            raise ValueError(f"Category name {name!r} exceeds 80 characters.")
        desc = str(entry.get("description") or "").strip()[:100]
        cat_id = _unique_slug(name, seen_cat_ids, fallback="category")
        cat_roles = normalize_role_id_list(
            entry.get("support_role_ids"),
            field_name=f"categories[{name}].support_role_ids",
        )
        cat_fields = normalize_form_fields(entry.get("form_fields"))

        raw_subs = entry.get("subcategories") or []
        if isinstance(raw_subs, str):
            raw_subs = [s.strip() for s in re.split(r"[\n,]+", raw_subs) if s.strip()]
        if not isinstance(raw_subs, list):
            raise ValueError(f"Subcategories for {name!r} must be a list of strings or objects.")
        if len(raw_subs) > MAX_SUBCATEGORIES:
            raise ValueError(f"Category {name!r} has too many subcategories (max {MAX_SUBCATEGORIES}).")

        seen_sub_ids: set[str] = set()
        subs_norm: List[dict] = []
        for sub in raw_subs:
            if isinstance(sub, str):
                sub_name = sub.strip()
                sub_desc = ""
                sub_roles: List[int] = []
                sub_fields: List[dict] = []
            elif isinstance(sub, dict):
                sub_name = str(sub.get("name") or "").strip()
                sub_desc = str(sub.get("description") or "").strip()[:100]
                sub_roles = normalize_role_id_list(
                    sub.get("support_role_ids"),
                    field_name=f"categories[{name}].subcategories[{sub_name or '?'}].support_role_ids",
                )
                sub_fields = normalize_form_fields(sub.get("form_fields"))
            else:
                raise ValueError(f"Invalid subcategory entry in {name!r}.")
            if not sub_name:
                continue
            if len(sub_name) > 80:
                raise ValueError(f"Subcategory name {sub_name!r} exceeds 80 characters.")
            subs_norm.append(
                {
                    "id": _unique_slug(sub_name, seen_sub_ids, fallback="sub"),
                    "name": sub_name,
                    "description": sub_desc,
                    "support_role_ids": sub_roles,
                    "form_fields": sub_fields,
                }
            )

        normalized.append(
            {
                "id": cat_id,
                "name": name,
                "description": desc,
                "support_role_ids": cat_roles,
                "form_fields": cat_fields,
                "subcategories": subs_norm,
            }
        )
    return normalized


def resolve_category_routing(
    config: Optional[dict], category: str = "", subcategory: str = ""
) -> Tuple[List[int], List[dict]]:
    """
    Resolves (effective_support_role_ids, effective_form_fields) using the override chain:
      Sub-category -> Category -> Guild default (roles) / [] (form_fields).
    """
    cfg = config or {}
    guild_roles = [int(r) for r in (cfg.get("support_role_ids") or [])]
    cat_key = (category or "").strip().lower()
    sub_key = (subcategory or "").strip().lower()
    if not cat_key:
        return guild_roles, []

    chosen_cat = None
    for cat in cfg.get("categories") or []:
        if (cat.get("name") or "").strip().lower() == cat_key or (cat.get("id") or "").strip().lower() == cat_key:
            chosen_cat = cat
            break
    if chosen_cat is None:
        return guild_roles, []

    chosen_sub = None
    if sub_key:
        for sub in chosen_cat.get("subcategories") or []:
            if (sub.get("name") or "").strip().lower() == sub_key or (sub.get("id") or "").strip().lower() == sub_key:
                chosen_sub = sub
                break

    sub_roles = [int(r) for r in ((chosen_sub or {}).get("support_role_ids") or [])]
    cat_roles = [int(r) for r in (chosen_cat.get("support_role_ids") or [])]
    effective_roles = sub_roles or cat_roles or guild_roles

    sub_fields = list((chosen_sub or {}).get("form_fields") or [])
    cat_fields = list(chosen_cat.get("form_fields") or [])
    effective_fields = sub_fields or cat_fields
    return effective_roles, effective_fields


def check_bot_ticket_permissions(channel: Any) -> List[str]:
    """Returns a list of missing permissions required for private-thread tickets in channel."""
    guild = getattr(channel, "guild", None)
    me = getattr(guild, "me", None) if guild else None
    if me is None or not hasattr(channel, "permissions_for"):
        return []
    perms = channel.permissions_for(me)
    if getattr(perms, "administrator", False):
        return []
    return [perm for perm in REQUIRED_BOT_THREAD_PERMS if not getattr(perms, perm, False)]


async def _get_guild_lang(bot: Any, guild_id: int) -> str:
    settings_mgr = getattr(bot, "server_settings", None)
    raw_lang = None
    if settings_mgr and hasattr(settings_mgr, "get_language"):
        try:
            raw_lang = await settings_mgr.get_language(guild_id)
        except Exception:
            raw_lang = None
    if raw_lang in SUPPORTED_LANGUAGES:
        return raw_lang
    guild = bot.get_guild(guild_id) if hasattr(bot, "get_guild") else None
    return DISCORD_LOCALE_MAP.get(getattr(guild, "preferred_locale", None), "en")


async def _resolve_channel(guild: Any, channel_id: Optional[int]) -> Any:
    if not guild or not channel_id:
        return None
    cid = int(channel_id)
    ch = guild.get_channel(cid) if hasattr(guild, "get_channel") else None
    if ch is None and hasattr(guild, "fetch_channel"):
        try:
            ch = await guild.fetch_channel(cid)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return None
    return ch


async def _resolve_thread(bot: Any, guild: Any, thread_id: Optional[int]) -> Any:
    if not thread_id:
        return None
    tid = int(thread_id)
    thread = guild.get_thread(tid) if guild and hasattr(guild, "get_thread") else None
    if thread is None and bot and hasattr(bot, "get_channel"):
        thread = bot.get_channel(tid)
    if thread is None and bot and hasattr(bot, "fetch_channel"):
        try:
            thread = await bot.fetch_channel(tid)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return None
    return thread


def _resolve_panel_texts(config: dict, lang: str) -> Tuple[str, str, str, Optional[str]]:
    title = (config.get("panel_title") or "").strip() or get_string("tickets.default_panel_title", lang)
    desc = (config.get("panel_description") or "").strip() or get_string("tickets.default_panel_description", lang)
    btn = (config.get("button_label") or "").strip() or get_string("tickets.default_button_label", lang)
    if not bool(config.get("panel_footer_enabled", True)):
        footer: Optional[str] = None
    else:
        footer = (config.get("panel_footer") or "").strip() or get_string("tickets.default_panel_footer", lang)
    return title, desc, btn, footer


def build_panel_view(config: dict, lang: str, open_callback: Callable) -> ui.LayoutView:
    """Builds the Components V2 ticket panel view."""
    title, desc, btn, footer = _resolve_panel_texts(config, lang)
    return template.ticket_panel(
        title=title,
        message=desc,
        button_label=btn,
        callback=open_callback,
        footer=footer,
    )


def build_controls_view(
    ticket: dict,
    config: dict,
    lang: str,
    claim_callback: Callable,
    close_callback: Callable,
    *,
    closed: bool = False,
    transfer_callback: Optional[Callable] = None,
    reopen_callback: Optional[Callable] = None,
    snippet_callback: Optional[Callable] = None,
) -> ui.LayoutView:
    """Builds the Components V2 welcome + control view inside a ticket thread."""
    number = int(ticket.get("ticket_number", 1))
    opener_id = int(ticket.get("user_id", 0))
    topic = (ticket.get("topic") or "").strip() or get_string("tickets.no_topic", lang)
    status = str(ticket.get("status") or "open")
    claimed_by = ticket.get("claimed_by")

    if closed or status == "closed":
        status_label = get_string("tickets.status_closed", lang)
    elif status == "claimed" and claimed_by:
        status_label = get_string("tickets.status_claimed", lang, staff=f"<@{int(claimed_by)}>")
    else:
        status_label = get_string("tickets.status_open", lang)

    welcome_body = (config.get("welcome_message") or "").strip() or get_string(
        "tickets.default_welcome_message", lang
    )
    cat_path = format_category_path(
        ticket.get("category") or "",
        ticket.get("subcategory") or "",
    )
    cat_line = f"{get_string('tickets.category_label', lang, path=cat_path)}\n" if cat_path else ""
    meta_block = get_string(
        "tickets.welcome_meta",
        lang,
        user=f"<@{opener_id}>",
        topic=topic,
        status=status_label,
    )

    form_answers = ticket.get("form_answers") or []
    form_block = ""
    if isinstance(form_answers, list) and form_answers:
        answer_lines = []
        for entry in form_answers[:MAX_FORM_FIELDS]:
            lbl = str(entry.get("label") or "").strip()
            val = str(entry.get("value") or "").strip()
            if lbl and val:
                answer_lines.append(f"**{lbl}:** {val[:400]}")
        if answer_lines:
            form_block = "\n\n" + "\n".join(answer_lines)

    effective_roles = ticket.get("routed_role_ids") or config.get("support_role_ids") or []
    role_mentions = " ".join(f"<@&{int(rid)}>" for rid in effective_roles)
    ping_line = get_string(
        "tickets.staff_ping",
        lang,
        opener=f"<@{opener_id}>",
        staff_mentions=role_mentions,
    ).strip()

    body = f"{welcome_body}\n\n{cat_line}{meta_block}{form_block}"
    if ping_line:
        body = f"{body}\n\n{ping_line}"
    if len(body) > 3500:
        body = body[:3497] + "..."

    title = get_string("tickets.welcome_title", lang, number=number)
    footer = (
        get_string("tickets.closed_footer", lang)
        if (closed or status == "closed")
        else get_string("tickets.welcome_footer", lang)
    )
    claim_disabled = bool(closed or status in ("claimed", "closed"))
    claim_label = (
        get_string("tickets.claimed_button", lang)
        if status == "claimed"
        else get_string("tickets.claim_button", lang)
    )
    transfer_label = get_string("tickets.transfer_button", lang) if transfer_callback is not None else None
    snippet_label = get_string("tickets.snippet_button", lang) if snippet_callback is not None else None
    close_label = get_string("tickets.close_button", lang)
    reopen_label = get_string("tickets.reopen_button", lang) if reopen_callback is not None else None

    return template.ticket_controls(
        title=title,
        message=body,
        claim_label=claim_label,
        close_label=close_label,
        claim_callback=claim_callback,
        close_callback=close_callback,
        claim_disabled=claim_disabled,
        closed=bool(closed or status == "closed"),
        footer=footer,
        transfer_label=transfer_label,
        transfer_callback=transfer_callback,
        reopen_label=reopen_label,
        reopen_callback=reopen_callback,
        snippet_label=snippet_label,
        snippet_callback=snippet_callback,
    )


async def _get_open_callback(bot: Any) -> Callable:
    cog = getattr(bot, "tickets_cog", None)
    if cog is None and hasattr(bot, "get_cog"):
        cog = bot.get_cog("TicketsCog")
    if cog is not None and hasattr(cog, "handle_open_button"):
        return cog.handle_open_button

    async def _noop(interaction: discord.Interaction):
        lang = await resolve_locale(interaction)
        await interaction.response.send_message(
            view=template.error(
                title=get_string("tickets.error_title", lang),
                message=get_string("tickets.not_configured", lang),
            ),
            ephemeral=True,
        )

    return _noop


async def post_or_update_ticket_panel(
    bot: Any,
    guild: Any,
    config: dict,
    *,
    repost: bool = False,
) -> Tuple[Optional[discord.Message], dict]:
    """Posts a new ticket panel or updates the existing panel message in place."""
    channel_id = config.get("panel_channel_id")
    if not channel_id:
        raise ValueError("panel_channel_id is required before posting a ticket panel.")

    panel_channel = await _resolve_channel(guild, int(channel_id))
    if not isinstance(panel_channel, discord.TextChannel):
        raise ValueError("Ticket panel channel must be an accessible text channel.")

    missing = check_bot_ticket_permissions(panel_channel)
    if missing:
        raise PermissionError(f"Missing required permissions in #{panel_channel.name}: {', '.join(missing)}")

    lang = await _get_guild_lang(bot, guild.id)
    open_cb = await _get_open_callback(bot)
    view = build_panel_view(config, lang, open_cb)

    existing_msg_id = config.get("panel_message_id")
    message = None
    if existing_msg_id and not repost:
        try:
            existing_msg = await panel_channel.fetch_message(int(existing_msg_id))
            await existing_msg.edit(view=view)
            message = existing_msg
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            message = None

    if message is None:
        if existing_msg_id and repost:
            try:
                old_msg = await panel_channel.fetch_message(int(existing_msg_id))
                await old_msg.delete()
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass
        message = await panel_channel.send(view=view)

    updated = dict(config)
    updated["panel_message_id"] = int(message.id)
    saved = await db.save_ticket_config(guild.id, updated)
    return message, (saved or updated)


async def apply_ticket_setup(
    bot: Any,
    guild: Any,
    updates: dict,
    *,
    post_panel: bool = True,
    repost_panel: bool = False,
) -> dict:
    """Merges ticket config updates, persists to SQL, and optionally posts/updates the panel."""
    if not db.enabled:
        raise RuntimeError("Database is unavailable.")

    existing = await db.get_ticket_config(guild.id) or default_ticket_config(guild.id)
    merged = dict(existing)

    old_channel_id = existing.get("panel_channel_id")
    for field in (
        "enabled",
        "panel_channel_id",
        "log_channel_id",
        "support_role_ids",
        "panel_title",
        "panel_description",
        "panel_footer",
        "panel_footer_enabled",
        "button_label",
        "welcome_message",
        "max_open_per_user",
        "max_open_per_guild",
        "cooldown_seconds",
        "categories",
        "auto_add_owner",
        "auto_close_enabled",
        "inactivity_warn_hours",
        "inactivity_close_hours",
        "dm_transcript_enabled",
        "transcript_format",
        "rating_enabled",
        "rating_comment_enabled",
        "log_ratings_enabled",
    ):
        if field in updates:
            if field == "categories":
                merged[field] = normalize_ticket_categories(updates[field])
            elif field == "transcript_format":
                merged[field] = normalize_transcript_format(updates[field])
            else:
                merged[field] = updates[field]

    if "enabled" not in updates and merged.get("panel_channel_id"):
        merged["enabled"] = True

    if merged.get("panel_channel_id") != old_channel_id:
        merged["panel_message_id"] = None
        repost_panel = True

    saved = await db.save_ticket_config(guild.id, merged) or merged

    panel_msg = None
    if post_panel and saved.get("panel_channel_id"):
        panel_msg, saved = await post_or_update_ticket_panel(
            bot, guild, saved, repost=repost_panel
        )

    return {
        "config": saved,
        "panel_message_id": int(panel_msg.id) if panel_msg else saved.get("panel_message_id"),
        "panel_jump_url": getattr(panel_msg, "jump_url", None),
    }


async def disable_ticket_system_for_guild(
    bot: Any,
    guild: Any,
    *,
    delete_panel: bool = False,
) -> dict:
    """Disables ticket creation for a guild and optionally removes the posted panel message."""
    if not db.enabled:
        raise RuntimeError("Database is unavailable.")

    cfg = await db.get_ticket_config(guild.id) or default_ticket_config(guild.id)
    panel_deleted = False

    if delete_panel and cfg.get("panel_channel_id") and cfg.get("panel_message_id"):
        panel_ch = await _resolve_channel(guild, cfg["panel_channel_id"])
        if panel_ch is not None and hasattr(panel_ch, "fetch_message"):
            try:
                msg = await panel_ch.fetch_message(int(cfg["panel_message_id"]))
                await msg.delete()
                panel_deleted = True
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass
        cfg["panel_message_id"] = None

    cfg["enabled"] = False
    saved = await db.save_ticket_config(guild.id, cfg) or cfg
    open_count = await db.count_open_tickets_for_guild(guild.id)
    return {
        "config": saved,
        "open_tickets_count": open_count,
        "panel_deleted": panel_deleted,
    }


_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".avif")

_TRANSCRIPT_CSS = (
    "body{margin:0;padding:20px;background:#1e1f22;color:#dbdee1;font:14px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}"
    ".wrap{max-width:920px;margin:0 auto;background:#2b2d31;border-radius:10px;overflow:hidden;border:1px solid #3f4147}"
    ".hdr{padding:18px 22px;background:#232428;border-bottom:1px solid #3f4147}"
    ".hdr h1{margin:0 0 8px;font-size:20px;color:#fff;display:flex;align-items:center;gap:8px;flex-wrap:wrap}"
    ".meta{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:6px 14px;font-size:12.5px;color:#b5bac1}"
    ".meta b{color:#f2f3f5}"
    ".forms{margin-top:10px;padding-top:10px;border-top:1px solid #35373c;font-size:12.5px}"
    ".msgs{padding:14px 20px;display:flex;flex-direction:column;gap:12px}"
    ".msg{display:flex;gap:12px;padding:8px 10px;border-radius:8px;background:#313338}"
    ".av{width:38px;height:38px;border-radius:50%;object-fit:cover;flex:none;background:#5865f2;color:#fff;display:flex;align-items:center;justify-content:center;font-weight:700}"
    ".bd{min-width:0;flex:1}"
    ".mhdr{display:flex;align-items:center;gap:7px;flex-wrap:wrap;margin-bottom:3px}"
    ".auth{font-weight:600;color:#fff}"
    ".ts{font-size:11.5px;color:#949ba4}"
    ".badge{font-size:10.5px;font-weight:700;padding:1px 6px;border-radius:4px;text-transform:uppercase}"
    ".b-staff{background:#5865f2;color:#fff}.b-opener{background:#23a55a;color:#fff}.b-bot{background:#4e5058;color:#fff}"
    ".reply{font-size:12px;color:#949ba4;border-left:2px solid #4e5058;padding-left:8px;margin-bottom:4px}"
    ".txt{white-space:pre-wrap;word-break:break-word}"
    ".emb{margin-top:6px;padding:8px 10px;background:#2b2d31;border-left:3px solid #5865f2;border-radius:4px;font-size:13px}"
    ".emb-t{font-weight:700;color:#fff;margin-bottom:3px}.emb-f{margin-top:4px;font-size:12px}"
    ".atts{margin-top:6px;display:flex;flex-direction:column;gap:6px}"
    ".att-link{color:#00a8fc;text-decoration:none;font-size:13px;word-break:break-all}"
    ".att-img{max-width:420px;max-height:300px;border-radius:6px;display:block;margin-top:3px}"
    ".pill{display:inline-block;margin-top:5px;padding:2px 8px;border-radius:999px;background:#232428;color:#b5bac1;font-size:12px}"
    ".poll{margin-top:6px;padding:8px 10px;border-radius:6px;background:#232428;border:1px solid #3f4147;font-size:13px}"
    ".poll ul{margin:4px 0 0;padding-left:18px}"
    ".sys{color:#949ba4;font-style:italic;font-size:13px}"
    ".truncated{margin:10px 20px;padding:10px 12px;border-radius:6px;background:#432d2f;color:#ffb4b4;font-weight:600;text-align:center}"
)


def _safe_http_url(url: Any) -> Optional[str]:
    if not url:
        return None
    val = str(url).strip()
    if val.startswith("https://") or val.startswith("http://"):
        return val
    return None


def _is_image_attachment(att: Any) -> bool:
    ctype = str(getattr(att, "content_type", "") or "").lower()
    if ctype.startswith("image/"):
        return True
    filename = str(getattr(att, "filename", "") or "").lower()
    url = str(getattr(att, "url", "") or "").split("?", 1)[0].lower()
    return filename.endswith(_IMAGE_EXTS) or url.endswith(_IMAGE_EXTS)


def _format_transcript_ts(dt: Any) -> str:
    if isinstance(dt, datetime.datetime):
        if dt.tzinfo is not None:
            dt = dt.astimezone(datetime.timezone.utc)
        return dt.strftime("%Y-%m-%d %H:%M:%S UTC")
    return str(dt) if dt is not None else ""


def _format_transcript_actor(user_id: Any, guild: Any = None) -> str:
    if user_id is None:
        return "System"
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return str(user_id)
    if guild is not None and hasattr(guild, "get_member"):
        member = guild.get_member(uid)
        if member is not None:
            name = getattr(member, "display_name", None) or getattr(member, "name", None)
            if name:
                return f"{name} ({uid})"
    return str(uid)


def _extract_poll_details(poll: Any) -> Optional[Tuple[str, List[Tuple[str, Optional[int]]]]]:
    if not poll:
        return None
    raw_q = getattr(poll, "question", None)
    if isinstance(raw_q, dict):
        question = str(raw_q.get("text") or "Poll")
    elif raw_q is not None and hasattr(raw_q, "text"):
        question = str(getattr(raw_q, "text") or "Poll")
    elif isinstance(raw_q, str):
        question = raw_q or "Poll"
    else:
        question = "Poll"
    answers: List[Tuple[str, Optional[int]]] = []
    for ans in getattr(poll, "answers", None) or []:
        text = getattr(ans, "text", None)
        if text is None and isinstance(ans, dict):
            text = ans.get("text")
        if text is None:
            continue
        votes = getattr(ans, "vote_count", None)
        answers.append((str(text), int(votes) if isinstance(votes, int) else None))
    return question, answers


def _extract_component_text(components: Any) -> List[str]:
    texts: List[str] = []
    for comp in components or []:
        content = getattr(comp, "content", None)
        if isinstance(content, str) and content.strip():
            texts.append(content.strip())
        children = getattr(comp, "children", None)
        if children:
            texts.extend(_extract_component_text(children))
    return texts


def _build_transcript_meta(
    ticket: dict, resolved_guild: Any
) -> Tuple[int, List[Tuple[str, str]], List[Tuple[str, str]]]:
    """Builds ordered metadata pairs and form response pairs for ticket transcripts."""
    guild_name = getattr(resolved_guild, "name", None)
    ticket_num = int(ticket.get("ticket_number", 0))
    cat_path = format_category_path(ticket.get("category") or "", ticket.get("subcategory") or "")

    meta_pairs: List[Tuple[str, str]] = [
        ("Ticket", f"#{ticket_num:04d}"),
        (
            "Guild",
            f"{guild_name} ({ticket.get('guild_id')})" if guild_name else str(ticket.get("guild_id")),
        ),
        ("Opener", _format_transcript_actor(ticket.get("user_id"), resolved_guild)),
        ("Thread ID", str(ticket.get("thread_id") or "")),
    ]
    if cat_path:
        meta_pairs.append(("Category", cat_path))
    meta_pairs.append(("Topic", str(ticket.get("topic") or "(none)")))
    if ticket.get("claimed_by"):
        meta_pairs.append(("Claimed By", _format_transcript_actor(ticket.get("claimed_by"), resolved_guild)))
    if ticket.get("closed_by") is not None:
        meta_pairs.append(("Closed By", _format_transcript_actor(ticket.get("closed_by"), resolved_guild)))
    if ticket.get("close_reason"):
        meta_pairs.append(("Close Reason", str(ticket.get("close_reason"))))
    if ticket.get("rating") is not None:
        meta_pairs.append(("Rating", f"{int(ticket['rating'])}/5"))
    if ticket.get("rating_comment"):
        meta_pairs.append(("Rating Comment", str(ticket.get("rating_comment"))))
    if ticket.get("created_at"):
        meta_pairs.append(("Created At", _format_transcript_ts(ticket.get("created_at"))))
    if ticket.get("closed_at"):
        meta_pairs.append(("Closed At", _format_transcript_ts(ticket.get("closed_at"))))
        dur = _format_duration(ticket.get("created_at"), ticket.get("closed_at"))
        if dur:
            meta_pairs.append(("Duration", dur))

    form_pairs: List[Tuple[str, str]] = []
    form_answers = ticket.get("form_answers") or []
    if isinstance(form_answers, list) and form_answers:
        for entry in form_answers[:MAX_FORM_FIELDS]:
            lbl = str(entry.get("label") or "").strip()
            val = str(entry.get("value") or "").strip()
            if lbl:
                form_pairs.append((lbl, val))

    return ticket_num, meta_pairs, form_pairs


async def _collect_txt_transcript_bytes(
    thread: Any,
    ticket: dict,
    *,
    limit: Optional[int] = None,
    safe_cap: int = MAX_TRANSCRIPT_BYTES,
    resolved_guild: Any = None,
    config: Optional[dict] = None,
) -> bytes:
    """Builds a plain-text (.txt) transcript streaming thread history up to safe_cap bytes."""
    ticket_num, meta_pairs, form_pairs = _build_transcript_meta(ticket, resolved_guild)
    status_str = str(ticket.get("status") or "closed").upper()

    header_lines = [
        f"=== Ticket #{ticket_num:04d} Transcript [{status_str}] ===",
        *(f"{k}: {v}" for k, v in meta_pairs),
    ]
    if form_pairs:
        header_lines.append("Form Responses:")
        header_lines.extend(f"  - {lbl}: {val}" for lbl, val in form_pairs)
    header_lines.append("=" * 40)
    header_txt = "\n".join(header_lines) + "\n\n"
    trunc_txt = "\n--- Transcript truncated: maximum file size limit reached ---\n"
    reserve_bytes = len(trunc_txt.encode("utf-8"))

    if len(header_txt.encode("utf-8")) + reserve_bytes > safe_cap:
        header_txt = f"=== Ticket #{ticket_num:04d} Transcript [{status_str}] ===\n\n"

    chunks: List[str] = [header_txt]
    total_bytes = len(header_txt.encode("utf-8"))
    opener_id = ticket.get("user_id")

    if hasattr(thread, "history"):
        async for msg in thread.history(limit=limit, oldest_first=True):
            ts = _format_transcript_ts(getattr(msg, "created_at", None))
            author = getattr(msg, "author", None)
            author_id = getattr(author, "id", None)
            author_name = (
                getattr(author, "display_name", None)
                or getattr(author, "name", None)
                or (str(author) if author else "Unknown")
            )
            role_tag = ""
            if author_id is not None and opener_id is not None and int(author_id) == int(opener_id):
                role_tag = " [Opener]"
            elif author is not None and not isinstance(author, str) and TicketsCog.is_staff(author, config, ticket):
                role_tag = " [Staff]"
            elif getattr(author, "bot", False):
                role_tag = " [Bot]"

            id_part = f" ({author_id})" if author_id is not None else ""
            lines: List[str] = [f"[{ts}] {author_name}{id_part}{role_tag}:"]

            ref = getattr(msg, "reference", None)
            if ref is not None and getattr(ref, "message_id", None):
                resolved = getattr(ref, "resolved", None)
                ref_author = getattr(resolved, "author", None) if resolved is not None else None
                if ref_author is not None:
                    ref_name = getattr(ref_author, "display_name", None) or str(ref_author)
                    lines.append(f"  > Reply to {ref_name} (#{ref.message_id})")
                else:
                    lines.append(f"  > Reply to #{ref.message_id}")

            text_content = (getattr(msg, "content", None) or "").strip()
            if text_content:
                lines.append(f"  {text_content}")

            for emb in getattr(msg, "embeds", []) or []:
                emb_title = (getattr(emb, "title", None) or "").strip()
                emb_desc = (getattr(emb, "description", None) or "").strip()
                emb_fields = getattr(emb, "fields", None) or []
                if emb_title:
                    lines.append(f"  [Embed] {emb_title}")
                if emb_desc:
                    lines.append(f"  {emb_desc[:1000]}")
                for fld in emb_fields[:10]:
                    fname = str(getattr(fld, "name", "") or "").strip()
                    fval = str(getattr(fld, "value", "") or "").strip()
                    if fname or fval:
                        lines.append(f"    {fname}: {fval[:500]}")

            for att in getattr(msg, "attachments", []) or []:
                safe_url = _safe_http_url(getattr(att, "url", None))
                if safe_url:
                    fname = str(getattr(att, "filename", None) or safe_url.rsplit("/", 1)[-1] or "attachment")
                    lines.append(f"  [Attachment] {fname}: {safe_url}")

            stickers = [
                getattr(s, "name", None)
                for s in (getattr(msg, "stickers", []) or [])
                if getattr(s, "name", None)
            ]
            if stickers:
                lines.append("  " + " ".join(f"[Sticker: {s}]" for s in stickers))

            poll_details = _extract_poll_details(getattr(msg, "poll", None))
            if poll_details:
                q_text, ans_list = poll_details
                lines.append(f"  [Poll] {q_text}")
                for opt, votes in ans_list:
                    vote_str = f" ({votes} votes)" if votes is not None else ""
                    lines.append(f"    - {opt}{vote_str}")

            if len(lines) == 1:
                comp_texts = _extract_component_text(getattr(msg, "components", None))
                if comp_texts:
                    lines.append(f"  {chr(10).join(comp_texts)[:2000]}")
                else:
                    lines.append("  [Components V2 / System Message]")

            msg_txt = "\n".join(lines) + "\n\n"
            msg_bytes = len(msg_txt.encode("utf-8"))
            if total_bytes + msg_bytes + reserve_bytes > safe_cap:
                chunks.append(trunc_txt)
                total_bytes += len(trunc_txt.encode("utf-8"))
                break
            chunks.append(msg_txt)
            total_bytes += msg_bytes

    return "".join(chunks).encode("utf-8")


async def collect_transcript_bytes(
    thread: Any,
    ticket: dict,
    *,
    limit: Optional[int] = None,
    max_bytes: int = MAX_TRANSCRIPT_BYTES,
    guild: Any = None,
    config: Optional[dict] = None,
    fmt: Optional[str] = None,
) -> bytes:
    """Builds a ticket transcript (.txt default, or .html) streaming thread history up to a safe byte limit."""
    safe_cap = max(1024, int(max_bytes or MAX_TRANSCRIPT_BYTES))
    resolved_guild = guild or getattr(thread, "guild", None)
    resolved_fmt = normalize_transcript_format(
        fmt if fmt is not None else (config.get("transcript_format") if isinstance(config, dict) else None)
    )
    if resolved_fmt == "txt":
        return await _collect_txt_transcript_bytes(
            thread,
            ticket,
            limit=limit,
            safe_cap=safe_cap,
            resolved_guild=resolved_guild,
            config=config,
        )

    ticket_num, meta_pairs, form_pairs = _build_transcript_meta(ticket, resolved_guild)

    meta_html = "".join(
        f"<div><b>{html.escape(k)}:</b> {html.escape(v)}</div>" for k, v in meta_pairs
    )

    forms_html = ""
    if form_pairs:
        form_items = [
            f"<li><b>{html.escape(lbl)}:</b> {html.escape(val)}</li>" for lbl, val in form_pairs
        ]
        forms_html = f'<div class="forms"><b>Form Responses:</b><ul>{"".join(form_items)}</ul></div>'

    title_str = html.escape(f"Ticket #{ticket_num:04d} Transcript")
    status_badge = html.escape(str(ticket.get("status") or "closed").upper())
    header_html = (
        "<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>{title_str}</title><style>{_TRANSCRIPT_CSS}</style></head><body>"
        "<div class=\"wrap\"><div class=\"hdr\">"
        f"<h1>{title_str}<span class=\"badge b-staff\">{status_badge}</span></h1>"
        f"<div class=\"meta\">{meta_html}</div>{forms_html}</div><div class=\"msgs\">\n"
    )
    footer_html = "</div></div></body></html>"
    trunc_html = '<div class="truncated">Transcript truncated: maximum file size limit reached</div>\n'

    reserve_bytes = len(trunc_html.encode("utf-8")) + len(footer_html.encode("utf-8"))
    if len(header_html.encode("utf-8")) + reserve_bytes > safe_cap:
        # Compact header fallback so even tiny max_bytes caps produce valid HTML under the byte limit.
        compact_css = "body{background:#1e1f22;color:#dbdee1;font-family:sans-serif;padding:12px}.truncated{color:#ffb4b4;font-weight:700}"
        header_html = (
            f"<!DOCTYPE html><html><head><meta charset=\"utf-8\"><title>{title_str}</title>"
            f"<style>{compact_css}</style></head><body><div class=\"wrap\">"
            f"<div class=\"hdr\"><h1>{title_str}</h1><div class=\"meta\">{meta_html}</div>{forms_html}</div>"
            "<div class=\"msgs\">\n"
        )
        if len(header_html.encode("utf-8")) + reserve_bytes > safe_cap:
            header_html = (
                f"<!DOCTYPE html><html><head><meta charset=\"utf-8\"><title>{title_str}</title></head>"
                f"<body><div class=\"wrap\"><div class=\"hdr\"><h1>{title_str}</h1></div><div class=\"msgs\">\n"
            )

    chunks: List[str] = [header_html]
    total_bytes = len(header_html.encode("utf-8"))
    opener_id = ticket.get("user_id")

    if hasattr(thread, "history"):
        async for msg in thread.history(limit=limit, oldest_first=True):
            ts = _format_transcript_ts(getattr(msg, "created_at", None))
            author = getattr(msg, "author", None)
            author_id = getattr(author, "id", None)
            author_name = (
                getattr(author, "display_name", None)
                or getattr(author, "name", None)
                or (str(author) if author else "Unknown")
            )
            avatar_url = _safe_http_url(getattr(getattr(author, "display_avatar", None), "url", None))
            if avatar_url:
                avatar_html = f'<img class="av" src="{html.escape(avatar_url, quote=True)}" alt="" loading="lazy">'
            else:
                initial = html.escape((author_name[:1] or "?").upper())
                avatar_html = f'<div class="av">{initial}</div>'

            badge_html = ""
            if author_id is not None and opener_id is not None and int(author_id) == int(opener_id):
                badge_html = '<span class="badge b-opener">Opener</span>'
            elif author is not None and not isinstance(author, str) and TicketsCog.is_staff(author, config, ticket):
                badge_html = '<span class="badge b-staff">Staff</span>'
            elif getattr(author, "bot", False):
                badge_html = '<span class="badge b-bot">Bot</span>'

            body_parts: List[str] = []

            ref = getattr(msg, "reference", None)
            if ref is not None and getattr(ref, "message_id", None):
                resolved = getattr(ref, "resolved", None)
                ref_author = getattr(resolved, "author", None) if resolved is not None else None
                if ref_author is not None:
                    ref_name = getattr(ref_author, "display_name", None) or str(ref_author)
                    ref_txt = f"Reply to {ref_name} (#{ref.message_id})"
                else:
                    ref_txt = f"Reply to #{ref.message_id}"
                body_parts.append(f'<div class="reply">{html.escape(ref_txt)}</div>')

            text_content = (getattr(msg, "content", None) or "").strip()
            if text_content:
                body_parts.append(f'<div class="txt">{html.escape(text_content)}</div>')

            for emb in getattr(msg, "embeds", []) or []:
                emb_title = (getattr(emb, "title", None) or "").strip()
                emb_desc = (getattr(emb, "description", None) or "").strip()
                emb_fields = getattr(emb, "fields", None) or []
                emb_chunks: List[str] = []
                if emb_title:
                    emb_chunks.append(f'<div class="emb-t">{html.escape(emb_title)}</div>')
                if emb_desc:
                    emb_chunks.append(f'<div class="txt">{html.escape(emb_desc[:1000])}</div>')
                for fld in emb_fields[:10]:
                    fname = str(getattr(fld, "name", "") or "").strip()
                    fval = str(getattr(fld, "value", "") or "").strip()
                    if fname or fval:
                        emb_chunks.append(
                            f'<div class="emb-f"><b>{html.escape(fname)}:</b> {html.escape(fval[:500])}</div>'
                        )
                if emb_chunks:
                    body_parts.append(f'<div class="emb">{"".join(emb_chunks)}</div>')

            att_parts: List[str] = []
            for att in getattr(msg, "attachments", []) or []:
                safe_url = _safe_http_url(getattr(att, "url", None))
                if not safe_url:
                    continue
                fname = html.escape(str(getattr(att, "filename", None) or safe_url.rsplit("/", 1)[-1] or "attachment"))
                esc_url = html.escape(safe_url, quote=True)
                att_parts.append(
                    f'<a class="att-link" href="{esc_url}" target="_blank" rel="noopener noreferrer">{fname}</a>'
                )
                if _is_image_attachment(att):
                    att_parts.append(
                        f'<a href="{esc_url}" target="_blank" rel="noopener noreferrer">'
                        f'<img class="att-img" src="{esc_url}" alt="{fname}" loading="lazy"></a>'
                    )
            if att_parts:
                body_parts.append(f'<div class="atts">{"".join(att_parts)}</div>')

            stickers = [
                getattr(s, "name", None)
                for s in (getattr(msg, "stickers", []) or [])
                if getattr(s, "name", None)
            ]
            if stickers:
                sticker_pills = "".join(
                    f'<span class="pill">Sticker: {html.escape(str(s))}</span>' for s in stickers
                )
                body_parts.append(f"<div>{sticker_pills}</div>")

            poll_details = _extract_poll_details(getattr(msg, "poll", None))
            if poll_details:
                q_text, ans_list = poll_details
                ans_li = "".join(
                    f"<li>{html.escape(opt)}" + (f" ({votes} votes)" if votes is not None else "") + "</li>"
                    for opt, votes in ans_list
                )
                body_parts.append(
                    f'<div class="poll"><b>Poll: {html.escape(q_text)}</b><ul>{ans_li}</ul></div>'
                )

            if not body_parts:
                comp_texts = _extract_component_text(getattr(msg, "components", None))
                if comp_texts:
                    joined = "\n".join(comp_texts)[:2000]
                    body_parts.append(f'<div class="txt">{html.escape(joined)}</div>')
                else:
                    body_parts.append('<div class="sys">[Components V2 / System Message]</div>')

            author_meta = f"{html.escape(author_name)}"
            if author_id is not None:
                author_meta += f' <span class="ts">({html.escape(str(author_id))})</span>'

            msg_html = (
                f'<div class="msg">{avatar_html}<div class="bd">'
                f'<div class="mhdr"><span class="auth">{author_meta}</span>{badge_html}'
                f'<span class="ts">{html.escape(ts)}</span></div>'
                f'{"".join(body_parts)}</div></div>\n'
            )
            msg_bytes = len(msg_html.encode("utf-8"))
            if total_bytes + msg_bytes + reserve_bytes > safe_cap:
                chunks.append(trunc_html)
                total_bytes += len(trunc_html.encode("utf-8"))
                break
            chunks.append(msg_html)
            total_bytes += msg_bytes

    chunks.append(footer_html)
    return "".join(chunks).encode("utf-8")


class TicketCreateModal(ui.Modal):
    """Modal shown before opening a ticket (after any category/subcategory selection)."""

    def __init__(
        self,
        cog: "TicketsCog",
        lang: str,
        *,
        category: str = "",
        subcategory: str = "",
        initial_topic: str = "",
        form_fields: Optional[List[dict]] = None,
    ):
        cat_path = format_category_path(category, subcategory)
        modal_title = cat_path if cat_path else get_string("tickets.create_modal.title", lang)
        super().__init__(title=modal_title[:45])
        self.cog = cog
        self.category = category
        self.subcategory = subcategory
        self._custom_inputs: List[Tuple[str, ui.TextInput]] = []
        self.topic_input: Optional[ui.TextInput] = None

        normalized_fields = list(form_fields or [])[:MAX_FORM_FIELDS]
        if normalized_fields:
            for idx, field in enumerate(normalized_fields):
                lbl = str(field.get("label") or "").strip()[:45]
                if not lbl:
                    continue
                style = (
                    discord.TextStyle.paragraph
                    if field.get("style") == "paragraph"
                    else discord.TextStyle.short
                )
                default_val = (initial_topic or "")[:200] if idx == 0 and initial_topic else None
                inp = ui.TextInput(
                    label=lbl,
                    placeholder=(str(field.get("placeholder") or "")[:100] or None),
                    style=style,
                    default=default_val,
                    required=bool(field.get("required", True)),
                    max_length=500 if style == discord.TextStyle.paragraph else 200,
                )
                self._custom_inputs.append((lbl, inp))
                self.add_item(inp)

        if not self._custom_inputs:
            self.topic_input = ui.TextInput(
                label=get_string("tickets.create_modal.topic_label", lang)[:45],
                placeholder=get_string("tickets.create_modal.topic_placeholder", lang)[:100],
                style=discord.TextStyle.paragraph,
                default=(initial_topic or "")[:200],
                required=False,
                max_length=200,
            )
            self.add_item(self.topic_input)

    async def on_submit(self, interaction: discord.Interaction):
        if self._custom_inputs:
            form_answers = [
                {"label": lbl, "value": inp.value.strip()}
                for lbl, inp in self._custom_inputs
                if inp.value.strip()
            ]
            summary = " • ".join(f"{a['label']}: {a['value']}" for a in form_answers)[:200]
            await self.cog.create_ticket_for_user(
                interaction,
                topic=summary,
                category=self.category,
                subcategory=self.subcategory,
                form_answers=form_answers,
            )
            return

        await self.cog.create_ticket_for_user(
            interaction,
            topic=(self.topic_input.value.strip() if self.topic_input is not None else ""),
            category=self.category,
            subcategory=self.subcategory,
        )


class TicketCategoryPickerView(ui.LayoutView):
    """Ephemeral 2-step category & sub-category selector shown before TicketCreateModal."""

    def __init__(
        self,
        cog: "TicketsCog",
        categories: List[dict],
        user: discord.abc.User,
        lang: str,
        *,
        initial_topic: str = "",
    ):
        super().__init__(timeout=300)
        self.cog = cog
        self.categories = list(categories or [])
        self.user = user
        self.lang = lang
        self.initial_topic = initial_topic
        self.selected_category: Optional[dict] = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user.id:
            lang = await resolve_locale(interaction)
            await interaction.response.send_message(
                view=template.error(
                    get_string("tickets.error_title", lang),
                    get_string("tickets.picker.not_owner", lang),
                ),
                ephemeral=True,
            )
            return False
        return True

    async def build(self) -> None:
        lang = self.lang
        items: List[Any] = []
        if self.selected_category is None:
            items.append(ui.TextDisplay(content=f"# {get_string('tickets.picker.title', lang)}"))
            items.append(ui.TextDisplay(content=get_string("tickets.picker.subtitle", lang)))

            options = []
            for cat in self.categories[:MAX_CATEGORIES]:
                subs = cat.get("subcategories") or []
                desc = (cat.get("description") or "").strip()
                if not desc and subs:
                    desc = ", ".join(s["name"] for s in subs[:5])
                options.append(
                    discord.SelectOption(
                        label=cat["name"][:100],
                        value=cat["id"][:100],
                        description=desc[:100] if desc else None,
                    )
                )

            cat_select = ui.Select(
                placeholder=get_string("tickets.picker.category_placeholder", lang)[:100],
                min_values=1,
                max_values=1,
                options=options,
            )

            async def _on_cat_select(interaction: discord.Interaction):
                chosen_id = cat_select.values[0]
                chosen = next((c for c in self.categories if c["id"] == chosen_id), None)
                if chosen is None:
                    return
                subs = chosen.get("subcategories") or []
                if not subs:
                    await interaction.response.send_modal(
                        TicketCreateModal(
                            self.cog,
                            self.lang,
                            category=chosen["name"],
                            subcategory="",
                            initial_topic=self.initial_topic,
                            form_fields=list(chosen.get("form_fields") or []),
                        )
                    )
                    return
                self.selected_category = chosen
                await _defer_if_needed(interaction)
                await self.build()
                await _edit_interaction_view(interaction, self)

            cat_select.callback = _on_cat_select
            items.append(ui.ActionRow(cat_select))
            has_any_subs = any(bool(c.get("subcategories")) for c in self.categories)
            footer = get_string("tickets.picker.footer", lang, step=1, total=2 if has_any_subs else 1)
        else:
            cat = self.selected_category
            items.append(
                ui.TextDisplay(
                    content=f"# {get_string('tickets.picker.sub_title', lang, category=cat['name'])}"
                )
            )
            items.append(
                ui.TextDisplay(
                    content=get_string("tickets.picker.sub_subtitle", lang, category=cat["name"])
                )
            )

            sub_options = []
            for sub in (cat.get("subcategories") or [])[:MAX_SUBCATEGORIES]:
                s_desc = (sub.get("description") or "").strip()
                sub_options.append(
                    discord.SelectOption(
                        label=sub["name"][:100],
                        value=sub["id"][:100],
                        description=s_desc[:100] if s_desc else None,
                    )
                )

            sub_select = ui.Select(
                placeholder=get_string("tickets.picker.sub_placeholder", lang)[:100],
                min_values=1,
                max_values=1,
                options=sub_options,
            )

            async def _on_sub_select(interaction: discord.Interaction):
                chosen_sub_id = sub_select.values[0]
                chosen_sub = next(
                    (s for s in (cat.get("subcategories") or []) if s["id"] == chosen_sub_id),
                    None,
                )
                sub_name = chosen_sub["name"] if chosen_sub else ""
                sub_fields = list((chosen_sub or {}).get("form_fields") or []) or list(
                    cat.get("form_fields") or []
                )
                await interaction.response.send_modal(
                    TicketCreateModal(
                        self.cog,
                        self.lang,
                        category=cat["name"],
                        subcategory=sub_name,
                        initial_topic=self.initial_topic,
                        form_fields=sub_fields,
                    )
                )

            sub_select.callback = _on_sub_select
            items.append(ui.ActionRow(sub_select))

            back_btn = ui.Button(
                label=get_string("tickets.picker.btn_back", lang)[:80],
                style=discord.ButtonStyle.secondary,
            )

            async def _on_back(interaction: discord.Interaction):
                await _defer_if_needed(interaction)
                self.selected_category = None
                await self.build()
                await _edit_interaction_view(interaction, self)

            back_btn.callback = _on_back
            items.append(ui.ActionRow(back_btn))
            footer = get_string("tickets.picker.footer", lang, step=2, total=2)

        template.populate_panel(self, items, accent_colour=discord.Colour.blurple(), footer=footer)


class TicketCloseModal(ui.Modal):
    """Modal shown when someone clicks Close Ticket inside a ticket thread."""

    def __init__(self, cog: "TicketsCog", lang: str, control_message: Optional[discord.Message] = None):
        super().__init__(title=get_string("tickets.close_modal.title", lang)[:45])
        self.cog = cog
        self.control_message = control_message
        self.reason_input = ui.TextInput(
            label=get_string("tickets.close_modal.reason_label", lang)[:45],
            placeholder=get_string("tickets.close_modal.reason_placeholder", lang)[:100],
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=300,
        )
        self.add_item(self.reason_input)

    async def on_submit(self, interaction: discord.Interaction):
        await self.cog.close_ticket_in_thread(
            interaction,
            reason=self.reason_input.value.strip(),
            control_message=self.control_message,
        )


class TicketTransferView(ui.LayoutView):
    """Ephemeral staff selector to transfer a ticket to a member or escalate to a role."""

    def __init__(
        self,
        cog: "TicketsCog",
        user: discord.abc.User,
        thread: discord.Thread,
        lang: str,
        control_message: Optional[discord.Message] = None,
    ):
        super().__init__(timeout=180)
        self.cog = cog
        self.user = user
        self.thread = thread
        self.lang = lang
        self.control_message = control_message

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user.id:
            lang = await resolve_locale(interaction)
            await interaction.response.send_message(
                view=template.error(
                    get_string("tickets.error_title", lang),
                    get_string("tickets.picker.not_owner", lang),
                ),
                ephemeral=True,
            )
            return False
        return True

    async def build(self) -> None:
        lang = self.lang
        user_select = ui.UserSelect(
            placeholder=get_string("tickets.transfer_user_placeholder", lang)[:100],
            min_values=1,
            max_values=1,
        )

        async def _on_user_pick(interaction: discord.Interaction):
            chosen = user_select.values[0] if user_select.values else None
            await self.cog.transfer_ticket_in_thread(
                interaction,
                target_member=chosen,
                control_message=self.control_message,
                thread=self.thread,
                edit_picker=True,
            )

        user_select.callback = _on_user_pick

        role_select = ui.RoleSelect(
            placeholder=get_string("tickets.transfer_role_placeholder", lang)[:100],
            min_values=1,
            max_values=1,
        )

        async def _on_role_pick(interaction: discord.Interaction):
            chosen = role_select.values[0] if role_select.values else None
            await self.cog.transfer_ticket_in_thread(
                interaction,
                target_role=chosen,
                control_message=self.control_message,
                thread=self.thread,
                edit_picker=True,
            )

        role_select.callback = _on_role_pick

        items: List[Any] = [
            ui.TextDisplay(content=f"# {get_string('tickets.transfer_title', lang)}"),
            ui.TextDisplay(content=get_string("tickets.transfer_subtitle", lang)),
            ui.ActionRow(user_select),
            ui.ActionRow(role_select),
        ]
        template.populate_panel(self, items, accent_colour=discord.Colour.blurple())


class TicketRatingCommentModal(ui.Modal):
    """Modal opened from DM receipt allowing opener to attach an optional written feedback comment."""

    def __init__(
        self,
        cog: "TicketsCog",
        ticket_id: int,
        lang: str,
        dm_message: Optional[discord.Message] = None,
    ):
        super().__init__(title=get_string("tickets.rating.comment_modal_title", lang)[:45])
        self.cog = cog
        self.ticket_id = int(ticket_id)
        self.lang = lang
        self.dm_message = dm_message
        self.comment_input = ui.TextInput(
            label=get_string("tickets.rating.comment_label", lang)[:45],
            placeholder=get_string("tickets.rating.comment_placeholder", lang)[:100],
            style=discord.TextStyle.paragraph,
            required=True,
            max_length=500,
        )
        self.add_item(self.comment_input)

    async def on_submit(self, interaction: discord.Interaction):
        await self.cog.submit_rating_comment(
            interaction,
            self.ticket_id,
            self.comment_input.value.strip(),
            dm_message=self.dm_message,
        )


class TicketQueueView(ui.LayoutView):
    """Interactive paginated ticket queue for /ticket list."""

    def __init__(
        self,
        bot: commands.Bot,
        guild: discord.Guild,
        user: discord.abc.User,
        initial_filter: str = "active",
    ):
        super().__init__(timeout=300)
        self.bot = bot
        self.guild = guild
        self.user = user
        self.filter_status = (
            initial_filter
            if initial_filter in ("active", "open", "claimed", "closed", "all")
            else "active"
        )
        self.page = 0
        self.per_page = 8

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user.id:
            lang = await resolve_locale(interaction)
            await interaction.response.send_message(
                view=template.error(
                    get_string("tickets.error_title", lang),
                    get_string("tickets.dashboard.not_menu_owner", lang),
                ),
                ephemeral=True,
            )
            return False
        return True

    async def build(self) -> None:
        lang = await resolve_locale(self.user)
        rows = await db.list_tickets(self.guild.id, status=self.filter_status, limit=100)
        total = len(rows)
        total_pages = max(1, (total + self.per_page - 1) // self.per_page)
        self.page = max(0, min(self.page, total_pages - 1))
        page_rows = rows[self.page * self.per_page : (self.page + 1) * self.per_page]

        filter_keys = ("active", "open", "claimed", "closed", "all")
        filter_label = get_string(f"tickets.queue.filter_{self.filter_status}", lang)
        title = get_string("tickets.queue.title", lang, server=self.guild.name)
        subtitle = get_string(
            "tickets.queue.subtitle",
            lang,
            filter=filter_label,
            count=total,
        )

        items: List[Any] = [
            ui.TextDisplay(content=f"# {title}\n{subtitle}"),
            ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
        ]

        if not page_rows:
            items.append(ui.TextDisplay(content=get_string("tickets.queue.empty", lang)))
        else:
            lines: List[str] = []
            for row in page_rows:
                num = int(row.get("ticket_number", 0))
                tid = row.get("thread_id")
                thread_ref = f"<#{int(tid)}>" if tid else "`deleted`"
                opener_ref = f"<@{int(row.get('user_id', 0))}>"
                st = str(row.get("status") or "open")
                if st == "claimed" and row.get("claimed_by"):
                    st_str = get_string("tickets.status_claimed", lang, staff=f"<@{int(row['claimed_by'])}>")
                elif st == "closed":
                    st_str = get_string("tickets.status_closed", lang)
                else:
                    st_str = get_string("tickets.status_open", lang)
                cat_path = format_category_path(row.get("category") or "", row.get("subcategory") or "")
                cat_part = f" • `{cat_path}`" if cat_path else ""
                created = row.get("created_at")
                ts_part = ""
                if isinstance(created, datetime.datetime):
                    cdt = created if created.tzinfo else created.replace(tzinfo=datetime.timezone.utc)
                    ts_part = f" • <t:{int(cdt.timestamp())}:R>"
                lines.append(
                    get_string(
                        "tickets.queue.row",
                        lang,
                        number=num,
                        thread=thread_ref,
                        status=st_str,
                        opener=opener_ref,
                        category=cat_part,
                        when=ts_part,
                    )
                )
            items.append(ui.TextDisplay(content="\n".join(lines)[:1800]))

        filter_options = [
            discord.SelectOption(
                label=get_string(f"tickets.queue.filter_{fk}", lang)[:100],
                value=fk,
                default=(fk == self.filter_status),
            )
            for fk in filter_keys
        ]
        filter_select = ui.Select(
            placeholder=get_string("tickets.queue.filter_placeholder", lang)[:100],
            min_values=1,
            max_values=1,
            options=filter_options,
        )

        async def _on_filter(interaction: discord.Interaction):
            await _defer_if_needed(interaction)
            self.filter_status = filter_select.values[0]
            self.page = 0
            await self.build()
            await _edit_interaction_view(interaction, self)

        filter_select.callback = _on_filter
        items.append(ui.ActionRow(filter_select))

        prev_btn = ui.Button(
            label=get_string("tickets.queue.btn_prev", lang)[:80],
            style=discord.ButtonStyle.secondary,
            disabled=(self.page <= 0),
        )

        async def _prev(interaction: discord.Interaction):
            await _defer_if_needed(interaction)
            self.page = max(0, self.page - 1)
            await self.build()
            await _edit_interaction_view(interaction, self)

        prev_btn.callback = _prev

        refresh_btn = ui.Button(
            label=get_string("tickets.queue.btn_refresh", lang)[:80],
            style=discord.ButtonStyle.primary,
        )

        async def _refresh(interaction: discord.Interaction):
            await _defer_if_needed(interaction)
            await self.build()
            await _edit_interaction_view(interaction, self)

        refresh_btn.callback = _refresh

        next_btn = ui.Button(
            label=get_string("tickets.queue.btn_next", lang)[:80],
            style=discord.ButtonStyle.secondary,
            disabled=(self.page >= total_pages - 1),
        )

        async def _next(interaction: discord.Interaction):
            await _defer_if_needed(interaction)
            self.page = min(total_pages - 1, self.page + 1)
            await self.build()
            await _edit_interaction_view(interaction, self)

        next_btn.callback = _next
        items.append(ui.ActionRow(prev_btn, refresh_btn, next_btn))

        footer = get_string(
            "tickets.queue.footer",
            lang,
            page=self.page + 1,
            total_pages=total_pages,
            count=total,
        )
        template.populate_panel(self, items, accent_colour=discord.Colour.blurple(), footer=footer)


class TicketSnippetModal(ui.Modal):
    """Modal to create or edit a staff canned-response snippet."""

    def __init__(
        self,
        manager_view: "TicketSnippetsView",
        lang: str,
        existing_snippet: Optional[dict] = None,
    ):
        title_key = (
            "tickets.snippets.modal_edit_title"
            if existing_snippet is not None
            else "tickets.snippets.modal_add_title"
        )
        super().__init__(title=get_string(title_key, lang)[:45])
        self.manager_view = manager_view
        self.lang = lang
        self.existing_name = existing_snippet.get("name") if existing_snippet else None

        self.name_input = ui.TextInput(
            label=get_string("tickets.snippets.modal_name_label", lang)[:45],
            placeholder=get_string("tickets.snippets.modal_name_placeholder", lang)[:100],
            default=((existing_snippet or {}).get("name") or "")[:32],
            required=True,
            max_length=32,
        )
        self.title_input = ui.TextInput(
            label=get_string("tickets.snippets.modal_title_label", lang)[:45],
            placeholder=get_string("tickets.snippets.modal_title_placeholder", lang)[:100],
            default=((existing_snippet or {}).get("title") or "")[:100],
            required=False,
            max_length=100,
        )
        self.content_input = ui.TextInput(
            label=get_string("tickets.snippets.modal_content_label", lang)[:45],
            placeholder=get_string("tickets.snippets.modal_content_placeholder", lang)[:100],
            style=discord.TextStyle.paragraph,
            default=((existing_snippet or {}).get("content") or "")[:1800],
            required=True,
            max_length=1800,
        )
        self.add_item(self.name_input)
        self.add_item(self.title_input)
        self.add_item(self.content_input)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            clean_name = normalize_snippet_name(self.name_input.value)
        except ValueError as exc:
            return await interaction.response.send_message(
                view=template.error(
                    get_string("tickets.error_title", self.lang),
                    get_string("tickets.snippets.invalid_name", self.lang, error=str(exc)),
                ),
                ephemeral=True,
            )

        await _defer_if_needed(interaction)
        existing_list = await db.list_ticket_snippets(self.manager_view.guild.id)
        if (
            self.existing_name is None
            and len(existing_list) >= MAX_SNIPPETS
            and not any(s.get("name") == clean_name for s in existing_list)
        ):
            return await interaction.followup.send(
                view=template.error(
                    get_string("tickets.error_title", self.lang),
                    get_string("tickets.snippets.max_reached", self.lang, max_snippets=MAX_SNIPPETS),
                ),
                ephemeral=True,
            )

        clean_title = self.title_input.value.strip()[:100]
        clean_content = self.content_input.value.strip()[:1800]
        await db.save_ticket_snippet(
            self.manager_view.guild.id,
            clean_name,
            clean_title,
            clean_content,
            created_by=interaction.user.id,
        )
        if self.existing_name and self.existing_name != clean_name:
            await db.delete_ticket_snippet(self.manager_view.guild.id, self.existing_name)

        self.manager_view.selected_name = clean_name
        await self.manager_view.build()
        await _edit_interaction_view(interaction, self.manager_view)


class TicketSnippetsView(ui.LayoutView):
    """Interactive Components V2 manager for server staff canned responses (snippets)."""

    def __init__(
        self,
        guild: discord.Guild,
        user: discord.abc.User,
        parent_view: Optional["TicketConfigView"] = None,
    ):
        super().__init__(timeout=900)
        self.guild = guild
        self.user = user
        self.parent_view = parent_view
        self.selected_name: Optional[str] = None
        self._cached_snippets: Dict[str, dict] = {}

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.parent_view is not None:
            return await self.parent_view.interaction_check(interaction)
        if interaction.user.id != self.user.id:
            lang = await resolve_locale(interaction)
            await interaction.response.send_message(
                view=template.error(
                    get_string("tickets.error_title", lang),
                    get_string("tickets.dashboard.not_menu_owner", lang),
                ),
                ephemeral=True,
            )
            return False
        if not interaction.user.guild_permissions.manage_guild:
            lang = await resolve_locale(interaction)
            await interaction.response.send_message(
                view=template.error(
                    get_string("tickets.error_title", lang),
                    get_string("tickets.missing_user_perms", lang),
                ),
                ephemeral=True,
            )
            return False
        if not db.enabled:
            lang = await resolve_locale(interaction)
            await interaction.response.send_message(
                view=template.error(
                    get_string("tickets.error_title", lang),
                    get_string("tickets.db_unavailable", lang),
                ),
                ephemeral=True,
            )
            return False
        return True

    async def build(self) -> None:
        lang, raw_snippets = await asyncio.gather(
            resolve_locale(self.user),
            db.list_ticket_snippets(self.guild.id),
        )
        snippets = raw_snippets[:MAX_SNIPPETS]
        self._cached_snippets = {s["name"]: s for s in snippets if s.get("name")}

        title = get_string("tickets.snippets.manager_title", lang, server=self.guild.name)
        subtitle = get_string(
            "tickets.snippets.manager_subtitle",
            lang,
            count=len(snippets),
            max_snippets=MAX_SNIPPETS,
        )
        items: List[Any] = [
            ui.TextDisplay(content=f"# {title}\n{subtitle}"),
            ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
        ]

        selected_snip = None
        if not snippets:
            self.selected_name = None
            items.append(ui.TextDisplay(content=get_string("tickets.snippets.empty", lang)))
        else:
            if not self.selected_name or not any(s.get("name") == self.selected_name for s in snippets):
                self.selected_name = snippets[0]["name"]
            selected_snip = next((s for s in snippets if s.get("name") == self.selected_name), snippets[0])

            options = []
            for s in snippets:
                s_title = (s.get("title") or "").strip()
                desc = s_title or (s.get("content") or "")[:95]
                options.append(
                    discord.SelectOption(
                        label=f"/{s['name']}"[:100],
                        value=s["name"][:100],
                        description=desc[:100] if desc else None,
                        default=(s["name"] == self.selected_name),
                    )
                )

            snip_select = ui.Select(
                placeholder=get_string("tickets.snippets.select_placeholder", lang)[:100],
                min_values=1,
                max_values=1,
                options=options,
            )

            async def _on_select(interaction: discord.Interaction):
                await _defer_if_needed(interaction)
                self.selected_name = snip_select.values[0]
                await self.build()
                await _edit_interaction_view(interaction, self)

            snip_select.callback = _on_select
            items.append(ui.ActionRow(snip_select))

            preview_title = (selected_snip.get("title") or "").strip() or selected_snip["name"]
            preview_body = (selected_snip.get("content") or "").strip()
            if len(preview_body) > 500:
                preview_body = preview_body[:497] + "..."
            items.append(
                ui.TextDisplay(
                    content=get_string(
                        "tickets.snippets.preview",
                        lang,
                        name=selected_snip["name"],
                        title=preview_title,
                        content=preview_body,
                    )
                )
            )

        add_btn = ui.Button(
            label=get_string("tickets.snippets.btn_add", lang)[:80],
            style=discord.ButtonStyle.primary,
            disabled=(len(snippets) >= MAX_SNIPPETS),
        )

        async def _add_cb(interaction: discord.Interaction):
            await interaction.response.send_modal(TicketSnippetModal(self, lang))

        add_btn.callback = _add_cb

        edit_btn = ui.Button(
            label=get_string("tickets.snippets.btn_edit", lang)[:80],
            style=discord.ButtonStyle.secondary,
            disabled=(selected_snip is None),
        )

        async def _edit_cb(interaction: discord.Interaction):
            if not self.selected_name:
                return
            curr = self._cached_snippets.get(self.selected_name)
            if curr is None:
                curr = await db.get_ticket_snippet(self.guild.id, self.selected_name)
            if curr is None:
                await _defer_if_needed(interaction)
                await self.build()
                return await _edit_interaction_view(interaction, self)
            await interaction.response.send_modal(TicketSnippetModal(self, lang, existing_snippet=curr))

        edit_btn.callback = _edit_cb

        del_btn = ui.Button(
            label=get_string("tickets.snippets.btn_delete", lang)[:80],
            style=discord.ButtonStyle.danger,
            disabled=(selected_snip is None),
        )

        async def _del_cb(interaction: discord.Interaction):
            await _defer_if_needed(interaction)
            if self.selected_name:
                await db.delete_ticket_snippet(self.guild.id, self.selected_name)
                self.selected_name = None
            await self.build()
            await _edit_interaction_view(interaction, self)

        del_btn.callback = _del_cb

        action_buttons = [add_btn, edit_btn, del_btn]
        if self.parent_view is not None:
            back_btn = ui.Button(
                label=get_string("tickets.snippets.btn_back", lang)[:80],
                style=discord.ButtonStyle.secondary,
            )

            async def _back_cb(interaction: discord.Interaction):
                await _defer_if_needed(interaction)
                await self.parent_view.build()
                await _edit_interaction_view(interaction, self.parent_view)

            back_btn.callback = _back_cb
            action_buttons.append(back_btn)

        items.append(ui.ActionRow(*action_buttons))
        footer = get_string("tickets.snippets.footer", lang, count=len(snippets), max_snippets=MAX_SNIPPETS)
        template.populate_panel(self, items, accent_colour=discord.Colour.blurple(), footer=footer)


class TicketSnippetPickerView(ui.LayoutView):
    """Ephemeral staff snippet selector opened from the Snippets button inside a ticket thread."""

    def __init__(
        self,
        cog: "TicketsCog",
        user: discord.abc.User,
        thread: discord.Thread,
        snippets: List[dict],
        lang: str,
    ):
        super().__init__(timeout=180)
        self.cog = cog
        self.user = user
        self.thread = thread
        self.snippets = list(snippets[:MAX_SNIPPETS])
        self.lang = lang

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user.id:
            lang = await resolve_locale(interaction)
            await interaction.response.send_message(
                view=template.error(
                    get_string("tickets.error_title", lang),
                    get_string("tickets.picker.not_owner", lang),
                ),
                ephemeral=True,
            )
            return False
        return True

    async def build(self) -> None:
        lang = self.lang
        options = []
        for s in self.snippets[:MAX_SNIPPETS]:
            s_title = (s.get("title") or "").strip() or s["name"]
            desc = (s.get("content") or "")[:95]
            options.append(
                discord.SelectOption(
                    label=f"{s['name']} — {s_title}"[:100],
                    value=s["name"][:100],
                    description=desc[:100] if desc else None,
                )
            )
        picker = ui.Select(
            placeholder=get_string("tickets.snippets.picker_placeholder", lang)[:100],
            min_values=1,
            max_values=1,
            options=options,
        )

        async def _on_pick(interaction: discord.Interaction):
            chosen_name = picker.values[0]
            await self.cog.send_snippet_to_thread(
                interaction,
                chosen_name,
                thread=self.thread,
                edit_picker=True,
            )

        picker.callback = _on_pick
        items: List[Any] = [
            ui.TextDisplay(content=f"# {get_string('tickets.snippets.picker_title', lang)}"),
            ui.TextDisplay(content=get_string("tickets.snippets.picker_subtitle", lang)),
            ui.ActionRow(picker),
        ]
        template.populate_panel(self, items, accent_colour=discord.Colour.blurple())


# ==================== INTERACTIVE CONFIGURATION DASHBOARD ====================


class TicketPanelTextModal(ui.Modal):
    """Modal to customize the ticket panel title, description, and Open button label."""

    def __init__(self, parent_view: "TicketConfigView", cfg: dict, lang: str):
        super().__init__(title=get_string("tickets.dashboard.modals.panel_text_title", lang)[:45])
        self.parent_view = parent_view
        self.lang = lang
        self.title_input = ui.TextInput(
            label=get_string("tickets.dashboard.modals.panel_title_label", lang)[:45],
            placeholder=get_string("tickets.dashboard.modals.panel_title_placeholder", lang)[:100],
            default=(cfg.get("panel_title") or "")[:100],
            required=False,
            max_length=100,
        )
        self.desc_input = ui.TextInput(
            label=get_string("tickets.dashboard.modals.panel_desc_label", lang)[:45],
            placeholder=get_string("tickets.dashboard.modals.panel_desc_placeholder", lang)[:100],
            style=discord.TextStyle.paragraph,
            default=(cfg.get("panel_description") or "")[:1000],
            required=False,
            max_length=1000,
        )
        self.button_input = ui.TextInput(
            label=get_string("tickets.dashboard.modals.button_label_label", lang)[:45],
            placeholder=get_string("tickets.dashboard.modals.button_label_placeholder", lang)[:100],
            default=(cfg.get("button_label") or "")[:80],
            required=False,
            max_length=80,
        )
        self.footer_input = ui.TextInput(
            label=get_string("tickets.dashboard.modals.panel_footer_label", lang)[:45],
            placeholder=get_string("tickets.dashboard.modals.panel_footer_placeholder", lang)[:100],
            default=(cfg.get("panel_footer") or "")[:200],
            required=False,
            max_length=200,
        )
        self.add_item(self.title_input)
        self.add_item(self.desc_input)
        self.add_item(self.button_input)
        self.add_item(self.footer_input)

    async def on_submit(self, interaction: discord.Interaction):
        await _defer_if_needed(interaction)
        guild = self.parent_view.guild
        cfg = await db.get_ticket_config(guild.id) or default_ticket_config(guild.id)
        cfg["panel_title"] = self.title_input.value.strip()[:100]
        cfg["panel_description"] = self.desc_input.value.strip()[:1000]
        cfg["button_label"] = self.button_input.value.strip()[:80]
        footer_val = self.footer_input.value.strip()[:200]
        cfg["panel_footer"] = footer_val
        if footer_val:
            cfg["panel_footer_enabled"] = True
        saved = await db.save_ticket_config(guild.id, cfg) or cfg
        if saved.get("enabled") and saved.get("panel_channel_id") and saved.get("panel_message_id"):
            try:
                await post_or_update_ticket_panel(self.parent_view.bot, guild, saved, repost=False)
            except (PermissionError, ValueError, discord.Forbidden, discord.HTTPException):
                pass
        await self.parent_view.build()
        await _edit_interaction_view(interaction, self.parent_view)


class TicketWelcomeModal(ui.Modal):
    """Modal to customize the welcome message posted inside newly created ticket threads."""

    def __init__(self, parent_view: "TicketConfigView", cfg: dict, lang: str):
        super().__init__(title=get_string("tickets.dashboard.modals.welcome_title", lang)[:45])
        self.parent_view = parent_view
        self.lang = lang
        self.welcome_input = ui.TextInput(
            label=get_string("tickets.dashboard.modals.welcome_label", lang)[:45],
            placeholder=get_string("tickets.dashboard.modals.welcome_placeholder", lang)[:100],
            style=discord.TextStyle.paragraph,
            default=(cfg.get("welcome_message") or "")[:1500],
            required=False,
            max_length=1500,
        )
        self.add_item(self.welcome_input)

    async def on_submit(self, interaction: discord.Interaction):
        await _defer_if_needed(interaction)
        guild = self.parent_view.guild
        cfg = await db.get_ticket_config(guild.id) or default_ticket_config(guild.id)
        cfg["welcome_message"] = self.welcome_input.value.strip()[:1500]
        await db.save_ticket_config(guild.id, cfg)
        await self.parent_view.build()
        await _edit_interaction_view(interaction, self.parent_view)


class TicketLimitsModal(ui.Modal):
    """Modal to adjust per-user cap, per-guild cap, and cooldown seconds."""

    def __init__(self, parent_view: "TicketConfigView", cfg: dict, lang: str):
        super().__init__(title=get_string("tickets.dashboard.modals.limits_title", lang)[:45])
        self.parent_view = parent_view
        self.lang = lang
        self.max_user_input = ui.TextInput(
            label=get_string("tickets.dashboard.modals.max_user_label", lang)[:45],
            default=str(cfg.get("max_open_per_user", DEFAULT_MAX_OPEN_PER_USER)),
            required=True,
            max_length=4,
        )
        self.max_guild_input = ui.TextInput(
            label=get_string("tickets.dashboard.modals.max_guild_label", lang)[:45],
            default=str(cfg.get("max_open_per_guild", DEFAULT_MAX_OPEN_PER_GUILD)),
            required=True,
            max_length=4,
        )
        self.cooldown_input = ui.TextInput(
            label=get_string("tickets.dashboard.modals.cooldown_label", lang)[:45],
            default=str(cfg.get("cooldown_seconds", DEFAULT_COOLDOWN_SECONDS)),
            required=True,
            max_length=6,
        )
        self.add_item(self.max_user_input)
        self.add_item(self.max_guild_input)
        self.add_item(self.cooldown_input)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            max_user = int(self.max_user_input.value.strip())
            max_guild = int(self.max_guild_input.value.strip())
            cooldown = int(self.cooldown_input.value.strip())
        except ValueError:
            return await interaction.response.send_message(
                view=template.error(
                    get_string("tickets.error_title", self.lang),
                    get_string("tickets.dashboard.limits.invalid_limits", self.lang),
                ),
                ephemeral=True,
            )

        if (
            max_user < 1
            or max_user > MAX_USER_LIMIT
            or max_guild < 1
            or max_guild > MAX_GUILD_LIMIT
            or cooldown < 0
            or cooldown > MAX_COOLDOWN_SECONDS
        ):
            return await interaction.response.send_message(
                view=template.error(
                    get_string("tickets.error_title", self.lang),
                    get_string("tickets.dashboard.limits.invalid_limits", self.lang),
                ),
                ephemeral=True,
            )

        await _defer_if_needed(interaction)
        guild = self.parent_view.guild
        cfg = await db.get_ticket_config(guild.id) or default_ticket_config(guild.id)
        cfg["max_open_per_user"] = max_user
        cfg["max_open_per_guild"] = max_guild
        cfg["cooldown_seconds"] = cooldown
        await db.save_ticket_config(guild.id, cfg)
        await self.parent_view.build()
        await _edit_interaction_view(interaction, self.parent_view)


class TicketCategoryModal(ui.Modal):
    """Modal to add or edit a ticket category and its comma/newline-separated sub-categories."""

    def __init__(
        self,
        parent_view: "TicketConfigView",
        lang: str,
        existing_cat: Optional[dict] = None,
    ):
        title_key = (
            "tickets.dashboard.modals.category_edit_title"
            if existing_cat
            else "tickets.dashboard.modals.category_add_title"
        )
        super().__init__(title=get_string(title_key, lang)[:45])
        self.parent_view = parent_view
        self.lang = lang
        self.existing_id = existing_cat.get("id") if existing_cat else None

        existing_subs = ", ".join(
            s["name"] for s in ((existing_cat or {}).get("subcategories") or [])
        )
        self.name_input = ui.TextInput(
            label=get_string("tickets.dashboard.modals.category_name_label", lang)[:45],
            placeholder=get_string("tickets.dashboard.modals.category_name_placeholder", lang)[:100],
            default=((existing_cat or {}).get("name") or "")[:80],
            required=True,
            max_length=80,
        )
        self.desc_input = ui.TextInput(
            label=get_string("tickets.dashboard.modals.category_desc_label", lang)[:45],
            placeholder=get_string("tickets.dashboard.modals.category_desc_placeholder", lang)[:100],
            default=((existing_cat or {}).get("description") or "")[:100],
            required=False,
            max_length=100,
        )
        self.subs_input = ui.TextInput(
            label=get_string("tickets.dashboard.modals.category_subs_label", lang)[:45],
            placeholder=get_string("tickets.dashboard.modals.category_subs_placeholder", lang)[:100],
            style=discord.TextStyle.paragraph,
            default=existing_subs[:1000],
            required=False,
            max_length=1000,
        )
        self.add_item(self.name_input)
        self.add_item(self.desc_input)
        self.add_item(self.subs_input)

    async def on_submit(self, interaction: discord.Interaction):
        await _defer_if_needed(interaction)
        guild = self.parent_view.guild
        cfg = await db.get_ticket_config(guild.id) or default_ticket_config(guild.id)
        categories = list(cfg.get("categories") or [])

        existing_cat = next(
            (c for c in categories if self.existing_id and c.get("id") == self.existing_id),
            None,
        )
        old_subs_by_name = {
            (s.get("name") or "").strip().lower(): s
            for s in ((existing_cat or {}).get("subcategories") or [])
        }
        parsed_sub_names = [
            s.strip()
            for s in re.split(r"[\n,]+", self.subs_input.value or "")
            if s.strip()
        ]
        sub_entries: List[dict] = []
        for sname in parsed_sub_names:
            prev_sub = old_subs_by_name.get(sname.lower(), {})
            sub_entries.append(
                {
                    "name": sname,
                    "description": prev_sub.get("description", ""),
                    "support_role_ids": list(prev_sub.get("support_role_ids") or []),
                    "form_fields": list(prev_sub.get("form_fields") or []),
                }
            )

        raw_entry = {
            "name": self.name_input.value.strip(),
            "description": self.desc_input.value.strip(),
            "support_role_ids": list((existing_cat or {}).get("support_role_ids") or []),
            "form_fields": list((existing_cat or {}).get("form_fields") or []),
            "subcategories": sub_entries,
        }
        updated_list: List[dict] = []
        replaced = False
        target_idx = -1
        for cat in categories:
            if self.existing_id and cat.get("id") == self.existing_id and not replaced:
                target_idx = len(updated_list)
                updated_list.append(raw_entry)
                replaced = True
            else:
                updated_list.append(cat)
        if not replaced:
            target_idx = len(updated_list)
            updated_list.append(raw_entry)

        try:
            normalized = normalize_ticket_categories(updated_list)
        except ValueError as exc:
            return await interaction.followup.send(
                view=template.error(
                    get_string("tickets.error_title", self.lang),
                    get_string("tickets.dashboard.categories.invalid_category", self.lang, error=str(exc)),
                ),
                ephemeral=True,
            )

        cfg["categories"] = normalized
        await db.save_ticket_config(guild.id, cfg)
        if 0 <= target_idx < len(normalized):
            self.parent_view.selected_category_id = normalized[target_idx]["id"]
            self.parent_view.selected_subcategory_id = None
        await self.parent_view.build()
        await _edit_interaction_view(interaction, self.parent_view)


class TicketSingleFormFieldModal(ui.Modal):
    """Simple 2-field modal to add or rename one custom ticket form question (no special syntax)."""

    def __init__(
        self,
        builder_view: "TicketFormFieldsView",
        lang: str,
        *,
        field_index: Optional[int] = None,
        existing_field: Optional[dict] = None,
    ):
        title_key = (
            "tickets.dashboard.form_builder.modal_edit_title"
            if existing_field is not None
            else "tickets.dashboard.form_builder.modal_add_title"
        )
        super().__init__(title=get_string(title_key, lang)[:45])
        self.builder_view = builder_view
        self.lang = lang
        self.field_index = field_index
        self.label_input = ui.TextInput(
            label=get_string("tickets.dashboard.form_builder.modal_label_title", lang)[:45],
            placeholder=get_string("tickets.dashboard.form_builder.modal_label_placeholder", lang)[:100],
            default=((existing_field or {}).get("label") or "")[:45],
            required=True,
            max_length=45,
        )
        self.placeholder_input = ui.TextInput(
            label=get_string("tickets.dashboard.form_builder.modal_hint_title", lang)[:45],
            placeholder=get_string("tickets.dashboard.form_builder.modal_hint_placeholder", lang)[:100],
            default=((existing_field or {}).get("placeholder") or "")[:100],
            required=False,
            max_length=100,
        )
        self.add_item(self.label_input)
        self.add_item(self.placeholder_input)

    async def on_submit(self, interaction: discord.Interaction):
        await _defer_if_needed(interaction)
        label_val = self.label_input.value.strip()[:45]
        hint_val = self.placeholder_input.value.strip()[:100]
        _, _, _, _, target, _, fields = await self.builder_view._load_and_locate()
        if target is None:
            await self.builder_view.parent_view.build()
            return await _edit_interaction_view(interaction, self.builder_view.parent_view)

        updated_fields = list(fields)
        if self.field_index is not None and 0 <= self.field_index < len(updated_fields):
            curr = dict(updated_fields[self.field_index])
            curr["label"] = label_val
            curr["placeholder"] = hint_val
            updated_fields[self.field_index] = curr
            self.builder_view.selected_index = self.field_index
        else:
            if len(updated_fields) >= MAX_FORM_FIELDS:
                return await interaction.followup.send(
                    view=template.error(
                        get_string("tickets.error_title", self.lang),
                        get_string("tickets.dashboard.form_builder.max_reached", self.lang, max_fields=MAX_FORM_FIELDS),
                    ),
                    ephemeral=True,
                )
            updated_fields.append(
                {
                    "label": label_val,
                    "placeholder": hint_val,
                    "required": True,
                    "style": "short",
                }
            )
            self.builder_view.selected_index = len(updated_fields) - 1

        await self.builder_view._save_fields(updated_fields)
        await self.builder_view.build()
        await _edit_interaction_view(interaction, self.builder_view)


class TicketFormFieldsView(ui.LayoutView):
    """Interactive Components V2 builder to add, toggle, reorder, and delete up to 4 custom form fields."""

    def __init__(
        self,
        parent_view: "TicketConfigView",
        category_id: str,
        subcategory_id: Optional[str] = None,
    ):
        super().__init__(timeout=900)
        self.parent_view = parent_view
        self.guild = parent_view.guild
        self.user = parent_view.user
        self.category_id = category_id
        self.subcategory_id = subcategory_id
        self.selected_index: int = 0
        self._cached_fields: List[dict] = []

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self.parent_view.interaction_check(interaction)

    async def _load_and_locate(self):
        cfg = await db.get_ticket_config(self.guild.id) or default_ticket_config(self.guild.id)
        categories = list(cfg.get("categories") or [])
        cat = next((c for c in categories if c.get("id") == self.category_id), None)
        if cat is None:
            return cfg, categories, None, None, None, "", []
        sub = (
            next((s for s in (cat.get("subcategories") or []) if s.get("id") == self.subcategory_id), None)
            if self.subcategory_id
            else None
        )
        target = sub if sub is not None else cat
        target_label = f"{cat['name']} › {sub['name']}" if sub is not None else cat["name"]
        fields = list(target.get("form_fields") or [])[:MAX_FORM_FIELDS]
        return cfg, categories, cat, sub, target, target_label, fields

    async def _save_fields(self, new_fields: List[dict]) -> None:
        cfg, categories, cat, sub, target, _, _ = await self._load_and_locate()
        if target is None:
            return
        target["form_fields"] = normalize_form_fields(new_fields)
        cfg["categories"] = normalize_ticket_categories(categories)
        await db.save_ticket_config(self.guild.id, cfg)

    async def build(self) -> None:
        lang, (_, _, _, _, target, target_label, fields) = await asyncio.gather(
            resolve_locale(self.user),
            self._load_and_locate(),
        )
        self._cached_fields = list(fields)

        title = get_string("tickets.dashboard.form_builder.title", lang, target=target_label or "Category")
        subtitle = get_string(
            "tickets.dashboard.form_builder.subtitle",
            lang,
            count=len(fields),
            max_fields=MAX_FORM_FIELDS,
        )
        items: List[Any] = [
            ui.TextDisplay(content=f"# {title}\n{subtitle}"),
            ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
        ]

        if not fields:
            self.selected_index = 0
            items.append(ui.TextDisplay(content=get_string("tickets.dashboard.form_builder.empty", lang)))
        else:
            self.selected_index = max(0, min(self.selected_index, len(fields) - 1))
            list_lines: List[str] = []
            options: List[discord.SelectOption] = []
            for idx, field in enumerate(fields):
                req_txt = get_string(
                    "tickets.dashboard.form_builder.req_on"
                    if field.get("required", True)
                    else "tickets.dashboard.form_builder.req_off",
                    lang,
                )
                style_txt = get_string(
                    "tickets.dashboard.form_builder.style_paragraph"
                    if field.get("style") == "paragraph"
                    else "tickets.dashboard.form_builder.style_short",
                    lang,
                )
                marker = "-> " if idx == self.selected_index else ""
                list_lines.append(
                    marker
                    + get_string(
                        "tickets.dashboard.form_builder.field_line",
                        lang,
                        idx=idx + 1,
                        label=field["label"],
                        req=req_txt,
                        style=style_txt,
                    )
                )
                hint = (field.get("placeholder") or "").strip()
                if hint:
                    list_lines.append(
                        get_string("tickets.dashboard.form_builder.field_hint_line", lang, placeholder=hint)
                    )
                options.append(
                    discord.SelectOption(
                        label=f"{idx + 1}. {field['label']}"[:100],
                        value=str(idx),
                        description=f"{req_txt} • {style_txt}"[:100],
                        default=(idx == self.selected_index),
                    )
                )

            items.append(ui.TextDisplay(content="\n".join(list_lines)[:1800]))

            field_select = ui.Select(
                placeholder=get_string("tickets.dashboard.form_builder.select_placeholder", lang)[:100],
                min_values=1,
                max_values=1,
                options=options,
            )

            async def _on_select_field(interaction: discord.Interaction):
                await _defer_if_needed(interaction)
                self.selected_index = int(field_select.values[0])
                await self.build()
                await _edit_interaction_view(interaction, self)

            field_select.callback = _on_select_field
            items.append(ui.ActionRow(field_select))

            active_field = fields[self.selected_index]
            is_req = bool(active_field.get("required", True))
            is_para = active_field.get("style") == "paragraph"

            req_btn = ui.Button(
                label=get_string(
                    "tickets.dashboard.form_builder.btn_required_on"
                    if is_req
                    else "tickets.dashboard.form_builder.btn_required_off",
                    lang,
                )[:80],
                style=discord.ButtonStyle.success if is_req else discord.ButtonStyle.secondary,
            )

            async def _toggle_req(interaction: discord.Interaction):
                await _defer_if_needed(interaction)
                _, _, _, _, _, _, latest_fields = await self._load_and_locate()
                if not latest_fields:
                    await self.build()
                    return await _edit_interaction_view(interaction, self)
                idx = max(0, min(self.selected_index, len(latest_fields) - 1))
                latest_fields[idx]["required"] = not bool(latest_fields[idx].get("required", True))
                await self._save_fields(latest_fields)
                await self.build()
                await _edit_interaction_view(interaction, self)

            req_btn.callback = _toggle_req

            style_btn = ui.Button(
                label=get_string(
                    "tickets.dashboard.form_builder.btn_style_paragraph"
                    if is_para
                    else "tickets.dashboard.form_builder.btn_style_short",
                    lang,
                )[:80],
                style=discord.ButtonStyle.primary if is_para else discord.ButtonStyle.secondary,
            )

            async def _toggle_style(interaction: discord.Interaction):
                await _defer_if_needed(interaction)
                _, _, _, _, _, _, latest_fields = await self._load_and_locate()
                if not latest_fields:
                    await self.build()
                    return await _edit_interaction_view(interaction, self)
                idx = max(0, min(self.selected_index, len(latest_fields) - 1))
                latest_fields[idx]["style"] = (
                    "short" if latest_fields[idx].get("style") == "paragraph" else "paragraph"
                )
                await self._save_fields(latest_fields)
                await self.build()
                await _edit_interaction_view(interaction, self)

            style_btn.callback = _toggle_style

            up_btn = ui.Button(
                label=get_string("tickets.dashboard.form_builder.btn_up", lang)[:80],
                style=discord.ButtonStyle.secondary,
                disabled=(self.selected_index == 0),
            )

            async def _move_up(interaction: discord.Interaction):
                await _defer_if_needed(interaction)
                _, _, _, _, _, _, latest_fields = await self._load_and_locate()
                idx = self.selected_index
                if 1 <= idx < len(latest_fields):
                    latest_fields[idx - 1], latest_fields[idx] = latest_fields[idx], latest_fields[idx - 1]
                    self.selected_index = idx - 1
                    await self._save_fields(latest_fields)
                await self.build()
                await _edit_interaction_view(interaction, self)

            up_btn.callback = _move_up

            down_btn = ui.Button(
                label=get_string("tickets.dashboard.form_builder.btn_down", lang)[:80],
                style=discord.ButtonStyle.secondary,
                disabled=(self.selected_index >= len(fields) - 1),
            )

            async def _move_down(interaction: discord.Interaction):
                await _defer_if_needed(interaction)
                _, _, _, _, _, _, latest_fields = await self._load_and_locate()
                idx = self.selected_index
                if 0 <= idx < len(latest_fields) - 1:
                    latest_fields[idx], latest_fields[idx + 1] = latest_fields[idx + 1], latest_fields[idx]
                    self.selected_index = idx + 1
                    await self._save_fields(latest_fields)
                await self.build()
                await _edit_interaction_view(interaction, self)

            down_btn.callback = _move_down
            items.append(ui.ActionRow(req_btn, style_btn, up_btn, down_btn))

        add_btn = ui.Button(
            label=get_string("tickets.dashboard.form_builder.btn_add", lang)[:80],
            style=discord.ButtonStyle.primary,
            disabled=(len(fields) >= MAX_FORM_FIELDS or target is None),
        )

        async def _add_field(interaction: discord.Interaction):
            await interaction.response.send_modal(TicketSingleFormFieldModal(self, lang))

        add_btn.callback = _add_field

        edit_btn = ui.Button(
            label=get_string("tickets.dashboard.form_builder.btn_edit", lang)[:80],
            style=discord.ButtonStyle.secondary,
            disabled=(not fields),
        )

        async def _edit_field(interaction: discord.Interaction):
            latest_fields = self._cached_fields
            if not latest_fields:
                return
            idx = max(0, min(self.selected_index, len(latest_fields) - 1))
            await interaction.response.send_modal(
                TicketSingleFormFieldModal(
                    self,
                    lang,
                    field_index=idx,
                    existing_field=latest_fields[idx],
                )
            )

        edit_btn.callback = _edit_field

        del_btn = ui.Button(
            label=get_string("tickets.dashboard.form_builder.btn_delete", lang)[:80],
            style=discord.ButtonStyle.danger,
            disabled=(not fields),
        )

        async def _del_field(interaction: discord.Interaction):
            await _defer_if_needed(interaction)
            _, _, _, _, _, _, latest_fields = await self._load_and_locate()
            if latest_fields and 0 <= self.selected_index < len(latest_fields):
                latest_fields.pop(self.selected_index)
                self.selected_index = max(0, min(self.selected_index, len(latest_fields) - 1))
                await self._save_fields(latest_fields)
            await self.build()
            await _edit_interaction_view(interaction, self)

        del_btn.callback = _del_field

        clear_btn = ui.Button(
            label=get_string("tickets.dashboard.form_builder.btn_clear", lang)[:80],
            style=discord.ButtonStyle.secondary,
            disabled=(not fields),
        )

        async def _clear_fields(interaction: discord.Interaction):
            await _defer_if_needed(interaction)
            self.selected_index = 0
            await self._save_fields([])
            await self.build()
            await _edit_interaction_view(interaction, self)

        clear_btn.callback = _clear_fields

        back_btn = ui.Button(
            label=get_string("tickets.dashboard.form_builder.btn_back", lang)[:80],
            style=discord.ButtonStyle.secondary,
        )

        async def _go_back(interaction: discord.Interaction):
            await _defer_if_needed(interaction)
            await self.parent_view.build()
            await _edit_interaction_view(interaction, self.parent_view)

        back_btn.callback = _go_back

        items.append(ui.ActionRow(add_btn, edit_btn, del_btn, clear_btn, back_btn))

        footer = get_string(
            "tickets.dashboard.form_builder.footer",
            lang,
            count=len(fields),
            max_fields=MAX_FORM_FIELDS,
        )
        template.populate_panel(self, items, accent_colour=discord.Colour.blurple(), footer=footer)


class TicketAutoCloseModal(ui.Modal):
    """Modal to configure inactivity warning hours and auto-close hours."""

    def __init__(self, parent_view: "TicketConfigView", cfg: dict, lang: str):
        super().__init__(title=get_string("tickets.dashboard.modals.autoclose_title", lang)[:45])
        self.parent_view = parent_view
        self.lang = lang
        self.warn_input = ui.TextInput(
            label=get_string("tickets.dashboard.modals.warn_hours_label", lang)[:45],
            default=str(cfg.get("inactivity_warn_hours", DEFAULT_INACTIVITY_WARN_HOURS)),
            required=True,
            max_length=4,
        )
        self.close_input = ui.TextInput(
            label=get_string("tickets.dashboard.modals.close_hours_label", lang)[:45],
            default=str(cfg.get("inactivity_close_hours", DEFAULT_INACTIVITY_CLOSE_HOURS)),
            required=True,
            max_length=4,
        )
        self.add_item(self.warn_input)
        self.add_item(self.close_input)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            warn_h = int(self.warn_input.value.strip())
            close_h = int(self.close_input.value.strip())
        except ValueError:
            return await interaction.response.send_message(
                view=template.error(
                    get_string("tickets.error_title", self.lang),
                    get_string("tickets.dashboard.limits.invalid_autoclose", self.lang),
                ),
                ephemeral=True,
            )

        if (
            warn_h < 1
            or warn_h > MAX_INACTIVITY_WARN_HOURS
            or close_h < 2
            or close_h > MAX_INACTIVITY_CLOSE_HOURS
            or close_h <= warn_h
        ):
            return await interaction.response.send_message(
                view=template.error(
                    get_string("tickets.error_title", self.lang),
                    get_string("tickets.dashboard.limits.invalid_autoclose", self.lang),
                ),
                ephemeral=True,
            )

        await _defer_if_needed(interaction)
        guild = self.parent_view.guild
        cfg = await db.get_ticket_config(guild.id) or default_ticket_config(guild.id)
        cfg["inactivity_warn_hours"] = warn_h
        cfg["inactivity_close_hours"] = close_h
        await db.save_ticket_config(guild.id, cfg)
        await self.parent_view.build()
        await _edit_interaction_view(interaction, self.parent_view)


class TicketConfigView(ui.LayoutView):
    """Interactive Components V2 dashboard for setting up and configuring private-thread tickets."""

    def __init__(
        self,
        bot: commands.Bot,
        server_settings: Any,
        guild: discord.Guild,
        user: discord.abc.User,
        page: int = 0,
    ):
        super().__init__(timeout=900)
        self.bot = bot
        self.server_settings = server_settings
        self.guild = guild
        self.user = user
        self.page = max(0, min(3, int(page)))
        self.total_pages = 4
        self.selected_category_id: Optional[str] = None
        self.selected_subcategory_id: Optional[str] = None
        self._cached_cfg: Optional[dict] = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user.id:
            lang = await resolve_locale(interaction)
            await interaction.response.send_message(
                view=template.error(
                    get_string("tickets.error_title", lang),
                    get_string("tickets.dashboard.not_menu_owner", lang),
                ),
                ephemeral=True,
            )
            return False
        if not interaction.user.guild_permissions.manage_guild:
            lang = await resolve_locale(interaction)
            await interaction.response.send_message(
                view=template.error(
                    get_string("tickets.error_title", lang),
                    get_string("tickets.missing_user_perms", lang),
                ),
                ephemeral=True,
            )
            return False
        if not db.enabled:
            lang = await resolve_locale(interaction)
            await interaction.response.send_message(
                view=template.error(
                    get_string("tickets.error_title", lang),
                    get_string("tickets.db_unavailable", lang),
                ),
                ephemeral=True,
            )
            return False
        return True

    async def _refresh_dashboard_message(self, interaction: discord.Interaction) -> None:
        await self.build()
        if not interaction.response.is_done():
            await interaction.response.edit_message(view=self)
        elif interaction.message is not None and hasattr(interaction.followup, "edit_message"):
            try:
                await interaction.followup.edit_message(interaction.message.id, view=self)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                await interaction.edit_original_response(view=self)
        else:
            await interaction.edit_original_response(view=self)

    def _build_tab_navigation_row(self, lang: str) -> ui.ActionRow:
        tab_keys = (
            "tickets.dashboard.tabs.setup",
            "tickets.dashboard.tabs.categories",
            "tickets.dashboard.tabs.messages",
            "tickets.dashboard.tabs.limits",
        )
        buttons = []
        for idx, tkey in enumerate(tab_keys):
            btn = ui.Button(
                label=get_string(tkey, lang)[:80],
                style=discord.ButtonStyle.primary if self.page == idx else discord.ButtonStyle.secondary,
                disabled=(self.page == idx),
            )

            async def _switch_tab(interaction: discord.Interaction, target: int = idx):
                await _defer_if_needed(interaction)
                self.page = target
                await self.build()
                await _edit_interaction_view(interaction, self)

            btn.callback = _switch_tab
            buttons.append(btn)
        return ui.ActionRow(*buttons)

    async def build(self) -> None:
        lang, raw_cfg, open_count = await asyncio.gather(
            resolve_locale(self.user),
            db.get_ticket_config(self.guild.id),
            db.count_open_tickets_for_guild(self.guild.id),
        )
        cfg = raw_cfg or default_ticket_config(self.guild.id)
        self._cached_cfg = cfg
        enabled = bool(cfg.get("enabled", False))

        toggle_btn = ui.Button(
            label=get_string(
                "tickets.dashboard.on_short" if enabled else "tickets.dashboard.off_short",
                lang,
            )[:80],
            style=discord.ButtonStyle.success if enabled else discord.ButtonStyle.secondary,
        )

        async def _toggle_master(interaction: discord.Interaction):
            await _defer_if_needed(interaction)
            latest = await db.get_ticket_config(self.guild.id) or default_ticket_config(self.guild.id)
            latest["enabled"] = not bool(latest.get("enabled", False))
            await db.save_ticket_config(self.guild.id, latest)
            await self.build()
            await _edit_interaction_view(interaction, self)

        toggle_btn.callback = _toggle_master

        none_txt = get_string("tickets.none", lang)
        panel_ch_id = cfg.get("panel_channel_id")
        panel_ch_label = f"<#{int(panel_ch_id)}>" if panel_ch_id else none_txt
        status_label = get_string(
            "tickets.dashboard.status_on" if enabled else "tickets.dashboard.status_off",
            lang,
        )
        subtitle = get_string(
            "tickets.dashboard.subtitle",
            lang,
            status=status_label,
            open_count=open_count,
            max_guild=cfg.get("max_open_per_guild", DEFAULT_MAX_OPEN_PER_GUILD),
            panel_channel=panel_ch_label,
        )

        title_section = ui.Section(
            ui.TextDisplay(
                content=f"# <a:ticket:1586144456405426369> {get_string('tickets.dashboard.title', lang)}\n{subtitle}"
            ),
            accessory=toggle_btn,
        )

        items: List[Any] = [
            title_section,
            ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            self._build_tab_navigation_row(lang),
            ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
        ]

        if self.page == 0:
            self._build_tab_setup(items, cfg, lang)
        elif self.page == 1:
            self._build_tab_categories(items, cfg, lang)
        elif self.page == 2:
            self._build_tab_messages(items, cfg, lang)
        else:
            self._build_tab_limits(items, cfg, open_count, lang)

        footer = get_string(
            "tickets.dashboard.footer",
            lang,
            page=self.page + 1,
            total=self.total_pages,
        )
        if not enabled:
            accent = discord.Colour.red()
        elif cfg.get("panel_message_id") and cfg.get("panel_channel_id"):
            accent = discord.Colour.green()
        else:
            accent = discord.Colour.gold()

        template.populate_panel(self, items, accent_colour=accent, footer=footer)

    def _build_tab_setup(self, items: List[Any], cfg: dict, lang: str) -> None:
        items.append(ui.TextDisplay(content=f"## {get_string('tickets.dashboard.setup.header', lang)}"))

        # 1. Panel channel selector
        items.append(
            ui.TextDisplay(content=f"**{get_string('tickets.dashboard.setup.panel_channel_label', lang)}**")
        )
        panel_cid = cfg.get("panel_channel_id")
        panel_select = ui.ChannelSelect(
            placeholder=get_string("tickets.dashboard.setup.panel_channel_placeholder", lang)[:100],
            channel_types=[discord.ChannelType.text],
            min_values=0,
            max_values=1,
        )
        if panel_cid:
            panel_select.default_values = [discord.Object(id=int(panel_cid))]

        async def _panel_ch_cb(interaction: discord.Interaction):
            await _defer_if_needed(interaction)
            latest = await db.get_ticket_config(self.guild.id) or default_ticket_config(self.guild.id)
            new_cid = int(panel_select.values[0].id) if panel_select.values else None
            if new_cid != latest.get("panel_channel_id"):
                latest["panel_message_id"] = None
            latest["panel_channel_id"] = new_cid
            await db.save_ticket_config(self.guild.id, latest)
            await self.build()
            await _edit_interaction_view(interaction, self)

        panel_select.callback = _panel_ch_cb
        items.append(ui.ActionRow(panel_select))

        # Permission check on selected panel channel
        panel_ch = self.guild.get_channel(int(panel_cid)) if panel_cid and hasattr(self.guild, "get_channel") else None
        missing_perms = check_bot_ticket_permissions(panel_ch) if panel_ch is not None else []
        if missing_perms and panel_ch is not None:
            items.append(
                ui.TextDisplay(
                    content=get_string(
                        "tickets.dashboard.setup.missing_perms_warning",
                        lang,
                        channel=panel_ch.mention,
                        perms=", ".join(missing_perms),
                    )
                )
            )

        # 2. Support roles selector
        items.append(
            ui.TextDisplay(content=f"**{get_string('tickets.dashboard.setup.support_roles_label', lang)}**")
        )
        role_ids = [int(r) for r in (cfg.get("support_role_ids") or []) if int(r) != self.guild.id]
        role_select = ui.RoleSelect(
            placeholder=get_string("tickets.dashboard.setup.support_roles_placeholder", lang)[:100],
            min_values=0,
            max_values=10,
        )
        if role_ids:
            role_select.default_values = [discord.Object(id=rid) for rid in role_ids[:10]]

        async def _roles_cb(interaction: discord.Interaction):
            await _defer_if_needed(interaction)
            latest = await db.get_ticket_config(self.guild.id) or default_ticket_config(self.guild.id)
            latest["support_role_ids"] = [
                int(r.id) for r in role_select.values if int(r.id) != self.guild.id
            ]
            await db.save_ticket_config(self.guild.id, latest)
            await self.build()
            await _edit_interaction_view(interaction, self)

        role_select.callback = _roles_cb
        items.append(ui.ActionRow(role_select))

        # 2b. Silent auto-add server owner toggle
        auto_owner = bool(cfg.get("auto_add_owner", True))
        owner_btn = ui.Button(
            label=get_string(
                "tickets.dashboard.on_short" if auto_owner else "tickets.dashboard.off_short",
                lang,
            )[:80],
            style=discord.ButtonStyle.success if auto_owner else discord.ButtonStyle.secondary,
        )

        async def _owner_toggle_cb(interaction: discord.Interaction):
            await _defer_if_needed(interaction)
            latest = await db.get_ticket_config(self.guild.id) or default_ticket_config(self.guild.id)
            latest["auto_add_owner"] = not bool(latest.get("auto_add_owner", True))
            await db.save_ticket_config(self.guild.id, latest)
            await self.build()
            await _edit_interaction_view(interaction, self)

        owner_btn.callback = _owner_toggle_cb
        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('tickets.dashboard.setup.auto_add_owner_label', lang)}**\n"
                        f"-# {get_string('tickets.dashboard.setup.auto_add_owner_desc', lang)}"
                    )
                ),
                accessory=owner_btn,
            )
        )

        # 3. Transcript log channel selector
        items.append(
            ui.TextDisplay(content=f"**{get_string('tickets.dashboard.setup.log_channel_label', lang)}**")
        )
        log_cid = cfg.get("log_channel_id")
        log_select = ui.ChannelSelect(
            placeholder=get_string("tickets.dashboard.setup.log_channel_placeholder", lang)[:100],
            channel_types=[discord.ChannelType.text],
            min_values=0,
            max_values=1,
        )
        if log_cid:
            log_select.default_values = [discord.Object(id=int(log_cid))]

        async def _log_ch_cb(interaction: discord.Interaction):
            await _defer_if_needed(interaction)
            latest = await db.get_ticket_config(self.guild.id) or default_ticket_config(self.guild.id)
            latest["log_channel_id"] = int(log_select.values[0].id) if log_select.values else None
            await db.save_ticket_config(self.guild.id, latest)
            await self.build()
            await _edit_interaction_view(interaction, self)

        log_select.callback = _log_ch_cb
        items.append(ui.ActionRow(log_select))

        # 4. Panel status & Post / Update / Repost / Delete buttons
        has_panel = bool(panel_cid and cfg.get("panel_message_id"))
        if has_panel:
            jump_url = f"https://discord.com/channels/{self.guild.id}/{int(panel_cid)}/{int(cfg['panel_message_id'])}"
            items.append(
                ui.TextDisplay(
                    content=get_string("tickets.dashboard.setup.panel_status_posted", lang, jump_url=jump_url)
                )
            )
        else:
            items.append(
                ui.TextDisplay(content=get_string("tickets.dashboard.setup.panel_status_not_posted", lang))
            )

        can_post = bool(panel_cid) and not missing_perms

        post_btn = ui.Button(
            label=get_string(
                "tickets.dashboard.setup.btn_update_panel"
                if has_panel
                else "tickets.dashboard.setup.btn_post_panel",
                lang,
            )[:80],
            style=discord.ButtonStyle.primary,
            disabled=not can_post,
        )

        async def _post_cb(interaction: discord.Interaction):
            await interaction.response.defer()
            latest = await db.get_ticket_config(self.guild.id) or default_ticket_config(self.guild.id)
            target_cid = latest.get("panel_channel_id")
            if not target_cid:
                return await interaction.followup.send(
                    view=template.error(
                        get_string("tickets.error_title", lang),
                        get_string("tickets.invalid_channel", lang),
                    ),
                    ephemeral=True,
                )
            try:
                res = await apply_ticket_setup(
                    self.bot,
                    self.guild,
                    {"enabled": True, "panel_channel_id": int(target_cid)},
                    post_panel=True,
                    repost_panel=False,
                )
            except (PermissionError, ValueError, discord.Forbidden, discord.HTTPException) as exc:
                return await interaction.followup.send(
                    view=template.error(
                        get_string("tickets.error_title", lang),
                        get_string(
                            "tickets.panel_send_failed",
                            lang,
                            channel=f"<#{int(target_cid)}>",
                            error=str(exc),
                        ),
                    ),
                    ephemeral=True,
                )
            await self._refresh_dashboard_message(interaction)
            await interaction.followup.send(
                view=template.success(
                    get_string("tickets.panel_posted_title", lang),
                    get_string(
                        "tickets.panel_posted_message",
                        lang,
                        channel=f"<#{int(res['config']['panel_channel_id'])}>",
                    ),
                ),
                ephemeral=True,
            )

        post_btn.callback = _post_cb

        repost_btn = ui.Button(
            label=get_string("tickets.dashboard.setup.btn_repost_panel", lang)[:80],
            style=discord.ButtonStyle.secondary,
            disabled=not (can_post and has_panel),
        )

        async def _repost_cb(interaction: discord.Interaction):
            await interaction.response.defer()
            latest = await db.get_ticket_config(self.guild.id) or default_ticket_config(self.guild.id)
            try:
                _, saved = await post_or_update_ticket_panel(self.bot, self.guild, latest, repost=True)
            except (PermissionError, ValueError, discord.Forbidden, discord.HTTPException) as exc:
                return await interaction.followup.send(
                    view=template.error(
                        get_string("tickets.error_title", lang),
                        get_string(
                            "tickets.panel_send_failed",
                            lang,
                            channel=f"<#{int(latest.get('panel_channel_id') or 0)}>",
                            error=str(exc),
                        ),
                    ),
                    ephemeral=True,
                )
            await self._refresh_dashboard_message(interaction)
            await interaction.followup.send(
                view=template.success(
                    get_string("tickets.panel_posted_title", lang),
                    get_string(
                        "tickets.panel_posted_message",
                        lang,
                        channel=f"<#{int(saved['panel_channel_id'])}>",
                    ),
                ),
                ephemeral=True,
            )

        repost_btn.callback = _repost_cb

        delete_btn = ui.Button(
            label=get_string("tickets.dashboard.setup.btn_delete_panel", lang)[:80],
            style=discord.ButtonStyle.danger,
            disabled=not has_panel,
        )

        async def _delete_cb(interaction: discord.Interaction):
            await interaction.response.defer()
            latest = await db.get_ticket_config(self.guild.id) or default_ticket_config(self.guild.id)
            cid = latest.get("panel_channel_id")
            mid = latest.get("panel_message_id")
            if cid and mid:
                ch = await _resolve_channel(self.guild, cid)
                if ch is not None and hasattr(ch, "fetch_message"):
                    try:
                        msg = await ch.fetch_message(int(mid))
                        await msg.delete()
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                        pass
            latest["panel_message_id"] = None
            await db.save_ticket_config(self.guild.id, latest)
            await self._refresh_dashboard_message(interaction)
            await interaction.followup.send(
                view=template.warning(
                    get_string("tickets.dashboard.setup.panel_deleted_title", lang),
                    get_string("tickets.dashboard.setup.panel_deleted_message", lang),
                ),
                ephemeral=True,
            )

        delete_btn.callback = _delete_cb

        items.append(ui.ActionRow(post_btn, repost_btn, delete_btn))

    def _build_tab_messages(self, items: List[Any], cfg: dict, lang: str) -> None:
        items.append(ui.TextDisplay(content=f"## {get_string('tickets.dashboard.messages.header', lang)}"))

        default_tag = get_string("tickets.dashboard.default_label", lang)
        title_val = (cfg.get("panel_title") or "").strip() or f"{get_string('tickets.default_panel_title', lang)} {default_tag}"
        btn_val = (cfg.get("button_label") or "").strip() or f"{get_string('tickets.default_button_label', lang)} {default_tag}"
        desc_raw = (cfg.get("panel_description") or "").strip()
        desc_val = desc_raw if desc_raw else f"{get_string('tickets.default_panel_description', lang)} {default_tag}"
        if len(desc_val) > 300:
            desc_val = desc_val[:297] + "..."
        footer_enabled = bool(cfg.get("panel_footer_enabled", True))
        footer_raw = (cfg.get("panel_footer") or "").strip()
        if not footer_enabled:
            footer_val = get_string("tickets.dashboard.messages.footer_removed", lang)
        elif footer_raw:
            footer_val = footer_raw
        else:
            footer_val = f"{get_string('tickets.default_panel_footer', lang)} {default_tag}"

        edit_panel_btn = ui.Button(
            label=get_string("tickets.dashboard.messages.btn_edit_panel", lang)[:80],
            style=discord.ButtonStyle.primary,
        )

        async def _edit_panel_cb(interaction: discord.Interaction):
            latest = self._cached_cfg or default_ticket_config(self.guild.id)
            await interaction.response.send_modal(TicketPanelTextModal(self, latest, lang))

        edit_panel_btn.callback = _edit_panel_cb
        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=get_string(
                        "tickets.dashboard.messages.preview_panel_label",
                        lang,
                        title=title_val,
                        button=btn_val,
                        footer=footer_val,
                        description=desc_val,
                    )
                ),
                accessory=edit_panel_btn,
            )
        )

        welcome_raw = (cfg.get("welcome_message") or "").strip()
        welcome_val = welcome_raw if welcome_raw else f"{get_string('tickets.default_welcome_message', lang)} {default_tag}"
        if len(welcome_val) > 300:
            welcome_val = welcome_val[:297] + "..."

        edit_welcome_btn = ui.Button(
            label=get_string("tickets.dashboard.messages.btn_edit_welcome", lang)[:80],
            style=discord.ButtonStyle.secondary,
        )

        async def _edit_welcome_cb(interaction: discord.Interaction):
            latest = self._cached_cfg or default_ticket_config(self.guild.id)
            await interaction.response.send_modal(TicketWelcomeModal(self, latest, lang))

        edit_welcome_btn.callback = _edit_welcome_cb
        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=get_string(
                        "tickets.dashboard.messages.preview_welcome_label",
                        lang,
                        welcome=welcome_val,
                    )
                ),
                accessory=edit_welcome_btn,
            )
        )

        reset_btn = ui.Button(
            label=get_string("tickets.dashboard.messages.btn_reset_texts", lang)[:80],
            style=discord.ButtonStyle.secondary,
        )

        async def _reset_cb(interaction: discord.Interaction):
            await interaction.response.defer()
            latest = await db.get_ticket_config(self.guild.id) or default_ticket_config(self.guild.id)
            latest["panel_title"] = ""
            latest["panel_description"] = ""
            latest["panel_footer"] = ""
            latest["panel_footer_enabled"] = True
            latest["button_label"] = ""
            latest["welcome_message"] = ""
            saved = await db.save_ticket_config(self.guild.id, latest) or latest
            if saved.get("enabled") and saved.get("panel_channel_id") and saved.get("panel_message_id"):
                try:
                    await post_or_update_ticket_panel(self.bot, self.guild, saved, repost=False)
                except (PermissionError, ValueError, discord.Forbidden, discord.HTTPException):
                    pass
            await self._refresh_dashboard_message(interaction)
            await interaction.followup.send(
                view=template.success(
                    get_string("tickets.dashboard.messages.texts_reset_title", lang),
                    get_string("tickets.dashboard.messages.texts_reset_message", lang),
                ),
                ephemeral=True,
            )

        reset_btn.callback = _reset_cb

        snippets_btn = ui.Button(
            label=get_string("tickets.dashboard.messages.btn_manage_snippets", lang)[:80],
            style=discord.ButtonStyle.primary,
        )

        async def _open_snippets_cb(interaction: discord.Interaction):
            await _defer_if_needed(interaction)
            mgr = TicketSnippetsView(self.guild, self.user, parent_view=self)
            await mgr.build()
            await _edit_interaction_view(interaction, mgr)

        snippets_btn.callback = _open_snippets_cb
        toggle_footer_btn = ui.Button(
            label=get_string(
                "tickets.dashboard.messages.btn_remove_footer"
                if footer_enabled
                else "tickets.dashboard.messages.btn_restore_footer",
                lang,
            )[:80],
            style=discord.ButtonStyle.secondary if footer_enabled else discord.ButtonStyle.success,
        )

        async def _toggle_footer_cb(interaction: discord.Interaction):
            await _defer_if_needed(interaction)
            latest = await db.get_ticket_config(self.guild.id) or default_ticket_config(self.guild.id)
            latest["panel_footer_enabled"] = not bool(latest.get("panel_footer_enabled", True))
            saved = await db.save_ticket_config(self.guild.id, latest) or latest
            if saved.get("enabled") and saved.get("panel_channel_id") and saved.get("panel_message_id"):
                try:
                    await post_or_update_ticket_panel(self.bot, self.guild, saved, repost=False)
                except (PermissionError, ValueError, discord.Forbidden, discord.HTTPException):
                    pass
            await self.build()
            await _edit_interaction_view(interaction, self)

        toggle_footer_btn.callback = _toggle_footer_cb
        items.append(ui.ActionRow(toggle_footer_btn, reset_btn, snippets_btn))

        # Transcript File Format toggle (.txt default vs .html optional)
        transcript_fmt = normalize_transcript_format(cfg.get("transcript_format"))
        fmt_btn = ui.Button(
            label=get_string(
                "tickets.dashboard.messages.transcript_format_html"
                if transcript_fmt == "html"
                else "tickets.dashboard.messages.transcript_format_txt",
                lang,
            )[:80],
            style=discord.ButtonStyle.primary if transcript_fmt == "html" else discord.ButtonStyle.secondary,
        )

        async def _fmt_toggle_cb(interaction: discord.Interaction):
            await _defer_if_needed(interaction)
            latest = await db.get_ticket_config(self.guild.id) or default_ticket_config(self.guild.id)
            cur = normalize_transcript_format(latest.get("transcript_format"))
            latest["transcript_format"] = "html" if cur == "txt" else "txt"
            await db.save_ticket_config(self.guild.id, latest)
            await self.build()
            await _edit_interaction_view(interaction, self)

        fmt_btn.callback = _fmt_toggle_cb
        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('tickets.dashboard.messages.transcript_format_label', lang)}**\n"
                        f"-# {get_string('tickets.dashboard.messages.transcript_format_desc', lang)}"
                    )
                ),
                accessory=fmt_btn,
            )
        )

        # DM Transcript toggle (OFF by default)
        dm_enabled = bool(cfg.get("dm_transcript_enabled", False))
        dm_btn = ui.Button(
            label=get_string(
                "tickets.dashboard.on_short" if dm_enabled else "tickets.dashboard.off_short",
                lang,
            )[:80],
            style=discord.ButtonStyle.success if dm_enabled else discord.ButtonStyle.secondary,
        )

        async def _dm_toggle_cb(interaction: discord.Interaction):
            await _defer_if_needed(interaction)
            latest = await db.get_ticket_config(self.guild.id) or default_ticket_config(self.guild.id)
            latest["dm_transcript_enabled"] = not bool(latest.get("dm_transcript_enabled", False))
            await db.save_ticket_config(self.guild.id, latest)
            await self.build()
            await _edit_interaction_view(interaction, self)

        dm_btn.callback = _dm_toggle_cb
        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('tickets.dashboard.messages.dm_transcript_label', lang)}**\n"
                        f"-# {get_string('tickets.dashboard.messages.dm_transcript_desc', lang)}"
                    )
                ),
                accessory=dm_btn,
            )
        )

        # 1-5 Star CSAT Rating toggle (OFF by default)
        rating_enabled = bool(cfg.get("rating_enabled", False))
        rating_btn = ui.Button(
            label=get_string(
                "tickets.dashboard.on_short" if rating_enabled else "tickets.dashboard.off_short",
                lang,
            )[:80],
            style=discord.ButtonStyle.success if rating_enabled else discord.ButtonStyle.secondary,
        )

        async def _rating_toggle_cb(interaction: discord.Interaction):
            await _defer_if_needed(interaction)
            latest = await db.get_ticket_config(self.guild.id) or default_ticket_config(self.guild.id)
            latest["rating_enabled"] = not bool(latest.get("rating_enabled", False))
            await db.save_ticket_config(self.guild.id, latest)
            await self.build()
            await _edit_interaction_view(interaction, self)

        rating_btn.callback = _rating_toggle_cb
        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('tickets.dashboard.messages.rating_label', lang)}**\n"
                        f"-# {get_string('tickets.dashboard.messages.rating_desc', lang)}"
                    )
                ),
                accessory=rating_btn,
            )
        )

        # Optional Rating Comment prompt toggle (ON by default when rating is active)
        comment_on = bool(cfg.get("rating_comment_enabled", True))
        comment_btn = ui.Button(
            label=get_string(
                "tickets.dashboard.on_short" if comment_on else "tickets.dashboard.off_short",
                lang,
            )[:80],
            style=discord.ButtonStyle.success if comment_on else discord.ButtonStyle.secondary,
        )

        async def _comment_toggle_cb(interaction: discord.Interaction):
            await _defer_if_needed(interaction)
            latest = await db.get_ticket_config(self.guild.id) or default_ticket_config(self.guild.id)
            latest["rating_comment_enabled"] = not bool(latest.get("rating_comment_enabled", True))
            await db.save_ticket_config(self.guild.id, latest)
            await self.build()
            await _edit_interaction_view(interaction, self)

        comment_btn.callback = _comment_toggle_cb
        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('tickets.dashboard.messages.rating_comment_label', lang)}**\n"
                        f"-# {get_string('tickets.dashboard.messages.rating_comment_desc', lang)}"
                    )
                ),
                accessory=comment_btn,
            )
        )

        # Post Rating Alerts in Log Channel toggle (ON by default when log channel + rating active)
        log_ratings_on = bool(cfg.get("log_ratings_enabled", True))
        log_ratings_btn = ui.Button(
            label=get_string(
                "tickets.dashboard.on_short" if log_ratings_on else "tickets.dashboard.off_short",
                lang,
            )[:80],
            style=discord.ButtonStyle.success if log_ratings_on else discord.ButtonStyle.secondary,
        )

        async def _log_ratings_toggle_cb(interaction: discord.Interaction):
            await _defer_if_needed(interaction)
            latest = await db.get_ticket_config(self.guild.id) or default_ticket_config(self.guild.id)
            latest["log_ratings_enabled"] = not bool(latest.get("log_ratings_enabled", True))
            await db.save_ticket_config(self.guild.id, latest)
            await self.build()
            await _edit_interaction_view(interaction, self)

        log_ratings_btn.callback = _log_ratings_toggle_cb
        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('tickets.dashboard.messages.log_ratings_label', lang)}**\n"
                        f"-# {get_string('tickets.dashboard.messages.log_ratings_desc', lang)}"
                    )
                ),
                accessory=log_ratings_btn,
            )
        )

    def _build_tab_categories(self, items: List[Any], cfg: dict, lang: str) -> None:
        items.append(ui.TextDisplay(content=f"## {get_string('tickets.dashboard.categories.header', lang)}"))
        categories = list(cfg.get("categories") or [])
        none_txt = get_string("tickets.none", lang)

        if not categories:
            self.selected_category_id = None
            self.selected_subcategory_id = None
            items.append(ui.TextDisplay(content=get_string("tickets.dashboard.categories.empty", lang)))
        else:
            if not self.selected_category_id or not any(c.get("id") == self.selected_category_id for c in categories):
                self.selected_category_id = categories[0].get("id")
                self.selected_subcategory_id = None

            lines = []
            for cat in categories[:MAX_CATEGORIES]:
                subs = [s["name"] for s in (cat.get("subcategories") or [])]
                if subs:
                    lines.append(
                        get_string(
                            "tickets.dashboard.categories.list_item",
                            lang,
                            name=cat["name"],
                            subs=", ".join(subs),
                        )
                    )
                else:
                    lines.append(
                        get_string(
                            "tickets.dashboard.categories.list_item_no_subs",
                            lang,
                            name=cat["name"],
                        )
                    )
            items.append(ui.TextDisplay(content="\n".join(lines)[:1800]))

            options = []
            for cat in categories[:MAX_CATEGORIES]:
                subs = [s["name"] for s in (cat.get("subcategories") or [])]
                desc = (cat.get("description") or "").strip() or (", ".join(subs) if subs else "")
                options.append(
                    discord.SelectOption(
                        label=cat["name"][:100],
                        value=cat["id"][:100],
                        description=desc[:100] if desc else None,
                        default=(cat["id"] == self.selected_category_id),
                    )
                )

            cat_select = ui.Select(
                placeholder=get_string("tickets.dashboard.categories.select_placeholder", lang)[:100],
                min_values=1,
                max_values=1,
                options=options,
            )

            async def _select_cat_cb(interaction: discord.Interaction):
                await _defer_if_needed(interaction)
                self.selected_category_id = cat_select.values[0]
                self.selected_subcategory_id = None
                await self.build()
                await _edit_interaction_view(interaction, self)

            cat_select.callback = _select_cat_cb
            items.append(ui.ActionRow(cat_select))

            selected = next((c for c in categories if c.get("id") == self.selected_category_id), categories[0])
            subs_list = list(selected.get("subcategories") or [])
            if self.selected_subcategory_id and not any(s.get("id") == self.selected_subcategory_id for s in subs_list):
                self.selected_subcategory_id = None

            selected_sub = next(
                (s for s in subs_list if s.get("id") == self.selected_subcategory_id),
                None,
            )

            if subs_list:
                target_options = [
                    discord.SelectOption(
                        label=get_string(
                            "tickets.dashboard.categories.target_category_default",
                            lang,
                            category=selected["name"],
                        )[:100],
                        value="__category__",
                        default=(selected_sub is None),
                    )
                ]
                for sub in subs_list[: MAX_SUBCATEGORIES - 1]:
                    target_options.append(
                        discord.SelectOption(
                            label=f"{selected['name']} › {sub['name']}"[:100],
                            value=sub["id"][:100],
                            default=(sub["id"] == self.selected_subcategory_id),
                        )
                    )

                target_select = ui.Select(
                    placeholder=get_string("tickets.dashboard.categories.target_placeholder", lang)[:100],
                    min_values=1,
                    max_values=1,
                    options=target_options,
                )

                async def _select_target_cb(interaction: discord.Interaction):
                    await _defer_if_needed(interaction)
                    val = target_select.values[0]
                    self.selected_subcategory_id = None if val == "__category__" else val
                    await self.build()
                    await _edit_interaction_view(interaction, self)

                target_select.callback = _select_target_cb
                items.append(ui.ActionRow(target_select))

            active_target = selected_sub if selected_sub is not None else selected
            target_label = (
                f"{selected['name']} › {selected_sub['name']}"
                if selected_sub is not None
                else selected["name"]
            )
            subs_str = ", ".join(s["name"] for s in subs_list) or none_txt
            desc_str = (selected.get("description") or "").strip() or none_txt
            target_roles = [
                int(r) for r in (active_target.get("support_role_ids") or []) if int(r) != self.guild.id
            ]
            roles_str = (
                " ".join(f"<@&{rid}>" for rid in target_roles)
                if target_roles
                else get_string("tickets.dashboard.categories.inherits_default", lang)
            )
            target_fields = list(active_target.get("form_fields") or [])
            fields_str = (
                ", ".join(f["label"] for f in target_fields)
                if target_fields
                else get_string("tickets.dashboard.categories.default_topic_prompt", lang)
            )
            items.append(
                ui.TextDisplay(
                    content=get_string(
                        "tickets.dashboard.categories.selected_preview",
                        lang,
                        name=target_label,
                        desc=desc_str,
                        subs=subs_str,
                        roles=roles_str,
                        fields=fields_str,
                    )
                )
            )

            items.append(
                ui.TextDisplay(
                    content=f"**{get_string('tickets.dashboard.categories.roles_label', lang, target=target_label)}**"
                )
            )
            cat_role_select = ui.RoleSelect(
                placeholder=get_string("tickets.dashboard.categories.roles_placeholder", lang)[:100],
                min_values=0,
                max_values=10,
            )
            if target_roles:
                cat_role_select.default_values = [discord.Object(id=rid) for rid in target_roles[:10]]

            async def _cat_roles_cb(interaction: discord.Interaction):
                await _defer_if_needed(interaction)
                latest = await db.get_ticket_config(self.guild.id) or default_ticket_config(self.guild.id)
                cats = list(latest.get("categories") or [])
                picked_ids = [
                    int(r.id) for r in cat_role_select.values if int(r.id) != self.guild.id
                ]
                for c in cats:
                    if c.get("id") != self.selected_category_id:
                        continue
                    if self.selected_subcategory_id:
                        for s in c.get("subcategories") or []:
                            if s.get("id") == self.selected_subcategory_id:
                                s["support_role_ids"] = picked_ids
                                break
                    else:
                        c["support_role_ids"] = picked_ids
                    break
                latest["categories"] = normalize_ticket_categories(cats)
                await db.save_ticket_config(self.guild.id, latest)
                await self.build()
                await _edit_interaction_view(interaction, self)

            cat_role_select.callback = _cat_roles_cb
            items.append(ui.ActionRow(cat_role_select))

        selected_cat = (
            next((c for c in categories if c.get("id") == self.selected_category_id), None)
            if categories
            else None
        )

        add_btn = ui.Button(
            label=get_string("tickets.dashboard.categories.btn_add", lang)[:80],
            style=discord.ButtonStyle.primary,
            disabled=(len(categories) >= MAX_CATEGORIES),
        )

        async def _add_cb(interaction: discord.Interaction):
            await interaction.response.send_modal(TicketCategoryModal(self, lang))

        add_btn.callback = _add_cb

        edit_btn = ui.Button(
            label=get_string("tickets.dashboard.categories.btn_edit", lang)[:80],
            style=discord.ButtonStyle.secondary,
            disabled=(selected_cat is None),
        )

        async def _edit_cb(interaction: discord.Interaction):
            latest = self._cached_cfg or default_ticket_config(self.guild.id)
            curr = next(
                (c for c in (latest.get("categories") or []) if c.get("id") == self.selected_category_id),
                None,
            )
            if curr is None:
                return
            await interaction.response.send_modal(TicketCategoryModal(self, lang, existing_cat=curr))

        edit_btn.callback = _edit_cb

        fields_btn = ui.Button(
            label=get_string("tickets.dashboard.categories.btn_form_fields", lang)[:80],
            style=discord.ButtonStyle.secondary,
            disabled=(selected_cat is None),
        )

        async def _fields_cb(interaction: discord.Interaction):
            await _defer_if_needed(interaction)
            latest = await db.get_ticket_config(self.guild.id) or default_ticket_config(self.guild.id)
            curr = next(
                (c for c in (latest.get("categories") or []) if c.get("id") == self.selected_category_id),
                None,
            )
            if curr is None:
                return
            curr_sub = (
                next(
                    (s for s in (curr.get("subcategories") or []) if s.get("id") == self.selected_subcategory_id),
                    None,
                )
                if self.selected_subcategory_id
                else None
            )
            builder = TicketFormFieldsView(
                self,
                curr["id"],
                curr_sub["id"] if curr_sub is not None else None,
            )
            await builder.build()
            await _edit_interaction_view(interaction, builder)

        fields_btn.callback = _fields_cb

        del_btn = ui.Button(
            label=get_string("tickets.dashboard.categories.btn_delete", lang)[:80],
            style=discord.ButtonStyle.danger,
            disabled=(selected_cat is None),
        )

        async def _del_cb(interaction: discord.Interaction):
            await _defer_if_needed(interaction)
            latest = await db.get_ticket_config(self.guild.id) or default_ticket_config(self.guild.id)
            cats = list(latest.get("categories") or [])
            removed = next((c for c in cats if c.get("id") == self.selected_category_id), None)
            latest["categories"] = [c for c in cats if c.get("id") != self.selected_category_id]
            await db.save_ticket_config(self.guild.id, latest)
            self.selected_category_id = latest["categories"][0]["id"] if latest["categories"] else None
            self.selected_subcategory_id = None
            await self._refresh_dashboard_message(interaction)
            if removed is not None:
                await interaction.followup.send(
                    view=template.warning(
                        get_string("tickets.dashboard.categories.deleted_title", lang),
                        get_string("tickets.dashboard.categories.deleted_message", lang, name=removed["name"]),
                    ),
                    ephemeral=True,
                )

        del_btn.callback = _del_cb

        clear_btn = ui.Button(
            label=get_string("tickets.dashboard.categories.btn_clear", lang)[:80],
            style=discord.ButtonStyle.secondary,
            disabled=(not categories),
        )

        async def _clear_cb(interaction: discord.Interaction):
            await _defer_if_needed(interaction)
            latest = await db.get_ticket_config(self.guild.id) or default_ticket_config(self.guild.id)
            latest["categories"] = []
            await db.save_ticket_config(self.guild.id, latest)
            self.selected_category_id = None
            self.selected_subcategory_id = None
            await self._refresh_dashboard_message(interaction)
            await interaction.followup.send(
                view=template.warning(
                    get_string("tickets.dashboard.categories.cleared_title", lang),
                    get_string("tickets.dashboard.categories.cleared_message", lang),
                ),
                ephemeral=True,
            )

        clear_btn.callback = _clear_cb
        items.append(ui.ActionRow(add_btn, edit_btn, fields_btn, del_btn, clear_btn))

    def _build_tab_limits(self, items: List[Any], cfg: dict, open_count: int, lang: str) -> None:
        items.append(ui.TextDisplay(content=f"## {get_string('tickets.dashboard.limits.header', lang)}"))
        active_threads = sum(
            1 for t in (getattr(self.guild, "threads", []) or []) if not getattr(t, "archived", False)
        )
        items.append(
            ui.TextDisplay(
                content=get_string(
                    "tickets.dashboard.limits.summary_body",
                    lang,
                    max_user=cfg.get("max_open_per_user", DEFAULT_MAX_OPEN_PER_USER),
                    open_count=open_count,
                    max_guild=cfg.get("max_open_per_guild", DEFAULT_MAX_OPEN_PER_GUILD),
                    cooldown=cfg.get("cooldown_seconds", DEFAULT_COOLDOWN_SECONDS),
                    active_threads=active_threads,
                    thread_cap=DISCORD_ACTIVE_THREAD_SAFE_CAP,
                )
            )
        )

        edit_limits_btn = ui.Button(
            label=get_string("tickets.dashboard.limits.btn_edit_limits", lang)[:80],
            style=discord.ButtonStyle.primary,
        )

        async def _edit_limits_cb(interaction: discord.Interaction):
            latest = self._cached_cfg or default_ticket_config(self.guild.id)
            await interaction.response.send_modal(TicketLimitsModal(self, latest, lang))

        edit_limits_btn.callback = _edit_limits_cb
        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('tickets.dashboard.limits.edit_section_title', lang)}**\n"
                        f"-# {get_string('tickets.dashboard.limits.edit_section_desc', lang)}"
                    )
                ),
                accessory=edit_limits_btn,
            )
        )

        auto_close_on = bool(cfg.get("auto_close_enabled", False))
        warn_h = int(cfg.get("inactivity_warn_hours", DEFAULT_INACTIVITY_WARN_HOURS))
        close_h = int(cfg.get("inactivity_close_hours", DEFAULT_INACTIVITY_CLOSE_HOURS))
        ac_btn = ui.Button(
            label=get_string(
                "tickets.dashboard.on_short" if auto_close_on else "tickets.dashboard.off_short",
                lang,
            )[:80],
            style=discord.ButtonStyle.success if auto_close_on else discord.ButtonStyle.secondary,
        )

        async def _ac_toggle_cb(interaction: discord.Interaction):
            await _defer_if_needed(interaction)
            latest = await db.get_ticket_config(self.guild.id) or default_ticket_config(self.guild.id)
            latest["auto_close_enabled"] = not bool(latest.get("auto_close_enabled", False))
            await db.save_ticket_config(self.guild.id, latest)
            await self.build()
            await _edit_interaction_view(interaction, self)

        ac_btn.callback = _ac_toggle_cb
        ac_desc_key = (
            "tickets.dashboard.limits.auto_close_desc_on"
            if auto_close_on
            else "tickets.dashboard.limits.auto_close_desc_off"
        )
        items.append(
            ui.Section(
                ui.TextDisplay(
                    content=(
                        f"**{get_string('tickets.dashboard.limits.auto_close_label', lang)}**\n"
                        f"-# {get_string(ac_desc_key, lang, warn_hours=warn_h, close_hours=close_h)}"
                    )
                ),
                accessory=ac_btn,
            )
        )

        edit_ac_btn = ui.Button(
            label=get_string("tickets.dashboard.limits.btn_edit_autoclose", lang)[:80],
            style=discord.ButtonStyle.secondary,
        )

        async def _edit_ac_cb(interaction: discord.Interaction):
            latest = self._cached_cfg or default_ticket_config(self.guild.id)
            await interaction.response.send_modal(TicketAutoCloseModal(self, latest, lang))

        edit_ac_btn.callback = _edit_ac_cb

        rec_btn = ui.Button(
            label=get_string("tickets.dashboard.limits.btn_recommended", lang)[:80],
            style=discord.ButtonStyle.secondary,
        )

        async def _rec_cb(interaction: discord.Interaction):
            await _defer_if_needed(interaction)
            latest = await db.get_ticket_config(self.guild.id) or default_ticket_config(self.guild.id)
            latest["max_open_per_user"] = DEFAULT_MAX_OPEN_PER_USER
            latest["max_open_per_guild"] = DEFAULT_MAX_OPEN_PER_GUILD
            latest["cooldown_seconds"] = DEFAULT_COOLDOWN_SECONDS
            await db.save_ticket_config(self.guild.id, latest)
            await self._refresh_dashboard_message(interaction)
            await interaction.followup.send(
                view=template.success(
                    get_string("tickets.dashboard.limits.recommended_done_title", lang),
                    get_string("tickets.dashboard.limits.recommended_done_message", lang),
                ),
                ephemeral=True,
            )

        rec_btn.callback = _rec_cb
        items.append(ui.ActionRow(edit_ac_btn, rec_btn))


class TicketsDashButton(ui.Button):
    """Button registered into /dashboard open to launch the interactive TicketConfigView."""

    def __init__(self, bot_instance: commands.Bot, server_settings: Any, lang: str = "en"):
        super().__init__(
            label=get_string("tickets.dashboard.dash_button", lang)[:80],
            style=discord.ButtonStyle.secondary,
            custom_id="tickets_dashboard_main",
        )
        self.bot = bot_instance
        self.server_settings = server_settings
        self.lang = lang

    async def callback(self, interaction: discord.Interaction):
        await _defer_if_needed(interaction, ephemeral=True, thinking=True)
        lang = await resolve_locale(interaction)
        if not interaction.guild:
            return await interaction.followup.send(
                view=template.error(
                    get_string("tickets.error_title", lang),
                    get_string("tickets.dashboard.server_only", lang),
                ),
                ephemeral=True,
            )
        if not interaction.user.guild_permissions.manage_guild:
            return await interaction.followup.send(
                view=template.error(
                    get_string("tickets.error_title", lang),
                    get_string("tickets.missing_user_perms", lang),
                ),
                ephemeral=True,
            )
        if not db.enabled:
            return await interaction.followup.send(
                view=template.error(
                    get_string("tickets.error_title", lang),
                    get_string("tickets.db_unavailable", lang),
                ),
                ephemeral=True,
            )

        view = TicketConfigView(self.bot, self.server_settings, interaction.guild, interaction.user)
        await view.build()
        await interaction.followup.send(view=view, ephemeral=True)


register_dashboard_button(TicketsDashButton)


class TicketsCog(commands.Cog):
    """Private-thread ticket system with SQL persistence and /ask AI integration."""

    ticket_group = app_commands.Group(
        name="ticket",
        description="Manage and open support tickets",
        guild_only=True,
    )

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._user_locks: Dict[Tuple[int, int], asyncio.Lock] = {}
        self._active_ticket_threads: set[int] = set()
        self._active_threads_loaded: bool = False
        register_dashboard_button(TicketsDashButton)

    def cog_unload(self):
        if self.inactivity_check_loop.is_running():
            self.inactivity_check_loop.cancel()
        unregister_dashboard_button(TicketsDashButton)

    def _get_user_lock(self, guild_id: int, user_id: int) -> asyncio.Lock:
        key = (int(guild_id), int(user_id))
        lock = self._user_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._user_locks[key] = lock
        return lock

    async def _sync_active_ticket_threads(self) -> None:
        if not db.enabled:
            return
        loaded: set[int] = set()
        if hasattr(db, "get_open_ticket_thread_ids"):
            ids = await db.get_open_ticket_thread_ids()
            loaded.update(int(tid) for tid in (ids or []) if tid is not None)
        elif hasattr(db, "get_open_tickets_for_guild"):
            for g in getattr(self.bot, "guilds", None) or []:
                rows = await db.get_open_tickets_for_guild(g.id)
                for row in rows or []:
                    tid = row.get("thread_id")
                    if tid is not None:
                        loaded.add(int(tid))
        self._active_ticket_threads.update(loaded)
        self._active_threads_loaded = True

    async def cog_load(self) -> None:
        self.bot.tickets_cog = self
        await self._sync_active_ticket_threads()
        if hasattr(self.bot, "add_view"):
            self.bot.add_view(
                template.ticket_panel(
                    title=get_string("tickets.default_panel_title", "en"),
                    message=get_string("tickets.default_panel_description", "en"),
                    button_label=get_string("tickets.default_button_label", "en"),
                    callback=self.handle_open_button,
                )
            )
            self.bot.add_view(
                template.ticket_controls(
                    title="Ticket",
                    message=get_string("tickets.default_welcome_message", "en"),
                    claim_label=get_string("tickets.claim_button", "en"),
                    close_label=get_string("tickets.close_button", "en"),
                    claim_callback=self.handle_claim_button,
                    close_callback=self.handle_close_button,
                    transfer_label=get_string("tickets.transfer_button", "en"),
                    transfer_callback=self.handle_transfer_button,
                    snippet_label=get_string("tickets.snippet_button", "en"),
                    snippet_callback=self.handle_snippet_button,
                )
            )
            self.bot.add_view(
                template.ticket_closed_notice(
                    title=get_string("tickets.closed_title", "en"),
                    message=get_string("tickets.closed_footer", "en"),
                    reopen_label=get_string("tickets.reopen_button", "en"),
                    reopen_callback=self.handle_reopen_button,
                )
            )
        try:
            asyncio.get_running_loop()
            if (
                not self.inactivity_check_loop.is_running()
                and asyncio.iscoroutinefunction(getattr(self.bot, "wait_until_ready", None))
            ):
                self.inactivity_check_loop.start()
        except RuntimeError:
            pass

    @tasks.loop(minutes=15)
    async def inactivity_check_loop(self):
        if not db.enabled:
            return
        await self.run_inactivity_sweep()

    @inactivity_check_loop.before_loop
    async def _before_inactivity_check_loop(self):
        if hasattr(self.bot, "wait_until_ready"):
            await self.bot.wait_until_ready()

    @staticmethod
    def is_staff(member: Any, config: Optional[dict], ticket: Optional[dict] = None) -> bool:
        perms = getattr(member, "guild_permissions", None)
        if perms and (getattr(perms, "administrator", False) or getattr(perms, "manage_threads", False)):
            return True
        support_roles = {int(rid) for rid in ((config or {}).get("support_role_ids") or [])}
        support_roles.update(int(rid) for rid in ((ticket or {}).get("routed_role_ids") or []))
        if not support_roles:
            return False
        member_roles = {int(getattr(r, "id", 0)) for r in getattr(member, "roles", [])}
        return bool(support_roles & member_roles)

    async def _resolve_user(self, user_id: int) -> Optional[discord.abc.User]:
        uid = int(user_id)
        user = self.bot.get_user(uid) if hasattr(self.bot, "get_user") else None
        if user is None and hasattr(self.bot, "fetch_user"):
            try:
                user = await self.bot.fetch_user(uid)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return None
        return user

    @staticmethod
    def _build_dm_receipt_content(
        ticket: dict,
        guild_name: str,
        lang: str,
        *,
        include_transcript: bool = False,
        include_rating: bool = False,
        rated_stars: Optional[int] = None,
        rating_comment: str = "",
    ) -> Tuple[str, str, List[str], str]:
        number = int(ticket.get("ticket_number", 0))
        cat_path = format_category_path(
            ticket.get("category") or "",
            ticket.get("subcategory") or "",
        ) or get_string("tickets.none", lang)
        topic = (ticket.get("topic") or "").strip() or get_string("tickets.no_topic", lang)
        reason = (ticket.get("close_reason") or "").strip() or get_string("tickets.no_reason", lang)
        title = get_string("tickets.dm.title", lang, number=number, server=guild_name)
        body = get_string(
            "tickets.dm.body",
            lang,
            server=guild_name,
            number=number,
            category=cat_path,
            topic=topic,
            reason=reason,
        )
        if rated_stars is not None:
            body = f"{body}\n\n{get_string('tickets.rating.thank_you', lang, stars=int(rated_stars))}"
            clean_comment = (rating_comment or "").strip()
            if clean_comment:
                body = f"{body}\n{get_string('tickets.rating.comment_saved', lang, comment=clean_comment)}"
        elif include_rating:
            body = f"{body}\n\n{get_string('tickets.dm.rating_prompt', lang)}"
        rating_labels = [get_string("tickets.rating.button_label", lang, score=s) for s in range(1, 6)]
        footer = get_string("tickets.dm.footer", lang) if include_transcript else get_string("tickets.closed_footer", lang)
        return title, body, rating_labels, footer

    @staticmethod
    def _build_close_log_view(
        ticket: dict,
        guild_lang: str,
        *,
        closer_mention: Optional[str] = None,
        thread_mention: Optional[str] = None,
        file_name: Optional[str] = None,
    ) -> ui.LayoutView:
        closer_str = (
            closer_mention
            if closer_mention is not None
            else (
                f"<@{int(ticket['closed_by'])}>"
                if ticket.get("closed_by") is not None
                else get_string("tickets.auto_close_actor", guild_lang)
            )
        )
        thread_str = (
            thread_mention
            if thread_mention is not None
            else (
                f"<#{int(ticket['thread_id'])}>"
                if ticket.get("thread_id")
                else get_string("tickets.none", guild_lang)
            )
        )
        claimer_str = (
            f"<@{int(ticket['claimed_by'])}>"
            if ticket.get("claimed_by")
            else get_string("tickets.none", guild_lang)
        )
        cat_path = format_category_path(
            ticket.get("category") or "",
            ticket.get("subcategory") or "",
        )
        raw_topic = (ticket.get("topic") or "").strip() or get_string("tickets.no_topic", guild_lang)
        log_topic = f"[{cat_path}] {raw_topic}" if cat_path else raw_topic
        display_reason = (ticket.get("close_reason") or "").strip() or get_string("tickets.no_reason", guild_lang)
        body = get_string(
            "tickets.log_body",
            guild_lang,
            opener=f"<@{int(ticket['user_id'])}>",
            opener_id=int(ticket["user_id"]),
            closer=closer_str,
            claimer=claimer_str,
            topic=log_topic,
            reason=display_reason,
            thread=thread_str,
        )
        if ticket.get("rating") is not None:
            body = f"{body}\n{get_string('tickets.log_rating_line', guild_lang, stars=int(ticket['rating']))}"
        clean_comment = (ticket.get("rating_comment") or "").strip()
        if clean_comment:
            body = f"{body}\n{get_string('tickets.log_comment_line', guild_lang, comment=clean_comment)}"
        return template.info(
            title=get_string("tickets.log_title", guild_lang, number=int(ticket["ticket_number"])),
            message=body,
            file_name=file_name,
        )

    async def _post_rating_log(
        self,
        ticket: dict,
        cfg: dict,
        *,
        is_comment_update: bool = False,
    ) -> None:
        if not cfg.get("log_ratings_enabled", True):
            return
        log_channel_id = cfg.get("log_channel_id")
        if not log_channel_id:
            return
        guild = self.bot.get_guild(int(ticket["guild_id"])) if hasattr(self.bot, "get_guild") else None
        if guild is None:
            return
        log_channel = await _resolve_channel(guild, log_channel_id)
        if not isinstance(log_channel, discord.TextChannel):
            return
        guild_lang = await _get_guild_lang(self.bot, guild.id)
        closer_id = ticket.get("closed_by")
        opener_id = ticket.get("user_id")
        staff_id = (
            ticket.get("claimed_by")
            if ticket.get("claimed_by") is not None
            else (closer_id if closer_id is not None and closer_id != opener_id else None)
        )
        staff_str = f"<@{int(staff_id)}>" if staff_id is not None else get_string("tickets.none", guild_lang)
        thread_ref = f"<#{int(ticket['thread_id'])}>" if ticket.get("thread_id") else get_string("tickets.none", guild_lang)

        # Merge into the existing close log card when rated promptly (<= 24h) or when updating a comment on the existing log card
        log_message_id = ticket.get("log_message_id")
        closed_at = ticket.get("closed_at")
        if isinstance(closed_at, datetime.datetime) and closed_at.tzinfo is None:
            closed_at = closed_at.replace(tzinfo=datetime.timezone.utc)
        within_merge_window = (
            True
            if closed_at is None
            else (discord.utils.utcnow() - closed_at) <= datetime.timedelta(hours=LOG_RATING_MERGE_WINDOW_HOURS)
        )
        if isinstance(log_message_id, int) and (is_comment_update or within_merge_window):
            try:
                existing_msg = await log_channel.fetch_message(int(log_message_id))
                attachments = getattr(existing_msg, "attachments", None) or []
                if attachments:
                    preserved_file = getattr(attachments[0], "filename", None)
                    merged_view = self._build_close_log_view(
                        ticket,
                        guild_lang,
                        file_name=preserved_file,
                    )
                    await existing_msg.edit(
                        view=merged_view,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    return
                if is_comment_update:
                    c_title = get_string(
                        "tickets.rating.log_comment_title",
                        guild_lang,
                        number=int(ticket.get("ticket_number", 0)),
                    )
                    c_body = get_string(
                        "tickets.rating.log_comment_body",
                        guild_lang,
                        opener=f"<@{int(ticket['user_id'])}>",
                        stars=int(ticket.get("rating") or 0),
                        staff=staff_str,
                        comment=(ticket.get("rating_comment") or "").strip(),
                        thread=thread_ref,
                    )
                    await existing_msg.edit(
                        view=template.info(title=c_title, message=c_body),
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    return
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass

        if is_comment_update:
            title = get_string(
                "tickets.rating.log_comment_title",
                guild_lang,
                number=int(ticket.get("ticket_number", 0)),
            )
            body = get_string(
                "tickets.rating.log_comment_body",
                guild_lang,
                opener=f"<@{int(ticket['user_id'])}>",
                stars=int(ticket.get("rating") or 0),
                staff=staff_str,
                comment=(ticket.get("rating_comment") or "").strip(),
                thread=thread_ref,
            )
        else:
            title = get_string(
                "tickets.rating.log_title",
                guild_lang,
                number=int(ticket.get("ticket_number", 0)),
                stars=int(ticket.get("rating") or 0),
            )
            body = get_string(
                "tickets.rating.log_body",
                guild_lang,
                opener=f"<@{int(ticket['user_id'])}>",
                stars=int(ticket.get("rating") or 0),
                staff=staff_str,
                thread=thread_ref,
            )
        try:
            sent = await log_channel.send(
                view=template.info(title=title, message=body),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            sent_id = getattr(sent, "id", None)
            if isinstance(sent_id, int) and ticket.get("thread_id"):
                await db.set_ticket_log_message_id(int(ticket["thread_id"]), sent_id)
        except (discord.Forbidden, discord.NotFound, discord.HTTPException):
            pass

    async def _send_error(
        self,
        interaction: discord.Interaction,
        lang: str,
        key: str,
        *,
        followup: bool = False,
        **kwargs: Any,
    ):
        view = template.error(
            title=get_string("tickets.error_title", lang),
            message=get_string(key, lang, **kwargs),
        )
        if followup or interaction.response.is_done():
            await interaction.followup.send(view=view, ephemeral=True)
        else:
            await interaction.response.send_message(view=view, ephemeral=True)

    async def _reconcile_ticket_rows(self, guild: Any, rows: List[dict]) -> List[dict]:
        """Reconciles SQL open tickets against live Discord threads to clear orphans."""
        active: List[dict] = []
        for row in rows:
            thread_id = row.get("thread_id")
            thread = await _resolve_thread(self.bot, guild, thread_id)
            if thread is None or (getattr(thread, "archived", False) and getattr(thread, "locked", False)):
                await db.close_ticket(int(thread_id), None, "Thread deleted or archived externally")
                self._active_ticket_threads.discard(int(thread_id))
                continue
            self._active_ticket_threads.add(int(thread_id))
            active.append(row)
        return active

    async def reconcile_user_open_tickets(self, guild: Any, user_id: int) -> List[dict]:
        """Reconciles a user's open SQL tickets against live Discord threads."""
        rows = await db.get_open_tickets_for_user(guild.id, user_id)
        return await self._reconcile_ticket_rows(guild, rows)

    async def reconcile_guild_open_tickets(self, guild: Any) -> int:
        """Reconciles all open SQL tickets in a guild against live Discord threads."""
        rows = await db.get_open_tickets_for_guild(guild.id)
        active = await self._reconcile_ticket_rows(guild, rows)
        return len(active)

    # ==================== BUTTON CALLBACKS ====================

    async def handle_open_button(self, interaction: discord.Interaction):
        if not interaction.guild:
            lang = await resolve_locale(interaction)
            return await self._send_error(interaction, lang, "tickets.not_configured")
        if not db.enabled:
            lang = await resolve_locale(interaction)
            return await self._send_error(interaction, lang, "tickets.db_unavailable")

        lang, cfg = await asyncio.gather(
            resolve_locale(interaction),
            db.get_ticket_config(interaction.guild.id),
        )
        if not cfg:
            return await self._send_error(interaction, lang, "tickets.not_configured")
        if not cfg.get("enabled"):
            return await self._send_error(interaction, lang, "tickets.disabled")

        categories = cfg.get("categories") or []
        if categories:
            picker = TicketCategoryPickerView(self, categories, interaction.user, lang)
            await picker.build()
            return await interaction.response.send_message(view=picker, ephemeral=True)

        await interaction.response.send_modal(TicketCreateModal(self, lang))

    async def handle_claim_button(self, interaction: discord.Interaction):
        await self.claim_ticket_in_thread(interaction)

    async def handle_transfer_button(self, interaction: discord.Interaction):
        await _defer_if_needed(interaction, ephemeral=True, thinking=True)
        lang = await resolve_locale(interaction)
        if not interaction.guild or not isinstance(interaction.channel, discord.Thread):
            return await self._send_error(interaction, lang, "tickets.not_a_ticket")
        if not db.enabled:
            return await self._send_error(interaction, lang, "tickets.db_unavailable")

        ticket, raw_cfg = await asyncio.gather(
            db.get_ticket_by_thread(interaction.channel.id),
            db.get_ticket_config(interaction.guild.id),
        )
        if not ticket:
            return await self._send_error(interaction, lang, "tickets.not_a_ticket")
        if ticket.get("status") == "closed":
            return await self._send_error(interaction, lang, "tickets.already_closed")

        cfg = raw_cfg or default_ticket_config(interaction.guild.id)
        if not self.is_staff(interaction.user, cfg, ticket):
            return await self._send_error(interaction, lang, "tickets.not_staff")

        view = TicketTransferView(
            self,
            interaction.user,
            interaction.channel,
            lang,
            control_message=interaction.message,
        )
        await view.build()
        await interaction.followup.send(view=view, ephemeral=True)

    async def handle_close_button(self, interaction: discord.Interaction):
        if not interaction.guild or not isinstance(interaction.channel, discord.Thread):
            lang = await resolve_locale(interaction)
            return await self._send_error(interaction, lang, "tickets.not_a_ticket")
        if not db.enabled:
            lang = await resolve_locale(interaction)
            return await self._send_error(interaction, lang, "tickets.db_unavailable")

        lang, ticket, cfg = await asyncio.gather(
            resolve_locale(interaction),
            db.get_ticket_by_thread(interaction.channel.id),
            db.get_ticket_config(interaction.guild.id),
        )
        if not ticket:
            return await self._send_error(interaction, lang, "tickets.not_a_ticket")
        if ticket.get("status") == "closed":
            return await self._send_error(interaction, lang, "tickets.already_closed")

        is_opener = int(ticket["user_id"]) == int(interaction.user.id)
        if not is_opener and not self.is_staff(interaction.user, cfg, ticket):
            return await self._send_error(interaction, lang, "tickets.cannot_close")

        await interaction.response.send_modal(
            TicketCloseModal(self, lang, control_message=interaction.message)
        )

    async def handle_reopen_button(self, interaction: discord.Interaction):
        await self.reopen_ticket_in_thread(
            interaction,
            closed_notice_message=interaction.message,
        )

    async def handle_snippet_button(self, interaction: discord.Interaction):
        await _defer_if_needed(interaction, ephemeral=True, thinking=True)
        lang = await resolve_locale(interaction)
        if not interaction.guild or not isinstance(interaction.channel, discord.Thread):
            return await self._send_error(interaction, lang, "tickets.not_a_ticket")
        if not db.enabled:
            return await self._send_error(interaction, lang, "tickets.db_unavailable")

        ticket, raw_cfg, snippets = await asyncio.gather(
            db.get_ticket_by_thread(interaction.channel.id),
            db.get_ticket_config(interaction.guild.id),
            db.list_ticket_snippets(interaction.guild.id),
        )
        if not ticket:
            return await self._send_error(interaction, lang, "tickets.not_a_ticket")
        if ticket.get("status") == "closed":
            return await self._send_error(interaction, lang, "tickets.already_closed")

        cfg = raw_cfg or default_ticket_config(interaction.guild.id)
        if not self.is_staff(interaction.user, cfg, ticket):
            return await self._send_error(interaction, lang, "tickets.not_staff")

        if not snippets:
            return await self._send_error(interaction, lang, "tickets.snippets.none_configured")

        view = TicketSnippetPickerView(self, interaction.user, interaction.channel, snippets, lang)
        await view.build()
        await interaction.followup.send(view=view, ephemeral=True)

    async def handle_rating_interaction(
        self, interaction: discord.Interaction, ticket_id: int, stars: int
    ) -> None:
        await _defer_if_needed(interaction)
        lang = await resolve_locale(interaction)
        if not db.enabled:
            return await self._send_error(interaction, lang, "tickets.db_unavailable", followup=True)

        ticket = await db.get_ticket_by_id(ticket_id)
        if not ticket:
            return await self._send_error(interaction, lang, "tickets.rating.not_found", followup=True)
        if int(ticket["user_id"]) != int(interaction.user.id):
            return await self._send_error(interaction, lang, "tickets.rating.not_allowed", followup=True)
        if ticket.get("rating") is not None:
            return await interaction.followup.send(
                view=template.info(
                    title=get_string("tickets.dm.title", lang, number=int(ticket.get("ticket_number", 0)), server=str(ticket.get("guild_id"))),
                    message=get_string("tickets.rating.already_rated", lang, stars=int(ticket["rating"])),
                ),
                ephemeral=True,
            )
        if ticket.get("status") != "closed":
            return await self._send_error(interaction, lang, "tickets.rating.not_found", followup=True)

        updated = await db.save_ticket_rating(ticket_id, interaction.user.id, stars)
        if not updated:
            return await interaction.followup.send(
                view=template.info(
                    title=get_string("tickets.dm.title", lang, number=int(ticket.get("ticket_number", 0)), server=str(ticket.get("guild_id"))),
                    message=get_string("tickets.rating.already_rated", lang, stars=stars),
                ),
                ephemeral=True,
            )

        cfg = await db.get_ticket_config(int(updated["guild_id"])) or default_ticket_config(int(updated["guild_id"]))
        allow_comment = bool(cfg.get("rating_comment_enabled", True))

        guild = self.bot.get_guild(int(updated["guild_id"])) if hasattr(self.bot, "get_guild") else None
        guild_name = getattr(guild, "name", str(updated["guild_id"]))
        attachments = getattr(interaction.message, "attachments", None) or []
        preserved_file = getattr(attachments[0], "filename", None) if attachments else None
        title, body, _, footer = self._build_dm_receipt_content(
            updated,
            guild_name,
            lang,
            include_transcript=bool(preserved_file),
            include_rating=True,
            rated_stars=stars,
        )
        updated_view = template.ticket_dm_receipt(
            title=title,
            message=body,
            file_name=preserved_file,
            rating_ticket_id=None,
            comment_ticket_id=ticket_id if allow_comment else None,
            comment_button_label=get_string("tickets.rating.btn_add_comment", lang) if allow_comment else None,
            footer=footer,
        )
        await _edit_interaction_view(interaction, updated_view)
        await self._post_rating_log(updated, cfg, is_comment_update=False)

    async def handle_rating_comment_button(
        self, interaction: discord.Interaction, ticket_id: int
    ) -> None:
        if not db.enabled:
            lang = await resolve_locale(interaction)
            return await self._send_error(interaction, lang, "tickets.db_unavailable")

        lang, ticket = await asyncio.gather(
            resolve_locale(interaction),
            db.get_ticket_by_id(ticket_id),
        )
        if not ticket:
            return await self._send_error(interaction, lang, "tickets.rating.not_found")
        if int(ticket["user_id"]) != int(interaction.user.id):
            return await self._send_error(interaction, lang, "tickets.rating.not_allowed")
        if ticket.get("status") != "closed" or ticket.get("rating") is None:
            return await self._send_error(interaction, lang, "tickets.rating.not_found")
        if (ticket.get("rating_comment") or "").strip():
            return await interaction.response.send_message(
                view=template.info(
                    title=get_string("tickets.dm.title", lang, number=int(ticket.get("ticket_number", 0)), server=str(ticket.get("guild_id"))),
                    message=get_string("tickets.rating.comment_already_sent", lang),
                ),
                ephemeral=True,
            )

        await interaction.response.send_modal(
            TicketRatingCommentModal(self, ticket_id, lang, dm_message=interaction.message)
        )

    async def submit_rating_comment(
        self,
        interaction: discord.Interaction,
        ticket_id: int,
        comment: str,
        *,
        dm_message: Optional[discord.Message] = None,
    ) -> None:
        await _defer_if_needed(interaction)
        lang = await resolve_locale(interaction)
        if not db.enabled:
            return await self._send_error(interaction, lang, "tickets.db_unavailable", followup=True)

        updated = await db.save_ticket_rating_comment(ticket_id, interaction.user.id, comment)
        if not updated:
            return await self._send_error(interaction, lang, "tickets.rating.comment_already_sent")

        cfg = await db.get_ticket_config(int(updated["guild_id"])) or default_ticket_config(int(updated["guild_id"]))
        guild = self.bot.get_guild(int(updated["guild_id"])) if hasattr(self.bot, "get_guild") else None
        guild_name = getattr(guild, "name", str(updated["guild_id"]))
        msg_ref = dm_message or interaction.message
        attachments = getattr(msg_ref, "attachments", None) or []
        preserved_file = getattr(attachments[0], "filename", None) if attachments else None
        title, body, _, footer = self._build_dm_receipt_content(
            updated,
            guild_name,
            lang,
            include_transcript=bool(preserved_file),
            include_rating=True,
            rated_stars=int(updated.get("rating") or 0),
            rating_comment=updated.get("rating_comment") or "",
        )
        updated_view = template.ticket_dm_receipt(
            title=title,
            message=body,
            file_name=preserved_file,
            rating_ticket_id=None,
            comment_ticket_id=None,
            footer=footer,
        )
        await _edit_interaction_view(interaction, updated_view)
        await self._post_rating_log(updated, cfg, is_comment_update=True)

    async def send_snippet_to_thread(
        self,
        interaction: discord.Interaction,
        name: str,
        *,
        thread: Optional[discord.Thread] = None,
        edit_picker: bool = False,
    ) -> None:
        await _defer_if_needed(interaction, ephemeral=not edit_picker, thinking=not edit_picker)
        lang = await resolve_locale(interaction)
        target_thread = thread or (
            interaction.channel if isinstance(interaction.channel, discord.Thread) else None
        )
        if not interaction.guild or target_thread is None:
            return await self._send_error(interaction, lang, "tickets.not_a_ticket")
        if not db.enabled:
            return await self._send_error(interaction, lang, "tickets.db_unavailable")

        ticket = await db.get_ticket_by_thread(target_thread.id)
        if not ticket:
            return await self._send_error(interaction, lang, "tickets.not_a_ticket")
        if ticket.get("status") == "closed":
            return await self._send_error(interaction, lang, "tickets.already_closed")

        cfg = await db.get_ticket_config(interaction.guild.id) or default_ticket_config(interaction.guild.id)
        if not self.is_staff(interaction.user, cfg, ticket):
            return await self._send_error(interaction, lang, "tickets.not_staff")

        clean_name = str(name or "").strip().lower()
        snippet = await db.get_ticket_snippet(interaction.guild.id, clean_name)
        if snippet is None:
            return await self._send_error(interaction, lang, "tickets.snippets.not_found", name=clean_name)

        rendered = str(snippet.get("content") or "")
        rendered = rendered.replace("{user}", f"<@{int(ticket['user_id'])}>")
        rendered = rendered.replace("{ticket}", f"#{int(ticket.get('ticket_number', 0)):04d}")
        snip_title = (snippet.get("title") or "").strip() or snippet["name"]
        guild_lang = await _get_guild_lang(self.bot, interaction.guild.id)

        card = template.info(
            title=snip_title[:100],
            message=rendered[:3500],
            footer=get_string(
                "tickets.snippets.sent_footer",
                guild_lang,
                staff=interaction.user.display_name,
            ),
        )
        try:
            await target_thread.send(
                view=card,
                allowed_mentions=discord.AllowedMentions(users=True),
            )
        except (discord.Forbidden, discord.HTTPException):
            pass

        confirm = template.success(
            title=get_string("tickets.snippets.sent_title", lang),
            message=get_string("tickets.snippets.sent_message", lang, name=snippet["name"]),
        )
        if edit_picker:
            await _edit_interaction_view(interaction, confirm)
        elif interaction.response.is_done():
            await interaction.followup.send(view=confirm, ephemeral=True)
        else:
            await interaction.response.send_message(view=confirm, ephemeral=True)

    # ==================== CORE TICKET ACTIONS ====================

    async def _emit_ticket_mod_log(
        self,
        guild_id: int,
        event_type: str,
        locale_key: str,
        lang: str,
        action_by: Any = None,
        **fmt_kwargs: Any,
    ) -> None:
        """Forward a ticket lifecycle event into moderation_logs if enabled (non-blocking)."""
        try:
            from moderation_logs.handlers.base import send_log_message
        except ImportError:
            return
        if not hasattr(self.bot, "server_settings"):
            return
        try:
            settings = await self.bot.server_settings.get_settings(guild_id)
            if not settings or not settings.get("logging_enabled"):
                return
            content = get_string(locale_key, lang, **fmt_kwargs)
            await send_log_message(self.bot, guild_id, event_type, content, action_by=action_by)
        except (discord.Forbidden, discord.HTTPException):
            pass

    async def create_ticket_for_user(
        self,
        interaction: discord.Interaction,
        topic: str = "",
        category: str = "",
        subcategory: str = "",
        form_answers: Optional[List[dict]] = None,
    ):
        await _defer_if_needed(interaction, ephemeral=True)
        lang = await resolve_locale(interaction)
        if not interaction.guild:
            return await self._send_error(interaction, lang, "tickets.not_configured", followup=True)

        if not db.enabled:
            return await self._send_error(interaction, lang, "tickets.db_unavailable", followup=True)

        lock = self._get_user_lock(interaction.guild.id, interaction.user.id)
        async with lock:
            cfg = await db.get_ticket_config(interaction.guild.id)
            if not cfg or not cfg.get("panel_channel_id"):
                return await self._send_error(interaction, lang, "tickets.not_configured", followup=True)
            if not cfg.get("enabled"):
                return await self._send_error(interaction, lang, "tickets.disabled", followup=True)

            panel_channel = await _resolve_channel(interaction.guild, cfg["panel_channel_id"])
            if not isinstance(panel_channel, discord.TextChannel):
                return await self._send_error(interaction, lang, "tickets.invalid_channel", followup=True)

            missing_perms = check_bot_ticket_permissions(panel_channel)
            if missing_perms:
                return await self._send_error(
                    interaction,
                    lang,
                    "tickets.missing_bot_perms",
                    followup=True,
                    channel=panel_channel.mention,
                    perms=", ".join(missing_perms),
                )

            # 1. Per-user open ticket cap (with orphan reconciliation)
            max_user = max(1, int(cfg.get("max_open_per_user", DEFAULT_MAX_OPEN_PER_USER)))
            active_user_tickets = await self.reconcile_user_open_tickets(interaction.guild, interaction.user.id)
            if len(active_user_tickets) >= max_user:
                thread_links = ", ".join(f"<#{int(t['thread_id'])}>" for t in active_user_tickets)
                return await self._send_error(
                    interaction,
                    lang,
                    "tickets.user_limit_reached",
                    followup=True,
                    count=len(active_user_tickets),
                    max_user=max_user,
                    threads=thread_links,
                )

            # 2. Per-user cooldown (staff bypass)
            cooldown = max(0, int(cfg.get("cooldown_seconds", DEFAULT_COOLDOWN_SECONDS)))
            if cooldown > 0 and not self.is_staff(interaction.user, cfg):
                last_created = await db.get_latest_ticket_created_at(interaction.guild.id, interaction.user.id)
                if last_created is not None:
                    if last_created.tzinfo is None:
                        last_created = last_created.replace(tzinfo=datetime.timezone.utc)
                    ready_at = last_created + datetime.timedelta(seconds=cooldown)
                    now = discord.utils.utcnow()
                    if ready_at > now:
                        return await self._send_error(
                            interaction,
                            lang,
                            "tickets.cooldown_active",
                            followup=True,
                            ready_at=f"<t:{int(ready_at.timestamp())}:R>",
                        )

            # 3. Guild open ticket cap (with orphan reconciliation) + Discord active thread safety cap
            max_guild = max(1, int(cfg.get("max_open_per_guild", DEFAULT_MAX_OPEN_PER_GUILD)))
            guild_open_count = await db.count_open_tickets_for_guild(interaction.guild.id)
            if guild_open_count >= max_guild:
                guild_open_count = await self.reconcile_guild_open_tickets(interaction.guild)
            if guild_open_count >= max_guild:
                return await self._send_error(
                    interaction,
                    lang,
                    "tickets.guild_limit_reached",
                    followup=True,
                    count=guild_open_count,
                    max_guild=max_guild,
                )

            guild_threads = getattr(interaction.guild, "threads", None)
            if guild_threads is not None:
                unarchived_count = sum(1 for t in guild_threads if not getattr(t, "archived", False))
                if unarchived_count >= DISCORD_ACTIVE_THREAD_SAFE_CAP:
                    return await self._send_error(
                        interaction,
                        lang,
                        "tickets.discord_thread_limit",
                        followup=True,
                    )

            # 4. Allocate ticket number and create private thread
            ticket_num = await db.allocate_ticket_number(interaction.guild.id)
            slug = sanitize_thread_slug(getattr(interaction.user, "name", "user"))
            cat_slug_parts = [
                sanitize_thread_slug(p)[:18]
                for p in (category, subcategory)
                if (p or "").strip()
            ]
            name_parts = [f"ticket-{ticket_num:04d}", *cat_slug_parts, slug]
            thread_name = "-".join(name_parts)[:100]

            try:
                try:
                    thread = await panel_channel.create_thread(
                        name=thread_name,
                        type=discord.ChannelType.private_thread,
                        invitable=False,
                        auto_archive_duration=10080,
                        reason=f"Support ticket #{ticket_num:04d} opened by {interaction.user}",
                    )
                except discord.HTTPException:
                    thread = await panel_channel.create_thread(
                        name=thread_name,
                        type=discord.ChannelType.private_thread,
                        invitable=False,
                        reason=f"Support ticket #{ticket_num:04d} opened by {interaction.user}",
                    )
            except (discord.Forbidden, discord.HTTPException) as exc:
                return await self._send_error(
                    interaction,
                    lang,
                    "tickets.create_failed",
                    followup=True,
                    error=str(exc),
                )

            clean_topic = (topic or "").strip()[:200]
            clean_cat = (category or "").strip()[:80]
            clean_sub = (subcategory or "").strip()[:80]
            clean_answers = list(form_answers or [])[:MAX_FORM_FIELDS]
            routed_role_ids, _ = resolve_category_routing(cfg, clean_cat, clean_sub)
            ticket_row = await db.create_ticket(
                interaction.guild.id,
                ticket_num,
                interaction.user.id,
                thread.id,
                panel_channel.id,
                clean_topic,
                category=clean_cat,
                subcategory=clean_sub,
                form_answers=clean_answers,
                routed_role_ids=routed_role_ids,
            ) or {
                "guild_id": interaction.guild.id,
                "ticket_number": ticket_num,
                "user_id": interaction.user.id,
                "thread_id": thread.id,
                "panel_channel_id": panel_channel.id,
                "category": clean_cat,
                "subcategory": clean_sub,
                "topic": clean_topic,
                "form_answers": clean_answers,
                "routed_role_ids": routed_role_ids,
                "status": "open",
                "claimed_by": None,
            }

            try:
                await thread.add_user(interaction.user)
            except (discord.Forbidden, discord.HTTPException):
                pass
            self._active_ticket_threads.add(int(thread.id))

            if cfg.get("auto_add_owner", True):
                owner_id = getattr(interaction.guild, "owner_id", None)
                if isinstance(owner_id, int) and owner_id > 0 and owner_id != int(interaction.user.id):
                    owner_target = getattr(interaction.guild, "owner", None) or discord.Object(id=owner_id)
                    try:
                        await thread.add_user(owner_target)
                    except (discord.Forbidden, discord.HTTPException):
                        pass

            guild_lang = await _get_guild_lang(self.bot, interaction.guild.id)
            controls_view = build_controls_view(
                ticket_row,
                cfg,
                guild_lang,
                self.handle_claim_button,
                self.handle_close_button,
                closed=False,
                transfer_callback=self.handle_transfer_button,
                reopen_callback=self.handle_reopen_button,
                snippet_callback=self.handle_snippet_button,
            )
            try:
                await thread.send(
                    view=controls_view,
                    allowed_mentions=discord.AllowedMentions(roles=True, users=True),
                )
            except (discord.Forbidden, discord.HTTPException):
                pass

            await self._emit_ticket_mod_log(
                interaction.guild.id,
                "thread_create",
                "tickets.mod_log.opened",
                guild_lang,
                action_by=interaction.user,
                number=f"{int(ticket_row["ticket_number"]):04d}",
                thread=thread.mention,
                user=interaction.user.mention,
            )

            await interaction.followup.send(
                view=template.success(
                    title=get_string("tickets.opened_title", lang),
                    message=get_string("tickets.opened_message", lang, thread=thread.mention),
                ),
                ephemeral=True,
            )

    async def claim_ticket_in_thread(self, interaction: discord.Interaction):
        await _defer_if_needed(interaction, ephemeral=True, thinking=True)
        lang = await resolve_locale(interaction)
        if not interaction.guild or not isinstance(interaction.channel, discord.Thread):
            return await self._send_error(interaction, lang, "tickets.not_a_ticket", followup=True)

        if not db.enabled:
            return await self._send_error(interaction, lang, "tickets.db_unavailable", followup=True)

        ticket = await db.get_ticket_by_thread(interaction.channel.id)
        if not ticket:
            return await self._send_error(interaction, lang, "tickets.not_a_ticket", followup=True)
        if ticket.get("status") == "closed":
            return await self._send_error(interaction, lang, "tickets.already_closed", followup=True)

        cfg = await db.get_ticket_config(interaction.guild.id) or default_ticket_config(interaction.guild.id)
        if not self.is_staff(interaction.user, cfg, ticket):
            return await self._send_error(interaction, lang, "tickets.not_staff", followup=True)

        if ticket.get("status") == "claimed" and ticket.get("claimed_by"):
            return await self._send_error(
                interaction,
                lang,
                "tickets.already_claimed",
                followup=True,
                staff=f"<@{int(ticket['claimed_by'])}>",
            )

        updated = await db.claim_ticket(interaction.channel.id, interaction.user.id)
        if not updated:
            return await self._send_error(interaction, lang, "tickets.already_closed", followup=True)

        guild_lang = await _get_guild_lang(self.bot, interaction.guild.id)
        if interaction.message is not None:
            try:
                updated_view = build_controls_view(
                    updated,
                    cfg,
                    guild_lang,
                    self.handle_claim_button,
                    self.handle_close_button,
                    closed=False,
                    transfer_callback=self.handle_transfer_button,
                    reopen_callback=self.handle_reopen_button,
                    snippet_callback=self.handle_snippet_button,
                )
                await interaction.message.edit(view=updated_view)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass

        claim_notice = template.info(
            title=get_string("tickets.claimed_title", guild_lang),
            message=get_string(
                "tickets.claimed_message",
                guild_lang,
                staff=interaction.user.mention,
                number=int(updated["ticket_number"]),
            ),
        )
        try:
            await interaction.channel.send(
                view=claim_notice,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.Forbidden, discord.HTTPException):
            pass

        await self._emit_ticket_mod_log(
            interaction.guild.id,
            "thread_update",
            "tickets.mod_log.claimed",
            guild_lang,
            action_by=interaction.user,
            number=f"{int(updated["ticket_number"]):04d}",
            thread=interaction.channel.mention,
            actor=interaction.user.mention,
        )

        await interaction.followup.send(
            view=template.success(
                title=get_string("tickets.claimed_title", lang),
                message=get_string(
                    "tickets.claimed_message",
                    lang,
                    staff=interaction.user.mention,
                    number=int(updated["ticket_number"]),
                ),
            ),
            ephemeral=True,
        )

    async def _find_control_message(self, thread: Any) -> Optional[discord.Message]:
        """Best-effort lookup for the ticket's initial control bar when closing without a button click."""
        bot_user = getattr(self.bot, "user", None)
        bot_id = getattr(bot_user, "id", None)
        if not bot_id or not hasattr(thread, "history"):
            return None
        try:
            async for msg in thread.history(limit=5, oldest_first=True):
                author_id = getattr(getattr(msg, "author", None), "id", None)
                if author_id is None or int(author_id) != int(bot_id):
                    continue
                for comp in getattr(msg, "components", None) or []:
                    children = getattr(comp, "children", None) or []
                    for child in children:
                        if getattr(child, "custom_id", None) in ("ticket:close", "ticket:claim"):
                            return msg
        except (discord.Forbidden, discord.NotFound, discord.HTTPException):
            return None
        return None

    async def _infer_handler_from_thread(
        self,
        thread: Any,
        guild: Any,
        cfg: dict,
        ticket: dict,
    ) -> Optional[int]:
        """Return the staff member ID who sent the most messages in an unclaimed ticket thread, if any."""
        if not hasattr(thread, "history"):
            return None
        opener_id = ticket.get("user_id")
        staff_counts: dict[int, int] = {}
        try:
            async for msg in thread.history(limit=200):
                author = getattr(msg, "author", None)
                if author is None or getattr(author, "bot", False):
                    continue
                aid = getattr(author, "id", None)
                if aid is None or (opener_id is not None and int(aid) == int(opener_id)):
                    continue
                uid = int(aid)
                member = (
                    author
                    if hasattr(author, "guild_permissions")
                    else (guild.get_member(uid) if guild and hasattr(guild, "get_member") else None)
                )
                if member is not None and self.is_staff(member, cfg, ticket):
                    staff_counts[uid] = staff_counts.get(uid, 0) + 1
        except (discord.Forbidden, discord.NotFound, discord.HTTPException):
            return None
        if not staff_counts:
            return None
        return max(staff_counts, key=lambda uid: staff_counts[uid])

    async def _finalize_ticket_close(
        self,
        guild: Any,
        thread: Any,
        cfg: dict,
        *,
        closer_id: Optional[int],
        closer_mention: str,
        reason: str = "",
        control_message: Optional[discord.Message] = None,
        closer: Optional[discord.abc.User] = None,
    ) -> Optional[dict]:
        clean_reason = (reason or "").strip()[:300]
        # If the ticket is unclaimed and being closed by its creator, infer the most active
        # staff responder from thread history so the creator is never credited as the handler.
        if closer_id is not None:
            existing = await db.get_ticket_by_thread(thread.id)
            if (
                existing
                and existing.get("status") != "closed"
                and existing.get("claimed_by") is None
                and int(existing["user_id"]) == int(closer_id)
            ):
                inferred_staff_id = await self._infer_handler_from_thread(thread, guild, cfg, existing)
                if inferred_staff_id is not None:
                    await db.claim_ticket(thread.id, inferred_staff_id)
        closed_row = await db.close_ticket(thread.id, closer_id, clean_reason)
        if not closed_row:
            return None
        self._active_ticket_threads.discard(int(thread.id))
        ticket_num = int(closed_row["ticket_number"])
        close_audit_reason = f"Ticket #{ticket_num:04d} closed"

        # 0. Unarchive first if Discord already auto-archived the thread;
        # Discord rejects editing messages, sending notices, or locking an archived thread (50083).
        if getattr(thread, "archived", False):
            try:
                await thread.edit(archived=False, reason=f"{close_audit_reason} (unarchiving to finalize)")
            except (discord.Forbidden, discord.HTTPException) as exc:
                print(
                    f"[Tickets] Failed to unarchive thread {thread.id} before closing "
                    f"ticket #{ticket_num:04d}: {exc}"
                )

        guild_lang = await _get_guild_lang(self.bot, guild.id)
        display_reason = clean_reason or get_string("tickets.no_reason", guild_lang)
        need_transcript = bool(cfg.get("log_channel_id") or cfg.get("dm_transcript_enabled", False))
        transcript_bytes: Optional[bytes] = None
        transcript_fmt = normalize_transcript_format(cfg.get("transcript_format"))
        transcript_filename = f"ticket-{ticket_num:04d}.{transcript_fmt}"
        if need_transcript:
            try:
                transcript_bytes = await collect_transcript_bytes(
                    thread, closed_row, guild=guild, config=cfg, fmt=transcript_fmt
                )
            except (discord.Forbidden, discord.NotFound, discord.HTTPException, OSError) as exc:
                print(
                    f"[Tickets] Failed to collect transcript for thread {thread.id} "
                    f"(ticket #{ticket_num:04d}): {exc}"
                )
                transcript_bytes = None

        # 1. Disable original control bar (look it up if closing via /ticket close, web, or auto-close)
        if control_message is None:
            control_message = await self._find_control_message(thread)
        if control_message is not None:
            try:
                closed_controls = build_controls_view(
                    closed_row,
                    cfg,
                    guild_lang,
                    self.handle_claim_button,
                    self.handle_close_button,
                    closed=True,
                    reopen_callback=None,
                )
                await control_message.edit(view=closed_controls)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
                print(
                    f"[Tickets] Failed to disable control bar in thread {thread.id} "
                    f"(ticket #{ticket_num:04d}): {exc}"
                )

        # 1b. Emit ticket close event to moderation_logs (non-blocking)
        close_actor = closer
        if close_actor is None and closer_id is not None:
            close_actor = guild.get_member(int(closer_id)) if hasattr(guild, "get_member") else None
            if close_actor is None:
                close_actor = await self._resolve_user(int(closer_id))
        await self._emit_ticket_mod_log(
            guild.id,
            "thread_delete",
            "tickets.mod_log.closed",
            guild_lang,
            action_by=close_actor if (close_actor is not None and hasattr(close_actor, "mention") and hasattr(close_actor, "display_avatar")) else None,
            number=f"{ticket_num:04d}",
            thread=thread.mention,
            actor=closer_mention,
        )

        # 2. Send transcript to log channel if configured
        log_channel_id = cfg.get("log_channel_id")
        if log_channel_id and transcript_bytes is not None:
            log_channel = await _resolve_channel(guild, log_channel_id)
            if isinstance(log_channel, discord.TextChannel):
                try:
                    log_view = self._build_close_log_view(
                        closed_row,
                        guild_lang,
                        closer_mention=closer_mention,
                        thread_mention=thread.mention,
                        file_name=transcript_filename,
                    )
                    transcript_file = discord.File(
                        io.BytesIO(transcript_bytes),
                        filename=transcript_filename,
                    )
                    sent_log = await log_channel.send(
                        view=log_view,
                        file=transcript_file,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    sent_log_id = getattr(sent_log, "id", None)
                    if isinstance(sent_log_id, int):
                        await db.set_ticket_log_message_id(thread.id, sent_log_id)
                        closed_row["log_message_id"] = sent_log_id
                except (discord.Forbidden, discord.NotFound, discord.HTTPException) as exc:
                    print(
                        f"[Tickets] Failed to send close log for thread {thread.id} "
                        f"(ticket #{ticket_num:04d}): {exc}"
                    )

        # 3. Post closed notice with persistent Reopen button inside thread
        closed_notice = template.ticket_closed_notice(
            title=get_string("tickets.closed_title", guild_lang),
            message=get_string(
                "tickets.closed_message",
                guild_lang,
                number=ticket_num,
                closer=closer_mention,
                reason=display_reason,
            ),
            reopen_label=get_string("tickets.reopen_button", guild_lang),
            reopen_callback=self.handle_reopen_button,
            footer=get_string("tickets.closed_footer", guild_lang),
        )
        try:
            await thread.send(
                view=closed_notice,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.Forbidden, discord.HTTPException) as exc:
            print(
                f"[Tickets] Failed to send closed notice in thread {thread.id} "
                f"(ticket #{ticket_num:04d}): {exc}"
            )

        # 4. Archive + lock thread (fall back to archive-only if missing Manage Threads)
        try:
            await thread.edit(
                archived=True,
                locked=True,
                reason=close_audit_reason,
            )
        except discord.Forbidden as exc:
            print(
                f"[Tickets] Failed to lock thread {thread.id} when closing "
                f"ticket #{ticket_num:04d}: {exc}; falling back to archive-only."
            )
            try:
                await thread.edit(archived=True, reason=close_audit_reason)
            except (discord.Forbidden, discord.HTTPException) as archive_exc:
                print(
                    f"[Tickets] Failed to archive thread {thread.id} when closing "
                    f"ticket #{ticket_num:04d}: {archive_exc}"
                )
        except discord.HTTPException as exc:
            print(
                f"[Tickets] Failed to archive/lock thread {thread.id} when closing "
                f"ticket #{ticket_num:04d}: {exc}"
            )

        # 5. Send optional DM transcript & 1-5 rating prompt to opener
        dm_transcript = bool(cfg.get("dm_transcript_enabled", False))
        rating_enabled = bool(cfg.get("rating_enabled", False))
        if dm_transcript or rating_enabled:
            opener_user = await self._resolve_user(int(closed_row["user_id"]))
            if opener_user is not None and not getattr(opener_user, "bot", False):
                opener_lang = await resolve_locale(opener_user)
                dm_title, dm_body, rating_labels, dm_footer = self._build_dm_receipt_content(
                    closed_row,
                    getattr(guild, "name", str(guild.id)),
                    opener_lang,
                    include_transcript=dm_transcript,
                    include_rating=rating_enabled,
                )
                dm_view = template.ticket_dm_receipt(
                    title=dm_title,
                    message=dm_body,
                    file_name=transcript_filename if (dm_transcript and transcript_bytes is not None) else None,
                    rating_ticket_id=closed_row.get("id") if rating_enabled else None,
                    rating_button_labels=rating_labels if rating_enabled else None,
                    footer=dm_footer,
                )
                send_kwargs: Dict[str, Any] = {"view": dm_view}
                if dm_transcript and transcript_bytes is not None:
                    send_kwargs["file"] = discord.File(
                        io.BytesIO(transcript_bytes),
                        filename=transcript_filename,
                    )
                try:
                    await opener_user.send(**send_kwargs)
                except (discord.Forbidden, discord.HTTPException) as exc:
                    print(
                        f"[Tickets] Failed to DM receipt for ticket #{ticket_num:04d} "
                        f"to user {closed_row['user_id']}: {exc}"
                    )

        return closed_row

    async def close_ticket_in_thread(
        self,
        interaction: discord.Interaction,
        reason: str = "",
        control_message: Optional[discord.Message] = None,
    ):
        await _defer_if_needed(interaction, ephemeral=True)
        lang = await resolve_locale(interaction)
        if not interaction.guild or not isinstance(interaction.channel, discord.Thread):
            return await self._send_error(interaction, lang, "tickets.not_a_ticket", followup=True)

        if not db.enabled:
            return await self._send_error(interaction, lang, "tickets.db_unavailable", followup=True)

        thread = interaction.channel
        ticket = await db.get_ticket_by_thread(thread.id)
        if not ticket:
            return await self._send_error(interaction, lang, "tickets.not_a_ticket", followup=True)
        if ticket.get("status") == "closed":
            return await self._send_error(interaction, lang, "tickets.already_closed", followup=True)

        cfg = await db.get_ticket_config(interaction.guild.id) or default_ticket_config(interaction.guild.id)
        is_opener = int(ticket["user_id"]) == int(interaction.user.id)
        if not is_opener and not self.is_staff(interaction.user, cfg, ticket):
            return await self._send_error(interaction, lang, "tickets.cannot_close", followup=True)

        clean_reason = (reason or "").strip()[:300]
        closed_row = await self._finalize_ticket_close(
            interaction.guild,
            thread,
            cfg,
            closer_id=interaction.user.id,
            closer_mention=interaction.user.mention,
            reason=clean_reason,
            control_message=control_message,
            closer=interaction.user,
        )
        if not closed_row:
            return await self._send_error(interaction, lang, "tickets.already_closed", followup=True)

        await interaction.followup.send(
            view=template.success(
                title=get_string("tickets.closed_title", lang),
                message=get_string(
                    "tickets.closed_message",
                    lang,
                    number=int(closed_row["ticket_number"]),
                    closer=interaction.user.mention,
                    reason=clean_reason or get_string("tickets.no_reason", lang),
                ),
            ),
            ephemeral=True,
        )

    async def reopen_ticket_in_thread(
        self,
        interaction: discord.Interaction,
        closed_notice_message: Optional[discord.Message] = None,
    ):
        await _defer_if_needed(interaction, ephemeral=True, thinking=True)
        lang = await resolve_locale(interaction)
        if not interaction.guild or not isinstance(interaction.channel, discord.Thread):
            return await self._send_error(interaction, lang, "tickets.not_a_ticket", followup=True)

        if not db.enabled:
            return await self._send_error(interaction, lang, "tickets.db_unavailable", followup=True)

        thread = interaction.channel
        ticket = await db.get_ticket_by_thread(thread.id)
        if not ticket:
            return await self._send_error(interaction, lang, "tickets.not_a_ticket", followup=True)
        if ticket.get("status") != "closed":
            return await self._send_error(interaction, lang, "tickets.not_closed", followup=True)

        cfg = await db.get_ticket_config(interaction.guild.id) or default_ticket_config(interaction.guild.id)
        if not self.is_staff(interaction.user, cfg, ticket):
            return await self._send_error(interaction, lang, "tickets.not_staff", followup=True)

        # Unarchive and unlock thread BEFORE updating SQL or sending messages
        try:
            await thread.edit(
                archived=False,
                locked=False,
                reason=f"Ticket #{int(ticket['ticket_number']):04d} reopened by {interaction.user}",
            )
        except (discord.Forbidden, discord.HTTPException) as exc:
            return await self._send_error(
                interaction,
                lang,
                "tickets.reopen_failed",
                followup=True,
                error=str(exc),
            )

        reopened = await db.reopen_ticket(thread.id)
        if not reopened:
            return await self._send_error(interaction, lang, "tickets.not_closed", followup=True)
        self._active_ticket_threads.add(int(thread.id))

        try:
            await thread.add_user(discord.Object(id=int(reopened["user_id"])))
        except (discord.Forbidden, discord.HTTPException):
            pass

        guild_lang = await _get_guild_lang(self.bot, interaction.guild.id)
        reopen_notice = template.info(
            title=get_string("tickets.reopened_title", guild_lang),
            message=get_string(
                "tickets.reopened_message",
                guild_lang,
                number=int(reopened["ticket_number"]),
                staff=interaction.user.mention,
            ),
        )
        if closed_notice_message is not None:
            try:
                await closed_notice_message.edit(
                    view=reopen_notice,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass
        else:
            try:
                await thread.send(
                    view=reopen_notice,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except (discord.Forbidden, discord.HTTPException):
                pass

        controls_view = build_controls_view(
            reopened,
            cfg,
            guild_lang,
            self.handle_claim_button,
            self.handle_close_button,
            closed=False,
            transfer_callback=self.handle_transfer_button,
            reopen_callback=self.handle_reopen_button,
            snippet_callback=self.handle_snippet_button,
        )
        try:
            await thread.send(
                view=controls_view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.Forbidden, discord.HTTPException):
            pass

        await interaction.followup.send(
            view=template.success(
                title=get_string("tickets.reopened_title", lang),
                message=get_string(
                    "tickets.reopened_message",
                    lang,
                    number=int(reopened["ticket_number"]),
                    staff=interaction.user.mention,
                ),
            ),
            ephemeral=True,
        )

    async def transfer_ticket_in_thread(
        self,
        interaction: discord.Interaction,
        *,
        target_member: Optional[discord.abc.User] = None,
        target_role: Optional[discord.Role] = None,
        control_message: Optional[discord.Message] = None,
        thread: Optional[discord.Thread] = None,
        edit_picker: bool = False,
    ):
        await _defer_if_needed(interaction, ephemeral=not edit_picker, thinking=not edit_picker)
        lang = await resolve_locale(interaction)
        target_thread = thread or (
            interaction.channel if isinstance(interaction.channel, discord.Thread) else None
        )
        if not interaction.guild or target_thread is None:
            return await self._send_error(interaction, lang, "tickets.not_a_ticket")

        if target_member is None and target_role is None:
            return await self._send_error(interaction, lang, "tickets.transfer_need_target")
        if target_member is not None and getattr(target_member, "bot", False):
            return await self._send_error(interaction, lang, "tickets.transfer_invalid_member")
        if target_role is not None and int(target_role.id) == int(interaction.guild.id):
            return await self._send_error(interaction, lang, "tickets.transfer_invalid_role")

        if not db.enabled:
            return await self._send_error(interaction, lang, "tickets.db_unavailable")

        ticket = await db.get_ticket_by_thread(target_thread.id)
        if not ticket:
            return await self._send_error(interaction, lang, "tickets.not_a_ticket")
        if ticket.get("status") == "closed":
            return await self._send_error(interaction, lang, "tickets.already_closed")

        cfg = await db.get_ticket_config(interaction.guild.id) or default_ticket_config(interaction.guild.id)
        if not self.is_staff(interaction.user, cfg, ticket):
            return await self._send_error(interaction, lang, "tickets.not_staff")

        new_roles: Optional[List[int]] = None
        if target_role is not None:
            existing_roles = list(ticket.get("routed_role_ids") or cfg.get("support_role_ids") or [])
            if int(target_role.id) not in existing_roles:
                existing_roles.append(int(target_role.id))
            new_roles = existing_roles[:MAX_ROUTING_ROLES]

        if target_member is not None:
            try:
                await target_thread.add_user(target_member)
            except (discord.Forbidden, discord.HTTPException):
                pass

        updated = await db.transfer_ticket(
            target_thread.id,
            new_staff_id=int(target_member.id) if target_member is not None else None,
            routed_role_ids=new_roles,
        )
        if not updated:
            return await self._send_error(interaction, lang, "tickets.already_closed")

        guild_lang = await _get_guild_lang(self.bot, interaction.guild.id)
        _transfer_targets = []
        if target_member is not None:
            _transfer_targets.append(target_member.mention)
        if target_role is not None:
            _transfer_targets.append(target_role.mention)
        await self._emit_ticket_mod_log(
            interaction.guild.id,
            "thread_update",
            "tickets.mod_log.transferred",
            guild_lang,
            action_by=interaction.user,
            number=f"{int(updated["ticket_number"]):04d}",
            thread=target_thread.mention,
            actor=interaction.user.mention,
            target=", ".join(_transfer_targets) if _transfer_targets else get_string("tickets.none", guild_lang),
        )
        if control_message is not None:
            try:
                refreshed = build_controls_view(
                    updated,
                    cfg,
                    guild_lang,
                    self.handle_claim_button,
                    self.handle_close_button,
                    closed=False,
                    transfer_callback=self.handle_transfer_button,
                    reopen_callback=self.handle_reopen_button,
                    snippet_callback=self.handle_snippet_button,
                )
                await control_message.edit(view=refreshed)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass

        def _fmt_notice(target_lang: str) -> str:
            if target_member is not None and target_role is not None:
                return get_string(
                    "tickets.transferred_both_message",
                    target_lang,
                    actor=interaction.user.mention,
                    member=target_member.mention,
                    role=target_role.mention,
                )
            if target_member is not None:
                return get_string(
                    "tickets.transferred_member_message",
                    target_lang,
                    actor=interaction.user.mention,
                    member=target_member.mention,
                )
            return get_string(
                "tickets.escalated_role_message",
                target_lang,
                actor=interaction.user.mention,
                role=target_role.mention,
            )

        notice_view = template.info(
            title=get_string("tickets.transferred_title", guild_lang),
            message=_fmt_notice(guild_lang),
        )
        allowed = discord.AllowedMentions(
            users=[discord.Object(id=int(target_member.id))] if target_member is not None else False,
            roles=[discord.Object(id=int(target_role.id))] if target_role is not None else False,
        )
        try:
            await target_thread.send(
                view=notice_view,
                allowed_mentions=allowed,
            )
        except (discord.Forbidden, discord.HTTPException):
            pass

        confirm_view = template.success(
            title=get_string("tickets.transferred_title", lang),
            message=_fmt_notice(lang),
        )
        if edit_picker:
            await _edit_interaction_view(interaction, confirm_view)
        elif interaction.response.is_done():
            await interaction.followup.send(view=confirm_view, ephemeral=True)
        else:
            await interaction.response.send_message(view=confirm_view, ephemeral=True)

    async def run_inactivity_sweep(
        self,
        *,
        now: Optional[datetime.datetime] = None,
        pace_seconds: float = 0.5,
    ) -> dict:
        """Scans guilds with auto-close enabled, sends idle warnings, and closes stale tickets."""
        summary = {"warned": 0, "closed": 0, "reconciled": 0}
        if not db.enabled:
            return summary

        now_dt = now or discord.utils.utcnow()
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=datetime.timezone.utc)

        configs = await db.get_guilds_with_auto_close()
        for cfg in configs:
            guild = self.bot.get_guild(int(cfg["guild_id"])) if hasattr(self.bot, "get_guild") else None
            if guild is None:
                continue
            warn_hours = max(1, int(cfg.get("inactivity_warn_hours", DEFAULT_INACTIVITY_WARN_HOURS)))
            close_hours = max(warn_hours + 1, int(cfg.get("inactivity_close_hours", DEFAULT_INACTIVITY_CLOSE_HOURS)))
            guild_lang = await _get_guild_lang(self.bot, guild.id)
            open_tickets = await db.get_open_tickets_for_guild(guild.id)

            for ticket in open_tickets:
                anchor = ticket.get("last_activity_at") or ticket.get("created_at")
                if anchor is None:
                    continue
                if anchor.tzinfo is None:
                    anchor = anchor.replace(tzinfo=datetime.timezone.utc)

                thread = await _resolve_thread(self.bot, guild, ticket.get("thread_id"))
                if thread is None or (getattr(thread, "archived", False) and getattr(thread, "locked", False)):
                    await db.close_ticket(int(ticket["thread_id"]), None, "Thread deleted or archived externally")
                    summary["reconciled"] += 1
                    continue

                elapsed = now_dt - anchor
                if elapsed >= datetime.timedelta(hours=close_hours):
                    await self._finalize_ticket_close(
                        guild,
                        thread,
                        cfg,
                        closer_id=None,
                        closer_mention=get_string("tickets.auto_close_actor", guild_lang),
                        reason=get_string("tickets.auto_close_reason", guild_lang, hours=close_hours),
                    )
                    summary["closed"] += 1
                    if pace_seconds > 0:
                        await asyncio.sleep(pace_seconds)
                elif elapsed >= datetime.timedelta(hours=warn_hours) and ticket.get("inactivity_warned_at") is None:
                    if getattr(thread, "archived", False) and not getattr(thread, "locked", False):
                        try:
                            await thread.edit(archived=False)
                        except (discord.Forbidden, discord.HTTPException):
                            pass
                    remaining_hours = max(1, close_hours - warn_hours)
                    warn_view = template.warning(
                        title=get_string("tickets.inactivity_warn_title", guild_lang),
                        message=get_string(
                            "tickets.inactivity_warn_message",
                            guild_lang,
                            opener=f"<@{int(ticket['user_id'])}>",
                            idle_hours=warn_hours,
                            remaining_hours=remaining_hours,
                        ),
                    )
                    try:
                        await thread.send(
                            view=warn_view,
                            allowed_mentions=discord.AllowedMentions(users=True),
                        )
                    except (discord.Forbidden, discord.HTTPException):
                        pass
                    await db.mark_ticket_inactivity_warned(int(ticket["thread_id"]))
                    summary["warned"] += 1
                    if pace_seconds > 0:
                        await asyncio.sleep(pace_seconds)
        return summary

    # ==================== SLASH COMMANDS (/ticket ...) ====================

    async def _open_config_dashboard(self, interaction: discord.Interaction, page: int = 0):
        await _defer_if_needed(interaction, ephemeral=True)
        lang = await resolve_locale(interaction)
        if not interaction.guild:
            return await self._send_error(interaction, lang, "tickets.dashboard.server_only", followup=True)
        if not interaction.user.guild_permissions.manage_guild:
            return await self._send_error(interaction, lang, "tickets.missing_user_perms", followup=True)
        if not db.enabled:
            return await self._send_error(interaction, lang, "tickets.db_unavailable", followup=True)

        view = TicketConfigView(
            self.bot,
            getattr(self.bot, "server_settings", None),
            interaction.guild,
            interaction.user,
            page=page,
        )
        await view.build()
        await interaction.followup.send(view=view, ephemeral=True)

    @ticket_group.command(name="setup", description="Open the interactive ticket setup and settings menu")
    async def cmd_setup(self, interaction: discord.Interaction):
        await self._open_config_dashboard(interaction, page=0)

    @ticket_group.command(name="settings", description="Open the interactive ticket settings menu")
    async def cmd_settings(self, interaction: discord.Interaction):
        await self._open_config_dashboard(interaction, page=0)

    @ticket_group.command(name="open", description="Open a new private support ticket thread")
    @app_commands.describe(topic="Optional summary of your issue or question")
    async def cmd_open(self, interaction: discord.Interaction, topic: Optional[str] = ""):
        await _defer_if_needed(interaction, ephemeral=True)
        lang = await resolve_locale(interaction)
        if interaction.guild and db.enabled:
            cfg = await db.get_ticket_config(interaction.guild.id)
            if cfg and cfg.get("enabled") and (cfg.get("categories") or []):
                picker = TicketCategoryPickerView(
                    self,
                    cfg["categories"],
                    interaction.user,
                    lang,
                    initial_topic=(topic or "").strip(),
                )
                await picker.build()
                return await interaction.followup.send(view=picker, ephemeral=True)
        await self.create_ticket_for_user(interaction, topic=topic or "")

    @ticket_group.command(name="claim", description="Claim this ticket as a support staff member")
    async def cmd_claim(self, interaction: discord.Interaction):
        await self.claim_ticket_in_thread(interaction)

    @ticket_group.command(name="close", description="Close and archive the current ticket thread")
    @app_commands.describe(reason="Optional reason for closing this ticket")
    async def cmd_close(self, interaction: discord.Interaction, reason: Optional[str] = ""):
        await self.close_ticket_in_thread(interaction, reason=reason or "")

    @ticket_group.command(name="reopen", description="Reopen a closed support ticket thread")
    async def cmd_reopen(self, interaction: discord.Interaction):
        await self.reopen_ticket_in_thread(interaction)

    @ticket_group.command(name="transfer", description="Transfer this ticket to another staff member or escalate to a role")
    @app_commands.describe(
        member="Support staff member to assign this ticket to",
        role="Support role to escalate/route this ticket to",
    )
    async def cmd_transfer(
        self,
        interaction: discord.Interaction,
        member: Optional[discord.Member] = None,
        role: Optional[discord.Role] = None,
    ):
        await self.transfer_ticket_in_thread(
            interaction,
            target_member=member,
            target_role=role,
        )

    @ticket_group.command(name="stats", description="View support ticket CSAT ratings and staff performance")
    @app_commands.describe(staff="Optional staff member to filter stats for")
    async def cmd_stats(
        self,
        interaction: discord.Interaction,
        staff: Optional[discord.Member] = None,
    ):
        await _defer_if_needed(interaction, ephemeral=True)
        lang = await resolve_locale(interaction)
        if not interaction.guild:
            return await self._send_error(interaction, lang, "tickets.dashboard.server_only", followup=True)
        if not db.enabled:
            return await self._send_error(interaction, lang, "tickets.db_unavailable", followup=True)

        cfg = await db.get_ticket_config(interaction.guild.id) or default_ticket_config(interaction.guild.id)
        if not self.is_staff(interaction.user, cfg):
            return await self._send_error(interaction, lang, "tickets.not_staff", followup=True)

        stats = await db.get_staff_rating_stats(
            interaction.guild.id,
            staff_id=staff.id if staff is not None else None,
        )
        avg = stats.get("average_rating")
        avg_str = f"{avg:.2f}/5" if avg is not None else get_string("tickets.stats.no_ratings", lang)

        overview = get_string(
            "tickets.stats.overview",
            lang,
            total=stats.get("total_tickets", 0),
            open_count=stats.get("open_tickets", 0),
            closed_count=stats.get("closed_tickets", 0),
            rated_count=stats.get("rated_count", 0),
            avg=avg_str,
        )
        dist = stats.get("distribution") or {}
        dist_line = get_string(
            "tickets.stats.distribution_line",
            lang,
            r5=dist.get(5, 0),
            r4=dist.get(4, 0),
            r3=dist.get(3, 0),
            r2=dist.get(2, 0),
            r1=dist.get(1, 0),
        )
        lines = [overview, dist_line, "", f"**{get_string('tickets.stats.staff_header', lang)}**"]
        breakdown = stats.get("staff_breakdown") or []
        if breakdown:
            for row in breakdown:
                r_avg = (
                    f"{row['average_rating']:.2f}/5"
                    if row.get("average_rating") is not None
                    else get_string("tickets.stats.no_ratings", lang)
                )
                lines.append(
                    get_string(
                        "tickets.stats.staff_row",
                        lang,
                        staff=f"<@{int(row['staff_id'])}>",
                        handled=int(row.get("handled_count", 0)),
                        rated=int(row.get("rated_count", 0)),
                        avg=r_avg,
                    )
                )
        else:
            lines.append(get_string("tickets.stats.no_staff_data", lang))

        title = (
            get_string("tickets.stats.staff_title", lang, staff=staff.display_name)
            if staff is not None
            else get_string("tickets.stats.title", lang, server=interaction.guild.name)
        )
        await interaction.followup.send(
            view=template.info(title=title, message="\n".join(lines)[:3800]),
            ephemeral=True,
        )

    @ticket_group.command(name="list", description="View the server's open/active or closed ticket queue")
    @app_commands.describe(status="Which tickets to show")
    @app_commands.choices(
        status=[
            app_commands.Choice(name="Open & Claimed", value="active"),
            app_commands.Choice(name="Open (Unclaimed)", value="open"),
            app_commands.Choice(name="Claimed", value="claimed"),
            app_commands.Choice(name="Closed", value="closed"),
            app_commands.Choice(name="All", value="all"),
        ]
    )
    async def cmd_list(
        self,
        interaction: discord.Interaction,
        status: Optional[str] = "active",
    ):
        await _defer_if_needed(interaction, ephemeral=True)
        lang = await resolve_locale(interaction)
        if not interaction.guild:
            return await self._send_error(interaction, lang, "tickets.dashboard.server_only", followup=True)
        if not db.enabled:
            return await self._send_error(interaction, lang, "tickets.db_unavailable", followup=True)

        cfg = await db.get_ticket_config(interaction.guild.id) or default_ticket_config(interaction.guild.id)
        if not self.is_staff(interaction.user, cfg):
            return await self._send_error(interaction, lang, "tickets.not_staff", followup=True)

        view = TicketQueueView(
            self.bot,
            interaction.guild,
            interaction.user,
            initial_filter=(status or "active"),
        )
        await view.build()
        await interaction.followup.send(view=view, ephemeral=True)

    @ticket_group.command(name="snippet", description="Send a saved staff canned response inside this ticket")
    @app_commands.describe(name="Saved snippet shortcut name")
    async def cmd_snippet(self, interaction: discord.Interaction, name: str):
        await self.send_snippet_to_thread(interaction, name)

    @cmd_snippet.autocomplete("name")
    async def cmd_snippet_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> List[app_commands.Choice[str]]:
        if not interaction.guild or not db.enabled:
            return []
        snippets = await db.list_ticket_snippets(interaction.guild.id)
        needle = (current or "").strip().lower()
        choices: List[app_commands.Choice[str]] = []
        for s in snippets:
            sname = str(s.get("name") or "")
            stitle = str(s.get("title") or "").strip()
            if needle and needle not in sname.lower() and needle not in stitle.lower():
                continue
            label = f"{sname} — {stitle}" if stitle else sname
            choices.append(app_commands.Choice(name=label[:100], value=sname[:100]))
            if len(choices) >= 25:
                break
        return choices

    @ticket_group.command(name="snippets", description="Create, edit, or delete server staff canned responses")
    @app_commands.default_permissions(manage_guild=True)
    async def cmd_snippets(self, interaction: discord.Interaction):
        await _defer_if_needed(interaction, ephemeral=True)
        lang = await resolve_locale(interaction)
        if not interaction.guild:
            return await self._send_error(interaction, lang, "tickets.dashboard.server_only", followup=True)
        if not interaction.user.guild_permissions.manage_guild:
            return await self._send_error(interaction, lang, "tickets.missing_user_perms", followup=True)
        if not db.enabled:
            return await self._send_error(interaction, lang, "tickets.db_unavailable", followup=True)

        view = TicketSnippetsView(interaction.guild, interaction.user)
        await view.build()
        await interaction.followup.send(view=view, ephemeral=True)

    @ticket_group.command(name="add", description="Add a member to the current ticket thread")
    @app_commands.describe(member="Member to add to this ticket")
    async def cmd_add(self, interaction: discord.Interaction, member: discord.Member):
        await _defer_if_needed(interaction, ephemeral=True)
        lang = await resolve_locale(interaction)
        if not isinstance(interaction.channel, discord.Thread):
            return await self._send_error(interaction, lang, "tickets.not_a_ticket", followup=True)
        if not db.enabled:
            return await self._send_error(interaction, lang, "tickets.db_unavailable", followup=True)

        ticket = await db.get_ticket_by_thread(interaction.channel.id)
        if not ticket:
            return await self._send_error(interaction, lang, "tickets.not_a_ticket", followup=True)
        if ticket.get("status") == "closed":
            return await self._send_error(interaction, lang, "tickets.already_closed", followup=True)

        cfg = await db.get_ticket_config(interaction.guild.id) or default_ticket_config(interaction.guild.id)
        if not self.is_staff(interaction.user, cfg, ticket):
            return await self._send_error(interaction, lang, "tickets.not_staff", followup=True)

        try:
            await interaction.channel.add_user(member)
        except (discord.Forbidden, discord.HTTPException) as exc:
            return await self._send_error(
                interaction,
                lang,
                "tickets.member_update_failed",
                followup=True,
                member=member.mention,
                error=str(exc),
            )

        await interaction.followup.send(
            view=template.success(
                title=get_string("tickets.added_user_title", lang),
                message=get_string("tickets.added_user_message", lang, member=member.mention),
            ),
            ephemeral=True,
        )

    @ticket_group.command(name="remove", description="Remove a member from the current ticket thread")
    @app_commands.describe(member="Member to remove from this ticket")
    async def cmd_remove(self, interaction: discord.Interaction, member: discord.Member):
        await _defer_if_needed(interaction, ephemeral=True)
        lang = await resolve_locale(interaction)
        if not isinstance(interaction.channel, discord.Thread):
            return await self._send_error(interaction, lang, "tickets.not_a_ticket", followup=True)
        if not db.enabled:
            return await self._send_error(interaction, lang, "tickets.db_unavailable", followup=True)

        ticket = await db.get_ticket_by_thread(interaction.channel.id)
        if not ticket:
            return await self._send_error(interaction, lang, "tickets.not_a_ticket", followup=True)
        if ticket.get("status") == "closed":
            return await self._send_error(interaction, lang, "tickets.already_closed", followup=True)

        cfg = await db.get_ticket_config(interaction.guild.id) or default_ticket_config(interaction.guild.id)
        if not self.is_staff(interaction.user, cfg, ticket):
            return await self._send_error(interaction, lang, "tickets.not_staff", followup=True)

        if int(member.id) == int(ticket["user_id"]):
            return await self._send_error(interaction, lang, "tickets.cannot_remove_opener", followup=True)

        try:
            await interaction.channel.remove_user(member)
        except (discord.Forbidden, discord.HTTPException) as exc:
            return await self._send_error(
                interaction,
                lang,
                "tickets.member_update_failed",
                followup=True,
                member=member.mention,
                error=str(exc),
            )

        await interaction.followup.send(
            view=template.success(
                title=get_string("tickets.removed_user_title", lang),
                message=get_string("tickets.removed_user_message", lang, member=member.mention),
            ),
            ephemeral=True,
        )

    # ==================== LISTENERS ====================

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if not db.enabled:
            return
        if getattr(message.author, "bot", False) or message.guild is None:
            return
        if not isinstance(message.channel, discord.Thread):
            return
        if not self._active_threads_loaded:
            await self._sync_active_ticket_threads()
        if int(message.channel.id) not in self._active_ticket_threads:
            return
        ticket = await db.get_ticket_by_thread(message.channel.id)
        if not ticket or ticket.get("status") not in ("open", "claimed"):
            self._active_ticket_threads.discard(int(message.channel.id))
            return
        await db.touch_ticket_activity(message.channel.id)

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        if getattr(interaction, "type", None) != discord.InteractionType.component:
            return
        data = getattr(interaction, "data", None) or {}
        custom_id = str(data.get("custom_id") or "")
        match = RATING_CUSTOM_ID_RE.match(custom_id)
        if match:
            await self.handle_rating_interaction(interaction, int(match.group(1)), int(match.group(2)))
            return
        comment_match = RATING_COMMENT_CUSTOM_ID_RE.match(custom_id)
        if comment_match:
            await self.handle_rating_comment_button(interaction, int(comment_match.group(1)))

    @commands.Cog.listener()
    async def on_raw_thread_delete(self, payload: discord.RawThreadDeleteEvent):
        self._active_ticket_threads.discard(int(payload.thread_id))
        if not db.enabled:
            return
        ticket = await db.get_ticket_by_thread(payload.thread_id)
        if ticket and ticket.get("status") != "closed":
            await db.close_ticket(payload.thread_id, None, "Thread deleted")

    @commands.Cog.listener()
    async def on_thread_update(self, before: discord.Thread, after: discord.Thread):
        if not db.enabled:
            return
        if (after.archived and after.locked) and not (before.archived and before.locked):
            self._active_ticket_threads.discard(int(after.id))
            ticket = await db.get_ticket_by_thread(after.id)
            if ticket and ticket.get("status") != "closed":
                await db.close_ticket(after.id, None, "Thread archived and locked externally")


async def setup(bot: commands.Bot):
    cog = TicketsCog(bot)
    await bot.add_cog(cog)


# ==================== AI SETTINGS REGISTRY ====================


def _register_ticket_settings():
    try:
        from core.settings_registry import SettingValidationError, register_setting
    except ImportError:
        return

    async def _get_cfg(ctx: dict) -> Optional[dict]:
        guild_id = ctx.get("guild_id") or getattr(ctx.get("guild"), "id", None)
        if not guild_id or not db.enabled:
            return None
        return await db.get_ticket_config(int(guild_id))

    async def _save_field(field: str, new_raw: Any, ctx: dict):
        guild_id = ctx.get("guild_id") or getattr(ctx.get("guild"), "id", None)
        if not guild_id:
            raise SettingValidationError(f"Guild context is required to change tickets.{field}.")
        if not db.enabled:
            raise SettingValidationError("Database is unavailable, so ticket settings cannot be saved right now.")
        gid = int(guild_id)
        cfg = await db.get_ticket_config(gid) or default_ticket_config(gid)
        if field == "panel_channel_id" and cfg.get("panel_channel_id") != new_raw:
            cfg["panel_message_id"] = None
        cfg[field] = new_raw
        await db.save_ticket_config(gid, cfg)

    async def _refresh_panel_on_change(old_raw: Any, new_raw: Any, ctx: dict):
        guild = ctx.get("guild")
        bot_inst = ctx.get("bot")
        if guild is None or bot_inst is None or not db.enabled:
            return None
        cfg = await db.get_ticket_config(guild.id)
        if not cfg or not cfg.get("enabled") or not cfg.get("panel_channel_id"):
            return None
        try:
            msg, _ = await post_or_update_ticket_panel(bot_inst, guild, cfg, repost=False)
            return {"panel_refreshed": True, "panel_message_id": int(msg.id) if msg else None}
        except Exception as exc:
            return {"panel_refreshed": False, "warning": str(exc)}

    def _make_getter(field: str, default_val: Any):
        async def _getter(settings_dict: dict, ctx: dict):
            cfg = await _get_cfg(ctx)
            if not cfg or field not in cfg or cfg[field] is None:
                return default_val, False
            return cfg[field], True

        return _getter

    def _make_setter(field: str):
        async def _setter(settings_dict: dict, new_raw: Any, ctx: dict):
            await _save_field(field, new_raw, ctx)

        return _setter

    register_setting(
        key="tickets.enabled",
        description="Enable or disable opening new private-thread support tickets.",
        value_type="bool",
        default=False,
        getter=_make_getter("enabled", False),
        setter=_make_setter("enabled"),
        category="tickets",
        source="tickets",
    )
    register_setting(
        key="tickets.panel_channel_id",
        description="Text channel where the ticket panel is posted and private ticket threads are created.",
        value_type="channel_id",
        channel_types=("text",),
        default=None,
        nullable=True,
        getter=_make_getter("panel_channel_id", None),
        setter=_make_setter("panel_channel_id"),
        on_change=_refresh_panel_on_change,
        category="tickets",
        source="tickets",
    )
    register_setting(
        key="tickets.log_channel_id",
        description="Optional text channel where closed ticket transcripts are posted.",
        value_type="channel_id",
        channel_types=("text",),
        default=None,
        nullable=True,
        getter=_make_getter("log_channel_id", None),
        setter=_make_setter("log_channel_id"),
        category="tickets",
        source="tickets",
    )
    register_setting(
        key="tickets.support_role_ids",
        description="List of support staff role IDs that are pinged into new private ticket threads and can claim/close tickets.",
        value_type="role_id_list",
        default=[],
        max_items=10,
        getter=_make_getter("support_role_ids", []),
        setter=_make_setter("support_role_ids"),
        category="tickets",
        source="tickets",
    )
    register_setting(
        key="tickets.max_open_per_user",
        description="Maximum number of open tickets a single user can have at the same time (1-10).",
        value_type="int",
        default=DEFAULT_MAX_OPEN_PER_USER,
        min_value=1,
        max_value=MAX_USER_LIMIT,
        getter=_make_getter("max_open_per_user", DEFAULT_MAX_OPEN_PER_USER),
        setter=_make_setter("max_open_per_user"),
        category="tickets",
        source="tickets",
    )
    register_setting(
        key="tickets.max_open_per_guild",
        description="Maximum total open tickets allowed on the server at once (1-500).",
        value_type="int",
        default=DEFAULT_MAX_OPEN_PER_GUILD,
        min_value=1,
        max_value=MAX_GUILD_LIMIT,
        getter=_make_getter("max_open_per_guild", DEFAULT_MAX_OPEN_PER_GUILD),
        setter=_make_setter("max_open_per_guild"),
        category="tickets",
        source="tickets",
    )
    register_setting(
        key="tickets.cooldown_seconds",
        description="Cooldown in seconds between opening tickets for non-staff members (0-86400).",
        value_type="int",
        default=DEFAULT_COOLDOWN_SECONDS,
        min_value=0,
        max_value=MAX_COOLDOWN_SECONDS,
        getter=_make_getter("cooldown_seconds", DEFAULT_COOLDOWN_SECONDS),
        setter=_make_setter("cooldown_seconds"),
        category="tickets",
        source="tickets",
    )
    register_setting(
        key="tickets.panel_title",
        description="Custom title displayed on the ticket panel message (empty uses localized default).",
        value_type="str",
        default="",
        max_length=100,
        getter=_make_getter("panel_title", ""),
        setter=_make_setter("panel_title"),
        on_change=_refresh_panel_on_change,
        category="tickets",
        source="tickets",
    )
    register_setting(
        key="tickets.panel_description",
        description="Custom description displayed on the ticket panel message (empty uses localized default).",
        value_type="str",
        default="",
        max_length=1000,
        getter=_make_getter("panel_description", ""),
        setter=_make_setter("panel_description"),
        on_change=_refresh_panel_on_change,
        category="tickets",
        source="tickets",
    )
    register_setting(
        key="tickets.button_label",
        description="Custom label for the Open Ticket button (empty uses localized default).",
        value_type="str",
        default="",
        max_length=80,
        getter=_make_getter("button_label", ""),
        setter=_make_setter("button_label"),
        on_change=_refresh_panel_on_change,
        category="tickets",
        source="tickets",
    )
    register_setting(
        key="tickets.panel_footer",
        description="Custom footer text displayed on the ticket panel message (empty uses localized default).",
        value_type="str",
        default="",
        max_length=200,
        getter=_make_getter("panel_footer", ""),
        setter=_make_setter("panel_footer"),
        on_change=_refresh_panel_on_change,
        category="tickets",
        source="tickets",
    )
    register_setting(
        key="tickets.panel_footer_enabled",
        description="Whether the footer is shown on the ticket panel message (false removes the footer).",
        value_type="bool",
        default=True,
        getter=_make_getter("panel_footer_enabled", True),
        setter=_make_setter("panel_footer_enabled"),
        on_change=_refresh_panel_on_change,
        category="tickets",
        source="tickets",
    )
    def _categories_from_ai(ai_val: Any, current_raw: Any, ctx: dict):
        try:
            return normalize_ticket_categories(ai_val)
        except ValueError as exc:
            raise SettingValidationError(str(exc)) from exc

    register_setting(
        key="tickets.categories",
        description=(
            "Optional list of ticket categories and sub-categories with optional per-category/sub-category "
            "support_role_ids routing and up to 4 custom modal form_fields. Accepts "
            "[{name, description?, support_role_ids?, form_fields?, subcategories?: [str|{name, description?, support_role_ids?, form_fields?}]}] "
            "or {category_name: [sub1, sub2]}."
        ),
        value_type="custom",
        default=[],
        format_hint=(
            "List of {name, description?, support_role_ids?, form_fields?, subcategories?: [...]} OR "
            "dict {category_name: [subcategory_names]} (pass [] to clear)"
        ),
        from_ai=_categories_from_ai,
        getter=_make_getter("categories", []),
        setter=_make_setter("categories"),
        category="tickets",
        source="tickets",
    )
    register_setting(
        key="tickets.auto_add_owner",
        description="Silently add the server owner to newly created private ticket threads without pinging them (default true).",
        value_type="bool",
        default=True,
        getter=_make_getter("auto_add_owner", True),
        setter=_make_setter("auto_add_owner"),
        category="tickets",
        source="tickets",
    )
    register_setting(
        key="tickets.auto_close_enabled",
        description="Enable automatic warning and closing of inactive open tickets after configurable hours (default false).",
        value_type="bool",
        default=False,
        getter=_make_getter("auto_close_enabled", False),
        setter=_make_setter("auto_close_enabled"),
        category="tickets",
        source="tickets",
    )
    register_setting(
        key="tickets.inactivity_warn_hours",
        description="Hours of inactivity before posting an idle warning in an open ticket (1-720, default 48).",
        value_type="int",
        default=DEFAULT_INACTIVITY_WARN_HOURS,
        min_value=1,
        max_value=MAX_INACTIVITY_WARN_HOURS,
        getter=_make_getter("inactivity_warn_hours", DEFAULT_INACTIVITY_WARN_HOURS),
        setter=_make_setter("inactivity_warn_hours"),
        category="tickets",
        source="tickets",
    )
    register_setting(
        key="tickets.inactivity_close_hours",
        description="Hours of inactivity before automatically closing and archiving an idle ticket (2-1440, default 72).",
        value_type="int",
        default=DEFAULT_INACTIVITY_CLOSE_HOURS,
        min_value=2,
        max_value=MAX_INACTIVITY_CLOSE_HOURS,
        getter=_make_getter("inactivity_close_hours", DEFAULT_INACTIVITY_CLOSE_HOURS),
        setter=_make_setter("inactivity_close_hours"),
        category="tickets",
        source="tickets",
    )
    register_setting(
        key="tickets.transcript_format",
        description="Transcript file format attached when a ticket is closed ('txt' default, or 'html').",
        value_type="enum",
        choices=["txt", "html"],
        default=DEFAULT_TRANSCRIPT_FORMAT,
        getter=_make_getter("transcript_format", DEFAULT_TRANSCRIPT_FORMAT),
        setter=_make_setter("transcript_format"),
        category="tickets",
        source="tickets",
    )
    register_setting(
        key="tickets.dm_transcript_enabled",
        description="DM the ticket opener their transcript automatically when a ticket is closed (default false).",
        value_type="bool",
        default=False,
        getter=_make_getter("dm_transcript_enabled", False),
        setter=_make_setter("dm_transcript_enabled"),
        category="tickets",
        source="tickets",
    )
    register_setting(
        key="tickets.rating_enabled",
        description="DM the ticket opener a 1-5 star support rating prompt when a ticket is closed (default false).",
        value_type="bool",
        default=False,
        getter=_make_getter("rating_enabled", False),
        setter=_make_setter("rating_enabled"),
        category="tickets",
        source="tickets",
    )
    register_setting(
        key="tickets.rating_comment_enabled",
        description="Offer an optional written feedback comment button after a user submits a 1-5 ticket rating (default true).",
        value_type="bool",
        default=True,
        getter=_make_getter("rating_comment_enabled", True),
        setter=_make_setter("rating_comment_enabled"),
        category="tickets",
        source="tickets",
    )
    register_setting(
        key="tickets.log_ratings_enabled",
        description="Post a compact rating alert card to the ticket log channel when a user submits a rating or comment (default true).",
        value_type="bool",
        default=True,
        getter=_make_getter("log_ratings_enabled", True),
        setter=_make_setter("log_ratings_enabled"),
        category="tickets",
        source="tickets",
    )
    register_setting(
        key="tickets.welcome_message",
        description="Custom welcome message posted inside newly created private ticket threads.",
        value_type="str",
        default="",
        max_length=1500,
        getter=_make_getter("welcome_message", ""),
        setter=_make_setter("welcome_message"),
        category="tickets",
        source="tickets",
    )


_register_ticket_settings()
