"""Expeditions, rotating contracts, and a permanent discovery journal."""
from __future__ import annotations

import datetime
import sys
from pathlib import Path

import discord
from discord import app_commands, ui
from discord.ext import commands

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from locales import get_string, resolve_locale
from ui_templates import template
from pebble_utils import get_or_create_pebbles_group
from pebbles_adventure_data import COLLECTIONS, ROUTES
from pebbles_adventure_db import AdventureError, adventures


def tr(key, lang, **values):
    return get_string(f"pebbles.adventure.{key}", lang, **values)


def item_name(item, lang):
    return tr(f"items.{item}", lang)


def loot_text(run, lang):
    items = ", ".join(f"{qty} × {item_name(item, lang)}" for item, qty in run["items"].items())
    return tr("loot", lang, pebbles=run["pebbles"], items=items or tr("none", lang))


class OwnedView(ui.LayoutView):
    def __init__(self, owner_id, lang):
        super().__init__(timeout=180)
        self.owner_id = owner_id
        self.lang = lang
        self.message = None

    async def interaction_check(self, interaction):
        if interaction.user.id == self.owner_id:
            return True
        await interaction.response.send_message(
            view=template.error(tr("title", self.lang), tr("owner", self.lang)), ephemeral=True,
        )
        return False

    async def on_timeout(self):
        for item in self.walk_children():
            if isinstance(item, ui.Button):
                item.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except (discord.NotFound, discord.Forbidden):
                pass

    async def report_error(self, interaction, error):
        values = dict(error.values)
        if "item" in values:
            values["item"] = item_name(values["item"], self.lang)
        await interaction.followup.send(
            view=template.warning(tr("title", self.lang), tr(f"errors.{error.key}", self.lang, **values)),
            ephemeral=True,
        )


class ExpeditionView(OwnedView):
    def __init__(self, owner_id, lang, run):
        super().__init__(owner_id, lang)
        self.run = run
        self.build()

    def build(self):
        run, lang = self.run, self.lang
        self.clear_items()
        if run.get("ended"):
            self.add_item(ui.Container(
                ui.TextDisplay(content="# " + tr("expedition.title", lang)),
                ui.TextDisplay(content=tr(f"expedition.{run['event']}", lang) + "\n\n" + loot_text(run, lang)),
                accent_colour=discord.Colour.green() if run["event"] == "returned" else discord.Colour.red(),
            ))
            return
        if run["route"] is None:
            story = tr("expedition.choose", lang)
            actions = [(route, tr(f"routes.{route}.name", lang), discord.ButtonStyle.primary) for route in ROUTES]
        else:
            route = run["route"]
            story = tr(f"routes.{route}.stage{run['stage']}", lang)
            chance = round(min(0.95, 0.65 + 0.10 * run["supplies"] + 0.10 * run["scarf"]) * 100)
            story += "\n\n" + tr("expedition.odds", lang, chance=chance)
            actions = [
                ("careful", tr("expedition.careful", lang), discord.ButtonStyle.success),
                ("risky", tr("expedition.risky", lang), discord.ButtonStyle.danger),
            ]
        story += "\n\n" + loot_text(run, lang)
        story += "\n" + tr("expedition.equipment", lang,
            supplies=tr("yes" if run["supplies"] else "no", lang),
            scarf=tr("yes" if run["scarf"] else "no", lang))
        if run["event"] in ("careful", "risky"):
            story = tr(f"expedition.{run['event']}_done", lang) + "\n\n" + story
        self.add_item(ui.Container(
            ui.TextDisplay(content="# " + tr("expedition.title", lang)),
            ui.TextDisplay(content=story),
            ui.Separator(),
            ui.TextDisplay(content="-# " + tr("expedition.footer", lang)),
            accent_colour=discord.Colour.blue(),
        ))
        actions.append(("return", tr("expedition.return", lang), discord.ButtonStyle.secondary))
        buttons = []
        for action, label, style in actions:
            button = ui.Button(label=label, style=style, custom_id=f"expedition:{run['token']}:{action}")
            button.callback = self.callback_for(action, run["token"])
            buttons.append(button)
        self.add_item(ui.ActionRow(*buttons))

    def callback_for(self, action, token):
        async def callback(interaction):
            await interaction.response.defer()
            try:
                run = await adventures.choose(self.owner_id, token, action)
            except AdventureError as error:
                await self.report_error(interaction, error)
                return
            # The stored token rejects callbacks from earlier steps and other open views.
            view = ExpeditionView(self.owner_id, self.lang, run)
            view.message = interaction.message
            await interaction.edit_original_response(view=view)
            self.stop()
        return callback


