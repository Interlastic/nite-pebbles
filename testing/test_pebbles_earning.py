# nite-pebbles/testing/test_pebbles_earning.py
"""
Comprehensive automated unit and integration tests for pebbles_earning.py.
Verifies all 8 earning loops (/daily, /work, /beg, /scavenge, /search, /forage, /crime, /fish, /dig),
cooldown enforcement, streak calculations, career ladders, gathering tool durability,
Icebox jail penalties, and server-level economy toggle gating.

Runs completely offline without live Discord tokens or live PostgreSQL database.
"""

import asyncio
import datetime
import math
import os
import sys
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

# Ensure paths
_TEST_DIR = os.path.abspath(os.path.dirname(__file__))
_PEBBLES_DIR = os.path.abspath(os.path.join(_TEST_DIR, ".."))
_ROOT_DIR = os.path.abspath(os.path.join(_PEBBLES_DIR, ".."))

for p in [_PEBBLES_DIR, _ROOT_DIR]:
    if p not in sys.path:
        sys.path.insert(0, p)

import discord
from discord import app_commands
from discord.ext import commands

from pebbles_constants import (
    STARTING_WALLET,
    COOLDOWN_DAILY,
    COOLDOWN_WORK,
    COOLDOWN_BEG,
    COOLDOWN_SEARCH,
    COOLDOWN_CRIME,
    DAILY_BASE,
    DAILY_STREAK_INCREMENT,
    calculate_daily_payout,
)
from pebbles_db import pebbles_db
from pebbles_earning import (
    PebblesEarning,
    CAREER_TIERS,
    CAREER_BY_ID,
    get_career_for_shifts,
    FISH_LOOT_TABLE,
    DIG_LOOT_TABLE,
    ANTARCTIC_LOCATIONS,
    db_adapter,
)


class MockInteraction:
    """Mock discord.Interaction supporting Components V2 responses and followups."""

    def __init__(self, user_id: int = 1001, guild_id: int = 5001, user_name: str = "TestPenguin"):
        self.id = 999999
        self.user = MagicMock(spec=discord.Member)
        self.user.id = user_id
        self.user.display_name = user_name
        self.user.mention = f"<@{user_id}>"
        self.user.display_avatar = MagicMock()
        self.user.display_avatar.url = "https://cdn.discordapp.com/avatars/1001/avatar.png"

        self.guild = MagicMock(spec=discord.Guild)
        self.guild.id = guild_id
        self.guild_id = guild_id
        self.locale = discord.Locale.american_english
        self.client = MagicMock(spec=commands.Bot)

        self.response = MagicMock()
        self.response_message = None
        self.response_view = None
        self.response_ephemeral = False
        self._is_done = False

        async def _send_message(content=None, view=None, ephemeral=False, **kwargs):
            self._is_done = True
            self.response_message = content
            self.response_view = view
            self.response_ephemeral = ephemeral

        async def _edit_message(content=None, view=None, **kwargs):
            self.response_message = content
            self.response_view = view

        async def _defer(ephemeral=False, **kwargs):
            self._is_done = True

        self.response.send_message = AsyncMock(side_effect=_send_message)
        self.response.edit_message = AsyncMock(side_effect=_edit_message)
        self.response.defer = AsyncMock(side_effect=_defer)
        self.response.is_done = MagicMock(side_effect=lambda: self._is_done)

        self.followup = MagicMock()
        self.followup.send = AsyncMock(side_effect=_send_message)

    async def original_response(self):
        msg = MagicMock(spec=discord.Message)
        msg.edit = AsyncMock()
        return msg


