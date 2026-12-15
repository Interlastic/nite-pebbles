"""Transactional adventure state. Uses the same pool as wallets and inventory."""
from contextlib import asynccontextmanager
import datetime
import json
import random
import time
import uuid

from pebbles_adventure_data import (
    COLLECTIONS, CONTRACTS, ROUTES, EXPEDITION_COOLDOWN, SUPPLIES_COST,
)
from pebbles_db import pebbles_db


class AdventureError(Exception):
    def __init__(self, key, **values):
        self.key = key
        self.values = values
        super().__init__(key)


def day_key(now=None):
    return datetime.datetime.fromtimestamp(time.time() if now is None else now, datetime.timezone.utc).date().isoformat()


def daily_contracts(day):
    return random.Random(f"pebbles-contracts-v1:{day}").sample(list(CONTRACTS), 3)


class AdventureService:
    def __init__(self, database=pebbles_db):
        self.db = database

    @asynccontextmanager
    async def transaction(self, user_id):
        await self.db.get_account(user_id)
        async with self.db.acquire() as conn:
            async with conn.transaction():
                # Serializes every adventure operation for this user across workers.
                await conn.fetchrow("SELECT user_id FROM pebbles_accounts WHERE user_id = $1 FOR UPDATE", user_id)
                await conn.execute("INSERT INTO pebbles_adventures (user_id) VALUES ($1) ON CONFLICT (user_id) DO NOTHING", user_id)
                raw = await conn.fetchval("SELECT state FROM pebbles_adventures WHERE user_id = $1 FOR UPDATE", user_id)
                state = json.loads(raw)
                yield conn, state
                await conn.execute("UPDATE pebbles_adventures SET state = $2 WHERE user_id = $1", user_id, json.dumps(state))

    async def _discover(self, conn, user_id, discovery):
        await conn.execute("""
            INSERT INTO pebbles_discoveries (user_id, discovery_id) VALUES ($1, $2)
            ON CONFLICT (user_id, discovery_id) DO NOTHING
        """, user_id, discovery)

    async def _credit(self, conn, user_id, amount, kind):
        balance = await conn.fetchval("""
            UPDATE pebbles_accounts SET wallet_balance = wallet_balance + $2,
                total_earned = total_earned + $2, updated_at = CURRENT_TIMESTAMP
            WHERE user_id = $1 RETURNING wallet_balance
        """, user_id, amount)
        await conn.execute("""
            INSERT INTO pebbles_transactions (recipient_id, amount, transaction_type, balance_after_recipient)
            VALUES ($1, $2, $3, $4)
        """, user_id, amount, kind, balance)

    async def expedition(self, user_id, supplies=False):
        """Resume an active run, or start one with an optional paid supply pack."""
        async with self.transaction(user_id) as (conn, state):
            if state.get("run"):
                return state["run"]
            now = time.time()
            ready_at = state.get("next_expedition", 0)
            if now < ready_at:
                raise AdventureError("cooldown", timestamp=int(ready_at))
            if supplies:
                paid = await conn.fetchrow("""
                    UPDATE pebbles_accounts SET wallet_balance = wallet_balance - $2,
                        total_spent = total_spent + $2 WHERE user_id = $1 AND wallet_balance >= $2
                    RETURNING wallet_balance
                """, user_id, SUPPLIES_COST)
                if not paid:
                    raise AdventureError("poor", cost=SUPPLIES_COST)
                await conn.execute("""
                    INSERT INTO pebbles_transactions (sender_id, amount, transaction_type, balance_after_sender)
                    VALUES ($1, $2, 'expedition_supplies', $3)
                """, user_id, SUPPLIES_COST, paid["wallet_balance"])
            scarf = await conn.fetchval("SELECT quantity FROM pebbles_inventory WHERE user_id = $1 AND item_id = 'warm_scarf'", user_id)
            run = dict(token=uuid.uuid4().hex, route=None, stage=0, pebbles=0, items={}, supplies=bool(supplies), scarf=bool(scarf), event="start")
            state["run"] = run
            state["next_expedition"] = now + EXPEDITION_COOLDOWN
            return run

    async def choose(self, user_id, token, action):
        async with self.transaction(user_id) as (conn, state):
            run = state.get("run")
            if not run or run["token"] != token:
                raise AdventureError("stale")
            if action == "return":
                return await self._settle(conn, state, user_id, run)
            if run["route"] is None:
                if action not in ROUTES:
                    raise AdventureError("stale")
                run["route"] = action
                run["event"] = "route"
            else:
                if action not in ("careful", "risky"):
                    raise AdventureError("stale")
                stage = run["stage"]
                success = min(0.95, 0.65 + 0.10 * run["supplies"] + 0.10 * run["scarf"])
                if action == "risky" and random.random() >= success:
                    state["run"] = None
                    return dict(run, ended=True, event="lost", pebbles=0, items={})
                reward = random.randint(50, 100) if action == "careful" else random.randint(120, 220)
                run["pebbles"] += reward
                if action == "risky":
                    item = ROUTES[run["route"]][stage]
                    run["items"][item] = run["items"].get(item, 0) + 1
                run["event"] = action
                run["stage"] += 1
                if run["stage"] == 3:
                    return await self._settle(conn, state, user_id, run)
            run["token"] = uuid.uuid4().hex
            return run

    async def _settle(self, conn, state, user_id, run):
        if run["pebbles"]:
            await self._credit(conn, user_id, run["pebbles"], "expedition")
        for item, qty in run["items"].items():
            await conn.execute("""
                INSERT INTO pebbles_inventory (user_id, item_id, quantity) VALUES ($1, $2, $3)
                ON CONFLICT (user_id, item_id) DO UPDATE SET quantity = pebbles_inventory.quantity + $3
            """, user_id, item, qty)
            await self._discover(conn, user_id, item)
        if run["route"] and run["stage"] == 3:
            await self._discover(conn, user_id, "site_" + run["route"])
        state["run"] = None
        return dict(run, ended=True, event="returned")

    async def contract_board(self, user_id):
        async with self.transaction(user_id) as (conn, state):
            day = day_key()
            claims = state.get("contracts", {})
            rows = await conn.fetch("SELECT item_id, quantity FROM pebbles_inventory WHERE user_id = $1 AND quantity > 0", user_id)
            inventory = {row["item_id"]: int(row["quantity"]) for row in rows}
            return day, daily_contracts(day), claims.get(day, []), inventory

    async def deliver(self, user_id, day, contract_id):
        async with self.transaction(user_id) as (conn, state):
            if day != day_key():
                raise AdventureError("expired")
            contract = next((c for c in daily_contracts(day) if c.id == contract_id), None)
            if not contract:
                raise AdventureError("expired")
            claims = state.setdefault("contracts", {}).get(day, [])
            if contract_id in claims:
                raise AdventureError("claimed")
            item = await conn.fetchrow("""
                UPDATE pebbles_inventory SET quantity = quantity - $3, updated_at = CURRENT_TIMESTAMP
                WHERE user_id = $1 AND item_id = $2 AND quantity >= $3 RETURNING quantity
            """, user_id, contract.item, contract.quantity)
            if not item:
                raise AdventureError("missing", quantity=contract.quantity, item=contract.item)
            # Preserve discovery even when the entire stack is delivered.
            await self._discover(conn, user_id, contract.item)
            await self._credit(conn, user_id, contract.reward, "contract")
            state["contracts"] = {day: [*claims, contract_id]}
            return contract

    async def _journal(self, conn, user_id):
        # Backfill pre-feature inventories; later sales never erase discoveries.
        await conn.execute("""
            INSERT INTO pebbles_discoveries (user_id, discovery_id)
            SELECT user_id, item_id FROM pebbles_inventory WHERE user_id = $1 AND quantity > 0
            ON CONFLICT (user_id, discovery_id) DO NOTHING
        """, user_id)
        rows = await conn.fetch("SELECT discovery_id FROM pebbles_discoveries WHERE user_id = $1", user_id)
        return {row["discovery_id"] for row in rows}

    async def journal(self, user_id, claim=False):
        async with self.transaction(user_id) as (conn, state):
            found = await self._journal(conn, user_id)
            claimed = state.setdefault("collections", [])
            reward = 0
            if claim:
                for key, required, amount in COLLECTIONS:
                    if key not in claimed and set(required) <= found:
                        reward += amount
                        claimed.append(key)
                if reward:
                    await self._credit(conn, user_id, reward, "collection")
            return found, claimed, reward


adventures = AdventureService()
