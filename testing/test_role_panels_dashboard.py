"""Unit tests for the zero-ID Role Panels Dashboard Builder and /rolepanel autocomplete."""

from __future__ import annotations

import ast
import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _install_discord_stubs() -> None:
    """Install lightweight discord/locales/ui_templates stubs if not already loaded."""
    if "discord" in sys.modules:
        return

    discord_mod = types.ModuleType("discord")
    app_commands_mod = types.ModuleType("discord.app_commands")
    ui_mod = types.ModuleType("discord.ui")
    ext_mod = types.ModuleType("discord.ext")
    commands_mod = types.ModuleType("discord.ext.commands")

    class _Color:
        def __init__(self, value=0):
            self.value = value

        @classmethod
        def green(cls):
            return cls(0x2ECC71)

        @classmethod
        def red(cls):
            return cls(0xE74C3C)

        @classmethod
        def gold(cls):
            return cls(0xF1C40F)

        @classmethod
        def blurple(cls):
            return cls(0x5865F2)

    class _ButtonStyle:
        primary = 1
        secondary = 2
        success = 3
        danger = 4

    class _TextStyle:
        short = 1
        paragraph = 2

    class _SeparatorSpacing:
        small = 1
        large = 2

    class _ChannelType:
        text = 0
        news = 5
        forum = 15

    class _InteractionType:
        component = 3

    class _Object:
        def __init__(self, id: int):
            self.id = int(id)

    class _SelectOption:
        def __init__(self, label: str, value: str, description: str = "", default: bool = False):
            self.label = label
            self.value = value
            self.description = description
            self.default = default

    class _Permissions:
        def __init__(self, **kwargs):
            for k, v in kwargs.items():
                setattr(self, k, v)

    class _LayoutView:
        def __init__(self, timeout=None):
            self.timeout = timeout
            self.children = []

        def add_item(self, item):
            self.children.append(item)

        def clear_items(self):
            self.children.clear()

    class _Container:
        def __init__(self, *children, accent_colour=None):
            self.children = list(children)
            self.accent_colour = accent_colour

    class _Section:
        def __init__(self, *children, accessory=None):
            self.children = list(children)
            self.accessory = accessory

    class _ActionRow:
        def __init__(self, *children):
            self.children = list(children)

    class _TextDisplay:
        def __init__(self, content=""):
            self.content = content

    class _Separator:
        def __init__(self, visible=True, spacing=None):
            self.visible = visible
            self.spacing = spacing

    class _Button:
        def __init__(self, label="", style=None, custom_id=None, disabled=False):
            self.label = label
            self.style = style
            self.custom_id = custom_id
            self.disabled = disabled
            self.callback = None

    class _Select:
        def __init__(self, placeholder="", options=None, min_values=1, max_values=1, disabled=False):
            self.placeholder = placeholder
            self.options = list(options or [])
            self.min_values = min_values
            self.max_values = max_values
            self.disabled = disabled
            self.values = []
            self.callback = None

        def add_option(self, label: str, value: str, description: str = "", default: bool = False):
            self.options.append(_SelectOption(label=label, value=value, description=description, default=default))

    class _RoleSelect:
        def __init__(self, placeholder="", min_values=1, max_values=1, disabled=False):
            self.placeholder = placeholder
            self.min_values = min_values
            self.max_values = max_values
            self.disabled = disabled
            self.default_values = []
            self.values = []
            self.callback = None

    class _ChannelSelect:
        def __init__(self, placeholder="", channel_types=None, min_values=1, max_values=1, disabled=False):
            self.placeholder = placeholder
            self.channel_types = list(channel_types or [])
            self.min_values = min_values
            self.max_values = max_values
            self.disabled = disabled
            self.default_values = []
            self.values = []
            self.callback = None

    class _Modal:
        def __init__(self, title=""):
            self.title = title
            self.children = []

        def add_item(self, item):
            self.children.append(item)

    class _TextInput:
        def __init__(self, label="", default="", placeholder="", style=None, max_length=None, required=True):
            self.label = label
            self.default = default
            self.value = default
            self.placeholder = placeholder
            self.style = style
            self.max_length = max_length
            self.required = required

    class _Choice:
        def __init__(self, name: str, value: str):
            self.name = name
            self.value = value

        def __class_getitem__(cls, item):
            return cls

    class _Group:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def command(self, **kwargs):
            def _dec(fn):
                return fn
            return _dec

    def _noop_decorator(*args, **kwargs):
        def _dec(fn):
            return fn
        return _dec

    class _Cog:
        @staticmethod
        def listener(*args, **kwargs):
            return _noop_decorator(*args, **kwargs)

    class _HTTPException(Exception):
        pass

    class _Forbidden(_HTTPException):
        pass

    class _NotFound(_HTTPException):
        pass

    class _AllowedMentions:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        @classmethod
        def none(cls):
            return cls(everyone=False, users=False, roles=False, replied_user=False)

    class _File:
        def __init__(self, fp, filename="file.png"):
            self.fp = fp
            self.filename = filename

    class _MediaGalleryItem:
        def __init__(self, media=""):
            self.media = media

    class _MediaGallery:
        def __init__(self, *items):
            self.items = list(items)
            self.children = list(items)

    class _Label:
        def __init__(self, text="", component=None):
            self.text = text
            self.component = component

    discord_mod.Color = _Color
    discord_mod.Colour = _Color
    discord_mod.ButtonStyle = _ButtonStyle
    discord_mod.TextStyle = _TextStyle
    discord_mod.SeparatorSpacing = _SeparatorSpacing
    discord_mod.ChannelType = _ChannelType
    discord_mod.InteractionType = _InteractionType
    discord_mod.Object = _Object
    discord_mod.SelectOption = _SelectOption
    discord_mod.Permissions = _Permissions
    discord_mod.AllowedMentions = _AllowedMentions
    discord_mod.File = _File
    discord_mod.MediaGalleryItem = _MediaGalleryItem
    discord_mod.HTTPException = _HTTPException
    discord_mod.Forbidden = _Forbidden
    discord_mod.NotFound = _NotFound
    discord_mod.Interaction = MagicMock
    discord_mod.Guild = MagicMock
    discord_mod.Member = MagicMock
    discord_mod.Role = MagicMock
    discord_mod.TextChannel = MagicMock
    discord_mod.abc = types.SimpleNamespace(User=MagicMock)

    ui_mod.LayoutView = _LayoutView
    ui_mod.Container = _Container
    ui_mod.Section = _Section
    ui_mod.ActionRow = _ActionRow
    ui_mod.TextDisplay = _TextDisplay
    ui_mod.Separator = _Separator
    ui_mod.Button = _Button
    ui_mod.Select = _Select
    ui_mod.RoleSelect = _RoleSelect
    ui_mod.ChannelSelect = _ChannelSelect
    ui_mod.Modal = _Modal
    ui_mod.TextInput = _TextInput
    ui_mod.MediaGallery = _MediaGallery
    ui_mod.Label = _Label

    app_commands_mod.Group = _Group
    app_commands_mod.Choice = _Choice
    app_commands_mod.describe = _noop_decorator
    app_commands_mod.choices = _noop_decorator
    app_commands_mod.autocomplete = _noop_decorator

    commands_mod.Cog = _Cog
    commands_mod.Bot = MagicMock

    discord_mod.ui = ui_mod
    discord_mod.app_commands = app_commands_mod
    discord_mod.ext = ext_mod
    ext_mod.commands = commands_mod

    sys.modules["discord"] = discord_mod
    sys.modules["discord.ui"] = ui_mod
    sys.modules["discord.app_commands"] = app_commands_mod
    sys.modules["discord.ext"] = ext_mod
    sys.modules["discord.ext.commands"] = commands_mod

    # Locales stub backed by real JSON files
    locales_mod = types.ModuleType("locales")
    _cache = {}
    for lang in ("en", "de", "pl", "it"):
        with open(REPO_ROOT / "locales" / f"{lang}.json", "r", encoding="utf-8") as f:
            _cache[lang] = json.load(f)

    def _get_string(key: str, lang: str = "en", **kwargs):
        node = _cache.get(lang, _cache["en"])
        for part in key.split("."):
            if isinstance(node, dict) and part in node:
                node = node[part]
            else:
                return key
        return node.format(**kwargs) if isinstance(node, str) and kwargs else node

    async def _resolve_locale(interaction):
        return "en"

    locales_mod.get_string = _get_string
    locales_mod.resolve_locale = _resolve_locale
    sys.modules["locales"] = locales_mod

    # pebble_utils stub
    pu_mod = types.ModuleType("pebble_utils")
    pu_mod.register_dashboard_button = lambda cls: cls
    pu_mod.unregister_dashboard_button = lambda cls: None
    sys.modules["pebble_utils"] = pu_mod

    # ui_templates stub
    ut_mod = types.ModuleType("ui_templates")

    class _Template:
        def error(self, title="", message=""):
            return {"type": "error", "title": title, "message": message}

        def warning(self, title="", message=""):
            return {"type": "warning", "title": title, "message": message}

        def success(self, title="", message=""):
            return {"type": "success", "title": title, "message": message}

        def message(self, title="", message=""):
            return {"type": "message", "title": title, "message": message}

    ut_mod.template = _Template()
    sys.modules["ui_templates"] = ut_mod


