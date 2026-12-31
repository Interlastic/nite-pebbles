from collections import OrderedDict
import datetime
import io
import time
import discord
from .base import get_log_lang, send_log_message
from locales import get_string
from ..ui import LoggingFlags

# Bounded, short-lived in-memory TTL cache for edit/delete audit logging (strictly in RAM).
MESSAGE_CACHE_TTL_SECONDS = 30 * 60
MESSAGE_CACHE_MAX_PER_GUILD = 500
_EDIT_DELETE_FLAGS = LoggingFlags.MESSAGE_EDIT | LoggingFlags.MESSAGE_DELETE | LoggingFlags.BULK_DELETE
_message_cache: dict[int, OrderedDict[int, dict]] = {}


def clear_guild_cache(guild_id: int) -> None:
    """Clear the in-memory message audit cache for a guild."""
    _message_cache.pop(int(guild_id), None)


def clear_all_caches() -> None:
    """Clear all in-memory message audit caches."""
    _message_cache.clear()


async def _is_privacy_opted_out(user_id) -> bool:
    """Check whether a user opted out of non-security message caching/logging."""
    if not user_id:
        return False
    try:
        import core.db_manager as db_mod
        db_inst = getattr(db_mod, "db", None)
        if db_inst is None or not getattr(db_inst, "enabled", True):
            return False
        return bool(await db_inst.get_user_info(int(user_id), "privacy_opt_out"))
    except Exception:
        return False


def _prune_guild_cache(guild_id: int, now: float | None = None) -> OrderedDict[int, dict] | None:
    gid = int(guild_id)
    guild_cache = _message_cache.get(gid)
    if guild_cache is None:
        return None
    current = time.monotonic() if now is None else now
    expired_ids = [
        mid for mid, entry in guild_cache.items()
        if (current - entry["cached_at"]) >= MESSAGE_CACHE_TTL_SECONDS
    ]
    for mid in expired_ids:
        guild_cache.pop(mid, None)
    while len(guild_cache) > MESSAGE_CACHE_MAX_PER_GUILD:
        guild_cache.popitem(last=False)
    if not guild_cache:
        _message_cache.pop(gid, None)
        return None
    return guild_cache


def _extract_poll_summary(poll) -> tuple[str, list[str]] | None:
    if not poll:
        return None
    raw_q = getattr(poll, "question", None)
    if isinstance(raw_q, dict):
        question = str(raw_q.get("text") or "Unknown")
    elif raw_q is not None and hasattr(raw_q, "text"):
        question = str(getattr(raw_q, "text") or "Unknown")
    elif isinstance(raw_q, str):
        question = raw_q or "Unknown"
    else:
        question = "Unknown"
    options = [
        str(getattr(ans, "text", "") or "")
        for ans in (getattr(poll, "answers", None) or [])
        if getattr(ans, "text", None) is not None
    ]
    return question, options


def _build_cache_entry(message, now: float | None = None) -> dict:
    attachments = [
        (getattr(att, "filename", "attachment"), getattr(att, "url", ""))
        for att in (getattr(message, "attachments", None) or [])
        if getattr(att, "url", None)
    ]
    author = getattr(message, "author", None)
    channel = getattr(message, "channel", None)
    return {
        "content": getattr(message, "content", None) or "",
        "attachments": attachments,
        "attachment_filenames": [fn for fn, _ in attachments],
        "poll_summary": _extract_poll_summary(getattr(message, "poll", None)),
        "author_id": getattr(author, "id", None),
        "channel_id": getattr(channel, "id", None),
        "created_at": getattr(message, "created_at", None),
        "cached_at": time.monotonic() if now is None else now,
    }


def _store_cache_entry(guild_id: int, message_id: int, message) -> None:
    now = time.monotonic()
    gid = int(guild_id)
    mid = int(message_id)
    guild_cache = _prune_guild_cache(gid, now=now)
    if guild_cache is None:
        guild_cache = OrderedDict()
        _message_cache[gid] = guild_cache
    guild_cache[mid] = _build_cache_entry(message, now=now)
    guild_cache.move_to_end(mid)
    while len(guild_cache) > MESSAGE_CACHE_MAX_PER_GUILD:
        guild_cache.popitem(last=False)


def _get_cached_entry(guild_id: int, message_id: int, *, pop: bool = False) -> dict | None:
    guild_cache = _prune_guild_cache(int(guild_id))
    if guild_cache is None:
        return None
    if pop:
        entry = guild_cache.pop(int(message_id), None)
        if not guild_cache:
            _message_cache.pop(int(guild_id), None)
        return entry
    return guild_cache.get(int(message_id))


