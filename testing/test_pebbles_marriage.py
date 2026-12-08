"""
nite-pebbles/testing/test_pebbles_marriage.py
=============================================
Automated Mock Unit and Integration Tests for Pebbles Marriage System (M4).
Verifies courtship rings, love decay, levels 1-69, proposal view, divorce cooldowns,
shared nest capacity boosts, guardian save perk, and economy gating without live Discord token.
"""

import sys
import os
import unittest
import asyncio
import datetime
import time
from typing import Optional, Union, Dict, Any, List, Callable
from unittest.mock import AsyncMock, MagicMock, patch

# Ensure nite-pebbles and root workspace are in sys.path
BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
WORKSPACE_DIR = os.path.abspath(os.path.join(BASE_DIR, ".."))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)
if WORKSPACE_DIR not in sys.path:
    sys.path.insert(0, WORKSPACE_DIR)

import discord
from discord.ext import commands
from discord import app_commands

from pebbles_db import pebbles_db
import pebbles_marriage
from pebbles_marriage import (
    RINGS,
    compute_current_love,
    compute_marriage_level,
    get_marriage_rank_title,
    get_marriage_perks,
    localize,
    get_pebble_account,
    save_pebble_account,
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


# ===========================================================================
# Mock In-Memory Database Harness for User Info
# ===========================================================================
class InMemoryMockDB:
    def __init__(self):
        self.store = {}

    async def get_user_info(self, user_id: int, key: str = None):
        user_dict = self.store.get(user_id, {})
        if key:
            return user_dict.get(key)
        return user_dict

    async def save_user_info(self, user_id: int, key_or_dict, value=None):
        if user_id not in self.store:
            self.store[user_id] = {}
        if isinstance(key_or_dict, dict):
            self.store[user_id].update(key_or_dict)
        else:
            self.store[user_id][key_or_dict] = value


# ===========================================================================
# Mock Discord Interaction Harness
# ===========================================================================
class MockUser:
    def __init__(self, user_id: int, name: str, bot: bool = False):
        self.id = user_id
        self.name = name
        self.display_name = name
        self.mention = f"<@{user_id}>"
        self.bot = bot
        self.display_avatar = MagicMock()
        self.display_avatar.url = f"https://cdn.discordapp.com/avatars/{user_id}/avatar.png"


class MockGuild:
    def __init__(self, guild_id: int = 12345):
        self.id = guild_id
        self.members = {}

    def get_member(self, member_id: int):
        return self.members.get(member_id)


class MockInteractionResponse:
    def __init__(self):
        self.messages_sent = []
        self.edited_messages = []
        self.modals = []

    async def send_message(self, *args, **kwargs):
        self.messages_sent.append((args, kwargs))

    async def edit_message(self, *args, **kwargs):
        self.edited_messages.append((args, kwargs))

    async def send_modal(self, modal):
        self.modals.append(modal)

    def is_done(self):
        return len(self.messages_sent) > 0 or len(self.edited_messages) > 0


class MockInteraction:
    def __init__(self, user: MockUser, guild: Optional[MockGuild] = None, channel_id: int = 999):
        self.user = user
        self.guild = guild or MockGuild()
        self.guild_id = self.guild.id
        self.channel_id = channel_id
        self.locale = discord.Locale.american_english
        self.guild_locale = discord.Locale.american_english
        self.response = MockInteractionResponse()
        self.followup = AsyncMock()
        self.edit_original_response = AsyncMock()


# ===========================================================================
# Test Cases
# ===========================================================================
class TestCourtshipRingsAndPerks(unittest.TestCase):
    """Tests courtship ring catalogue definitions, rank titles, and level perks."""

    def test_rings_exist_and_properties(self):
        self.assertEqual(len(RINGS), 4)
        for expected_id in ["smooth_peb", "polished_pebble", "shiny_ring", "golden_band"]:
            self.assertIn(expected_id, RINGS)
            ring = RINGS[expected_id]
            self.assertIn("name", ring)
            self.assertIn("cost", ring)
            self.assertIn("start_level", ring)
            self.assertIn("capacity_boost", ring)
            self.assertTrue(ring["cost"] > 0)
            self.assertTrue(ring["start_level"] >= 1)
            self.assertTrue(0.25 <= ring["capacity_boost"] <= 1.0)

    def test_starting_levels_and_boosts(self):
        self.assertEqual(RINGS["smooth_peb"]["start_level"], 1)
        self.assertEqual(RINGS["smooth_peb"]["capacity_boost"], 0.25)

        self.assertEqual(RINGS["polished_pebble"]["start_level"], 2)
        self.assertEqual(RINGS["polished_pebble"]["capacity_boost"], 0.35)

        self.assertEqual(RINGS["shiny_ring"]["start_level"], 5)
        self.assertEqual(RINGS["shiny_ring"]["capacity_boost"], 0.50)

        self.assertEqual(RINGS["golden_band"]["start_level"], 10)
        self.assertEqual(RINGS["golden_band"]["capacity_boost"], 1.00)

    def test_rank_titles_bilingual(self):
        # Level 1
        self.assertIn("Newlyweds", get_marriage_rank_title(1, "en"))
        self.assertIn("Frisch vermählt", get_marriage_rank_title(1, "de"))

        # Level 5
        self.assertIn("Cozy Nesters", get_marriage_rank_title(5, "en"))
        self.assertIn("Gemütliche Nestbauer", get_marriage_rank_title(5, "de"))

        # Level 15
        self.assertIn("Feathered Soulmates", get_marriage_rank_title(15, "en"))

        # Level 50
        self.assertIn("Guardian Penguin", get_marriage_rank_title(50, "en"))

        # Level 69
        self.assertIn("Eternal Colony", get_marriage_rank_title(69, "en"))
        self.assertIn("Ewige Kolonie", get_marriage_rank_title(69, "de"))

    def test_perks_progression(self):
        # Level 1 Perks
        p1 = get_marriage_perks(1, 0.25, "en")
        self.assertTrue(p1[0]["unlocked"]) # Nest boost unlocked
        self.assertFalse(p1[1]["unlocked"]) # Joint daily locked at lvl 1
        self.assertFalse(p1[2]["unlocked"]) # Halved decay locked

        # Level 5 Perks
        p5 = get_marriage_perks(5, 0.25, "en")
        self.assertTrue(p5[1]["unlocked"]) # Joint daily unlocked
        self.assertFalse(p5[2]["unlocked"]) # Halved decay locked

        # Level 10 Perks
        p10 = get_marriage_perks(10, 0.25, "en")
        self.assertTrue(p10[2]["unlocked"]) # Halved decay unlocked

        # Level 50 Perks
        p50 = get_marriage_perks(50, 0.25, "en")
        self.assertTrue(p50[5]["unlocked"]) # Guardian Penguin unlocked

        # Level 69 Perks
        p69 = get_marriage_perks(69, 0.25, "en")
        self.assertTrue(p69[6]["unlocked"]) # Eternal Colony unlocked


class TestLoveMeterAndDecayFormulas(unittest.TestCase):
    """Tests love meter real-time decay and marriage level time progression."""

    def test_initial_love_is_100(self):
        now = 1000000
        m = {"love": 100.0, "last_interact": now, "level": 1, "married_at": now}
        self.assertEqual(compute_current_love(m, now), 100.0)

    def test_standard_decay_5_percent_daily(self):
        t0 = 1000000
        # 1 day later (86,400s)
        t1 = t0 + 86400
        m = {"love": 100.0, "last_interact": t0, "level": 1, "married_at": t0}
        self.assertEqual(compute_current_love(m, t1), 95.0)

        # 3 days later (3 * 86,400s) -> 15% decay
        t3 = t0 + 3 * 86400
        self.assertEqual(compute_current_love(m, t3), 85.0)

    def test_level_10_halved_decay_2_point_5_percent_daily(self):
        t0 = 1000000
        # 2 days later at level 10 -> 2 * 2.5% = 5.0% decay -> 95.0%
        t2 = t0 + 2 * 86400
        m = {"love": 100.0, "last_interact": t0, "level": 10, "married_at": t0}
        self.assertEqual(compute_current_love(m, t2), 95.0)

    def test_level_69_eternal_colony_zero_decay(self):
        t0 = 1000000
        # 100 days later at level 69 -> 0% decay
        t100 = t0 + 100 * 86400
        m = {"love": 100.0, "last_interact": t0, "level": 69, "married_at": t0}
        self.assertEqual(compute_current_love(m, t100), 100.0)

    def test_love_floor_at_zero(self):
        t0 = 1000000
        # 50 days later at 5% per day -> 250% decay, clamped to 0.0
        t50 = t0 + 50 * 86400
        m = {"love": 100.0, "last_interact": t0, "level": 1, "married_at": t0}
        self.assertEqual(compute_current_love(m, t50), 0.0)

    def test_level_time_progression(self):
        t0 = 1000000
        # At start
        m = {"level": 1, "married_at": t0}
        self.assertEqual(compute_marriage_level(m, t0), 1)

        # 7 days later (+1 level)
        t7 = t0 + 7 * 86400
        self.assertEqual(compute_marriage_level(m, t7), 2)

        # 28 days later (+4 levels) -> Level 5
        t28 = t0 + 28 * 86400
        self.assertEqual(compute_marriage_level(m, t28), 5)

        # 700 days later -> capped at 69
        t700 = t0 + 700 * 86400
        self.assertEqual(compute_marriage_level(m, t700), 69)


class TestProposalAndMarriageLifecycle(unittest.IsolatedAsyncioTestCase):
    """Tests the full proposal, accept, decline, timeout, and divorce lifecycles."""

    async def asyncSetUp(self):
        self.pool = pebbles_db.set_mock_pool()
        await pebbles_db.ensure_tables()
        self.bot = commands.Bot(command_prefix="!", intents=discord.Intents.default())
        self.cog = PebblesMarriage(self.bot)
        self.proposer = MockUser(1001, "PenguinPiper")
        self.target = MockUser(2002, "GentooGrace")

    async def test_propose_to_self_rejected(self):
        interaction = MockInteraction(self.proposer)
        await self.cog._cmd_propose(interaction, self.proposer, "smooth_peb")
        self.assertTrue(len(interaction.response.messages_sent) > 0)
        args, kwargs = interaction.response.messages_sent[0]
        self.assertTrue(kwargs.get("ephemeral", False))

    async def test_propose_to_bot_rejected(self):
        bot_target = MockUser(9999, "RobotPenguin", bot=True)
        interaction = MockInteraction(self.proposer)
        await self.cog._cmd_propose(interaction, bot_target, "smooth_peb")
        self.assertTrue(len(interaction.response.messages_sent) > 0)
        args, kwargs = interaction.response.messages_sent[0]
        self.assertTrue(kwargs.get("ephemeral", False))

    async def test_propose_already_married_rejected(self):
        # Mark proposer as already married
        await save_pebble_account(1001, {
            "wallet": 10000,
            "marriage": {"partner_id": 8888, "level": 1, "love": 100.0}
        })
        interaction = MockInteraction(self.proposer)
        await self.cog._cmd_propose(interaction, self.target, "smooth_peb")
        args, kwargs = interaction.response.messages_sent[0]
        self.assertTrue(kwargs.get("ephemeral", False))

    async def test_propose_target_already_married_rejected(self):
        # Mark target as already married
        await save_pebble_account(2002, {
            "wallet": 10000,
            "marriage": {"partner_id": 7777, "level": 2, "love": 100.0}
        })
        interaction = MockInteraction(self.proposer)
        await self.cog._cmd_propose(interaction, self.target, "smooth_peb")
        args, kwargs = interaction.response.messages_sent[0]
        self.assertTrue(kwargs.get("ephemeral", False))

    async def test_propose_remarry_cooldown_rejected(self):
        now = int(time.time())
        # Proposer on cooldown
        await save_pebble_account(1001, {
            "wallet": 50000,
            "marriage_cooldown_until": now + 50000,
            "marriage": None
        })
        interaction = MockInteraction(self.proposer)
        await self.cog._cmd_propose(interaction, self.target, "smooth_peb")
        args, kwargs = interaction.response.messages_sent[0]
        self.assertTrue(kwargs.get("ephemeral", False))

    async def test_propose_insufficient_funds_rejected(self):
        # Smooth pebble costs 1,000; user only has 100
        await save_pebble_account(1001, {
            "wallet": 100,
            "marriage": None,
            "inventory": {}
        })
        interaction = MockInteraction(self.proposer)
        await self.cog._cmd_propose(interaction, self.target, "smooth_peb")
        args, kwargs = interaction.response.messages_sent[0]
        self.assertTrue(kwargs.get("ephemeral", False))

    async def test_proposal_accept_flow(self):
        # Fund proposer with 5,000 pebbles (for polished pebble)
        await save_pebble_account(1001, {
            "wallet": 5000,
            "capacity": 2500,
            "marriage": None,
            "inventory": {}
        })
        await save_pebble_account(2002, {
            "wallet": 1000,
            "capacity": 2500,
            "marriage": None,
            "inventory": {}
        })

        interaction = MockInteraction(self.proposer)
        await self.cog._cmd_propose(interaction, self.target, "polished_pebble")

        # Verify proposal card posted
        self.assertEqual(len(interaction.response.messages_sent), 1)
        args, kwargs = interaction.response.messages_sent[0]
        view = kwargs["view"]
        self.assertIsInstance(view, ProposalView)

        # Proposer wallet should be debited in escrow (5000 - 5000 = 0)
        acct_a_escrow = await get_pebble_account(1001)
        self.assertEqual(acct_a_escrow["wallet"], 0)

        # Target accepts the proposal
        accept_interaction = MockInteraction(self.target)
        await view.on_accept_callback(accept_interaction)

        # Verify marriage records initialized for both
        acct_a = await get_pebble_account(1001)
        acct_b = await get_pebble_account(2002)

        self.assertIsNotNone(acct_a["marriage"])
        self.assertIsNotNone(acct_b["marriage"])
        self.assertEqual(acct_a["marriage"]["partner_id"], 2002)
        self.assertEqual(acct_b["marriage"]["partner_id"], 1001)

        # Polished pebble starts at Level 2 with +35% capacity boost
        self.assertEqual(acct_a["marriage"]["level"], 2)
        self.assertEqual(acct_a["marriage"]["capacity_boost"], 0.35)
        self.assertEqual(acct_a["capacity"], int(2500 * 1.35))
        self.assertEqual(acct_b["capacity"], int(2500 * 1.35))

    async def test_proposal_decline_refunds_funds(self):
        # Fund proposer with 100,000 pebbles for Golden Band
        await save_pebble_account(1001, {
            "wallet": 100000,
            "capacity": 2500,
            "marriage": None,
            "inventory": {}
        })

        interaction = MockInteraction(self.proposer)
        await self.cog._cmd_propose(interaction, self.target, "golden_band")
        view = interaction.response.messages_sent[0][1]["view"]

        # Escrow holds 100,000
        acct_pre = await get_pebble_account(1001)
        self.assertEqual(acct_pre["wallet"], 0)

        # Target declines
        decline_interaction = MockInteraction(self.target)
        await view.on_decline_callback(decline_interaction)

        # Proposer should be 100% refunded
        acct_post = await get_pebble_account(1001)
        self.assertEqual(acct_post["wallet"], 100000)
        self.assertIsNone(acct_post["marriage"])

    async def test_proposal_timeout_refunds_funds(self):
        await save_pebble_account(1001, {
            "wallet": 25000,
            "capacity": 2500,
            "marriage": None,
            "inventory": {}
        })

        interaction = MockInteraction(self.proposer)
        await self.cog._cmd_propose(interaction, self.target, "shiny_ring")
        view = interaction.response.messages_sent[0][1]["view"]

        # Timeout triggered
        await view.on_timeout()

        # Proposer should be 100% refunded
        acct_post = await get_pebble_account(1001)
        self.assertEqual(acct_post["wallet"], 25000)
        self.assertIsNone(acct_post["marriage"])

    async def test_divorce_lifecycle_and_cooldown(self):
        now = int(time.time())
        # Married with shiny ring (+50% capacity: 2500 * 1.5 = 3750)
        m_a = {"partner_id": 2002, "level": 5, "capacity_boost": 0.50, "married_at": now - 100000}
        m_b = {"partner_id": 1001, "level": 5, "capacity_boost": 0.50, "married_at": now - 100000}

        await save_pebble_account(1001, {"wallet": 500, "capacity": 3750, "marriage": m_a})
        await save_pebble_account(2002, {"wallet": 500, "capacity": 3750, "marriage": m_b})

        interaction = MockInteraction(self.proposer)
        await self.cog._cmd_divorce(interaction)

        # Confirm divorce
        confirm_view = interaction.response.messages_sent[0][1]["view"]
        self.assertIsInstance(confirm_view, DivorceConfirmView)

        confirm_interaction = MockInteraction(self.proposer)
        await confirm_view.on_confirm_callback(confirm_interaction)

        # Verify marriage records dissolved
        acct_a = await get_pebble_account(1001)
        acct_b = await get_pebble_account(2002)

        self.assertIsNone(acct_a["marriage"])
        self.assertIsNone(acct_b["marriage"])

        # Capacity boost reset back to 2500
        self.assertEqual(acct_a["capacity"], 2500)
        self.assertEqual(acct_b["capacity"], 2500)

        # 7-day cooldown applied to both
        self.assertTrue(acct_a["marriage_cooldown_until"] >= now + REMARRY_COOLDOWN_SECONDS - 5)
        self.assertTrue(acct_b["marriage_cooldown_until"] >= now + REMARRY_COOLDOWN_SECONDS - 5)

    async def test_shop_ring_inventory_and_gift_ledger(self):
        """Owning a ring in pebbles_db inventory consumes it instead of charging wallet; GiftPebblesModal logs ledger."""
        u1, u2 = 91001, 92002
        p_user = MockUser(u1, "PenguinPiper")
        t_user = MockUser(u2, "GentooGrace")
        await save_pebble_account(u1, {"wallet": 200, "capacity": 2500, "marriage": None})
        await save_pebble_account(u2, {"wallet": 500, "capacity": 2500, "marriage": None})
        await pebbles_db.modify_item(u1, "smooth_peb", 1)

        interaction = MockInteraction(p_user)
        await self.cog._cmd_propose(interaction, t_user, "smooth_peb")
        view = interaction.response.messages_sent[0][1]["view"]
        self.assertIsInstance(view, ProposalView)

        # Wallet untouched because ring was consumed from inventory
        acct_after_prop = await get_pebble_account(u1)
        self.assertEqual(acct_after_prop["wallet"], 200)
        inv = await pebbles_db.get_inventory(u1)
        self.assertFalse(any(it.item_id == "smooth_peb" for it in inv))

        await view.on_accept_callback(MockInteraction(t_user))

        # Test GiftPebblesModal transfers pebbles and records transaction in pebbles_transactions
        wallet_before_gift = (await pebbles_db.get_account(u1)).wallet_balance
        partner_before_gift = (await pebbles_db.get_account(u2)).wallet_balance
        modal = pebbles_marriage.GiftPebblesModal(u2, "GentooGrace", "en")
        with patch.object(type(modal.amount_input), "value", new="100"):
            await modal.on_submit(MockInteraction(p_user))

        acct_a = await pebbles_db.get_account(u1)
        acct_b = await pebbles_db.get_account(u2)
        self.assertEqual(acct_a.wallet_balance, wallet_before_gift - 100)
        self.assertEqual(acct_b.wallet_balance, partner_before_gift + 100)
        async with self.pool.acquire() as conn:
            txs = await conn.fetch(
                "SELECT transaction_type, amount FROM pebbles_transactions WHERE sender_id = $1",
                u1,
            )
        self.assertTrue(any(tx["transaction_type"] == "marriage_gift" and tx["amount"] == 100 for tx in txs))


class TestLoveDossierAndInteraction(unittest.IsolatedAsyncioTestCase):
    """Tests /pebbles love dossier, nuzzle affection, and gifting."""

    async def asyncSetUp(self):
        self.pool = pebbles_db.set_mock_pool()
        await pebbles_db.ensure_tables()
        self.bot = commands.Bot(command_prefix="!", intents=discord.Intents.default())
        self.cog = PebblesMarriage(self.bot)
        self.user = MockUser(3003, "AdelieAlex")
        self.partner = MockUser(4004, "GentooGina")

    async def test_love_command_unmarried_info(self):
        await save_pebble_account(3003, {"marriage": None})
        interaction = MockInteraction(self.user)
        await self.cog._cmd_love(interaction)
        args, kwargs = interaction.response.messages_sent[0]
        self.assertTrue(kwargs.get("ephemeral", False))

    async def test_love_command_married_dossier(self):
        now = int(time.time())
        m = {
            "partner_id": 4004,
            "partner_name": "GentooGina",
            "level": 5,
            "love": 90.0,
            "married_at": now - 30 * 86400,
            "last_interact": now - 3600,
            "ring": "shiny_ring",
            "capacity_boost": 0.50,
        }
        await save_pebble_account(3003, {"marriage": m})
        await save_pebble_account(4004, {"marriage": m})

        interaction = MockInteraction(self.user)
        await self.cog._cmd_love(interaction, self.partner)

        self.assertEqual(len(interaction.response.messages_sent), 1)
        view = interaction.response.messages_sent[0][1]["view"]
        self.assertIsInstance(view, MarriageDossierView)

    async def test_nuzzle_interaction_replenishes_love(self):
        now = int(time.time())
        m_a = {
            "partner_id": 4004,
            "level": 2,
            "love": 70.0,
            "married_at": now - 50000,
            "last_interact": now - 50000,
            "last_nuzzle": 0,
        }
        m_b = {
            "partner_id": 3003,
            "level": 2,
            "love": 70.0,
            "married_at": now - 50000,
            "last_interact": now - 50000,
            "last_nuzzle": 0,
        }
        await save_pebble_account(3003, {"marriage": m_a})
        await save_pebble_account(4004, {"marriage": m_b})

        view = MarriageDossierView(self.user, self.partner, m_a, "en", self.cog)
        nuzzle_interaction = MockInteraction(self.user)
        await view._handle_nuzzle(nuzzle_interaction)

        # Love should be replenished by +10%
        acct_a = await get_pebble_account(3003)
        self.assertTrue(acct_a["marriage"]["love"] >= 75.0)


class TestPublicHelperFunctions(unittest.IsolatedAsyncioTestCase):
    """Tests the public API helpers consumed by other modules."""

    async def asyncSetUp(self):
        self.pool = pebbles_db.set_mock_pool()
        await pebbles_db.ensure_tables()

    async def test_get_marriage_data_and_bonuses(self):
        now = int(time.time())
        m = {
            "partner_id": 2002,
            "level": 10,
            "love": 100.0,
            "married_at": now - 70 * 86400, # 10 weeks ago -> level 10 + 10 = 20
            "capacity_boost": 0.50,
        }
        await save_pebble_account(1001, {"marriage": m})

        # Test get_marriage_data
        data = await get_marriage_data(1001)
        self.assertIsNotNone(data)
        self.assertTrue(data["computed_level"] >= 10)

        # Test shared nest bonus
        nest_bonus = await get_shared_nest_bonus(1001)
        self.assertTrue(nest_bonus >= 0.50)

        # Test joint daily bonus (Level >= 10 grants +15% or +25%)
        daily_bonus = await get_joint_daily_bonus(1001)
        self.assertTrue(daily_bonus >= 0.15)

    async def test_guardian_save_perk(self):
        now = int(time.time())
        # Not level 50 -> guardian save is False
        m_low = {"partner_id": 2002, "level": 10, "love": 100.0, "married_at": now}
        await save_pebble_account(1001, {"marriage": m_low})
        self.assertFalse(await check_guardian_save(1001))

        # Level 50 with 100% love -> roll may trigger (mock random to 0.01)
        m_high = {"partner_id": 2002, "level": 50, "love": 100.0, "married_at": now}
        await save_pebble_account(5005, {"marriage": m_high})
        with patch("random.random", return_value=0.01):
            self.assertTrue(await check_guardian_save(5005))
        with patch("random.random", return_value=0.50):
            self.assertFalse(await check_guardian_save(5005))

    async def test_replenish_love_helper(self):
        now = int(time.time())
        m_a = {"partner_id": 2002, "level": 1, "love": 50.0, "married_at": now, "last_interact": now}
        m_b = {"partner_id": 1001, "level": 1, "love": 50.0, "married_at": now, "last_interact": now}
        await save_pebble_account(1001, {"marriage": m_a})
        await save_pebble_account(2002, {"marriage": m_b})

        res = await replenish_love(1001, 15.0)
        self.assertTrue(res)

        acct_a = await get_pebble_account(1001)
        self.assertEqual(acct_a["marriage"]["love"], 65.0)


if __name__ == "__main__":
    unittest.main()
