"""
Offline unit tests for the Nite-Pebbles Community Suite:
- utilities.py (AFK & Persistent Reminders)
- role_panels.py (Join Auto-Role & Persistent Components V2 Button Role Panels)
- pebbles.json registration & EN/DE/PL locale parity
"""

from __future__ import annotations

import ast
import asyncio
import json
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _install_mock_modules():
    """Install lightweight mocks for discord, core, locales, and ui_templates if absent."""
    if "discord" not in sys.modules:
        discord_mod = types.ModuleType("discord")

        class _Color:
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

        class _InteractionType:
            component = 3

        class _Permissions:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

        class _DiscordError(Exception):
            pass

        discord_mod.Color = _Color
        discord_mod.ButtonStyle = _ButtonStyle
        discord_mod.InteractionType = _InteractionType
        discord_mod.Permissions = _Permissions
        discord_mod.Forbidden = _DiscordError
        discord_mod.NotFound = _DiscordError
        discord_mod.HTTPException = _DiscordError
        discord_mod.Interaction = object
        discord_mod.Member = object
        discord_mod.Message = object
        discord_mod.Guild = object
        discord_mod.Role = object
        discord_mod.TextChannel = object
        discord_mod.abc = types.SimpleNamespace(User=object)

        # discord.ui
        ui_mod = types.ModuleType("discord.ui")

        class _LayoutView:
            def __init__(self, timeout=None):
                self.timeout = timeout
                self.children = []

            def clear_items(self):
                self.children.clear()

            def add_item(self, item):
                self.children.append(item)

        class _Container:
            def __init__(self, *children, accent_colour=None):
                self.children = list(children)
                self.accent_colour = accent_colour

        class _TextDisplay:
            def __init__(self, content=""):
                self.content = content

        class _Separator:
            def __init__(self, visible=True, spacing=None):
                self.visible = visible
                self.spacing = spacing

        class _Section:
            def __init__(self, *children, accessory=None):
                self.children = list(children)
                self.accessory = accessory

        class _ActionRow:
            def __init__(self, *children):
                self.children = list(children)

        class _Button:
            def __init__(self, label="", style=None, custom_id=None, disabled=False):
                self.label = label
                self.style = style
                self.custom_id = custom_id
                self.disabled = disabled
                self.callback = None

        class _RoleSelect:
            def __init__(self, placeholder="", min_values=0, max_values=1, channel_types=None, disabled=False):
                self.placeholder = placeholder
                self.min_values = min_values
                self.max_values = max_values
                self.channel_types = channel_types
                self.disabled = disabled
                self.values = []
                self.default_values = []
                self.options = []
                self.callback = None

            def add_option(self, *args, **kwargs):
                self.options.append((args, kwargs))

        class _ChannelSelect(_RoleSelect):
            pass

        class _Select(_RoleSelect):
            pass

        class _Modal:
            def __init__(self, title=""):
                self.title = title
                self.children = []

            def add_item(self, item):
                self.children.append(item)

        class _TextInput:
            def __init__(self, label="", default="", max_length=None, required=True, style=None):
                self.label = label
                self.default = default
                self.value = default
                self.max_length = max_length
                self.required = required
                self.style = style

        discord_mod.SeparatorSpacing = types.SimpleNamespace(small="small", large="large")
        discord_mod.ChannelType = types.SimpleNamespace(text="text", voice="voice", category="category", news="news", forum="forum")
        discord_mod.Object = lambda id: types.SimpleNamespace(id=id)
        ui_mod.LayoutView = _LayoutView
        ui_mod.Container = _Container
        ui_mod.TextDisplay = _TextDisplay
        ui_mod.Separator = _Separator
        ui_mod.Section = _Section
        ui_mod.ActionRow = _ActionRow
        ui_mod.Button = _Button
        ui_mod.Select = _Select
        ui_mod.RoleSelect = _RoleSelect
        ui_mod.ChannelSelect = _ChannelSelect
        ui_mod.Modal = _Modal
        ui_mod.TextInput = _TextInput
        discord_mod.ui = ui_mod

        # discord.app_commands
        ac_mod = types.ModuleType("discord.app_commands")

        class _Choice:
            def __init__(self, name, value):
                self.name = name
                self.value = value

            def __class_getitem__(cls, _item):
                return cls

        class _Group:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

            def command(self, **_kwargs):
                def _dec(fn):
                    return fn
                return _dec

        def _noop_dec(*_args, **_kwargs):
            def _dec(fn):
                return fn
            return _dec

        ac_mod.Group = _Group
        ac_mod.Choice = _Choice
        ac_mod.command = _noop_dec
        ac_mod.describe = _noop_dec
        ac_mod.choices = _noop_dec
        discord_mod.app_commands = ac_mod

        # discord.ext.commands & discord.ext.tasks
        ext_mod = types.ModuleType("discord.ext")
        cmds_mod = types.ModuleType("discord.ext.commands")

        class _Cog:
            @staticmethod
            def listener(_name=None):
                def _dec(fn):
                    return fn
                return _dec

        cmds_mod.Cog = _Cog
        cmds_mod.Bot = object

        ext_mod.commands = cmds_mod
        discord_mod.ext = ext_mod

        sys.modules["discord"] = discord_mod
        sys.modules["discord.ui"] = ui_mod
        sys.modules["discord.app_commands"] = ac_mod
        sys.modules["discord.ext"] = ext_mod
        sys.modules["discord.ext.commands"] = cmds_mod

    # Ensure discord.ext.tasks and app_commands helpers exist even if another test stubbed discord without them
    ac_existing = sys.modules.get("discord.app_commands")
    if ac_existing is not None and getattr(ac_existing, "__file__", None) is None:
        if not hasattr(ac_existing, "Choice"):
            class _Choice:
                def __init__(self, name, value):
                    self.name = name
                    self.value = value

                def __class_getitem__(cls, _item):
                    return cls

            ac_existing.Choice = _Choice
        if not hasattr(ac_existing, "choices"):
            ac_existing.choices = lambda *_args, **_kwargs: (lambda fn: fn)
        if not hasattr(ac_existing, "autocomplete"):
            ac_existing.autocomplete = lambda *_args, **_kwargs: (lambda fn: fn)

    if "discord.ext.tasks" not in sys.modules:
        tasks_mod = types.ModuleType("discord.ext.tasks")

        class _Loop:
            def __init__(self, fn):
                self.fn = fn
                self._running = False

            def is_running(self):
                return self._running

            def start(self):
                self._running = True

            def cancel(self):
                self._running = False

            def before_loop(self, fn):
                return fn

        tasks_mod.loop = lambda **_kwargs: (lambda fn: _Loop(fn))
        sys.modules["discord.ext.tasks"] = tasks_mod
        ext_mod = sys.modules.get("discord.ext")
        if ext_mod is not None and not hasattr(ext_mod, "tasks"):
            ext_mod.tasks = tasks_mod

    # Mock core.db_manager
    if "core.db_manager" not in sys.modules:
        core_mod = types.ModuleType("core")
        db_mod = types.ModuleType("core.db_manager")

        class _InMemoryDB:
            def __init__(self):
                self._global = {}

            async def get_global_data(self, key):
                return self._global.get(key)

            async def save_global_data(self, key, value):
                self._global[key] = value

        db_mod.db = _InMemoryDB()
        core_mod.db_manager = db_mod
        sys.modules["core"] = core_mod
        sys.modules["core.db_manager"] = db_mod

    # Mock locales
    if "locales" not in sys.modules:
        loc_mod = types.ModuleType("locales")
        loc_mod.get_string = lambda key, lang="en", **kwargs: key
        async def _resolve_locale(_ctx):
            return "en"
        loc_mod.resolve_locale = _resolve_locale
        sys.modules["locales"] = loc_mod

    # Mock ui_templates
    if "ui_templates" not in sys.modules:
        tpl_mod = types.ModuleType("ui_templates")
        tpl_mod.template = types.SimpleNamespace(
            success=lambda **kw: kw,
            error=lambda **kw: kw,
            warning=lambda **kw: kw,
            message=lambda **kw: kw,
        )
        sys.modules["ui_templates"] = tpl_mod

    # Ensure repo root is on sys.path
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))