async def cache_message(bot, message) -> bool:
    """Store message metadata in the bounded RAM TTL cache if edit/delete logging is active."""
    guild = getattr(message, "guild", None)
    author = getattr(message, "author", None)
    if not guild or not author or getattr(author, "bot", False):
        return False

    settings = await bot.server_settings.get_settings(guild.id)
    if not settings.get("logging_enabled"):
        clear_guild_cache(guild.id)
        return False
    flags = settings.get("logging_flags_bitfield", 0)
    if not (flags & _EDIT_DELETE_FLAGS):
        clear_guild_cache(guild.id)
        return False

    if await _is_privacy_opted_out(getattr(author, "id", None)):
        _get_cached_entry(guild.id, message.id, pop=True)
        return False

    _store_cache_entry(guild.id, message.id, message)
    return True


async def handle_message_delete(bot, message):
    if not message.guild:
        return
    settings = await bot.server_settings.get_settings(message.guild.id)
    if not settings.get("logging_enabled"):
        clear_guild_cache(message.guild.id)
        return
    flags = settings.get("logging_flags_bitfield", 0)
    if not (flags & LoggingFlags.MESSAGE_DELETE):
        return

    cached = _get_cached_entry(message.guild.id, message.id, pop=True)
    author = getattr(message, "author", None)
    author_id = getattr(author, "id", None) or (cached.get("author_id") if cached else None)
    if await _is_privacy_opted_out(author_id):
        return

    lang = get_log_lang(message.guild, settings)
    raw_content = cached["content"] if cached is not None else getattr(message, "content", None)
    content_text = raw_content or get_string("moderation.logging.no_content", lang)
    action_by = None
    no_reason = get_string("moderation.logging.no_reason", lang)
    reason = no_reason
    me = getattr(message.guild, "me", None)
    if me and getattr(me.guild_permissions, "view_audit_log", False):
        async for entry in message.guild.audit_logs(limit=1, action=discord.AuditLogAction.message_delete):
            # Check if entry is for this user and is recent (within 10 seconds)
            time_diff = (datetime.datetime.now(datetime.timezone.utc) - entry.created_at).total_seconds()
            target_id = getattr(getattr(entry, "target", None), "id", None)
            if author_id and target_id == author_id and time_diff < 10:
                action_by = entry.user
                reason = entry.reason or no_reason
                break

    author_mention = author.mention if author is not None else f"<@{author_id}>"
    avatar_url = author.display_avatar.url if author is not None else None
    full_content = get_string(
        "moderation.logging.event_formats.message_delete",
        lang,
        author=author_mention,
        channel=message.channel.mention,
        content=content_text,
        url=message.channel.jump_url,
    )
    full_content += "\n" + get_string("moderation.logging.reason_line", lang, reason=reason)

    cached_attachments = cached["attachments"] if cached is not None else [
        (att.filename, att.url)
        for att in (getattr(message, "attachments", None) or [])
        if getattr(att, "url", None)
    ]
    if cached_attachments:
        urls = ", ".join([f"[{fn}]({url})" for fn, url in cached_attachments])
        full_content += get_string("moderation.logging.event_formats.attachments", lang, urls=urls)

    poll_summary = cached["poll_summary"] if cached is not None else _extract_poll_summary(getattr(message, "poll", None))
    if poll_summary:
        question, answer_texts = poll_summary
        if question == "Unknown":
            question = get_string("moderation.logging.unknown", lang)
        options = ", ".join([f"**{o}**" for o in answer_texts])
        full_content += get_string("moderation.logging.event_formats.poll_info", lang, question=question, options=options)

    await send_log_message(
        bot,
        message.guild.id,
        "message_remove",
        full_content,
        accessory_img=avatar_url,
        action_by=action_by,
    )


async def handle_message_edit(bot, before, after):
    if not after.guild or getattr(after.author, "bot", False):
        return
    settings = await bot.server_settings.get_settings(after.guild.id)
    if not settings.get("logging_enabled"):
        clear_guild_cache(after.guild.id)
        return
    flags = settings.get("logging_flags_bitfield", 0)
    if not (flags & LoggingFlags.MESSAGE_EDIT):
        return

    if await _is_privacy_opted_out(getattr(after.author, "id", None)):
        _get_cached_entry(after.guild.id, after.id, pop=True)
        return

    cached = _get_cached_entry(after.guild.id, after.id, pop=False)
    before_content = cached["content"] if cached is not None else (getattr(before, "content", None) or "")
    after_content = getattr(after, "content", None) or ""
    _store_cache_entry(after.guild.id, after.id, after)

    if before_content == after_content:
        return

    lang = get_log_lang(after.guild, settings)
    await send_log_message(
        bot,
        after.guild.id,
        "message_update",
        get_string(
            "moderation.logging.event_formats.message_edit",
            lang,
            author=after.author.mention,
            channel=after.channel.mention,
            before=before_content,
            after=after_content,
            url=after.jump_url,
        ),
        accessory_img=after.author.display_avatar.url,
    )


