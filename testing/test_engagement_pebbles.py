"""Offline unit tests for Starboard (starboard.py) and Giveaways (giveaways.py)."""

from __future__ import annotations

import ast
import json
import random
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

# Ensure discord stub exists only when discord.py is not installed
if "discord" not in sys.modules:
    try:
        import discord  # noqa: F401
    except ImportError:
        discord_mod = types.ModuleType("discord")

        class _Permissions:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

        class _Color:
            def __init__(self, value=0):
                self.value = value

            @staticmethod
            def blurple():
                return 0x5865F2

            @staticmethod
            def green():
                return 0x57F287

            @staticmethod
            def red():
                return 0xED4245

        class _ButtonStyle:
            primary = 1
            secondary = 2
            success = 3
            danger = 4
            link = 5

        class _InteractionType:
            component = 3

        class _HTTPException(Exception):
            pass

        class _Forbidden(_HTTPException):
            pass

        class _NotFound(_HTTPException):
            pass

        discord_mod.Member = MagicMock
        discord_mod.Role = MagicMock
        discord_mod.TextChannel = MagicMock
        discord_mod.Guild = MagicMock
        discord_mod.Message = MagicMock
        discord_mod.Interaction = MagicMock
        discord_mod.RawReactionActionEvent = MagicMock
        discord_mod.Permissions = _Permissions
        discord_mod.Color = _Color
        discord_mod.ButtonStyle = _ButtonStyle
        discord_mod.InteractionType = _InteractionType
        discord_mod.HTTPException = _HTTPException
        discord_mod.Forbidden = _Forbidden
        discord_mod.NotFound = _NotFound
        discord_mod.abc = types.SimpleNamespace(User=object)

        ui_mod = types.ModuleType("discord.ui")

        class _LayoutView:
            def __init__(self, *args, **kwargs):
                self._items = []

            @property
            def children(self):
                return list(self._items)

            def clear_items(self):
                self._items.clear()

            def add_item(self, item):
                self._items.append(item)

        class _Modal:
            def __init__(self, *args, **kwargs):
                self._items = []

            def add_item(self, item):
                self._items.append(item)

        class _StubComponent:
            def __init__(self, *args, **kwargs):
                self.args = args
                self.kwargs = kwargs
                self.children = list(args)
                self.values = []
                self.default_values = list(kwargs.get("default_values") or [])
                self.options = list(kwargs.get("options") or [])
                self.label = kwargs.get("label")
                self.custom_id = kwargs.get("custom_id")
                self.style = kwargs.get("style")
                self.disabled = kwargs.get("disabled", False)
                self.url = kwargs.get("url")
                self.callback = None

            def add_option(self, **kwargs):
                self.options.append(kwargs)

        class _SelectOption:
            def __init__(self, label="", value="", description=None, default=False, **kwargs):
                self.label = label
                self.value = value
                self.description = description
                self.default = default

        class _AllowedMentions:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

            @staticmethod
            def none():
                return _AllowedMentions(users=False, roles=False, everyone=False)

        discord_mod.Colour = _Color
        discord_mod.Colour.gold = staticmethod(lambda: 0xF1C40F)
        discord_mod.Colour.orange = staticmethod(lambda: 0xE67E22)
        discord_mod.Color.orange = staticmethod(lambda: 0xE67E22)
        discord_mod.ButtonStyle.link = 5
        discord_mod.SelectOption = _SelectOption
        discord_mod.AllowedMentions = _AllowedMentions
        discord_mod.TextStyle = types.SimpleNamespace(short=1, paragraph=2)
        discord_mod.Object = lambda id: types.SimpleNamespace(id=id)
        discord_mod.ChannelType = types.SimpleNamespace(text=0, news=5, forum=15)
        discord_mod.SeparatorSpacing = types.SimpleNamespace(small=1, large=2)

        ui_mod.LayoutView = _LayoutView
        ui_mod.Modal = _Modal
        ui_mod.Button = _StubComponent
        ui_mod.TextInput = _StubComponent
        ui_mod.TextDisplay = _StubComponent
        ui_mod.Separator = _StubComponent
        ui_mod.Section = _StubComponent
        ui_mod.Thumbnail = _StubComponent
        ui_mod.Container = _StubComponent
        ui_mod.ActionRow = _StubComponent
        ui_mod.ChannelSelect = _StubComponent
        ui_mod.RoleSelect = _StubComponent
        ui_mod.Select = _StubComponent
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

        app_commands_mod.Group = _Group
        app_commands_mod.Range = _Range
        app_commands_mod.describe = lambda **kwargs: (lambda fn: fn)
        app_commands_mod.command = lambda **kwargs: (lambda fn: fn)
        app_commands_mod.guild_only = lambda: (lambda fn: fn)
        app_commands_mod.default_permissions = lambda **kwargs: (lambda fn: fn)
        app_commands_mod.choices = lambda **kwargs: (lambda fn: fn)
        app_commands_mod.autocomplete = lambda **kwargs: (lambda fn: fn)
        app_commands_mod.Choice = MagicMock

        ext_mod = types.ModuleType("discord.ext")
        commands_mod = types.ModuleType("discord.ext.commands")

        class _Cog:
            @staticmethod
            def listener(*args, **kwargs):
                return lambda fn: fn

        commands_mod.Cog = _Cog
        commands_mod.Bot = MagicMock

        tasks_mod = types.ModuleType("discord.ext.tasks")

        class _Loop:
            def __init__(self, fn):
                self._fn = fn
                self._running = False

            def is_running(self):
                return self._running

            def start(self):
                self._running = True

            def cancel(self):
                self._running = False

            def before_loop(self, fn):
                return fn

        tasks_mod.loop = lambda **kwargs: (lambda fn: _Loop(fn))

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

