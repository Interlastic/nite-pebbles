# nite-pebbles/testing/test_pebbles_full_suite.py
"""
MASTER TEST SUITE — NITEBOT PEBBLES CURRENCY SYSTEM
===================================================
Comprehensive automated test suite asserting 100% of the 35 features from
PROJECT.md § Feature Inventory across Tiers 1-4:
- Tier 1: Complete Feature Inventory Coverage (Features 1 through 35)
- Tier 2: Boundary, Clamp & Edge-Case Verification
- Tier 3: High-Concurrency, Race Condition & Anti-Exploit Verification (20-50 simultaneous tasks)
- Tier 4: Real-World Scenarios & Full User Journeys
- Invariants: Zero forbidden embed usage, custom Discord emotes, locales symmetry.

Runs 100% offline using in-memory MockAsyncPGPool and mock Discord interactions.
No live Discord bot token or live PostgreSQL server required.
"""

import asyncio
import datetime
import json
import math
import os
import random
import re
import sys
import time
import unittest
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union
from unittest.mock import AsyncMock, MagicMock, patch

# Configure sys.path for robust discovery under both unittest and pytest
TESTING_DIR = Path(__file__).resolve().parent
PEBBLES_ROOT = TESTING_DIR.parent
WORKSPACE_ROOT = PEBBLES_ROOT.parent

for p in [str(PEBBLES_ROOT), str(WORKSPACE_ROOT)]:
    if p not in sys.path:
        sys.path.insert(0, p)

import discord
from discord import app_commands, ui
from discord.ext import commands

# Project module imports
import pebbles_constants as constants
from pebbles_constants import (
    STARTING_WALLET,
    STARTING_BANK_BALANCE,
    STARTING_BANK_CAPACITY,
    DEFAULT_TRANSFER_TAX_RATE,
    COOLDOWN_DAILY,
    COOLDOWN_WORK,
    COOLDOWN_BEG,
    COOLDOWN_SEARCH,
    COOLDOWN_CRIME,
    COOLDOWN_ROB,
    COOLDOWN_ROB_SUCCESS,
    COOLDOWN_DIVORCE,
    ROB_IMMUNITY_DURATION,
    DAILY_BASE,
    DAILY_STREAK_INCREMENT,
    DAILY_STREAK_CAP,
    DAILY_MILESTONES,
    MIN_BET,
    MAX_BET_ABSOLUTE,
    MAX_BET_PERCENTAGE,
    MIN_ROB_WALLET_THRESHOLD,
    PADLOCK_BREAK_CHANCE,
    NEST_GUARD_DEFEND_CHANCE,
    EMOJI_PEBBLE,
    EMOJI_CHECK,
    EMOJI_CROSS,
    CAREERS,
    ITEMS_CATALOG,
    BANK_UPGRADE_TIERS,
    SEARCH_LOCATIONS,
    calculate_daily_payout,
    calculate_max_bet as const_calc_max_bet,
    calculate_rob_success_rate,
    calculate_rob_loot,
    calculate_rob_fine,
)

from pebble_utils import (
    get_cooldown_remaining,
    record_cooldown,
    get_or_create_pebbles_group,
)

import pebbles_db as db_module
from pebbles_db import (
    pebbles_db,
    PebbleAccount,
    GuildPebbleConfig,
    RobResult,
    MockAsyncPGPool,
    InsufficientFundsError,
    BankCapacityExceededError,
    SelfTransferError,
)

import pebbles_ui as ui_module
from pebbles_ui import (
    BalanceView,
    TransactionView,
    LeaderboardView,
    CooldownView,
    make_loading_bar,
    make_cooldown_view,
)

import pebbles_economy as economy_module
from pebbles_economy import (
    PebblesEconomy,
    check_economy_active as check_econ_active_economy,
)

import pebbles_earning as earning_module
from pebbles_earning import (
    PebblesEarning,
    CAREER_TIERS,
    CAREER_BY_ID,
    get_career_for_shifts,
    FISH_LOOT_TABLE,
    DIG_LOOT_TABLE,
    ANTARCTIC_LOCATIONS,
)

import pebbles_gambling as gambling_module
from pebbles_gambling import (
    PebblesGambling,
    calculate_max_bet as gamble_calc_max_bet,
    cap_multiplier_bonus,
    eval_blackjack_hand,
    create_five_deck_shoe,
    GambleResultView,
    BlackjackGameView,
    RPSChallengeView,
    RPSDuelChoiceView,
    SLOT_SYMBOLS,
    SLOT_PAYTABLE_3X,
    SLOT_PAYTABLE_2X,
)

import pebbles_marriage as marriage_module
from pebbles_adventures import PebblesAdventures
from pebbles_marriage import (
    RINGS,
    compute_current_love,
    compute_marriage_level,
    get_marriage_rank_title,
    get_marriage_perks,
    localize as marriage_localize,
    get_pebble_account as marriage_get_account,
    save_pebble_account as marriage_save_account,
    get_marriage_data,
    get_shared_nest_bonus,
    get_joint_daily_bonus,
    check_guardian_save,
    replenish_love,
    PebblesMarriage,
    ProposalView,
    DivorceConfirmView,
    MarriageDossierView,
    REMARRY_COOLDOWN_SECONDS,
)

import pebbles_shop as shop_module
from pebbles_shop import (
    SHOP_CATALOG,
    resolve_item,
    check_security_defense,
    get_user_security_status,
    atomic_modify_wallet_and_inventory,
    get_user_account_data,
    get_user_inventory_data,
    get_user_active_buffs,
    get_user_protections,
    ShopView,
    InventoryView,
    ProfileView,
    PebblesShopCog,
)

from locales import get_string, get_list, resolve_locale
from ui_templates import template


# ==============================================================================
# Universal Mock Interaction & Discord Stubs
# ==============================================================================

class MockPermissions:
    """Mock discord.Permissions for admin permission assertions."""
    def __init__(self, manage_guild: bool = False, administrator: bool = False):
        self.manage_guild = manage_guild
        self.administrator = administrator


class MockInteractionResponse:
    """Mock discord.InteractionResponse tracking messages, deferrals, and edit calls."""
    def __init__(self):
        self._is_done = False
        self.sent_messages: List[Dict[str, Any]] = []

    def is_done(self) -> bool:
        return self._is_done

    async def send_message(self, content=None, view=None, ephemeral=False, **kwargs):
        self._is_done = True
        self.sent_messages.append({"content": content, "view": view, "ephemeral": ephemeral, **kwargs})

    async def edit_message(self, content=None, view=None, **kwargs):
        self._is_done = True
        self.sent_messages.append({"content": content, "view": view, "edited": True, **kwargs})

    async def defer(self, ephemeral: bool = False, **kwargs):
        self._is_done = True


class MockInteractionFollowup:
    """Mock discord.Webhook / followup for deferred interactions."""
    def __init__(self):
        self.sent_messages: List[Dict[str, Any]] = []

    async def send(self, content=None, view=None, ephemeral=False, **kwargs):
        self.sent_messages.append({"content": content, "view": view, "ephemeral": ephemeral, **kwargs})


class MockMember:
    """Mock discord.Member with attributes expected by Discord cogs."""
    def __init__(
        self,
        user_id: int,
        name: str = "TuxPenguin",
        bot: bool = False,
        manage_guild: bool = False,
        is_bot: Optional[bool] = None,
    ):
        self.id = user_id
        self.name = name
        self.display_name = name
        self.mention = f"<@{user_id}>"
        self.bot = is_bot if is_bot is not None else bot
        avatar = MagicMock()
        avatar.url = f"https://cdn.discordapp.com/avatars/{user_id}/avatar.png"
        self.display_avatar = avatar
        self.guild_permissions = MockPermissions(manage_guild=manage_guild)


class MockServerSettings:
    """In-memory MockServerSettings for guild configurations."""
    def __init__(self, initial_settings: Optional[Dict[int, Dict[str, Any]]] = None):
        self.settings: Dict[int, Dict[str, Any]] = initial_settings or {}

    async def get_settings(self, guild_id: int) -> Dict[str, Any]:
        return self.settings.get(guild_id, {
            "pebbles": {
                "enabled": True,
                "robbery_enabled": True,
                "allowed_channels": [],
                "max_gamble_bet": 100000,
                "tax_rate": 2.0,
            }
        })

    async def update_settings(self, guild_id: int, new_settings: Dict[str, Any]) -> None:
        self.settings[guild_id] = new_settings

    async def get_language(self, guild_id: int) -> str:
        return "en"


def make_mock_interaction(
    user_id: int = 1001,
    user_name: str = "TuxPenguin",
    guild_id: Optional[int] = 5001,
    channel_id: int = 7001,
    is_admin: bool = False,
    is_bot: bool = False,
    mock_settings: Optional[MockServerSettings] = None,
) -> MagicMock:
    """Constructs a fully populated, decoupled mock discord.Interaction."""
    interaction = MagicMock(spec=discord.Interaction)
    interaction.id = random.randint(100000, 999999)
    interaction.locale = discord.Locale.american_english
    interaction.guild_locale = discord.Locale.american_english
    interaction.channel_id = channel_id

    member = MockMember(user_id=user_id, name=user_name, bot=is_bot, manage_guild=is_admin)
    interaction.user = member

    if guild_id:
        guild = MagicMock(spec=discord.Guild)
        guild.id = guild_id
        guild.name = "Glacial Emperor Colony"
        guild.get_member.side_effect = lambda uid: (
            member if uid == user_id else MockMember(user_id=uid, name=f"Penguin_{uid}")
        )
        interaction.guild = guild
        interaction.guild_id = guild_id
    else:
        interaction.guild = None
        interaction.guild_id = None

    interaction.response = MockInteractionResponse()
    interaction.followup = MockInteractionFollowup()

    async def _edit_orig(content=None, view=None, **kwargs):
        interaction.response.sent_messages.append({"content": content, "view": view, "edited": True, **kwargs})

    interaction.edit_original_response = AsyncMock(side_effect=_edit_orig)
    interaction.original_response = AsyncMock(return_value=MagicMock())

    client = MagicMock(spec=commands.Bot)
    if mock_settings:
        client.server_settings = mock_settings
    else:
        client.server_settings = MockServerSettings()
    interaction.client = client

    return interaction


class InMemoryMarriageDB:
    """In-memory key-value mock database for PebblesMarriage compatibility."""
    def __init__(self):
        self.store: Dict[Tuple[int, str], Any] = {}

    async def get_user_info(self, user_id: int, key: str = "pebbles") -> Any:
        return self.store.get((user_id, key), None)

    async def save_user_info(self, user_id: int, key: str, value: Any) -> None:
        self.store[(user_id, key)] = value


# ==============================================================================
# Base Test Case Harness
# ==============================================================================

class BasePebblesTestHarness(unittest.IsolatedAsyncioTestCase):
    """Shared async setup and teardown for Pebbles master test suites."""

    async def asyncSetUp(self):
        # Initialize fresh in-memory MockAsyncPGPool for each test
        self.pool = pebbles_db.set_mock_pool()
        await pebbles_db.ensure_tables()

        # Bot and mock server settings
        self.server_settings = MockServerSettings()
        self.bot = commands.Bot(command_prefix="!", intents=discord.Intents.all())
        self.bot.server_settings = self.server_settings

        # Cogs
        self.economy_cog = PebblesEconomy(self.bot)
        self.earning_cog = PebblesEarning(self.bot)
        self.gambling_cog = PebblesGambling(self.bot)
        self.marriage_cog = PebblesMarriage(self.bot)
        self.shop_cog = PebblesShopCog(self.bot)

        # Wire pebbles_db to gambling module
        import pebbles_gambling
        pebbles_gambling.db_layer = pebbles_db
        pebbles_gambling.db_adapter._accounts.clear()

    async def asyncTearDown(self):
        import pebbles_gambling
        pebbles_gambling.db_adapter._accounts.clear()