_install_discord_stubs()

import discord  # noqa: E402

if not hasattr(discord, "File"):
    class _FallbackFile:
        def __init__(self, fp, filename="file.png"):
            self.fp = fp
            self.filename = filename
    discord.File = _FallbackFile

if not hasattr(discord, "MediaGalleryItem"):
    class _FallbackMediaGalleryItem:
        def __init__(self, media=""):
            self.media = media
    discord.MediaGalleryItem = _FallbackMediaGalleryItem

if not hasattr(discord.ui, "MediaGallery"):
    class _FallbackMediaGallery:
        def __init__(self, *items):
            self.items = list(items)
            self.children = list(items)
    discord.ui.MediaGallery = _FallbackMediaGallery

if not hasattr(discord.ui, "Label"):
    class _FallbackLabel:
        def __init__(self, text="", component=None):
            self.text = text
            self.component = component
    discord.ui.Label = _FallbackLabel

import role_panels  # noqa: E402


class _FakeRole:
    def __init__(self, role_id: int, name: str, position: int = 5, managed: bool = False, guild_id: int = 100):
        self.id = role_id
        self.name = name
        self.position = position
        self.managed = managed
        self.mention = f"<@&{role_id}>"
        self.guild = types.SimpleNamespace(id=guild_id, owner_id=999)

    def is_default(self):
        return self.id == self.guild.id

    def __ge__(self, other):
        return self.position >= other.position

    def __gt__(self, other):
        return self.position > other.position

    def __le__(self, other):
        return self.position <= other.position

    def __lt__(self, other):
        return self.position < other.position