# Ensure discord.ext.tasks is available even if another test file stubbed discord without tasks
if "discord.ext.tasks" not in sys.modules:
    tasks_mod = types.ModuleType("discord.ext.tasks")

    class _Loop:
        def __init__(self, fn):
            self._fn = fn
            self._running = False

        def is_running(self):
            return self._running

        def start(self):
            self._running = True

        def cancel(self):
            self._running = False

        def before_loop(self, fn):
            return fn

    tasks_mod.loop = lambda **kwargs: (lambda fn: _Loop(fn))
    sys.modules["discord.ext.tasks"] = tasks_mod
    if "discord.ext" in sys.modules:
        sys.modules["discord.ext"].tasks = tasks_mod

# Ensure ButtonStyle.link and InteractionType exist on any pre-existing discord stub
if not hasattr(sys.modules["discord"].ButtonStyle, "link"):
    sys.modules["discord"].ButtonStyle.link = 5
if not hasattr(sys.modules["discord"], "InteractionType"):
    sys.modules["discord"].InteractionType = types.SimpleNamespace(component=3)
if not hasattr(sys.modules["discord"], "NotFound"):
    sys.modules["discord"].NotFound = type("NotFound", (Exception,), {})
if not hasattr(sys.modules["discord"], "TextChannel"):
    sys.modules["discord"].TextChannel = MagicMock
if not hasattr(sys.modules["discord"], "RawReactionActionEvent"):
    sys.modules["discord"].RawReactionActionEvent = MagicMock


class _InMemoryDB:
    """Minimal async in-memory DB stub matching core.db_manager.db interface."""

    def __init__(self):
        self.enabled = False
        self.pool = None
        self._data: Dict[str, Any] = {}

    async def get_global_data(self, key: str):
        return self._data.get(key)

    async def save_global_data(self, key: str, value: Any):
        self._data[key] = value


# Stub core.db_manager, locales, and ui_templates only if not already loaded
if "core.db_manager" not in sys.modules:
    if "core" not in sys.modules:
        core_pkg = types.ModuleType("core")
        core_pkg.__path__ = [str(NITEBOT_ROOT / "core")]
        sys.modules["core"] = core_pkg
    db_mod = types.ModuleType("core.db_manager")
    db_mod.db = _InMemoryDB()
    sys.modules["core.db_manager"] = db_mod

if "locales" not in sys.modules:
    locales_mod = types.ModuleType("locales")
    locales_mod.get_string = lambda key, lang="en", **kwargs: f"{key}:{kwargs}" if kwargs else key
    locales_mod.resolve_locale = AsyncMock(return_value="en")
    sys.modules["locales"] = locales_mod

if "ui_templates" not in sys.modules:
    ui_tpl_mod = types.ModuleType("ui_templates")
    ui_tpl_mod.template = types.SimpleNamespace(
        success=lambda title, message, **kw: ("success", title, message),
        error=lambda title, message, **kw: ("error", title, message),
        warning=lambda title, message, **kw: ("warning", title, message),
        message=lambda title="", message="", **kw: ("message", title, message),
    )
    sys.modules["ui_templates"] = ui_tpl_mod

import giveaways  # noqa: E402
import starboard  # noqa: E402


class TestStarboardLogic(unittest.IsolatedAsyncioTestCase):
    def test_normalize_starboard_config_defaults_and_clamping(self):
        cfg = starboard.normalize_starboard_config(None)
        self.assertEqual(cfg, starboard.DEFAULT_STARBOARD_CONFIG)

        clamped = starboard.normalize_starboard_config(
            {
                "enabled": True,
                "channel_id": "123456",
                "emoji": "🌟",
                "threshold": 999,
                "self_star": True,
                "ignored_channel_ids": ["111", "111", "bad", 222],
            }
        )
        self.assertTrue(clamped["enabled"])
        self.assertEqual(clamped["channel_id"], 123456)
        self.assertEqual(clamped["emoji"], "🌟")
        self.assertEqual(clamped["threshold"], 50)
        self.assertTrue(clamped["self_star"])
        self.assertEqual(clamped["ignored_channel_ids"], [111, 222])

    def test_channel_eligibility_and_reaction_matching(self):
        cfg = starboard.normalize_starboard_config(
            {"enabled": True, "channel_id": 500, "ignored_channel_ids": [600]}
        )
        self.assertTrue(starboard.is_channel_eligible(cfg, 700))
        self.assertFalse(starboard.is_channel_eligible(cfg, 500))  # starboard channel itself
        self.assertFalse(starboard.is_channel_eligible(cfg, 600))  # ignored channel

        disabled = dict(cfg, enabled=False)
        self.assertFalse(starboard.is_channel_eligible(disabled, 700))

        self.assertTrue(starboard.reaction_matches_emoji("⭐", "⭐"))
        self.assertFalse(starboard.reaction_matches_emoji("🔥", "⭐"))
        custom = types.SimpleNamespace(id=987654321, name="goldstar")
        self.assertTrue(starboard.reaction_matches_emoji(custom, "<:goldstar:987654321>"))
        self.assertTrue(starboard.reaction_matches_emoji(custom, "987654321"))
        self.assertFalse(starboard.reaction_matches_emoji(custom, "<:other:111111>"))

    def test_count_valid_star_reactors_self_star_and_bots(self):
        reactors = [10, 20, 30, 20, 99]
        bots = {99}
        # Self-star disabled: author (10) and bot (99) excluded, duplicate (20) deduped -> {20, 30}
        self.assertEqual(
            starboard.count_valid_star_reactors(reactors, author_id=10, bot_ids=bots, self_star=False),
            2,
        )
        # Self-star enabled: author (10) included -> {10, 20, 30}
        self.assertEqual(
            starboard.count_valid_star_reactors(reactors, author_id=10, bot_ids=bots, self_star=True),
            3,
        )

    async def test_starboard_store_and_guild_summary(self):
        mem_db = _InMemoryDB()
        store = starboard.StarboardStore(mem_db)

        self.assertEqual(await store.get_guild_summary(1), {"total_entries": 0, "top_stars": 0})

        await store.upsert_entry(1, orig_msg_id=100, starboard_msg_id=200, channel_id=50, author_id=7, star_count=4)
        await store.upsert_entry(1, orig_msg_id=101, starboard_msg_id=201, channel_id=50, author_id=8, star_count=9)
        # Update existing entry (dedup)
        await store.upsert_entry(1, orig_msg_id=100, starboard_msg_id=200, channel_id=50, author_id=7, star_count=6)

        entry = await store.get_entry(1, 100)
        self.assertEqual(entry["star_count"], 6)

        top = await store.get_top_entries(1, limit=5)
        self.assertEqual([e["orig_msg_id"] for e in top], [101, 100])

        summary = await store.get_guild_summary(1)
        self.assertEqual(summary, {"total_entries": 2, "top_stars": 9})

        # Verify module-level helper delegates to starboard_store
        orig_store = starboard.starboard_store
        try:
            starboard.starboard_store = store
            helper_summary = await starboard.get_guild_starboard_summary(1)
            self.assertEqual(helper_summary, {"total_entries": 2, "top_stars": 9})
        finally:
            starboard.starboard_store = orig_store

    def test_starboard_settings_registry(self):
        try:
            from core.settings_registry import get_setting
        except ImportError:
            self.skipTest("core.settings_registry not available")

        starboard.register_starboard_settings()
        expected_keys = [
            "starboard.enabled",
            "starboard.channel_id",
            "starboard.emoji",
            "starboard.threshold",
            "starboard.self_star",
            "starboard.ignored_channel_ids",
        ]
        for key in expected_keys:
            spec = get_setting(key)
            self.assertIsNotNone(spec, f"Missing setting registration: {key}")
            self.assertEqual(spec.category, "starboard")