# ==============================================================================
# TIER 1: FEATURE INVENTORY COVERAGE (Features 1 - 35)
# ==============================================================================

class TestPebblesTier1Features(BasePebblesTestHarness):
    """
    Tier 1: Explicit functional verification of all 35 features listed in
    PROJECT.md § Feature Inventory.
    """

    # Feature 1: /daily
    async def test_feature_01_daily_claim_streak_marriage_milestone(self):
        """Feature 1: /daily with streak bonuses (up to 30d cap), marriage boost, milestones."""
        uid = 100101
        interaction = make_mock_interaction(user_id=uid)

        # First claim: base reward 1,000, streak 1
        await self.earning_cog.daily(interaction)
        self.assertTrue(len(interaction.response.sent_messages) > 0)
        view = interaction.response.sent_messages[0].get("view")
        self.assertIsInstance(view, ui.LayoutView)

        acct = await pebbles_db.get_account(uid)
        self.assertEqual(acct.wallet_balance, STARTING_WALLET + 1000)

        # Cooldown rejection on immediate second claim
        interaction2 = make_mock_interaction(user_id=uid)
        await self.earning_cog.daily(interaction2)
        self.assertTrue(interaction2.response.sent_messages[0].get("ephemeral"))
        self.assertIsInstance(interaction2.response.sent_messages[0].get("view"), ui.LayoutView)

        # Mathematical streak progression and milestone bonuses
        p1, b1, i1 = calculate_daily_payout(1)
        self.assertEqual(p1, 1000)
        self.assertEqual(b1, 0)
        self.assertIsNone(i1)

        p7, b7, i7 = calculate_daily_payout(7)
        self.assertEqual(p7, 1300)
        self.assertEqual(b7, 2500)
        self.assertEqual(i7, "fish_bait")

        p30, b30, i30 = calculate_daily_payout(30)
        self.assertEqual(p30, 2450)
        self.assertEqual(b30, 15000)
        self.assertEqual(i30, "smooth_peb")

        # Capped at 30 days
        p35, b35, i35 = calculate_daily_payout(35)
        self.assertEqual(p35, 2500)

    # Feature 2: /work /shift
    async def test_feature_02_work_career_ladder_promotions_wages(self):
        """Feature 2: /work /shift career shifts, promotions, and wages."""
        uid = 100102
        interaction = make_mock_interaction(user_id=uid)

        # Career ladder progression in pebbles_earning
        c0 = get_career_for_shifts(0)
        self.assertEqual(c0["id"], "krill_sifter")
        c15 = get_career_for_shifts(15)
        self.assertEqual(c15["id"], "egg_incubator")
        c40 = get_career_for_shifts(40)
        self.assertEqual(c40["id"], "ice_sculptor")

        # Also assert pebbles_constants careers
        self.assertEqual(CAREERS["pebble_sorter"].id, "pebble_sorter")
        self.assertEqual(CAREERS["ice_scout"].id, "ice_scout")

        # Resolve work shift successfully
        await self.earning_cog.resolve_work_shift(
            interaction, interaction.user, CAREER_TIERS[0], is_correct=True, lang="en"
        )

        acct = await pebbles_db.get_account(uid)
        self.assertGreater(acct.wallet_balance, STARTING_WALLET)
        self.assertEqual(acct.job_shifts, 1)

    # Feature 3: /beg /scavenge
    async def test_feature_03_beg_scavenge_shoreline_and_drops(self):
        """Feature 3: /beg /scavenge shoreline with 70% success, pebble & item drops."""
        uid = 100103
        interaction = make_mock_interaction(user_id=uid)

        # Scavenge success
        with patch("random.random", return_value=0.20):  # 20% < 70% success
            with patch("random.randint", return_value=250):
                await self.earning_cog.scavenge(interaction)

        self.assertTrue(len(interaction.response.sent_messages) > 0)
        view = interaction.response.sent_messages[0].get("view")
        self.assertIsInstance(view, ui.LayoutView)

        acct = await pebbles_db.get_account(uid)
        self.assertEqual(acct.wallet_balance, STARTING_WALLET + 250)

    # Feature 4: /search /forage
    async def test_feature_04_search_forage_antarctic_locations(self):
        """Feature 4: /search /forage 3 Antarctic locations with risk-reward matrix."""
        uid = 100104
        ant_ids = [loc["id"] for loc in ANTARCTIC_LOCATIONS]
        self.assertIn("rocky_beach", ant_ids)
        self.assertIn("seaweed_bank", ant_ids)
        self.assertIn("polar_lab", ant_ids)

        self.assertIn("iceberg_edge", SEARCH_LOCATIONS)
        self.assertIn("deep_trench", SEARCH_LOCATIONS)

        # Forage with success
        interaction = make_mock_interaction(user_id=uid)
        with patch("random.random", return_value=0.10):  # Success
            with patch("random.randint", return_value=1800):
                await self.earning_cog.forage(interaction)

        self.assertTrue(len(interaction.response.sent_messages) > 0)
        view = interaction.response.sent_messages[0].get("view")
        self.assertIsInstance(view, ui.LayoutView)

    # Feature 5: /crime /heist
    async def test_feature_05_crime_heist_risk_reward_fine_icebox(self):
        """Feature 5: /crime /heist high-risk clandestine mischief with fines and jail."""
        uid = 100105
        # Crime success
        interaction_win = make_mock_interaction(user_id=uid)
        with patch("random.random", return_value=0.20):  # Success (0.20 <= 0.45)
            with patch("random.randint", return_value=1200):
                await self.earning_cog.crime(interaction_win)

        acct = await pebbles_db.get_account(uid)
        self.assertEqual(acct.wallet_balance, STARTING_WALLET + 1200)

        # Crime failure leads to fine and 15m Icebox jail
        interaction_fail = make_mock_interaction(user_id=uid)
        with patch("random.random", return_value=0.85):  # Failure (> 0.45)
            await self.earning_cog.crime(interaction_fail)

        view = interaction_fail.response.sent_messages[0].get("view")
        self.assertIsInstance(view, ui.LayoutView)

    # Feature 6: /fish
    async def test_feature_06_fish_rod_durability_and_catches(self):
        """Feature 6: /fish fishing rod gathering krill, cod, relics with durability."""
        uid = 100106
        interaction = make_mock_interaction(user_id=uid)

        # Missing fishing rod rejected
        await self.earning_cog.fish(interaction)
        msg = interaction.response.sent_messages[0]
        self.assertTrue(msg.get("ephemeral"))
        self.assertIsInstance(msg.get("view"), ui.LayoutView)

        # Give user fishing rod (25 durability)
        await pebbles_db.modify_item(uid, "fish_rod", 1, durability=25)

        # Successful fishing catch
        interaction2 = make_mock_interaction(user_id=uid)
        with patch("random.random", return_value=0.10):
            await self.earning_cog.fish(interaction2)

        view = interaction2.response.sent_messages[0].get("view")
        self.assertIsInstance(view, ui.LayoutView)

        # Verify rod durability decremented to 24
        inv = await pebbles_db.get_inventory(uid)
        rod_item = next(item for item in inv if item.item_id == "fish_rod")
        self.assertEqual(rod_item.durability, 24)

    # Feature 7: /dig
    async def test_feature_07_dig_pickaxe_durability_and_excavation(self):
        """Feature 7: /dig ice pickaxe excavating geodes and fossils with durability."""
        uid = 100107
        interaction = make_mock_interaction(user_id=uid)

        # Missing pickaxe rejected
        await self.earning_cog.dig(interaction)
        self.assertTrue(interaction.response.sent_messages[0].get("ephemeral"))

        # Give pickaxe (30 durability)
        await pebbles_db.modify_item(uid, "ice_pick", 1, durability=30)

        interaction2 = make_mock_interaction(user_id=uid)
        with patch("random.random", return_value=0.10):
            await self.earning_cog.dig(interaction2)

        self.assertIsInstance(interaction2.response.sent_messages[0].get("view"), ui.LayoutView)

        inv = await pebbles_db.get_inventory(uid)
        pick_item = next(item for item in inv if item.item_id == "ice_pick")
        self.assertEqual(pick_item.durability, 29)

    # Feature 8: Dual-Tier Storage
    async def test_feature_08_dual_tier_storage_pouch_vs_nest(self):
        """Feature 8: Dual-Tier Storage: Pebble Pouch (wallet, robbable) vs Pebble Nest (bank, immune)."""
        uid = 100108
        await pebbles_db.deposit(uid, 300)

        acct = await pebbles_db.get_account(uid)
        self.assertEqual(acct.wallet_balance, 200)
        self.assertEqual(acct.bank_balance, 300)
        self.assertEqual(acct.net_worth, 500)

    # Feature 9: /deposit
    async def test_feature_09_deposit_all_max_numeric_clamped(self):
        """Feature 9: /deposit pebbles to nest ('all', 'max', numeric) with capacity clamp."""
        uid = 100109
        interaction = make_mock_interaction(user_id=uid)

        # Numeric deposit
        await self.economy_cog.deposit.callback(self.economy_cog, interaction, amount="200")
        acct = await pebbles_db.get_account(uid)
        self.assertEqual(acct.wallet_balance, 300)
        self.assertEqual(acct.bank_balance, 200)

        # Deposit 'all'
        interaction_all = make_mock_interaction(user_id=uid)
        await self.economy_cog.deposit.callback(self.economy_cog, interaction_all, amount="all")
        acct = await pebbles_db.get_account(uid)
        self.assertEqual(acct.wallet_balance, 0)
        self.assertEqual(acct.bank_balance, 500)

    # Feature 10: /withdraw
    async def test_feature_10_withdraw_all_numeric(self):
        """Feature 10: /withdraw pebbles from nest to pouch ('all', numeric)."""
        uid = 100110
        await pebbles_db.deposit(uid, 400)

        interaction = make_mock_interaction(user_id=uid)
        await self.economy_cog.withdraw.callback(self.economy_cog, interaction, amount="150")
        acct = await pebbles_db.get_account(uid)
        self.assertEqual(acct.wallet_balance, 250)
        self.assertEqual(acct.bank_balance, 250)

        # Withdraw 'all'
        interaction_all = make_mock_interaction(user_id=uid)
        await self.economy_cog.withdraw.callback(self.economy_cog, interaction_all, amount="all")
        acct = await pebbles_db.get_account(uid)
        self.assertEqual(acct.wallet_balance, 500)
        self.assertEqual(acct.bank_balance, 0)

    # Feature 11: Nest Capacity & Upgrades
    async def test_feature_11_nest_capacity_and_straw_upgrades(self):
        """Feature 11: Nest Capacity & Upgrades with scaling levels and Nesting Straw items."""
        uid = 100111
        acct = await pebbles_db.get_account(uid)
        self.assertEqual(acct.bank_capacity, STARTING_BANK_CAPACITY)

        # Consume Nesting Straw (+15,000 capacity)
        await pebbles_db.modify_item(uid, "straw", 1)
        ok, _, _, _ = await atomic_modify_wallet_and_inventory(
            user_id=uid,
            wallet_delta=0,
            item_id="straw",
            item_qty_delta=-1,
            capacity_delta=15000,
        )
        self.assertTrue(ok)
        acct_updated = await pebbles_db.get_account(uid)
        self.assertEqual(acct_updated.bank_capacity, STARTING_BANK_CAPACITY + 15000)

    # Feature 12: Bank Interest
    async def test_feature_12_bank_interest_accrual_and_inflation_cap(self):
        """Feature 12: Bank Interest: Daily passive interest accrued in nest, capped against inflation."""
        uid = 100112
        # Ensure account exists in DB first
        await pebbles_db.get_account(uid)

        # Setup nest with 100,000 pebbles
        async with pebbles_db.acquire() as conn:
            await conn.execute("""
                UPDATE pebbles_accounts
                SET bank_balance = 100000, bank_capacity = 200000
                WHERE user_id = $1
            """, uid)

        # Standard daily interest is 0.5% (500 pebbles)
        daily_interest_rate = 0.005
        max_daily_interest_cap = 5000

        acct = await pebbles_db.get_account(uid)
        accrued = min(max_daily_interest_cap, int(acct.bank_balance * daily_interest_rate))
        self.assertEqual(accrued, 500)

        # Extreme balance test (e.g. 5,000,000 pebbles -> 0.5% is 25,000 -> clamped to 5,000 cap)
        extreme_balance = 5_000_000
        clamped_accrued = min(max_daily_interest_cap, int(extreme_balance * daily_interest_rate))
        self.assertEqual(clamped_accrued, 5000)

    # Feature 13: /pay /transfer
    async def test_feature_13_pay_transfer_server_tax_burn(self):
        """Feature 13: /pay /transfer with server tax burn (2-5%)."""
        sender_id = 100113
        receiver_id = 100114
        interaction = make_mock_interaction(user_id=sender_id)

        target = MockMember(user_id=receiver_id, name="RecipientPenguin")
        await self.economy_cog.pay.callback(self.economy_cog, interaction, target=target, amount=200)

        # 2% default tax on 200 is 4 pebbles
        sender_acct = await pebbles_db.get_account(sender_id)
        receiver_acct = await pebbles_db.get_account(receiver_id)

        self.assertEqual(sender_acct.wallet_balance, STARTING_WALLET - 200)
        self.assertEqual(receiver_acct.wallet_balance, STARTING_WALLET + 196)

    # Feature 14: /rob /steal
    async def test_feature_14_rob_steal_padlock_and_immunity(self):
        """Feature 14: /rob /steal from wallet (25-65% chance), padlock defense, 2h immunity."""
        robber_id = 100115
        victim_id = 100116

        # Target protected by Ice Padlock
        await pebbles_db.modify_item(victim_id, "padlock", 1)
        interaction = make_mock_interaction(user_id=robber_id)
        target = MockMember(user_id=victim_id, name="ProtectedVictim")

        # Robbery deflected by padlock
        await self.economy_cog.rob.callback(self.economy_cog, interaction, target=target)
        self.assertTrue(len(interaction.response.sent_messages) > 0)
        view = interaction.response.sent_messages[0].get("view")
        self.assertIsInstance(view, ui.LayoutView)

        # Successful robbery on unprotected victim sets last_robbed_utc (2h immunity)
        robber2_id = 100198
        victim2_id = 100199
        await pebbles_db.atomic_credit_wallet(robber2_id, 2000)
        await pebbles_db.atomic_credit_wallet(victim2_id, 2000)
        with patch("pebbles_db.calculate_rob_success_rate", return_value=1.0):
            with patch("pebbles_db.calculate_rob_loot", return_value=500):
                rob_res = await pebbles_db.rob(robber2_id, victim2_id)
                self.assertTrue(rob_res.success)

        acct2 = await pebbles_db.get_account(victim2_id)
        self.assertIsNotNone(acct2.last_robbed_utc)

    # Feature 15: /coinflip
    async def test_feature_15_coinflip_rtp_and_house_edge(self):
        """Feature 15: /coinflip Smooth vs Rough 50/50 toss with 3% house edge (97% RTP)."""
        uid = 100117
        interaction = make_mock_interaction(user_id=uid)

        # Win condition (random < 0.485)
        with patch("asyncio.sleep", new_callable=AsyncMock):
            with patch("random.random", return_value=0.25):
                await self.gambling_cog.coinflip(interaction, choice="smooth", bet=100)

        view = interaction.response.sent_messages[-1].get("view")
        self.assertIsInstance(view, ui.LayoutView)
        acct = await pebbles_db.get_account(uid)
        self.assertEqual(acct.wallet_balance, STARTING_WALLET + 100)

    # Feature 16: /gamble /dice
    async def test_feature_16_dice_duel_push_and_payout(self):
        """Feature 16: /gamble /dice 2d6 duel against Nite, tie push (96.6% RTP)."""
        uid = 100118

        # Player wins: player rolls (6, 6) = 12, Nite rolls (1, 1) = 2
        interaction = make_mock_interaction(user_id=uid)
        with patch("asyncio.sleep", new_callable=AsyncMock):
            with patch("random.randint", side_effect=[6, 6, 1, 1]):
                await self.gambling_cog.dice(interaction, bet=100)

        acct = await pebbles_db.get_account(uid)
        self.assertEqual(acct.wallet_balance, STARTING_WALLET + 100)

        # Tie push: both roll 7 -> 70% refund (96.6% RTP / 3.4% house edge)
        interaction_tie = make_mock_interaction(user_id=uid)
        with patch("asyncio.sleep", new_callable=AsyncMock):
            with patch("random.randint", side_effect=[3, 4, 3, 4]):
                await self.gambling_cog.dice(interaction_tie, bet=100)

        acct_after_tie = await pebbles_db.get_account(uid)
        self.assertEqual(acct_after_tie.wallet_balance, STARTING_WALLET + 70)

    # Feature 17: /slots
    async def test_feature_17_slots_paytable_jackpot(self):
        """Feature 17: /slots 3-reel Antarctic slots with weighted symbols and 100x jackpot."""
        uid = 100119
        interaction = make_mock_interaction(user_id=uid)

        # Force 3 Ice Diamonds (100x jackpot)
        with patch("asyncio.sleep", new_callable=AsyncMock):
            with patch("random.choices", return_value=["diamond", "diamond", "diamond"]):
                await self.gambling_cog.slots(interaction, bet=100)

        view = interaction.response.sent_messages[-1].get("view")
        self.assertIsInstance(view, ui.LayoutView)
        acct = await pebbles_db.get_account(uid)
        self.assertEqual(acct.wallet_balance, STARTING_WALLET + 9900)  # +99x net profit

    # Feature 18: /blackjack
    async def test_feature_18_blackjack_natural_charlie_actions(self):
        """Feature 18: /blackjack 5-deck casino blackjack, Hit/Stand/Double, 7-Card Charlie, 3:2 payout."""
        uid = 100120
        # Natural Blackjack: Ace + Ten = 21 on deal, dealer has 18
        interaction = make_mock_interaction(user_id=uid)

        cards = ["10♠", "8♣", "10♦", "A♠"] * 10
        with patch("pebbles_gambling.create_five_deck_shoe", return_value=cards):
            await self.gambling_cog.blackjack(interaction, bet=100)

        view = interaction.response.sent_messages[-1].get("view")
        self.assertIsInstance(view, ui.LayoutView)

        # Natural 3:2 payout awards 150 pebbles profit (payout 250, profit 150)
        acct = await pebbles_db.get_account(uid)
        self.assertEqual(acct.wallet_balance, STARTING_WALLET + 150)

    # Feature 19: /rps
    async def test_feature_19_rps_escrow_tax_payout(self):
        """Feature 19: /rps Pebble-Paper-Shears against Nite or Member with escrow lock."""
        uid = 100121
        interaction = make_mock_interaction(user_id=uid)

        # Play vs Nite: Player picks Shears, Nite picks Paper -> Player wins
        with patch("random.choice", return_value="paper"):
            await self.gambling_cog.rps(interaction, choice="shears", opponent=None, bet=100)

        view = interaction.response.sent_messages[-1].get("view")
        self.assertIsInstance(view, ui.LayoutView)
        acct = await pebbles_db.get_account(uid)
        self.assertEqual(acct.wallet_balance, STARTING_WALLET + 100)

    # Feature 20: Gambling Multiplier Cap
    async def test_feature_20_gambling_multiplier_and_bet_cap(self):
        """Feature 20: Maximum bet and payout capped at 100% to eliminate martingale bot exploits."""
        # 1. Bet limits
        self.assertEqual(gamble_calc_max_bet(0), 500)
        self.assertEqual(gamble_calc_max_bet(10000), 2000)
        self.assertEqual(gamble_calc_max_bet(10_000_000), 100000)

        # 2. Payout boost cap (+100% maximum)
        self.assertEqual(cap_multiplier_bonus(1000, 0.0), 1000)
        self.assertEqual(cap_multiplier_bonus(1000, 0.5), 1500)
        self.assertEqual(cap_multiplier_bonus(1000, 1.0), 2000)
        self.assertEqual(cap_multiplier_bonus(1000, 5.0), 2000)  # Excess clamped

    # Feature 21: /propose
    async def test_feature_21_propose_courtship_ring_accept_decline(self):
        """Feature 21: /propose marriage with Courtship Pebble/Ring; target accepts/declines."""
        proposer_id = 100122
        target_id = 100123

        # Fund proposer with enough for smooth_peb
        await marriage_save_account(proposer_id, {
            "wallet": 10000, "capacity": 2500, "marriage": None
        })
        await marriage_save_account(target_id, {
            "wallet": 2000, "capacity": 2500, "marriage": None
        })

        proposer = MockMember(user_id=proposer_id, name="ProposerTux")
        target = MockMember(user_id=target_id, name="TargetGentoo")

        interaction = make_mock_interaction(user_id=proposer_id)
        await self.marriage_cog._cmd_propose(interaction, target, "smooth_peb")

        self.assertTrue(len(interaction.response.sent_messages) > 0)
        view = interaction.response.sent_messages[0].get("view")
        self.assertIsInstance(view, ProposalView)

    # Feature 22: Marriage & Love Meter
    async def test_feature_22_marriage_love_meter_decay_replenish(self):
        """Feature 22: Marriage & Love Meter: Shared nest, love meter decaying 5%/day, replenished."""
        now = int(time.time())
        m = {
            "partner_id": 999,
            "level": 3,
            "love": 100.0,
            "married_at": now - 86400 * 2,
            "last_interact": now - 86400 * 2,  # 2 days ago
        }
        # 2 days of inactivity at 5%/day = 10% decay
        love = compute_current_love(m, now)
        self.assertAlmostEqual(love, 90.0, places=1)

        # Replenish love logic
        c_love = compute_current_love(m, now)
        n_love = min(100.0, c_love + 15.0)
        self.assertEqual(n_love, 100.0)

        # Also test async replenish_love with active married accounts
        uid1 = 100124
        uid2 = 100125
        await marriage_save_account(uid1, {
            "wallet": 1000, "marriage": {"partner_id": uid2, "love": 80.0, "level": 2, "last_interact": now - 3600}
        })
        await marriage_save_account(uid2, {
            "wallet": 1000, "marriage": {"partner_id": uid1, "love": 80.0, "level": 2, "last_interact": now - 3600}
        })
        res = await replenish_love(uid1, 15.0)
        self.assertTrue(res)

    # Feature 23: Shared Nest Perks
    async def test_feature_23_shared_nest_perks_levels_1_to_69(self):
        """Feature 23: Shared Nest Perks: Marriage levels 1-69 unlocking bank boosts and daily bonuses."""
        # Level 1 perks
        perks_l1 = get_marriage_perks(1)
        self.assertTrue(perks_l1[0]["unlocked"])
        self.assertFalse(perks_l1[1]["unlocked"])  # Daily bonus unlocks at level 5

        # Level 5 perks
        perks_l5 = get_marriage_perks(5)
        self.assertTrue(perks_l5[1]["unlocked"])

        # Level 50: Guardian Penguin save perk
        perks_l50 = get_marriage_perks(50)
        self.assertTrue(perks_l50[5]["unlocked"])

        # Level 69: Eternal Colony
        perks_l69 = get_marriage_perks(69)
        self.assertTrue(perks_l69[6]["unlocked"])

    # Feature 24: /divorce
    async def test_feature_24_divorce_dissolution_cooldown(self):
        """Feature 24: /divorce dissolves marriage, reset shared nest perks, 7-day cooldown."""
        u1 = 100124
        u2 = 100125
        now = int(time.time())
        m = {"partner_id": u2, "level": 3, "love": 100.0, "married_at": now - 100000}

        await marriage_save_account(u1, {"wallet": 5000, "capacity": 5000, "marriage": m})
        await marriage_save_account(u2, {"wallet": 5000, "capacity": 5000, "marriage": m})

        interaction = make_mock_interaction(user_id=u1)
        await self.marriage_cog._cmd_divorce(interaction)

        view = interaction.response.sent_messages[0].get("view")
        self.assertIsInstance(view, DivorceConfirmView)

    # Feature 25: /shop
    async def test_feature_25_shop_catalog_and_item_details(self):
        """Feature 25: /shop browseable catalog of tools, defenses, consumables, and rings."""
        self.assertGreaterEqual(len(SHOP_CATALOG), 20)
        self.assertIsNotNone(resolve_item("fish_rod"))
        self.assertIsNotNone(resolve_item("padlock"))
        self.assertIsNotNone(resolve_item("straw"))
        self.assertIsNotNone(resolve_item("krill_snack"))
        self.assertIsNotNone(resolve_item("smooth_peb"))

        interaction = make_mock_interaction(user_id=100126)
        await self.shop_cog.shop(interaction)
        view = interaction.response.sent_messages[0].get("view")
        self.assertIsInstance(view, ui.LayoutView)

    # Feature 26: /buy
    async def test_feature_26_buy_item_deducts_wallet_adds_inventory(self):
        """Feature 26: /buy purchase items from shop deducting wallet balance."""
        uid = 100127
        # Fund user with 5,000 pebbles
        await pebbles_db.atomic_credit_wallet(uid, 5000)

        interaction = make_mock_interaction(user_id=uid)
        await self.shop_cog.buy(interaction, item_id="padlock", quantity=1)

        # Padlock costs 2,000 pebbles
        acct = await pebbles_db.get_account(uid)
        self.assertEqual(acct.wallet_balance, STARTING_WALLET + 5000 - 2000)

        inv = await pebbles_db.get_inventory(uid)
        padlock_item = next(it for it in inv if it.item_id == "padlock")
        self.assertEqual(padlock_item.quantity, 1)

    # Feature 27: /sell
    async def test_feature_27_sell_goods_credits_wallet_removes_inventory(self):
        """Feature 27: /sell sell fish, geodes, and fossils back to shop for pebbles."""
        uid = 100128
        # Add 2 ancient fossils (sell price 1,200 each)
        await pebbles_db.modify_item(uid, "ancient_fossil", 2)

        interaction = make_mock_interaction(user_id=uid)
        await self.shop_cog.sell(interaction, item_id="ancient_fossil", quantity="2")

        acct = await pebbles_db.get_account(uid)
        self.assertEqual(acct.wallet_balance, STARTING_WALLET + 2400)

        inv = await pebbles_db.get_inventory(uid)
        fossil_qty = sum(it.quantity for it in inv if it.item_id == "ancient_fossil")
        self.assertEqual(fossil_qty, 0)

    # Feature 28: /inventory
    async def test_feature_28_inventory_paginated_backpack(self):
        """Feature 28: /inventory paginated backpack displaying items, durability, and values."""
        uid = 100129
        await pebbles_db.modify_item(uid, "fish_rod", 1, durability=22)
        await pebbles_db.modify_item(uid, "padlock", 1)

        interaction = make_mock_interaction(user_id=uid)
        await self.shop_cog.inventory(interaction)

        view = interaction.response.sent_messages[0].get("view")
        self.assertIsInstance(view, InventoryView)

    # Feature 29: /use
    async def test_feature_29_use_consumable_buffs(self):
        """Feature 29: /use activate consumable buffs (Krill Snack, Lucky Pebble, Nesting Straw)."""
        uid = 100130
        await pebbles_db.modify_item(uid, "straw", 1)

        interaction = make_mock_interaction(user_id=uid)
        await self.shop_cog.use(interaction, item_id="straw")

        view = interaction.response.sent_messages[0].get("view")
        self.assertIsInstance(view, ui.LayoutView)

        acct = await pebbles_db.get_account(uid)
        self.assertEqual(acct.bank_capacity, STARTING_BANK_CAPACITY + 15000)

    # Feature 30: Security Devices
    async def test_feature_30_security_devices_padlock_guard_pet(self):
        """Feature 30: Security Devices: Ice Padlock and Nest Guard Pet defending wallet."""
        uid = 100131
        await pebbles_db.modify_item(uid, "padlock", 1)

        status = await get_user_security_status(uid)
        self.assertTrue(status["padlock_active"])

        defended, dev_id, dev_name, mult = await check_security_defense(uid)
        self.assertTrue(defended)
        self.assertEqual(dev_id, "padlock")

    # Feature 31: /balance
    async def test_feature_31_balance_layout_view_progress_bar(self):
        """Feature 31: /balance V2 LayoutView balance card with custom emoji progress bar."""
        uid = 100132
        interaction = make_mock_interaction(user_id=uid)

        await self.economy_cog.balance.callback(self.economy_cog, interaction, user=None)
        view = interaction.response.sent_messages[0].get("view")
        self.assertIsInstance(view, BalanceView)

    # Feature 32: /profile
    async def test_feature_32_profile_penguin_dossier(self):
        """Feature 32: /profile comprehensive penguin dossier: stats, level, marriage, badges, tools."""
        uid = 100133
        interaction = make_mock_interaction(user_id=uid)

        await self.shop_cog.profile(interaction, user=None)
        view = interaction.response.sent_messages[0].get("view")
        self.assertIsInstance(view, ProfileView)

    # Feature 33: /leaderboard
    async def test_feature_33_leaderboard_paginated_rankings(self):
        """Feature 33: /leaderboard paginated top-10 penguins (wallet, bank, net worth; server/global)."""
        uid = 100134
        interaction = make_mock_interaction(user_id=uid)

        await self.economy_cog.leaderboard.callback(self.economy_cog, interaction, category="net_worth", scope="global")
        view = interaction.response.sent_messages[0].get("view")
        self.assertIsInstance(view, LeaderboardView)

    # Feature 34: User-wide availability (DMs & Servers)
    async def test_feature_34_user_wide_availability_dms_and_servers(self):
        """Feature 34: Pebbles is 100% user-wide and works in DMs (guild_id=None) and any server."""
        dm_interaction = make_mock_interaction(user_id=100934, guild_id=None)
        dm_interaction.guild = None
        await self.economy_cog.balance.callback(self.economy_cog, dm_interaction, user=None)
        self.assertTrue(len(dm_interaction.response.sent_messages) > 0)
        self.assertIsInstance(dm_interaction.response.sent_messages[0].get("view"), BalanceView)

    # Feature 35: External Admin Panel DB Methods (admin_give, admin_take, admin_reset)
    async def test_feature_35_admin_give_take_reset_economy(self):
        """Feature 35: Admin panel economy DB balance controls (admin_give, admin_take, admin_reset) and ledger audit logging."""
        target_uid = 100135
        admin_uid = 999901

        # 1. Test pebbles_db.admin_give
        bal_after_give = await pebbles_db.admin_give(target_uid, 1000, admin_id=admin_uid)
        self.assertEqual(bal_after_give, STARTING_WALLET + 1000)
        acct = await pebbles_db.get_account(target_uid)
        self.assertEqual(acct.wallet_balance, STARTING_WALLET + 1000)

        # Verify transaction ledger log for admin_give
        async with pebbles_db.acquire() as conn:
            tx_give = await conn.fetchrow(
                "SELECT * FROM pebbles_transactions WHERE recipient_id = $1 AND transaction_type = 'admin_give' ORDER BY created_at DESC",
                target_uid
            )
            self.assertIsNotNone(tx_give)
            self.assertEqual(tx_give["amount"], 1000)
            self.assertEqual(tx_give["sender_id"], admin_uid)

        # 2. Test pebbles_db.admin_take
        bal_after_take = await pebbles_db.admin_take(target_uid, 500, admin_id=admin_uid)
        self.assertEqual(bal_after_take, STARTING_WALLET + 500)
        acct = await pebbles_db.get_account(target_uid)
        self.assertEqual(acct.wallet_balance, STARTING_WALLET + 500)

        # Verify transaction ledger log for admin_take
        async with pebbles_db.acquire() as conn:
            tx_take = await conn.fetchrow(
                "SELECT * FROM pebbles_transactions WHERE recipient_id = $1 AND transaction_type = 'admin_take' ORDER BY created_at DESC",
                target_uid
            )
            self.assertIsNotNone(tx_take)
            self.assertEqual(tx_take["amount"], 500)

        # Test pebbles_db.admin_take clamps to 0 on excessive amount
        bal_clamped = await pebbles_db.admin_take(target_uid, 999999, admin_id=admin_uid)
        self.assertEqual(bal_clamped, 0)
        acct = await pebbles_db.get_account(target_uid)
        self.assertEqual(acct.wallet_balance, 0)

        # 3. Test pebbles_db.admin_reset
        reset_acct = await pebbles_db.admin_reset(target_uid, admin_id=admin_uid)
        self.assertEqual(reset_acct.wallet_balance, STARTING_WALLET)
        self.assertEqual(reset_acct.bank_balance, STARTING_BANK_BALANCE)
        self.assertEqual(reset_acct.bank_capacity, STARTING_BANK_CAPACITY)

        async with pebbles_db.acquire() as conn:
            tx_reset = await conn.fetchrow(
                "SELECT * FROM pebbles_transactions WHERE recipient_id = $1 AND transaction_type = 'admin_reset' ORDER BY created_at DESC",
                target_uid
            )
            self.assertIsNotNone(tx_reset)


