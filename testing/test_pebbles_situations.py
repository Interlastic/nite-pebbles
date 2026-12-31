"""Offline coverage of situation choices, localization, and one-shot rewards."""
import json
from pathlib import Path
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch

from test_pebbles_earning import MockInteraction
from pebbles_earning import (
    ANTARCTIC_LOCATIONS, CAREER_TIERS, WORK_SITUATIONS,
    PebblesEarning, SearchLocationView, WorkMinigameView, db_adapter,
)


class TestSituations(IsolatedAsyncioTestCase):
    async def test_every_situation_is_playable_in_every_language(self):
        for lang in ("en", "de", "pl", "it"):
            for situation in WORK_SITUATIONS:
                with self.subTest(lang=lang, situation=situation):
                    interaction = MockInteraction()
                    cog = MagicMock(resolve_work_shift=AsyncMock())
                    with patch("pebbles_earning.random.choice", return_value=situation):
                        view = WorkMinigameView(cog, interaction.user, CAREER_TIERS[0], lang)
                    data = json.loads((Path(__file__).parents[1] / "locales" / f"{lang}.json").read_text(encoding="utf-8"))
                    story = data["pebbles"]["work"]["situations"][situation]
                    text = view.children[0].children[1].content
                    self.assertIn(story["prompt"], text)
                    buttons = view.children[1].children
                    self.assertEqual(len(buttons), 3)
                    self.assertEqual(len({button.label for button in buttons}), 3)
                    correct = next(button for button in buttons if button.custom_id == view.correct_id)
                    self.assertEqual(correct.label, story["options"][0])
                    self.assertTrue(all(len(button.label) <= 80 for button in buttons))
                    await correct.callback(interaction)
                    await correct.callback(interaction)
                    cog.resolve_work_shift.assert_awaited_once_with(
                        interaction, interaction.user, CAREER_TIERS[0], True, lang
                    )

    async def test_wrong_choice_and_timeout_do_not_award_success(self):
        interaction = MockInteraction()
        cog = MagicMock(resolve_work_shift=AsyncMock())
        with patch("pebbles_earning.random.choice", return_value=WORK_SITUATIONS[0]):
            view = WorkMinigameView(cog, interaction.user, CAREER_TIERS[0])
        wrong = next(button for button in view.children[1].children if button.custom_id != view.correct_id)
        await wrong.callback(interaction)
        self.assertFalse(cog.resolve_work_shift.await_args.args[3])
        with patch("pebbles_earning.random.choice", return_value=WORK_SITUATIONS[0]):
            expired = WorkMinigameView(cog, interaction.user, CAREER_TIERS[0])
        await expired.on_timeout()
        await expired.children[1].children[0].callback(interaction)
        self.assertEqual(cog.resolve_work_shift.await_count, 1)

    async def test_search_locations_are_localized_and_show_losses(self):
        self.assertEqual(len({loc["id"] for loc in ANTARCTIC_LOCATIONS}), len(ANTARCTIC_LOCATIONS))
        for lang in ("en", "de", "pl", "it"):
            for loc in ANTARCTIC_LOCATIONS:
                with self.subTest(lang=lang, location=loc["id"]):
                    self.assertLessEqual(loc["min"], loc["max"])
                    self.assertTrue(0 <= loc["risk"] <= 1)
                    data = json.loads((Path(__file__).parents[1] / "locales" / f"{lang}.json").read_text(encoding="utf-8"))
                    view = SearchLocationView(MagicMock(), MockInteraction().user, [loc], lang)
                    button = view.children[1].children[0]
                    self.assertEqual(button.label, data["pebbles"]["search"]["locations"][loc["id"]])
                    self.assertIn(f'**{loc["penalty"]}**', view.children[0].children[1].content)

    async def test_beg_story_formats_the_reward(self):
        interaction = MockInteraction()
        with (
            patch("pebbles_earning.resolve_locale", AsyncMock(return_value="en")),
            patch.object(db_adapter, "is_in_icebox", AsyncMock(return_value=(False, 0))),
            patch.object(db_adapter, "atomic_check_and_update_cooldown", AsyncMock(return_value=(True, 0))),
            patch.object(db_adapter, "get_item", AsyncMock(return_value=None)),
            patch.object(db_adapter, "atomic_credit_wallet", AsyncMock()) as credit,
            patch("pebbles_earning.random.random", side_effect=[0.1, 0.9]),
            patch("pebbles_earning.random.randint", return_value=42),
            patch("pebbles_earning.random.choice", side_effect=lambda values: values[0]),
            patch("pebbles_earning.template.success") as success,
        ):
            await PebblesEarning._handle_casual_earning(None, interaction, mode="beg")
        text = success.call_args.kwargs["message"]
        self.assertNotIn("{earned", text)
        self.assertIn("42", text)
        credit.assert_awaited_once_with(interaction.user.id, 42)

    async def test_scavenge_failure_uses_its_own_stories(self):
        interaction = MockInteraction()
        with (
            patch("pebbles_earning.resolve_locale", AsyncMock(return_value="en")),
            patch.object(db_adapter, "is_in_icebox", AsyncMock(return_value=(False, 0))),
            patch.object(db_adapter, "atomic_check_and_update_cooldown", AsyncMock(return_value=(True, 0))),
            patch("pebbles_earning.random.random", return_value=0.9),
            patch("pebbles_earning.random.choice", side_effect=lambda values: values[0]),
            patch("pebbles_earning.template.message") as message,
        ):
            await PebblesEarning._handle_casual_earning(None, interaction, mode="scavenge")
        text = message.call_args.kwargs["message"]
        self.assertIn("tide", text.lower())
