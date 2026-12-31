"""Unit tests for deterministic anti-phishing & cross-channel anti-raid (antiraid.py)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

TESTING_DIR = Path(__file__).resolve().parent
PEBBLES_ROOT = TESTING_DIR.parent
WORKSPACE_ROOT = PEBBLES_ROOT.parent

for p in (str(PEBBLES_ROOT), str(WORKSPACE_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

import antiraid
from antiraid import (
    AntiRaidCog,
    MAX_WINDOW_SECONDS,
    clamp_window_seconds,
    compute_payload_hash,
    domain_in_blocklist,
    extract_urls_from_message,
    get_antiraid_config,
    parse_phishing_feed_payload,
    resolve_redirect_chain_for_phishing,
    validate_url_ssrf,
)
from locales import get_string


class InMemoryServerSettings:
    """In-memory ServerSettings stub (no disk/DB side effects)."""

    def __init__(self, initial: dict[int, dict[str, Any]] | None = None):
        self.store: dict[int, dict[str, Any]] = initial or {}

    async def get_settings(self, server_id: int) -> dict[str, Any]:
        return dict(self.store.get(server_id, {"language": "en"}))

    async def update_settings(self, server_id: int, new_settings: dict[str, Any]) -> None:
        self.store[server_id] = dict(new_settings)

    async def get_language(self, server_id: int) -> str:
        return str(self.store.get(server_id, {}).get("language", "en"))


def _make_role(role_id: int, position: int = 1, mention: str | None = None) -> MagicMock:
    role = MagicMock()
    role.id = role_id
    role.position = position
    role.mention = mention or f"<@&{role_id}>"
    role.__lt__ = lambda self, other: self.position < other.position
    role.__ge__ = lambda self, other: self.position >= other.position
    return role


def _make_member(
    user_id: int = 2001,
    *,
    bot: bool = False,
    administrator: bool = False,
    manage_guild: bool = False,
    role_ids: list[int] | None = None,
    top_position: int = 5,
) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.bot = bot
    member.mention = f"<@{user_id}>"
    member.display_name = f"User{user_id}"
    member.guild_permissions = MagicMock()
    member.guild_permissions.administrator = administrator
    member.guild_permissions.manage_guild = manage_guild
    member.roles = [_make_role(rid, position=top_position) for rid in (role_ids or [])]
    member.top_role = _make_role(9999 + user_id, position=top_position)
    member.timeout = AsyncMock()
    return member


def _make_channel(
    channel_id: int,
    *,
    manage_messages: bool = True,
    send_messages: bool = True,
    parent_id: int | None = None,
) -> MagicMock:
    ch = MagicMock(spec=discord.TextChannel)
    ch.id = channel_id
    ch.parent_id = parent_id
    ch.mention = f"<#{channel_id}>"
    ch.send = AsyncMock()
    perms = MagicMock()
    perms.manage_messages = manage_messages
    perms.send_messages = send_messages
    ch.permissions_for = MagicMock(return_value=perms)

    partial_map: dict[int, MagicMock] = {}

    def _get_partial(mid: int) -> MagicMock:
        if mid not in partial_map:
            pm = MagicMock()
            pm.id = mid
            pm.delete = AsyncMock()
            partial_map[mid] = pm
        return partial_map[mid]

    ch.get_partial_message = MagicMock(side_effect=_get_partial)
    ch._partial_map = partial_map
    return ch


def _make_guild(
    guild_id: int = 1001,
    *,
    owner_id: int = 9999,
    me_top_position: int = 50,
    moderate_members: bool = True,
    ban_members: bool = True,
    channels: list[MagicMock] | None = None,
) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    guild.name = "Test Guild"
    guild.owner_id = owner_id

    me = MagicMock(spec=discord.Member)
    me.id = 8888
    me.top_role = _make_role(8888, position=me_top_position)
    me.guild_permissions = MagicMock()
    me.guild_permissions.moderate_members = moderate_members
    me.guild_permissions.ban_members = ban_members
    guild.me = me

    ch_map = {c.id: c for c in (channels or [])}
    guild.get_channel = MagicMock(side_effect=lambda cid: ch_map.get(cid))
    guild.get_thread = MagicMock(side_effect=lambda cid: ch_map.get(cid))
    guild.ban = AsyncMock()
    return guild


def _make_message(
    guild: MagicMock,
    channel: MagicMock,
    author: MagicMock,
    *,
    message_id: int = 1,
    content: str = "",
    embeds: list[Any] | None = None,
    attachments: list[Any] | None = None,
    mentions: list[Any] | None = None,
    role_mentions: list[Any] | None = None,
    mention_everyone: bool = False,
    webhook_id: int | None = None,
) -> MagicMock:
    msg = MagicMock(spec=discord.Message)
    msg.id = message_id
    msg.guild = guild
    msg.channel = channel
    msg.author = author
    msg.content = content
    msg.embeds = embeds or []
    msg.attachments = attachments or []
    msg.mentions = mentions or []
    msg.role_mentions = role_mentions or []
    msg.mention_everyone = mention_everyone
    msg.webhook_id = webhook_id
    msg.delete = AsyncMock()
    return msg


def _make_interaction(
    guild: MagicMock | None,
    user: MagicMock,
    locale: discord.Locale = discord.Locale.american_english,
) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.guild = guild
    interaction.guild_id = guild.id if guild else None
    interaction.user = user
    interaction.locale = locale
    interaction.guild_locale = locale
    interaction.sent_views = []

    async def _send_message(content=None, view=None, ephemeral=False, **kwargs):
        interaction.sent_views.append((view, ephemeral, content))

    interaction.response = MagicMock()
    interaction.response.send_message = AsyncMock(side_effect=_send_message)
    return interaction


def _make_bot(server_settings: InMemoryServerSettings) -> MagicMock:
    bot = MagicMock()
    bot.user = MagicMock()
    bot.user.id = 8888
    bot.server_settings = server_settings
    bot.wait_until_ready = AsyncMock()
    return bot


def _extract_view_text(view: discord.ui.LayoutView) -> str:
    parts: list[str] = []
    for child in view.children:
        if hasattr(child, "content") and child.content:
            parts.append(child.content)
        if hasattr(child, "children"):
            for sub in child.children:
                if hasattr(sub, "content") and sub.content:
                    parts.append(sub.content)
                if hasattr(sub, "children"):
                    for leaf in sub.children:
                        if hasattr(leaf, "content") and leaf.content:
                            parts.append(leaf.content)
    return "\n".join(parts)


class _FakeResponse:
    def __init__(self, status: int, headers: dict[str, str] | None = None, body: str = ""):
        self.status = status
        self.headers = headers or {}
        self._body = body

    async def text(self) -> str:
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeSession:
    def __init__(self, routes: dict[str, _FakeResponse] | None = None, raise_exc: Exception | None = None):
        self.routes = routes or {}
        self.raise_exc = raise_exc
        self.requested_urls: list[str] = []

    def request(self, method: str, url: str, **kwargs):
        self.requested_urls.append(url)
        if self.raise_exc is not None:
            raise self.raise_exc
        return self.routes.get(url, _FakeResponse(200))

    def get(self, url: str, **kwargs):
        self.requested_urls.append(url)
        if self.raise_exc is not None:
            raise self.raise_exc
        return self.routes.get(url, _FakeResponse(404))

    async def close(self):
        pass


# ==================== TESTS ====================


@pytest.mark.asyncio
async def test_disabled_by_default_skips_detection_and_ram_tracking():
    settings_mgr = InMemoryServerSettings()
    cog = AntiRaidCog(_make_bot(settings_mgr))
    cog.set_blocklist_domains(["evil-nitro.example"])

    ch = _make_channel(301)
    guild = _make_guild(1001, channels=[ch])
    member = _make_member(2001)
    msg = _make_message(guild, ch, member, content="Claim free nitro https://evil-nitro.example/gift")

    cfg = get_antiraid_config(await settings_mgr.get_settings(1001))
    assert cfg["enabled"] is False

    result = await cog.process_message(msg, now=100.0)
    assert result is None
    msg.delete.assert_not_called()
    assert cog._duplicate_windows == {}
    assert cog._burst_windows == {}


@pytest.mark.asyncio
async def test_phishing_url_detection_content_and_embeds():
    log_ch = _make_channel(900)
    ch = _make_channel(301)
    guild = _make_guild(1001, channels=[ch, log_ch])
    settings_mgr = InMemoryServerSettings(
        {
            1001: {
                "language": "en",
                "antiraid": {
                    "enabled": True,
                    "log_channel_id": 900,
                    "redirect_check_enabled": False,
                },
            }
        }
    )
    cog = AntiRaidCog(_make_bot(settings_mgr))
    cog.set_blocklist_domains(["steal-tokens.example"])

    member = _make_member(2001)
    msg1 = _make_message(
        guild,
        ch,
        member,
        message_id=11,
        content="Check this out https://login.steal-tokens.example/auth",
    )
    res1 = await cog.process_message(msg1, now=10.0)
    assert res1 == "phishing"
    msg1.delete.assert_awaited_once()
    assert log_ch.send.await_count == 1
    alert_view = log_ch.send.call_args.kwargs["view"]
    assert isinstance(alert_view, discord.ui.LayoutView)
    assert "steal-tokens.example" in _extract_view_text(alert_view)

    # Embed-only phishing URL when content is empty
    embed = MagicMock()
    embed.url = "https://steal-tokens.example/claim"
    embed.title = "Free Gift"
    embed.description = ""
    embed.author = None
    embed.footer = None
    embed.thumbnail = None
    embed.image = None
    embed.fields = []

    msg2 = _make_message(guild, ch, member, message_id=12, content="", embeds=[embed])
    assert extract_urls_from_message(msg2) == ["https://steal-tokens.example/claim"]
    res2 = await cog.process_message(msg2, now=11.0)
    assert res2 == "phishing"
    msg2.delete.assert_awaited_once()
    assert domain_in_blocklist("com", {"com", "evil.example"}) is None


@pytest.mark.asyncio
async def test_feed_parsing_and_offline_fallback():
    cog = AntiRaidCog(_make_bot(InMemoryServerSettings()))
    cog.set_blocklist_domains(["cached-scam.example"])

    # Offline failure preserves existing RAM cache
    failing_session = _FakeSession(raise_exc=OSError("offline"))
    count = await cog.refresh_feeds_now(session=failing_session)
    assert count == 1
    assert "cached-scam.example" in cog.blocklist_domains

    # Valid feed updates cache
    feed_session = _FakeSession(
        routes={
            "https://feed.one/list.json": _FakeResponse(200, body='["PhishOne.example", "bad.org"]'),
            "https://feed.two/list.txt": _FakeResponse(200, body="# comment\nhttps://phish-two.example/login\n"),
        }
    )
    updated_count = await cog.refresh_feeds_now(
        feed_urls=("https://feed.one/list.json", "https://feed.two/list.txt"),
        session=feed_session,
    )
    assert updated_count == 3
    assert {"phishone.example", "bad.org", "phish-two.example"} == cog.blocklist_domains
    assert parse_phishing_feed_payload('{"domains": ["Sub.Test.Example"]}') == {"sub.test.example"}


@pytest.mark.asyncio
async def test_ssrf_protection_and_bounded_redirect_chain():
    async def fake_public_resolver(host: str, port: int) -> list[str]:
        if host == "rebind.example":
            return ["127.0.0.1"]
        if host == "metadata.example":
            return ["169.254.169.254"]
        if host == "cgnat.example":
            return ["100.64.1.10"]
        return ["93.184.216.34"]

    # Blocked schemes, literals, and private DNS resolutions
    for bad_url in (
        "file:///etc/passwd",
        "ftp://example.com/file",
        "http://127.0.0.1/admin",
        "http://[::1]/",
        "http://10.0.0.5/",
        "http://172.16.0.1/",
        "http://192.168.1.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.64.0.1/",
        "http://0.0.0.0/",
        "https://rebind.example/login",
        "https://metadata.example/token",
        "https://cgnat.example/",
    ):
        safe, _ = await validate_url_ssrf(bad_url, resolver=fake_public_resolver)
        assert safe is False, f"Expected SSRF block for {bad_url}"

    safe_ok, host_ok = await validate_url_ssrf("https://short.example/go", resolver=fake_public_resolver)
    assert safe_ok is True
    assert host_ok == "short.example"

    blocklist = {"evil-phish.example"}

    # Redirect chain reaching blocklisted domain within 2 hops
    session_hit = _FakeSession(
        routes={
            "https://short.example/go": _FakeResponse(302, {"Location": "https://hop2.example/next"}),
            "https://hop2.example/next": _FakeResponse(301, {"Location": "https://evil-phish.example/claim"}),
        }
    )
    hit = await resolve_redirect_chain_for_phishing(
        "https://short.example/go",
        blocklist,
        session=session_hit,
        resolver=fake_public_resolver,
        max_hops=3,
    )
    assert hit is not None
    assert hit["matched_domain"] == "evil-phish.example"
    assert hit["hops"] == 2

    # Exceeding max 3 hops stops before 4th hop
    session_deep = _FakeSession(
        routes={
            "https://h0.example": _FakeResponse(302, {"Location": "https://h1.example"}),
            "https://h1.example": _FakeResponse(302, {"Location": "https://h2.example"}),
            "https://h2.example": _FakeResponse(302, {"Location": "https://h3.example"}),
            "https://h3.example": _FakeResponse(302, {"Location": "https://evil-phish.example"}),
        }
    )
    deep_res = await resolve_redirect_chain_for_phishing(
        "https://h0.example",
        blocklist,
        session=session_deep,
        resolver=fake_public_resolver,
        max_hops=3,
    )
    assert deep_res is None
    assert "https://evil-phish.example" not in session_deep.requested_urls

    # Redirect pointing to private IP must NEVER be requested
    session_ssrf = _FakeSession(
        routes={
            "https://short.example/ssrf": _FakeResponse(302, {"Location": "http://169.254.169.254/latest/meta-data/"}),
        }
    )
    ssrf_res = await resolve_redirect_chain_for_phishing(
        "https://short.example/ssrf",
        blocklist,
        session=session_ssrf,
        resolver=fake_public_resolver,
        max_hops=3,
    )
    assert ssrf_res is None
    assert "http://169.254.169.254/latest/meta-data/" not in session_ssrf.requested_urls


@pytest.mark.asyncio
async def test_cross_channel_duplicate_raid_detection_and_hash_only_ram():
    log_ch = _make_channel(900)
    ch1, ch2, ch3 = _make_channel(301), _make_channel(302), _make_channel(303)
    guild = _make_guild(1001, channels=[ch1, ch2, ch3, log_ch])
    settings_mgr = InMemoryServerSettings(
        {
            1001: {
                "language": "en",
                "antiraid": {
                    "enabled": True,
                    "log_channel_id": 900,
                    "duplicate_window_seconds": 10,
                    "duplicate_channel_threshold": 3,
                    "burst_enabled": False,
                },
            }
        }
    )
    cog = AntiRaidCog(_make_bot(settings_mgr))
    member = _make_member(2001)

    secret_text = "FREE CRYPTO AIRDROP JOIN NOW"
    m1 = _make_message(guild, ch1, member, message_id=101, content=secret_text)
    m2 = _make_message(guild, ch2, member, message_id=102, content="  free\u200b crypto   airdrop join now ")
    m3 = _make_message(guild, ch3, member, message_id=103, content=secret_text.lower())

    assert await cog.process_message(m1, now=100.0) is None
    assert await cog.process_message(m2, now=103.0) is None

    # Verify zero raw message text stored in RAM deque (SHA-256 hash only)
    entries = list(cog._duplicate_windows[(1001, 2001)])
    assert len(entries) == 2
    expected_hash, ok_hash = compute_payload_hash(m1)
    assert ok_hash is True
    assert len(expected_hash) == 64
    assert all(e.payload_hash == expected_hash for e in entries)
    assert secret_text not in repr(entries)

    # 3rd distinct channel within 10s triggers duplicate raid -> deletes all 3 & times out
    res = await cog.process_message(m3, now=106.0)
    assert res == "duplicate_raid"
    ch1._partial_map[101].delete.assert_awaited_once()
    ch2._partial_map[102].delete.assert_awaited_once()
    m3.delete.assert_awaited_once()
    member.timeout.assert_awaited_once()
    assert log_ch.send.await_count == 1

    # Window clamping strictly <= 30s
    assert clamp_window_seconds(999) == MAX_WINDOW_SECONDS == 30


@pytest.mark.asyncio
async def test_burst_escalation_ladder_and_hierarchy_respect():
    log_ch = _make_channel(900)
    ch1, ch2 = _make_channel(301), _make_channel(302)
    guild = _make_guild(1001, channels=[ch1, ch2, log_ch], me_top_position=20)
    settings_mgr = InMemoryServerSettings(
        {
            1001: {
                "language": "en",
                "antiraid": {
                    "enabled": True,
                    "log_channel_id": 900,
                    "duplicate_raid_enabled": False,
                    "phishing_enabled": False,
                    "burst_enabled": True,
                    "burst_window_seconds": 10,
                    "burst_mention_threshold": 4,
                    "burst_min_action": "delete",
                    "max_action": "ban",
                },
            }
        }
    )
    cog = AntiRaidCog(_make_bot(settings_mgr))
    member = _make_member(2001, top_position=5)
    mentions = [MagicMock() for _ in range(4)]

    # Strike 1 -> delete only
    m1 = _make_message(guild, ch1, member, message_id=1, mentions=mentions)
    assert await cog.process_message(m1, now=10.0) == "burst"
    m1.delete.assert_awaited_once()
    ch1.send.assert_not_called()
    member.timeout.assert_not_called()
    guild.ban.assert_not_called()

    # Strike 2 -> warn
    m2 = _make_message(guild, ch2, member, message_id=2, mentions=mentions)
    assert await cog.process_message(m2, now=12.0) == "burst"
    m2.delete.assert_awaited_once()
    ch2.send.assert_awaited_once()
    assert isinstance(ch2.send.call_args.kwargs["view"], discord.ui.LayoutView)

    # Strike 3 -> timeout
    m3 = _make_message(guild, ch1, member, message_id=3, mentions=mentions)
    assert await cog.process_message(m3, now=14.0) == "burst"
    member.timeout.assert_awaited_once()
    guild.ban.assert_not_called()

    # Strike 4 -> ban
    m4 = _make_message(guild, ch2, member, message_id=4, mentions=mentions)
    assert await cog.process_message(m4, now=16.0) == "burst"
    guild.ban.assert_awaited_once()

    # Role hierarchy: user with higher role than bot cannot be timed out/banned
    high_member = _make_member(3001, top_position=99)
    for idx, t in enumerate((20.0, 21.0, 22.0), start=10):
        hm = _make_message(guild, ch1, high_member, message_id=idx, mentions=mentions)
        assert await cog.process_message(hm, now=t) == "burst"
    high_member.timeout.assert_not_called()
    guild.ban.assert_awaited_once()  # still only 1 ban from earlier member


@pytest.mark.asyncio
async def test_exemptions_skip_roles_channels_and_admins():
    ch_normal = _make_channel(301)
    ch_exempt = _make_channel(302)
    thread_in_exempt = _make_channel(303, parent_id=302)
    guild = _make_guild(1001, owner_id=9999, channels=[ch_normal, ch_exempt, thread_in_exempt])
    settings_mgr = InMemoryServerSettings(
        {
            1001: {
                "language": "en",
                "antiraid": {
                    "enabled": True,
                    "exempt_role_ids": [555],
                    "exempt_channel_ids": [302],
                },
            }
        }
    )
    cog = AntiRaidCog(_make_bot(settings_mgr))
    cog.set_blocklist_domains(["evil.example"])

    exempt_role_member = _make_member(2001, role_ids=[555])
    admin_member = _make_member(2002, manage_guild=True)
    bot_member = _make_member(2003, bot=True)
    regular_member = _make_member(2004)

    for m in (
        _make_message(guild, ch_normal, exempt_role_member, content="https://evil.example"),
        _make_message(guild, ch_normal, admin_member, content="https://evil.example"),
        _make_message(guild, ch_normal, bot_member, content="https://evil.example"),
        _make_message(guild, ch_exempt, regular_member, content="https://evil.example"),
        _make_message(guild, thread_in_exempt, regular_member, content="https://evil.example"),
    ):
        assert await cog.process_message(m, now=50.0) is None
        m.delete.assert_not_called()


@pytest.mark.asyncio
async def test_slash_commands_setup_toggle_status_exempt():
    log_ch = _make_channel(900)
    exempt_ch = _make_channel(302)
    guild = _make_guild(1001, channels=[log_ch, exempt_ch])
    settings_mgr = InMemoryServerSettings({1001: {"language": "de"}})
    cog = AntiRaidCog(_make_bot(settings_mgr))

    non_admin = _make_member(2001, manage_guild=False)
    admin = _make_member(2002, manage_guild=True)

    # Non-admin blocked
    inter_denied = _make_interaction(guild, non_admin)
    await cog.toggle_cmd.callback(cog, inter_denied)
    assert len(inter_denied.sent_views) == 1
    assert isinstance(inter_denied.sent_views[0][0], discord.ui.LayoutView)

    # /antiraid setup
    inter_setup = _make_interaction(guild, admin, locale=discord.Locale.german)
    await cog.setup_cmd.callback(
        cog,
        inter_setup,
        log_channel=log_ch,
        enabled=True,
        window_seconds=25,
        duplicate_channels=4,
    )
    saved = get_antiraid_config(await settings_mgr.get_settings(1001))
    assert saved["enabled"] is True
    assert saved["log_channel_id"] == 900
    assert saved["duplicate_window_seconds"] == 25
    assert saved["duplicate_channel_threshold"] == 4
    assert isinstance(inter_setup.sent_views[0][0], discord.ui.LayoutView)

    # /antiraid exempt add / list / remove
    role = _make_role(555)
    inter_ex_add = _make_interaction(guild, admin)
    await cog.exempt_cmd.callback(
        cog,
        inter_ex_add,
        action=discord.app_commands.Choice(name="Add", value="add"),
        role=role,
        channel=exempt_ch,
    )
    saved = get_antiraid_config(await settings_mgr.get_settings(1001))
    assert saved["exempt_role_ids"] == [555]
    assert saved["exempt_channel_ids"] == [302]

    inter_ex_list = _make_interaction(guild, admin)
    await cog.exempt_cmd.callback(
        cog,
        inter_ex_list,
        action=discord.app_commands.Choice(name="List", value="list"),
    )
    assert "<@&555>" in _extract_view_text(inter_ex_list.sent_views[0][0])

    inter_ex_rm = _make_interaction(guild, admin)
    await cog.exempt_cmd.callback(
        cog,
        inter_ex_rm,
        action=discord.app_commands.Choice(name="Remove", value="remove"),
        role=role,
    )
    saved = get_antiraid_config(await settings_mgr.get_settings(1001))
    assert saved["exempt_role_ids"] == []
    assert saved["exempt_channel_ids"] == [302]

    # /antiraid status
    inter_status = _make_interaction(guild, admin)
    await cog.status_cmd.callback(cog, inter_status)
    assert isinstance(inter_status.sent_views[0][0], discord.ui.LayoutView)

    # /antiraid toggle flips off
    inter_toggle = _make_interaction(guild, admin)
    await cog.toggle_cmd.callback(cog, inter_toggle)
    saved = get_antiraid_config(await settings_mgr.get_settings(1001))
    assert saved["enabled"] is False


def test_locales_symmetry_and_no_forbidden_embeds():
    locales_dir = PEBBLES_ROOT / "locales"
    loaded: dict[str, dict[str, Any]] = {}
    for lang in ("en", "de", "pl", "it"):
        with open(locales_dir / f"{lang}.json", "r", encoding="utf-8") as f:
            loaded[lang] = json.load(f)["antiraid"]

    def _flatten_keys(d: dict[str, Any], prefix: str = "") -> set[str]:
        keys: set[str] = set()
        for k, v in d.items():
            full = f"{prefix}.{k}" if prefix else k
            if isinstance(v, dict):
                keys.update(_flatten_keys(v, full))
            else:
                keys.add(full)
        return keys

    en_keys = _flatten_keys(loaded["en"])
    assert len(en_keys) >= 25
    assert _flatten_keys(loaded["de"]) == en_keys
    assert _flatten_keys(loaded["pl"]) == en_keys
    assert _flatten_keys(loaded["it"]) == en_keys

    # Verify get_string resolves across all 4 languages
    for lang in ("en", "de", "pl", "it"):
        val = get_string("antiraid.setup.title", lang)
        assert val and not val.startswith("[")

    # Verify zero discord.Embed usage in antiraid.py
    source = Path(antiraid.__file__).read_text(encoding="utf-8")
    assert "discord.Embed" not in source
    assert "Embed(" not in source

    # Verify zero standard Unicode emojis in antiraid.py and antiraid locale values
    for text_blob in [source, json.dumps(loaded, ensure_ascii=False)]:
        for ch in text_blob:
            assert not (0x1F300 <= ord(ch) <= 0x1FAFF or 0x2600 <= ord(ch) <= 0x27BF), (
                f"Unexpected Unicode symbol {ch!r}"
            )


@pytest.mark.asyncio
async def test_duplicate_raid_attachments_and_window_expiry():
    ch1, ch2, ch3 = _make_channel(301), _make_channel(302), _make_channel(303)
    guild = _make_guild(1001, channels=[ch1, ch2, ch3])
    settings_mgr = InMemoryServerSettings(
        {
            1001: {
                "language": "en",
                "antiraid": {
                    "enabled": True,
                    "duplicate_window_seconds": 10,
                    "duplicate_channel_threshold": 3,
                    "burst_enabled": False,
                },
            }
        }
    )
    cog = AntiRaidCog(_make_bot(settings_mgr))
    member = _make_member(2001)

    att = MagicMock()
    att.filename = "nitro_promo.png"
    att.size = 42424

    # Post across ch1 & ch2 at t=10, then ch3 at t=25 (expired > 10s) -> does not trigger
    assert await cog.process_message(_make_message(guild, ch1, member, message_id=1, attachments=[att]), now=10.0) is None
    assert await cog.process_message(_make_message(guild, ch2, member, message_id=2, attachments=[att]), now=12.0) is None
    assert await cog.process_message(_make_message(guild, ch3, member, message_id=3, attachments=[att]), now=25.0) is None

    # Now hit ch1 & ch2 within 10s of t=25 -> 3 distinct channels triggers!
    assert await cog.process_message(_make_message(guild, ch1, member, message_id=4, attachments=[att]), now=26.0) is None
    res = await cog.process_message(_make_message(guild, ch2, member, message_id=5, attachments=[att]), now=27.0)
    assert res == "duplicate_raid"
    member.timeout.assert_awaited_once()


@pytest.mark.asyncio
async def test_max_action_ceiling_and_setup_entrypoint():
    ch1, ch2, ch3 = _make_channel(301), _make_channel(302), _make_channel(303)
    guild = _make_guild(1001, channels=[ch1, ch2, ch3])
    settings_mgr = InMemoryServerSettings(
        {
            1001: {
                "language": "en",
                "antiraid": {
                    "enabled": True,
                    "max_action": "warn",
                    "duplicate_channel_threshold": 3,
                    "burst_enabled": False,
                },
            }
        }
    )
    bot = _make_bot(settings_mgr)
    bot.add_cog = AsyncMock()
    await antiraid.setup(bot)
    bot.add_cog.assert_awaited_once()

    cog = AntiRaidCog(bot)
    member = _make_member(2001)

    for idx, ch in enumerate((ch1, ch2, ch3), start=1):
        msg = _make_message(guild, ch, member, message_id=idx, content="spam payload")
        res = await cog.process_message(msg, now=50.0 + idx)

    assert res == "duplicate_raid"
    ch3.send.assert_awaited_once()
    member.timeout.assert_not_called()
    guild.ban.assert_not_called()