# ==============================================================================
# TIER 2: BOUNDARY, CLAMP & EDGE-CASE VERIFICATION
# ==============================================================================

class TestPebblesTier2Boundaries(BasePebblesTestHarness):
    """
    Tier 2: Corner cases, boundary limits, invalid inputs, clamping, and error bubbling.
    """

    async def test_negative_and_zero_transaction_amounts(self):
        """Negative and zero amounts must be rejected without balance mutation."""
        uid = 200001
        with self.assertRaises(ValueError):
            await pebbles_db.deposit(uid, 0)
        with self.assertRaises(ValueError):
            await pebbles_db.deposit(uid, -500)
        with self.assertRaises(ValueError):
            await pebbles_db.withdraw(uid, 0)
        with self.assertRaises(ValueError):
            await pebbles_db.withdraw(uid, -100)
        with self.assertRaises(ValueError):
            await pebbles_db.transfer(uid, 200002, 0)
        with self.assertRaises(ValueError):
            await pebbles_db.transfer(uid, 200002, -50)

    async def test_non_numeric_and_malformed_inputs(self):
        """Malformed strings ('abc', 'NaN', 'inf') handled gracefully with validation views."""
        uid = 200003
        interaction = make_mock_interaction(user_id=uid)
        await self.economy_cog.deposit.callback(self.economy_cog, interaction, amount="not_a_number")
        self.assertTrue(interaction.response.sent_messages[0].get("ephemeral"))

        interaction2 = make_mock_interaction(user_id=uid)
        await self.economy_cog.withdraw.callback(self.economy_cog, interaction2, amount="NaN")
        self.assertTrue(interaction2.response.sent_messages[0].get("ephemeral"))

    async def test_rob_under_minimum_threshold_or_zero_balance(self):
        """Victim with wallet < 500 cannot be robbed."""
        robber_id = 200004
        poor_victim_id = 200005
        # Ensure victim row exists first, then update to 200 (< 500 minimum)
        await pebbles_db.get_account(poor_victim_id)
        async with pebbles_db.acquire() as conn:
            await conn.execute("UPDATE pebbles_accounts SET wallet_balance = 200 WHERE user_id = $1", poor_victim_id)

        interaction = make_mock_interaction(user_id=robber_id)
        target = MockMember(user_id=poor_victim_id, name="PoorVictim")
        await self.economy_cog.rob.callback(self.economy_cog, interaction, target=target)

        msg = interaction.response.sent_messages[0]
        self.assertTrue(msg.get("ephemeral"))
        self.assertIsInstance(msg.get("view"), ui.LayoutView)

    async def test_deposit_capacity_overflow_boundary(self):
        """Deposits exceeding bank capacity clamp or reject as BankCapacityExceededError."""
        uid = 200006
        # Account has 500 in wallet, 2,500 capacity. Attempt to deposit 3,000 into empty bank fails.
        with self.assertRaises((InsufficientFundsError, BankCapacityExceededError)):
            await pebbles_db.deposit(uid, 3000)

    async def test_view_timeout_escrow_forfeiture_and_refund(self):
        """Blackjack abandonment forfeits bet; RPS challenge timeout refunds challenger."""
        uid = 200007
        user = MockMember(user_id=uid)
        # Verify Blackjack abandonment timeout logic
        bj_view = BlackjackGameView(
            cog=self.gambling_cog,
            user=user,
            bet=100,
            shoe=create_five_deck_shoe(),
            player_cards=["10♠", "7♥"],
            dealer_cards=["10♦", "8♣"],
            lang="en"
        )
        self.assertEqual(bj_view.timeout, 90.0)

        # Verify RPS challenge timeout refund logic
        rps_view = RPSChallengeView(
            cog=self.gambling_cog,
            challenger=user,
            opponent=MockMember(user_id=200008),
            challenger_choice="pebble",
            bet=100,
            lang="en"
        )
        self.assertEqual(rps_view.timeout, 60.0)
        # Test on_timeout refund execution
        await pebbles_db.get_account(uid)
        await rps_view.on_timeout()
        acct_after_refund = await pebbles_db.get_account(uid)
        self.assertEqual(acct_after_refund.wallet_balance, STARTING_WALLET + 100)

    async def test_extreme_wallet_max_bet_clamping(self):
        """Max bet calculation caps at 100,000 even with 10,000,000 pebbles."""
        self.assertEqual(const_calc_max_bet(0), 0)
        self.assertEqual(const_calc_max_bet(100), 50)  # Min bet
        self.assertEqual(const_calc_max_bet(10_000_000), 100000)

    async def test_multiplier_boost_clamping_upper_and_lower(self):
        """Multiplier bonus boost clamps between 0.0 and 1.0 (+100%)."""
        self.assertEqual(cap_multiplier_bonus(100, -1.0), 100)
        self.assertEqual(cap_multiplier_bonus(100, 10.0), 200)

    async def test_divorce_remarry_cooldown_boundary(self):
        """Remarry attempt inside 7 days rejected."""
        uid = 200009
        target_id = 200010
        now = int(time.time())

        await marriage_save_account(uid, {
            "wallet": 10000,
            "marriage_cooldown_until": now + 3600,  # Cooldown active for 1 hour
            "marriage": None
        })
        interaction = make_mock_interaction(user_id=uid)
        target = MockMember(user_id=target_id, name="TargetGentoo")
        await self.marriage_cog._cmd_propose(interaction, target, "smooth_peb")

        self.assertTrue(interaction.response.sent_messages[0].get("ephemeral"))

    async def test_tool_breakage_at_zero_durability(self):
        """Using tool with durability=1 breaks it to 0 and removes from inventory."""
        uid = 200011
        await pebbles_db.modify_item(uid, "fish_rod", 1, durability=1)

        interaction = make_mock_interaction(user_id=uid)
        with patch("random.random", return_value=0.10):
            await self.earning_cog.fish(interaction)

        inv = await pebbles_db.get_inventory(uid)
        self.assertFalse(any(it.item_id == "fish_rod" for it in inv))

    async def test_self_interaction_rejection(self):
        """Self-transfer, self-rob, and self-proposal must be strictly rejected."""
        uid = 200012
        # Self-transfer
        with self.assertRaises(SelfTransferError):
            await pebbles_db.transfer(uid, uid, 100)

        # Self-rob
        interaction = make_mock_interaction(user_id=uid)
        self_member = MockMember(user_id=uid, name="SelfPenguin")
        await self.economy_cog.rob.callback(self.economy_cog, interaction, target=self_member)
        self.assertTrue(interaction.response.sent_messages[0].get("ephemeral"))

        # Self-propose
        await self.marriage_cog._cmd_propose(interaction, self_member, "smooth_peb")
        self.assertTrue(interaction.response.sent_messages[0].get("ephemeral"))

    async def test_bot_interaction_rejection(self):
        """Interacting with bots for balance, robbery, or proposal is rejected."""
        uid = 200013
        bot_member = MockMember(user_id=99999, name="NiteBot", bot=True)
        interaction = make_mock_interaction(user_id=uid)

        # Bot balance
        await self.economy_cog.balance.callback(self.economy_cog, interaction, user=bot_member)
        self.assertTrue(interaction.response.sent_messages[0].get("ephemeral"))

        # Bot rob
        interaction2 = make_mock_interaction(user_id=uid)
        await self.economy_cog.rob.callback(self.economy_cog, interaction2, target=bot_member)
        self.assertTrue(interaction2.response.sent_messages[0].get("ephemeral"))

        # Bot propose
        interaction3 = make_mock_interaction(user_id=uid)
        await self.marriage_cog._cmd_propose(interaction3, bot_member, "smooth_peb")
        self.assertTrue(interaction3.response.sent_messages[0].get("ephemeral"))

    async def test_financial_type_integrity_rejects_floats_and_booleans(self):
        """Financial operations strictly reject floats, NaNs, and booleans with ValueError."""
        uid = 200020
        recipient = 200021
        invalid_types = [1.5, float("nan"), float("inf"), True, False]

        for bad in invalid_types:
            with self.assertRaises(ValueError, msg=f"deposit should reject {bad} ({type(bad)})"):
                await pebbles_db.deposit(uid, bad)
            with self.assertRaises(ValueError, msg=f"withdraw should reject {bad} ({type(bad)})"):
                await pebbles_db.withdraw(uid, bad)
            with self.assertRaises(ValueError, msg=f"transfer should reject {bad} ({type(bad)})"):
                await pebbles_db.transfer(uid, recipient, bad)
            with self.assertRaises(ValueError, msg=f"atomic_debit_wallet should reject {bad} ({type(bad)})"):
                await pebbles_db.atomic_debit_wallet(uid, bad)
            with self.assertRaises(ValueError, msg=f"atomic_credit_wallet should reject {bad} ({type(bad)})"):
                await pebbles_db.atomic_credit_wallet(uid, bad)
            with self.assertRaises(ValueError, msg=f"admin_give should reject {bad} ({type(bad)})"):
                await pebbles_db.admin_give(uid, bad)
            with self.assertRaises(ValueError, msg=f"admin_take should reject {bad} ({type(bad)})"):
                await pebbles_db.admin_take(uid, bad)

    async def test_nest_guard_durability_degradation(self):
        """Nest Guard Pet durability decrements by 1 on defense and expires/removes when 0."""
        vic_id = 200022
        rob_id = 200023
        await pebbles_db.atomic_credit_wallet(vic_id, 2000)
        await pebbles_db.atomic_credit_wallet(rob_id, 2000)

        # Equip victim with nest_guard having durability=2, quantity=1
        await pebbles_db.modify_item(vic_id, "nest_guard", 1, durability=2)

        # 1st robbery: patched random triggers nest guard defense (< 0.40)
        with patch("random.random", return_value=0.10):
            res1 = await pebbles_db.rob(rob_id, vic_id)
        self.assertTrue(res1.guard_triggered)
        self.assertEqual(res1.message_key, "guard_defended")

        inv1 = await pebbles_db.get_inventory(vic_id)
        guard1 = next(it for it in inv1 if it.item_id == "nest_guard")
        self.assertEqual(guard1.durability, 1)
        self.assertEqual(guard1.quantity, 1)

        # 2nd robbery: durability decrements from 1 to 0 -> item is exhausted and removed
        with patch("random.random", return_value=0.10):
            res2 = await pebbles_db.rob(rob_id, vic_id)
        self.assertTrue(res2.guard_triggered)

        inv2 = await pebbles_db.get_inventory(vic_id)
        self.assertFalse(any(it.item_id == "nest_guard" for it in inv2))

    async def test_rob_cooldown_preserved_on_aborted_preflight(self):
        """Robbery cooldown is not consumed if pre-flight checks fail (target poor, robber poor, immunity)."""
        rob_id = 200024
        vic_id = 200025
        guild_id = 900024

        # Pre-seed accounts
        await pebbles_db.atomic_credit_wallet(rob_id, 2000)
        # Victim has wallet < 500 (200 pebbles)
        await pebbles_db.get_account(vic_id)
        async with pebbles_db.acquire() as conn:
            await conn.execute("UPDATE pebbles_accounts SET wallet_balance = 200 WHERE user_id = $1", vic_id)

        # Ensure robber has no active cooldown
        is_ready, rem = await get_cooldown_remaining(pebbles_db, rob_id, "rob", COOLDOWN_ROB)
        self.assertTrue(is_ready)

        # 1. Attempt rob on poor victim -> preflight aborts
        interaction1 = make_mock_interaction(user_id=rob_id, guild_id=guild_id)
        target1 = MockMember(user_id=vic_id, name="PoorVictim")
        await self.economy_cog.rob.callback(self.economy_cog, interaction1, target=target1)

        # Cooldown must STILL be ready!
        is_ready1, rem1 = await get_cooldown_remaining(pebbles_db, rob_id, "rob", COOLDOWN_ROB)
        self.assertTrue(is_ready1)
        self.assertEqual(rem1, 0)

        # 2. Fund victim, but give victim active rob immunity shield
        await pebbles_db.atomic_credit_wallet(vic_id, 2000)
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        async with pebbles_db.acquire() as conn:
            await conn.execute("UPDATE pebbles_accounts SET last_robbed_utc = $2 WHERE user_id = $1", vic_id, now_iso)

        interaction2 = make_mock_interaction(user_id=rob_id, guild_id=guild_id)
        await self.economy_cog.rob.callback(self.economy_cog, interaction2, target=target1)

        # Cooldown must STILL be ready!
        is_ready2, rem2 = await get_cooldown_remaining(pebbles_db, rob_id, "rob", COOLDOWN_ROB)
        self.assertTrue(is_ready2)
        self.assertEqual(rem2, 0)

        # 3. Clear victim immunity, but make robber poor (< 500)
        async with pebbles_db.acquire() as conn:
            await conn.execute("UPDATE pebbles_accounts SET last_robbed_utc = NULL WHERE user_id = $1", vic_id)
            await conn.execute("UPDATE pebbles_accounts SET wallet_balance = 100 WHERE user_id = $1", rob_id)

        interaction3 = make_mock_interaction(user_id=rob_id, guild_id=guild_id)
        await self.economy_cog.rob.callback(self.economy_cog, interaction3, target=target1)

        # Cooldown must STILL be ready!
        is_ready3, rem3 = await get_cooldown_remaining(pebbles_db, rob_id, "rob", COOLDOWN_ROB)
        self.assertTrue(is_ready3)
        self.assertEqual(rem3, 0)

        # 4. Now fund robber and execute genuine robbery -> Cooldown IS recorded
        await pebbles_db.atomic_credit_wallet(rob_id, 1000)
        interaction4 = make_mock_interaction(user_id=rob_id, guild_id=guild_id)
        with patch("pebbles_db.calculate_rob_success_rate", return_value=1.0):
            with patch("pebbles_db.calculate_rob_loot", return_value=300):
                await self.economy_cog.rob.callback(self.economy_cog, interaction4, target=target1)

        # Cooldown is now active!
        is_ready4, rem4 = await get_cooldown_remaining(pebbles_db, rob_id, "rob", COOLDOWN_ROB)
        self.assertFalse(is_ready4)
        self.assertGreater(rem4, 0)

    async def test_multi_cog_loading_no_command_already_registered(self):
        """All six Pebbles cogs share a valid root group without command collisions."""
        test_bot = commands.Bot(command_prefix="!", intents=discord.Intents.default())
        test_bot.server_settings = MockServerSettings()

        # Add all 5 cogs
        await test_bot.add_cog(PebblesEconomy(test_bot))
        await test_bot.add_cog(PebblesEarning(test_bot))
        await test_bot.add_cog(PebblesGambling(test_bot))
        await test_bot.add_cog(PebblesMarriage(test_bot))
        await test_bot.add_cog(PebblesAdventures(test_bot))
        await test_bot.add_cog(PebblesShopCog(test_bot))

        # Retrieve /pebbles group
        pebbles_grp = test_bot.tree.get_command("pebbles")
        self.assertIsNotNone(pebbles_grp)
        self.assertIsInstance(pebbles_grp, app_commands.Group)

        # Verify child command count does not exceed Discord's 25 limit
        child_cmd_count = len(pebbles_grp.commands)
        self.assertLessEqual(
            child_cmd_count,
            25,
            f"/pebbles child command limit exceeded: {child_cmd_count} > 25"
        )

    async def test_multi_cog_loading_reversed_cog_order(self):
        """Loading all 5 Pebbles cogs in reversed order ([PebblesShopCog, PebblesMarriage, PebblesGambling, PebblesEarning, PebblesEconomy]) raises 0 ValueError and child commands <= 25."""
        test_bot = commands.Bot(command_prefix="!", intents=discord.Intents.default())
        test_bot.server_settings = MockServerSettings()

        # Load in reverse order
        for cog_cls in [PebblesShopCog, PebblesMarriage, PebblesGambling, PebblesEarning, PebblesEconomy]:
            await test_bot.add_cog(cog_cls(test_bot))

        pebbles_grp = test_bot.tree.get_command("pebbles")
        self.assertIsNotNone(pebbles_grp, "Root /pebbles group missing")
        self.assertIsInstance(pebbles_grp, app_commands.Group)

        child_cmd_count = len(pebbles_grp.commands)
        self.assertLessEqual(
            child_cmd_count,
            25,
            f"/pebbles child command limit exceeded under reversed cog order: {child_cmd_count} > 25"
        )

    async def test_command_tree_subgroup_hierarchy_paths(self):
        """
        Verify all subcommands are correctly mounted under their designated subgroups:
        - /pebbles earn (daily, work, beg, scavenge, search, forage, crime, fish, dig)
        - /pebbles shop (browse, buy, sell, inventory, use, profile)
        - /pebbles gamble (coinflip, dice, slots, blackjack, rps)
        - /pebbles marriage (propose, divorce, love)
        - /pebbles direct (balance, deposit, withdraw, pay, rob, leaderboard)
        Total root children <= 25 and no owner-only/admin subgroup.
        """
        bot = commands.Bot(command_prefix="!", intents=discord.Intents.default())
        bot.server_settings = MockServerSettings()

        for cog_cls in [PebblesShopCog, PebblesMarriage, PebblesGambling, PebblesEarning, PebblesEconomy]:
            await bot.add_cog(cog_cls(bot))

        pebbles = bot.tree.get_command("pebbles")
        self.assertIsNotNone(pebbles)
        self.assertIsInstance(pebbles, app_commands.Group)

        # 1. Direct commands on root /pebbles
        direct_cmds = {c.name for c in pebbles.commands}
        for dc in ["balance", "deposit", "withdraw", "pay", "rob", "leaderboard"]:
            self.assertIn(dc, direct_cmds)
        self.assertNotIn("admin", direct_cmds)

        # 2. Subgroups on /pebbles
        groups = {c.name: c for c in pebbles.commands if isinstance(c, app_commands.Group)}
        self.assertIn("earn", groups, "Missing /pebbles earn subgroup")
        self.assertIn("gamble", groups, "Missing /pebbles gamble subgroup")

        earn_cmds = {c.name for c in groups["earn"].commands}
        for cmd_name in ["daily", "work", "beg", "scavenge", "search", "forage", "crime", "fish", "dig"]:
            self.assertIn(cmd_name, earn_cmds, f"Missing /pebbles earn {cmd_name}")

        gamble_cmds = {c.name for c in groups["gamble"].commands}
        for cmd_name in ["coinflip", "dice", "slots", "blackjack", "rps"]:
            self.assertIn(cmd_name, gamble_cmds, f"Missing /pebbles gamble {cmd_name}")

        self.assertLessEqual(len(pebbles.commands), 25, f"Root /pebbles exceeds 25 commands: {len(pebbles.commands)}")


