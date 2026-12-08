# nite-pebbles/testing/test_pebbles_db.py
# Verification test suite for pebbles_constants.py and pebbles_db.py

import asyncio
import sys
import os
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from pebbles_constants import (
    STARTING_WALLET,
    STARTING_BANK_CAPACITY,
    calculate_daily_payout,
    calculate_max_bet,
    calculate_rob_success_rate,
    calculate_rob_loot,
    calculate_rob_fine,
    EMOJI_PEBBLE,
    EMOJI_CHECK,
    EMOJI_CROSS,
)
from pebbles_db import (
    PebblesDBManager,
    MockAsyncPGPool,
    InsufficientFundsError,
    BankCapacityExceededError,
    SelfTransferError,
)


class TestPebblesConstants(unittest.TestCase):
    def test_constants_values(self):
        self.assertEqual(STARTING_WALLET, 500)
        self.assertEqual(STARTING_BANK_CAPACITY, 2500)
        self.assertIn("1568716663799676948", EMOJI_PEBBLE)
        self.assertIn("1481722599590334565", EMOJI_CHECK)
        self.assertIn("1481722596327297177", EMOJI_CROSS)

    def test_daily_payout_formula(self):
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

    def test_max_bet_caps(self):
        self.assertEqual(calculate_max_bet(100), 50)  # Min bet
        self.assertEqual(calculate_max_bet(1000), 200) # 20%
        self.assertEqual(calculate_max_bet(10_000_000), 100000) # Absolute cap

    def test_rob_math(self):
        rate = calculate_rob_success_rate(1000, 1000)
        self.assertAlmostEqual(rate, 0.45)
        self.assertTrue(0.25 <= rate <= 0.65)

        loot = calculate_rob_loot(1000)
        self.assertTrue(200 <= loot <= 450)

        fine = calculate_rob_fine(1000)
        self.assertTrue(fine >= 250)


