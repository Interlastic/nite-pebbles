"""Deterministic Anti-Phishing & Cross-Channel Anti-Raid Protection for NiteBot.

Zero AI/LLM APIs. Zero off-platform message storage: all message hashing and
rate-limit state is held strictly in RAM using bounded sliding windows (<= 30s)
with SHA-256 payload digests. Disabled by default per guild.
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
from datetime import timedelta
import hashlib
import ipaddress
import json
import re
import socket
import time
from typing import Any, Callable, Optional, Sequence, Union
from urllib.parse import urljoin, urlsplit

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks
from discord.utils import utcnow

from locales import DISCORD_LOCALE_MAP, SUPPORTED_LANGUAGES, get_string, resolve_locale
from ui_templates import template

try:
    from pebble_utils import register_dashboard_button
except ImportError:
    def register_dashboard_button(button_cls):
        return button_cls

try:
    from moderation_logs.handlers.base import send_log_message as _mod_send_log_message
except ImportError:
    _mod_send_log_message = None

EMOJI_CHECK = "<:ch:1481722599590334565>"
EMOJI_CROSS = "<:cr:1481722596327297177>"
EMOJI_WARNING = "<:wn:1520360511039082537>"

MIN_WINDOW_SECONDS = 3
MAX_WINDOW_SECONDS = 30
MAX_REDIRECT_HOPS = 3
REDIRECT_TIMEOUT_SECONDS = 2.0
MAX_URLS_PER_MESSAGE = 10
MAX_WINDOW_ENTRIES = 50
STRIKE_WINDOW_SECONDS = 30

PHISHING_FEED_URLS = (
    "https://phish.sinking.yachts/v2/all",
    "https://raw.githubusercontent.com/Discord-AntiScam/scam-links/main/list.json",
)

ACTION_LADDER = ("delete", "warn", "timeout", "ban")

_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")
_URL_RE = re.compile(
    r"(?i)\b((?:https?://|www\.)[^\s<>()\[\]\"']+)"
)
_TRAILING_PUNCT = ".,!?;:)'\"`"


DEFAULT_ANTIRAID_CONFIG: dict[str, Any] = {
    "enabled": False,
    "log_channel_id": None,
    "phishing_enabled": True,
    "redirect_check_enabled": True,
    "duplicate_raid_enabled": True,
    "duplicate_window_seconds": 10,
    "duplicate_channel_threshold": 3,
    "burst_enabled": True,
    "burst_window_seconds": 10,
    "burst_message_threshold": 5,
    "burst_url_threshold": 4,
    "burst_attachment_threshold": 4,
    "burst_mention_threshold": 6,
    "max_action": "ban",
    "phishing_min_action": "warn",
    "raid_min_action": "timeout",
    "burst_min_action": "delete",
    "timeout_duration_seconds": 600,
    "exempt_role_ids": [],
    "exempt_channel_ids": [],
}


@dataclass(frozen=True)
class DuplicateEntry:
    """In-memory SHA-256 payload digest entry (never holds raw message text)."""

    timestamp: float
    channel_id: int
    message_id: int
    payload_hash: str


@dataclass(frozen=True)
class BurstEntry:
    """In-memory message counter entry for multi-channel burst detection."""

    timestamp: float
    channel_id: int
    message_id: int
    url_count: int
    attachment_count: int
    mention_count: int


def clamp_window_seconds(value: Any, default: int = 10) -> int:
    """Clamp sliding window durations strictly within [3, 30] seconds."""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(MIN_WINDOW_SECONDS, min(MAX_WINDOW_SECONDS, parsed))


def get_antiraid_config(guild_settings: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Return a merged, normalized anti-raid config dict (disabled by default)."""
    raw = (guild_settings or {}).get("antiraid")
    merged = {
        **DEFAULT_ANTIRAID_CONFIG,
        "exempt_role_ids": list(DEFAULT_ANTIRAID_CONFIG["exempt_role_ids"]),
        "exempt_channel_ids": list(DEFAULT_ANTIRAID_CONFIG["exempt_channel_ids"]),
    }
    if isinstance(raw, dict):
        merged.update(raw)

    merged["enabled"] = bool(merged.get("enabled", False))
    merged["duplicate_window_seconds"] = clamp_window_seconds(
        merged.get("duplicate_window_seconds", 10), 10
    )
    merged["burst_window_seconds"] = clamp_window_seconds(
        merged.get("burst_window_seconds", 10), 10
    )
    merged["duplicate_channel_threshold"] = max(
        2, min(10, int(merged.get("duplicate_channel_threshold", 3) or 3))
    )
    merged["burst_message_threshold"] = max(
        2, min(25, int(merged.get("burst_message_threshold", 5) or 5))
    )
    merged["burst_url_threshold"] = max(
        2, min(25, int(merged.get("burst_url_threshold", 4) or 4))
    )
    merged["burst_attachment_threshold"] = max(
        2, min(25, int(merged.get("burst_attachment_threshold", 4) or 4))
    )
    merged["burst_mention_threshold"] = max(
        2, min(50, int(merged.get("burst_mention_threshold", 6) or 6))
    )
    merged["timeout_duration_seconds"] = max(
        60, min(604800, int(merged.get("timeout_duration_seconds", 600) or 600))
    )
    for action_key, fallback in (
        ("max_action", "ban"),
        ("phishing_min_action", "warn"),
        ("raid_min_action", "timeout"),
        ("burst_min_action", "delete"),
    ):
        val = str(merged.get(action_key, fallback)).lower()
        merged[action_key] = val if val in ACTION_LADDER else fallback

    merged["exempt_role_ids"] = [int(x) for x in (merged.get("exempt_role_ids") or [])]
    merged["exempt_channel_ids"] = [int(x) for x in (merged.get("exempt_channel_ids") or [])]
    log_cid = merged.get("log_channel_id")
    merged["log_channel_id"] = int(log_cid) if log_cid is not None else None
    return merged


def normalize_domain(host: Optional[str]) -> str:
    """Normalize a hostname to lowercase ASCII/IDNA without port or trailing dots."""
    if not host:
        return ""
    cleaned = host.strip().strip("[]").rstrip(".").lower()
    if not cleaned:
        return ""
    try:
        cleaned = cleaned.encode("idna").decode("ascii").lower()
    except UnicodeError:
        pass
    return cleaned


def extract_urls_from_text(text: Optional[str]) -> list[str]:
    """Extract normalized http(s) URLs from arbitrary text."""
    if not text:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for match in _URL_RE.finditer(text):
        candidate = match.group(1).rstrip(_TRAILING_PUNCT)
        if candidate.lower().startswith("www."):
            candidate = f"https://{candidate}"
        if candidate not in seen:
            seen.add(candidate)
            found.append(candidate)
    return found


def extract_urls_from_message(message: Any) -> list[str]:
    """Extract URLs from message content and any attached embeds."""
    texts: list[str] = []
    content = getattr(message, "content", None)
    if isinstance(content, str) and content:
        texts.append(content)

    for embed in getattr(message, "embeds", None) or []:
        for attr in ("url", "title", "description"):
            val = getattr(embed, attr, None)
            if isinstance(val, str) and val:
                texts.append(val)
        author = getattr(embed, "author", None)
        if author and isinstance(getattr(author, "url", None), str):
            texts.append(author.url)
        footer = getattr(embed, "footer", None)
        if footer and isinstance(getattr(footer, "text", None), str):
            texts.append(footer.text)
        for media_attr in ("thumbnail", "image"):
            media = getattr(embed, media_attr, None)
            if media and isinstance(getattr(media, "url", None), str):
                texts.append(media.url)
        for field in getattr(embed, "fields", None) or []:
            for f_attr in ("name", "value"):
                f_val = getattr(field, f_attr, None)
                if isinstance(f_val, str) and f_val:
                    texts.append(f_val)

    urls: list[str] = []
    seen: set[str] = set()
    for chunk in texts:
        for url in extract_urls_from_text(chunk):
            if url not in seen:
                seen.add(url)
                urls.append(url)
                if len(urls) >= MAX_URLS_PER_MESSAGE:
                    return urls
    return urls


def domain_in_blocklist(domain: str, blocklist: set[str]) -> Optional[str]:
    """Check exact domain and parent domains against an in-memory blocklist."""
    norm = normalize_domain(domain)
    if not norm or "." not in norm:
        return None
    parts = norm.split(".")
    for idx in range(len(parts) - 1):
        candidate = ".".join(parts[idx:])
        if candidate in blocklist:
            return candidate
    return None


def is_public_ip(ip_obj: Union[ipaddress.IPv4Address, ipaddress.IPv6Address]) -> bool:
    """Return True only if an IP is globally routable and not private/reserved/local."""
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        if not is_public_ip(ip_obj.ipv4_mapped):
            return False
    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
        or not ip_obj.is_global
    ):
        return False
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NETWORK:
        return False
    return True


