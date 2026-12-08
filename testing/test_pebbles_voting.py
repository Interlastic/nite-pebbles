# nite-pebbles/testing/test_pebbles_voting.py
"""
Unit & integration tests for Top.gg voting perks and non-invasive vote hints.
Runs completely offline against MockAsyncPGPool and mocked VoteData / Interactions.
"""

import datetime
import json
import os
import random
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

_TEST_DIR = os.path.abspath(os.path.dirname(__file__))
_PEBBLES_DIR = os.path.abspath(os.path.join(_TEST_DIR, ".."))
_ROOT_DIR = os.path.abspath(os.path.join(_PEBBLES_DIR, ".."))

for p in [_PEBBLES_DIR, _ROOT_DIR]:
    if p not in sys.path:
        sys.path.insert(0, p)

import discord
from discord.ext import commands

from pebbles_voting import (
    PebblesVoting,
    handle_topgg_vote,
    get_earn_multiplier,
    get_shop_discount_rate,
    is_active_voter,
    maybe_get_vote_hint,
    append_vote_hint,
    reset_hint_state,
    VoteData,
    topgg,
)
from pebbles_constants import (
    STARTING_WALLET,
    DAILY_BASE,
    VOTE_INSTANT_PEBBLES,
    VOTE_EARN_MULTIPLIER,
    VOTE_SHOP_DISCOUNT_RATE,
    BUFF_VOTE_EARN_MULT,
    BUFF_VOTE_SHOP_DISCOUNT,
    calculate_discounted_price,
)
from pebbles_db import pebbles_db, MockAsyncPGPool
from pebbles_earning import PebblesEarning, CAREER_TIERS, db_adapter
from pebbles_shop import PebblesShopCog, ShopView


def _make_interaction(user_id: int = 4242, guild_id: int = 5001) -> MagicMock:
    interaction = MagicMock()
    interaction.id = 123456
    interaction.user = MagicMock(spec=discord.Member)
    interaction.user.id = user_id
    interaction.user.display_name = "VoterPenguin"
    interaction.user.mention = f"<@{user_id}>"
    interaction.user.display_avatar = MagicMock()
    interaction.user.display_avatar.url = "https://cdn.discordapp.com/avatars/4242/avatar.png"

    interaction.guild = MagicMock(spec=discord.Guild)
    interaction.guild.id = guild_id
    interaction.guild_id = guild_id
    interaction.locale = discord.Locale.american_english

    interaction._is_done = False
    interaction.response_view = None

    async def _send_message(content=None, view=None, ephemeral=False, **kwargs):
        interaction._is_done = True
        interaction.response_view = view

    async def _edit_message(content=None, view=None, **kwargs):
        interaction.response_view = view

    interaction.response = MagicMock()
    interaction.response.send_message = AsyncMock(side_effect=_send_message)
    interaction.response.edit_message = AsyncMock(side_effect=_edit_message)
    interaction.response.is_done = MagicMock(side_effect=lambda: interaction._is_done)
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock(side_effect=_send_message)
    interaction.original_response = AsyncMock(return_value=MagicMock(spec=discord.Message))
    return interaction


def _extract_view_text(view) -> str:
    parts = []
    for child in view.children:
        if hasattr(child, "content") and child.content:
            parts.append(child.content)
        if hasattr(child, "children"):
            for sub in child.children:
                if hasattr(sub, "content") and sub.content:
                    parts.append(sub.content)
    return "\n".join(parts)