class TestGiveawaysLogic(unittest.IsolatedAsyncioTestCase):
    def test_parse_duration(self):
        self.assertEqual(giveaways.parse_duration("30s"), 30)
        self.assertEqual(giveaways.parse_duration("10m"), 600)
        self.assertEqual(giveaways.parse_duration("2h30m"), 9000)
        self.assertEqual(giveaways.parse_duration("1d"), 86400)
        self.assertIsNone(giveaways.parse_duration("5s"))
        self.assertIsNone(giveaways.parse_duration("99d"))
        self.assertIsNone(giveaways.parse_duration("invalid"))
        self.assertIsNone(giveaways.parse_duration(""))

    def test_entry_eligibility_role_and_level_gates(self):
        ok, reason = giveaways.check_entry_eligibility({10, 20}, user_level=5, required_role_id=10, min_level=3)
        self.assertTrue(ok)
        self.assertIsNone(reason)

        ok, reason = giveaways.check_entry_eligibility({20}, user_level=5, required_role_id=10, min_level=3)
        self.assertFalse(ok)
        self.assertEqual(reason, "role")

        ok, reason = giveaways.check_entry_eligibility({10}, user_level=2, required_role_id=10, min_level=3)
        self.assertFalse(ok)
        self.assertEqual(reason, "level")

    def test_draw_winners_and_reroll(self):
        rng = random.Random(42)
        entrants = [1, 2, 3, 4, 5]
        winners = giveaways.draw_winners(entrants, 2, rng=rng)
        self.assertEqual(len(winners), 2)
        self.assertEqual(len(set(winners)), 2)

        rerolled = giveaways.draw_winners(entrants, 2, exclude=set(winners), rng=rng)
        self.assertEqual(len(rerolled), 2)
        self.assertTrue(set(rerolled).isdisjoint(set(winners)))

        # Zero entrants
        self.assertEqual(giveaways.draw_winners([], 3, rng=rng), [])

    async def test_giveaway_store_and_list_active_helper(self):
        mem_db = _InMemoryDB()
        store = giveaways.GiveawayStore(mem_db)

        rec = await store.create_giveaway(
            guild_id=42,
            channel_id=100,
            host_id=999,
            prize="Nitro Classic",
            winner_count=2,
            ends_at=1_900_000_000,
            giveaway_id="gw1",
        )
        self.assertEqual(rec["id"], "gw1")

        updated, joined = await store.toggle_entrant("gw1", 101)
        self.assertTrue(joined)
        self.assertEqual(updated["entrants"], [101])

        updated, joined = await store.toggle_entrant("gw1", 102)
        self.assertTrue(joined)
        self.assertEqual(updated["entrants"], [101, 102])

        # Toggle off
        updated, joined = await store.toggle_entrant("gw1", 101)
        self.assertFalse(joined)
        self.assertEqual(updated["entrants"], [102])

        orig_store = giveaways.giveaway_store
        try:
            giveaways.giveaway_store = store
            active = await giveaways.list_active_giveaways(42)
            self.assertEqual(len(active), 1)
            self.assertEqual(
                active[0],
                {
                    "id": "gw1",
                    "prize": "Nitro Classic",
                    "channel_id": 100,
                    "ends_at": 1_900_000_000,
                    "winner_count": 2,
                    "entrant_count": 1,
                    "host_id": 999,
                },
            )
        finally:
            giveaways.giveaway_store = orig_store

        # Mark ended -> no longer active
        await store.mark_ended("gw1", [102])
        self.assertEqual(await store.list_active_for_guild(42), [])

    async def test_finalize_giveaway_zero_entrants_and_winners(self):
        mem_db = _InMemoryDB()
        store = giveaways.GiveawayStore(mem_db)

        channel = MagicMock()
        channel.fetch_message = AsyncMock(return_value=MagicMock(edit=AsyncMock()))
        channel.send = AsyncMock()
        guild = MagicMock()
        guild.id = 42
        guild.get_channel = MagicMock(return_value=channel)

        bot = MagicMock()
        bot.get_guild = MagicMock(return_value=guild)
        bot.server_settings = MagicMock()
        bot.server_settings.get_settings = AsyncMock(return_value={"language": "en"})

        cog = giveaways.GiveawaysCog(bot, store=store)

        await store.create_giveaway(
            guild_id=42,
            channel_id=100,
            host_id=999,
            prize="Empty Prize",
            winner_count=1,
            ends_at=1000,
            giveaway_id="gw_empty",
        )
        ended = await cog.finalize_giveaway("gw_empty")
        self.assertTrue(ended["ended"])
        self.assertEqual(ended["winners"], [])
        channel.send.assert_awaited()