class ContractsView(OwnedView):
    def __init__(self, owner_id, lang, board):
        super().__init__(owner_id, lang)
        self.day, contracts, claimed, inventory = board
        next_day = datetime.datetime.fromisoformat(self.day).replace(tzinfo=datetime.timezone.utc) + datetime.timedelta(days=1)
        lines = [tr("contracts.intro", lang, timestamp=int(next_day.timestamp()))]
        buttons = []
        for contract in contracts:
            done = contract.id in claimed
            title = tr(f"contracts.jobs.{contract.id}", lang)
            lines.append(tr("contracts.line", lang, name=title, quantity=contract.quantity,
                item=item_name(contract.item, lang), owned=inventory.get(contract.item, 0), reward=contract.reward,
                status=tr("contracts.done" if done else "contracts.open", lang)))
            button = ui.Button(label=tr("contracts.deliver", lang, name=title),
                style=discord.ButtonStyle.primary,
                disabled=done or inventory.get(contract.item, 0) < contract.quantity)
            button.callback = self.callback_for(contract.id)
            buttons.append(button)
        self.add_item(ui.Container(
            ui.TextDisplay(content="# " + tr("contracts.title", lang)),
            ui.TextDisplay(content="\n\n".join(lines)),
            accent_colour=discord.Colour.teal(),
        ))
        refresh = ui.Button(label=tr("refresh", lang), style=discord.ButtonStyle.secondary)
        refresh.callback = self.refresh
        self.add_item(ui.ActionRow(*buttons, refresh))

    async def refresh(self, interaction):
        await interaction.response.defer()
        await self.replace(interaction)

    async def replace(self, interaction):
        view = ContractsView(self.owner_id, self.lang, await adventures.contract_board(self.owner_id))
        view.message = interaction.message
        await interaction.edit_original_response(view=view)
        self.stop()

    def callback_for(self, contract_id):
        async def callback(interaction):
            await interaction.response.defer()
            try:
                contract = await adventures.deliver(self.owner_id, self.day, contract_id)
            except AdventureError as error:
                await self.report_error(interaction, error)
            else:
                await interaction.followup.send(view=template.success(tr("contracts.title", self.lang),
                    tr("contracts.paid", self.lang, reward=contract.reward)), ephemeral=True)
            await self.replace(interaction)
        return callback


class CollectionView(OwnedView):
    def __init__(self, owner_id, lang, journal):
        super().__init__(owner_id, lang)
        found, claimed, reward = journal
        lines = [tr("collection.intro", lang)]
        if reward:
            lines.append(tr("collection.paid", lang, reward=reward))
        available = False
        for key, required, amount in COLLECTIONS:
            complete = set(required) <= found
            available |= complete and key not in claimed
            entries = "\n".join(tr("collection.entry", lang,
                status=tr("collection.found" if item in found else "collection.unknown", lang),
                item=item_name(item, lang)) for item in required)
            lines.append(tr("collection.set", lang, name=tr(f"collection.sets.{key}", lang),
                count=sum(item in found for item in required), total=len(required), reward=amount,
                title=tr(f"collection.titles.{key}", lang),
                status=tr("collection.claimed" if key in claimed else "collection.ready" if complete else "collection.progress", lang)) + "\n" + entries)
        self.add_item(ui.Container(
            ui.TextDisplay(content="# " + tr("collection.title", lang)),
            ui.TextDisplay(content="\n\n".join(lines)), accent_colour=discord.Colour.gold(),
        ))
        claim = ui.Button(label=tr("collection.claim", lang), style=discord.ButtonStyle.success, disabled=not available)
        claim.callback = self.claim
        self.add_item(ui.ActionRow(claim))

    async def claim(self, interaction):
        await interaction.response.defer()
        journal = await adventures.journal(self.owner_id, claim=True)
        view = CollectionView(self.owner_id, self.lang, journal)
        view.message = interaction.message
        await interaction.edit_original_response(view=view)
        self.stop()


class PebblesAdventures(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.registered = []

    async def cog_load(self):
        await adventures.db.ensure_tables()
        group = get_or_create_pebbles_group(self.bot)
        for name, description, callback in (
            ("expedition", "Explore three Antarctic routes; return with loot or push deeper", self.expedition),
            ("contracts", "Deliver gathered items for rotating daily contract rewards", self.contracts),
            ("collection", "Track discoveries and claim permanent collection milestones", self.collection),
        ):
            if group.get_command(name) is None:
                command = app_commands.Command(name=name, description=description, callback=callback)
                command.binding = self
                group.add_command(command)
                self.registered.append(name)

    async def cog_unload(self):
        group = self.bot.tree.get_command("pebbles")
        if isinstance(group, app_commands.Group):
            for name in self.registered:
                group.remove_command(name)

    @app_commands.describe(supplies="Buy a 100-pebble supply pack for +10 percentage points on risky expedition choices")
    async def expedition(self, interaction: discord.Interaction, supplies: bool = False):
        lang = await resolve_locale(interaction)
        await interaction.response.defer()
        try:
            run = await adventures.expedition(interaction.user.id, supplies)
        except AdventureError as error:
            await interaction.followup.send(view=template.warning(tr("expedition.title", lang),
                tr(f"errors.{error.key}", lang, **error.values)), ephemeral=True)
            return
        view = ExpeditionView(interaction.user.id, lang, run)
        view.message = await interaction.followup.send(view=view, wait=True)

    async def contracts(self, interaction: discord.Interaction):
        lang = await resolve_locale(interaction)
        await interaction.response.defer()
        view = ContractsView(interaction.user.id, lang, await adventures.contract_board(interaction.user.id))
        view.message = await interaction.followup.send(view=view, wait=True)

    async def collection(self, interaction: discord.Interaction):
        lang = await resolve_locale(interaction)
        await interaction.response.defer()
        view = CollectionView(interaction.user.id, lang, await adventures.journal(interaction.user.id))
        view.message = await interaction.followup.send(view=view, wait=True)


async def setup(bot):
    await bot.add_cog(PebblesAdventures(bot))