class TestPebblesVoting(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        pebbles_db.set_mock_pool(MockAsyncPGPool())
        await pebbles_db.ensure_tables()
        db_adapter._memory_accounts.clear()
        db_adapter._memory_cooldowns.clear()
        db_adapter._memory_inventory.clear()
        db_adapter._memory_icebox.clear()
        reset_hint_state()

    async def test_vote_handler_grants_daily_pebbles_once_and_temporary_buffs(self):
        user_id = 9001
        now = datetime.datetime.now(datetime.timezone.utc)
        vote1 = VoteData(
            user_id="topgg-1",
            platform_id=str(user_id),
            weight=1,
            created_at=now,
            expires_at=now + datetime.timedelta(hours=12),
        )

        res1 = await handle_topgg_vote(vote1)
        self.assertTrue(res1["handled"])
        self.assertEqual(res1["pebbles_granted"], VOTE_INSTANT_PEBBLES)
        self.assertTrue(res1["buffs_granted"])

        acc = await pebbles_db.get_account(user_id)
        self.assertEqual(acc.wallet_balance, STARTING_WALLET + VOTE_INSTANT_PEBBLES)
        self.assertEqual(await get_earn_multiplier(user_id), VOTE_EARN_MULTIPLIER)
        self.assertEqual(await get_shop_discount_rate(user_id), VOTE_SHOP_DISCOUNT_RATE)
        self.assertTrue(await is_active_voter(user_id))

        # Second vote within 24 hours (e.g. 12h later) must NOT grant another 100 pebbles, but refreshes buffs
        vote2 = VoteData(
            user_id="topgg-2",
            platform_id=str(user_id),
            weight=1,
            created_at=now + datetime.timedelta(hours=12),
            expires_at=now + datetime.timedelta(hours=24),
        )
        res2 = await handle_topgg_vote(vote2)
        self.assertTrue(res2["handled"])
        self.assertEqual(res2["pebbles_granted"], 0)
        self.assertTrue(res2["buffs_granted"])

        acc2 = await pebbles_db.get_account(user_id)
        self.assertEqual(acc2.wallet_balance, STARTING_WALLET + VOTE_INSTANT_PEBBLES)

    async def test_expired_catchup_vote_does_not_activate_temporary_buffs(self):
        user_id = 9002
        past = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=20)
        expired_vote = VoteData(
            user_id="topgg-old",
            platform_id=str(user_id),
            weight=1,
            created_at=past,
            expires_at=past + datetime.timedelta(hours=12),
            is_catchup=True,
        )

        res = await handle_topgg_vote(expired_vote)
        self.assertTrue(res["handled"])
        self.assertEqual(res["pebbles_granted"], VOTE_INSTANT_PEBBLES)
        self.assertFalse(res["buffs_granted"])
        self.assertEqual(await get_earn_multiplier(user_id), 1)
        self.assertEqual(await get_shop_discount_rate(user_id), 0.0)

    async def test_vote_without_discord_id_is_safely_ignored(self):
        vote = VoteData(user_id="topgg-anon", platform_id=None)
        res = await handle_topgg_vote(vote)
        self.assertFalse(res["handled"])
        self.assertEqual(res["reason"], "no_discord_id")

    async def test_cog_registers_and_unregisters_topgg_handler(self):
        bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
        cog = PebblesVoting(bot)
        before_count = len(topgg.tracker._handlers)
        await cog.cog_load()
        self.assertEqual(len(topgg.tracker._handlers), before_count + 1)
        self.assertIn(cog._on_vote, topgg.tracker._handlers)
        await cog.cog_unload()
        self.assertEqual(len(topgg.tracker._handlers), before_count)
        self.assertNotIn(cog._on_vote, topgg.tracker._handlers)

    async def test_earn_multiplier_applies_to_earning_commands_and_expires(self):
        user_id = 9003
        bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
        bot._connection.user = MagicMock(id=123456789)
        cog = PebblesEarning(bot)

        # Grant active vote buffs
        await pebbles_db.set_active_buff(user_id, BUFF_VOTE_EARN_MULT, 3600)

        # 1. /pebbles earn daily -> 10x
        inter_daily = _make_interaction(user_id)
        await cog.daily(inter_daily)
        acc = await pebbles_db.get_account(user_id)
        expected_daily = STARTING_WALLET + (DAILY_BASE * VOTE_EARN_MULTIPLIER)
        self.assertEqual(acc.wallet_balance, expected_daily)

        # 2. /pebbles earn work -> 10x
        inter_work = _make_interaction(user_id)
        with patch("pebbles_earning.random.randint", return_value=100):
            await cog.resolve_work_shift(inter_work, inter_work.user, CAREER_TIERS[0], True, "en")
        acc = await pebbles_db.get_account(user_id)
        # base 100 * 1.25 = 125 * 10 = 1250
        self.assertEqual(acc.wallet_balance, expected_daily + 1250)

        # 3. /pebbles earn beg -> 10x
        inter_beg = _make_interaction(user_id)
        with patch("pebbles_earning.random.random", side_effect=[0.1, 0.9, 0.99]), \
             patch("pebbles_earning.random.randint", return_value=20):
            await cog.beg(inter_beg)
        acc = await pebbles_db.get_account(user_id)
        self.assertEqual(acc.wallet_balance, expected_daily + 1250 + 200)

        # 4. /pebbles earn search -> 10x
        inter_search = _make_interaction(user_id)
        loc = {"id": "rocky_beach", "name": "Rocky Shoreline", "risk": 0.0, "min": 40, "max": 40, "penalty": 0}
        with patch("pebbles_earning.random.random", side_effect=[0.5, 0.9, 0.99]), \
             patch("pebbles_earning.random.randint", return_value=40):
            await cog.resolve_search_location(inter_search, inter_search.user, loc, "en")
        acc = await pebbles_db.get_account(user_id)
        self.assertEqual(acc.wallet_balance, expected_daily + 1250 + 200 + 400)

        # 5. /pebbles earn crime -> 10x
        inter_crime = _make_interaction(user_id)
        with patch("pebbles_earning.random.random", side_effect=[0.1, 0.99]), \
             patch("pebbles_earning.random.randint", return_value=500):
            await cog.crime(inter_crime)
        acc = await pebbles_db.get_account(user_id)
        self.assertEqual(acc.wallet_balance, expected_daily + 1250 + 200 + 400 + 5000)

        # 6. Expired buff -> back to 1x
        await pebbles_db.set_active_buff(user_id, BUFF_VOTE_EARN_MULT, -10)
        self.assertEqual(await get_earn_multiplier(user_id), 1)

    async def test_shop_discount_applied_in_buy_and_shop_view(self):
        user_id = 9004
        bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
        shop_cog = PebblesShopCog(bot)

        await pebbles_db.atomic_credit_wallet(user_id, 5000)
        await pebbles_db.set_active_buff(user_id, BUFF_VOTE_SHOP_DISCOUNT, 3600)

        # Buy smooth_peb (base 1000 -> 7% off = 930)
        inter_buy = _make_interaction(user_id)
        await shop_cog.execute_buy(inter_buy, "smooth_peb", 1)
        acc = await pebbles_db.get_account(user_id)
        expected_price = calculate_discounted_price(1000, VOTE_SHOP_DISCOUNT_RATE)
        self.assertEqual(expected_price, 930)
        self.assertEqual(acc.wallet_balance, STARTING_WALLET + 5000 - 930)

        # ShopView shows discounted price and banner
        inter_shop = _make_interaction(user_id)
        await shop_cog.shop(inter_shop, "courtship")
        view_text = _extract_view_text(inter_shop.response_view)
        self.assertIn("7%", view_text)
        self.assertIn("930", view_text)

        # Expired discount -> full price
        await pebbles_db.set_active_buff(user_id, BUFF_VOTE_SHOP_DISCOUNT, -10)
        inter_buy2 = _make_interaction(user_id)
        await shop_cog.execute_buy(inter_buy2, "smooth_peb", 1)
        acc2 = await pebbles_db.get_account(user_id)
        self.assertEqual(acc2.wallet_balance, STARTING_WALLET + 5000 - 930 - 1000)

    async def test_vote_hints_frequency_cooldown_and_content(self):
        bot = MagicMock()
        bot.user = MagicMock(id=777888999)

        non_voter_id = 9005
        voter_id = 9006
        await pebbles_db.set_active_buff(voter_id, BUFF_VOTE_EARN_MULT, 3600)

        # Deterministic RNG: roll=0.10 triggers non-voter (25% > 0.10) but skips voter (5% < 0.10)
        rng_non_voter = MagicMock()
        rng_non_voter.random.return_value = 0.10
        rng_non_voter.choice.side_effect = lambda seq: seq[0]

        hint_nv = await maybe_get_vote_hint(non_voter_id, lang="en", bot=bot, rng=rng_non_voter)
        self.assertIsNotNone(hint_nv)
        self.assertIn("https://top.gg/bot/777888999/vote", hint_nv)
        self.assertIn("100", hint_nv)
        self.assertIn("10x", hint_nv)
        self.assertIn("7%", hint_nv)

        # Cooldown blocks immediate second hint for same non-voter
        hint_nv_2 = await maybe_get_vote_hint(non_voter_id, lang="en", bot=bot, rng=rng_non_voter)
        self.assertIsNone(hint_nv_2)

        # Voter does NOT get hint at 0.10 roll (5% threshold)
        hint_v_skip = await maybe_get_vote_hint(voter_id, lang="en", bot=bot, rng=rng_non_voter)
        self.assertIsNone(hint_v_skip)

        # Voter DOES get hint at 0.01 roll
        rng_voter = MagicMock()
        rng_voter.random.return_value = 0.01
        hint_v = await maybe_get_vote_hint(voter_id, lang="en", bot=bot, rng=rng_voter)
        self.assertIsNotNone(hint_v)
        self.assertIn("10x", hint_v)
        self.assertIn("7%", hint_v)

        # Cooldown blocks immediate second hint for voter
        self.assertIsNone(await maybe_get_vote_hint(voter_id, lang="en", bot=bot, rng=rng_voter))

        # append_vote_hint formats as second subtext line
        self.assertEqual(append_vote_hint("Base footer", "Vote tip"), "Base footer\n-# Vote tip")
        self.assertEqual(append_vote_hint("Base footer", None), "Base footer")

    async def test_locales_have_all_vote_keys(self):
        required_keys = {
            "earn_boost_applied",
            "shop_discount_banner",
            "shop_discount_applied",
            "buff_earn_mult_name",
            "buff_shop_discount_name",
            "hints_non_voter",
            "hint_voter_active",
            "hint_voter_thanks",
        }
        for lang in ("en", "de", "pl"):
            path = os.path.join(_PEBBLES_DIR, "locales", f"{lang}.json")
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            vote_section = data.get("pebbles", {}).get("vote", {})
            self.assertTrue(required_keys.issubset(set(vote_section.keys())), f"Missing keys in {lang}.json")
            self.assertIsInstance(vote_section["hints_non_voter"], list)
            self.assertGreaterEqual(len(vote_section["hints_non_voter"]), 1)
            for tmpl in vote_section["hints_non_voter"]:
                formatted = tmpl.format(pebbles=100, multiplier=10, discount=7, url="https://top.gg/bot/1/vote")
                self.assertIn("https://top.gg/bot/1/vote", formatted)


if __name__ == "__main__":
    unittest.main()