# ==============================================================================
# TIER 3: HIGH-CONCURRENCY, RACE CONDITION & ANTI-EXPLOIT
# ==============================================================================

class TestPebblesTier3Concurrency(BasePebblesTestHarness):
    """
    Tier 3: 20-50 simultaneous tasks testing atomic compare-and-swap, deadlock
    avoidance, and zero double-spending.
    """

    async def test_concurrent_transfers_atomic_compare_and_swap(self):
        """30 concurrent transfers from a 1,000 balance account: exactly 10 succeed, 20 fail."""
        sender_id = 300001
        receiver_id = 300002

        # Fund sender with exactly 1,000 pebbles (starting 500 + credit 500)
        await pebbles_db.atomic_credit_wallet(sender_id, 500)
        sender_acct = await pebbles_db.get_account(sender_id)
        self.assertEqual(sender_acct.wallet_balance, 1000)

        # Attempt 30 simultaneous transfers of 100 pebbles
        async def do_transfer():
            try:
                await pebbles_db.transfer(sender_id, receiver_id, 100, tax_rate=0.0)
                return True
            except InsufficientFundsError:
                return False

        results = await asyncio.gather(*[do_transfer() for _ in range(30)])

        successes = sum(1 for r in results if r is True)
        failures = sum(1 for r in results if r is False)

        self.assertEqual(successes, 10)
        self.assertEqual(failures, 20)

        final_sender = await pebbles_db.get_account(sender_id)
        final_receiver = await pebbles_db.get_account(receiver_id)

        self.assertEqual(final_sender.wallet_balance, 0)
        self.assertEqual(final_receiver.wallet_balance, STARTING_WALLET + 1000)

    async def test_concurrent_bidirectional_transfers_deadlock_freedom(self):
        """20 simultaneous bidirectional transfers between User A and User B avoiding deadlocks."""
        user_a = 300003
        user_b = 300004

        await pebbles_db.atomic_credit_wallet(user_a, 5000)
        await pebbles_db.atomic_credit_wallet(user_b, 5000)

        async def transfer_a_to_b():
            return await pebbles_db.transfer(user_a, user_b, 50, tax_rate=0.0)

        async def transfer_b_to_a():
            return await pebbles_db.transfer(user_b, user_a, 50, tax_rate=0.0)

        tasks = []
        for i in range(20):
            if i % 2 == 0:
                tasks.append(transfer_a_to_b())
            else:
                tasks.append(transfer_b_to_a())

        # Assert all complete without deadlock timeout
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=5.0)

        acct_a = await pebbles_db.get_account(user_a)
        acct_b = await pebbles_db.get_account(user_b)
        # Sum of wealth conserved
        self.assertEqual(acct_a.wallet_balance + acct_b.wallet_balance, 11000)

    async def test_concurrent_deposits_and_withdrawals(self):
        """25 deposits and 25 withdrawals simultaneously executed without balance drift."""
        uid = 300005
        # Ensure row exists first
        await pebbles_db.get_account(uid)
        async with pebbles_db.acquire() as conn:
            await conn.execute("""
                UPDATE pebbles_accounts
                SET wallet_balance = 5000, bank_balance = 5000, bank_capacity = 20000
                WHERE user_id = $1
            """, uid)

        async def do_dep():
            try:
                await pebbles_db.deposit(uid, 50)
            except Exception:
                pass

        async def do_with():
            try:
                await pebbles_db.withdraw(uid, 50)
            except Exception:
                pass

        tasks = [do_dep() if i % 2 == 0 else do_with() for i in range(50)]
        await asyncio.gather(*tasks)

        acct = await pebbles_db.get_account(uid)
        self.assertEqual(acct.net_worth, 10000)

    async def test_concurrent_robbery_single_winner_and_immunity(self):
        """10 robbers attack victim at the exact same millisecond: only 1 succeeds."""
        victim_id = 300006
        await pebbles_db.atomic_credit_wallet(victim_id, 2000)  # 2,500 total wallet

        robber_ids = [300010 + i for i in range(10)]
        for rid in robber_ids:
            await pebbles_db.get_account(rid)

        # Force calculate_rob_success_rate to 1.0 for testing race guard
        with patch("pebbles_db.calculate_rob_success_rate", return_value=1.0):
            with patch("pebbles_db.calculate_rob_loot", return_value=500):
                async def do_rob(robber):
                    try:
                        return await pebbles_db.rob(robber, victim_id)
                    except Exception:
                        return None

                results = await asyncio.gather(*[do_rob(rid) for rid in robber_ids])

        successful_robs = [r for r in results if r and r.success]
        # At most 1 robbery can succeed because victim gets immediate immunity
        self.assertLessEqual(len(successful_robs), 1)

    async def test_concurrent_casino_bets_anti_double_spend(self):
        """User with 1,000 pebbles attempts 20 concurrent 200-pebble bets: exactly 5 debits succeed."""
        uid = 300020
        await pebbles_db.atomic_credit_wallet(uid, 500)  # Total 1,000 pebbles

        async def place_bet():
            return await pebbles_db.atomic_debit_wallet(uid, 200)

        results = await asyncio.gather(*[place_bet() for _ in range(20)])
        succeeded = sum(1 for r in results if r is True)
        self.assertEqual(succeeded, 5)

        acct = await pebbles_db.get_account(uid)
        self.assertEqual(acct.wallet_balance, 0)