_install_mock_modules()

import utilities  # noqa: E402
import role_panels  # noqa: E402


class _FakeRole:
    def __init__(self, role_id: int, position: int, guild_id: int = 100, managed: bool = False):
        self.id = role_id
        self.position = position
        self.managed = managed
        self.guild = types.SimpleNamespace(id=guild_id, owner_id=999)
        self.name = f"Role-{role_id}"

    def is_default(self):
        return self.id == self.guild.id

    def __ge__(self, other):
        return self.position >= other.position

    def __le__(self, other):
        return self.position <= other.position


class TestSyntaxAndCompliance(unittest.TestCase):
    def test_ast_syntax_and_no_embeds(self):
        for fname in ("utilities.py", "role_panels.py"):
            src = (ROOT / fname).read_text(encoding="utf-8")
            ast.parse(src, filename=fname)
            self.assertNotIn("discord.Embed", src, f"{fname} must not use discord.Embed")

    def test_pebbles_json_registration(self):
        data = json.loads((ROOT / "pebbles.json").read_text(encoding="utf-8"))
        files = {e["extension_file"] for e in data["entries"]}
        self.assertIn("utilities", files)
        self.assertIn("role_panels", files)


class TestUtilitiesHelpers(unittest.TestCase):
    def test_parse_duration_valid(self):
        self.assertEqual(utilities.parse_duration("45s"), 45)
        self.assertEqual(utilities.parse_duration("10m"), 600)
        self.assertEqual(utilities.parse_duration("2h30m"), 9000)
        self.assertEqual(utilities.parse_duration("1d 12h"), 129600)
        self.assertEqual(utilities.parse_duration("1w2d"), 9 * 86400)
        self.assertEqual(utilities.parse_duration("2 HOURS 5 mins"), 7500)

    def test_parse_duration_invalid(self):
        for bad in ("", "   ", "0s", "0m", "-5m", "10x", "abc", "10m foo", "foo 10m"):
            self.assertIsNone(utilities.parse_duration(bad), f"Expected None for {bad!r}")

    def test_validate_reminder_duration_bounds(self):
        ok, err = utilities.validate_reminder_duration(29)
        self.assertFalse(ok)
        self.assertEqual(err, "reminders.errors.too_short")

        ok, err = utilities.validate_reminder_duration(30)
        self.assertTrue(ok)
        self.assertIsNone(err)

        ok, err = utilities.validate_reminder_duration(utilities.MAX_REMINDER_SECONDS + 1)
        self.assertFalse(ok)
        self.assertEqual(err, "reminders.errors.too_long")

        ok, err = utilities.validate_reminder_duration(None)
        self.assertFalse(ok)
        self.assertEqual(err, "reminders.errors.invalid_duration")

    def test_format_duration(self):
        self.assertEqual(utilities.format_duration(0), "0s")
        self.assertEqual(utilities.format_duration(45), "45s")
        self.assertEqual(utilities.format_duration(3665), "1h 1m 5s")
        self.assertEqual(utilities.format_duration(90061), "1d 1h 1m")

    def test_get_due_reminders(self):
        items = [
            {"id": "a", "due_at": 100.0},
            {"id": "b", "due_at": 200.0},
            {"id": "c", "due_at": 250.0},
        ]
        due, rem = utilities.get_due_reminders(items, now=200.0)
        self.assertEqual([d["id"] for d in due], ["a", "b"])
        self.assertEqual([r["id"] for r in rem], ["c"])

    def test_afk_and_reminder_lifecycle(self):
        from unittest.mock import patch

        class _InMemoryDB:
            def __init__(self):
                self._global = {}

            async def get_global_data(self, key):
                return self._global.get(key)

            async def save_global_data(self, key, value):
                self._global[key] = value

        cog = utilities.Utilities(bot=object())

        async def _run():
            # AFK set -> fetch -> clear
            entry = await cog.set_afk(111, 222, "  grabbing coffee  ", since=1000.0)
            self.assertEqual(entry["reason"], "grabbing coffee")
            gmap = await cog.get_guild_afk_map(111)
            self.assertIn("222", gmap)
            cleared = await cog.clear_afk(111, 222)
            self.assertIsNotNone(cleared)
            self.assertEqual(await cog.get_guild_afk_map(111), {})

            # Reminder add -> list -> cancel
            rem, capped = await cog.add_reminder(333, "Stretch!", due_at=5000.0, guild_id=111, channel_id=444)
            self.assertFalse(capped)
            self.assertIsNotNone(rem)
            mine = await cog.get_user_reminders(333)
            self.assertEqual(len(mine), 1)
            self.assertTrue(await cog.cancel_reminder(333, rem["id"]))
            self.assertEqual(await cog.get_user_reminders(333), [])

        with patch.object(utilities, "db", _InMemoryDB()):
            asyncio.run(_run())

    def test_afk_settings_enabled_and_show_duration(self):
        from unittest.mock import patch

        class _InMemoryDB:
            def __init__(self):
                self._global = {}

            async def get_global_data(self, key):
                return self._global.get(key)

            async def save_global_data(self, key, value):
                self._global[key] = value

        class _FakeServerSettings:
            def __init__(self, settings):
                self._settings = settings

            async def get_settings(self, _guild_id):
                return self._settings

        class _FakeResponse:
            def __init__(self):
                self.calls = []

            async def send_message(self, **kwargs):
                self.calls.append(kwargs)

        class _FakeChannel:
            def __init__(self, channel_id=500):
                self.id = channel_id
                self.sent = []

            async def send(self, **kwargs):
                self.sent.append(kwargs)

        def _make_interaction(guild_id=111, user_id=222):
            return types.SimpleNamespace(
                guild=types.SimpleNamespace(id=guild_id),
                user=types.SimpleNamespace(id=user_id, display_name="Alice"),
                response=_FakeResponse(),
            )

        def _make_message(guild_id=111, author_id=222, mentions=None, channel=None):
            return types.SimpleNamespace(
                guild=types.SimpleNamespace(id=guild_id),
                author=types.SimpleNamespace(
                    id=author_id,
                    bot=False,
                    mention=f"<@{author_id}>",
                    display_name=f"User-{author_id}",
                ),
                mentions=list(mentions or []),
                channel=channel or _FakeChannel(),
            )

        async def _run():
            # 1. afk.enabled = False blocks /afk ephemerally and does not store AFK
            disabled_bot = types.SimpleNamespace(
                server_settings=_FakeServerSettings({"afk": {"enabled": False, "show_duration": True}})
            )
            cog_disabled = utilities.Utilities(bot=disabled_bot)
            inter = _make_interaction()
            await cog_disabled.afk_command.callback(cog_disabled, inter, reason="brb") if hasattr(cog_disabled.afk_command, "callback") else await cog_disabled.afk_command(inter, reason="brb")
            self.assertEqual(len(inter.response.calls), 1)
            self.assertTrue(inter.response.calls[0].get("ephemeral", False))
            self.assertEqual(inter.response.calls[0]["view"]["title"], "afk.errors.disabled_title")
            self.assertEqual(await cog_disabled.get_guild_afk_map(111), {})

            # 2. afk.enabled = False skips auto-clear and mention notices
            await cog_disabled.set_afk(111, 222, "sleeping", since=1000.0)
            target_user = types.SimpleNamespace(id=222, bot=False, display_name="Alice")
            ch = _FakeChannel()
            msg = _make_message(guild_id=111, author_id=333, mentions=[target_user], channel=ch)
            await cog_disabled.on_message_afk(msg)
            self.assertEqual(ch.sent, [])
            # Sender's own AFK should also stay untouched when disabled
            self_msg = _make_message(guild_id=111, author_id=222, channel=ch)
            await cog_disabled.on_message_afk(self_msg)
            self.assertEqual(ch.sent, [])
            self.assertIn("222", await cog_disabled.get_guild_afk_map(111))

            # 3. afk.show_duration = False omits duration on mention notices and auto-clear
            no_dur_bot = types.SimpleNamespace(
                server_settings=_FakeServerSettings({"afk": {"enabled": True, "show_duration": False}})
            )
            cog_no_dur = utilities.Utilities(bot=no_dur_bot)
            await cog_no_dur.set_afk(111, 222, "lunch", since=1000.0)
            ch_mention = _FakeChannel(channel_id=501)
            await cog_no_dur.on_message_afk(_make_message(111, 333, mentions=[target_user], channel=ch_mention))
            self.assertEqual(len(ch_mention.sent), 1)
            self.assertEqual(ch_mention.sent[0]["view"]["message"], "afk.mention.with_reason")

            ch_clear = _FakeChannel(channel_id=502)
            await cog_no_dur.on_message_afk(_make_message(111, 222, channel=ch_clear))
            self.assertEqual(len(ch_clear.sent), 1)
            self.assertEqual(ch_clear.sent[0]["view"]["message"], "afk.cleared.simple")

            # 4. Mention without reason and show_duration = False uses afk.mention.simple
            await cog_no_dur.set_afk(111, 222, "", since=1000.0)
            ch_simple = _FakeChannel(channel_id=503)
            await cog_no_dur.on_message_afk(_make_message(111, 333, mentions=[target_user], channel=ch_simple))
            self.assertEqual(len(ch_simple.sent), 1)
            self.assertEqual(ch_simple.sent[0]["view"]["message"], "afk.mention.simple")

            # 5. Defaults (missing afk key) behave as enabled=True, show_duration=True
            default_bot = types.SimpleNamespace(server_settings=_FakeServerSettings({}))
            cog_default = utilities.Utilities(bot=default_bot)
            await cog_default.set_afk(111, 222, "coffee", since=1000.0)
            ch_def = _FakeChannel(channel_id=504)
            await cog_default.on_message_afk(_make_message(111, 333, mentions=[target_user], channel=ch_def))
            self.assertEqual(len(ch_def.sent), 1)
            self.assertEqual(ch_def.sent[0]["view"]["message"], "afk.mention.with_reason_and_time")

            ch_def_clear = _FakeChannel(channel_id=505)
            await cog_default.on_message_afk(_make_message(111, 222, channel=ch_def_clear))
            self.assertEqual(len(ch_def_clear.sent), 1)
            self.assertEqual(ch_def_clear.sent[0]["view"]["message"], "afk.cleared.with_duration")

        fake_tpl = types.SimpleNamespace(
            success=lambda **kw: kw,
            error=lambda **kw: kw,
            warning=lambda **kw: kw,
            message=lambda **kw: kw,
        )
        with (
            patch.object(utilities, "db", _InMemoryDB()),
            patch.object(utilities, "template", fake_tpl),
            patch.object(utilities, "get_string", lambda key, lang="en", **kwargs: key),
        ):
            asyncio.run(_run())

    def test_parse_reminder_time_with_timeutils_and_fallback(self):
        now = 2_000_000_000.0

        # Mocked FUNC_timeUtils.parse_time_consume returning future timestamp
        def _fake_parser(text, lang="en", tz_offset_mins=0):
            if text == "tomorrow 6pm":
                return (int(now + 3600), "")
            if text == "yesterday":
                return (int(now - 3600), "")
            return (None, text)

        due, err = utilities.parse_reminder_time("tomorrow 6pm", lang="en", now=now, time_parser=_fake_parser)
        self.assertIsNone(err)
        self.assertEqual(due, now + 3600)

        due_past, err_past = utilities.parse_reminder_time("yesterday", lang="en", now=now, time_parser=_fake_parser)
        self.assertIsNone(due_past)
        self.assertEqual(err_past, "reminders.errors.in_past")

        # Fallback Discord timestamp & compact duration when parser returns None
        due_ts, err_ts = utilities.parse_reminder_time(f"<t:{int(now + 900)}:R>", now=now, time_parser=_fake_parser)
        self.assertIsNone(err_ts)
        self.assertEqual(due_ts, now + 900)

        due_past_ts, err_past_ts = utilities.parse_reminder_time(f"<t:{int(now - 10)}:R>", now=now, time_parser=_fake_parser)
        self.assertIsNone(due_past_ts)
        self.assertEqual(err_past_ts, "reminders.errors.in_past")

        due_dur, err_dur = utilities.parse_reminder_time("2h30m", now=now, time_parser=_fake_parser)
        self.assertIsNone(err_dur)
        self.assertEqual(due_dur, now + 9000)

    def test_snooze_custom_id_and_repeat_rescheduling(self):
        cid = utilities.make_snooze_custom_id("10m", "abc123def0")
        self.assertEqual(cid, "nite_remind:snooze:10m:abc123def0")
        self.assertEqual(utilities.parse_snooze_custom_id(cid), ("10m", "abc123def0"))

        for bad in ("", "nite_remind:snooze:5m:abc", "nite_remind:snooze:10m:", "other:10m:abc"):
            self.assertIsNone(utilities.parse_snooze_custom_id(bad))

        base = 1_700_000_000.0
        self.assertIsNone(utilities.compute_next_repeat(base, "none", now=base))
        self.assertEqual(utilities.compute_next_repeat(base, "hourly", now=base), base + 3600)
        self.assertEqual(utilities.compute_next_repeat(base, "daily", now=base), base + 86400)
        self.assertEqual(utilities.compute_next_repeat(base, "weekly", now=base), base + 7 * 86400)
        next_month = utilities.compute_next_repeat(base, "monthly", now=base)
        self.assertIsNotNone(next_month)
        self.assertGreater(next_month, base + 27 * 86400)

    def test_afk_deep_helpers_grace_ignores_nick_and_templates(self):
        cfg = utilities.normalize_afk_config({
            "auto_clear_grace_seconds": 999,
            "mention_cooldown_seconds": 1,
            "max_reason_length": 5,
            "nickname_prefix": "X" * 30,
            "ignored_channel_ids": ["101", "<#202>", "101"],
            "ignored_role_ids": ["<@&303>"],
        })
        self.assertEqual(cfg["auto_clear_grace_seconds"], 300)
        self.assertEqual(cfg["mention_cooldown_seconds"], 5)
        self.assertEqual(cfg["max_reason_length"], 20)
        self.assertEqual(len(cfg["nickname_prefix"]), 16)
        self.assertEqual(cfg["ignored_channel_ids"], [101, 202])
        self.assertEqual(cfg["ignored_role_ids"], [303])

        self.assertTrue(utilities.is_afk_ignored(101, [], cfg))
        self.assertTrue(utilities.is_afk_ignored(999, [303], cfg))
        self.assertFalse(utilities.is_afk_ignored(999, [404], cfg))

        # Nickname prefix & restore helpers
        self.assertEqual(utilities.compute_afk_nickname(None, "Alice", "[AFK] "), "[AFK] Alice")
        self.assertIsNone(utilities.compute_afk_nickname("[AFK] Alice", "Alice", "[AFK] "))
        self.assertEqual(len(utilities.compute_afk_nickname(None, "A" * 40, "[AFK] ")), 32)
        self.assertEqual(utilities.strip_afk_nickname("[AFK] Alice", "[AFK] ", "Alice"), (True, "Alice"))
        self.assertEqual(utilities.strip_afk_nickname("[AFK] Alice", "[AFK] ", None), (True, "Alice"))

        # Custom template rendering
        rendered = utilities.format_afk_template(
            "{user} away ({reason}) for {duration} since {since}",
            user="@Alice",
            reason="lunch",
            duration="5m",
            since="<t:100:R>",
        )
        self.assertEqual(rendered, "@Alice away (lunch) for 5m since <t:100:R>")

    def test_reminders_config_and_dashboard_and_registry(self):
        from unittest.mock import patch

        rcfg = utilities.normalize_reminders_config({
            "default_delivery": "invalid",
            "max_per_user": 500,
            "min_seconds": 1,
            "max_days": 9999,
        })
        self.assertEqual(rcfg["default_delivery"], "dm")
        self.assertEqual(rcfg["max_per_user"], 100)
        self.assertEqual(rcfg["min_seconds"], 10)
        self.assertEqual(rcfg["max_days"], 730)

        # Verify all 23 settings register cleanly in category="utilities"
        registered = []
        fake_reg = types.ModuleType("core.settings_registry")
        fake_reg.register_setting = lambda **kw: registered.append(kw)
        with patch.dict(sys.modules, {"core.settings_registry": fake_reg}):
            utilities._register_utilities_settings()
        keys = {item["key"] for item in registered}
        self.assertEqual(len(keys), 23)
        self.assertTrue(all(item["category"] == "utilities" for item in registered))
        self.assertIn("afk.nickname_prefix", keys)
        self.assertIn("afk.auto_clear_grace_seconds", keys)
        self.assertIn("reminders.default_delivery", keys)
        self.assertIn("reminders.max_days", keys)

        # Verify UtilitiesDashboardView builds all 4 tabs cleanly
        class _FakeSS:
            async def get_settings(self, _gid):
                return {}

            async def update_settings(self, _gid, _s):
                pass

        guild = types.SimpleNamespace(id=111)
        user = types.SimpleNamespace(id=222)
        async def _build_tabs():
            for tab in utilities.UtilitiesDashboardView.TABS:
                v = utilities.UtilitiesDashboardView(object(), _FakeSS(), guild, user, active_tab=tab)
                await v.build()
                self.assertEqual(len(v.children), 1)
                container = v.children[0]
                inner = getattr(container, "children", getattr(container, "args", ()))
                self.assertGreaterEqual(len(inner), 5)

            v_dash = utilities.UtilitiesDashboardView(
                object(), _FakeSS(), guild, user, active_tab="afk_settings", from_dashboard=True
            )
            await v_dash.build()
            v_standalone = utilities.UtilitiesDashboardView(
                object(), _FakeSS(), guild, user, active_tab="afk_settings", from_dashboard=False
            )
            await v_standalone.build()
            dash_inner = getattr(v_dash.children[0], "children", getattr(v_dash.children[0], "args", ()))
            standalone_inner = getattr(
                v_standalone.children[0], "children", getattr(v_standalone.children[0], "args", ())
            )
            self.assertEqual(len(dash_inner), len(standalone_inner) + 1)

        asyncio.run(_build_tabs())


