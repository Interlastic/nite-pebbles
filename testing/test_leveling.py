"""Offline unit tests for the Leveling & XP pebble (leveling.py)."""

from __future__ import annotations

import ast
import json
import sys
import types
import unittest
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock

TESTING_DIR = Path(__file__).resolve().parent
PEBBLES_ROOT = TESTING_DIR.parent
NITEBOT_ROOT = Path("/home/antigravity/Interlastic/nitebot")

for p in (str(PEBBLES_ROOT), str(NITEBOT_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

# Cleanly mock discord and NiteBot runtime modules when running offline without discord.py
if "discord" not in sys.modules:
    try:
        import discord  # noqa: F401
    except ImportError:
        discord_mod = types.ModuleType("discord")

        class _Member:
            pass

        class _Role:
            pass

        class _Permissions:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

        class _Color:
            def __init__(self, value: int = 0x5865F2):
                self.value = value

            def __eq__(self, other):
                if isinstance(other, _Color):
                    return self.value == other.value
                return self.value == other

            @staticmethod
            def blurple():
                return _Color(0x5865F2)

            @staticmethod
            def green():
                return _Color(0x57F287)

            @staticmethod
            def red():
                return _Color(0xED4245)

        class _ButtonStyle:
            primary = 1
            secondary = 2
            success = 3
            danger = 4

        class _TextStyle:
            short = 1
            paragraph = 2

        class _HTTPException(Exception):
            pass

        class _Forbidden(_HTTPException):
            pass

        discord_mod.Member = _Member
        discord_mod.Role = _Role
        discord_mod.Guild = MagicMock
        discord_mod.Message = MagicMock
        discord_mod.Interaction = MagicMock
        discord_mod.Permissions = _Permissions
        discord_mod.Color = _Color
        discord_mod.Colour = _Color
        discord_mod.ButtonStyle = _ButtonStyle
        discord_mod.TextStyle = _TextStyle
        discord_mod.SeparatorSpacing = types.SimpleNamespace(small="small", large="large")
        discord_mod.ChannelType = types.SimpleNamespace(text="text", voice="voice", category="category", news="news", forum="forum")
        class _SelectOption:
            def __init__(self, label="", value="", description="", default=False, emoji=None):
                self.label = label
                self.value = value
                self.description = description
                self.default = default
                self.emoji = emoji

        class _AllowedMentions:
            def __init__(self, *, users=True, roles=True, everyone=True, replied_user=True):
                self.users = users
                self.roles = roles
                self.everyone = everyone
                self.replied_user = replied_user

            @classmethod
            def none(cls):
                return cls(users=False, roles=False, everyone=False, replied_user=False)

            def __eq__(self, other):
                if not isinstance(other, _AllowedMentions):
                    return False
                return (
                    self.users == other.users
                    and self.roles == other.roles
                    and self.everyone == other.everyone
                )

        class _MediaGalleryItem:
            def __init__(self, media="", description=None, spoiler=False):
                self.media = media
                self.description = description
                self.spoiler = spoiler

        discord_mod.SelectOption = _SelectOption
        discord_mod.AllowedMentions = _AllowedMentions
        discord_mod.MediaGalleryItem = _MediaGalleryItem
        discord_mod.Object = lambda id: types.SimpleNamespace(id=id)
        discord_mod.HTTPException = _HTTPException
        discord_mod.Forbidden = _Forbidden
        discord_mod.abc = types.SimpleNamespace(User=object)

        ui_mod = types.ModuleType("discord.ui")

        class _LayoutView:
            def __init__(self, *args, **kwargs):
                self._items = []

            def clear_items(self):
                self._items.clear()

            def add_item(self, item):
                self._items.append(item)

            @property
            def children(self):
                return self._items

        class _Modal:
            def __init__(self, *args, **kwargs):
                self._items = []

            def add_item(self, item):
                self._items.append(item)

        class _Button:
            def __init__(self, *args, **kwargs):
                self.kwargs = kwargs
                self.label = kwargs.get("label")
                self.style = kwargs.get("style")
                self.custom_id = kwargs.get("custom_id")
                self.disabled = kwargs.get("disabled", False)
                self.callback = None

        class _DummyComponent:
            def __init__(self, *args, **kwargs):
                self.args = args
                self.kwargs = kwargs
                self.children = [a for a in args if not isinstance(a, (str, bytes, int, float, bool, type(None)))]
                self.options = []
                self.values = []
                for k, v in kwargs.items():
                    if k not in ("options", "values"):
                        setattr(self, k, v)
                if "options" in kwargs:
                    self.options = list(kwargs["options"])
                if "values" in kwargs:
                    self.values = list(kwargs["values"])

            def add_option(self, *args, **kwargs):
                self.options.append((args, kwargs))

        ui_mod.LayoutView = _LayoutView
        ui_mod.Modal = _Modal
        ui_mod.Button = _Button
        ui_mod.TextInput = type("TextInput", (_DummyComponent,), {})
        ui_mod.TextDisplay = type("TextDisplay", (_DummyComponent,), {})
        ui_mod.Separator = type("Separator", (_DummyComponent,), {})
        ui_mod.Section = type("Section", (_DummyComponent,), {})
        ui_mod.Thumbnail = type("Thumbnail", (_DummyComponent,), {})
        ui_mod.MediaGallery = type("MediaGallery", (_DummyComponent,), {})
        ui_mod.Container = type("Container", (_DummyComponent,), {})
        ui_mod.ActionRow = type("ActionRow", (_DummyComponent,), {})
        ui_mod.Select = type("Select", (_DummyComponent,), {})
        ui_mod.RoleSelect = type("RoleSelect", (_DummyComponent,), {})
        ui_mod.ChannelSelect = type("ChannelSelect", (_DummyComponent,), {})
        ui_mod.Item = object

        app_commands_mod = types.ModuleType("discord.app_commands")

        class _Group:
            def __init__(self, *args, **kwargs):
                pass

            def command(self, *args, **kwargs):
                return lambda fn: fn

        class _RangeMeta(type):
            def __getitem__(cls, item):
                return int

        class _Range(metaclass=_RangeMeta):
            pass

        class _Choice:
            def __init__(self, name="", value=""):
                self.name = name
                self.value = value

        app_commands_mod.Group = _Group
        app_commands_mod.Range = _Range
        app_commands_mod.Choice = _Choice
        app_commands_mod.command = lambda *a, **kw: (lambda fn: fn)
        app_commands_mod.guild_only = lambda *a, **kw: (lambda fn: fn)
        app_commands_mod.describe = lambda *a, **kw: (lambda fn: fn)
        app_commands_mod.choices = lambda *a, **kw: (lambda fn: fn)

        ext_mod = types.ModuleType("discord.ext")
        commands_mod = types.ModuleType("discord.ext.commands")
        tasks_mod = types.ModuleType("discord.ext.tasks")

        class _LoopStub:
            def __init__(self, fn):
                self._fn = fn
                self._running = False

            def is_running(self):
                return self._running

            def start(self, *a, **kw):
                self._running = True

            def cancel(self):
                self._running = False

            def before_loop(self, fn):
                return fn

            def __call__(self, *a, **kw):
                return self._fn(*a, **kw)

        tasks_mod.loop = lambda *a, **kw: (lambda fn: _LoopStub(fn))

        class _Cog:
            @staticmethod
            def listener(*args, **kwargs):
                return lambda fn: fn

        commands_mod.Cog = _Cog
        commands_mod.Bot = MagicMock

        discord_mod.File = MagicMock
        discord_mod.Attachment = MagicMock
        discord_mod.abc = types.SimpleNamespace(User=object, Messageable=object)
        discord_mod.ui = ui_mod
        discord_mod.app_commands = app_commands_mod
        ext_mod.commands = commands_mod
        ext_mod.tasks = tasks_mod

        sys.modules["discord"] = discord_mod
        sys.modules["discord.ui"] = ui_mod
        sys.modules["discord.app_commands"] = app_commands_mod
        sys.modules["discord.ext"] = ext_mod
        sys.modules["discord.ext.commands"] = commands_mod
        sys.modules["discord.ext.tasks"] = tasks_mod

if "core.db_manager" not in sys.modules:
    core_pkg = sys.modules.get("core") or types.ModuleType("core")
    if not hasattr(core_pkg, "__path__"):
        core_pkg.__path__ = [str(NITEBOT_ROOT / "core")]
    db_mod = types.ModuleType("core.db_manager")
    db_mod.db = MagicMock(enabled=False, pool=None)
    sys.modules["core"] = core_pkg
    sys.modules["core.db_manager"] = db_mod

if "ui_templates" not in sys.modules:
    ui_tpl_mod = types.ModuleType("ui_templates")
    _tpl_mock = MagicMock()

    def _populate_panel(view, items, accent_colour=None, footer=None):
        view.clear_items()
        panel_items = list(items)
        if footer:
            panel_items.append(sys.modules["discord.ui"].TextDisplay(content=f"-# {footer}"))
        container = sys.modules["discord.ui"].Container(*panel_items, accent_colour=accent_colour)
        view.add_item(container)
        return view

    _tpl_mock.populate_panel = _populate_panel
    ui_tpl_mod.template = _tpl_mock
    sys.modules["ui_templates"] = ui_tpl_mod

if "locales" not in sys.modules:
    locales_mod = types.ModuleType("locales")
    locales_mod.get_string = lambda key, lang="en", **kw: key
    locales_mod.resolve_locale = AsyncMock(return_value="en")
    sys.modules["locales"] = locales_mod

import discord
import leveling
from leveling import (
    DEFAULT_LEVELING_CONFIG,
    LevelingCog,
    LevelingStore,
    build_progress_bar,
    compute_role_reward_changes,
    level_from_xp,
    normalize_leveling_config,
    total_xp_for_level,
    validate_role_rewards_map,
    xp_for_level,
)


class InMemoryDB:
    """Minimal in-memory stub matching core.db_manager global_data API."""

    def __init__(self):
        self.enabled = False
        self.pool = None
        self._data: Dict[str, Any] = {}

    async def get_global_data(self, key: str):
        return self._data.get(key)

    async def save_global_data(self, key: str, value: Any):
        self._data[key] = value


class InMemoryServerSettings:
    """Minimal in-memory ServerSettings stub."""

    def __init__(self, initial: Dict[int, Dict[str, Any]] | None = None):
        self.store: Dict[int, Dict[str, Any]] = initial or {}

    async def get_settings(self, guild_id: int) -> Dict[str, Any]:
        return dict(self.store.get(guild_id, {"language": "en"}))

    async def update_settings(self, guild_id: int, new_settings: Dict[str, Any]) -> None:
        self.store[guild_id] = dict(new_settings)


def _flatten_keys(d: Dict[str, Any], prefix: str = "") -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k, v in d.items():
        full = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            out.update(_flatten_keys(v, full))
        else:
            out[full] = v
    return out


class TestXPCurveMath(unittest.TestCase):
    def test_xp_for_level_formula(self):
        self.assertEqual(xp_for_level(-1), 0)
        self.assertEqual(xp_for_level(0), 100)
        self.assertEqual(xp_for_level(1), 155)
        self.assertEqual(xp_for_level(2), 220)
        self.assertEqual(xp_for_level(5), 5 * 25 + 250 + 100)

    def test_total_xp_and_level_from_xp_roundtrip(self):
        self.assertEqual(level_from_xp(0), (0, 0, 100))
        self.assertEqual(level_from_xp(-50), (0, 0, 100))
        self.assertEqual(level_from_xp(99), (0, 99, 100))
        self.assertEqual(level_from_xp(100), (1, 0, 155))
        self.assertEqual(level_from_xp(254), (1, 154, 155))
        self.assertEqual(level_from_xp(255), (2, 0, 220))

        for lvl in range(0, 20):
            total = total_xp_for_level(lvl)
            computed_lvl, into, needed = level_from_xp(total)
            self.assertEqual(computed_lvl, lvl)
            self.assertEqual(into, 0)
            self.assertEqual(needed, xp_for_level(lvl))

    def test_progress_bar(self):
        self.assertEqual(build_progress_bar(0, 100, length=10), "`[░░░░░░░░░░] 0%`")
        self.assertEqual(build_progress_bar(50, 100, length=10), "`[█████░░░░░] 50%`")
        self.assertEqual(build_progress_bar(100, 100, length=10), "`[██████████] 100%`")


class TestRoleRewards(unittest.TestCase):
    def test_stack_rewards_adds_all_eligible_missing(self):
        rewards = {"1": 101, "5": 105, "10": 110}
        to_add, to_remove = compute_role_reward_changes(
            level=6,
            role_rewards=rewards,
            stack_rewards=True,
            current_role_ids={101},
        )
        self.assertEqual(to_add, [105])
        self.assertEqual(to_remove, [])

    def test_replace_rewards_keeps_only_highest(self):
        rewards = {"1": 101, "5": 105, "10": 110}
        to_add, to_remove = compute_role_reward_changes(
            level=6,
            role_rewards=rewards,
            stack_rewards=False,
            current_role_ids={101, 999},
        )
        self.assertEqual(to_add, [105])
        self.assertEqual(to_remove, [101])

    def test_no_eligible_rewards(self):
        rewards = {"5": 105, "10": 110}
        to_add, to_remove = compute_role_reward_changes(
            level=2,
            role_rewards=rewards,
            stack_rewards=False,
            current_role_ids={999},
        )
        self.assertEqual(to_add, [])
        self.assertEqual(to_remove, [])


class TestSettingsValidationAndRegistry(unittest.TestCase):
    def test_normalize_config_defaults_and_clamping(self):
        cfg = normalize_leveling_config(None)
        self.assertEqual(cfg, DEFAULT_LEVELING_CONFIG)
        self.assertFalse(cfg["enabled"])

        messy = normalize_leveling_config(
            {
                "enabled": True,
                "cooldown_seconds": 99999,
                "xp_min": 50,
                "xp_max": 10,
                "announce_mode": "disabled",
                "announce_channel_id": "123456",
                "ignored_channel_ids": ["111", 111, "bad"],
                "ignored_role_ids": ["222", "nope"],
                "role_rewards": {"5": "333", "0": "444", "bad": "555"},
                "stack_rewards": False,
            }
        )
        self.assertTrue(messy["enabled"])
        self.assertEqual(messy["cooldown_seconds"], 3600)
        self.assertEqual(messy["xp_min"], 10)
        self.assertEqual(messy["xp_max"], 50)
        self.assertEqual(messy["announce_mode"], "off")
        self.assertEqual(messy["announce_channel_id"], 123456)
        self.assertEqual(messy["ignored_channel_ids"], [111])
        self.assertEqual(messy["ignored_role_ids"], [222])
        self.assertEqual(messy["role_rewards"], {"5": 333})
        self.assertFalse(messy["stack_rewards"])

    def test_validate_role_rewards_map(self):
        valid = validate_role_rewards_map({"5": "<@&123456789>", "10": 987654321})
        self.assertEqual(valid, {"5": 123456789, "10": 987654321})

        with self.assertRaises(ValueError):
            validate_role_rewards_map("not-a-dict")
        with self.assertRaises(ValueError):
            validate_role_rewards_map({"0": "123"})
        with self.assertRaises(ValueError):
            validate_role_rewards_map({"5": "not-a-role"})

    def test_settings_registry_keys_registered(self):
        from core.settings_registry import settings_registry

        leveling.register_leveling_settings()
        expected_keys = [
            "leveling.enabled",
            "leveling.cooldown_seconds",
            "leveling.xp_min",
            "leveling.xp_max",
            "leveling.min_message_length",
            "leveling.ignore_commands",
            "leveling.global_multiplier",
            "leveling.channel_multipliers",
            "leveling.role_multipliers",
            "leveling.announce_mode",
            "leveling.announce_channel_id",
            "leveling.level_up_message",
            "leveling.announce_delete_after_seconds",
            "leveling.card_accent_color",
            "leveling.dm_on_reward",
            "leveling.reset_on_leave",
            "leveling.ignored_channel_ids",
            "leveling.ignored_role_ids",
            "leveling.role_rewards",
            "leveling.stack_rewards",
        ]
        for key in expected_keys:
            defn = settings_registry.get(key)
            self.assertIsNotNone(defn, f"Missing setting registration: {key}")
            self.assertEqual(defn.category, "leveling")

        # Pebbles must NEVER be server-mintable via leveling
        self.assertNotIn("pebbles_reward_per_level", DEFAULT_LEVELING_CONFIG)
        self.assertNotIn(
            "pebbles_reward_per_level",
            normalize_leveling_config({"pebbles_reward_per_level": 500}),
        )
        self.assertIsNone(settings_registry.get("leveling.pebbles_reward_per_level"))

    def test_new_config_fields_clamping_and_validators(self):
        cfg = normalize_leveling_config(
            {
                "min_message_length": 500,
                "ignore_commands": False,
                "global_multiplier": 9.9,
                "channel_multipliers": {"10": 2.5, "20": 0.01, "bad": 2.0},
                "role_multipliers": {"30": 6.0},
                "level_up_message": "  GG {user}!  ",
                "announce_delete_after_seconds": 999,
                "card_accent_color": "00ffaa",
                "dm_on_reward": True,
                "pebbles_reward_per_level": 50000,
                "reset_on_leave": True,
            }
        )
        self.assertEqual(cfg["min_message_length"], 100)
        self.assertFalse(cfg["ignore_commands"])
        self.assertEqual(cfg["global_multiplier"], 5.0)
        self.assertEqual(cfg["channel_multipliers"], {"10": 2.5, "20": 0.25})
        self.assertEqual(cfg["role_multipliers"], {"30": 5.0})
        self.assertEqual(cfg["level_up_message"], "GG {user}!")
        self.assertEqual(cfg["announce_delete_after_seconds"], 300)
        self.assertEqual(cfg["card_accent_color"], "#00FFAA")
        self.assertTrue(cfg["dm_on_reward"])
        self.assertNotIn("pebbles_reward_per_level", cfg)
        self.assertTrue(cfg["reset_on_leave"])

        # Hex validator
        self.assertEqual(leveling.validate_hex_color("#abcdef"), "#ABCDEF")
        self.assertEqual(leveling.validate_hex_color("123456"), "#123456")
        with self.assertRaises(ValueError):
            leveling.validate_hex_color("#12345")
        with self.assertRaises(ValueError):
            leveling.validate_hex_color("ZZZZZZ")

        # Parse hex color
        self.assertEqual(leveling.parse_hex_color("#FF0000"), discord.Color(0xFF0000))
        self.assertEqual(leveling.parse_hex_color("not-a-color"), discord.Color.blurple())

        # Multipliers map validator
        self.assertEqual(
            leveling.validate_multipliers_map({"<#123>": "1.5"}, kind="channel"),
            {"123": 1.5},
        )
        self.assertEqual(
            leveling.validate_multipliers_map({"<@&456>": 2}, kind="role"),
            {"456": 2.0},
        )
        with self.assertRaises(ValueError):
            leveling.validate_multipliers_map({"123": 10.0}, kind="channel")
        with self.assertRaises(ValueError):
            leveling.validate_multipliers_map({"bad": 1.5}, kind="role")


class TestMultipliersAndTemplates(unittest.TestCase):
    def test_effective_multiplier_and_apply(self):
        cfg = normalize_leveling_config(
            {
                "global_multiplier": 1.5,
                "channel_multipliers": {"10": 2.0},
                "role_multipliers": {"100": 1.2, "200": 2.5},
            }
        )
        # Global * channel * max(role) = 1.5 * 2.0 * 2.5 = 7.5
        mult = leveling.compute_effective_multiplier(cfg, channel_id=10, role_ids=[100, 200])
        self.assertEqual(mult, 7.5)
        self.assertEqual(leveling.apply_xp_multiplier(20, mult), 150)

        # Thread inherits parent channel multiplier
        thread_mult = leveling.compute_effective_multiplier(
            cfg, channel_id=999, role_ids=[], parent_channel_id=10
        )
        self.assertEqual(thread_mult, 3.0)

        # Minimum 1 XP even with tiny multiplier
        self.assertEqual(leveling.apply_xp_multiplier(1, 0.25), 1)

    def test_render_level_up_message(self):
        out = leveling.render_level_up_message(
            "GG {user}! Level {level} (+{xp} XP, total {total_xp}) {rewards} {unmatched}",
            user="<@1>",
            level=5,
            xp=45,
            total_xp=1250,
            rewards="Unlocked role: @VIP",
        )
        self.assertEqual(
            out,
            "GG <@1>! Level 5 (+45 XP, total 1,250) Unlocked role: @VIP {unmatched}",
        )


class TestCooldownAndEligibility(unittest.TestCase):
    def setUp(self):
        bot = MagicMock()
        self.cog = LevelingCog(bot, store=LevelingStore(InMemoryDB()))

    def _make_message(
        self,
        *,
        guild_id: int = 1,
        channel_id: int = 10,
        parent_id: int | None = None,
        user_id: int = 100,
        is_bot: bool = False,
        role_ids: List[int] | None = None,
        content: str = "hello world",
    ):
        msg = MagicMock()
        msg.guild = MagicMock(id=guild_id)
        msg.channel = MagicMock(id=channel_id, parent_id=parent_id)
        msg.content = content
        author = MagicMock(spec=discord.Member)
        author.id = user_id
        author.bot = is_bot
        author.roles = [MagicMock(id=rid) for rid in (role_ids or [])]
        msg.author = author
        return msg

    def test_cooldown_enforcement(self):
        self.assertFalse(self.cog._is_on_cooldown(1, 100, 60, now=1000.0))
        self.cog._record_cooldown(1, 100, now=1000.0)
        self.assertTrue(self.cog._is_on_cooldown(1, 100, 60, now=1030.0))
        self.assertFalse(self.cog._is_on_cooldown(1, 100, 60, now=1060.0))
        self.assertFalse(self.cog._is_on_cooldown(1, 100, 0, now=1001.0))

    def test_ignored_channels_and_roles(self):
        cfg = normalize_leveling_config(
            {
                "enabled": True,
                "ignored_channel_ids": [10],
                "ignored_role_ids": [50],
            }
        )
        # Ignored channel
        self.assertFalse(self.cog._is_message_eligible(self._make_message(channel_id=10), cfg))
        # Thread inside ignored parent channel
        self.assertFalse(self.cog._is_message_eligible(self._make_message(channel_id=99, parent_id=10), cfg))
        # Ignored role
        self.assertFalse(self.cog._is_message_eligible(self._make_message(channel_id=20, role_ids=[50]), cfg))
        # Bot user
        self.assertFalse(self.cog._is_message_eligible(self._make_message(channel_id=20, is_bot=True), cfg))
        # Eligible user
        self.assertTrue(self.cog._is_message_eligible(self._make_message(channel_id=20, role_ids=[99]), cfg))
        # Disabled guild
        cfg["enabled"] = False
        self.assertFalse(self.cog._is_message_eligible(self._make_message(channel_id=20), cfg))

    def test_min_message_length_and_ignore_commands(self):
        cfg = normalize_leveling_config(
            {
                "enabled": True,
                "min_message_length": 5,
                "ignore_commands": True,
            }
        )
        # Too short
        self.assertFalse(self.cog._is_message_eligible(self._make_message(content="hi"), cfg))
        self.assertFalse(self.cog._is_message_eligible(self._make_message(content="   ok  "), cfg))
        # Command prefixes
        for prefix in ("/", "!", "?", "."):
            self.assertFalse(
                self.cog._is_message_eligible(self._make_message(content=f"{prefix}help me"), cfg)
            )
        # Valid message
        self.assertTrue(self.cog._is_message_eligible(self._make_message(content="hello there"), cfg))

        # Disable ignore_commands -> command prefix allowed
        cfg["ignore_commands"] = False
        self.assertTrue(self.cog._is_message_eligible(self._make_message(content="!help me"), cfg))


class TestLevelingStore(unittest.IsolatedAsyncioTestCase):
    async def test_store_crud_and_leaderboard(self):
        store = LevelingStore(InMemoryDB())
        await store.add_xp(1, 100, 150)
        await store.add_xp(1, 200, 300)
        await store.add_xp(1, 300, 50)

        entries, total = await store.get_leaderboard(1, limit=2, offset=0)
        self.assertEqual(total, 3)
        self.assertEqual([e["user_id"] for e in entries], [200, 100])
        self.assertEqual(await store.get_user_rank(1, 200), 1)
        self.assertEqual(await store.get_user_rank(1, 100), 2)
        self.assertEqual(await store.get_user_rank(1, 300), 3)

        await store.set_xp(1, 300, 500)
        self.assertEqual(await store.get_user_rank(1, 300), 1)

        await store.reset_user(1, 300)
        self.assertIsNone(await store.get_user_rank(1, 300))
        stats = await store.get_user_stats(1, 300)
        self.assertEqual(stats, {"xp": 0, "messages": 0})

    async def test_reset_on_leave_listener(self):
        store = LevelingStore(InMemoryDB())
        await store.add_xp(1, 100, 250)
        server_settings = InMemoryServerSettings(
            {1: {"language": "en", "leveling": {"enabled": True, "reset_on_leave": False}}}
        )
        bot = MagicMock(server_settings=server_settings)
        cog = LevelingCog(bot, store=store)

        member = MagicMock(spec=discord.Member)
        member.id = 100
        member.bot = False
        member.guild = MagicMock(id=1)

        # Disabled -> keeps XP
        await cog.on_member_remove(member)
        self.assertEqual((await store.get_user_stats(1, 100))["xp"], 250)

        # Enabled -> clears XP
        server_settings.store[1]["leveling"]["reset_on_leave"] = True
        await cog.on_member_remove(member)
        self.assertEqual((await store.get_user_stats(1, 100))["xp"], 0)

    async def test_dashboard_builds_all_five_tabs(self):
        self.assertEqual(
            leveling.LevelingDashboardView.TABS,
            ("general", "curve", "antispam", "voice", "multipliers", "announcements", "rewards", "ignores"),
        )
        server_settings = InMemoryServerSettings(
            {
                1: {
                    "language": "en",
                    "leveling": {
                        "enabled": True,
                        "card_accent_color": "#57F287",
                        "role_rewards": {"5": 500, "10": 1000},
                    },
                }
            }
        )
        bot = MagicMock(server_settings=server_settings)
        guild = MagicMock(id=1)
        guild.get_role = MagicMock(side_effect=lambda rid: MagicMock(id=rid, name=f"Role{rid}"))
        guild.get_channel = MagicMock(side_effect=lambda cid: MagicMock(id=cid, name=f"chan-{cid}"))
        user = MagicMock(id=100)
        for tab in leveling.LevelingDashboardView.TABS:
            view = leveling.LevelingDashboardView(bot, server_settings, guild, user, active_tab=tab)
            await view.build()
            self.assertEqual(len(view._items), 1)
            self.assertGreaterEqual(len(view._items[0].args), 5)

        dash_view = leveling.LevelingDashboardView(
            bot, server_settings, guild, user, active_tab="general", from_dashboard=True
        )
        await dash_view.build()
        standalone_view = leveling.LevelingDashboardView(
            bot, server_settings, guild, user, active_tab="general", from_dashboard=False
        )
        await standalone_view.build()
        self.assertEqual(len(dash_view._items[0].args), len(standalone_view._items[0].args) + 1)

    async def test_role_reward_modal_saves_and_clears_selection(self):
        server_settings = InMemoryServerSettings(
            {1: {"language": "en", "leveling": {"enabled": True, "role_rewards": {}}}}
        )
        bot = MagicMock(server_settings=server_settings)
        guild = MagicMock(id=1)
        guild.get_role = MagicMock(return_value=MagicMock(id=777, name="Regular"))
        user = MagicMock(id=100)
        view = leveling.LevelingDashboardView(bot, server_settings, guild, user, active_tab="rewards")
        view._selected_reward_role_id = 777

        modal = leveling.LevelingRoleRewardModal(view, 777, "en")
        modal.level_input.value = "15"
        interaction = MagicMock()
        interaction.response = MagicMock()
        interaction.response.edit_message = AsyncMock()

        await modal.on_submit(interaction)
        cfg = await leveling.get_leveling_config(server_settings, 1)
        self.assertEqual(cfg["role_rewards"], {"15": 777})
        self.assertIsNone(view._selected_reward_role_id)
        interaction.response.edit_message.assert_awaited_once()


class TestLocalesAndStaticCompliance(unittest.TestCase):
    def test_locale_en_de_pl_parity(self):
        loaded = {}
        for lang in ("en", "de", "pl"):
            path = PEBBLES_ROOT / "locales" / f"{lang}.json"
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertIn("leveling", data)
            loaded[lang] = _flatten_keys(data["leveling"])

        en_keys = set(loaded["en"].keys())
        self.assertEqual(en_keys, set(loaded["de"].keys()))
        self.assertEqual(en_keys, set(loaded["pl"].keys()))

        # Ensure no standard Unicode emojis in leveling locale values
        forbidden_emojis = ("🏆", "✨", "🏅", "🚨", "✅", "❌", "⚠️")
        for lang, kv in loaded.items():
            for key, val in kv.items():
                if isinstance(val, str):
                    for em in forbidden_emojis:
                        self.assertNotIn(em, val, f"Unicode emoji {em} found in {lang}: leveling.{key}")

    def test_command_locales_parity(self):
        de = json.loads((PEBBLES_ROOT / "locales" / "commands" / "de.json").read_text(encoding="utf-8"))
        pl = json.loads((PEBBLES_ROOT / "locales" / "commands" / "pl.json").read_text(encoding="utf-8"))
        self.assertEqual(set(de.keys()), set(pl.keys()))
        for cmd in (
            "rank",
            "leaderboard",
            "leveling",
            "leveling toggle",
            "leveling reward-add",
            "leveling reward-remove",
            "leveling rewards",
            "leveling set-xp",
            "leveling reset",
            "leveling settings",
        ):
            self.assertIn(cmd, de)
            self.assertIn(cmd, pl)

    def test_ast_syntax_and_no_embeds(self):
        src = (PEBBLES_ROOT / "leveling.py").read_text(encoding="utf-8")
        tree = ast.parse(src, filename="leveling.py")
        self.assertIsNotNone(tree)
        self.assertNotIn("discord.Embed", src)
        self.assertNotIn("Embed(", src)

        # Also check all new helper modules for valid syntax and zero embeds
        for mod_name in ("leveling_curves.py", "leveling_antispam.py", "leveling_import.py"):
            mod_src = (PEBBLES_ROOT / mod_name).read_text(encoding="utf-8")
            self.assertIsNotNone(ast.parse(mod_src, filename=mod_name))
            self.assertNotIn("discord.Embed", mod_src)


class TestLevelingCustomizations(unittest.IsolatedAsyncioTestCase):
    def test_all_eight_xp_curves_and_max_level_cap(self):
        from leveling_curves import (
            CURVE_TYPES,
            build_curve_preview_html,
            format_curve_formula,
            level_from_xp,
            total_xp_for_level,
            xp_for_level,
        )

        for ctype in CURVE_TYPES:
            cfg = {"type": ctype, "base": 100, "step": 50, "max_level": 0}
            xp0 = xp_for_level(0, cfg)
            xp5 = xp_for_level(5, cfg)
            self.assertGreater(xp0, 0, f"Curve {ctype} returned non-positive XP at level 0")
            self.assertGreater(xp5, 0, f"Curve {ctype} returned non-positive XP at level 5")
            tot10 = total_xp_for_level(10, cfg)
            lvl, cur, needed = level_from_xp(tot10, cfg)
            self.assertEqual(lvl, 10)
            self.assertEqual(cur, 0)
            self.assertGreater(needed, 0)
            self.assertTrue(len(format_curve_formula(cfg)) > 0)

        # Flat curve stays constant
        flat_cfg = {"type": "flat", "base": 250}
        self.assertEqual(xp_for_level(0, flat_cfg), 250)
        self.assertEqual(xp_for_level(20, flat_cfg), 250)

        # Max level cap clamps level_from_xp
        capped_cfg = {"type": "linear", "base": 100, "step": 10, "max_level": 5}
        lvl, cur, needed = level_from_xp(999_999, capped_cfg)
        self.assertEqual(lvl, 5)
        self.assertEqual(cur, needed)

        # HTML preview includes inline SVG charts
        html_out = build_curve_preview_html({"type": "exponential", "base": 100, "factor": 1.2})
        self.assertIn("<svg", html_out)
        self.assertIn("curve-card", html_out)

    def test_antispam_duplicate_char_low_effort_and_burst(self):
        from leveling_antispam import AntiSpamTracker

        tracker = AntiSpamTracker()
        cfg = {
            "enabled": True,
            "duplicate_enabled": True,
            "duplicate_window_seconds": 120,
            "duplicate_similarity": 0.9,
            "duplicate_action": "zero_xp",
            "char_spam_enabled": True,
            "max_repeated_chars": 5,
            "char_spam_action": "reduce_xp",
            "char_spam_penalty_value": 50,
            "low_effort_enabled": True,
            "min_word_count": 2,
            "low_effort_action": "subtract_xp",
            "low_effort_penalty_value": 10,
            "burst_enabled": True,
            "burst_threshold": 2,
            "burst_extra_cooldown": 45,
        }

        # First normal message passes
        r1 = tracker.evaluate(1, 10, "hello everyone how are you", 20, cfg, now=100.0)
        self.assertEqual(r1.xp_delta, 20)
        self.assertEqual(r1.triggered_rules, [])

        # Duplicate message gets zeroed
        r2 = tracker.evaluate(1, 10, "hello everyone how are you", 20, cfg, now=110.0)
        self.assertEqual(r2.xp_delta, 0)
        self.assertIn("duplicate", r2.triggered_rules)

        # Repeated character spam gets reduced by 50%
        r3 = tracker.evaluate(1, 10, "woaaaaaaah cool stuff", 20, cfg, now=120.0)
        self.assertEqual(r3.xp_delta, 10)
        self.assertIn("char_spam", r3.triggered_rules)

        # Low-effort single word subtracts XP
        r4 = tracker.evaluate(1, 10, "nice", 20, cfg, now=130.0)
        self.assertEqual(r4.xp_delta, -10)
        self.assertIn("low_effort", r4.triggered_rules)

        # Burst during cooldown triggers extra cooldown on threshold
        self.assertEqual(tracker.record_cooldown_burst(1, 10, cfg), 0)
        self.assertEqual(tracker.record_cooldown_burst(1, 10, cfg), 45)

    async def test_importers_json_csv_screenshot_and_apply(self):
        from leveling_import import (
            apply_import_records,
            extract_json_rows_from_ai_text,
            match_screenshot_rows_to_members,
            parse_export_bytes,
        )

        # Arcane-style JSON
        arcane_json = json.dumps({"levels": [{"id": "111", "xp": 500, "level": 3}]}).encode()
        recs = parse_export_bytes(arcane_json, "arcane_export.json")
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0].user_id, 111)
        self.assertEqual(recs[0].xp, 500)

        # CSV export
        csv_bytes = b"user_id,level,xp\n222,5,1200\n333,2,300\n"
        csv_recs = parse_export_bytes(csv_bytes, "levels.csv")
        self.assertEqual(len(csv_recs), 2)
        self.assertEqual(csv_recs[0].user_id, 222)
        self.assertEqual(csv_recs[0].level, 5)

        # Screenshot AI output parsing + guild member matching
        ai_text = '[{"username": "Alice", "level": 10, "xp": "12.5k"}, {"username": "GhostUser", "level": 4, "xp": 900}]'
        rows = extract_json_rows_from_ai_text(ai_text)
        self.assertEqual(rows[0]["xp"], 12500)
        alice = types.SimpleNamespace(id=555, name="alice", global_name="Alice", display_name="Alice", bot=False)
        matched = match_screenshot_rows_to_members(rows, [alice])
        self.assertEqual(len(matched.matched), 1)
        self.assertEqual(matched.matched[0].user_id, 555)
        self.assertEqual(len(matched.unmatched), 1)

        # Apply records to offline store with level conversion on flat curve
        mem_db = InMemoryDB()
        store = LevelingStore(db_manager=mem_db)
        summary = await apply_import_records(
            store,
            99,
            csv_recs,
            strategy="overwrite",
            value_mode="level",
            curve_config={"type": "flat", "base": 100},
        )
        self.assertEqual(summary["imported"], 2)
        u222 = await store.get_user_stats(99, 222)
        self.assertEqual(u222["xp"], 500)  # 5 levels * 100 flat XP

    async def test_periodic_leaderboards_auto_delete_old_periods_and_decay(self):
        import datetime

        mem_db = InMemoryDB()
        store = LevelingStore(db_manager=mem_db)

        week1 = datetime.datetime(2026, 1, 5, 12, 0, tzinfo=datetime.timezone.utc)
        week2 = datetime.datetime(2026, 1, 19, 12, 0, tzinfo=datetime.timezone.utc)

        await store.add_xp(10, 1, 500, track_weekly=True, track_monthly=True, now=week1)
        # Verify week 1 leaderboard has user 1
        wk1_entries, wk1_total = await store.get_leaderboard(10, period="weekly", now=week1)
        self.assertEqual(wk1_total, 1)
        self.assertEqual(wk1_entries[0]["xp"], 500)

        # In week 2, adding XP replaces old week bucket (auto-deleting week 1 data!)
        await store.add_xp(10, 2, 200, track_weekly=True, track_monthly=True, now=week2)
        wk1_after, _ = await store.get_leaderboard(10, period="weekly", now=week1)
        self.assertEqual(wk1_after, [])
        wk2_entries, wk2_total = await store.get_leaderboard(10, period="weekly", now=week2)
        self.assertEqual(wk2_total, 1)
        self.assertEqual(wk2_entries[0]["user_id"], 2)

        # Decay: user 1 has been inactive since Jan 5; on Jan 25 (20 days later), 10% decay applies
        jan25 = datetime.datetime(2026, 1, 25, 12, 0, tzinfo=datetime.timezone.utc)
        decayed = await store.apply_inactivity_decay(
            10, inactive_days=14, mode="percent", amount=10.0, min_xp=100, now=jan25
        )
        self.assertEqual(decayed, 1)
        u1 = await store.get_user_stats(10, 1)
        self.assertEqual(u1["xp"], 450)

    async def test_voice_xp_tick_and_topgg_voter_boost(self):
        mem_db = InMemoryDB()
        store = LevelingStore(db_manager=mem_db)
        bot = MagicMock()
        bot.user = types.SimpleNamespace(id=9999)
        bot.server_settings = MagicMock()
        bot.server_settings.get_settings = AsyncMock(
            return_value={
                "language": "en",
                "leveling": {
                    "enabled": True,
                    "voice_enabled": True,
                    "voice_xp_per_minute": 20,
                    "voice_min_members": 2,
                    "voice_ignore_muted": True,
                    "voice_ignore_deafened": True,
                    "voter_boost_enabled": True,
                    "voter_boost_percent": 10,
                },
            }
        )
        cog = LevelingCog(bot, store=store)

        # Mark user 1001 as an active Top.gg voter
        leveling.mark_topgg_voter_active(1001)
        leveling._VOTER_CACHE[1002] = (False, 10**12)

        m1 = types.SimpleNamespace(
            id=1001,
            bot=False,
            roles=[],
            mention="<@1001>",
            voice=types.SimpleNamespace(self_mute=False, mute=False, self_deaf=False, deaf=False),
        )
        m2 = types.SimpleNamespace(
            id=1002,
            bot=False,
            roles=[],
            mention="<@1002>",
            voice=types.SimpleNamespace(self_mute=True, mute=False, self_deaf=False, deaf=False),
        )
        vc = types.SimpleNamespace(id=500, category_id=None, members=[m1, m2])
        guild = types.SimpleNamespace(id=77, name="TestGuild", afk_channel=None, voice_channels=[vc])

        awarded = await cog.process_voice_tick_for_guild(guild)
        self.assertEqual(awarded, 1)  # m2 is muted so ignored; m1 gets 20 * 1.10 = 22 XP
        u1 = await store.get_user_stats(77, 1001)
        self.assertEqual(u1["xp"], 22)
        u2 = await store.get_user_stats(77, 1002)
        self.assertEqual(u2["xp"], 0)

    async def test_cross_image_linked_batch_rescan_and_multi_batch_anchor(self):
        from leveling_import import (
            parse_leaderboard_screenshots_batch,
        )

        # Simulate:
        # - img_scrolled (uploaded FIRST, no headers, Rank #20) initially mistakes Messages=289 for Level
        # - img_header (uploaded SECOND, has headers, Rank #1 = Level 41)
        # Pass 2 should detect the contradiction, re-scan img_scrolled with the Rank #1 ceiling, and fix Level 289 -> 11.
        # Then Batch 2 (another scrolled image) should inherit anchor_state on Pass 1!
        prompts_seen = []

        class _FakeSession:
            async def send(self, *, prompt="", image=None, **kwargs):
                prompts_seen.append((image, prompt))
                if image == "https://cdn.example/header.png":
                    payload = {
                        "has_headers": True,
                        "layout": "Rank | User | Level | Messages",
                        "rows": [
                            {"rank": 1, "username": "TopPlayer", "level": 41, "xp": None},
                            {"rank": 2, "username": "RunnerUp", "level": 35, "xp": None},
                        ],
                        "reason": None,
                    }
                elif image == "https://cdn.example/scrolled.png":
                    if "CROSS-IMAGE CORRECTION" in prompt:
                        payload = {
                            "has_headers": False,
                            "layout": "Rank | User | Level | Messages",
                            "rows": [
                                {"rank": 20, "username": "MidPlayer", "level": 11, "xp": None},
                            ],
                            "reason": None,
                        }
                    else:
                        # Mistakenly read Messages (289) as level on Pass 1
                        payload = {
                            "has_headers": False,
                            "layout": None,
                            "rows": [
                                {"rank": 20, "username": "MidPlayer", "level": 289, "xp": None},
                            ],
                            "reason": None,
                        }
                elif image == "https://cdn.example/batch2.png":
                    # Should receive prior anchor context on Pass 1
                    assert "Level 41" in prompt
                    payload = {
                        "has_headers": False,
                        "layout": None,
                        "rows": [
                            {"rank": 30, "username": "LowPlayer", "level": 7, "xp": None},
                        ],
                        "reason": None,
                    }
                else:
                    payload = {"has_headers": False, "layout": None, "rows": [], "reason": None}
                return types.SimpleNamespace(text=json.dumps(payload))

        members = [
            types.SimpleNamespace(id=1, name="topplayer", global_name="TopPlayer", display_name="TopPlayer", bot=False),
            types.SimpleNamespace(id=2, name="runnerup", global_name="RunnerUp", display_name="RunnerUp", bot=False),
            types.SimpleNamespace(id=3, name="midplayer", global_name="MidPlayer", display_name="MidPlayer", bot=False),
            types.SimpleNamespace(id=4, name="lowplayer", global_name="LowPlayer", display_name="LowPlayer", bot=False),
        ]

        stages = []

        async def _progress(done, total, stage="scanning"):
            stages.append(stage)

        anchor_state = {}
        res1, proc1, fail1, reasons1, err1 = await parse_leaderboard_screenshots_batch(
            [
                ("https://cdn.example/scrolled.png", "image/png"),
                ("https://cdn.example/header.png", "image/png"),
            ],
            members,
            bot_hint="arcane",
            progress_callback=_progress,
            ai_chat_factory=lambda **kw: _FakeSession(),
            anchor_state=anchor_state,
        )

        self.assertEqual(proc1, 2)
        self.assertEqual(fail1, 0)
        self.assertIsNone(err1)
        self.assertIn("verifying", stages)
        self.assertEqual(anchor_state.get("max_level"), 41)
        self.assertEqual(anchor_state.get("min_rank"), 1)
        by_uid = {r.user_id: r for r in res1.matched}
        self.assertEqual(by_uid[1].level, 41)
        self.assertEqual(by_uid[2].level, 35)
        self.assertEqual(by_uid[3].level, 11)  # Re-scanned and corrected from 289 -> 11!

        # Batch 2 inherits anchor_state automatically
        res2, proc2, fail2, _, _ = await parse_leaderboard_screenshots_batch(
            [("https://cdn.example/batch2.png", "image/png")],
            members,
            bot_hint="arcane",
            ai_chat_factory=lambda **kw: _FakeSession(),
            anchor_state=anchor_state,
        )
        self.assertEqual(proc2, 1)
        self.assertEqual(fail2, 0)
        self.assertEqual(res2.matched[0].user_id, 4)
        self.assertEqual(res2.matched[0].level, 7)

    async def test_custom_formula_bot_defaults_and_bulk_xp_edit(self):
        from leveling_curves import (
            evaluate_custom_formula,
            get_bot_default_curve,
            get_bot_default_formula_text,
            validate_custom_formula,
            xp_for_level,
        )

        # Arcane default formula: 100 * level + 75
        arcane_curve = get_bot_default_curve("arcane")
        self.assertIsNotNone(arcane_curve)
        self.assertEqual(get_bot_default_formula_text("arcane"), "100 * level + 75")
        self.assertEqual(xp_for_level(0, arcane_curve), 75)
        self.assertEqual(xp_for_level(10, arcane_curve), 1075)

        # Custom formula with ^, @level, implicit multiplication, and math funcs
        ok, cleaned = validate_custom_formula("5 * @level^2 + 50 * level + 75")
        self.assertTrue(ok)
        self.assertEqual(evaluate_custom_formula(cleaned, 0), 75)
        self.assertEqual(evaluate_custom_formula(cleaned, 10), 1075)
        self.assertEqual(evaluate_custom_formula("2x + 100", 5), 110)

        # Unsafe expressions are rejected
        for bad in ("", "__import__('os').system('ls')", "open('/etc/passwd')", "unknown_var + 10"):
            is_ok, _ = validate_custom_formula(bad)
            self.assertFalse(is_ok, f"Unsafe formula should be rejected: {bad}")

        # Server-wide bulk_modify_xp (multiplier + offset + clamping at 0)
        mem_db = InMemoryDB()
        store = LevelingStore(db_manager=mem_db)
        await store.set_xp(50, 1, 1000)
        await store.set_xp(50, 2, 400)
        await store.set_xp(50, 3, 100)

        affected = await store.bulk_modify_xp(50, multiplier=0.5, offset=-100)
        self.assertEqual(affected, 3)
        self.assertEqual((await store.get_user_stats(50, 1))["xp"], 400)
        self.assertEqual((await store.get_user_stats(50, 2))["xp"], 100)
        self.assertEqual((await store.get_user_stats(50, 3))["xp"], 0)

    def test_all_referenced_locale_keys_exist_in_all_languages(self):
        import re

        src = (PEBBLES_ROOT / "leveling.py").read_text(encoding="utf-8")
        # Extract get_string("leveling....") literal keys
        keys = set(re.findall(r'get_string\(\s*["\'](leveling\.[a-zA-Z0-9_.]+)["\']', src))
        for lang in ("en", "de", "pl"):
            data = json.loads((PEBBLES_ROOT / "locales" / f"{lang}.json").read_text(encoding="utf-8"))
            for key in keys:
                cur = data
                for part in key.split("."):
                    self.assertIn(part, cur, f"Missing locale key '{key}' in {lang}.json")
                    cur = cur[part]

    def test_level_up_card_customization_and_no_checkmark(self):
        # Default locale level_up.message must NOT contain the success checkmark emote
        for lang in ("en", "de", "pl"):
            data = json.loads((PEBBLES_ROOT / "locales" / f"{lang}.json").read_text(encoding="utf-8"))
            self.assertNotIn(leveling.EMOJI_SUCCESS, data["leveling"]["level_up"]["message"])

        # validate_image_url accepts empty or http(s) URLs and rejects invalid ones
        self.assertEqual(leveling.validate_image_url(""), "")
        self.assertEqual(leveling.validate_image_url("  https://cdn.example.com/a.gif  "), "https://cdn.example.com/a.gif")
        for bad in ("ftp://example.com/a.png", "javascript:alert(1)", "https://example.com/has space.png"):
            with self.assertRaises(ValueError):
                leveling.validate_image_url(bad)

        # normalize_leveling_config handles all new level-up card fields
        cfg = leveling.normalize_leveling_config(
            {
                "level_up_title": "  Rank Up {username}!  ",
                "level_up_message": "GG {user} in {server}!\n{rewards}",
                "level_up_footer": "Total: {total_xp} XP",
                "level_up_show_avatar": False,
                "level_up_show_progress": True,
                "level_up_image_url": "https://cdn.example.com/banner.gif",
                "level_up_ping_user": False,
            }
        )
        self.assertEqual(cfg["level_up_title"], "Rank Up {username}!")
        self.assertEqual(cfg["level_up_footer"], "Total: {total_xp} XP")
        self.assertFalse(cfg["level_up_show_avatar"])
        self.assertTrue(cfg["level_up_show_progress"])
        self.assertEqual(cfg["level_up_image_url"], "https://cdn.example.com/banner.gif")
        self.assertFalse(cfg["level_up_ping_user"])

        # Empty {rewards} on its own line is cleanly omitted
        rendered_no_rewards = leveling.render_level_up_message(
            "GG {user} in {server}!\n{rewards}\nKeep going!",
            user="<@42>",
            username="Alex",
            level=5,
            xp=20,
            total_xp=1500,
            rewards="",
            server="Nite Guild",
        )
        self.assertEqual(rendered_no_rewards, "GG <@42> in Nite Guild!\nKeep going!")

        # Build customized card and inspect its V2 components
        member = types.SimpleNamespace(
            id=42,
            mention="<@42>",
            display_name="Alex",
            name="alex",
            display_avatar=types.SimpleNamespace(url="https://cdn.example.com/avatar.png"),
        )
        guild = types.SimpleNamespace(id=1, name="Nite Guild")

        # 1) Default card: NO checkmark, has avatar Section, no MediaGallery
        default_cfg = leveling.normalize_leveling_config({})
        default_view = leveling.build_level_up_card(
            member=member,
            guild=guild,
            new_level=3,
            config=default_cfg,
            lang="en",
            xp_gained=20,
            total_xp=500,
        )
        container = default_view.children[0]
        header_text = container.children[0].content
        self.assertNotIn(leveling.EMOJI_SUCCESS, header_text)
        self.assertIn(leveling.EMOJI_LEVELS, header_text)
        self.assertTrue(any(isinstance(c, leveling.ui.Section) for c in container.children))
        self.assertFalse(any(isinstance(c, leveling.ui.MediaGallery) for c in container.children))

        # 2) Custom card: custom title, message, progress bar, banner image, custom footer, avatar hidden
        custom_view = leveling.build_level_up_card(
            member=member,
            guild=guild,
            new_level=5,
            config=cfg,
            lang="en",
            xp_gained=25,
            total_xp=1500,
            rewards_text="Unlocked role(s): <@&99>",
        )
        c2 = custom_view.children[0]
        self.assertEqual(c2.children[0].content, "## Rank Up Alex!")
        self.assertNotIn(leveling.EMOJI_SUCCESS, c2.children[0].content)
        self.assertFalse(any(isinstance(c, leveling.ui.Section) for c in c2.children))
        self.assertTrue(any(isinstance(c, leveling.ui.MediaGallery) for c in c2.children))
        all_texts = [getattr(c, "content", "") for c in c2.children]
        joined = "\n".join(all_texts)
        self.assertIn("GG <@42> in Nite Guild!", joined)
        self.assertIn("Unlocked role(s): <@&99>", joined)
        self.assertIn("-# Total: 1,500 XP", joined)
        self.assertTrue("%`" in joined or "leveling.level_up.progress_line" in joined)

    async def test_level_up_ping_user_allowed_mentions(self):
        mem_db = InMemoryDB()
        cog = leveling.LevelingCog(bot=MagicMock(), store=leveling.LevelingStore(db_manager=mem_db))
        channel = MagicMock()
        channel.send = AsyncMock()
        member = types.SimpleNamespace(
            id=7,
            mention="<@7>",
            display_name="Kai",
            name="kai",
            display_avatar=types.SimpleNamespace(url="https://cdn.example.com/kai.png"),
        )
        guild = types.SimpleNamespace(id=10, name="Test Server")

        # Ping ON (default): allows user mentions, NEVER pings roles (e.g. in {rewards}) or @everyone
        cfg_ping = leveling.normalize_leveling_config({"announce_mode": "current", "level_up_ping_user": True})
        await cog._send_level_up_announcement(
            guild=guild,
            member=member,
            channel=channel,
            new_level=2,
            config=cfg_ping,
            lang="en",
            xp_gained=20,
            total_xp=200,
            rewards_text="Unlocked role(s): <@&999>",
        )
        self.assertEqual(channel.send.await_count, 1)
        am_on = channel.send.await_args.kwargs["allowed_mentions"]
        self.assertTrue(am_on.users)
        self.assertFalse(am_on.roles)
        self.assertFalse(am_on.everyone)

        # Ping OFF: AllowedMentions.none()
        channel.send.reset_mock()
        cfg_silent = leveling.normalize_leveling_config({"announce_mode": "current", "level_up_ping_user": False})
        await cog._send_level_up_announcement(
            guild=guild,
            member=member,
            channel=channel,
            new_level=3,
            config=cfg_silent,
            lang="en",
            xp_gained=20,
            total_xp=400,
        )
        self.assertEqual(channel.send.await_count, 1)
        am_off = channel.send.await_args.kwargs["allowed_mentions"]
        self.assertFalse(am_off.users)
        self.assertFalse(am_off.roles)
        self.assertFalse(am_off.everyone)

    def test_separate_reward_card_and_new_placeholders(self):
        cfg = leveling.normalize_leveling_config(
            {
                "level_up_title": "Level {level}",
                "level_up_message": "Boring: {user} ({username}) went {previous_level}->{level} ({previous_xp}->{total_xp} XP) in {channel}. {xp_to_next} XP to {next_level}. {new_reward}",
                "level_up_footer": "Next: {next_reward}",
                "reward_level_up_title": "OMG NEW ROLE!",
                "reward_level_up_message": "OMG {mention} ({name}) EARNED {new_reward} at Level {level} (was {previous_level}, {previous_xp} XP)!",
                "reward_level_up_footer": "Reward Footer • {xp_to_next} XP to {next_level}",
                "reward_level_up_image_url": "https://cdn.example.com/reward.gif",
                "role_rewards": {"5": 555, "10": 1010},
            }
        )
        member = types.SimpleNamespace(
            id=11,
            mention="<@11>",
            display_name="Diego",
            name="diego",
            display_avatar=types.SimpleNamespace(url="https://cdn.example.com/diego.png"),
        )
        guild = types.SimpleNamespace(id=2, name="Village")
        ch = types.SimpleNamespace(id=77, mention="<#77>")

        # 1) Normal level-up (no role reward): uses regular card, {new_reward} NOT replaced
        normal_view = leveling.build_level_up_card(
            member=member,
            guild=guild,
            new_level=4,
            previous_level=3,
            previous_xp=980,
            xp_gained=20,
            total_xp=1000,
            config=cfg,
            lang="en",
            channel=ch,
        )
        c_norm = normal_view.children[0]
        self.assertEqual(c_norm.children[0].content, "## Level 4")
        # Extract text inside Section or TextDisplay
        norm_texts = []
        for item in c_norm.children:
            if hasattr(item, "content"):
                norm_texts.append(item.content)
            for sub in getattr(item, "children", []):
                if hasattr(sub, "content"):
                    norm_texts.append(sub.content)
        norm_joined = "\n".join(norm_texts)
        self.assertIn("Boring: <@11> (Diego) went 3->4 (980->1,000 XP) in <#77>.", norm_joined)
        self.assertIn("to 5.", norm_joined)
        self.assertIn("{new_reward}", norm_joined)  # exclusive to separate reward card
        self.assertFalse(any(isinstance(c, leveling.ui.MediaGallery) for c in c_norm.children))

        # 2) Role reward level-up: uses separate reward card & replaces {new_reward}
        reward_view = leveling.build_level_up_card(
            member=member,
            guild=guild,
            new_level=5,
            previous_level=4,
            previous_xp=1480,
            xp_gained=20,
            total_xp=1500,
            config=cfg,
            lang="en",
            rewards_text="Unlocked role(s): <@&555>",
            new_reward_text="<@&555>",
            channel=ch,
        )
        c_rew = reward_view.children[0]
        self.assertEqual(c_rew.children[0].content, "## OMG NEW ROLE!")
        rew_texts = []
        for item in c_rew.children:
            if hasattr(item, "content"):
                rew_texts.append(item.content)
            for sub in getattr(item, "children", []):
                if hasattr(sub, "content"):
                    rew_texts.append(sub.content)
        rew_joined = "\n".join(rew_texts)
        self.assertIn("OMG <@11> (Diego) EARNED <@&555> at Level 5 (was 4, 1,480 XP)!", rew_joined)
        self.assertIn("-# Reward Footer •", rew_joined)
        self.assertTrue(any(isinstance(c, leveling.ui.MediaGallery) for c in c_rew.children))

        # 3) Empty {next_reward} line is cleanly dropped
        rendered_no_next = leveling.render_level_up_message(
            "Level {level}!\n{next_reward}\nKeep chatting!",
            user="<@11>",
            level=10,
            xp=20,
            total_xp=5000,
            next_reward="",
        )
        self.assertEqual(rendered_no_next, "Level 10!\nKeep chatting!")


if __name__ == "__main__":
    unittest.main()