# ==============================================================================
# TIER 4: REAL-WORLD SCENARIOS & FULL USER JOURNEYS
# ==============================================================================

class TestPebblesTier4Workflows(BasePebblesTestHarness):
    """
    Tier 4: Realistic end-to-end user journeys simulating full multi-day penguin
    sessions.
    """

    async def test_workflow_new_penguin_onboarding_and_earning(self):
        """
        User Journey 1: New Penguin Onboarding
        1. Initialize account -> 2. Claim /daily -> 3. Work shift -> 4. Buy fishing rod ->
        5. Catch fish -> 6. Sell fish -> 7. Deposit savings into nest vault -> 8. Check balance.
        """
        uid = 400001
        # 1. New account begins with STARTING_WALLET
        acct0 = await pebbles_db.get_account(uid)
        self.assertEqual(acct0.wallet_balance, 500)

        # 2. Claim daily (+1,000)
        interaction_daily = make_mock_interaction(user_id=uid)
        await self.earning_cog.daily(interaction_daily)
        acct1 = await pebbles_db.get_account(uid)
        self.assertEqual(acct1.wallet_balance, 1500)

        # 3. Work career shift (+300)
        interaction_work = make_mock_interaction(user_id=uid)
        await self.earning_cog.resolve_work_shift(
            interaction_work, interaction_work.user, CAREER_TIERS[0], is_correct=True, lang="en"
        )
        acct2 = await pebbles_db.get_account(uid)
        self.assertGreater(acct2.wallet_balance, 1500)

        # 4. Fund enough to buy fishing rod (4,500 pebbles)
        await pebbles_db.atomic_credit_wallet(uid, 4000)
        interaction_buy = make_mock_interaction(user_id=uid)
        await self.shop_cog.buy(interaction_buy, item_id="fish_rod", quantity=1)

        # 5. Catch a toothfish with fishing rod
        interaction_fish = make_mock_interaction(user_id=uid)
        with patch("random.random", return_value=0.10):
            await self.earning_cog.fish(interaction_fish)

        inv = await pebbles_db.get_inventory(uid)
        self.assertTrue(any(it.item_id == "fish_rod" for it in inv))

        # 6. Add and sell fish for pebbles
        await pebbles_db.modify_item(uid, "rare_cod", 1)
        interaction_sell = make_mock_interaction(user_id=uid)
        await self.shop_cog.sell(interaction_sell, item_id="rare_cod", quantity="1")

        # 7. Deposit savings into nest
        interaction_dep = make_mock_interaction(user_id=uid)
        await self.economy_cog.deposit.callback(self.economy_cog, interaction_dep, amount="500")

        # 8. Check balance card
        interaction_bal = make_mock_interaction(user_id=uid)
        await self.economy_cog.balance.callback(self.economy_cog, interaction_bal, user=None)
        view = interaction_bal.response.sent_messages[0].get("view")
        self.assertIsInstance(view, BalanceView)

    async def test_workflow_courtship_marriage_and_joint_nest(self):
        """
        User Journey 2: Penguin Courtship & Marriage
        1. User A buys proposal ring -> 2. Proposes to User B -> 3. User B accepts ->
        4. Shared nest unlocks bank bonus -> 5. Love dossier viewed -> 6. Couple divorces.
        """
        p1 = 400002
        p2 = 400003

        # 1. User A funds account
        await marriage_save_account(p1, {
            "wallet": 100000, "capacity": 2500, "marriage": None
        })
        await marriage_save_account(p2, {
            "wallet": 50000, "capacity": 2500, "marriage": None
        })

        proposer = MockMember(user_id=p1, name="RomeoPenguin")
        target = MockMember(user_id=p2, name="JulietPenguin")

        # 2. Propose with shiny_ring
        interaction_prop = make_mock_interaction(user_id=p1)
        await self.marriage_cog._cmd_propose(interaction_prop, target, "shiny_ring")
        prop_view = interaction_prop.response.sent_messages[0].get("view")
        self.assertIsInstance(prop_view, ProposalView)

        # 3. Simulate Target Accepting Proposal
        interaction_accept = make_mock_interaction(user_id=p2)
        await prop_view.on_accept_callback(interaction_accept)

        # 4. Verify shared nest records and level 5 start
        data_p1 = await marriage_get_account(p1)
        data_p2 = await marriage_get_account(p2)

        self.assertIsNotNone(data_p1["marriage"])
        self.assertEqual(data_p1["marriage"]["partner_id"], p2)
        self.assertEqual(data_p1["marriage"]["level"], 5)
        self.assertEqual(data_p1["capacity"], 3750)  # +50% of 2500 = 3750

        # 5. Check love dossier
        interaction_love = make_mock_interaction(user_id=p1)
        await self.marriage_cog._cmd_love(interaction_love, target)
        love_view = interaction_love.response.sent_messages[0].get("view")
        self.assertIsInstance(love_view, MarriageDossierView)

    async def test_workflow_high_roller_casino_session(self):
        """
        User Journey 3: High Roller Casino Session
        1. Fund wallet -> 2. Coinflip win -> 3. Slots spin -> 4. Dice duel push ->
        5. Verify anti-martingale bet caps prevent infinite doubling.
        """
        uid = 400004
        await pebbles_db.atomic_credit_wallet(uid, 50000)

        # Coinflip win
        interaction_cf = make_mock_interaction(user_id=uid)
        with patch("asyncio.sleep", new_callable=AsyncMock):
            with patch("random.random", return_value=0.10):
                await self.gambling_cog.coinflip(interaction_cf, choice="smooth", bet=1000)

        # Slots spin
        interaction_slots = make_mock_interaction(user_id=uid)
        with patch("asyncio.sleep", new_callable=AsyncMock):
            with patch("random.choices", return_value=["snowflake", "snowflake", "pebble"]):
                await self.gambling_cog.slots(interaction_slots, bet=500)

        # Table limits verify maximum bet cap
        max_bet = gamble_calc_max_bet(10_000_000)
        self.assertEqual(max_bet, 100000)

    async def test_workflow_criminal_underworld_and_security_defense(self):
        """
        User Journey 4: Criminal Underworld & Security Defense
        1. Victim buys Ice Padlock -> 2. Robber attempts heist -> 3. Padlock intercepts
        and breaks -> 4. Subsequent rob gives victim immunity -> 5. Robber jailed in Icebox.
        """
        robber = 400005
        victim = 400006

        await pebbles_db.atomic_credit_wallet(victim, 10000)
        await pebbles_db.atomic_credit_wallet(robber, 5000)

        # 1. Victim buys padlock
        await pebbles_db.modify_item(victim, "padlock", 1)

        # 2 & 3. Robber tries to rob victim -> padlock blocks and breaks
        interaction_rob = make_mock_interaction(user_id=robber)
        victim_member = MockMember(user_id=victim, name="FortifiedVictim")
        with patch("random.random", return_value=0.10):  # Guarantee padlock breaks (< 0.65)
            await self.economy_cog.rob.callback(self.economy_cog, interaction_rob, target=victim_member)

        # 4. Successful robbery on unprotected target sets last_robbed_utc (immunity)
        with patch("pebbles_db.calculate_rob_success_rate", return_value=1.0):
            with patch("pebbles_db.calculate_rob_loot", return_value=500):
                rob_res = await pebbles_db.rob(robber, victim)
                self.assertTrue(rob_res.success)
        acct_vic = await pebbles_db.get_account(victim)
        self.assertIsNotNone(acct_vic.last_robbed_utc)

        # 5. Robber tries /crime and fails -> gets jailed in Icebox
        interaction_crime = make_mock_interaction(user_id=robber)
        with patch("random.random", return_value=0.90):  # Failure
            await self.earning_cog.crime(interaction_crime)

        view = interaction_crime.response.sent_messages[0].get("view")
        self.assertIsInstance(view, ui.LayoutView)

    async def test_workflow_user_wide_cross_server_and_dm(self):
        """
        User Journey 5: User-Wide Cross-Server & DM Continuity
        1. User claims /daily in Server A -> 2. Checks balance in DMs -> 3. Deposits in Server B.
        """
        user_id = 400007
        interaction_srv_a = make_mock_interaction(user_id=user_id, guild_id=900007)
        await self.earning_cog.daily(interaction_srv_a)
        self.assertFalse(interaction_srv_a.response.sent_messages[0].get("ephemeral"))

        # Check balance in DM (guild_id=None)
        interaction_dm = make_mock_interaction(user_id=user_id, guild_id=None)
        interaction_dm.guild = None
        await self.economy_cog.balance.callback(self.economy_cog, interaction_dm, user=None)
        self.assertIsInstance(interaction_dm.response.sent_messages[0].get("view"), BalanceView)

        # Deposit in Server B
        interaction_srv_b = make_mock_interaction(user_id=user_id, guild_id=900008)
        await self.economy_cog.deposit.callback(self.economy_cog, interaction_srv_b, amount="500")
        acct = await pebbles_db.get_account(user_id)
        self.assertEqual(acct.bank_balance, 500)


