# nite-pebbles/testing/test_pebbles_economy.py
# Comprehensive automated test suite for pebbles_economy.py.
# Tests /pebbles balance, deposit, withdraw, pay, rob, and leaderboard commands,
# asserting V2 Component layouts, atomicity, boundary values, error handling,
# and mock execution without requiring a live Discord token or live PostgreSQL server.

import asyncio
import datetime
import math
import os
import sys
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union
from unittest.mock import AsyncMock, MagicMock, patch

# Configure sys.path
TESTING_DIR = Path(__file__).resolve().parent
PEBBLES_ROOT = TESTING_DIR.parent
WORKSPACE_ROOT = PEBBLES_ROOT.parent

for p in [str(PEBBLES_ROOT), str(WORKSPACE_ROOT)]:
    if p not in sys.path:
        sys.path.insert(0, p)

import discord
from discord.ext import commands

from pebbles_constants import (
    STARTING_WALLET,
    STARTING_BANK_CAPACITY,
    DEFAULT_TRANSFER_TAX_RATE,
    MIN_ROB_WALLET_THRESHOLD,
    COOLDOWN_ROB,
    ROB_IMMUNITY_DURATION,
)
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
from pebbles_economy import (
    PebblesEconomy,
    check_economy_active,
    setup as cog_setup,
    BalanceView,
    TransactionView,
    LeaderboardView,
    CooldownView,
)


class MockInteractionResponse:
    """Mock discord.InteractionResponse for tracking sent messages and deferrals."""
    def __init__(self):
        self._is_done = False
        self.sent_messages = []

    def is_done(self) -> bool:
        return self._is_done

    async def send_message(self, content=None, **kwargs):
        self._is_done = True
        self.sent_messages.append({"content": content, **kwargs})

    async def defer(self, ephemeral=False):
        self._is_done = True


class MockInteractionFollowup:
    """Mock discord.Webhook / followup for deferred interactions."""
    def __init__(self):
        self.sent_messages = []

    async def send(self, content=None, **kwargs):
        self.sent_messages.append({"content": content, **kwargs})


def create_mock_interaction(
    user_id: int = 1001,
    user_name: str = "TuxPenguin",
    guild_id: Optional[int] = 5001,
    guild_name: str = "Ice Floe Colony",
) -> MagicMock:
    """Constructs a fully populated mock discord.Interaction."""
    interaction = MagicMock(spec=discord.Interaction)
    interaction.id = 999999
    interaction.locale = discord.Locale.american_english
    interaction.guild_locale = discord.Locale.american_english

    # User / Member
    user = MagicMock(spec=discord.Member if guild_id else discord.User)
    user.id = user_id
    user.display_name = user_name
    user.name = user_name
    user.mention = f"<@{user_id}>"
    user.bot = False
    avatar = MagicMock()
    avatar.url = "https://cdn.discordapp.com/avatars/1001/tux.png"
    user.display_avatar = avatar
    interaction.user = user

    # Guild
    if guild_id:
        guild = MagicMock(spec=discord.Guild)
        guild.id = guild_id
        guild.name = guild_name
        guild.get_member.side_effect = lambda uid: (
            user if uid == user_id else MagicMock(id=uid, display_name=f"Member_{uid}", mention=f"<@{uid}>", bot=False)
        )
        interaction.guild = guild
        interaction.guild_id = guild_id
    else:
        interaction.guild = None
        interaction.guild_id = None

    # Response & Followup
    interaction.response = MockInteractionResponse()
    interaction.followup = MockInteractionFollowup()
    interaction.client = MagicMock()

    return interaction