class TestEngagementLocalesAndHygiene(unittest.TestCase):
    @staticmethod
    def _flatten_keys(obj: Dict[str, Any], prefix: str = "") -> set:
        keys = set()
        for k, v in obj.items():
            full = f"{prefix}.{k}" if prefix else k
            if isinstance(v, dict):
                keys.update(TestEngagementLocalesAndHygiene._flatten_keys(v, full))
            else:
                keys.add(full)
        return keys

    def test_en_de_pl_locale_parity(self):
        en = json.loads((PEBBLES_ROOT / "locales" / "en.json").read_text(encoding="utf-8"))
        de = json.loads((PEBBLES_ROOT / "locales" / "de.json").read_text(encoding="utf-8"))
        pl = json.loads((PEBBLES_ROOT / "locales" / "pl.json").read_text(encoding="utf-8"))
        it = json.loads((PEBBLES_ROOT / "locales" / "it.json").read_text(encoding="utf-8"))

        for section in ("starboard", "giveaways", "role_panels", "autorole"):
            en_keys = self._flatten_keys(en[section])
            de_keys = self._flatten_keys(de[section])
            pl_keys = self._flatten_keys(pl[section])
            it_keys = self._flatten_keys(it[section])
            self.assertEqual(en_keys, de_keys, f"EN vs DE mismatch in {section}")
            self.assertEqual(en_keys, pl_keys, f"EN vs PL mismatch in {section}")
            self.assertEqual(en_keys, it_keys, f"EN vs IT mismatch in {section}")

    def test_command_localizations_de_pl(self):
        de_cmd = json.loads((PEBBLES_ROOT / "locales" / "commands" / "de.json").read_text(encoding="utf-8"))
        pl_cmd = json.loads((PEBBLES_ROOT / "locales" / "commands" / "pl.json").read_text(encoding="utf-8"))
        it_cmd = json.loads((PEBBLES_ROOT / "locales" / "commands" / "it.json").read_text(encoding="utf-8"))
        required = [
            "starboard",
            "starboard setup",
            "starboard toggle",
            "starboard settings",
            "starboard top",
            "giveaway",
            "giveaway create",
            "giveaway end",
            "giveaway reroll",
            "giveaway list",
        ]
        for key in required:
            self.assertIn(key, de_cmd, f"Missing DE command localization: {key}")
            self.assertIn(key, pl_cmd, f"Missing PL command localization: {key}")
            self.assertIn(key, it_cmd, f"Missing IT command localization: {key}")

    def test_ast_syntax_and_zero_discord_embed(self):
        for fname in ("starboard.py", "role_panels.py", "giveaways.py"):
            src = (PEBBLES_ROOT / fname).read_text(encoding="utf-8")
            ast.parse(src)
            self.assertNotIn("discord.Embed", src, f"{fname} must not use discord.Embed")


class TestStarboardPolish(unittest.TestCase):
    def test_new_config_defaults_and_validators(self):
        cfg = starboard.normalize_starboard_config(
            {
                "allow_bots": True,
                "allow_nsfw": True,
                "allow_threads": False,
                "ignored_role_ids": ["10", 20, "10", "bad"],
                "remove_below_threshold": False,
                "min_account_age_days": 99999,
                "show_author_avatar": False,
                "show_channel_link": False,
                "card_accent_color": "ff00aa",
                "jump_button_label": "  Go There  ",
                "custom_header_template": "{emoji} {count} by {author}",
                "pebbles_reward_author": 25000,
            }
        )
        self.assertTrue(cfg["allow_bots"])
        self.assertTrue(cfg["allow_nsfw"])
        self.assertFalse(cfg["allow_threads"])
        self.assertEqual(cfg["ignored_role_ids"], [10, 20])
        self.assertFalse(cfg["remove_below_threshold"])
        self.assertEqual(cfg["min_account_age_days"], 3650)
        self.assertFalse(cfg["show_author_avatar"])
        self.assertFalse(cfg["show_channel_link"])
        self.assertEqual(cfg["card_accent_color"], "#FF00AA")
        self.assertEqual(cfg["jump_button_label"], "Go There")
        self.assertNotIn("pebbles_reward_author", starboard.DEFAULT_STARBOARD_CONFIG)
        self.assertNotIn("pebbles_reward_author", cfg)
        self.assertFalse(hasattr(starboard, "_award_starboard_pebbles"))
        self.assertFalse(hasattr(starboard, "StarboardPebblesModal"))

        # Invalid hex falls back to #F1C40F
        bad_cfg = starboard.normalize_starboard_config({"card_accent_color": "not-a-color"})
        self.assertEqual(bad_cfg["card_accent_color"], "#F1C40F")

    def test_nsfw_thread_and_reactor_filters(self):
        cfg = starboard.normalize_starboard_config(
            {"enabled": True, "channel_id": 999, "allow_nsfw": False, "allow_threads": False}
        )
        self.assertFalse(starboard.is_channel_eligible(cfg, 100, is_nsfw=True))
        self.assertFalse(starboard.is_channel_eligible(cfg, 100, is_thread=True))
        self.assertTrue(starboard.is_channel_eligible(cfg, 100, is_nsfw=False, is_thread=False))

        count = starboard.count_valid_star_reactors(
            [1, 2, 3, 4],
            author_id=99,
            ignored_role_ids=[500],
            reactor_role_map={1: {500}, 2: {100}, 3: {100}, 4: {100}},
            min_account_age_days=7,
            reactor_account_ages_days={2: 2.0, 3: 10.0, 4: 30.0},
        )
        # User 1 ignored by role, user 2 too young -> only 3 and 4 count
        self.assertEqual(count, 2)

    def test_custom_header_template_rendering(self):
        rendered = starboard.render_starboard_header(
            "{emoji} {count} in {channel} ({author})",
            star_count=7,
            channel_mention="#general",
            author_name="Alice",
            emoji="⭐",
            show_channel_link=True,
        )
        self.assertEqual(rendered, "⭐ 7 in #general (Alice)")


