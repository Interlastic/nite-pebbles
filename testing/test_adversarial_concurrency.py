# nite-pebbles/testing/test_adversarial_concurrency.py
"""
Adversarial Concurrency & Financial Transaction Stress Harness for NiteBot Pebbles.
Authored by: challenger_adversarial_concurrency_1 (Empirical Challenger)

Specifically tests:
1. Double-Spend Attack Simulation:
   - 50 simultaneous asynchronous withdrawals or transfers via asyncio.gather.
   - Asserts wallet never goes negative, total debits == initial balance, rejects all others.
2. Circular Transfer Deadlock Simulation:
   - User A <-> User B (and 3-party A -> B -> C -> A) across 40-60 parallel tasks.
   - Asserts zero deadlocks, zero lost updates, and strict conservation invariant.
3. Robbery Race Simulation:
   - 20 robbers attempt to rob the same victim at the exact same millisecond.
   - Asserts victim cannot be robbed negative, immunity shield applied, probes timezone bug.
4. Deposit / Withdraw Race Simulation:
   - Rapid parallel deposits & withdrawals asserting capacity limits and conservation invariant.
5. Cooldown Race Simulation:
   - 50 parallel tasks attempting to consume a cooldown simultaneously.
6. Inventory Double-Consumption Race Simulation:
   - 50 parallel tasks consuming a limited quantity item.
"""

from __future__ import annotations

import asyncio
import datetime
import os
import random
import sys
import time
import unittest

# Ensure nite-pebbles is on path
CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PEBBLES_DIR = os.path.abspath(os.path.join(CURRENT_DIR, ".."))
if PEBBLES_DIR not in sys.path:
    sys.path.insert(0, PEBBLES_DIR)

from pebbles_constants import (
    STARTING_WALLET,
    STARTING_BANK_CAPACITY,
    ROB_IMMUNITY_DURATION,
    MIN_ROB_WALLET_THRESHOLD,
)
from pebbles_db import (
    pebbles_db,
    InsufficientFundsError,
    BankCapacityExceededError,
    SelfTransferError,
    RobResult,
)


