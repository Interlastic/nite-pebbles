"""Offline adventure persistence, atomic rewards, and command integration tests."""
import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import discord
from discord.ext import commands
from pebbles_adventure_data import COLLECTIONS, CONTRACTS, ROUTES
from pebbles_adventure_db import AdventureError, AdventureService, daily_contracts
from pebbles_db import MockAsyncPGPool, PebblesDBManager
from pebbles_adventures import CollectionView, ContractsView, ExpeditionView, PebblesAdventures


class AdventureTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.database = PebblesDBManager(MockAsyncPGPool())
        self.service = AdventureService(self.database)
        self.uid = 12345

    async def wallet(self):
        return (await self.database.get_account(self.uid)).wallet_balance

    async def complete_run(self, route="coast", action="careful"):
        run = await self.service.expedition(self.uid)
        run = await self.service.choose(self.uid, run["token"], route)
        with patch("pebbles_adventure_db.random.random", return_value=0.0):
            for _ in range(3):
                run = await self.service.choose(self.uid, run["token"], action)
        return run

    async def test_resume_from_new_service_preserves_run_and_supply_charge(self):
        run = await self.service.expedition(self.uid, supplies=True)
        resumed = await AdventureService(self.database).expedition(self.uid, supplies=True)
        self.assertEqual(run, resumed)
        self.assertEqual(await self.wallet(), 400)

    async def test_poor_supply_purchase_rolls_back_and_free_start_still_works(self):
        await self.database.get_account(self.uid)
        await self.database.atomic_debit_wallet(self.uid, 450)
        with self.assertRaisesRegex(AdventureError, "poor"):
            await self.service.expedition(self.uid, supplies=True)
        run = await self.service.expedition(self.uid)
        self.assertFalse(run["supplies"])
        self.assertEqual(await self.wallet(), 50)

    async def test_safe_completion_settles_once_and_records_route(self):
        run = await self.complete_run()
        self.assertTrue(run["ended"])
        self.assertEqual(run["event"], "returned")
        self.assertEqual(await self.wallet(), 500 + run["pebbles"])
        found, _, _ = await self.service.journal(self.uid)
        self.assertIn("site_coast", found)
        with self.assertRaisesRegex(AdventureError, "stale"):
            await self.service.choose(self.uid, run["token"], "return")
        with self.assertRaisesRegex(AdventureError, "cooldown"):
            await self.service.expedition(self.uid)

    async def test_risky_route_loot_is_sellable_and_recorded(self):
        from pebbles_constants import ITEMS_CATALOG
        run = await self.complete_run("glacier", "risky")
        inventory = {item.item_id: item.quantity for item in await self.database.get_inventory(self.uid)}
        self.assertEqual(inventory, {item: 1 for item in ROUTES["glacier"]})
        for item in inventory:
            self.assertGreater(ITEMS_CATALOG[item].sell_price, 0)
        found, _, _ = await self.service.journal(self.uid)
        self.assertTrue(set(inventory) <= found)
        self.assertEqual(await self.wallet(), 500 + run["pebbles"])

    async def test_early_return_preserves_loot_but_does_not_finish_route(self):
        run = await self.service.expedition(self.uid)
        run = await self.service.choose(self.uid, run["token"], "station")
        run = await self.service.choose(self.uid, run["token"], "careful")
        final = await self.service.choose(self.uid, run["token"], "return")
        self.assertEqual(await self.wallet(), 500 + final["pebbles"])
        self.assertNotIn("site_station", (await self.service.journal(self.uid))[0])

    async def test_risk_failure_does_not_touch_existing_money_or_items(self):
        await self.database.modify_item(self.uid, "rare_cod", 4)
        run = await self.service.expedition(self.uid)
        run = await self.service.choose(self.uid, run["token"], "coast")
        run = await self.service.choose(self.uid, run["token"], "careful")
        with patch("pebbles_adventure_db.random.random", return_value=0.99):
            final = await self.service.choose(self.uid, run["token"], "risky")
        self.assertEqual(final["event"], "lost")
        self.assertEqual(final["pebbles"], 0)
        self.assertEqual(await self.wallet(), 500)
        self.assertEqual((await self.database.get_inventory(self.uid))[0].quantity, 4)

    async def test_equipment_changes_risk(self):
        await self.database.modify_item(self.uid, "warm_scarf", 1)
        run = await self.service.expedition(self.uid, supplies=True)
        run = await self.service.choose(self.uid, run["token"], "coast")
        with patch("pebbles_adventure_db.random.random", return_value=0.80):
            result = await self.service.choose(self.uid, run["token"], "risky")
        self.assertEqual(result["event"], "risky")
        self.assertEqual(result["stage"], 1)

    async def test_concurrent_start_charges_supplies_once(self):
        runs = await asyncio.gather(*(self.service.expedition(self.uid, supplies=True) for _ in range(20)))
        self.assertEqual(len({run["token"] for run in runs}), 1)
        self.assertEqual(await self.wallet(), 400)

    async def test_concurrent_decision_only_advances_once(self):
        run = await self.service.expedition(self.uid)
        run = await self.service.choose(self.uid, run["token"], "coast")
        results = await asyncio.gather(*(self.service.choose(self.uid, run["token"], "careful") for _ in range(20)), return_exceptions=True)
        self.assertEqual(sum(isinstance(result, dict) for result in results), 1)
        self.assertEqual((await self.service.expedition(self.uid))["stage"], 1)

    async def test_contract_pays_once_and_preserves_discovery(self):
        day, jobs, _, _ = await self.service.contract_board(self.uid)
        contract = jobs[0]
        await self.database.modify_item(self.uid, contract.item, contract.quantity)
        results = await asyncio.gather(*(self.service.deliver(self.uid, day, contract.id) for _ in range(20)), return_exceptions=True)
        self.assertEqual(sum(not isinstance(result, Exception) for result in results), 1)
        self.assertEqual(await self.wallet(), 500 + contract.reward)
        self.assertEqual(await self.database.get_inventory(self.uid), [])
        self.assertIn(contract.item, (await self.service.journal(self.uid))[0])

    async def test_failed_delivery_is_atomic(self):
        day, jobs, _, _ = await self.service.contract_board(self.uid)
        contract = jobs[0]
        await self.database.modify_item(self.uid, contract.item, contract.quantity - 1)
        with self.assertRaisesRegex(AdventureError, "missing"):
            await self.service.deliver(self.uid, day, contract.id)
        self.assertEqual(await self.wallet(), 500)
        self.assertEqual((await self.service.contract_board(self.uid))[2], [])

    async def test_contract_and_shop_cannot_sell_the_same_items(self):
        from pebbles_shop import atomic_modify_wallet_and_inventory, resolve_item
        day, jobs, _, _ = await self.service.contract_board(self.uid)
        job = jobs[0]
        await self.database.modify_item(self.uid, job.item, job.quantity)
        sell_price = resolve_item(job.item)["sell_price"] * job.quantity
        with patch("pebbles_shop._get_db", AsyncMock(return_value=self.database)):
            delivery, sale = await asyncio.gather(
                self.service.deliver(self.uid, day, job.id),
                atomic_modify_wallet_and_inventory(self.uid, sell_price, job.item, -job.quantity),
                return_exceptions=True,
            )
        contract_paid = not isinstance(delivery, Exception)
        self.assertIsInstance(sale, tuple)
        self.assertEqual(int(contract_paid) + int(sale[0]), 1)
        self.assertEqual(await self.wallet(), 500 + (job.reward if contract_paid else sell_price))
        self.assertEqual(await self.database.get_inventory(self.uid), [])

    async def test_concurrent_shop_sales_pay_once(self):
        from pebbles_shop import atomic_modify_wallet_and_inventory
        await self.database.modify_item(self.uid, "rare_cod", 1)
        with patch("pebbles_shop._get_db", AsyncMock(return_value=self.database)):
            sales = await asyncio.gather(*(atomic_modify_wallet_and_inventory(self.uid, 450, "rare_cod", -1) for _ in range(20)))
        self.assertEqual(sum(result[0] for result in sales), 1)
        self.assertEqual(await self.wallet(), 950)

    async def test_shop_failure_rolls_back_item_debit(self):
        from pebbles_shop import atomic_modify_wallet_and_inventory
        await self.database.modify_item(self.uid, "rare_cod", 1)
        # A failing statement after item removal must roll back both changes.
        with patch("pebbles_shop._get_db", AsyncMock(return_value=self.database)):
            with self.assertRaises(TypeError):
                await atomic_modify_wallet_and_inventory(self.uid, 450, "rare_cod", -1, capacity_delta="invalid")
        self.assertEqual(await self.wallet(), 500)
        self.assertEqual((await self.database.get_inventory(self.uid))[0].quantity, 1)

    async def test_old_daily_board_cannot_be_claimed(self):
        day, jobs, _, _ = await self.service.contract_board(self.uid)
        with patch("pebbles_adventure_db.day_key", return_value="2099-01-01"):
            with self.assertRaisesRegex(AdventureError, "expired"):
                await self.service.deliver(self.uid, day, jobs[0].id)

    async def test_contract_rotation_is_deterministic(self):
        self.assertEqual(daily_contracts("2026-11-10"), daily_contracts("2026-11-10"))
        self.assertEqual(len({c.id for c in daily_contracts("2026-11-10")}), 3)
        self.assertTrue(all(c in CONTRACTS for c in daily_contracts("2026-11-10")))

    async def test_collection_survives_sale_and_pays_once(self):
        key, required, reward = COLLECTIONS[1]
        for item in required:
            await self.database.modify_item(self.uid, item, 1)
            await self.database.modify_item(self.uid, item, -1)
        results = await asyncio.gather(*(self.service.journal(self.uid, claim=True) for _ in range(20)))
        self.assertEqual(sum(result[2] for result in results), reward)
        self.assertEqual(await self.wallet(), 500 + reward)
        self.assertIn(key, (await AdventureService(self.database).journal(self.uid))[1])

    async def test_existing_inventory_is_backfilled(self):
        await self.database.ensure_tables()
        async with self.database.acquire() as conn:
            await conn.execute("INSERT INTO pebbles_inventory (user_id, item_id, quantity) VALUES ($1, 'ancient_fossil', 1)", self.uid)
        self.assertIn("ancient_fossil", (await self.service.journal(self.uid))[0])

    async def test_settlement_failure_rolls_back_rewards_and_decision(self):
        run = await self.service.expedition(self.uid)
        run = await self.service.choose(self.uid, run["token"], "coast")
        run = await self.service.choose(self.uid, run["token"], "careful")
        with patch.object(self.service, "_credit", AsyncMock(side_effect=RuntimeError("database error"))):
            with self.assertRaisesRegex(RuntimeError, "database error"):
                await self.service.choose(self.uid, run["token"], "return")
        self.assertEqual(await self.wallet(), 500)
        resumed = await self.service.expedition(self.uid)
        self.assertEqual(resumed["token"], run["token"])
        self.assertEqual(resumed["pebbles"], run["pebbles"])

    async def test_command_registration_and_unload(self):
        bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
        with patch("pebbles_adventures.adventures", self.service):
            cog = PebblesAdventures(bot)
            await bot.add_cog(cog)
            group = bot.tree.get_command("pebbles")
            self.assertEqual({c.name for c in group.commands}, {"expedition", "contracts", "collection"})
            self.assertEqual(group.get_command("expedition").parameters[0].name, "supplies")
            await bot.remove_cog(cog.qualified_name)
            self.assertEqual(group.commands, [])
        await bot.close()

    async def test_views_fit_discord_limits_in_all_locales(self):
        run = await self.service.expedition(self.uid)
        board = await self.service.contract_board(self.uid)
        journal = await self.service.journal(self.uid)
        # Exercise every stage in each route, not only the opening menu.
        runs = [run, dict(run, ended=True, event="returned"), dict(run, ended=True, event="lost")]
        runs += [dict(run, route=route, stage=stage, event="route") for route in ROUTES for stage in range(3)]
        for lang in ("en", "de", "pl"):
            for view in [*(ExpeditionView(self.uid, lang, r) for r in runs), ContractsView(self.uid, lang, board), CollectionView(self.uid, lang, journal)]:
                payload = view.to_components()
                encoded = json.dumps(payload, ensure_ascii=False)
                self.assertNotIn("pebbles.adventure.", encoded)
                text_length = 0
                for child in view.walk_children():
                    if isinstance(child, discord.ui.TextDisplay):
                        self.assertLessEqual(len(child.content), 4000)
                        text_length += len(child.content)
                    if isinstance(child, discord.ui.Button):
                        self.assertLessEqual(len(child.label), 80)
                        if child.custom_id:
                            self.assertLessEqual(len(child.custom_id), 100)
                self.assertLessEqual(text_length, 4000)
                view.stop()

    async def test_buttons_reject_other_players(self):
        run = await self.service.expedition(self.uid)
        view = ExpeditionView(self.uid, "en", run)
        interaction = MagicMock()
        interaction.user.id = 999
        interaction.response.send_message = AsyncMock()
        self.assertFalse(await view.interaction_check(interaction))
        interaction.response.send_message.assert_awaited_once()
        view.stop()