async def _default_async_resolver(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await asyncio.wait_for(
        loop.getaddrinfo(host, port, type=socket.SOCK_STREAM),
        timeout=REDIRECT_TIMEOUT_SECONDS,
    )
    ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if sockaddr and len(sockaddr) >= 1:
            ips.append(sockaddr[0])
    return ips


async def validate_url_ssrf(
    url: str,
    resolver: Optional[Callable[[str, int], Any]] = None,
) -> tuple[bool, str]:
    """Validate URL scheme and verify all resolved IPs are public (SSRF defense)."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False, "invalid_url"

    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return False, "disallowed_scheme"

    host = normalize_domain(parsed.hostname)
    if not host:
        return False, "missing_host"

    port = parsed.port or (443 if scheme == "https" else 80)

    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if not is_public_ip(literal_ip):
            return False, "blocked_ip"
        return True, host

    resolve_fn = resolver or _default_async_resolver
    try:
        resolved_ips = await resolve_fn(host, port)
    except Exception:
        return False, "dns_failed"

    if not resolved_ips:
        return False, "dns_empty"

    for ip_str in resolved_ips:
        try:
            ip_obj = ipaddress.ip_address(str(ip_str).split("%")[0])
        except ValueError:
            return False, "invalid_resolved_ip"
        if not is_public_ip(ip_obj):
            return False, "blocked_ip"

    return True, host


async def resolve_redirect_chain_for_phishing(
    url: str,
    blocklist: set[str],
    session: Optional[aiohttp.ClientSession] = None,
    resolver: Optional[Callable[[str, int], Any]] = None,
    max_hops: int = MAX_REDIRECT_HOPS,
    timeout_seconds: float = REDIRECT_TIMEOUT_SECONDS,
) -> Optional[dict[str, Any]]:
    """Inspect a URL and up to `max_hops` redirects against `blocklist` safely.

    Performs SSRF validation before every network hop, disables automatic
    redirects, stores no cookies, and never reads response bodies.
    """
    current_url = url
    visited: set[str] = set()
    owns_session = session is None
    client = session

    try:
        for hop in range(max_hops + 1):
            if current_url in visited:
                break
            visited.add(current_url)

            try:
                parsed = urlsplit(current_url)
            except ValueError:
                break
            if (parsed.scheme or "").lower() not in ("http", "https"):
                break

            host = normalize_domain(parsed.hostname)
            matched = domain_in_blocklist(host, blocklist)
            if matched:
                return {
                    "matched_domain": matched,
                    "resolved_url": current_url,
                    "hops": hop,
                }

            if hop >= max_hops:
                break

            safe, _ = await validate_url_ssrf(current_url, resolver=resolver)
            if not safe:
                break

            if client is None:
                client = aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar())

            timeout = aiohttp.ClientTimeout(total=timeout_seconds)
            headers = {"User-Agent": "NiteBot-AntiPhish/1.0"}
            try:
                async with client.request(
                    "HEAD",
                    current_url,
                    allow_redirects=False,
                    timeout=timeout,
                    headers=headers,
                ) as resp:
                    status = resp.status
                    location = resp.headers.get("Location")

                if status == 405:
                    async with client.request(
                        "GET",
                        current_url,
                        allow_redirects=False,
                        timeout=timeout,
                        headers=headers,
                    ) as resp:
                        status = resp.status
                        location = resp.headers.get("Location")
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
                break

            if status in (301, 302, 303, 307, 308) and location:
                next_url = urljoin(current_url, location.strip())
                try:
                    next_parsed = urlsplit(next_url)
                except ValueError:
                    break
                if (next_parsed.scheme or "").lower() not in ("http", "https"):
                    break
                current_url = next_url
                continue
            break
    finally:
        if owns_session and client is not None:
            await client.close()

    return None


def compute_payload_hash(message: Any) -> tuple[str, bool]:
    """Hash normalized message content + attachment metadata via SHA-256."""
    raw_content = getattr(message, "content", "") or ""
    norm_content = _ZERO_WIDTH_RE.sub("", str(raw_content)).lower()
    norm_content = " ".join(norm_content.split())

    attachments = getattr(message, "attachments", None) or []
    att_parts = sorted(
        f"{str(getattr(att, 'filename', '') or '').lower()}:{int(getattr(att, 'size', 0) or 0)}"
        for att in attachments
    )

    embed_parts: list[str] = []
    if not norm_content and not att_parts:
        for embed in getattr(message, "embeds", None) or []:
            title = " ".join(str(getattr(embed, "title", "") or "").lower().split())
            desc = " ".join(str(getattr(embed, "description", "") or "").lower().split())
            url = str(getattr(embed, "url", "") or "").lower().strip()
            if title or desc or url:
                embed_parts.append(f"{title}|{desc}|{url}")

    if not norm_content and not att_parts and not embed_parts:
        return "", False

    canonical = json.dumps(
        {"c": norm_content, "a": att_parts, "e": embed_parts},
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest(), True


def parse_phishing_feed_payload(raw_text: str) -> set[str]:
    """Parse JSON array or newline-delimited domain list from a phishing feed."""
    domains: set[str] = set()
    stripped = (raw_text or "").strip()
    if not stripped:
        return domains

    if stripped.startswith("[") or stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
            items: Sequence[Any] = []
            if isinstance(parsed, list):
                items = parsed
            elif isinstance(parsed, dict):
                items = parsed.get("domains") or parsed.get("data") or []
            for item in items:
                norm = normalize_domain(str(item))
                if norm and "." in norm:
                    domains.add(norm)
            return domains
        except json.JSONDecodeError:
            pass

    for line in stripped.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("http://") or line.startswith("https://"):
            line = urlsplit(line).hostname or ""
        norm = normalize_domain(line)
        if norm and "." in norm:
            domains.add(norm)
    return domains


class AntiRaidCog(commands.Cog):
    """Deterministic anti-phishing & cross-channel anti-raid moderation cog."""

    antiraid_group = app_commands.Group(
        name="antiraid",
        description="Configure deterministic anti-phishing and cross-channel anti-raid protection",
        default_permissions=discord.Permissions(manage_guild=True),
    )

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.blocklist_domains: set[str] = set()
        self.last_feed_refresh: Optional[float] = None
        self._duplicate_windows: dict[tuple[int, int], deque[DuplicateEntry]] = {}
        self._burst_windows: dict[tuple[int, int], deque[BurstEntry]] = {}
        self._strike_windows: dict[tuple[int, int], deque[float]] = {}
        self._http_session: Optional[aiohttp.ClientSession] = None

    async def cog_load(self) -> None:
        if not self.refresh_phishing_feeds.is_running():
            self.refresh_phishing_feeds.start()

    async def cog_unload(self) -> None:
        if self.refresh_phishing_feeds.is_running():
            self.refresh_phishing_feeds.cancel()
        if self._http_session is not None and not self._http_session.closed:
            await self._http_session.close()
            self._http_session = None

    def _get_session(self) -> aiohttp.ClientSession:
        if self._http_session is None or self._http_session.closed:
            self._http_session = aiohttp.ClientSession(
                cookie_jar=aiohttp.DummyCookieJar()
            )
        return self._http_session

    def set_blocklist_domains(self, domains: Sequence[str]) -> None:
        """Replace the in-memory phishing blocklist with normalized domains."""
        self.blocklist_domains = {
            norm for d in domains if (norm := normalize_domain(str(d))) and "." in norm
        }

    def add_blocklist_domains(self, domains: Sequence[str]) -> None:
        """Add normalized domains to the in-memory phishing blocklist."""
        for d in domains:
            norm = normalize_domain(str(d))
            if norm and "." in norm:
                self.blocklist_domains.add(norm)

    async def refresh_feeds_now(
        self,
        feed_urls: Sequence[str] = PHISHING_FEED_URLS,
        session: Optional[aiohttp.ClientSession] = None,
    ) -> int:
        """Fetch public phishing domain lists into RAM with graceful offline fallback."""
        client = session or self._get_session()
        collected: set[str] = set()
        timeout = aiohttp.ClientTimeout(total=8.0)

        for feed_url in feed_urls:
            try:
                async with client.get(
                    feed_url,
                    timeout=timeout,
                    headers={"User-Agent": "NiteBot-AntiPhish/1.0"},
                ) as resp:
                    if resp.status == 200:
                        text = await resp.text()
                        collected.update(parse_phishing_feed_payload(text))
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
                continue

        if collected:
            self.blocklist_domains = collected
            self.last_feed_refresh = time.time()
        return len(self.blocklist_domains)

    @tasks.loop(minutes=30)
    async def refresh_phishing_feeds(self) -> None:
        await self.refresh_feeds_now()

    @refresh_phishing_feeds.before_loop
    async def before_refresh_phishing_feeds(self) -> None:
        await self.bot.wait_until_ready()

    async def _get_server_settings_manager(self):
        mgr = getattr(self.bot, "server_settings", None)
        if mgr is not None:
            return mgr
        from core.server_settings import server_settings

        return server_settings

    async def _get_guild_settings(self, guild_id: int) -> dict[str, Any]:
        mgr = await self._get_server_settings_manager()
        return await mgr.get_settings(guild_id)

    async def _save_guild_config(self, guild_id: int, config: dict[str, Any]) -> None:
        mgr = await self._get_server_settings_manager()
        settings = await mgr.get_settings(guild_id)
        settings["antiraid"] = config
        await mgr.update_settings(guild_id, settings)

    async def _get_guild_lang(self, guild_id: int) -> str:
        mgr = await self._get_server_settings_manager()
        raw_lang = None
        if hasattr(mgr, "get_language"):
            raw_lang = await mgr.get_language(guild_id)
        if not raw_lang:
            settings = await mgr.get_settings(guild_id)
            raw_lang = settings.get("language") if isinstance(settings, dict) else None
        if raw_lang in SUPPORTED_LANGUAGES:
            return str(raw_lang)
        guild = self.bot.get_guild(guild_id) if hasattr(self.bot, "get_guild") else None
        return DISCORD_LOCALE_MAP.get(getattr(guild, "preferred_locale", None), "en")

    @staticmethod
    def is_exempt(
        guild: discord.Guild,
        member: Any,
        channel: Any,
        config: dict[str, Any],
    ) -> bool:
        """Check channel, role, and administrative exemptions."""
        exempt_channels = set(config.get("exempt_channel_ids") or [])
        channel_id = getattr(channel, "id", None)
        parent_id = getattr(channel, "parent_id", None)
        if channel_id in exempt_channels or (parent_id is not None and parent_id in exempt_channels):
            return True

        if getattr(member, "id", None) == getattr(guild, "owner_id", None):
            return True

        perms = getattr(member, "guild_permissions", None)
        if perms is not None and (
            getattr(perms, "administrator", False)
            or getattr(perms, "manage_guild", False)
        ):
            return True

        exempt_roles = set(config.get("exempt_role_ids") or [])
        for role in getattr(member, "roles", None) or []:
            if getattr(role, "id", None) in exempt_roles:
                return True

        return False

    @staticmethod
    def _can_moderate_member(guild: discord.Guild, member: Any) -> bool:
        """Respect Discord role hierarchy and server ownership."""
        me = getattr(guild, "me", None)
        if me is None:
            return False
        if getattr(member, "id", None) == getattr(guild, "owner_id", None):
            return False
        if getattr(member, "id", None) == getattr(me, "id", None):
            return False
        member_top = getattr(member, "top_role", None)
        me_top = getattr(me, "top_role", None)
        if member_top is not None and me_top is not None:
            return member_top < me_top
        return True

    def _next_escalation_action(
        self,
        guild_id: int,
        user_id: int,
        min_action: str,
        max_action: str,
        now: float,
    ) -> str:
        """Advance the <=30s in-memory strike window and pick an action."""
        key = (guild_id, user_id)
        dq = self._strike_windows.setdefault(key, deque(maxlen=MAX_WINDOW_ENTRIES))
        while dq and (now - dq[0]) > STRIKE_WINDOW_SECONDS:
            dq.popleft()
        dq.append(now)

        strike_idx = len(dq) - 1
        min_idx = ACTION_LADDER.index(min_action) if min_action in ACTION_LADDER else 0
        max_idx = ACTION_LADDER.index(max_action) if max_action in ACTION_LADDER else len(ACTION_LADDER) - 1
        chosen_idx = min(max(strike_idx, min_idx), max_idx)
        return ACTION_LADDER[chosen_idx]

    @staticmethod
    async def _delete_message_refs(
        guild: discord.Guild,
        current_message: discord.Message,
        refs: Sequence[tuple[int, int]],
    ) -> int:
        """Delete current and tracked offending messages safely."""
        me = getattr(guild, "me", None)
        deleted = 0
        seen: set[tuple[int, int]] = set()
        ordered_refs = list(refs)
        cur_ref = (current_message.channel.id, current_message.id)
        if cur_ref not in ordered_refs:
            ordered_refs.append(cur_ref)

        for cid, mid in ordered_refs:
            if (cid, mid) in seen:
                continue
            seen.add((cid, mid))

            if mid == current_message.id and cid == current_message.channel.id:
                target_channel = current_message.channel
                if me is not None and hasattr(target_channel, "permissions_for"):
                    perms = target_channel.permissions_for(me)
                    if not getattr(perms, "manage_messages", True):
                        continue
                try:
                    await current_message.delete()
                    deleted += 1
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    pass
                continue

            target_channel = guild.get_channel(cid)
            if target_channel is None and hasattr(guild, "get_thread"):
                target_channel = guild.get_thread(cid)
            if target_channel is None:
                continue
            if me is not None and hasattr(target_channel, "permissions_for"):
                perms = target_channel.permissions_for(me)
                if not getattr(perms, "manage_messages", True):
                    continue
            try:
                partial = target_channel.get_partial_message(mid)
                await partial.delete()
                deleted += 1
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass
        return deleted

    async def _apply_escalation(
        self,
        guild: discord.Guild,
        channel: Any,
        member: Any,
        action: str,
        trigger_label: str,
        timeout_seconds: int,
        lang: str,
    ) -> tuple[str, Optional[str]]:
        """Execute warn / timeout / ban respecting permissions and hierarchy."""
        if action == "delete":
            return "delete", None

        audit_reason = get_string("antiraid.alert.audit_reason", lang, trigger=trigger_label)
        me = getattr(guild, "me", None)

        if action == "warn":
            can_send = True
            if me is not None and hasattr(channel, "permissions_for"):
                can_send = getattr(channel.permissions_for(me), "send_messages", True)
            if can_send:
                warn_view = template.warning(
                    title=get_string("antiraid.warn.title", lang),
                    message=get_string(
                        "antiraid.warn.message",
                        lang,
                        user=getattr(member, "mention", f"<@{member.id}>"),
                        trigger=trigger_label,
                    ),
                )
                try:
                    await channel.send(view=warn_view, delete_after=15)
                except (discord.Forbidden, discord.HTTPException):
                    pass
            return "warn", None

        if not self._can_moderate_member(guild, member):
            return "delete", get_string("antiraid.alert.note_hierarchy", lang)

        if action == "timeout":
            has_perm = me is not None and getattr(
                getattr(me, "guild_permissions", None), "moderate_members", False
            )
            if not has_perm:
                return "delete", get_string("antiraid.alert.note_timeout_failed", lang)
            try:
                await member.timeout(
                    utcnow() + timedelta(seconds=timeout_seconds),
                    reason=audit_reason,
                )
                return "timeout", None
            except (discord.Forbidden, discord.HTTPException):
                return "delete", get_string("antiraid.alert.note_timeout_failed", lang)

        if action == "ban":
            has_perm = me is not None and getattr(
                getattr(me, "guild_permissions", None), "ban_members", False
            )
            if not has_perm:
                return "delete", get_string("antiraid.alert.note_ban_failed", lang)
            try:
                await guild.ban(member, reason=audit_reason)
                return "ban", None
            except (discord.Forbidden, discord.HTTPException):
                return "delete", get_string("antiraid.alert.note_ban_failed", lang)

        return "delete", None

    async def _send_alert_card(
        self,
        guild: discord.Guild,
        config: dict[str, Any],
        member: Any,
        channel: Any,
        trigger_label: str,
        details: str,
        action_taken: str,
        deleted_count: int,
        note_line: Optional[str],
        lang: str,
    ) -> None:
        """Send a Components V2 alert card to the configured log channel and emit to moderation_logs."""
        timeout_minutes = max(1, int(config.get("timeout_duration_seconds", 600)) // 60)
        action_display = get_string(
            f"antiraid.actions.{action_taken}",
            lang,
            minutes=timeout_minutes,
        )

        # Emit to moderation_logs (non-blocking, safe optional import)
        if _mod_send_log_message is not None and hasattr(self.bot, "server_settings"):
            try:
                settings = await self.bot.server_settings.get_settings(guild.id)
                if settings and settings.get("logging_enabled"):
                    mod_content = get_string(
                        "antiraid.mod_log_entry",
                        lang,
                        trigger=trigger_label,
                        user=getattr(member, "mention", f"<@{member.id}>"),
                        user_id=member.id,
                        channel=getattr(channel, "mention", f"<#{channel.id}>"),
                        details=details,
                        action=action_display,
                        deleted_count=deleted_count,
                    )
                    if note_line:
                        mod_content += f"\n{note_line}"
                    await _mod_send_log_message(
                        self.bot,
                        guild.id,
                        "automod_execution",
                        mod_content,
                        action_by=getattr(guild, "me", None),
                    )
            except (discord.Forbidden, discord.HTTPException):
                pass

        log_channel_id = config.get("log_channel_id")
        if not log_channel_id:
            return
        log_channel = guild.get_channel(int(log_channel_id))
        if log_channel is None:
            return

        me = getattr(guild, "me", None)
        if me is not None and hasattr(log_channel, "permissions_for"):
            if not getattr(log_channel.permissions_for(me), "send_messages", True):
                return

        msg_body = get_string(
            "antiraid.alert.message",
            lang,
            user=getattr(member, "mention", f"<@{member.id}>"),
            user_id=member.id,
            channel=getattr(channel, "mention", f"<#{channel.id}>"),
            trigger=trigger_label,
            details=details,
            action=action_display,
            deleted_count=deleted_count,
            note_line=note_line or "",
        )
        title = get_string("antiraid.alert.title", lang)
        footer = get_string("antiraid.alert.footer", lang, guild_id=guild.id)

        if action_taken == "ban":
            view = template.error(title=title, message=msg_body, footer=footer)
        else:
            view = template.warning(title=title, message=msg_body, footer=footer)

        try:
            await log_channel.send(view=view)
        except (discord.Forbidden, discord.HTTPException):
            pass

    async def _execute_mitigation(
        self,
        message: discord.Message,
        config: dict[str, Any],
        trigger_key: str,
        details: str,
        offending_refs: Sequence[tuple[int, int]],
        min_action: str,
        now: float,
    ) -> None:
        """Coordinate deletion, escalating penalty, and Components V2 log alert."""
        guild = message.guild
        lang = await self._get_guild_lang(guild.id)
        trigger_label = get_string(f"antiraid.triggers.{trigger_key}", lang)

        planned_action = self._next_escalation_action(
            guild.id,
            message.author.id,
            min_action=min_action,
            max_action=config.get("max_action", "ban"),
            now=now,
        )
        deleted_count = await self._delete_message_refs(guild, message, offending_refs)
        actual_action, note_line = await self._apply_escalation(
            guild=guild,
            channel=message.channel,
            member=message.author,
            action=planned_action,
            trigger_label=trigger_label,
            timeout_seconds=int(config.get("timeout_duration_seconds", 600)),
            lang=lang,
        )
        await self._send_alert_card(
            guild=guild,
            config=config,
            member=message.author,
            channel=message.channel,
            trigger_label=trigger_label,
            details=details,
            action_taken=actual_action,
            deleted_count=deleted_count,
            note_line=note_line,
            lang=lang,
        )

    async def _check_phishing(
        self,
        message: discord.Message,
        config: dict[str, Any],
        urls: list[str],
        now: float,
    ) -> bool:
        """Run deterministic domain + SSRF-safe redirect inspection."""
        if not config.get("phishing_enabled", True) or not urls or not self.blocklist_domains:
            return False

        lang = await self._get_guild_lang(message.guild.id)
        for url in urls:
            host = normalize_domain(urlsplit(url).hostname)
            matched = domain_in_blocklist(host, self.blocklist_domains)
            if matched:
                details = get_string("antiraid.alert.detail_phishing", lang, domain=matched)
                await self._execute_mitigation(
                    message=message,
                    config=config,
                    trigger_key="phishing",
                    details=details,
                    offending_refs=[(message.channel.id, message.id)],
                    min_action=config.get("phishing_min_action", "warn"),
                    now=now,
                )
                return True

        if config.get("redirect_check_enabled", True):
            session = self._get_session()
            for url in urls:
                result = await resolve_redirect_chain_for_phishing(
                    url,
                    self.blocklist_domains,
                    session=session,
                )
                if result:
                    details = get_string(
                        "antiraid.alert.detail_phishing_redirect",
                        lang,
                        hops=result["hops"],
                        domain=result["matched_domain"],
                    )
                    await self._execute_mitigation(
                        message=message,
                        config=config,
                        trigger_key="phishing_redirect",
                        details=details,
                        offending_refs=[(message.channel.id, message.id)],
                        min_action=config.get("phishing_min_action", "warn"),
                        now=now,
                    )
                    return True

        return False

    async def _check_duplicate_raid(
        self,
        message: discord.Message,
        config: dict[str, Any],
        now: float,
    ) -> bool:
        """Detect identical SHA-256 payloads hitting 3+ distinct channels within window."""
        if not config.get("duplicate_raid_enabled", True):
            return False

        payload_hash, has_payload = compute_payload_hash(message)
        if not has_payload:
            return False

        guild_id = message.guild.id
        user_id = message.author.id
        window_sec = clamp_window_seconds(config.get("duplicate_window_seconds", 10), 10)
        threshold = int(config.get("duplicate_channel_threshold", 3))

        key = (guild_id, user_id)
        dq = self._duplicate_windows.setdefault(key, deque(maxlen=MAX_WINDOW_ENTRIES))
        while dq and (now - dq[0].timestamp) > window_sec:
            dq.popleft()

        dq.append(
            DuplicateEntry(
                timestamp=now,
                channel_id=message.channel.id,
                message_id=message.id,
                payload_hash=payload_hash,
            )
        )

        matching = [entry for entry in dq if entry.payload_hash == payload_hash]
        distinct_channels = {entry.channel_id for entry in matching}
        if len(distinct_channels) < threshold:
            return False

        offending_refs = [(entry.channel_id, entry.message_id) for entry in matching]
        remaining = deque(
            (entry for entry in dq if entry.payload_hash != payload_hash),
            maxlen=MAX_WINDOW_ENTRIES,
        )
        self._duplicate_windows[key] = remaining

        lang = await self._get_guild_lang(guild_id)
        details = get_string(
            "antiraid.alert.detail_duplicate",
            lang,
            channels=len(distinct_channels),
            window=window_sec,
        )
        await self._execute_mitigation(
            message=message,
            config=config,
            trigger_key="duplicate_raid",
            details=details,
            offending_refs=offending_refs,
            min_action=config.get("raid_min_action", "timeout"),
            now=now,
        )
        return True

    async def _check_burst(
        self,
        message: discord.Message,
        config: dict[str, Any],
        urls: list[str],
        now: float,
    ) -> bool:
        """Detect rapid URL, attachment, mention, or multi-channel message bursts."""
        if not config.get("burst_enabled", True):
            return False

        guild_id = message.guild.id
        user_id = message.author.id
        window_sec = clamp_window_seconds(config.get("burst_window_seconds", 10), 10)

        attachments_count = len(getattr(message, "attachments", None) or [])
        mentions_count = (
            len(getattr(message, "mentions", None) or [])
            + len(getattr(message, "role_mentions", None) or [])
            + (1 if getattr(message, "mention_everyone", False) else 0)
        )

        key = (guild_id, user_id)
        dq = self._burst_windows.setdefault(key, deque(maxlen=MAX_WINDOW_ENTRIES))
        while dq and (now - dq[0].timestamp) > window_sec:
            dq.popleft()

        dq.append(
            BurstEntry(
                timestamp=now,
                channel_id=message.channel.id,
                message_id=message.id,
                url_count=len(urls),
                attachment_count=attachments_count,
                mention_count=mentions_count,
            )
        )

        total_urls = sum(e.url_count for e in dq)
        total_attachments = sum(e.attachment_count for e in dq)
        total_mentions = sum(e.mention_count for e in dq)
        msg_count = len(dq)
        distinct_channels = {e.channel_id for e in dq}

        trigger_key: Optional[str] = None
        if total_urls >= int(config.get("burst_url_threshold", 4)):
            trigger_key = "burst_url"
        elif total_attachments >= int(config.get("burst_attachment_threshold", 4)):
            trigger_key = "burst_attachment"
        elif total_mentions >= int(config.get("burst_mention_threshold", 6)):
            trigger_key = "burst_mention"
        elif msg_count >= int(config.get("burst_message_threshold", 5)) and len(distinct_channels) >= 2:
            trigger_key = "burst_message"

        if not trigger_key:
            return False

        offending_refs = [(e.channel_id, e.message_id) for e in dq]
        dq.clear()

        lang = await self._get_guild_lang(guild_id)
        details = get_string(
            "antiraid.alert.detail_burst",
            lang,
            channels=len(distinct_channels),
            window=window_sec,
            urls=total_urls,
            attachments=total_attachments,
            mentions=total_mentions,
            messages=msg_count,
        )
        await self._execute_mitigation(
            message=message,
            config=config,
            trigger_key=trigger_key,
            details=details,
            offending_refs=offending_refs,
            min_action=config.get("burst_min_action", "delete"),
            now=now,
        )
        return True

    async def process_message(
        self,
        message: discord.Message,
        now: Optional[float] = None,
    ) -> Optional[str]:
        """Process a guild message through deterministic anti-raid engines.

        Returns the triggered rule key (e.g. 'phishing', 'duplicate_raid', 'burst_url')
        or None if clean / disabled / exempt.
        """
        if not getattr(message, "guild", None):
            return None
        author = getattr(message, "author", None)
        if author is None or getattr(author, "bot", False):
            return None
        if getattr(message, "webhook_id", None) is not None:
            return None
        if getattr(self.bot, "user", None) is not None and author.id == self.bot.user.id:
            return None

        guild_settings = await self._get_guild_settings(message.guild.id)
        config = get_antiraid_config(guild_settings)
        if not config.get("enabled", False):
            return None

        if self.is_exempt(message.guild, author, message.channel, config):
            return None

        ts = now if now is not None else time.monotonic()
        urls = extract_urls_from_message(message)

        if await self._check_phishing(message, config, urls, ts):
            return "phishing"
        if await self._check_duplicate_raid(message, config, ts):
            return "duplicate_raid"
        if await self._check_burst(message, config, urls, ts):
            return "burst"
        return None

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        await self.process_message(message)

    # ==================== SLASH COMMANDS ====================

    async def _require_admin_guild(
        self, interaction: discord.Interaction
    ) -> tuple[bool, str, Optional[dict[str, Any]]]:
        lang = await resolve_locale(interaction)
        if not interaction.guild:
            view = template.error(
                title=get_string("antiraid.status.title", lang),
                message=get_string("antiraid.errors.server_only", lang),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return False, lang, None

        perms = getattr(interaction.user, "guild_permissions", None)
        if not perms or not getattr(perms, "manage_guild", False):
            view = template.error(
                title=get_string("antiraid.status.title", lang),
                message=get_string("antiraid.errors.missing_permission", lang),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return False, lang, None

        settings = await self._get_guild_settings(interaction.guild.id)
        return True, lang, get_antiraid_config(settings)

    def _format_status_flags(self, config: dict[str, Any], lang: str) -> dict[str, str]:
        enabled_txt = get_string("antiraid.common.enabled", lang)
        disabled_txt = get_string("antiraid.common.disabled", lang)
        not_set = get_string("antiraid.common.not_set", lang)
        log_cid = config.get("log_channel_id")
        return {
            "status": enabled_txt if config["enabled"] else disabled_txt,
            "log_channel": f"<#{log_cid}>" if log_cid else not_set,
            "phishing": enabled_txt if config["phishing_enabled"] else disabled_txt,
            "redirect_check": enabled_txt if config["redirect_check_enabled"] else disabled_txt,
            "duplicate_raid": enabled_txt if config["duplicate_raid_enabled"] else disabled_txt,
            "burst": enabled_txt if config["burst_enabled"] else disabled_txt,
            "max_action": get_string(
                f"antiraid.action_labels.{config['max_action']}", lang
            ),
        }

    @antiraid_group.command(
        name="setup",
        description="Configure anti-phishing, cross-channel raid detection, log channel, and escalation",
    )
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(
        log_channel="Channel where Components V2 anti-raid alert cards are posted",
        enabled="Enable or disable anti-raid immediately (defaults to True on setup)",
        phishing="Enable live phishing URL inspection",
        redirect_check="Enable SSRF-safe redirect-chain inspection (max 3 hops)",
        duplicate_raid="Enable cross-channel duplicate payload raid detection",
        duplicate_channels="Distinct channels required to trigger duplicate raid (2-10)",
        window_seconds="Sliding window duration in seconds (3-30s max)",
        burst_protection="Enable rapid URL/attachment/mention burst rate limiting",
        max_action="Maximum automated escalation action",
        timeout_minutes="Timeout duration in minutes (1-10080)",
    )
    @app_commands.choices(
        max_action=[
            app_commands.Choice(name="Delete Only", value="delete"),
            app_commands.Choice(name="Warn", value="warn"),
            app_commands.Choice(name="Timeout", value="timeout"),
            app_commands.Choice(name="Ban", value="ban"),
        ]
    )
    async def setup_cmd(
        self,
        interaction: discord.Interaction,
        log_channel: Optional[discord.TextChannel] = None,
        enabled: Optional[bool] = True,
        phishing: Optional[bool] = None,
        redirect_check: Optional[bool] = None,
        duplicate_raid: Optional[bool] = None,
        duplicate_channels: Optional[app_commands.Range[int, 2, 10]] = None,
        window_seconds: Optional[app_commands.Range[int, 3, 30]] = None,
        burst_protection: Optional[bool] = None,
        max_action: Optional[app_commands.Choice[str]] = None,
        timeout_minutes: Optional[app_commands.Range[int, 1, 10080]] = None,
    ) -> None:
        ok, lang, config = await self._require_admin_guild(interaction)
        if not ok or config is None:
            return

        if enabled is not None:
            config["enabled"] = bool(enabled)
        if log_channel is not None:
            config["log_channel_id"] = log_channel.id
        if phishing is not None:
            config["phishing_enabled"] = bool(phishing)
        if redirect_check is not None:
            config["redirect_check_enabled"] = bool(redirect_check)
        if duplicate_raid is not None:
            config["duplicate_raid_enabled"] = bool(duplicate_raid)
        if duplicate_channels is not None:
            config["duplicate_channel_threshold"] = int(duplicate_channels)
        if window_seconds is not None:
            clamped = clamp_window_seconds(window_seconds, 10)
            config["duplicate_window_seconds"] = clamped
            config["burst_window_seconds"] = clamped
        if burst_protection is not None:
            config["burst_enabled"] = bool(burst_protection)
        if max_action is not None:
            config["max_action"] = (
                max_action.value if isinstance(max_action, app_commands.Choice) else str(max_action)
            )
        if timeout_minutes is not None:
            config["timeout_duration_seconds"] = int(timeout_minutes) * 60

        await self._save_guild_config(interaction.guild.id, config)
        labels = self._format_status_flags(config, lang)
        timeout_mins = max(1, int(config["timeout_duration_seconds"]) // 60)

        view = template.success(
            title=get_string("antiraid.setup.title", lang),
            message=get_string(
                "antiraid.setup.message",
                lang,
                status=labels["status"],
                log_channel=labels["log_channel"],
                phishing=labels["phishing"],
                redirect_check=labels["redirect_check"],
                duplicate_raid=labels["duplicate_raid"],
                duplicate_channels=config["duplicate_channel_threshold"],
                duplicate_window=config["duplicate_window_seconds"],
                burst=labels["burst"],
                burst_window=config["burst_window_seconds"],
                max_action=labels["max_action"],
                timeout_minutes=timeout_mins,
            ),
            footer=get_string("antiraid.setup.footer", lang),
        )
        await interaction.response.send_message(view=view, ephemeral=True)

    @antiraid_group.command(
        name="toggle",
        description="Enable or disable deterministic anti-raid protection for this server",
    )
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(enabled="Set explicitly True/False, or omit to toggle current state")
    async def toggle_cmd(
        self,
        interaction: discord.Interaction,
        enabled: Optional[bool] = None,
    ) -> None:
        ok, lang, config = await self._require_admin_guild(interaction)
        if not ok or config is None:
            return

        new_state = (not config["enabled"]) if enabled is None else bool(enabled)
        config["enabled"] = new_state
        await self._save_guild_config(interaction.guild.id, config)

        labels = self._format_status_flags(config, lang)
        if new_state:
            view = template.success(
                title=get_string("antiraid.toggle.enabled_title", lang),
                message=get_string(
                    "antiraid.toggle.enabled_message",
                    lang,
                    guild=interaction.guild.name,
                    log_channel=labels["log_channel"],
                ),
            )
        else:
            view = template.warning(
                title=get_string("antiraid.toggle.disabled_title", lang),
                message=get_string(
                    "antiraid.toggle.disabled_message",
                    lang,
                    guild=interaction.guild.name,
                ),
            )
        await interaction.response.send_message(view=view, ephemeral=True)

    @antiraid_group.command(
        name="status",
        description="View current anti-raid configuration, thresholds, and blocklist cache status",
    )
    @app_commands.default_permissions(manage_guild=True)
    async def status_cmd(self, interaction: discord.Interaction) -> None:
        ok, lang, config = await self._require_admin_guild(interaction)
        if not ok or config is None:
            return

        labels = self._format_status_flags(config, lang)
        none_text = get_string("antiraid.common.none", lang)
        exempt_roles = (
            ", ".join(f"<@&{rid}>" for rid in config["exempt_role_ids"])
            if config["exempt_role_ids"]
            else none_text
        )
        exempt_channels = (
            ", ".join(f"<#{cid}>" for cid in config["exempt_channel_ids"])
            if config["exempt_channel_ids"]
            else none_text
        )
        timeout_mins = max(1, int(config["timeout_duration_seconds"]) // 60)

        view = template.info(
            title=get_string("antiraid.status.title", lang),
            message=get_string(
                "antiraid.status.message",
                lang,
                status=labels["status"],
                log_channel=labels["log_channel"],
                phishing=labels["phishing"],
                redirect_check=labels["redirect_check"],
                duplicate_raid=labels["duplicate_raid"],
                duplicate_channels=config["duplicate_channel_threshold"],
                duplicate_window=config["duplicate_window_seconds"],
                burst=labels["burst"],
                burst_window=config["burst_window_seconds"],
                burst_urls=config["burst_url_threshold"],
                burst_attachments=config["burst_attachment_threshold"],
                burst_mentions=config["burst_mention_threshold"],
                burst_messages=config["burst_message_threshold"],
                max_action=labels["max_action"],
                timeout_minutes=timeout_mins,
                blocklist_count=len(self.blocklist_domains),
                exempt_roles=exempt_roles,
                exempt_channels=exempt_channels,
            ),
            footer=get_string("antiraid.status.footer", lang),
        )
        await interaction.response.send_message(view=view, ephemeral=True)

    @antiraid_group.command(
        name="exempt",
        description="Add, remove, or list roles and channels exempted from anti-raid checks",
    )
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.describe(
        action="Whether to add, remove, or list exemptions",
        role="Role to exempt or unexempt",
        channel="Channel to exempt or unexempt",
    )
    @app_commands.choices(
        action=[
            app_commands.Choice(name="Add", value="add"),
            app_commands.Choice(name="Remove", value="remove"),
            app_commands.Choice(name="List", value="list"),
        ]
    )
    async def exempt_cmd(
        self,
        interaction: discord.Interaction,
        action: app_commands.Choice[str],
        role: Optional[discord.Role] = None,
        channel: Optional[discord.TextChannel] = None,
    ) -> None:
        ok, lang, config = await self._require_admin_guild(interaction)
        if not ok or config is None:
            return

        act = action.value if isinstance(action, app_commands.Choice) else str(action)
        none_text = get_string("antiraid.common.none", lang)

        if act == "list":
            exempt_roles = (
                ", ".join(f"<@&{rid}>" for rid in config["exempt_role_ids"])
                if config["exempt_role_ids"]
                else none_text
            )
            exempt_channels = (
                ", ".join(f"<#{cid}>" for cid in config["exempt_channel_ids"])
                if config["exempt_channel_ids"]
                else none_text
            )
            view = template.info(
                title=get_string("antiraid.exempt.list_title", lang),
                message=get_string(
                    "antiraid.exempt.list_message",
                    lang,
                    exempt_roles=exempt_roles,
                    exempt_channels=exempt_channels,
                ),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        if role is None and channel is None:
            view = template.error(
                title=get_string("antiraid.exempt.list_title", lang),
                message=get_string("antiraid.errors.exempt_target_required", lang),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        role_ids: list[int] = list(config["exempt_role_ids"])
        channel_ids: list[int] = list(config["exempt_channel_ids"])
        changed_targets: list[str] = []

        if act == "add":
            if role is not None and role.id not in role_ids:
                role_ids.append(role.id)
                changed_targets.append(role.mention)
            if channel is not None and channel.id not in channel_ids:
                channel_ids.append(channel.id)
                changed_targets.append(channel.mention)
        elif act == "remove":
            if role is not None and role.id in role_ids:
                role_ids.remove(role.id)
                changed_targets.append(role.mention)
            if channel is not None and channel.id in channel_ids:
                channel_ids.remove(channel.id)
                changed_targets.append(channel.mention)

        config["exempt_role_ids"] = role_ids
        config["exempt_channel_ids"] = channel_ids
        await self._save_guild_config(interaction.guild.id, config)

        if not changed_targets:
            view = template.info(
                title=get_string("antiraid.exempt.list_title", lang),
                message=get_string("antiraid.exempt.unchanged", lang),
            )
        elif act == "add":
            view = template.success(
                title=get_string("antiraid.exempt.added_title", lang),
                message=get_string(
                    "antiraid.exempt.added_message",
                    lang,
                    targets=", ".join(changed_targets),
                ),
            )
        else:
            view = template.success(
                title=get_string("antiraid.exempt.removed_title", lang),
                message=get_string(
                    "antiraid.exempt.removed_message",
                    lang,
                    targets=", ".join(changed_targets),
                ),
            )
        await interaction.response.send_message(view=view, ephemeral=True)

    @antiraid_group.command(
        name="settings",
        description="Open the interactive Anti-Raid settings dashboard",
    )
    @app_commands.default_permissions(manage_guild=True)
    async def settings_cmd(self, interaction: discord.Interaction) -> None:
        ok, _lang, config = await self._require_admin_guild(interaction)
        if not ok or config is None:
            return
        mgr = await self._get_server_settings_manager()
        view = AntiRaidDashboardView(
            self.bot,
            mgr,
            interaction.guild,
            interaction.user,
            from_dashboard=False,
            lang=_lang,
        )
        await view.build(lang=_lang)
        await interaction.response.send_message(view=view, ephemeral=True)


class _DuplicateThresholdsModal(discord.ui.Modal):
    def __init__(self, parent_view: "AntiRaidDashboardView", config: dict[str, Any], lang: str) -> None:
        super().__init__(title=get_string("antiraid.dashboard.thresholds.modal_dup_title", lang)[:45])
        self.parent_view = parent_view
        self.lang = lang
        if hasattr(discord.ui, "TextDisplay"):
            self.add_item(discord.ui.TextDisplay(content=get_string("antiraid.dashboard.thresholds.modal_dup_help", lang)))
        self.window_input = discord.ui.TextInput(
            label=get_string("antiraid.dashboard.thresholds.modal_dup_window", lang)[:45],
            default=str(config.get("duplicate_window_seconds", 10)),
            min_length=1,
            max_length=4,
            required=True,
        )
        self.channels_input = discord.ui.TextInput(
            label=get_string("antiraid.dashboard.thresholds.modal_dup_channels", lang)[:45],
            default=str(config.get("duplicate_channel_threshold", 3)),
            min_length=1,
            max_length=4,
            required=True,
        )
        self.add_item(self.window_input)
        self.add_item(self.channels_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            win = int(self.window_input.value.strip())
            ch = int(self.channels_input.value.strip())
        except ValueError:
            await interaction.response.send_message(
                get_string("antiraid.dashboard.invalid_number", self.lang),
                ephemeral=True,
            )
            return
        await self.parent_view._update_config_fields(
            interaction,
            {
                "duplicate_window_seconds": clamp_window_seconds(win, 10),
                "duplicate_channel_threshold": max(2, min(10, ch)),
            },
        )


class _BurstWindowModal(discord.ui.Modal):
    def __init__(self, parent_view: "AntiRaidDashboardView", config: dict[str, Any], lang: str) -> None:
        super().__init__(title=get_string("antiraid.dashboard.thresholds.modal_burst_win_title", lang)[:45])
        self.parent_view = parent_view
        self.lang = lang
        if hasattr(discord.ui, "TextDisplay"):
            self.add_item(discord.ui.TextDisplay(content=get_string("antiraid.dashboard.thresholds.modal_burst_win_help", lang)))
        self.window_input = discord.ui.TextInput(
            label=get_string("antiraid.dashboard.thresholds.modal_burst_window", lang)[:45],
            default=str(config.get("burst_window_seconds", 10)),
            min_length=1,
            max_length=4,
            required=True,
        )
        self.messages_input = discord.ui.TextInput(
            label=get_string("antiraid.dashboard.thresholds.modal_burst_messages", lang)[:45],
            default=str(config.get("burst_message_threshold", 5)),
            min_length=1,
            max_length=4,
            required=True,
        )
        self.add_item(self.window_input)
        self.add_item(self.messages_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            win = int(self.window_input.value.strip())
            msgs = int(self.messages_input.value.strip())
        except ValueError:
            await interaction.response.send_message(
                get_string("antiraid.dashboard.invalid_number", self.lang),
                ephemeral=True,
            )
            return
        await self.parent_view._update_config_fields(
            interaction,
            {
                "burst_window_seconds": clamp_window_seconds(win, 10),
                "burst_message_threshold": max(2, min(25, msgs)),
            },
        )


class _BurstLimitsModal(discord.ui.Modal):
    def __init__(self, parent_view: "AntiRaidDashboardView", config: dict[str, Any], lang: str) -> None:
        super().__init__(title=get_string("antiraid.dashboard.thresholds.modal_burst_lim_title", lang)[:45])
        self.parent_view = parent_view
        self.lang = lang
        if hasattr(discord.ui, "TextDisplay"):
            self.add_item(discord.ui.TextDisplay(content=get_string("antiraid.dashboard.thresholds.modal_burst_lim_help", lang)))
        self.urls_input = discord.ui.TextInput(
            label=get_string("antiraid.dashboard.thresholds.modal_burst_urls", lang)[:45],
            default=str(config.get("burst_url_threshold", 4)),
            min_length=1,
            max_length=4,
            required=True,
        )
        self.attachments_input = discord.ui.TextInput(
            label=get_string("antiraid.dashboard.thresholds.modal_burst_attachments", lang)[:45],
            default=str(config.get("burst_attachment_threshold", 4)),
            min_length=1,
            max_length=4,
            required=True,
        )
        self.mentions_input = discord.ui.TextInput(
            label=get_string("antiraid.dashboard.thresholds.modal_burst_mentions", lang)[:45],
            default=str(config.get("burst_mention_threshold", 6)),
            min_length=1,
            max_length=4,
            required=True,
        )
        self.add_item(self.urls_input)
        self.add_item(self.attachments_input)
        self.add_item(self.mentions_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            urls = int(self.urls_input.value.strip())
            atts = int(self.attachments_input.value.strip())
            mentions = int(self.mentions_input.value.strip())
        except ValueError:
            await interaction.response.send_message(
                get_string("antiraid.dashboard.invalid_number", self.lang),
                ephemeral=True,
            )
            return
        await self.parent_view._update_config_fields(
            interaction,
            {
                "burst_url_threshold": max(2, min(25, urls)),
                "burst_attachment_threshold": max(2, min(25, atts)),
                "burst_mention_threshold": max(2, min(50, mentions)),
            },
        )


class _TimeoutDurationModal(discord.ui.Modal):
    def __init__(self, parent_view: "AntiRaidDashboardView", config: dict[str, Any], lang: str) -> None:
        super().__init__(title=get_string("antiraid.dashboard.thresholds.modal_timeout_title", lang)[:45])
        self.parent_view = parent_view
        self.lang = lang
        if hasattr(discord.ui, "TextDisplay"):
            self.add_item(discord.ui.TextDisplay(content=get_string("antiraid.dashboard.thresholds.modal_timeout_help", lang)))
        current_mins = max(1, int(config.get("timeout_duration_seconds", 600)) // 60)
        self.minutes_input = discord.ui.TextInput(
            label=get_string("antiraid.dashboard.thresholds.modal_timeout_minutes", lang)[:45],
            default=str(current_mins),
            min_length=1,
            max_length=6,
            required=True,
        )
        self.add_item(self.minutes_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            mins = int(self.minutes_input.value.strip())
        except ValueError:
            await interaction.response.send_message(
                get_string("antiraid.dashboard.invalid_number", self.lang),
                ephemeral=True,
            )
            return
        clamped_mins = max(1, min(10080, mins))
        await self.parent_view._update_config_fields(
            interaction,
            {"timeout_duration_seconds": clamped_mins * 60},
        )


class AntiRaidDashboardView(discord.ui.LayoutView):
    """Unified Components V2 dashboard & settings panel for Anti-Raid & Anti-Phishing."""

    def __init__(
        self,
        bot: commands.Bot,
        server_settings: Any,
        guild: discord.Guild,
        user: Any,
        page: int = 0,
        from_dashboard: bool = False,
        lang: str | None = None,
    ) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.server_settings = server_settings
        self.guild = guild
        self.user = user
        self.page = page
        self.total_pages = 4
        self.from_dashboard = from_dashboard
        self._lang = lang if lang in SUPPORTED_LANGUAGES else None

    async def _resolve_lang(
        self,
        interaction: discord.Interaction | None = None,
        explicit_lang: str | None = None,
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
                get_string("antiraid.dashboard.menu_not_for_you", lang),
                ephemeral=True,
            )
            return False
        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message(
                get_string("antiraid.dashboard.no_permission", lang),
                ephemeral=True,
            )
            return False
        self._lang = lang
        return True

    async def _refresh_view(self, interaction: discord.Interaction) -> None:
        lang = await self._resolve_lang(interaction)
        await self.build(lang=lang)
        if not interaction.response.is_done():
            await interaction.response.edit_message(view=self, allowed_mentions=discord.AllowedMentions.none())
        else:
            await interaction.edit_original_response(view=self)

    async def _update_config_fields(
        self, interaction: discord.Interaction, updates: dict[str, Any]
    ) -> None:
        settings = await self.server_settings.get_settings(self.guild.id)
        config = get_antiraid_config(settings)
        config.update(updates)
        settings["antiraid"] = config
        await self.server_settings.update_settings(self.guild.id, settings)
        await self._refresh_view(interaction)

    async def _toggle_key(self, interaction: discord.Interaction, key: str) -> None:
        settings = await self.server_settings.get_settings(self.guild.id)
        config = get_antiraid_config(settings)
        config[key] = not bool(config.get(key, False))
        settings["antiraid"] = config
        await self.server_settings.update_settings(self.guild.id, settings)
        await self._refresh_view(interaction)

    def _build_tab_navigation_row(self, lang: str) -> discord.ui.ActionRow:
        tab_keys = (
            "antiraid.dashboard.tabs.protection",
            "antiraid.dashboard.tabs.thresholds",
            "antiraid.dashboard.tabs.actions",
            "antiraid.dashboard.tabs.exemptions",
        )
        buttons = []
        for idx, tkey in enumerate(tab_keys):
            btn = discord.ui.Button(
                label=get_string(tkey, lang)[:80],
                style=discord.ButtonStyle.primary if self.page == idx else discord.ButtonStyle.secondary,
                disabled=(self.page == idx),
                custom_id=f"antiraid_dash_tab_{idx}",
            )

            async def _switch_tab(interaction: discord.Interaction, target: int = idx) -> None:
                self.page = target
                await self._refresh_view(interaction)

            btn.callback = _switch_tab
            buttons.append(btn)
        return discord.ui.ActionRow(*buttons)

    def _build_tab_protection(self, items: list[Any], config: dict[str, Any], lang: str) -> None:
        items.append(
            discord.ui.TextDisplay(
                content=f"## {get_string('antiraid.dashboard.protection.header', lang)}"
            )
        )
        on_short = get_string("antiraid.dashboard.on_short", lang)[:80]
        off_short = get_string("antiraid.dashboard.off_short", lang)[:80]

        toggles = (
            ("phishing_enabled", "antiraid.dashboard.protection.phishing_label", "antiraid.dashboard.protection.phishing_desc"),
            ("redirect_check_enabled", "antiraid.dashboard.protection.redirect_label", "antiraid.dashboard.protection.redirect_desc"),
            ("duplicate_raid_enabled", "antiraid.dashboard.protection.raid_label", "antiraid.dashboard.protection.raid_desc"),
            ("burst_enabled", "antiraid.dashboard.protection.burst_label", "antiraid.dashboard.protection.burst_desc"),
        )
        for key, label_key, desc_key in toggles:
            enabled = bool(config.get(key, False))
            btn = discord.ui.Button(
                label=on_short if enabled else off_short,
                style=discord.ButtonStyle.success if enabled else discord.ButtonStyle.secondary,
                custom_id=f"antiraid_dash_toggle_{key}",
            )
            btn.callback = lambda i, k=key: self._toggle_key(i, k)
            items.append(
                discord.ui.Section(
                    discord.ui.TextDisplay(
                        content=(
                            f"**{get_string(label_key, lang)}**\n"
                            f"-# {get_string(desc_key, lang)}"
                        )
                    ),
                    accessory=btn,
                )
            )

        items.append(
            discord.ui.TextDisplay(
                content=f"**{get_string('antiraid.dashboard.protection.log_channel_label', lang)}**"
            )
        )
        log_select = discord.ui.ChannelSelect(
            placeholder=get_string("antiraid.dashboard.protection.log_channel_placeholder", lang)[:100],
            channel_types=[discord.ChannelType.text],
            min_values=0,
            max_values=1,
            custom_id="antiraid_dash_log_channel",
        )
        log_cid = config.get("log_channel_id")
        if log_cid:
            log_select.default_values = [discord.Object(id=int(log_cid))]

        async def _log_ch_cb(interaction: discord.Interaction) -> None:
            new_cid = int(log_select.values[0].id) if log_select.values else None
            await self._update_config_fields(interaction, {"log_channel_id": new_cid})

        log_select.callback = _log_ch_cb
        items.append(discord.ui.ActionRow(log_select))

    def _build_tab_thresholds(self, items: list[Any], config: dict[str, Any], lang: str) -> None:
        items.append(
            discord.ui.TextDisplay(
                content=f"## {get_string('antiraid.dashboard.thresholds.header', lang)}"
            )
        )
        edit_label = get_string("antiraid.dashboard.edit_btn", lang)[:80]
        timeout_mins = max(1, int(config.get("timeout_duration_seconds", 600)) // 60)

        rows = (
            (
                "dup",
                get_string("antiraid.dashboard.thresholds.dup_label", lang),
                get_string(
                    "antiraid.dashboard.thresholds.dup_desc",
                    lang,
                    window=config["duplicate_window_seconds"],
                    channels=config["duplicate_channel_threshold"],
                ),
                _DuplicateThresholdsModal,
            ),
            (
                "burst_win",
                get_string("antiraid.dashboard.thresholds.burst_win_label", lang),
                get_string(
                    "antiraid.dashboard.thresholds.burst_win_desc",
                    lang,
                    window=config["burst_window_seconds"],
                    messages=config["burst_message_threshold"],
                ),
                _BurstWindowModal,
            ),
            (
                "burst_lim",
                get_string("antiraid.dashboard.thresholds.burst_lim_label", lang),
                get_string(
                    "antiraid.dashboard.thresholds.burst_lim_desc",
                    lang,
                    urls=config["burst_url_threshold"],
                    attachments=config["burst_attachment_threshold"],
                    mentions=config["burst_mention_threshold"],
                ),
                _BurstLimitsModal,
            ),
            (
                "timeout",
                get_string("antiraid.dashboard.thresholds.timeout_label", lang),
                get_string(
                    "antiraid.dashboard.thresholds.timeout_desc",
                    lang,
                    minutes=timeout_mins,
                ),
                _TimeoutDurationModal,
            ),
        )
        for cid_suffix, title_txt, desc_txt, modal_cls in rows:
            btn = discord.ui.Button(
                label=edit_label,
                style=discord.ButtonStyle.primary,
                custom_id=f"antiraid_dash_edit_{cid_suffix}",
            )

            async def _open_modal(
                interaction: discord.Interaction,
                mcls=modal_cls,
            ) -> None:
                lang_inner = await resolve_locale(interaction)
                latest_settings = await self.server_settings.get_settings(self.guild.id)
                latest_cfg = get_antiraid_config(latest_settings)
                await interaction.response.send_modal(mcls(self, latest_cfg, lang_inner))

            btn.callback = _open_modal
            items.append(
                discord.ui.Section(
                    discord.ui.TextDisplay(content=f"**{title_txt}**\n-# {desc_txt}"),
                    accessory=btn,
                )
            )

    def _build_tab_actions(self, items: list[Any], config: dict[str, Any], lang: str) -> None:
        items.append(
            discord.ui.TextDisplay(
                content=f"## {get_string('antiraid.dashboard.actions.header', lang)}"
            )
        )
        placeholder = get_string("antiraid.dashboard.actions.select_placeholder", lang)[:100]
        action_fields = (
            ("max_action", "antiraid.dashboard.actions.max_action_label", "antiraid.dashboard.actions.max_action_desc"),
            ("phishing_min_action", "antiraid.dashboard.actions.phishing_min_label", "antiraid.dashboard.actions.phishing_min_desc"),
            ("raid_min_action", "antiraid.dashboard.actions.raid_min_label", "antiraid.dashboard.actions.raid_min_desc"),
            ("burst_min_action", "antiraid.dashboard.actions.burst_min_label", "antiraid.dashboard.actions.burst_min_desc"),
        )
        for field_key, label_key, desc_key in action_fields:
            current_val = str(config.get(field_key, "delete"))
            items.append(
                discord.ui.TextDisplay(
                    content=f"**{get_string(label_key, lang)}**\n-# {get_string(desc_key, lang)}"
                )
            )
            sel = discord.ui.Select(
                placeholder=placeholder,
                min_values=1,
                max_values=1,
                custom_id=f"antiraid_dash_select_{field_key}",
            )
            for act in ACTION_LADDER:
                sel.add_option(
                    label=get_string(f"antiraid.action_labels.{act}", lang)[:100],
                    value=act,
                    default=(act == current_val),
                )

            async def _action_cb(
                interaction: discord.Interaction,
                fkey: str = field_key,
                s: discord.ui.Select = sel,
            ) -> None:
                if s.values:
                    await self._update_config_fields(interaction, {fkey: str(s.values[0])})

            sel.callback = _action_cb
            items.append(discord.ui.ActionRow(sel))

    def _build_tab_exemptions(self, items: list[Any], config: dict[str, Any], lang: str) -> None:
        items.append(
            discord.ui.TextDisplay(
                content=f"## {get_string('antiraid.dashboard.exemptions.header', lang)}"
            )
        )

        items.append(
            discord.ui.TextDisplay(
                content=(
                    f"**{get_string('antiraid.dashboard.exemptions.roles_label', lang)}**\n"
                    f"-# {get_string('antiraid.dashboard.exemptions.roles_desc', lang)}"
                )
            )
        )
        role_select = discord.ui.RoleSelect(
            placeholder=get_string("antiraid.dashboard.exemptions.roles_placeholder", lang)[:100],
            min_values=0,
            max_values=10,
            custom_id="antiraid_dash_exempt_roles",
        )
        role_ids = [int(r) for r in (config.get("exempt_role_ids") or []) if int(r) != self.guild.id]
        if role_ids:
            role_select.default_values = [discord.Object(id=rid) for rid in role_ids[:10]]

        async def _roles_cb(interaction: discord.Interaction) -> None:
            new_roles = [int(r.id) for r in role_select.values if int(r.id) != self.guild.id]
            await self._update_config_fields(interaction, {"exempt_role_ids": new_roles})

        role_select.callback = _roles_cb
        items.append(discord.ui.ActionRow(role_select))

        items.append(
            discord.ui.TextDisplay(
                content=(
                    f"**{get_string('antiraid.dashboard.exemptions.channels_label', lang)}**\n"
                    f"-# {get_string('antiraid.dashboard.exemptions.channels_desc', lang)}"
                )
            )
        )
        chan_select = discord.ui.ChannelSelect(
            placeholder=get_string("antiraid.dashboard.exemptions.channels_placeholder", lang)[:100],
            channel_types=[
                discord.ChannelType.text,
                discord.ChannelType.category,
                discord.ChannelType.forum,
                discord.ChannelType.news,
            ],
            min_values=0,
            max_values=10,
            custom_id="antiraid_dash_exempt_channels",
        )
        chan_ids = [int(c) for c in (config.get("exempt_channel_ids") or [])]
        if chan_ids:
            chan_select.default_values = [discord.Object(id=cid) for cid in chan_ids[:10]]

        async def _chans_cb(interaction: discord.Interaction) -> None:
            new_chans = [int(c.id) for c in chan_select.values]
            await self._update_config_fields(interaction, {"exempt_channel_ids": new_chans})

        chan_select.callback = _chans_cb
        items.append(discord.ui.ActionRow(chan_select))

    async def build(self, lang: str | None = None) -> None:
        self.clear_items()
        settings = await self.server_settings.get_settings(self.guild.id)
        config = get_antiraid_config(settings)
        lang = await self._resolve_lang(explicit_lang=lang)

        enabled = bool(config["enabled"])
        master_btn = discord.ui.Button(
            label=get_string(
                "antiraid.dashboard.on_short" if enabled else "antiraid.dashboard.off_short",
                lang,
            )[:80],
            style=discord.ButtonStyle.success if enabled else discord.ButtonStyle.secondary,
            custom_id="antiraid_dash_toggle_enabled",
        )
        master_btn.callback = lambda i: self._toggle_key(i, "enabled")

        status_label = get_string(
            "antiraid.common.enabled" if enabled else "antiraid.common.disabled",
            lang,
        )
        log_ch = (
            f"<#{config['log_channel_id']}>"
            if config.get("log_channel_id")
            else get_string("antiraid.common.not_set", lang)
        )
        max_action_label = get_string(f"antiraid.action_labels.{config['max_action']}", lang)
        subtitle = get_string(
            "antiraid.dashboard.subtitle",
            lang,
            status=status_label,
            log_channel=log_ch,
            max_action=max_action_label,
        )

        title_section = discord.ui.Section(
            discord.ui.TextDisplay(
                content=f"# <a:shield:1586144445357891867> {get_string('antiraid.dashboard.title', lang)}\n{subtitle}"
            ),
            accessory=master_btn,
        )

        items: list[Any] = [
            title_section,
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            self._build_tab_navigation_row(lang),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
        ]

        if self.page == 0:
            self._build_tab_protection(items, config, lang)
        elif self.page == 1:
            self._build_tab_thresholds(items, config, lang)
        elif self.page == 2:
            self._build_tab_actions(items, config, lang)
        else:
            self._build_tab_exemptions(items, config, lang)

        footer = get_string(
            "antiraid.dashboard.footer",
            lang,
            page=self.page + 1,
            total=self.total_pages,
        )
        accent = discord.Colour.green() if enabled else discord.Colour.red()
        template.populate_panel(self, items, accent_colour=accent, footer=footer)


class AntiRaidDashButton(discord.ui.Button):
    """Dashboard entry button for Anti-Raid & Anti-Phishing settings."""

    def __init__(self, bot_instance: commands.Bot, server_settings: Any, lang: str = "en") -> None:
        super().__init__(
            label=get_string("antiraid.dashboard.button_label", lang),
            style=discord.ButtonStyle.secondary,
            custom_id="antiraid_dash_main",
        )
        self.bot = bot_instance
        self.server_settings = server_settings
        self.lang = lang

    async def callback(self, interaction: discord.Interaction) -> None:
        lang = await resolve_locale(interaction)
        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message(
                get_string("antiraid.dashboard.no_permission", lang),
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        view = AntiRaidDashboardView(
            self.bot,
            self.server_settings,
            interaction.guild,
            interaction.user,
            from_dashboard=True,
            lang=lang,
        )
        await view.build(lang=lang)
        await interaction.followup.send(view=view, ephemeral=True)


register_dashboard_button(AntiRaidDashButton)


def _register_antiraid_settings() -> None:
    """Register all 20 antiraid.* settings in core.settings_registry for /ask."""
    try:
        from core.settings_registry import SettingValidationError, register_setting
    except ImportError:
        return

    def _window_from_ai(val: Any, _current: Any = None, _ctx: Any = None) -> int:
        try:
            parsed = int(val)
        except (TypeError, ValueError) as exc:
            raise SettingValidationError(f"Window duration must be an integer between {MIN_WINDOW_SECONDS} and {MAX_WINDOW_SECONDS}.") from exc
        return clamp_window_seconds(parsed, 10)

    def _action_from_ai(val: Any, _current: Any = None, _ctx: Any = None) -> str:
        s = str(val or "").strip().lower()
        if s not in ACTION_LADDER:
            raise SettingValidationError(f"Invalid action '{val}'. Allowed: {', '.join(ACTION_LADDER)}.")
        return s

    bool_specs = (
        ("enabled", False, "Enable or disable deterministic Anti-Raid & Anti-Phishing protection."),
        ("phishing_enabled", True, "Enable known phishing domain blocking."),
        ("redirect_check_enabled", True, "Follow safe HTTP redirects to detect obfuscated phishing URLs."),
        ("duplicate_raid_enabled", True, "Detect duplicate message raids across multiple channels."),
        ("burst_enabled", True, "Detect high-frequency message/URL/attachment/mention bursts."),
    )
    for key, default, desc in bool_specs:
        register_setting(
            key=f"antiraid.{key}",
            description=desc,
            value_type="bool",
            default=default,
            storage_path=("antiraid", key),
            category="antiraid",
            source="antiraid",
        )

    register_setting(
        key="antiraid.log_channel_id",
        description="Channel ID for dedicated Anti-Raid alert cards (or null to disable).",
        value_type="channel_id",
        default=None,
        nullable=True,
        storage_path=("antiraid", "log_channel_id"),
        category="antiraid",
        source="antiraid",
    )

    for key in ("duplicate_window_seconds", "burst_window_seconds"):
        register_setting(
            key=f"antiraid.{key}",
            description=f"Sliding window duration in seconds ({MIN_WINDOW_SECONDS}-{MAX_WINDOW_SECONDS}).",
            value_type="int",
            default=10,
            from_ai=_window_from_ai,
            storage_path=("antiraid", key),
            category="antiraid",
            source="antiraid",
        )

    int_specs = (
        ("duplicate_channel_threshold", 3, 2, 10, "Distinct channels with duplicate payload to trigger raid mitigation."),
        ("burst_message_threshold", 5, 2, 50, "Messages per window before burst mitigation triggers."),
        ("burst_url_threshold", 4, 1, 50, "URLs per window before burst mitigation triggers."),
        ("burst_attachment_threshold", 4, 1, 50, "Attachments per window before burst mitigation triggers."),
        ("burst_mention_threshold", 6, 1, 50, "Mentions per window before burst mitigation triggers."),
        ("timeout_duration_seconds", 600, 60, 604800, "Timeout duration in seconds when timeout action is applied."),
    )
    for key, default, lo, hi, desc in int_specs:
        register_setting(
            key=f"antiraid.{key}",
            description=desc,
            value_type="int",
            default=default,
            min_value=lo,
            max_value=hi,
            storage_path=("antiraid", key),
            category="antiraid",
            source="antiraid",
        )

    action_specs = (
        ("max_action", "ban", "Maximum escalating penalty action allowed (delete, warn, timeout, ban)."),
        ("phishing_min_action", "warn", "Minimum action for confirmed phishing hits."),
        ("raid_min_action", "timeout", "Minimum action for cross-channel duplicate raid hits."),
        ("burst_min_action", "delete", "Minimum action for burst spam hits."),
    )
    for key, default, desc in action_specs:
        register_setting(
            key=f"antiraid.{key}",
            description=desc,
            value_type="enum",
            default=default,
            choices=list(ACTION_LADDER),
            from_ai=_action_from_ai,
            storage_path=("antiraid", key),
            category="antiraid",
            source="antiraid",
        )

    list_specs = (
        ("exempt_role_ids", "role_id_list", "List of role IDs exempt from Anti-Raid checks."),
        ("exempt_channel_ids", "channel_id_list", "List of channel IDs exempt from Anti-Raid checks."),
    )
    for key, vtype, desc in list_specs:
        register_setting(
            key=f"antiraid.{key}",
            description=desc,
            value_type=vtype,
            default=[],
            storage_path=("antiraid", key),
            category="antiraid",
            source="antiraid",
        )


_register_antiraid_settings()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AntiRaidCog(bot))