class TestPebblesEarning(unittest.IsolatedAsyncioTestCase):
    """Test suite covering all earning mechanics, cooldowns, and tool durability."""

    async def asyncSetUp(self):
        # Reset DB tables & mock state
        from pebbles_db import MockAsyncPGPool
        pebbles_db.set_mock_pool(MockAsyncPGPool())
        await pebbles_db.ensure_tables()
        db_adapter._memory_accounts.clear()
        db_adapter._memory_cooldowns.clear()
        db_adapter._memory_inventory.clear()
        db_adapter._memory_icebox.clear()
        self.bot = commands.Bot(command_prefix="!", intents=discord.Intents.default())
        self.cog = PebblesEarning(self.bot)
        await self.bot.add_cog(self.cog)
        self.base_user_id = 200000 + int(time.time() * 1000 % 1000000)

    # --------------------------------------------------------------------------
    # 1. Cog Loading & Registration
    # --------------------------------------------------------------------------
    async def test_subcommand_registration(self):
        """Verify all 9 subcommands attach to /pebbles earn subgroup."""
        group = self.bot.tree.get_command("pebbles")
        self.assertIsNotNone(group)
        earn_group = group.get_command("earn")
        self.assertIsNotNone(earn_group, "Subgroup 'earn' missing from /pebbles group")
        subcommand_names = {c.name for c in earn_group.commands}
        required_cmds = {"daily", "work", "beg", "scavenge", "search", "forage", "crime", "fish", "dig"}
        for cmd in required_cmds:
            self.assertIn(cmd, subcommand_names, f"Subcommand {cmd} missing from /pebbles earn subgroup")

    # --------------------------------------------------------------------------
    # 2. Daily Ration & Streak Mechanics
    # --------------------------------------------------------------------------
    async def test_daily_first_claim(self):
        """First daily claim initializes streak=1 and credits 1,000 pebbles."""
        uid = self.base_user_id + 1
        interaction = MockInteraction(user_id=uid)
        await self.cog.daily(interaction)

        self.assertTrue(interaction.response.send_message.called)
        acc = await pebbles_db.get_account(uid)
        self.assertEqual(acc.daily_streak, 1)
        self.assertEqual(acc.wallet_balance, STARTING_WALLET + 1000)

    async def test_daily_cooldown_enforcement(self):
        """Consecutive daily claims within 24 hours are blocked by cooldown."""
        uid = self.base_user_id + 2
        interaction1 = MockInteraction(user_id=uid)
        await self.cog.daily(interaction1)

        interaction2 = MockInteraction(user_id=uid)
        await self.cog.daily(interaction2)

        # Second call should be ephemeral cooldown warning
        self.assertTrue(interaction2.response_ephemeral)
        acc = await pebbles_db.get_account(uid)
        self.assertEqual(acc.daily_streak, 1)
        self.assertEqual(acc.wallet_balance, STARTING_WALLET + 1000)

    async def test_daily_streak_progression(self):
        """Claiming within the 24-48h window increments streak and scales reward."""
        uid = self.base_user_id + 3
        now = time.time()
        # Seed user with yesterday's claim (25 hours ago)
        yesterday_ts = now - 90000
        await db_adapter.update_daily_record(uid, streak=1, last_daily_ts=yesterday_ts)
        await db_adapter.set_cooldown(uid, "daily", yesterday_ts)

        interaction = MockInteraction(user_id=uid)
        await self.cog.daily(interaction)

        acc = await pebbles_db.get_account(uid)
        self.assertEqual(acc.daily_streak, 2)
        # Expected day 2 payout: 1000 * 1.05 = 1050
        self.assertEqual(acc.wallet_balance, STARTING_WALLET + 1050)

    async def test_daily_milestone_reward(self):
        """Streak reaching Day 7 milestone awards bonus pebbles and gift item."""
        uid = self.base_user_id + 4
        now = time.time()
        # Seed user at streak 6, claimed 25h ago
        yesterday_ts = now - 90000
        await db_adapter.update_daily_record(uid, streak=6, last_daily_ts=yesterday_ts)
        await db_adapter.set_cooldown(uid, "daily", yesterday_ts)

        interaction = MockInteraction(user_id=uid)
        await self.cog.daily(interaction)

        acc = await pebbles_db.get_account(uid)
        self.assertEqual(acc.daily_streak, 7)
        # Day 7: base 1,300 + milestone 2,500 = 3,800
        self.assertEqual(acc.wallet_balance, STARTING_WALLET + 3800)

        # Verify milestone item awarded
        inv = await pebbles_db.get_inventory(uid)
        item_ids = {i.item_id for i in inv}
        self.assertTrue("fish_bait" in item_ids or "krill_snack" in item_ids)

    async def test_daily_streak_break(self):
        """Claiming after >48 hours without Glacial Ice resets streak to 1."""
        uid = self.base_user_id + 5
        now = time.time()
        # 3 days ago (259,200s > 172,800s)
        three_days_ago = now - 259200
        await db_adapter.update_daily_record(uid, streak=15, last_daily_ts=three_days_ago)
        await db_adapter.set_cooldown(uid, "daily", three_days_ago)

        interaction = MockInteraction(user_id=uid)
        await self.cog.daily(interaction)

        acc = await pebbles_db.get_account(uid)
        self.assertEqual(acc.daily_streak, 1)

    async def test_daily_marriage_bonus(self):
        """Married user receives +20% True Love bonus on daily claim."""
        uid = self.base_user_id + 6
        partner_id = self.base_user_id + 7

        # Set marriage
        await pebbles_db.get_account(uid)
        async with pebbles_db.acquire() as conn:
            await conn.execute("UPDATE pebbles_accounts SET spouse_id = $2 WHERE user_id = $1", uid, partner_id)

        interaction = MockInteraction(user_id=uid)
        await self.cog.daily(interaction)

        acc = await pebbles_db.get_account(uid)
        # Day 1: 1,000 base + 200 marriage bonus = 1,200
        self.assertEqual(acc.wallet_balance, STARTING_WALLET + 1200)

    # --------------------------------------------------------------------------
    # 3. /pebbles work & Career Shifts
    # --------------------------------------------------------------------------
    async def test_work_career_ladder_progression(self):
        """Career tiers correctly advance based on cumulative shifts."""
        self.assertEqual(get_career_for_shifts(0)["id"], "krill_sifter")
        self.assertEqual(get_career_for_shifts(15)["id"], "egg_incubator")
        self.assertEqual(get_career_for_shifts(40)["id"], "ice_sculptor")
        self.assertEqual(get_career_for_shifts(80)["id"], "igloo_architect")
        self.assertEqual(get_career_for_shifts(130)["id"], "glacier_guide")
        self.assertEqual(get_career_for_shifts(190)["id"], "blizzard_patrol")
        self.assertEqual(get_career_for_shifts(260)["id"], "royal_fishmonger")

    async def test_work_shift_success(self):
        """Solving minigame challenge pays full wage + overtime bonus and increments shifts."""
        uid = self.base_user_id + 8
        tier = CAREER_TIERS[0]
        interaction = MockInteraction(user_id=uid)

        await self.cog.resolve_work_shift(interaction, interaction.user, tier, is_correct=True, lang="en")

        acc = await pebbles_db.get_account(uid)
        self.assertEqual(acc.job_shifts, 1)
        self.assertGreater(acc.wallet_balance, STARTING_WALLET)

    async def test_work_shift_wrong_answer(self):
        """Failing minigame pays half wage and does not increment shifts."""
        uid = self.base_user_id + 9
        tier = CAREER_TIERS[0]
        interaction = MockInteraction(user_id=uid)

        await self.cog.resolve_work_shift(interaction, interaction.user, tier, is_correct=False, lang="en")

        acc = await pebbles_db.get_account(uid)
        self.assertEqual(acc.job_shifts, 0)
        self.assertGreater(acc.wallet_balance, STARTING_WALLET)

    async def test_work_cooldown_enforcement(self):
        """Calling work immediately again is blocked by 1-hour cooldown."""
        uid = self.base_user_id + 10
        interaction = MockInteraction(user_id=uid)
        await self.cog.work(interaction)

        # Immediate second invocation
        interaction2 = MockInteraction(user_id=uid)
        await self.cog.work(interaction2)

        self.assertTrue(interaction2.response_ephemeral)

    # --------------------------------------------------------------------------
    # 4. /pebbles beg & /pebbles scavenge
    # --------------------------------------------------------------------------
    async def test_beg_and_scavenge_cooldown(self):
        """Begging enforces a 45-second cooldown."""
        uid = self.base_user_id + 11
        interaction1 = MockInteraction(user_id=uid)
        await self.cog.beg(interaction1)

        interaction2 = MockInteraction(user_id=uid)
        await self.cog.beg(interaction2)

        self.assertTrue(interaction2.response_ephemeral)

    async def test_scavenge_warm_scarf_boost(self):
        """Holding Warm Scarf boosts scavenge pebble rewards."""
        uid = self.base_user_id + 12
        await pebbles_db.modify_item(uid, "warm_scarf", 1)

        # Force a successful roll
        with patch("random.random", return_value=0.50):
            with patch("random.randint", return_value=50):
                interaction = MockInteraction(user_id=uid)
                await self.cog.scavenge(interaction)

        acc = await pebbles_db.get_account(uid)
        # 50 * 1.15 = 57
        self.assertEqual(acc.wallet_balance, STARTING_WALLET + 57)

    # --------------------------------------------------------------------------
    # 5. /pebbles search & forage
    # --------------------------------------------------------------------------
    async def test_search_hazard_penalty_without_scarf(self):
        """Failing risk check without Warm Scarf inflicts wallet fine."""
        uid = self.base_user_id + 13
        loc = {"id": "glacier_crevasse", "name": "Glacier Crevasse", "risk": 0.50, "penalty": 100, "min": 100, "max": 200}

        # Force hazard trigger
        with patch("random.random", return_value=0.20):  # 0.20 < 0.50 risk
            interaction = MockInteraction(user_id=uid)
            await self.cog.resolve_search_location(interaction, interaction.user, loc, "en")

        acc = await pebbles_db.get_account(uid)
        self.assertEqual(acc.wallet_balance, STARTING_WALLET - 100)

    async def test_search_hazard_protected_by_scarf(self):
        """Holding Warm Scarf prevents wallet loss on hazard failure."""
        uid = self.base_user_id + 14
        await pebbles_db.modify_item(uid, "warm_scarf", 1)
        loc = {"id": "glacier_crevasse", "name": "Glacier Crevasse", "risk": 0.50, "penalty": 100, "min": 100, "max": 200}

        # Force hazard trigger
        with patch("random.random", return_value=0.20):
            with patch("random.randint", return_value=150):
                interaction = MockInteraction(user_id=uid)
                await self.cog.resolve_search_location(interaction, interaction.user, loc, "en")

        acc = await pebbles_db.get_account(uid)
        # User protected: wallet does NOT decrease, receives reward
        self.assertGreaterEqual(acc.wallet_balance, STARTING_WALLET)

    # --------------------------------------------------------------------------
    # 6. /pebbles crime & Icebox Jail
    # --------------------------------------------------------------------------
    async def test_crime_success(self):
        """Successful crime awards high pebble yield."""
        uid = self.base_user_id + 15

        with patch("random.random", return_value=0.20):  # 0.20 <= 0.45 success
            with patch("random.randint", return_value=1000):
                interaction = MockInteraction(user_id=uid)
                await self.cog.crime(interaction)

        acc = await pebbles_db.get_account(uid)
        self.assertEqual(acc.wallet_balance, STARTING_WALLET + 1000)

    async def test_crime_failure_and_icebox_jail(self):
        """Failed crime levies 25% wallet fine and locks user in Icebox for 15 minutes."""
        uid = self.base_user_id + 16

        with patch("random.random", return_value=0.90):  # 0.90 > 0.45 failure
            interaction = MockInteraction(user_id=uid)
            await self.cog.crime(interaction)

        acc = await pebbles_db.get_account(uid)
        # 25% of 500 = 125
        self.assertEqual(acc.wallet_balance, 375)

        # Check Icebox detention
        in_icebox, rem = await db_adapter.is_in_icebox(uid)
        self.assertTrue(in_icebox)
        self.assertGreater(rem, 800)

        # Attempting to work while in Icebox must be blocked
        work_it = MockInteraction(user_id=uid)
        await self.cog.work(work_it)
        self.assertTrue(work_it.response_ephemeral)

    # --------------------------------------------------------------------------
    # 7. /pebbles fish & /pebbles dig (Gathering Tools & Durability)
    # --------------------------------------------------------------------------
    async def test_fish_missing_rod(self):
        """Attempting to fish without a rod returns warning."""
        uid = self.base_user_id + 17
        interaction = MockInteraction(user_id=uid)
        await self.cog.fish(interaction)

        self.assertTrue(interaction.response_ephemeral)

    async def test_fish_with_rod_durability_consumption(self):
        """Fishing with rod consumes 1 durability and catches a fish."""
        uid = self.base_user_id + 18
        await pebbles_db.modify_item(uid, "fish_rod", 1, durability=25)

        interaction = MockInteraction(user_id=uid)
        await self.cog.fish(interaction)

        # Rod durability should decrease from 25 to 24
        rod = await db_adapter.get_item(uid, "fish_rod")
        self.assertEqual(rod["durability"], 24)

        # Catch should be added to inventory
        inv = await pebbles_db.get_inventory(uid)
        fish_caught = [i for i in inv if i.item_id != "fish_rod"]
        self.assertEqual(len(fish_caught), 1)

    async def test_fish_rod_breaks_at_zero(self):
        """Fishing with 1 durability left breaks the rod."""
        uid = self.base_user_id + 19
        await pebbles_db.modify_item(uid, "fish_rod", 1, durability=1)

        interaction = MockInteraction(user_id=uid)
        await self.cog.fish(interaction)

        # Rod should be deleted from inventory
        rod = await db_adapter.get_item(uid, "fish_rod")
        self.assertIsNone(rod)

    async def test_dig_missing_pickaxe(self):
        """Attempting to dig without pickaxe returns warning."""
        uid = self.base_user_id + 20
        interaction = MockInteraction(user_id=uid)
        await self.cog.dig(interaction)

        self.assertTrue(interaction.response_ephemeral)

    async def test_dig_with_pickaxe_durability_and_loot(self):
        """Digging consumes 1 durability and excavates a mineral."""
        uid = self.base_user_id + 21
        await pebbles_db.modify_item(uid, "ice_pick", 1, durability=30)

        interaction = MockInteraction(user_id=uid)
        await self.cog.dig(interaction)

        pick = await db_adapter.get_item(uid, "ice_pick")
        self.assertEqual(pick["durability"], 29)

        inv = await pebbles_db.get_inventory(uid)
        excavated = [i for i in inv if i.item_id != "ice_pick"]
        self.assertEqual(len(excavated), 1)

    # --------------------------------------------------------------------------
    # 8. Server Toggle Gating
    # --------------------------------------------------------------------------
    async def test_server_economy_disabled_blocks_earning(self):
        """When pebbles_economy is disabled for a guild, all earning commands abort."""
        uid = self.base_user_id + 22
        interaction = MockInteraction(user_id=uid)

        # Patch check_economy_active to return False
        with patch("pebbles_earning.check_economy_active", return_value=False):
            await self.cog.daily(interaction)
            self.assertTrue(interaction.response_ephemeral)
            acc = await pebbles_db.get_account(uid)
            # No changes to balance
            self.assertEqual(acc.wallet_balance, STARTING_WALLET)


if __name__ == "__main__":
    unittest.main()