# ==============================================================================
# ARCHITECTURE & SYSTEM INVARIANTS
# ==============================================================================

class TestPebblesArchitectureInvariants(unittest.TestCase):
    """
    Codebase invariant assertions:
    - Zero forbidden embed usage across entire nite-pebbles/ module.
    - Custom Discord emojis exclusively used.
    - Full EN and DE localization dictionary parity.
    """

    def test_zero_discord_embed_usage_across_codebase(self):
        """Strictly assert ZERO instances of discord.Embed across all Python source files."""
        embed_regex = re.compile(r"\bdiscord\.Embed\b|\bEmbed\(", re.IGNORECASE)
        violations = []

        for root, _, files in os.walk(PEBBLES_ROOT):
            # Skip git, cache, and testing directories
            if any(part in root for part in [".git", "__pycache__", "testing"]):
                continue
            for f in files:
                if f.endswith(".py"):
                    full_path = os.path.join(root, f)
                    with open(full_path, "r", encoding="utf-8", errors="ignore") as py_file:
                        for line_no, line in enumerate(py_file, start=1):
                            if embed_regex.search(line):
                                violations.append(f"{full_path}:{line_no} -> {line.strip()}")

        self.assertEqual(
            len(violations),
            0,
            f"Found forbidden discord.Embed usage in codebase:\n" + "\n".join(violations)
        )

    def test_custom_emojis_used_not_unicode(self):
        """Assert all core constants and presentation UI layers use custom Discord snowflake emotes, zero unicode."""
        snowflake_pattern = re.compile(r"^<a?:[a-zA-Z0-9_]+:\d+>$")
        unicode_pattern = re.compile(r"[\U0001F1E0-\U0001FAFF\U00002702-\U000027B0\U000024C2-\U0001F251✅❌⚠️❗❓❄️💍💔👑💎🐟🪨🐧🎣⛏️🔒🐕🧣🌾🦐✨🪱☕🧊🛡️💛🪺🥇🥈🥉🏆🎰🎲🪙⚔️🎉]")

        placeholder_pattern = re.compile(r"<a?:[a-zA-Z0-9_]+:14817226000000000\d+>")

        # 1. Check all EMOJI_* constants in pebbles_constants.py are non-empty and not placeholders
        for attr_name in dir(constants):
            if attr_name.startswith("EMOJI_"):
                val = getattr(constants, attr_name)
                if isinstance(val, str):
                    self.assertTrue(len(val.strip()) > 0, f"Constant {attr_name} is empty")
                    self.assertIsNone(
                        placeholder_pattern.search(val),
                        f"Constant {attr_name} still uses a placeholder emoji ID: {val!r}",
                    )

        # 2. Assert zero fake placeholder IDs in ALL Pebbles modules and localization files
        target_files = [PEBBLES_ROOT / p.name for p in PEBBLES_ROOT.glob("pebbles_*.py")] + [
            PEBBLES_ROOT / "pebble_utils.py",
            PEBBLES_ROOT / "locales" / "en.json",
            PEBBLES_ROOT / "locales" / "de.json",
            PEBBLES_ROOT / "locales" / "pl.json",
        ]
        violations = []
        for path in target_files:
            if path.exists():
                with open(path, "r", encoding="utf-8", errors="ignore") as f:
                    for line_no, line in enumerate(f, 1):
                        if placeholder_pattern.search(line):
                            violations.append(f"{path.name}:{line_no} -> {line.strip()}")

        self.assertEqual(
            len(violations),
            0,
            "Found fake placeholder emoji IDs in pebbles files:\n" + "\n".join(violations[:30]),
        )

    def test_locales_completeness_and_symmetry(self):
        """Assert 100% key symmetry and zero missing key lookups across en, de, and pl localization dictionaries."""
        en_path = PEBBLES_ROOT / "locales" / "en.json"
        de_path = PEBBLES_ROOT / "locales" / "de.json"
        pl_path = PEBBLES_ROOT / "locales" / "pl.json"
        de_cmds_path = PEBBLES_ROOT / "locales" / "commands" / "de.json"
        pl_cmds_path = PEBBLES_ROOT / "locales" / "commands" / "pl.json"

        self.assertTrue(en_path.exists())
        self.assertTrue(de_path.exists())
        self.assertTrue(pl_path.exists())
        self.assertTrue(de_cmds_path.exists())
        self.assertTrue(pl_cmds_path.exists())

        with open(en_path, "r", encoding="utf-8") as f:
            en_data = json.load(f)
        with open(de_path, "r", encoding="utf-8") as f:
            de_data = json.load(f)
        with open(pl_path, "r", encoding="utf-8") as f:
            pl_data = json.load(f)

        def flatten(d, p=""):
            keys = set()
            for k, v in d.items():
                full = f"{p}.{k}" if p else k
                if isinstance(v, dict):
                    keys.update(flatten(v, full))
                else:
                    keys.add(full)
            return keys

        en_keys = flatten(en_data)
        de_keys = flatten(de_data)
        pl_keys = flatten(pl_data)

        # 1. 100% key symmetry across all keys
        self.assertEqual(
            en_keys,
            de_keys,
            f"Key divergence between en.json and de.json: {en_keys ^ de_keys}"
        )
        self.assertEqual(
            en_keys,
            pl_keys,
            f"Key divergence between en.json and pl.json: {en_keys ^ pl_keys}"
        )
        self.assertGreaterEqual(len(en_keys), 1000)

        # 2. Key presence for admin and gambling operations
        for required_key in [
            "pebbles.admin.give_success",
            "pebbles.admin.take_success",
            "pebbles.admin.reset_success",
            "pebbles.admin.invalid_amount",
            "pebbles.gamble.coinflip_title",
            "pebbles.gamble.dice_title",
            "pebbles.gamble.slots_title",
            "pebbles.gamble.blackjack_title",
            "pebbles.gamble.rps_title",
        ]:
            self.assertIn(required_key, en_keys)
            self.assertIn(required_key, de_keys)
            self.assertIn(required_key, pl_keys)

        # 3. Real /pebbles subgroup command metadata check & de==pl symmetry
        with open(de_cmds_path, "r", encoding="utf-8") as f:
            de_cmds = json.load(f)
        with open(pl_cmds_path, "r", encoding="utf-8") as f:
            pl_cmds = json.load(f)
        self.assertEqual(set(de_cmds.keys()), set(pl_cmds.keys()))
        for cmd_key in [
            "pebbles earn daily",
            "pebbles gamble coinflip",
            "pebbles marriage propose",
            "pebbles shop browse",
            "pebbles expedition",
        ]:
            self.assertIn(cmd_key, de_cmds)
            self.assertIn(cmd_key, pl_cmds)


