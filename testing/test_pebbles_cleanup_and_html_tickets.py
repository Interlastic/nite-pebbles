import datetime
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

mocks_path = Path(__file__).parent / "mocks"
pebbles_root = Path(__file__).parent.parent
if str(mocks_path) not in sys.path:
    sys.path.append(str(mocks_path))
if str(pebbles_root) not in sys.path:
    sys.path.insert(0, str(pebbles_root))

import moderation
from moderation_logs.entry import ModerationLogs
from moderation_logs.handlers import messages as log_messages
from moderation_logs.ui import LoggingConfigView, LoggingFlags, PRESETS
import tickets


def _make_mock_bot(settings_map=None):
    settings_map = settings_map or {}
    bot = MagicMock()
    bot.user = SimpleNamespace(id=999999, display_avatar=SimpleNamespace(url="https://cdn.example/bot.png"))
    bot.guilds = []

    async def _get_settings(guild_id):
        return dict(settings_map.get(int(guild_id), {}))

    bot.server_settings = MagicMock()
    bot.server_settings.get_settings = AsyncMock(side_effect=_get_settings)
    return bot


def _make_msg(
    *,
    msg_id=101,
    guild_id=10,
    channel_id=20,
    author_id=30,
    content="hello",
    bot=False,
    attachments=None,
    poll=None,
):
    author = SimpleNamespace(
        id=author_id,
        bot=bot,
        mention=f"<@{author_id}>",
        display_name=f"User{author_id}",
        name=f"user{author_id}",
        display_avatar=SimpleNamespace(url=f"https://cdn.example/{author_id}.png"),
    )
    channel = SimpleNamespace(
        id=channel_id,
        name="general",
        mention=f"<#{channel_id}>",
        jump_url=f"https://discord.com/channels/{guild_id}/{channel_id}",
    )
    guild = MagicMock()
    guild.id = guild_id
    guild.me = SimpleNamespace(guild_permissions=SimpleNamespace(view_audit_log=False))
    return SimpleNamespace(
        id=msg_id,
        guild=guild,
        channel=channel,
        author=author,
        content=content,
        attachments=attachments or [],
        poll=poll,
        created_at=datetime.datetime(2026, 12, 15, 12, 0, tzinfo=datetime.timezone.utc),
        jump_url=f"https://discord.com/channels/{guild_id}/{channel_id}/{msg_id}",
    )


def test_moderation_prefix_listener_removed():
    assert not hasattr(moderation.Moderation, "on_message")
    assert hasattr(moderation.Moderation, "ban")
    assert hasattr(moderation.Moderation, "kick")
    assert hasattr(moderation.Moderation, "timeout")
    assert hasattr(moderation.Moderation, "unban")


def test_logging_flags_exclude_message_create_presence_typing():
    assert not hasattr(LoggingFlags, "MESSAGE_CREATE")
    assert not hasattr(LoggingFlags, "PRESENCE")
    assert not hasattr(LoggingFlags, "TYPING")
    assert not hasattr(log_messages, "handle_message_create")

    assert (PRESETS["complete"] & (1 << 0)) == 0
    assert (PRESETS["everything"] & (1 << 0)) == 0
    assert (PRESETS["everything"] & (1 << 46)) == 0
    assert (PRESETS["everything"] & (1 << 47)) == 0

    view = LoggingConfigView(MagicMock(), MagicMock(), MagicMock())
    option_keys = [
        opt_key
        for _, sections in view.pages
        for _, items in sections
        for opt_key, _ in items
    ]
    assert "msg_create" not in option_keys
    assert "presence" not in option_keys
    assert "typing" not in option_keys