class TestRolePanelsPolish(unittest.TestCase):
    def setUp(self):
        import role_panels as rp_mod

        self.rp = rp_mod

    def test_autorole_config_normalization(self):
        cfg = self.rp.normalize_autorole_config(
            {
                "enabled": True,
                "role_ids": ["111", "222", "111"],
                "delay_seconds": 9999,
                "require_verified": False,
                "dm_on_grant": True,
                "dm_message": "Welcome {user}!",
            }
        )
        self.assertTrue(cfg["enabled"])
        self.assertEqual(cfg["role_ids"], ["111", "222"])
        self.assertEqual(cfg["delay_seconds"], 3600)
        self.assertFalse(cfg["require_verified"])
        self.assertTrue(cfg["dm_on_grant"])
        self.assertEqual(cfg["dm_message"], "Welcome {user}!")

    def test_panel_modes_and_role_gates(self):
        base_roles = [{"role_id": 10}, {"role_id": 20}, {"role_id": 30}]

        # Multi mode: add & toggle off independently
        multi_panel = {"id": "p1", "mode": "multi", "roles": base_roles}
        ok, err, add, rem = self.rp.evaluate_role_panel_click(multi_panel, {10}, 20)
        self.assertTrue(ok)
        self.assertIsNone(err)
        self.assertEqual(add, [20])
        self.assertEqual(rem, [])

        # Single mode: removes sibling role when picking another, allows unselecting same
        single_panel = {"id": "p2", "mode": "single", "roles": base_roles}
        ok, err, add, rem = self.rp.evaluate_role_panel_click(single_panel, {10, 999}, 20)
        self.assertTrue(ok)
        self.assertEqual(add, [20])
        self.assertEqual(rem, [10])
        ok2, err2, add2, rem2 = self.rp.evaluate_role_panel_click(single_panel, {20}, 20)
        self.assertTrue(ok2)
        self.assertEqual(add2, [])
        self.assertEqual(rem2, [20])

        # Unique mode: swaps sibling role, blocks unselecting current role
        unique_panel = {"id": "p3", "mode": "unique", "roles": base_roles}
        ok, err, add, rem = self.rp.evaluate_role_panel_click(unique_panel, {10}, 30)
        self.assertTrue(ok)
        self.assertEqual(add, [30])
        self.assertEqual(rem, [10])
        ok_lock, err_lock, _, _ = self.rp.evaluate_role_panel_click(unique_panel, {30}, 30)
        self.assertFalse(ok_lock)
        self.assertEqual(err_lock, "role_panels.errors.unique_locked")

        # Required & blocked role gates
        gated_panel = {
            "id": "p4",
            "mode": "multi",
            "roles": base_roles,
            "required_role_id": 777,
            "blocked_role_id": 888,
        }
        ok_req, err_req, _, _ = self.rp.evaluate_role_panel_click(gated_panel, {10}, 20)
        self.assertFalse(ok_req)
        self.assertEqual(err_req, "role_panels.errors.required_role")

        ok_blk, err_blk, _, _ = self.rp.evaluate_role_panel_click(gated_panel, {777, 888}, 20)
        self.assertFalse(ok_blk)
        self.assertEqual(err_blk, "role_panels.errors.blocked_role")

        ok_pass, err_pass, add_pass, _ = self.rp.evaluate_role_panel_click(gated_panel, {777}, 20)
        self.assertTrue(ok_pass)
        self.assertEqual(add_pass, [20])