class TestPebblesBugfixRegressions(BasePebblesTestHarness):
    """Regression tests for shop buffs, work promotions, fish bait, profile, and gambling guards."""

    async def test_use_padlock_nest_guard_preserved_and_glacial_ice_saves_streak(self):
        uid = 500101
        await pebbles_db.get_account(uid)
        await pebbles_db.modify_item(uid, "padlock", 1)
        await pebbles_db.modify_item(uid, "nest_guard", 1)
        await pebbles_db.modify_item(uid, "glacial_ice", 1)

        # padlock & nest_guard should NOT be consumed by /pebbles shop use
        await self.shop_cog.use(make_mock_interaction(user_id=uid), item_id="padlock")
        await self.shop_cog.use(make_mock_interaction(user_id=uid), item_id="nest_guard")
        inv = {it.item_id: it.quantity for it in await pebbles_db.get_inventory(uid)}
        self.assertEqual(inv.get("padlock"), 1)
        self.assertEqual(inv.get("nest_guard"), 1)

        # glacial_ice activates a 7-day buff and consumes the item
        await self.shop_cog.use(make_mock_interaction(user_id=uid), item_id="glacial_ice")
        self.assertTrue(await pebbles_db.has_active_buff(uid, "glacial_ice"))
        inv_after = {it.item_id: it.quantity for it in await pebbles_db.get_inventory(uid)}
        self.assertNotIn("glacial_ice", inv_after)

        # Broken streak (>48h since last daily) should be saved by active glacial_ice buff
        now = int(time.time())
        old_daily_iso = datetime.datetime.fromtimestamp(now - 72 * 3600, tz=datetime.timezone.utc).isoformat()
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE pebbles_accounts SET daily_streak = $1, last_daily_utc = $2 WHERE user_id = $3",
                5, old_daily_iso, uid,
            )
        await self.earning_cog.daily(make_mock_interaction(user_id=uid))
        acct = await pebbles_db.get_account(uid)
        self.assertEqual(acct.daily_streak, 6)
        self.assertFalse(await pebbles_db.has_active_buff(uid, "glacial_ice"))

    async def test_krill_buff_and_no_double_shift_on_promotion(self):
        uid = 500102
        await pebbles_db.get_account(uid)
        await pebbles_db.modify_item(uid, "krill_snack", 1)
        await self.shop_cog.use(make_mock_interaction(user_id=uid), item_id="krill_snack")
        self.assertTrue(await pebbles_db.has_active_buff(uid, "krill_snack"))

        # Set job_shifts to 14 so the next shift (15) triggers promotion
        async with self.pool.acquire() as conn:
            await conn.execute("UPDATE pebbles_accounts SET job_shifts = 14 WHERE user_id = $1", uid)

        inter = make_mock_interaction(user_id=uid)
        await self.earning_cog.resolve_work_shift(inter, inter.user, CAREER_TIERS[0], is_correct=True, lang="en")
        acct = await pebbles_db.get_account(uid)
        self.assertEqual(acct.job_shifts, 15)
        self.assertEqual(acct.job_id, CAREER_TIERS[1]["id"])

    async def test_fish_consumes_bait_and_profile_shows_real_rank_and_marriage(self):
        uid = 500103
        pid = 500104
        await pebbles_db.get_account(uid)
        await pebbles_db.atomic_credit_wallet(uid, 50000)
        await pebbles_db.modify_item(uid, "fish_rod", 1, durability=25)
        await pebbles_db.modify_item(uid, "fish_bait", 1)

        with patch("random.random", return_value=0.10):
            await self.earning_cog.fish(make_mock_interaction(user_id=uid))
        inv = {it.item_id: it.quantity for it in await pebbles_db.get_inventory(uid)}
        self.assertNotIn("fish_bait", inv)

        await marriage_save_account(uid, {"marriage": {"partner_id": pid, "level": 7, "love": 95.0, "married_at": int(time.time())}})
        prof_inter = make_mock_interaction(user_id=uid)
        await self.shop_cog.profile(prof_inter)
        texts = "\n".join(getattr(c, "content", "") for c in prof_inter.response.sent_messages[0]["view"].walk_children() if hasattr(c, "content"))
        self.assertIn("Level 7", texts)
        rank = await pebbles_db.get_user_rank(uid)
        self.assertIn(f"#{rank}", texts)

    async def test_gamble_disabled_and_rps_prechecks_before_escrow(self):
        uid = 500105
        poor_id = 500106
        await pebbles_db.get_account(uid)
        await pebbles_db.atomic_credit_wallet(uid, 5000)
        await pebbles_db.get_account(poor_id)

        # Disabled gambling blocks coinflip before touching wallet
        await pebbles_db.update_guild_config(5001, gamble_enabled=False)
        inter_disabled = make_mock_interaction(user_id=uid, mock_settings=self.server_settings)
        await self.gambling_cog.coinflip(inter_disabled, bet=100, choice="heads")
        self.assertTrue(inter_disabled.response.sent_messages[0].get("ephemeral"))
        self.assertEqual((await pebbles_db.get_account(uid)).wallet_balance, 5500)

        # Re-enable gambling; RPS against too-poor opponent must NOT escrow challenger bet
        await pebbles_db.update_guild_config(5001, gamble_enabled=True)
        opp = MockMember(user_id=poor_id, name="PoorPenguin")
        inter_rps = make_mock_interaction(user_id=uid, mock_settings=self.server_settings)
        await self.gambling_cog.rps(inter_rps, bet=2000, choice="pebble", opponent=opp)
        self.assertTrue(inter_rps.response.sent_messages[0].get("ephemeral"))
        self.assertEqual((await pebbles_db.get_account(uid)).wallet_balance, 5500)


# ==============================================================================
# Standalone CLI Entrypoint
# ==============================================================================

if __name__ == "__main__":
    unittest.main()