class _FakeServerSettings:
    def __init__(self, initial=None):
        self._data = dict(initial or {"language": "en", "autorole": {}, "role_panels": {}})

    async def get_settings(self, guild_id: int):
        return self._data

    async def update_settings(self, guild_id: int, new_settings: dict):
        self._data = new_settings


def _walk_components(node):
    """Yield every component in a LayoutView tree."""
    yield node
    children = getattr(node, "children", None)
    if children is None:
        children = [
            item
            for item in getattr(node, "args", ())
            if not isinstance(item, (str, bytes, int, float, bool, type(None)))
        ]
    for child in children:
        yield from _walk_components(child)
    acc = getattr(node, "accessory", None)
    if acc is None:
        acc = getattr(node, "kwargs", {}).get("accessory") if isinstance(getattr(node, "kwargs", None), dict) else None
    if acc is not None:
        yield from _walk_components(acc)


def _count_components(view) -> int:
    # Exclude the root LayoutView itself
    return sum(1 for _ in _walk_components(view)) - 1


def _make_interaction(user, channel=None):
    inter = MagicMock()
    inter.user = user
    inter.channel = channel
    inter.response = MagicMock()
    inter.response.edit_message = AsyncMock()
    inter.response.send_message = AsyncMock()
    inter.response.send_modal = AsyncMock()
    inter.response.defer = AsyncMock()
    inter.followup = MagicMock()
    inter.followup.send = AsyncMock()
    return inter