class TestGiveawaysPolish(unittest.TestCase):
    def test_normalize_giveaways_config_and_validators(self):
        cfg = giveaways.normalize_giveaways_config(
            {
                "enabled": False,
                "default_channel_id": "12345",
                "default_winners": 99,
                "accent_color": "00ff88",
                "bonus_role_entries": {"111": 5, "222": 99, "bad": 3},
                "blocked_role_ids": ["333", 444, "333"],
                "min_account_age_days": 5000,
                "allow_host_entry": True,
            }
        )
        self.assertFalse(cfg["enabled"])
        self.assertEqual(cfg["default_channel_id"], 12345)
        self.assertEqual(cfg["default_winners"], 20)
        self.assertEqual(cfg["accent_color"], "#00FF88")
        self.assertEqual(cfg["bonus_role_entries"], {"111": 5, "222": 20})
        self.assertEqual(cfg["blocked_role_ids"], [333, 444])
        self.assertEqual(cfg["min_account_age_days"], 3650)
        self.assertTrue(cfg["allow_host_entry"])

    def test_parse_giveaway_duration_with_func_timeutils_mock(self):
        # Compact duration works without FUNC_timeUtils
        self.assertEqual(giveaways.parse_giveaway_duration("2d 4h"), 2 * 86400 + 4 * 3600)

        # Natural language delegates to cmds.FUNC_timeUtils.parse_time_consume
        fake_timeutils = types.ModuleType("cmds.FUNC_timeUtils")
        fake_timeutils.parse_time_consume = lambda s, lang="en", tz_offset_mins=0: (1000 + 7200, "")
        fake_cmds = types.ModuleType("cmds")
        fake_cmds.FUNC_timeUtils = fake_timeutils

        with unittest.mock.patch.dict(sys.modules, {"cmds": fake_cmds, "cmds.FUNC_timeUtils": fake_timeutils}):
            delta = giveaways.parse_giveaway_duration("in 2 hours", lang="en", now_ts=1000)
            self.assertEqual(delta, 7200)

    def test_eligibility_host_blocked_age_and_weighted_draw(self):
        ok, reason = giveaways.check_entry_eligibility(
            set(), 0, user_id=5, host_id=5, allow_host_entry=False
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "host")

        ok, reason = giveaways.check_entry_eligibility(
            {900}, 0, blocked_role_ids=[900]
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "blocked_role")

        ok, reason = giveaways.check_entry_eligibility(
            set(), 0, min_account_age_days=14, account_age_days=3.5
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "account_age")

        weight = giveaways.compute_entrant_weight({10, 20}, {"10": 3, "20": 2})
        self.assertEqual(weight, 6)

        rng = random.Random(42)
        winners = giveaways.draw_winners([1, 2, 3], 2, rng=rng, weights={1: 1, 2: 20, 3: 1})
        self.assertEqual(len(winners), 2)
        self.assertEqual(len(set(winners)), 2)


class _DummyServerSettings:
    def __init__(self, initial: dict | None = None):
        self._data = dict(initial or {"language": "en"})

    async def get_settings(self, guild_id: int) -> dict:
        return dict(self._data)

    async def update_settings(self, guild_id: int, new_settings: dict) -> None:
        self._data = dict(new_settings)


class TestEngagementDashboardViews(unittest.IsolatedAsyncioTestCase):
    async def test_starboard_dashboard_tabs_and_from_dashboard(self):
        guild = types.SimpleNamespace(id=1001)
        user = types.SimpleNamespace(id=2002)
        ss = _DummyServerSettings({"language": "en", "starboard": {"enabled": True, "channel_id": 555}})
        for tab in ("general", "filters", "appearance"):
            for from_dash in (False, True):
                view = starboard.StarboardDashboardView(None, ss, guild, user, tab=tab, from_dashboard=from_dash)
                await view.build()
                self.assertEqual(len(view.children), 1)

    async def test_roles_dashboard_tabs_and_from_dashboard(self):
        import role_panels as rp_mod

        guild = types.SimpleNamespace(id=1001)
        user = types.SimpleNamespace(id=2002)
        ss = _DummyServerSettings({"language": "en", "autorole": {"enabled": True, "role_ids": ["333"]}})
        for tab in ("autorole", "dm_timing", "panels"):
            for from_dash in (False, True):
                view = rp_mod.RolesDashboardView(None, ss, guild, user, tab=tab, from_dashboard=from_dash)
                await view.build()
                self.assertEqual(len(view.children), 1)

    async def test_giveaways_dashboard_tabs_and_no_raw_bonus_modal(self):
        guild = types.SimpleNamespace(id=1001)
        user = types.SimpleNamespace(id=2002)
        ss = _DummyServerSettings(
            {
                "language": "en",
                "giveaways": {
                    "enabled": True,
                    "default_channel_id": 777,
                    "bonus_role_entries": {"888": 2},
                },
            }
        )
        # Global settings dashboard & GiveawaysDashButton removed in favor of GiveawayBuilderView
        self.assertFalse(hasattr(giveaways, "GiveawaysDashboardView"))
        self.assertFalse(hasattr(giveaways, "GiveawaysDashButton"))
        self.assertTrue(hasattr(giveaways, "GiveawayBuilderView"))
        store = giveaways.GiveawayStore(_InMemoryDB())
        for tab in ("basics", "eligibility", "messages"):
            view = giveaways.GiveawayBuilderView(None, store, guild, user, tab=tab, lang="en")
            view.build()
            self.assertEqual(len(view.children), 1)

    def test_all_modal_titles_and_labels_short_en_de_pl(self):
        """Every modal title and TextInput label across EN, DE, PL for all 6 modules must be <= 38 chars (target <= 32)."""
        import ast
        import json
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent
        locales = {
            lang: json.loads((root / "locales" / f"{lang}.json").read_text(encoding="utf-8"))
            for lang in ("en", "de", "pl", "it")
        }

        def _get(d, dotted):
            cur = d
            for part in dotted.split("."):
                cur = cur.get(part) if isinstance(cur, dict) else None
            return cur

        target_files = [
            "starboard.py",
            "leveling.py",
            "giveaways.py",
            "utilities.py",
            "antiraid.py",
            "moderation.py",
        ]
        keys = set()
        for fname in target_files:
            tree = ast.parse((root / fname).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef) and any("Modal" in ast.unparse(b) for b in node.bases):
                    for n in ast.walk(node):
                        if isinstance(n, ast.Call):
                            fn = n.func
                            name = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else "")
                            if name in ("__init__", "TextInput"):
                                for kw in n.keywords:
                                    if kw.arg in ("title", "label"):
                                        for sub in ast.walk(kw.value):
                                            if isinstance(sub, ast.Call):
                                                sfn = sub.func
                                                sname = sfn.id if isinstance(sfn, ast.Name) else (sfn.attr if isinstance(sfn, ast.Attribute) else "")
                                                if sname in ("get_string", "_t", "t") and sub.args and isinstance(sub.args[0], ast.Constant):
                                                    keys.add(sub.args[0].value)

        # Include dynamic modal title/label keys
        keys.update({
            "leveling.modal.channel_multipliers_title",
            "leveling.modal.multipliers_title",
            "leveling.modal.channel_multipliers_label",
            "leveling.modal.multipliers_label",
            "leveling.modal.channel_title",
            "leveling.modal.ignored_roles_title",
            "leveling.modal.channel_label",
            "leveling.modal.ignored_roles_label",
            "utilities.dashboard.nick_prefix_text_label",
            "utilities.dashboard.custom_set_msg_label",
            "utilities.dashboard.custom_return_msg_label",
            "utilities.dashboard.custom_mention_msg_label",
            "common.colors.custom_modal_title",
            "common.colors.hex_label",
            "giveaways.builder.modal_win_tpl_title",
            "giveaways.builder.modal_nowin_tpl_title",
            "giveaways.builder.field_win_tpl",
            "giveaways.builder.field_nowin_tpl",
        })

        self.assertGreater(len(keys), 30)
        for key in sorted(keys):
            for lang in ("en", "de", "pl", "it"):
                val = _get(locales[lang], key)
                self.assertIsInstance(val, str, f"Missing {lang} key {key}")
                self.assertLessEqual(
                    len(val),
                    38,
                    f"Modal title/label too long ({len(val)} > 38) for {lang}:{key} = {val!r}",
                )

    async def test_color_preset_picker_starboard_and_giveaways(self):
        """Color preset picker has 9 presets + Custom Hex and pre-selects matching preset or custom."""
        guild = types.SimpleNamespace(id=1001)
        user = types.SimpleNamespace(id=2002)

        # Starboard with custom color
        ss_sb = _DummyServerSettings({"language": "en", "starboard": {"card_accent_color": "#123456"}})
        sb_view = starboard.StarboardDashboardView(None, ss_sb, guild, user, tab="appearance")
        await sb_view.build()
        container = sb_view.children[0]
        selects = [
            child
            for item in getattr(container, "children", [])
            for child in (getattr(item, "children", []) if hasattr(item, "children") else [])
            if hasattr(child, "options")
        ]
        color_selects = [s for s in selects if any(o.value in ("custom", "__custom__") for o in s.options)]
        self.assertEqual(len(color_selects), 1)
        opts = color_selects[0].options
        self.assertEqual(len(opts), 10)
        custom_opt = [o for o in opts if o.value in ("custom", "__custom__")][0]
        self.assertTrue(custom_opt.default)
        self.assertEqual(custom_opt.description, "#123456")

        # Giveaways builder with preset color (#2ECC71 Emerald)
        store = giveaways.GiveawayStore(_InMemoryDB())
        gw_view = giveaways.GiveawayBuilderView(
            None, store, guild, user, draft={"accent_color": "#2ECC71"}, tab="basics", lang="en"
        )
        gw_view.build()
        gw_container = gw_view.children[0]
        gw_selects = [
            child
            for item in getattr(gw_container, "children", [])
            for child in (getattr(item, "children", []) if hasattr(item, "children") else [])
            if hasattr(child, "options")
        ]
        gw_color_selects = [s for s in gw_selects if any(o.value == "__custom__" for o in s.options)]
        self.assertEqual(len(gw_color_selects), 1)
        gw_opts = gw_color_selects[0].options
        self.assertEqual(len(gw_opts), 10)
        emerald_opt = [o for o in gw_opts if o.value == "#2ECC71"][0]
        self.assertTrue(emerald_opt.default)