class TestRolePanelsHelpers(unittest.TestCase):
    def test_custom_id_roundtrip(self):
        cid = role_panels.make_role_panel_custom_id("ab12cd34", 123456789012345678)
        self.assertEqual(cid, "nite_rolepanel:ab12cd34:123456789012345678")
        self.assertEqual(role_panels.parse_role_panel_custom_id(cid), ("ab12cd34", 123456789012345678))

    def test_custom_id_invalid(self):
        for bad in ("", "other:abc:123", "nite_rolepanel:abc", "nite_rolepanel:abc:notanint", "nite_rolepanel::123"):
            self.assertIsNone(role_panels.parse_role_panel_custom_id(bad))

    def test_validate_assignable_role_hierarchy(self):
        bot_member = types.SimpleNamespace(id=500, top_role=_FakeRole(50, position=10))
        invoker = types.SimpleNamespace(id=600, top_role=_FakeRole(60, position=8))
        owner = types.SimpleNamespace(id=999, top_role=_FakeRole(60, position=1))

        # @everyone refused
        everyone = _FakeRole(100, position=0, guild_id=100)
        self.assertEqual(role_panels.validate_assignable_role(everyone, bot_member, invoker), (False, "role_panels.errors.everyone_role"))

        # managed refused
        managed = _FakeRole(201, position=2, managed=True)
        self.assertEqual(role_panels.validate_assignable_role(managed, bot_member, invoker), (False, "role_panels.errors.managed_role"))

        # >= bot top_role refused
        too_high_bot = _FakeRole(202, position=10)
        self.assertEqual(role_panels.validate_assignable_role(too_high_bot, bot_member, invoker), (False, "role_panels.errors.bot_hierarchy"))

        # >= invoker top_role refused
        too_high_user = _FakeRole(203, position=8)
        self.assertEqual(role_panels.validate_assignable_role(too_high_user, bot_member, invoker), (False, "role_panels.errors.user_hierarchy"))

        # guild owner bypasses invoker hierarchy (still respects bot hierarchy)
        self.assertEqual(role_panels.validate_assignable_role(too_high_user, bot_member, owner), (True, None))

        # valid role passes
        valid_role = _FakeRole(204, position=5)
        self.assertEqual(role_panels.validate_assignable_role(valid_role, bot_member, invoker), (True, None))

    def test_verification_clash_detection(self):
        self.assertFalse(role_panels.is_verification_enabled({}))
        self.assertTrue(role_panels.is_verification_enabled({"verification_enabled": True}))
        self.assertTrue(role_panels.is_verification_enabled({"verification": {"enabled": True}}))
        self.assertFalse(role_panels.is_verification_enabled({"verification": {"enabled": False}}))

    def test_normalize_autorole_ids(self):
        self.assertEqual(role_panels.normalize_autorole_ids(["<@&123>", "456", "123"]), ["123", "456"])
        with self.assertRaises(ValueError):
            role_panels.normalize_autorole_ids("123")
        with self.assertRaises(ValueError):
            role_panels.normalize_autorole_ids(["not-a-role"])
        with self.assertRaises(ValueError):
            role_panels.normalize_autorole_ids([str(i) for i in range(role_panels.MAX_AUTOROLES + 1)])