class TestPebblesDB(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = PebblesDBManager()
        self.db.set_mock_pool(MockAsyncPGPool())
        await self.db.ensure_tables()

    async def test_get_account_initialization(self):
        acc = await self.db.get_account(1001)
        self.assertEqual(acc.user_id, 1001)
        self.assertEqual(acc.wallet_balance, 500)
        self.assertEqual(acc.bank_balance, 0)
        self.assertEqual(acc.bank_capacity, 2500)
        self.assertEqual(acc.net_worth, 500)

    async def test_deposit_and_withdraw(self):
        # Deposit 300
        w, b = await self.db.deposit(1002, 300)
        self.assertEqual(w, 200)
        self.assertEqual(b, 300)

        # Deposit remaining 200
        w, b = await self.db.deposit(1002, 200)
        self.assertEqual(w, 0)
        self.assertEqual(b, 500)

        # Attempt to over-deposit
        with self.assertRaises(InsufficientFundsError):
            await self.db.deposit(1002, 100)

        # Withdraw 250
        w, b = await self.db.withdraw(1002, 250)
        self.assertEqual(w, 250)
        self.assertEqual(b, 250)

        # Attempt to over-withdraw
        with self.assertRaises(InsufficientFundsError):
            await self.db.withdraw(1002, 500)

    async def test_bank_capacity_exceeded(self):
        # Credit user 5000
        await self.db.atomic_credit_wallet(1003, 5000)
        # Attempt to deposit more than capacity (2500)
        with self.assertRaises(BankCapacityExceededError):
            await self.db.deposit(1003, 3000)

    async def test_transfer_with_tax(self):
        # Sender 1004 has 500, Receiver 1005 has 500
        sender_w, recv_w, tax = await self.db.transfer(1004, 1005, 100, tax_rate=0.02)
        self.assertEqual(sender_w, 400)
        self.assertEqual(tax, 2)
        self.assertEqual(recv_w, 598)

        # Self-transfer should raise
        with self.assertRaises(SelfTransferError):
            await self.db.transfer(1004, 1004, 50)

        # Insufficient balance transfer
        with self.assertRaises(InsufficientFundsError):
            await self.db.transfer(1004, 1005, 5000)

    async def test_concurrent_double_spend_prevention(self):
        # User 1006 has 500
        # Launch 10 concurrent debit tasks attempting to spend 100 each
        results = await asyncio.gather(
            *[self.db.atomic_debit_wallet(1006, 100) for _ in range(10)]
        )
        successful_debits = sum(1 for r in results if r is True)
        self.assertEqual(successful_debits, 5) # Exactly 5 must succeed, 5 must fail

        acc = await self.db.get_account(1006)
        self.assertEqual(acc.wallet_balance, 0) # Balance must be 0, never negative

    async def test_atomic_cooldown(self):
        ready1, rem1 = await self.db.atomic_check_and_update_cooldown(1007, "daily", 60)
        self.assertTrue(ready1)
        self.assertEqual(rem1, 0)

        ready2, rem2 = await self.db.atomic_check_and_update_cooldown(1007, "daily", 60)
        self.assertFalse(ready2)
        self.assertTrue(rem2 > 0)

    async def test_inventory_and_items(self):
        # Modify items
        ok = await self.db.modify_item(1008, "fish_rod", 1, durability=25)
        self.assertTrue(ok)

        inv = await self.db.get_inventory(1008)
        self.assertEqual(len(inv), 1)
        self.assertEqual(inv[0].item_id, "fish_rod")
        self.assertEqual(inv[0].quantity, 1)
        self.assertEqual(inv[0].durability, 25)

        # Subtract item
        ok = await self.db.modify_item(1008, "fish_rod", -1)
        self.assertTrue(ok)

        inv2 = await self.db.get_inventory(1008)
        self.assertEqual(len(inv2), 0)

        # Subtract item not owned
        ok = await self.db.modify_item(1008, "fish_rod", -1)
        self.assertFalse(ok)

    async def test_courtship_and_divorce(self):
        # Give user 1009 a ring
        await self.db.modify_item(1009, "smooth_peb", 1)

        # Propose to 1010
        success = await self.db.propose(1009, 1010, "smooth_peb")
        self.assertTrue(success)

        acc1 = await self.db.get_account(1009)
        acc2 = await self.db.get_account(1010)
        self.assertEqual(acc1.spouse_id, 1010)
        self.assertEqual(acc2.spouse_id, 1009)
        self.assertTrue(acc1.is_married)

        # Ring should be consumed
        inv = await self.db.get_inventory(1009)
        self.assertEqual(len(inv), 0)

        # Cannot propose again while married
        await self.db.modify_item(1009, "smooth_peb", 1)
        self.assertFalse(await self.db.propose(1009, 1011, "smooth_peb"))

        # Divorce
        divorced = await self.db.divorce(1009)
        self.assertTrue(divorced)

        acc1_after = await self.db.get_account(1009)
        acc2_after = await self.db.get_account(1010)
        self.assertIsNone(acc1_after.spouse_id)
        self.assertIsNone(acc2_after.spouse_id)

    async def test_guild_config(self):
        cfg = await self.db.get_guild_config(99901)
        self.assertTrue(cfg.pebbles_enabled)
        self.assertTrue(cfg.rob_enabled)

        # Update config
        updated = await self.db.update_guild_config(99901, rob_enabled=False, transfer_tax_rate=0.05)
        self.assertFalse(updated.rob_enabled)
        self.assertEqual(updated.transfer_tax_rate, 0.05)

    async def test_rob_padlock_defense(self):
        # Robber 1020 has 1000 pebbles
        await self.db.atomic_credit_wallet(1020, 500)
        # Victim 1021 has 1000 pebbles and a padlock
        await self.db.atomic_credit_wallet(1021, 500)
        await self.db.modify_item(1021, "padlock", 1)

        result = await self.db.rob(1020, 1021)
        self.assertFalse(result.success)
        self.assertEqual(result.amount_stolen, 0)
        self.assertTrue(result.fine > 0)
        self.assertEqual(result.message_key, "padlock_defended")

    async def test_rob_victim_too_poor(self):
        # Robber has 500
        await self.db.get_account(1022)
        # Debit victim down to 200
        await self.db.atomic_debit_wallet(1023, 300)

        result = await self.db.rob(1022, 1023)
        self.assertFalse(result.success)
        self.assertEqual(result.message_key, "victim_too_poor")

    async def test_leaderboard(self):
        # Setup 3 accounts with different net worths
        await self.db.atomic_credit_wallet(1030, 1000) # 1500 total
        await self.db.atomic_credit_wallet(1031, 3000) # 3500 total
        await self.db.atomic_credit_wallet(1032, 500)  # 1000 total

        lb = await self.db.get_leaderboard(sort_by="total", limit=3)
        self.assertEqual(lb[0].user_id, 1031)
        self.assertEqual(lb[1].user_id, 1030)
        self.assertEqual(lb[2].user_id, 1032)

    async def test_concurrent_bidirectional_transfers(self):
        # User 1040 and User 1041 both have 2000 pebbles
        await self.db.atomic_credit_wallet(1040, 1500)
        await self.db.atomic_credit_wallet(1041, 1500)

        # Simultaneously transfer 10 from 1040->1041 and 10 from 1041->1040 multiple times
        tasks = []
        for _ in range(5):
            tasks.append(self.db.transfer(1040, 1041, 10, tax_rate=0.0))
            tasks.append(self.db.transfer(1041, 1040, 10, tax_rate=0.0))

        # None of these should deadlock or raise an exception
        await asyncio.gather(*tasks)

        acc1 = await self.db.get_account(1040)
        acc2 = await self.db.get_account(1041)
        self.assertEqual(acc1.wallet_balance, 2000)
        self.assertEqual(acc2.wallet_balance, 2000)


if __name__ == "__main__":
    unittest.main()