def _make_json_get_string():
    cache = {}
    for lang in ("en", "de", "pl", "it"):
        with open(REPO_ROOT / "locales" / f"{lang}.json", "r", encoding="utf-8") as f:
            cache[lang] = json.load(f)

    def _get_string(key: str, lang: str = "en", **kwargs):
        node = cache.get(lang, cache["en"])
        for part in key.split("."):
            if isinstance(node, dict) and part in node:
                node = node[part]
            else:
                return key
        return node.format(**kwargs) if isinstance(node, str) and kwargs else node

    return _get_string


_REAL_GET_STRING = _make_json_get_string()


class TestRolePanelsDashboardBuilder(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patcher = patch.object(role_panels, "get_string", _REAL_GET_STRING)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.settings = _FakeServerSettings()
        self.bot = MagicMock()
        self.bot.server_settings = self.settings

        self.role_pronouns = _FakeRole(201, "He/Him", position=5)
        self.role_ping = _FakeRole(202, "Announcements", position=6)
        self.role_high = _FakeRole(203, "Admin", position=50)
        self.role_verified = _FakeRole(204, "Verified", position=3)
        self.role_muted = _FakeRole(205, "Muted", position=2)

        self.bot_top = _FakeRole(900, "NiteBot", position=20)
        self.user_top = _FakeRole(901, "Owner", position=30)

        self.channel = MagicMock()
        self.channel.id = 555
        self.channel.mention = "<#555>"
        self.sent_msg = MagicMock()
        self.sent_msg.id = 777
        self.sent_msg.edit = AsyncMock()
        self.channel.send = AsyncMock(return_value=self.sent_msg)
        self.channel.fetch_message = AsyncMock(return_value=self.sent_msg)

        self.roles_map = {
            r.id: r
            for r in (
                self.role_pronouns,
                self.role_ping,
                self.role_high,
                self.role_verified,
                self.role_muted,
            )
        }
        self.guild = MagicMock()
        self.guild.id = 100
        self.guild.owner_id = 999
        self.guild.me = types.SimpleNamespace(top_role=self.bot_top)
        self.guild.get_role = lambda rid: self.roles_map.get(int(rid))
        self.guild.get_channel = lambda cid: self.channel if int(cid) == 555 else None

        self.user = MagicMock()
        self.user.id = 42
        self.user.top_role = self.user_top
        self.user.guild_permissions = types.SimpleNamespace(manage_guild=True, manage_roles=True)

    async def test_full_zero_id_panel_builder_flow(self):
        view = role_panels.RolesDashboardView(
            self.bot, self.settings, self.guild, self.user, tab="panels", from_dashboard=True
        )
        await view.build()

        # Empty state: under 40 components and shows Back button
        self.assertLessEqual(_count_components(view), 40)
        buttons = [c for c in _walk_components(view) if isinstance(c, discord.ui.Button)]
        self.assertTrue(any(b.label == "Back" for b in buttons))
        create_btn = next(b for b in buttons if b.label == "Create Panel")

        # 1. Create a panel via modal
        inter = _make_interaction(self.user, self.channel)
        await create_btn.callback(inter)
        inter.response.send_modal.assert_awaited_once()
        create_modal = inter.response.send_modal.call_args.args[0]
        create_modal.title_input.value = "Pronouns"
        create_modal.desc_input.value = "Pick your pronouns"
        create_modal.footer_input.value = "Optional footer"
        await create_modal.on_submit(_make_interaction(self.user, self.channel))

        self.assertIsNotNone(view.selected_panel_id)
        pid = view.selected_panel_id
        self.assertIn(pid, self.settings._data["role_panels"])
        self.assertEqual(self.settings._data["role_panels"][pid]["title"], "Pronouns")

        # Verify panel dropdown shows human title, not raw hex ID
        selects = [c for c in _walk_components(view) if isinstance(c, discord.ui.Select)]
        panel_select = selects[0]
        self.assertEqual(panel_select.options[0].label, "Pronouns (0 roles)")
        self.assertEqual(panel_select.options[0].value, pid)
        self.assertLessEqual(_count_components(view), 40)

        # 2. Switch selection mode to single
        mode_select = selects[1]
        mode_select.values = ["single"]
        await mode_select.callback(_make_interaction(self.user, self.channel))
        self.assertEqual(self.settings._data["role_panels"][pid]["mode"], "single")

        # 3. Add a role above bot hierarchy -> rejected
        role_selects = [c for c in _walk_components(view) if isinstance(c, discord.ui.RoleSelect)]
        add_role_sel = role_selects[0]
        add_role_sel.values = [self.role_high]
        err_inter = _make_interaction(self.user, self.channel)
        await add_role_sel.callback(err_inter)
        err_inter.response.send_message.assert_awaited_once()
        self.assertEqual(len(self.settings._data["role_panels"][pid]["roles"]), 0)

        # 4. Add a valid role -> succeeds
        add_role_sel.values = [self.role_pronouns]
        await add_role_sel.callback(_make_interaction(self.user, self.channel))
        self.assertEqual(len(self.settings._data["role_panels"][pid]["roles"]), 1)
        self.assertLessEqual(_count_components(view), 40)

        # 5. Open Role Gates sub-view and set required + blocked roles
        buttons = [c for c in _walk_components(view) if isinstance(c, discord.ui.Button)]
        gates_btn = next(b for b in buttons if b.label == "Role Gates")
        await gates_btn.callback(_make_interaction(self.user, self.channel))
        self.assertEqual(view.active_tab, "panel_gates")
        self.assertLessEqual(_count_components(view), 40)

        gate_selects = [c for c in _walk_components(view) if isinstance(c, discord.ui.RoleSelect)]
        gate_selects[0].values = [self.role_verified]
        await gate_selects[0].callback(_make_interaction(self.user, self.channel))
        self.assertEqual(self.settings._data["role_panels"][pid]["required_role_id"], 204)

        gate_selects = [c for c in _walk_components(view) if isinstance(c, discord.ui.RoleSelect)]
        gate_selects[1].values = [self.role_muted]
        await gate_selects[1].callback(_make_interaction(self.user, self.channel))
        self.assertEqual(self.settings._data["role_panels"][pid]["blocked_role_id"], 205)

        # Back to Panel
        buttons = [c for c in _walk_components(view) if isinstance(c, discord.ui.Button)]
        back_panel_btn = next(b for b in buttons if b.label == "Back to Panel")
        await back_panel_btn.callback(_make_interaction(self.user, self.channel))
        self.assertEqual(view.active_tab, "panels")

        # 6. Select channel and Post Panel, then Update Panel
        ch_select = next(c for c in _walk_components(view) if isinstance(c, discord.ui.ChannelSelect))
        ch_select.values = [self.channel]
        await ch_select.callback(_make_interaction(self.user, self.channel))
        self.assertEqual(view._target_channel_id, 555)

        buttons = [c for c in _walk_components(view) if isinstance(c, discord.ui.Button)]
        post_btn = next(b for b in buttons if b.label == "Post / Update Panel")
        post_inter = _make_interaction(self.user, self.channel)
        await post_btn.callback(post_inter)
        self.channel.send.assert_awaited_once()
        post_inter.followup.send.assert_awaited_once()
        self.assertEqual(self.settings._data["role_panels"][pid]["message_id"], 777)

        # Second click updates existing message
        buttons = [c for c in _walk_components(view) if isinstance(c, discord.ui.Button)]
        post_btn = next(b for b in buttons if b.label == "Post / Update Panel")
        await post_btn.callback(_make_interaction(self.user, self.channel))
        self.sent_msg.edit.assert_awaited_once()

        # 7. Remove role via Remove Role dropdown
        selects = [c for c in _walk_components(view) if isinstance(c, discord.ui.Select)]
        rem_select = selects[2]
        self.assertEqual(rem_select.options[0].label, "@He/Him")
        rem_select.values = ["201"]
        await rem_select.callback(_make_interaction(self.user, self.channel))
        self.assertEqual(len(self.settings._data["role_panels"][pid]["roles"]), 0)

        # 8. Delete panel
        buttons = [c for c in _walk_components(view) if isinstance(c, discord.ui.Button)]
        del_btn = next(b for b in buttons if b.label == "Delete Panel")
        await del_btn.callback(_make_interaction(self.user, self.channel))
        self.assertNotIn(pid, self.settings._data["role_panels"])
        self.assertIsNone(view.selected_panel_id)

    async def test_panel_autocomplete_human_labels(self):
        self.settings._data["role_panels"] = {
            "a1b2c3d4": {"id": "a1b2c3d4", "title": "Pronouns", "roles": [{"role_id": 1}, {"role_id": 2}]},
            "e5f60708": {"id": "e5f60708", "title": "Colors", "roles": [{"role_id": 3}]},
        }
        cog = role_panels.RolePanels(self.bot)
        inter = MagicMock()
        inter.guild = self.guild

        all_choices = await cog._panel_autocomplete(inter, "")
        self.assertEqual(len(all_choices), 2)
        self.assertEqual(all_choices[0].name, "Pronouns (2 roles)")
        self.assertEqual(all_choices[0].value, "a1b2c3d4")
        self.assertEqual(all_choices[1].name, "Colors (1 role)")

        filtered = await cog._panel_autocomplete(inter, "col")
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0].value, "e5f60708")

    def test_locales_parity_ast_and_zero_embed(self):
        src = (REPO_ROOT / "role_panels.py").read_text(encoding="utf-8")
        ast.parse(src)
        self.assertNotIn("discord.Embed(", src)

        def _flatten(d, prefix=""):
            out = set()
            for k, v in d.items():
                full = f"{prefix}.{k}" if prefix else k
                if isinstance(v, dict):
                    out |= _flatten(v, full)
                else:
                    out.add(full)
            return out

        loaded = {}
        for lang in ("en", "de", "pl", "it"):
            with open(REPO_ROOT / "locales" / f"{lang}.json", "r", encoding="utf-8") as f:
                data = json.load(f)
            loaded[lang] = _flatten(data["role_panels"], "role_panels") | _flatten(data["autorole"], "autorole")

        self.assertEqual(loaded["en"], loaded["de"])
        self.assertEqual(loaded["en"], loaded["pl"])
        self.assertEqual(loaded["en"], loaded["it"])

    def test_modal_titles_and_labels_short_across_en_de_pl(self):
        for lang in ("en", "de", "pl", "it"):
            with open(REPO_ROOT / "locales" / f"{lang}.json", "r", encoding="utf-8") as f:
                data = json.load(f)
            for section in ("autorole", "role_panels"):
                for k, v in data[section]["dashboard"].items():
                    if k.startswith("modal_") and (k.endswith("_title") or k.endswith("_label")):
                        self.assertLessEqual(
                            len(v),
                            32,
                            f"{lang}.{section}.dashboard.{k} exceeds 32 chars ({len(v)}): {v!r}",
                        )

    async def test_allowed_mentions_none_and_color_swatch_post_update(self):
        self.settings._data["role_panels"] = {
            "p1": {
                "id": "p1",
                "title": "Colors",
                "description": "Pick a color",
                "mode": "single",
                "accent_color": "#5865F2",
                "color_panel": False,
                "channel_id": 555,
                "message_id": None,
                "roles": [
                    {"role_id": 201, "label": "He/Him", "style": "secondary", "description": ""},
                ],
            }
        }
        view = role_panels.RolesDashboardView(
            self.bot, self.settings, self.guild, self.user, tab="panels", selected_panel_id="p1", from_dashboard=True
        )
        await view.build()
        self.assertLessEqual(_count_components(view), 35)

        # Edit role description & style via Edit Role dropdown -> _EditRoleEntryModal
        selects = [c for c in _walk_components(view) if isinstance(c, discord.ui.Select)]
        edit_role_sel = next(s for s in selects if "label or description" in s.placeholder)
        edit_role_sel.values = ["201"]
        edit_inter = _make_interaction(self.user, self.channel)
        await edit_role_sel.callback(edit_inter)
        edit_inter.response.send_modal.assert_awaited_once()
        role_modal = edit_inter.response.send_modal.call_args.args[0]
        self.assertIsInstance(role_modal, role_panels._EditRoleEntryModal)
        role_modal.label_input.value = "Pronouns: He/Him"
        role_modal.desc_input.value = "Masculine pronouns"
        if role_modal.style_select is not None:
            role_modal.style_select.values = ["success"]
        await role_modal.on_submit(_make_interaction(self.user, self.channel))

        saved_role = self.settings._data["role_panels"]["p1"]["roles"][0]
        self.assertEqual(saved_role["label"], "Pronouns: He/Him")
        self.assertEqual(saved_role["description"], "Masculine pronouns")
        self.assertEqual(saved_role["style"], "success")

        # Open Style & Color sub-tab
        buttons = [c for c in _walk_components(view) if isinstance(c, discord.ui.Button)]
        style_btn = next(b for b in buttons if b.label == "Style & Color")
        await style_btn.callback(_make_interaction(self.user, self.channel))
        self.assertEqual(view.active_tab, "panel_style")
        self.assertLessEqual(_count_components(view), 35)

        # Pick Emerald preset
        style_selects = [c for c in _walk_components(view) if isinstance(c, discord.ui.Select)]
        color_sel = style_selects[0]
        color_sel.values = ["#2ECC71"]
        await color_sel.callback(_make_interaction(self.user, self.channel))
        self.assertEqual(self.settings._data["role_panels"]["p1"]["accent_color"], "#2ECC71")

        # Pick Custom Hex... -> opens _PanelCustomColorModal
        style_selects = [c for c in _walk_components(view) if isinstance(c, discord.ui.Select)]
        color_sel = style_selects[0]
        color_sel.values = ["__custom__"]
        custom_inter = _make_interaction(self.user, self.channel)
        await color_sel.callback(custom_inter)
        custom_inter.response.send_modal.assert_awaited_once()
        custom_modal = custom_inter.response.send_modal.call_args.args[0]
        custom_modal.color_input.value = "#ABCDEF"
        await custom_modal.on_submit(_make_interaction(self.user, self.channel))
        self.assertEqual(self.settings._data["role_panels"]["p1"]["accent_color"], "#ABCDEF")

        # Toggle Color Swatch Image ON
        style_buttons = [c for c in _walk_components(view) if isinstance(c, discord.ui.Button)]
        off_btn = [b for b in style_buttons if b.label == "OFF"][-1]
        await off_btn.callback(_make_interaction(self.user, self.channel))
        self.assertTrue(self.settings._data["role_panels"]["p1"]["color_panel"])

        # Back to Panel and Post -> verify AllowedMentions.none() and file attachment
        style_buttons = [c for c in _walk_components(view) if isinstance(c, discord.ui.Button)]
        back_btn = next(b for b in style_buttons if b.label == "Back to Panel")
        await back_btn.callback(_make_interaction(self.user, self.channel))

        fake_png = b"\x89PNG\r\n\x1a\nFAKE"
        with patch.object(role_panels, "generate_color_panel_image", AsyncMock(return_value=fake_png)):
            buttons = [c for c in _walk_components(view) if isinstance(c, discord.ui.Button)]
            post_btn = next(b for b in buttons if b.label == "Post / Update Panel")
            await post_btn.callback(_make_interaction(self.user, self.channel))

            self.channel.send.assert_awaited_once()
            send_kwargs = self.channel.send.call_args.kwargs
            self.assertIn("allowed_mentions", send_kwargs)
            am = send_kwargs["allowed_mentions"]
            if hasattr(am, "kwargs"):
                self.assertEqual(am.kwargs.get("roles"), False)
            else:
                self.assertEqual(am, discord.AllowedMentions.none())
            self.assertIn("file", send_kwargs)
            self.assertEqual(send_kwargs["file"].filename, "color_panel.png")

            # Second click updates existing message with attachments + AllowedMentions.none()
            buttons = [c for c in _walk_components(view) if isinstance(c, discord.ui.Button)]
            post_btn = next(b for b in buttons if b.label == "Post / Update Panel")
            await post_btn.callback(_make_interaction(self.user, self.channel))

            self.sent_msg.edit.assert_awaited_once()
            edit_kwargs = self.sent_msg.edit.call_args.kwargs
            self.assertIn("allowed_mentions", edit_kwargs)
            eam = edit_kwargs["allowed_mentions"]
            if hasattr(eam, "kwargs"):
                self.assertEqual(eam.kwargs.get("roles"), False)
            else:
                self.assertEqual(eam, discord.AllowedMentions.none())
            self.assertIn("attachments", edit_kwargs)
            self.assertEqual(edit_kwargs["attachments"][0].filename, "color_panel.png")

    def test_render_color_panel_html_and_media_gallery(self):
        # 1-col (<=4), HTML escaping, Default swatch for #000000
        html_1 = role_panels.render_color_panel_html(
            "Colors <Test>",
            [
                {"name": "Red & <Bold>", "hex": "#E74C3C", "description": "Hot <script>"},
                {"name": "Plain", "hex": "#000000", "description": ""},
            ],
        )
        self.assertIn("width: 280px;", html_1)
        self.assertIn("repeat(1, minmax(0, 1fr))", html_1)
        self.assertIn("Colors &lt;Test&gt;", html_1)
        self.assertIn("Red &amp; &lt;Bold&gt;", html_1)
        self.assertIn("Hot &lt;script&gt;", html_1)
        self.assertIn("#E74C3C", html_1)
        self.assertIn("231, 76, 60", html_1)
        self.assertIn("Default", html_1)
        self.assertIn("#99AAB5", html_1)

        # 2-col (5..12)
        rows_6 = [{"name": f"R{i}", "hex": "#5865F2", "description": ""} for i in range(6)]
        html_2 = role_panels.render_color_panel_html("Six", rows_6)
        self.assertIn("width: 640px;", html_2)
        self.assertIn("repeat(2, minmax(0, 1fr))", html_2)

        # 3-col (13+)
        rows_14 = [{"name": f"R{i}", "hex": "#2ECC71", "description": ""} for i in range(14)]
        html_3 = role_panels.render_color_panel_html("Fourteen", rows_14)
        self.assertIn("width: 840px;", html_3)
        self.assertIn("repeat(3, minmax(0, 1fr))", html_3)

        # build_role_panel_view with has_color_image=True includes MediaGallery
        panel = {
            "id": "p2",
            "title": "Swatches",
            "roles": [{"role_id": 201, "label": "He/Him", "style": "secondary", "description": ""}],
        }
        v_img = role_panels.build_role_panel_view(panel, self.guild, "en", has_color_image=True)
        galleries = [c for c in _walk_components(v_img) if isinstance(c, discord.ui.MediaGallery)]
        self.assertEqual(len(galleries), 1)
        self.assertEqual(galleries[0].items[0].media, "attachment://color_panel.png")
        # No redundant raw role list when no role has a description
        texts = [c.content for c in _walk_components(v_img) if isinstance(c, discord.ui.TextDisplay)]
        self.assertFalse(any("<@&201>" in t for t in texts))

        # With description, shows • <@&201> — desc
        panel["roles"][0]["description"] = "Nice description"
        v_desc = role_panels.build_role_panel_view(panel, self.guild, "en", has_color_image=False)
        texts_desc = [c.content for c in _walk_components(v_desc) if isinstance(c, discord.ui.TextDisplay)]
        self.assertTrue(any("• <@&201> — Nice description" in t for t in texts_desc))


if __name__ == "__main__":
    unittest.main()