@pytest.mark.asyncio
async def test_moderation_logs_ttl_cache_bounds_and_opt_out():
    log_messages.clear_all_caches()

    # 1. Disabled or missing edit/delete flags -> does NOT populate cache
    bot_disabled = _make_mock_bot({10: {"logging_enabled": False, "logging_flags_bitfield": int(LoggingFlags.MESSAGE_DELETE)}})
    cog_disabled = ModerationLogs(bot_disabled)
    with patch("core.db_manager.db") as mock_db:
        mock_db.enabled = True
        mock_db.get_user_info = AsyncMock(return_value=False)
        await cog_disabled.on_message(_make_msg(msg_id=1, guild_id=10))
        assert 10 not in log_messages._message_cache

    bot_no_msg_flags = _make_mock_bot({10: {"logging_enabled": True, "logging_flags_bitfield": int(LoggingFlags.ROLE_CREATE)}})
    cog_no_flags = ModerationLogs(bot_no_msg_flags)
    with patch("core.db_manager.db") as mock_db:
        mock_db.enabled = True
        mock_db.get_user_info = AsyncMock(return_value=False)
        await cog_no_flags.on_message(_make_msg(msg_id=2, guild_id=10))
        assert 10 not in log_messages._message_cache

    # 2. Enabled with edit/delete flags -> caches without re-logging on_message
    flags = int(LoggingFlags.MESSAGE_EDIT | LoggingFlags.MESSAGE_DELETE | LoggingFlags.BULK_DELETE)
    bot = _make_mock_bot({10: {"logging_enabled": True, "logging_flags_bitfield": flags, "language": "en"}})
    cog = ModerationLogs(bot)

    with patch("core.db_manager.db") as mock_db, patch.object(
        log_messages, "send_log_message", new_callable=AsyncMock
    ) as mock_send:
        mock_db.enabled = True
        mock_db.get_user_info = AsyncMock(side_effect=lambda uid, key: uid == 99)

        # Normal user cached; never sent via send_log_message on create
        await cog.on_message(_make_msg(msg_id=100, guild_id=10, author_id=30, content="original text"))
        mock_send.assert_not_awaited()
        assert 100 in log_messages._message_cache[10]

        # Opted-out user skipped from cache
        await cog.on_message(_make_msg(msg_id=101, guild_id=10, author_id=99, content="secret text"))
        assert 101 not in log_messages._message_cache[10]

        # Opted-out user skipped on edit, delete, and bulk delete
        await cog.on_message_edit(
            _make_msg(msg_id=101, guild_id=10, author_id=99, content="secret text"),
            _make_msg(msg_id=101, guild_id=10, author_id=99, content="edited secret"),
        )
        await cog.on_message_delete(_make_msg(msg_id=101, guild_id=10, author_id=99, content="secret text"))
        await cog.on_bulk_message_delete([_make_msg(msg_id=101, guild_id=10, author_id=99, content="secret text")])
        # Only bulk_delete container is allowed, and must NOT contain opted-out message content
        assert mock_send.await_count == 1
        bulk_file = mock_send.call_args.kwargs["file"]
        assert "secret text" not in bulk_file.fp.getvalue().decode("utf-8")

        # Non-opted-out user edit uses cached before-content even if Discord `before` has blank content
        mock_send.reset_mock()
        await cog.on_message_edit(
            _make_msg(msg_id=100, guild_id=10, author_id=30, content=""),
            _make_msg(msg_id=100, guild_id=10, author_id=30, content="updated text"),
        )
        mock_send.assert_awaited_once()
        edit_text = mock_send.call_args.args[3]
        assert "original text" in edit_text
        assert "updated text" in edit_text

        # Delete uses updated cached content and pops from cache
        mock_send.reset_mock()
        await cog.on_message_delete(_make_msg(msg_id=100, guild_id=10, author_id=30, content=""))
        mock_send.assert_awaited_once()
        assert "updated text" in mock_send.call_args.args[3]
        assert 10 not in log_messages._message_cache

        # Bounded max 500 per guild
        for i in range(510):
            await cog.on_message(_make_msg(msg_id=1000 + i, guild_id=10, author_id=30, content=f"msg {i}"))
        assert len(log_messages._message_cache[10]) == 500
        assert 1000 not in log_messages._message_cache[10]
        assert 1509 in log_messages._message_cache[10]

        # TTL expiration evicts entries >= 30 min old
        first_id = next(iter(log_messages._message_cache[10]))
        log_messages._message_cache[10][first_id]["cached_at"] -= (log_messages.MESSAGE_CACHE_TTL_SECONDS + 5)
        assert log_messages._get_cached_entry(10, first_id) is None

    # Safe fallback when DB raises or is unavailable
    with patch("core.db_manager.db") as broken_db:
        broken_db.enabled = True
        broken_db.get_user_info = AsyncMock(side_effect=RuntimeError("db down"))
        assert await log_messages._is_privacy_opted_out(30) is False

    log_messages.clear_all_caches()