class TestGiveawayBuilderRerollAndBackButton(unittest.IsolatedAsyncioTestCase):
    async def test_builder_start_validation_and_cancel(self):
        mem_db = _InMemoryDB()
        store = giveaways.GiveawayStore(mem_db)
        posted_msg = types.SimpleNamespace(id=777, jump_url="https://discord.com/channels/1001/555/777")
        channel = types.SimpleNamespace(id=555, mention="<#555>", send=AsyncMock(return_value=posted_msg))
        guild = types.SimpleNamespace(id=1001, name="Test Guild", get_channel=lambda cid: channel if cid == 555 else None)
        user = types.SimpleNamespace(id=2002, mention="<@2002>")
        bot = types.SimpleNamespace(server_settings=_DummyServerSettings({"language": "en"}))

        # Validation: missing prize
        view = giveaways.GiveawayBuilderView(bot, store, guild, user, draft={"channel_id": 555}, lang="en")
        view.build()
        inter = types.SimpleNamespace(
            user=user,
            channel=channel,
            response=types.SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()),
        )
        await view._handle_start(inter)
        inter.response.send_message.assert_awaited_once()
        inter.response.edit_message.assert_not_awaited()

        # Valid start flow
        view2 = giveaways.GiveawayBuilderView(
            bot,
            store,
            guild,
            user,
            draft={
                "prize": "Nitro Classic",
                "duration_raw": "1h",
                "duration_seconds": 3600,
                "winners": 2,
                "channel_id": 555,
                "accent_color": "#2ECC71",
                "dm_winners": True,
                "ping_winners": False,
            },
            lang="en",
        )
        view2.build()
        inter2 = types.SimpleNamespace(
            user=user,
            channel=channel,
            response=types.SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()),
        )
        await view2._handle_start(inter2)
        channel.send.assert_awaited_once()
        inter2.response.edit_message.assert_awaited_once()
        active = await store.list_active_for_guild(1001)
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["prize"], "Nitro Classic")
        self.assertEqual(active[0]["options"]["accent_color"], "#2ECC71")
        self.assertFalse(active[0]["options"]["ping_winners"])

        # Cancel flow
        cancel_btns = [
            b
            for row in view2.children[0].children
            if hasattr(row, "children")
            for b in row.children
            if getattr(b, "label", "") in ("Cancel", "giveaways.builder.btn_cancel")
        ]
        self.assertEqual(len(cancel_btns), 1)
        inter_cancel = types.SimpleNamespace(
            user=user,
            response=types.SimpleNamespace(edit_message=AsyncMock()),
        )
        await cancel_btns[0].callback(inter_cancel)
        inter_cancel.response.edit_message.assert_awaited_once()

    async def test_persistent_reroll_button_permissions_and_exclusion(self):
        mem_db = _InMemoryDB()
        store = giveaways.GiveawayStore(mem_db)
        rec = await store.create_giveaway(
            guild_id=1001,
            channel_id=555,
            host_id=2002,
            prize="Steam Gift Card",
            winner_count=1,
            ends_at=100,
            giveaway_id="gw1234",
            options={"dm_winners": True, "ping_winners": True},
        )
        await store.toggle_entrant("gw1234", 3001)
        await store.toggle_entrant("gw1234", 3002)
        await store.mark_ended("gw1234", [3001])

        # Ended card must contain persistent reroll button
        card = giveaways.GiveawayCardView(await store.get_giveaway("gw1234"), lang="en")
        action_rows = [c for c in card.children if hasattr(c, "children") and any(getattr(b, "custom_id", "") for b in c.children)]
        cids = [b.custom_id for row in action_rows for b in row.children]
        self.assertIn("nite_giveaway:reroll:gw1234", cids)

        winner_member = types.SimpleNamespace(id=3002, send=AsyncMock())
        host_member = types.SimpleNamespace(id=2002, send=AsyncMock())
        guild = types.SimpleNamespace(
            id=1001,
            name="Test Guild",
            get_channel=lambda cid: None,
            get_member=lambda uid: winner_member if uid == 3002 else (host_member if uid == 2002 else None),
        )
        bot = types.SimpleNamespace(
            server_settings=_DummyServerSettings({"language": "en"}),
            get_guild=lambda gid: guild if gid == 1001 else None,
        )
        cog = giveaways.GiveawaysCog(bot, store=store)

        # Non-host, non-manager rejected
        rando = types.SimpleNamespace(id=9999, mention="<@9999>", guild_permissions=types.SimpleNamespace(manage_guild=False))
        inter_denied = types.SimpleNamespace(
            type=giveaways.discord.InteractionType.component,
            data={"custom_id": "nite_giveaway:reroll:gw1234"},
            user=rando,
            guild=guild,
            response=types.SimpleNamespace(send_message=AsyncMock()),
        )
        await cog.on_interaction(inter_denied)
        inter_denied.response.send_message.assert_awaited_once()
        self.assertTrue(inter_denied.response.send_message.call_args.kwargs.get("ephemeral"))

        # Host allowed -> draws 3002 (excluding previous winner 3001)
        host_user = types.SimpleNamespace(id=2002, mention="<@2002>", guild_permissions=types.SimpleNamespace(manage_guild=False))
        inter_ok = types.SimpleNamespace(
            type=giveaways.discord.InteractionType.component,
            data={"custom_id": "nite_giveaway:reroll:gw1234"},
            user=host_user,
            guild=guild,
            response=types.SimpleNamespace(send_message=AsyncMock()),
        )
        await cog.on_interaction(inter_ok)
        updated = await store.get_giveaway("gw1234")
        self.assertEqual(updated["winners"], [3002])
        winner_member.send.assert_awaited_once()

    async def test_failed_dm_notifies_creator(self):
        mem_db = _InMemoryDB()
        store = giveaways.GiveawayStore(mem_db)
        await store.create_giveaway(
            guild_id=1001,
            channel_id=555,
            host_id=2002,
            prize="Headset",
            winner_count=1,
            ends_at=100,
            message_id=777,
            giveaway_id="gwfail",
            options={"dm_winners": True, "dm_host_on_end": False},
        )
        await store.toggle_entrant("gwfail", 4001)

        closed_dm_winner = types.SimpleNamespace(id=4001, send=AsyncMock(side_effect=giveaways.discord.Forbidden("closed")))
        host_member = types.SimpleNamespace(id=2002, send=AsyncMock())
        channel = types.SimpleNamespace(id=555, fetch_message=AsyncMock(side_effect=giveaways.discord.NotFound("gone")), send=AsyncMock())
        guild = types.SimpleNamespace(
            id=1001,
            name="Test Guild",
            get_channel=lambda cid: channel if cid == 555 else None,
            get_member=lambda uid: closed_dm_winner if uid == 4001 else (host_member if uid == 2002 else None),
        )
        bot = types.SimpleNamespace(
            server_settings=_DummyServerSettings({"language": "en"}),
            get_guild=lambda gid: guild if gid == 1001 else None,
        )
        cog = giveaways.GiveawaysCog(bot, store=store)
        await cog.finalize_giveaway("gwfail")

        closed_dm_winner.send.assert_awaited_once()
        host_member.send.assert_awaited_once()

    async def test_back_buttons_pass_interaction_and_user(self):
        """Back-to-Dashboard buttons pass interaction=interaction and user=self.user to updateDashboard."""
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent
        for fname in ("starboard.py", "leveling.py", "role_panels.py", "utilities.py"):
            src = (root / fname).read_text(encoding="utf-8")
            self.assertIn("interaction=interaction", src, f"{fname} missing interaction=interaction in updateDashboard")
            self.assertIn("user=self.user", src, f"{fname} missing user=self.user in updateDashboard")

        lvl_src = (root / "leveling.py").read_text(encoding="utf-8")
        self.assertIn('get_string("leveling.dashboard.btn_back", lang)', lvl_src)


if __name__ == "__main__":
    unittest.main()