class TestAdversarialConcurrency(unittest.IsolatedAsyncioTestCase):
    """Adversarial stress test suite verifying database atomicity and concurrency protections."""

    async def asyncSetUp(self):
        """Initializes a clean in-memory mock database pool for each test."""
        pebbles_db.set_mock_pool()
        await pebbles_db.ensure_tables()

    # ==========================================================================
    # 1. Double-Spend Attack Simulation
    # ==========================================================================

    async def test_sim_1a_double_spend_50_transfers_exact_balance(self):
        """
        A user with 1,000 pebbles attempts 50 simultaneous transfers of 1,000 pebbles.
        Assert that wallet never goes negative, exactly 1 succeeds, and 49 are rejected atomically.
        """
        sender_id = 10001
        receiver_id = 10002

        await pebbles_db.admin_reset(sender_id)
        # Starting wallet is 500, grant 500 to make it exactly 1,000
        await pebbles_db.admin_give(sender_id, 500)
        await pebbles_db.admin_reset(receiver_id)

        acc_sender = await pebbles_db.get_account(sender_id)
        self.assertEqual(acc_sender.wallet_balance, 1000)

        async def attempt_transfer():
            try:
                # 0% tax to simplify exact balance checking
                res = await pebbles_db.transfer(sender_id, receiver_id, 1000, tax_rate=0.0)
                return ("SUCCESS", res)
            except InsufficientFundsError:
                return ("REJECTED", None)
            except Exception as e:
                return ("ERROR", e)

        start_time = time.perf_counter()
        results = await asyncio.gather(*[attempt_transfer() for _ in range(50)])
        elapsed = time.perf_counter() - start_time

        success_count = sum(1 for status, _ in results if status == "SUCCESS")
        rejected_count = sum(1 for status, _ in results if status == "REJECTED")
        error_count = sum(1 for status, _ in results if status == "ERROR")

        final_sender = await pebbles_db.get_account(sender_id)
        final_receiver = await pebbles_db.get_account(receiver_id)

        print(f"\n[SIM-1A] 50 Transfers of 1,000 pebbles in {elapsed:.3f}s:")
        print(f"  Successes: {success_count} | Rejected: {rejected_count} | Errors: {error_count}")
        print(f"  Final Sender Wallet: {final_sender.wallet_balance} | Receiver: {final_receiver.wallet_balance}")

        self.assertEqual(error_count, 0, f"Encountered unexpected errors: {[r for r in results if r[0] == 'ERROR']}")
        self.assertEqual(success_count, 1, f"Expected exactly 1 transfer to succeed, got {success_count}")
        self.assertEqual(rejected_count, 49, f"Expected 49 transfers to be rejected, got {rejected_count}")
        self.assertEqual(final_sender.wallet_balance, 0, "Sender wallet balance must be exactly 0")
        self.assertEqual(final_receiver.wallet_balance, 1500, "Receiver wallet must be initial 500 + 1000 = 1500")

    async def test_sim_1b_double_spend_50_withdrawals_exact_balance(self):
        """
        A user with 1,000 pebbles in nest bank attempts 50 simultaneous withdrawals of 1,000 pebbles.
        Assert that bank balance never goes negative, exactly 1 succeeds, and 49 are rejected.
        """
        user_id = 10003
        await pebbles_db.admin_reset(user_id)
        # Empty wallet, set bank to 1,000
        await pebbles_db.admin_give(user_id, 500)  # total 1,000 in wallet
        await pebbles_db.deposit(user_id, 1000)    # now 1,000 in bank, 0 in wallet
        acc_start = await pebbles_db.get_account(user_id)
        self.assertEqual(acc_start.wallet_balance, 0)
        self.assertEqual(acc_start.bank_balance, 1000)

        async def attempt_withdraw():
            try:
                res = await pebbles_db.withdraw(user_id, 1000)
                return ("SUCCESS", res)
            except InsufficientFundsError:
                return ("REJECTED", None)
            except Exception as e:
                return ("ERROR", e)

        start_time = time.perf_counter()
        results = await asyncio.gather(*[attempt_withdraw() for _ in range(50)])
        elapsed = time.perf_counter() - start_time

        success_count = sum(1 for status, _ in results if status == "SUCCESS")
        rejected_count = sum(1 for status, _ in results if status == "REJECTED")
        error_count = sum(1 for status, _ in results if status == "ERROR")

        final_acc = await pebbles_db.get_account(user_id)
        print(f"\n[SIM-1B] 50 Withdrawals of 1,000 pebbles in {elapsed:.3f}s:")
        print(f"  Successes: {success_count} | Rejected: {rejected_count} | Errors: {error_count}")
        print(f"  Final Wallet: {final_acc.wallet_balance} | Final Bank: {final_acc.bank_balance}")

        self.assertEqual(error_count, 0)
        self.assertEqual(success_count, 1)
        self.assertEqual(rejected_count, 49)
        self.assertEqual(final_acc.wallet_balance, 1000)
        self.assertEqual(final_acc.bank_balance, 0)

    async def test_sim_1c_double_spend_partial_debits_50_concurrent(self):
        """
        A user with 1,000 pebbles attempts 50 simultaneous debits of 200 pebbles.
        Assert that exactly 5 succeed (5 * 200 = 1,000), 45 are rejected, and wallet balance == 0.
        """
        user_id = 10004
        await pebbles_db.admin_reset(user_id)
        await pebbles_db.admin_give(user_id, 500)  # total 1,000

        results = await asyncio.gather(*[pebbles_db.atomic_debit_wallet(user_id, 200) for _ in range(50)])
        success_count = sum(1 for r in results if r is True)
        rejected_count = sum(1 for r in results if r is False)

        final_acc = await pebbles_db.get_account(user_id)
        print(f"\n[SIM-1C] 50 Debits of 200 from 1,000 balance:")
        print(f"  Successes: {success_count} (Total Debited: {success_count * 200}) | Rejected: {rejected_count}")
        print(f"  Final Wallet Balance: {final_acc.wallet_balance}")

        self.assertEqual(success_count, 5, f"Expected exactly 5 debits to succeed, got {success_count}")
        self.assertEqual(rejected_count, 45, f"Expected 45 debits to be rejected, got {rejected_count}")
        self.assertEqual(final_acc.wallet_balance, 0, "Wallet balance must be exactly 0")

    # ==========================================================================
    # 2. Circular Transfer Deadlock Simulation
    # ==========================================================================

    async def test_sim_2a_circular_transfer_2_party_40_tasks(self):
        """
        User A transfers to User B while User B transfers to User A simultaneously across 40 parallel tasks.
        Assert zero deadlocks, zero lost updates, and total sum (A + B + tax) is strictly invariant.
        """
        user_a = 20001
        user_b = 20002
        await pebbles_db.admin_reset(user_a)
        await pebbles_db.admin_reset(user_b)
        await pebbles_db.admin_give(user_a, 9500)  # 10,000
        await pebbles_db.admin_give(user_b, 9500)  # 10,000

        init_a = (await pebbles_db.get_account(user_a)).wallet_balance
        init_b = (await pebbles_db.get_account(user_b)).wallet_balance
        initial_sum = init_a + init_b

        total_tax_burned = 0
        tax_lock = asyncio.Lock()

        async def transfer_task(sender, recipient, amount):
            nonlocal total_tax_burned
            res = await pebbles_db.transfer(sender, recipient, amount, tax_rate=0.03)
            async with tax_lock:
                total_tax_burned += res[2]
            return res

        tasks = []
        for _ in range(20):
            tasks.append(transfer_task(user_a, user_b, 150))
            tasks.append(transfer_task(user_b, user_a, 150))
        random.shuffle(tasks)

        # Guard against deadlock with asyncio.wait_for
        start_time = time.perf_counter()
        results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=10.0)
        elapsed = time.perf_counter() - start_time

        final_a = (await pebbles_db.get_account(user_a)).wallet_balance
        final_b = (await pebbles_db.get_account(user_b)).wallet_balance
        final_sum = final_a + final_b + total_tax_burned

        print(f"\n[SIM-2A] 40 Circular Transfers between A and B in {elapsed:.3f}s:")
        print(f"  Initial Sum: {initial_sum} | Final A: {final_a} | Final B: {final_b} | Tax Burned: {total_tax_burned}")
        print(f"  Final Total (A + B + Tax): {final_sum}")

        self.assertEqual(len(results), 40)
        self.assertEqual(final_sum, initial_sum, f"Conservation invariant violated: {final_sum} != {initial_sum}")

    async def test_sim_2b_circular_transfer_3_party_60_tasks(self):
        """
        3-Party Circular Deadlock: A -> B, B -> C, C -> A across 60 parallel tasks.
        Assert zero deadlocks, zero lost updates, and conservation holds.
        """
        users = [20003, 20004, 20005]
        for u in users:
            await pebbles_db.admin_reset(u)
            await pebbles_db.admin_give(u, 4500)  # 5,000 each

        initial_total = sum([(await pebbles_db.get_account(u)).wallet_balance for u in users])
        total_tax_burned = 0
        tax_lock = asyncio.Lock()

        async def transfer_task(sender, recipient, amount):
            nonlocal total_tax_burned
            res = await pebbles_db.transfer(sender, recipient, amount, tax_rate=0.02)
            async with tax_lock:
                total_tax_burned += res[2]
            return res

        tasks = []
        for _ in range(20):
            tasks.append(transfer_task(users[0], users[1], 100))
            tasks.append(transfer_task(users[1], users[2], 100))
            tasks.append(transfer_task(users[2], users[0], 100))
        random.shuffle(tasks)

        start_time = time.perf_counter()
        results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=10.0)
        elapsed = time.perf_counter() - start_time

        final_balances = [(await pebbles_db.get_account(u)).wallet_balance for u in users]
        final_total = sum(final_balances) + total_tax_burned

        print(f"\n[SIM-2B] 60 3-Way Circular Transfers (A->B->C->A) in {elapsed:.3f}s:")
        print(f"  Initial: {initial_total} | Final Balances: {final_balances} | Tax: {total_tax_burned}")
        print(f"  Sum + Tax: {final_total}")

        self.assertEqual(len(results), 60)
        self.assertEqual(final_total, initial_total, "3-Way transfer conservation invariant violated")

    # ==========================================================================
    # 3. Robbery Race Simulation & Vulnerability Probing
    # ==========================================================================

    async def test_sim_3_robbery_race_20_robbers(self):
        """
        20 robbers attempt to rob the same victim at the exact same millisecond.
        Verifies:
        - Victim balance cannot become negative.
        - Exactly one robbery can succeed during the victim's vulnerability window.
        - Robustness of robbery immunity shield check (probes timezone / exception handling).
        """
        victim_id = 30001
        await pebbles_db.admin_reset(victim_id)
        await pebbles_db.admin_give(victim_id, 4500)  # total 5,000 in wallet

        robber_ids = list(range(31001, 31021))  # 20 robbers
        for rid in robber_ids:
            await pebbles_db.admin_reset(rid)
            await pebbles_db.admin_give(rid, 500)  # 1,000 in wallet (collateral)

        init_v_acc = await pebbles_db.get_account(victim_id)
        self.assertEqual(init_v_acc.wallet_balance, 5000)

        # Force robberies to succeed when reached (random.random = 0.0)
        original_random = random.random
        random.random = lambda: 0.0

        try:
            start_time = time.perf_counter()
            tasks = [pebbles_db.rob(rid, victim_id) for rid in robber_ids]
            results = await asyncio.gather(*tasks, return_exceptions=True)
            elapsed = time.perf_counter() - start_time
        finally:
            random.random = original_random

        success_results = [r for r in results if isinstance(r, RobResult) and r.success]
        shielded_results = [r for r in results if isinstance(r, RobResult) and not r.success and r.message_key == "victim_shielded"]
        failed_results = [r for r in results if isinstance(r, RobResult) and not r.success and r.message_key != "victim_shielded"]
        type_errors = [r for r in results if isinstance(r, TypeError)]
        other_exceptions = [r for r in results if isinstance(r, Exception) and not isinstance(r, TypeError)]

        final_v_acc = await pebbles_db.get_account(victim_id)

        print(f"\n[SIM-3] 20 Simultaneous Robbers in {elapsed:.3f}s:")
        print(f"  Successful robberies: {len(success_results)}")
        print(f"  Properly Shielded: {len(shielded_results)}")
        print(f"  Failed (other): {len(failed_results)}")
        print(f"  TypeError Crashes: {len(type_errors)}")
        print(f"  Other Exceptions: {len(other_exceptions)}")
        print(f"  Final Victim Wallet: {final_v_acc.wallet_balance} (Initial: 5000)")

        if type_errors:
            print(f"  [VULNERABILITY CONFIRMED] TypeError trace: {type_errors[0]}")

        # Core assertions:
        # 1. Victim cannot be robbed into negative balance
        self.assertGreaterEqual(final_v_acc.wallet_balance, 0, "Victim wallet balance went negative!")

        # 2. At most 1 robbery can succeed
        self.assertLessEqual(len(success_results), 1, f"Multiple robberies succeeded simultaneously! Count: {len(success_results)}")

        # 3. Assert zero crash exceptions occurred:
        # THIS IS THE CRITICAL ADVERSARIAL CHALLENGE:
        # If pebbles_db.py has the offset-naive vs offset-aware datetime bug,
        # type_errors will be non-zero and this assertion will intentionally fail, proving the bug empirically!
        self.assertEqual(
            len(type_errors) + len(other_exceptions),
            0,
            f"Robbery concurrency crashed with {len(type_errors)} TypeErrors and {len(other_exceptions)} other exceptions! "
            f"First crash: {type_errors[0] if type_errors else (other_exceptions[0] if other_exceptions else 'None')}"
        )

    # ==========================================================================
    # 4. Deposit / Withdraw Race Simulation
    # ==========================================================================

    async def test_sim_4a_deposit_withdraw_interleaved_race(self):
        """
        Rapid parallel deposits and withdrawals asserting bank capacity limits are never
        violated and zero pebbles are duplicated or lost into the ether.
        """
        user_id = 40001
        await pebbles_db.admin_reset(user_id)
        await pebbles_db.admin_give(user_id, 9500)  # total 10,000

        acc_start = await pebbles_db.get_account(user_id)
        initial_total = acc_start.wallet_balance + acc_start.bank_balance
        cap = acc_start.bank_capacity
        self.assertEqual(initial_total, 10000)

        dep_ok = 0
        dep_cap_rejected = 0
        w_ok = 0
        w_fund_rejected = 0
        lock = asyncio.Lock()

        async def do_deposit(amt):
            nonlocal dep_ok, dep_cap_rejected
            try:
                await pebbles_db.deposit(user_id, amt)
                async with lock:
                    dep_ok += 1
            except BankCapacityExceededError:
                async with lock:
                    dep_cap_rejected += 1

        async def do_withdraw(amt):
            nonlocal w_ok, w_fund_rejected
            try:
                await pebbles_db.withdraw(user_id, amt)
                async with lock:
                    w_ok += 1
            except InsufficientFundsError:
                async with lock:
                    w_fund_rejected += 1

        tasks = []
        for _ in range(30):
            tasks.append(do_deposit(200))
            tasks.append(do_withdraw(150))
        random.shuffle(tasks)

        start_time = time.perf_counter()
        await asyncio.gather(*tasks)
        elapsed = time.perf_counter() - start_time

        acc_end = await pebbles_db.get_account(user_id)
        final_total = acc_end.wallet_balance + acc_end.bank_balance

        print(f"\n[SIM-4A] 60 Interleaved Deposits/Withdrawals in {elapsed:.3f}s:")
        print(f"  Deposits OK: {dep_ok} | Cap Rejections: {dep_cap_rejected}")
        print(f"  Withdrawals OK: {w_ok} | Fund Rejections: {w_fund_rejected}")
        print(f"  Final Wallet: {acc_end.wallet_balance} | Final Bank: {acc_end.bank_balance} | Cap: {cap}")
        print(f"  Final Total: {final_total} (Initial: {initial_total})")

        self.assertLessEqual(acc_end.bank_balance, cap, "Bank capacity exceeded during concurrent operations!")
        self.assertGreaterEqual(acc_end.bank_balance, 0, "Bank balance negative!")
        self.assertGreaterEqual(acc_end.wallet_balance, 0, "Wallet balance negative!")
        self.assertEqual(final_total, initial_total, "Pebbles conservation violated (pebbles duplicated or lost)!")

    async def test_sim_4b_deposit_capacity_hard_boundary_hammer(self):
        """
        100 concurrent tasks attempt to deposit 100 pebbles when the bank only has room for exactly 100 pebbles.
        Assert that exactly 1 succeeds, 99 fail with BankCapacityExceededError, and capacity is never breached.
        """
        user_id = 40002
        await pebbles_db.admin_reset(user_id)
        await pebbles_db.admin_give(user_id, 9500)  # total 10,000

        # Fill bank to 2,400 (capacity is 2,500, headroom is exactly 100)
        await pebbles_db.deposit(user_id, 2400)
        acc_start = await pebbles_db.get_account(user_id)
        self.assertEqual(acc_start.bank_balance, 2400)
        self.assertEqual(acc_start.bank_capacity, 2500)

        async def hammer_deposit():
            try:
                await pebbles_db.deposit(user_id, 100)
                return "OK"
            except BankCapacityExceededError:
                return "CAP_EXCEEDED"
            except Exception as e:
                return f"ERROR:{type(e).__name__}"

        start_time = time.perf_counter()
        results = await asyncio.gather(*[hammer_deposit() for _ in range(100)])
        elapsed = time.perf_counter() - start_time

        ok_count = results.count("OK")
        cap_count = results.count("CAP_EXCEEDED")
        error_count = sum(1 for r in results if r.startswith("ERROR"))

        acc_end = await pebbles_db.get_account(user_id)
        print(f"\n[SIM-4B] 100 Parallel Deposits at Capacity Boundary in {elapsed:.3f}s:")
        print(f"  Successful: {ok_count} | Capacity Rejections: {cap_count} | Errors: {error_count}")
        print(f"  Final Bank Balance: {acc_end.bank_balance} / {acc_end.bank_capacity}")

        self.assertEqual(error_count, 0)
        self.assertEqual(ok_count, 1, f"Expected exactly 1 deposit to fill remaining capacity, got {ok_count}")
        self.assertEqual(cap_count, 99, f"Expected 99 deposits to be rejected, got {cap_count}")
        self.assertEqual(acc_end.bank_balance, 2500, "Bank balance must be exactly at capacity (2500)")

    # ==========================================================================
    # 5. Cooldown Race Simulation
    # ==========================================================================

    async def test_sim_5_cooldown_race_50_tasks(self):
        """
        50 parallel tasks attempt to consume the daily cooldown simultaneously.
        Assert that exactly 1 task acquires the cooldown and 49 are rejected.
        """
        user_id = 50001
        results = await asyncio.gather(*[
            pebbles_db.atomic_check_and_update_cooldown(user_id, "daily", 86400)
            for _ in range(50)
        ])
        ready_count = sum(1 for is_ready, _ in results if is_ready is True)
        rejected_count = sum(1 for is_ready, _ in results if is_ready is False)

        print(f"\n[SIM-5] 50 Parallel Cooldown Claims:")
        print(f"  Granted: {ready_count} | Rejected: {rejected_count}")

        self.assertEqual(ready_count, 1, f"Expected exactly 1 claim to be granted, got {ready_count}")
        self.assertEqual(rejected_count, 49, f"Expected 49 claims to be rejected, got {rejected_count}")

    # ==========================================================================
    # 6. Inventory Race Simulation
    # ==========================================================================

    async def test_sim_6_inventory_consumption_race_50_tasks(self):
        """
        User has 5 padlocks. 50 parallel tasks attempt to consume 1 padlock.
        Assert that exactly 5 succeed, 45 fail, and inventory never goes negative.
        """
        user_id = 60001
        await pebbles_db.modify_item(user_id, "padlock", 5)
        init_inv = await pebbles_db.get_inventory(user_id)
        self.assertEqual(init_inv[0].quantity, 5)

        results = await asyncio.gather(*[
            pebbles_db.modify_item(user_id, "padlock", -1)
            for _ in range(50)
        ])
        success_count = results.count(True)
        failure_count = results.count(False)

        final_inv = await pebbles_db.get_inventory(user_id)

        print(f"\n[SIM-6] 50 Parallel Item Consumptions from 5 stock:")
        print(f"  Successes: {success_count} | Failures: {failure_count} | Items Remaining: {len(final_inv)}")

        self.assertEqual(success_count, 5, f"Expected exactly 5 items consumed, got {success_count}")
        self.assertEqual(failure_count, 45, f"Expected 45 consumptions rejected, got {failure_count}")
        self.assertEqual(len(final_inv), 0, "Inventory must be empty after consuming all items")


if __name__ == "__main__":
    unittest.main(verbosity=2)