@pytest.mark.asyncio
async def test_html_transcript_and_strict_ticket_thread_scoping():
    now = datetime.datetime(2026, 12, 15, 12, 0, tzinfo=datetime.timezone.utc)
    opener_role = SimpleNamespace(id=1)
    staff_role = SimpleNamespace(id=55)

    opener = SimpleNamespace(
        id=1001,
        display_name="<script>alert(1)</script>Alice",
        name="alice",
        bot=False,
        roles=[opener_role],
        guild_permissions=SimpleNamespace(administrator=False, manage_threads=False),
        display_avatar=SimpleNamespace(url="https://cdn.example/alice.png"),
    )
    staff = SimpleNamespace(
        id=2002,
        display_name="HelperBob",
        name="helperbob",
        bot=False,
        roles=[staff_role],
        guild_permissions=SimpleNamespace(administrator=False, manage_threads=False),
        display_avatar=SimpleNamespace(url="https://cdn.example/bob.png"),
    )
    guild = SimpleNamespace(
        id=777,
        name="Guild <Test>",
        get_member=lambda uid: {1001: opener, 2002: staff}.get(uid),
    )

    msg1 = SimpleNamespace(
        id=501,
        author=opener,
        created_at=now,
        content="Hello <b>world</b>!",
        reference=None,
        embeds=[],
        attachments=[
            SimpleNamespace(filename="shot.png", url="https://cdn.example/shot.png", content_type="image/png"),
            SimpleNamespace(filename="logs.txt", url="https://cdn.example/logs.txt", content_type="text/plain"),
        ],
        stickers=[SimpleNamespace(name="penguin_wave")],
        poll=SimpleNamespace(
            question={"text": "Priority?"},
            answers=[SimpleNamespace(text="High", vote_count=2), SimpleNamespace(text="Low", vote_count=0)],
        ),
        components=[],
    )
    msg2 = SimpleNamespace(
        id=502,
        author=staff,
        created_at=now + datetime.timedelta(minutes=5),
        content="Checking now.",
        reference=SimpleNamespace(message_id=501, resolved=msg1),
        embeds=[
            SimpleNamespace(
                title="Status <OK>",
                description="Details here",
                fields=[SimpleNamespace(name="Env", value="Prod")],
            )
        ],
        attachments=[],
        stickers=[],
        poll=None,
        components=[],
    )

    async def _history(limit=None, oldest_first=True):
        for m in (msg1, msg2):
            yield m

    thread = SimpleNamespace(id=888, guild=guild, history=_history)
    ticket = {
        "guild_id": 777,
        "ticket_number": 12,
        "user_id": 1001,
        "thread_id": 888,
        "category": "Support",
        "subcategory": "Billing",
        "topic": "XSS <img src=x onerror=alert(1)>",
        "form_answers": [{"label": "Order", "value": "<script>bad</script>"}],
        "claimed_by": 2002,
        "closed_by": 2002,
        "close_reason": "Done",
        "rating": 5,
        "rating_comment": "Great!",
        "created_at": now,
        "closed_at": now + datetime.timedelta(minutes=10),
        "status": "closed",
    }
    cfg = {"support_role_ids": [55]}

    txt_text = (await tickets.collect_transcript_bytes(thread, ticket, guild=guild, config=cfg)).decode("utf-8")
    assert txt_text.startswith("=== Ticket #0012 Transcript [CLOSED] ===")
    assert "[Opener]" in txt_text
    assert "[Staff]" in txt_text
    assert "[Attachment] shot.png: https://cdn.example/shot.png" in txt_text
    assert "[Sticker: penguin_wave]" in txt_text
    assert "[Poll] Priority?" in txt_text

    cfg_html = {"support_role_ids": [55], "transcript_format": "html"}
    html_text = (await tickets.collect_transcript_bytes(thread, ticket, guild=guild, config=cfg_html)).decode("utf-8")
    assert html_text.startswith("<!DOCTYPE html>")
    assert "<script>" not in html_text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;Alice" in html_text
    assert "&lt;b&gt;world&lt;/b&gt;" in html_text
    assert 'class="badge b-opener">Opener</span>' in html_text
    assert 'class="badge b-staff">Staff</span>' in html_text
    assert '<img class="att-img" src="https://cdn.example/shot.png"' in html_text
    assert 'href="https://cdn.example/logs.txt"' in html_text
    assert "Sticker: penguin_wave" in html_text
    assert "Poll: Priority?" in html_text
    assert "Status &lt;OK&gt;" in html_text
    assert "Reply to" in html_text

    # Strict active-thread scoping in TicketsCog.on_message
    cog = tickets.TicketsCog(_make_mock_bot())
    cog._active_threads_loaded = True
    cog._active_ticket_threads = {888}

    non_ticket_thread = MagicMock(spec=discord.Thread)
    non_ticket_thread.id = 999
    ticket_thread = MagicMock(spec=discord.Thread)
    ticket_thread.id = 888

    with patch.object(tickets, "db") as mock_db:
        mock_db.enabled = True
        mock_db.get_ticket_by_thread = AsyncMock(return_value={"thread_id": 888, "status": "open"})
        mock_db.touch_ticket_activity = AsyncMock()

        await cog.on_message(SimpleNamespace(author=SimpleNamespace(bot=False), guild=guild, channel=non_ticket_thread))
        mock_db.get_ticket_by_thread.assert_not_awaited()
        mock_db.touch_ticket_activity.assert_not_awaited()

        await cog.on_message(SimpleNamespace(author=SimpleNamespace(bot=False), guild=guild, channel=ticket_thread))
        mock_db.get_ticket_by_thread.assert_awaited_once_with(888)
        mock_db.touch_ticket_activity.assert_awaited_once_with(888)