class TestLocaleParity(unittest.TestCase):
    @staticmethod
    def _flatten(obj, prefix=""):
        keys = set()
        for k, v in obj.items():
            full = f"{prefix}.{k}" if prefix else k
            if isinstance(v, dict):
                keys |= TestLocaleParity._flatten(v, full)
            else:
                keys.add(full)
        return keys

    def test_en_de_pl_parity(self):
        en = self._flatten(json.loads((ROOT / "locales" / "en.json").read_text(encoding="utf-8")))
        de = self._flatten(json.loads((ROOT / "locales" / "de.json").read_text(encoding="utf-8")))
        pl = self._flatten(json.loads((ROOT / "locales" / "pl.json").read_text(encoding="utf-8")))
        self.assertEqual(en, de, "EN and DE locale keys diverged")
        self.assertEqual(en, pl, "EN and PL locale keys diverged")

        # Verify command localizations parity
        cmd_de = set(json.loads((ROOT / "locales" / "commands" / "de.json").read_text(encoding="utf-8")).keys())
        cmd_pl = set(json.loads((ROOT / "locales" / "commands" / "pl.json").read_text(encoding="utf-8")).keys())
        self.assertEqual(cmd_de, cmd_pl, "DE and PL command localization keys diverged")
        for cmd in ("afk", "remind", "reminders", "rolepanel", "rolepanel create", "rolepanel add-role", "rolepanel remove-role", "rolepanel post", "rolepanel list", "rolepanel delete"):
            self.assertIn(cmd, cmd_de)


if __name__ == "__main__":
    unittest.main()