async def handle_bulk_message_delete(bot, messages):
    if not messages:
        return
    guild = messages[0].guild
    if not guild:
        return
    settings = await bot.server_settings.get_settings(guild.id)
    if not settings.get("logging_enabled"):
        clear_guild_cache(guild.id)
        return
    flags = settings.get("logging_flags_bitfield", 0)
    if not (flags & LoggingFlags.BULK_DELETE):
        return

    lang = get_log_lang(guild, settings)
    channel = messages[0].channel

    log_content = get_string("moderation.logging.event_formats.bulk_delete_file_header", lang, channel=channel.name, count=len(messages))

    for msg in reversed(messages):
        cached = _get_cached_entry(guild.id, msg.id, pop=True)
        author = getattr(msg, "author", None)
        author_id = getattr(author, "id", None) or (cached.get("author_id") if cached else None)
        if await _is_privacy_opted_out(author_id):
            continue

        msg_dt = (cached.get("created_at") if cached else None) or getattr(msg, "created_at", None)
        timestamp = msg_dt.strftime('%Y-%m-%d %H:%M:%S') if msg_dt else "unknown-time"
        cached_attachments = cached["attachments"] if cached is not None else [
            (att.filename, att.url)
            for att in (getattr(msg, "attachments", None) or [])
            if getattr(att, "url", None)
        ]
        attachments = ""
        if cached_attachments:
            attachments = get_string("moderation.logging.event_formats.bulk_delete_attachments", lang, urls=", ".join([url for _, url in cached_attachments]))

        msg_text = cached["content"] if cached is not None else getattr(msg, "content", None)
        line = f"[{timestamp}] {author} ({author_id}): {msg_text or get_string('moderation.logging.no_content', lang)}{attachments}\n"

        if len(log_content.encode('utf-8')) + len(line.encode('utf-8')) > 300 * 1024:
            break
        log_content += line

    file_bytes = io.BytesIO(log_content.encode('utf-8'))
    log_file = discord.File(file_bytes, filename=get_string("moderation.logging.event_formats.bulk_delete_file_name", lang))

    await send_log_message(
        bot,
        guild.id,
        "bulk_message_delete",
        get_string("moderation.logging.event_formats.bulk_delete_info", lang, count=len(messages), channel=channel.mention),
        file=log_file,
    )

async def handle_invite_create(bot, invite):
    settings = await bot.server_settings.get_settings(invite.guild.id)
    if not settings.get("logging_enabled"): return
    flags = settings.get("logging_flags_bitfield", 0)
    if not (flags & LoggingFlags.INVITE_ALL): return

    lang = get_log_lang(invite.guild, settings)
    infinite_label = get_string("moderation.logging.infinite", lang)
    duration = infinite_label if invite.max_age == 0 else f"{invite.max_age}s"
    max_uses = infinite_label if invite.max_uses == 0 else str(invite.max_uses)
    
    await send_log_message(
        bot, invite.guild.id, "invite_add",
        get_string("moderation.logging.event_formats.invite_create_detailed", lang, url=invite.url, duration=duration, max_uses=max_uses, temporary=str(invite.temporary)),
        action_by=invite.inviter
    )

async def handle_invite_delete(bot, invite):
    settings = await bot.server_settings.get_settings(invite.guild.id)
    if not settings.get("logging_enabled"): return
    flags = settings.get("logging_flags_bitfield", 0)
    if not (flags & LoggingFlags.INVITE_ALL): return

    lang = get_log_lang(invite.guild, settings)
    await send_log_message(
        bot, invite.guild.id, "invite_remove",
        get_string("moderation.logging.event_formats.invite_delete", lang, code=invite.code)
    )

async def handle_pin_update(bot, channel, last_pin):
    settings = await bot.server_settings.get_settings(channel.guild.id)
    if not settings.get("logging_enabled"): return
    flags = settings.get("logging_flags_bitfield", 0)
    if not (flags & LoggingFlags.MESSAGE_PIN): return

    lang = get_log_lang(channel.guild, settings)
    await send_log_message(bot, channel.guild.id, "message_pin", get_string("moderation.logging.event_formats.pin_update", lang, channel=channel.mention))