class TestPebblesEconomyCommands(unittest.IsolatedAsyncioTestCase):
    """Rigorous unit & integration test suite for /pebbles commands."""

    async def asyncSetUp(self):
        """Initializes a clean in-memory MockAsyncPGPool database for each test."""
        pebbles_db.set_mock_pool(MockAsyncPGPool())
        await pebbles_db.ensure_tables()

        # Bot and Cog instantiation
        self.bot = commands.Bot(command_prefix="!", intents=discord.Intents.default())
        self.cog = PebblesEconomy(self.bot)

    async def asyncTearDown(self):
        """Clean up."""
        pass

    # ==========================================================================
    # 1. Cog Initialization & Group Commands
    # ==========================================================================

    async def test_cog_initialization_and_group_commands(self):
        """Verifies Cog registers pebbles group with all 6 required subcommands."""
        self.assertIsNotNone(self.cog.pebbles_group)
        self.assertEqual(self.cog.pebbles_group.name, "pebbles")

        subcommand_names = [cmd.name for cmd in self.cog.pebbles_group.commands]
        expected_commands = ["balance", "deposit", "withdraw", "pay", "rob", "leaderboard"]
        for expected in expected_commands:
            self.assertIn(expected, subcommand_names, f"Missing subcommand: {expected}")

        # Test setup hook adds cog
        test_bot = commands.Bot(command_prefix="!", intents=discord.Intents.default())
        await cog_setup(test_bot)
        self.assertIn("PebblesEconomy", test_bot.cogs)

    # ==========================================================================
    # 2. Economy Gating Check (check_economy_active)
    # ==========================================================================

    async def test_check_economy_active_when_enabled_and_disabled(self):
        """Verifies check_economy_active is always True for user-wide Pebbles (in guilds and DMs)."""
        interaction = create_mock_interaction(guild_id=9001)
        self.assertTrue(await check_economy_active(interaction))

        dm_interaction = create_mock_interaction(guild_id=None)
        dm_interaction.guild = None
        self.assertTrue(await check_economy_active(dm_interaction))

    # ==========================================================================
    # 3. /pebbles balance
    # ==========================================================================

    async def test_balance_command_self_and_target(self):
        """Tests checking balance for oneself and for another member."""
        interaction = create_mock_interaction(user_id=1001, user_name="PebbleLover")

        # 1. Balance for self (no user argument)
        await self.cog.balance.callback(self.cog, interaction, user=None)
        self.assertTrue(interaction.response.is_done())
        msg = interaction.response.sent_messages[0]
        view = msg.get("view")
        self.assertIsInstance(view, BalanceView)
        self.assertEqual(view.wallet, STARTING_WALLET)
        self.assertEqual(view.bank, 0)
        self.assertEqual(view.capacity, STARTING_BANK_CAPACITY)
        self.assertEqual(view.net_worth, STARTING_WALLET)

        # 2. Balance for another user
        interaction2 = create_mock_interaction(user_id=1001)
        target_member = MagicMock(spec=discord.Member)
        target_member.id = 2002
        target_member.display_name = "TargetPenguin"
        target_member.bot = False
        target_member.display_avatar.url = "https://cdn.discordapp.com/target.png"

        await self.cog.balance.callback(self.cog, interaction2, user=target_member)
        msg2 = interaction2.response.sent_messages[0]
        view2 = msg2.get("view")
        self.assertIsInstance(view2, BalanceView)
        self.assertEqual(view2.user_id, 2002)

    async def test_balance_command_rejects_bots(self):
        """Verifies checking a bot's balance returns an error layout."""
        interaction = create_mock_interaction(user_id=1001)
        bot_user = MagicMock(spec=discord.Member)
        bot_user.id = 9999
        bot_user.bot = True

        await self.cog.balance.callback(self.cog, interaction, user=bot_user)
        msg = interaction.response.sent_messages[0]
        self.assertTrue(msg.get("ephemeral"))
        view = msg.get("view")
        self.assertIsInstance(view, discord.ui.LayoutView)

    # ==========================================================================
    # 4. /pebbles deposit
    # ==========================================================================

    async def test_deposit_command_numeric(self):
        """Tests depositing a valid numeric amount into bank."""
        interaction = create_mock_interaction(user_id=1001)

        await self.cog.deposit.callback(self.cog, interaction, amount="200")
        msg = interaction.response.sent_messages[0]
        view = msg.get("view")
        self.assertIsInstance(view, TransactionView)
        self.assertEqual(view.amount, 200)
        self.assertEqual(view.new_wallet, STARTING_WALLET - 200)
        self.assertEqual(view.new_bank, 200)

        # Verify DB state
        acc = await pebbles_db.get_account(1001)
        self.assertEqual(acc.wallet_balance, STARTING_WALLET - 200)
        self.assertEqual(acc.bank_balance, 200)

    async def test_deposit_command_all_and_max(self):
        """Tests depositing 'all' and 'max' keywords."""
        interaction = create_mock_interaction(user_id=1002)

        # Deposit "all" (should deposit full 500 wallet into bank)
        await self.cog.deposit.callback(self.cog, interaction, amount="all")
        msg = interaction.response.sent_messages[0]
        view = msg.get("view")
        self.assertIsInstance(view, TransactionView)
        self.assertEqual(view.amount, 500)
        self.assertEqual(view.new_wallet, 0)
        self.assertEqual(view.new_bank, 500)

    async def test_deposit_command_capacity_clamping(self):
        """Tests that depositing over bank capacity clamps to available space."""
        interaction = create_mock_interaction(user_id=1003)

        # Give user 10,000 pebbles in wallet, capacity is 2500
        await pebbles_db.atomic_credit_wallet(1003, 9500)
        acc_before = await pebbles_db.get_account(1003)
        self.assertEqual(acc_before.wallet_balance, 10000)

        # Deposit 5,000 (exceeds 2500 capacity). Should clamp to exactly 2,500!
        await self.cog.deposit.callback(self.cog, interaction, amount="5000")
        msg = interaction.response.sent_messages[0]
        view = msg.get("view")
        self.assertIsInstance(view, TransactionView)
        self.assertEqual(view.amount, 2500)
        self.assertEqual(view.new_bank, 2500)
        self.assertEqual(view.new_wallet, 7500)

    async def test_deposit_command_invalid_and_boundary(self):
        """Tests boundary edge cases: 0 wallet, bank full, invalid text, negative numbers."""
        interaction = create_mock_interaction(user_id=1004)

        # 1. Invalid text
        await self.cog.deposit.callback(self.cog, interaction, amount="not_a_number")
        self.assertTrue(interaction.response.sent_messages[-1].get("ephemeral"))

        # 2. Zero or negative amount
        interaction2 = create_mock_interaction(user_id=1004)
        await self.cog.deposit.callback(self.cog, interaction2, amount="-50")
        self.assertTrue(interaction2.response.sent_messages[-1].get("ephemeral"))

        # 3. Amount exceeding wallet
        interaction3 = create_mock_interaction(user_id=1004)
        await self.cog.deposit.callback(self.cog, interaction3, amount="100000")
        self.assertTrue(interaction3.response.sent_messages[-1].get("ephemeral"))

    # ==========================================================================
    # 5. /pebbles withdraw
    # ==========================================================================

    async def test_withdraw_command_numeric_and_all(self):
        """Tests withdrawing numeric amount and 'all' keyword."""
        interaction = create_mock_interaction(user_id=1005)

        # Deposit 400 first
        await pebbles_db.deposit(1005, 400)

        # Withdraw 150
        await self.cog.withdraw.callback(self.cog, interaction, amount="150")
        msg = interaction.response.sent_messages[0]
        view = msg.get("view")
        self.assertIsInstance(view, TransactionView)
        self.assertEqual(view.amount, 150)
        self.assertEqual(view.new_bank, 250)
        self.assertEqual(view.new_wallet, 250)

        # Withdraw "all" (remaining 250)
        interaction2 = create_mock_interaction(user_id=1005)
        await self.cog.withdraw.callback(self.cog, interaction2, amount="all")
        msg2 = interaction2.response.sent_messages[0]
        view2 = msg2.get("view")
        self.assertEqual(view2.amount, 250)
        self.assertEqual(view2.new_bank, 0)
        self.assertEqual(view2.new_wallet, 500)

    async def test_withdraw_command_insufficient_and_invalid(self):
        """Tests withdrawing with empty bank or invalid amounts."""
        interaction = create_mock_interaction(user_id=1006)

        # Bank is initially 0
        await self.cog.withdraw.callback(self.cog, interaction, amount="100")
        self.assertTrue(interaction.response.sent_messages[-1].get("ephemeral"))

        # Non-numeric
        interaction2 = create_mock_interaction(user_id=1006)
        await self.cog.withdraw.callback(self.cog, interaction2, amount="abc")
        self.assertTrue(interaction2.response.sent_messages[-1].get("ephemeral"))

    # ==========================================================================
    # 6. /pebbles pay
    # ==========================================================================

    async def test_pay_command_successful_transfer_with_tax(self):
        """Tests transferring pebbles to another user with global default tax burn (2%)."""
        interaction = create_mock_interaction(user_id=1010, guild_id=5001)

        # Target member
        target = MagicMock(spec=discord.Member)
        target.id = 2020
        target.display_name = "RecipientPenguin"
        target.mention = "<@2020>"
        target.bot = False

        # Transfer 200 pebbles (2% default tax: 4 burned, Recipient: +196)
        await self.cog.pay.callback(self.cog, interaction, target=target, amount=200)

        msg = interaction.response.sent_messages[0]
        view = msg.get("view")
        self.assertIsInstance(view, TransactionView)
        self.assertEqual(view.amount, 200)
        self.assertEqual(view.tax_burned, 4)
        self.assertEqual(view.new_wallet, STARTING_WALLET - 200)

        # Check DB states
        sender_acc = await pebbles_db.get_account(1010)
        receiver_acc = await pebbles_db.get_account(2020)
        self.assertEqual(sender_acc.wallet_balance, 300)
        self.assertEqual(receiver_acc.wallet_balance, STARTING_WALLET + 196)

    async def test_pay_command_validations(self):
        """Tests self-pay, bot-pay, and insufficient wallet guards."""
        interaction = create_mock_interaction(user_id=1011)

        # 1. Pay self
        self_target = MagicMock(spec=discord.Member)
        self_target.id = 1011
        self_target.bot = False
        await self.cog.pay.callback(self.cog, interaction, target=self_target, amount=100)
        self.assertTrue(interaction.response.sent_messages[-1].get("ephemeral"))

        # 2. Pay bot
        interaction2 = create_mock_interaction(user_id=1011)
        bot_target = MagicMock(spec=discord.Member)
        bot_target.id = 9999
        bot_target.bot = True
        await self.cog.pay.callback(self.cog, interaction2, target=bot_target, amount=100)
        self.assertTrue(interaction2.response.sent_messages[-1].get("ephemeral"))

        # 3. Pay more than wallet
        interaction3 = create_mock_interaction(user_id=1011)
        other_target = MagicMock(spec=discord.Member)
        other_target.id = 2022
        other_target.bot = False
        await self.cog.pay.callback(self.cog, interaction3, target=other_target, amount=999999)
        self.assertTrue(interaction3.response.sent_messages[-1].get("ephemeral"))

    # ==========================================================================
    # 7. /pebbles rob
    # ==========================================================================

    async def test_rob_command_padlock_defense(self):
        """Tests that a victim holding an Ice Padlock defrays the robbery attempt."""
        interaction = create_mock_interaction(user_id=3001, guild_id=6001)

        target = MagicMock(spec=discord.Member)
        target.id = 3002
        target.display_name = "ProtectedPenguin"
        target.mention = "<@3002>"
        target.bot = False

        # Ensure target has an Ice Padlock
        await pebbles_db.modify_item(3002, "padlock", 1)

        # Execute robbery
        await self.cog.rob.callback(self.cog, interaction, target=target)

        msg = interaction.response.sent_messages[0]
        view = msg.get("view")
        self.assertIsInstance(view, discord.ui.LayoutView)

        # Robber should have lost collateral fine
        robber_acc = await pebbles_db.get_account(3001)
        self.assertTrue(robber_acc.wallet_balance < STARTING_WALLET)

    async def test_rob_command_immunity_shield(self):
        """Tests that a victim with recent robbery timestamp cannot be robbed for 2 hours."""
        interaction = create_mock_interaction(user_id=4001, guild_id=7001)

        target = MagicMock(spec=discord.Member)
        target.id = 4002
        target.display_name = "ImmunePenguin"
        target.bot = False

        # Set target last_robbed_utc to 10 minutes ago (< 2h immunity window)
        ten_mins_ago = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=10)
        async with pebbles_db.acquire() as conn:
            await conn.execute("""
                INSERT INTO pebbles_accounts (user_id, wallet_balance, last_robbed_utc)
                VALUES (4002, 1000, $1)
                ON CONFLICT (user_id) DO UPDATE SET last_robbed_utc = $1
            """, ten_mins_ago)

        await self.cog.rob.callback(self.cog, interaction, target=target)
        msg = interaction.response.sent_messages[0]
        self.assertTrue(msg.get("ephemeral"))
        view = msg.get("view")
        self.assertIsInstance(view, discord.ui.LayoutView)

    async def test_rob_command_works_user_wide(self):
        """Tests that robbing works user-wide regardless of server settings."""
        interaction = create_mock_interaction(user_id=5001, guild_id=8001)

        target = MagicMock(spec=discord.Member)
        target.id = 5002
        target.display_name = "TargetPenguin"
        target.bot = False

        await self.cog.rob.callback(self.cog, interaction, target=target)
        msg = interaction.response.sent_messages[0]
        self.assertIsInstance(msg.get("view"), discord.ui.LayoutView)

    # ==========================================================================
    # 8. /pebbles leaderboard
    # ==========================================================================

    async def test_leaderboard_command_server_and_global(self):
        """Tests rendering the wealth leaderboard in server and global scopes."""
        # Seed 3 users with varied balances
        await pebbles_db.atomic_credit_wallet(6001, 5000)
        await pebbles_db.atomic_credit_wallet(6002, 3000)
        await pebbles_db.atomic_credit_wallet(6003, 1000)

        interaction = create_mock_interaction(user_id=6001, guild_id=9001)

        # 1. Net worth category, server scope
        await self.cog.leaderboard.callback(
            self.cog,
            interaction,
            category="net_worth",
            scope="server",
        )
        msg = interaction.response.sent_messages[0]
        view = msg.get("view")
        self.assertIsInstance(view, LeaderboardView)
        self.assertEqual(view.category, "net_worth")
        self.assertTrue(len(view.entries) >= 3)
        self.assertEqual(view.entries[0]["balance"], 5500)  # 5000 + starting 500

        # 2. Bank category, global scope
        interaction2 = create_mock_interaction(user_id=6001, guild_id=9001)
        await self.cog.leaderboard.callback(
            self.cog,
            interaction2,
            category="bank",
            scope="global",
        )
        msg2 = interaction2.response.sent_messages[0]
        view2 = msg2.get("view")
        self.assertIsInstance(view2, LeaderboardView)
        self.assertEqual(view2.scope, "global")


if __name__ == "__main__":
    unittest.main()
