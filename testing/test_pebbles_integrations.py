"""Offline integration & rule-compliance tests for nite-pebbles core integrations."""

import ast
import json
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parent.parent

EDITED_PY_FILES = [
    "antiraid.py",
    "moderation.py",
    "moderation_logs/handlers/guild.py",
    "moderation_logs/ui.py",
    "tickets.py",
    "server_stats_ui.py",
    "fun_commands.py",
]


def _flatten_keys(obj, prefix=""):
    keys = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            full = f"{prefix}.{k}" if prefix else k
            if isinstance(v, dict):
                keys |= _flatten_keys(v, full)
            else:
                keys.add(full)
    return keys


class TestPebblesIntegrations(unittest.TestCase):
    def test_ast_syntax_all_edited_files(self):
        for rel in EDITED_PY_FILES:
            path = ROOT / rel
            source = path.read_text(encoding="utf-8")
            ast.parse(source, filename=rel)

    def test_locales_valid_json_and_100_percent_parity(self):
        locales = {}
        for lang in ("en", "de", "pl"):
            path = ROOT / "locales" / f"{lang}.json"
            data = json.loads(path.read_text(encoding="utf-8"))
            locales[lang] = _flatten_keys(data)

        self.assertEqual(locales["en"], locales["de"], "EN and DE locale keys differ")
        self.assertEqual(locales["en"], locales["pl"], "EN and PL locale keys differ")

    def test_zero_discord_embeds(self):
        for rel in EDITED_PY_FILES:
            source = (ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("discord.Embed", source, f"discord.Embed found in {rel}")

    def test_moderation_logs_typo_fixed(self):
        guild_src = (ROOT / "moderation_logs" / "handlers" / "guild.py").read_text(encoding="utf-8")
        self.assertNotIn("intergration_add", guild_src)
        self.assertIn('"integration_add"', guild_src)
        self.assertNotIn('"**No Reason**"', guild_src)

        ui_src = (ROOT / "moderation_logs" / "ui.py").read_text(encoding="utf-8")
        self.assertNotIn('"This menu is not for you."', ui_src)
        self.assertNotIn("You do not have the required permissions", ui_src)

    def test_antiraid_settings_dashboard_and_logging(self):
        src = (ROOT / "antiraid.py").read_text(encoding="utf-8")
        self.assertIn("class AntiRaidDashboardView(discord.ui.LayoutView):", src)
        self.assertIn("class AntiRaidDashButton(discord.ui.Button):", src)
        self.assertIn("register_dashboard_button(AntiRaidDashButton)", src)
        self.assertIn("_mod_send_log_message(", src)
        self.assertIn("def _register_antiraid_settings()", src)

        # Ensure all 20 DEFAULT_ANTIRAID_CONFIG keys are referenced in _register_antiraid_settings
        reg_section = src.split("def _register_antiraid_settings()")[1]
        expected_keys = [
            "enabled",
            "log_channel_id",
            "phishing_enabled",
            "redirect_check_enabled",
            "duplicate_raid_enabled",
            "duplicate_window_seconds",
            "duplicate_channel_threshold",
            "burst_enabled",
            "burst_window_seconds",
            "burst_message_threshold",
            "burst_url_threshold",
            "burst_attachment_threshold",
            "burst_mention_threshold",
            "max_action",
            "phishing_min_action",
            "raid_min_action",
            "burst_min_action",
            "timeout_duration_seconds",
            "exempt_role_ids",
            "exempt_channel_ids",
        ]
        for key in expected_keys:
            self.assertIn(key, reg_section, f"antiraid.{key} missing from registration")

        self.assertIn('name="settings"', src)
        self.assertIn("template.populate_panel(", src)
        self.assertIn("discord.ui.Section(", src)
        self.assertIn("discord.ui.ChannelSelect(", src)
        self.assertIn("discord.ui.RoleSelect(", src)
        self.assertIn("discord.ui.Select(", src)

        for lang in ("de", "pl"):
            cmd_data = json.loads((ROOT / "locales" / "commands" / f"{lang}.json").read_text(encoding="utf-8"))
            self.assertIn("antiraid settings", cmd_data, f"antiraid settings missing in commands/{lang}.json")

    def test_moderation_dashboard_settings_and_error_handling(self):
        src = (ROOT / "moderation.py").read_text(encoding="utf-8")
        self.assertIn("class ModerationDashboardView(ui.LayoutView):", src)
        self.assertIn("ModerationSettingsView = ModerationDashboardView", src)
        self.assertIn("class ModerationDashButton(ui.Button):", src)
        self.assertIn("register_dashboard_button(ModerationDashButton)", src)
        self.assertIn("template.populate_panel(", src)
        self.assertIn("ui.Section(", src)
        self.assertIn("LoggingConfigView", src)
        for key in (
            "moderation_dm_message",
            "ban_enabled",
            "softban_enabled",
            "unban_enabled",
            "kick_enabled",
            "timeout_enabled",
            "untimeout_enabled",
        ):
            self.assertIn(f'"{key}"', src, f"{key} missing in moderation.py")
        self.assertNotIn('"This menu is not for you."', src)
        self.assertNotIn('"No banned users found."', src)
        self.assertNotIn('"Could not find a banned user with that name."', src)

    def test_tickets_moderation_logs_lifecycle_hooks(self):
        src = (ROOT / "tickets.py").read_text(encoding="utf-8")
        self.assertIn("async def _emit_ticket_mod_log(", src)
        for key in (
            "tickets.mod_log.opened",
            "tickets.mod_log.claimed",
            "tickets.mod_log.closed",
            "tickets.mod_log.transferred",
        ):
            self.assertIn(f'"{key}"', src, f"Missing lifecycle emission: {key}")

    def test_server_stats_ui_localized(self):
        src = (ROOT / "server_stats_ui.py").read_text(encoding="utf-8")
        self.assertNotIn('"This menu is not for you."', src)
        self.assertNotIn("You do not have the required permissions", src)
        self.assertNotIn('placeholder="Select a channel to track"', src)
        self.assertNotIn('placeholder="{members} Members"', src)

    def test_fun_commands_compliance(self):
        src = (ROOT / "fun_commands.py").read_text(encoding="utf-8")
        self.assertNotIn("json.dump(", src, "fun_commands.py must not write JSON")
        self.assertEqual(
            re.findall(r"class\s+\w+\(discord\.ui\.View\)", src),
            [],
            "Legacy discord.ui.View classes remain in fun_commands.py",
        )
        emoji_re = re.compile(
            r"[\U0001F300-\U0001FAFF\u2600-\u27BF\u2300-\u23FF\u2B50\u203C\u2049\u25AA-\u25FE\u2934-\u2935\u3030\u303D\u3297\u3299\uFE0F]"
        )
        self.assertEqual(
            emoji_re.findall(src),
            [],
            "Standard Unicode emojis found in fun_commands.py",
        )
        self.assertIn("core.db_manager", src)
        self.assertNotIn('"Error generating ASCII."', src)


if __name__ == "__main__":
    unittest.main()
