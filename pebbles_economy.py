"""
nite-pebbles/pebbles_economy.py
Pebbles Economy System — Core Banking, Transfer, Robbery & Leaderboard Slash Commands.
Implements the /pebbles slash command group with full Components V2 UI, PostgreSQL/SQLite
persistence, server feature gating, and strict localization.

Zero embeds permitted (GEMINI.md Rule 2).
"""

from __future__ import annotations

import datetime
import math
import logging
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import discord
from discord import app_commands
from discord.ext import commands

# Ensure workspace root and nite-pebbles are on sys.path for direct imports
_CURRENT_DIR = Path(__file__).resolve().parent
_WORKSPACE_ROOT = _CURRENT_DIR.parent
for _p in [str(_CURRENT_DIR), str(_WORKSPACE_ROOT)]:
    if _p not in sys.path:
        sys.path.insert(0, _p)

# Custom Emojis & Constants
from pebbles_constants import (
    STARTING_WALLET,
    STARTING_BANK_CAPACITY,
    DEFAULT_TRANSFER_TAX_RATE,
    COOLDOWN_ROB,
    COOLDOWN_ROB_SUCCESS,
    ROB_IMMUNITY_DURATION,
    MIN_ROB_WALLET_THRESHOLD,
    EMOJI_PEBBLE,
    EMOJI_CHECK,
    EMOJI_CROSS,
    EMOJI_WARNING,
    EMOJI_CLOCK,
    calculate_rob_success_rate,
)
from pebble_utils import (
    get_or_create_pebbles_group,
    get_cooldown_remaining,
    record_cooldown,
)

try:
    from pebbles_voting import maybe_get_vote_hint
except ImportError:
    async def maybe_get_vote_hint(*args: Any, **kwargs: Any) -> Optional[str]:
        return None
from pebbles_ui import (
    EMOJI_BANK,
    EMOJI_NETWORTH,
)

# UI Components V2 Views
from pebbles_ui import (
    BalanceView,
    TransactionView,
    LeaderboardView,
    CooldownView,
)

# Database Singleton and Custom Exceptions
from pebbles_db import (
    pebbles_db,
    PebbleAccount,
    GuildPebbleConfig,
    RobResult,
    PebblesDatabaseError,
    InsufficientFundsError,
    BankCapacityExceededError,
    SelfTransferError,
    CooldownActiveError,
)

# Localization and V2 Template Generator
from locales import get_string, resolve_locale
from ui_templates import template


# ==============================================================================
# Feature Gating Helper
# ==============================================================================

async def check_economy_active(interaction: discord.Interaction) -> bool:
    """Pebbles is user-wide (not per-server), so it is always active."""
    return True


# ==============================================================================
# Slash Command Group: /pebbles
# ==============================================================================

class PebblesEconomy(commands.Cog, name="PebblesEconomy"):
    """
    Core Slash Command Cog for the NiteBot Pebbles Economy System.
    Provides /pebbles balance, deposit, withdraw, pay, rob, and leaderboard commands.
    """

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        if hasattr(self.bot, "tree") and self.bot.tree is not None:
            self.pebbles_group = get_or_create_pebbles_group(self.bot)
            self._register_subcommands()
        else:
            self.pebbles_group = None

    def _register_subcommands(self) -> None:
        """Dynamically registers economy subcommands onto the unified /pebbles group."""
        if not hasattr(self.bot, "tree") or self.bot.tree is None:
            return

        self.pebbles_group = get_or_create_pebbles_group(self.bot)
        subcommands = [
            ("balance", "Check pebble wallet and bank balances", self.balance),
            ("deposit", "Deposit pebbles into your secure bank vault", self.deposit),
            ("withdraw", "Withdraw pebbles from your secure bank vault", self.withdraw),
            ("pay", "Pay pebbles to another penguin", self.pay),
            ("rob", "Attempt to snatch pebbles from another penguin's wallet", self.rob),
            ("leaderboard", "View the top richest penguins", self.leaderboard),
        ]
        for name, desc, cb in subcommands:
            if isinstance(getattr(self, name, None), app_commands.Command):
                continue
            existing = self.pebbles_group.get_command(name)
            if existing is None:
                cmd = app_commands.Command(name=name, description=desc, callback=cb)
                cmd.binding = self
                self.pebbles_group.add_command(cmd)
                setattr(self, name, cmd)
            else:
                setattr(self, name, existing)

    async def cog_load(self) -> None:
        """Dynamically mounts commands onto bot's CommandTree during cog loading."""
        self._register_subcommands()

    async def cog_unload(self) -> None:
        """Detaches registered subcommands if extension is unloaded."""
        if hasattr(self.bot, "tree") and self.bot.tree:
            group = self.bot.tree.get_command("pebbles")
            if isinstance(group, app_commands.Group):
                for name in ["balance", "deposit", "withdraw", "pay", "rob", "leaderboard"]:
                    group.remove_command(name)

    # --------------------------------------------------------------------------
    # 1. /pebbles balance [user]
    # --------------------------------------------------------------------------

    @app_commands.describe(user="The penguin whose balance you want to check")
    async def balance(
        self,
        interaction: discord.Interaction,
        user: Optional[Union[discord.Member, discord.User]] = None,
    ) -> None:
        """Displays user's liquid wallet pouch, secure bank nest, net worth, and capacity."""
        if not await check_economy_active(interaction):
            return

        lang = await resolve_locale(interaction)
        target = user or interaction.user

        # Prevent bot checks
        if getattr(target, "bot", False):
            title = get_string("pebbles.balance.title", lang)
            msg = get_string("pebbles.errors.cannot_pay_bot", lang)
            view = template.error(title=title, message=msg)
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        account = await pebbles_db.get_account(target.id)

        wallet = account.wallet_balance
        bank = account.bank_balance
        capacity = account.bank_capacity
        net_worth = account.net_worth

        # Resolve partner if married
        partner_obj = None
        if account.is_married and interaction.guild:
            partner_obj = interaction.guild.get_member(account.spouse_id)
        if not partner_obj and account.is_married and self.bot:
            partner_obj = self.bot.get_user(account.spouse_id)

        economy = self

        class BankingModal(discord.ui.Modal):
            async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
                logging.getLogger(__name__).error(
                    "Banking form failed (%s)", self.action,
                    exc_info=(type(error), error, error.__traceback__),
                )
                view = template.error(
                    title=get_string("pebbles.balance.modal_error_title", lang),
                    message=get_string("pebbles.balance.modal_error_desc", lang),
                )
                if interaction.response.is_done():
                    await interaction.followup.send(view=view, ephemeral=True)
                else:
                    await interaction.response.send_message(view=view, ephemeral=True)

            def __init__(self, action: str):
                self.action = action
                super().__init__(title=get_string(f"pebbles.buttons.{action}", lang))
                if action == "transfer":
                    self.recipient = discord.ui.TextInput(
                        label=get_string("pebbles.balance.modal_recipient_label", lang)[:45], max_length=32,
                    )
                    self.add_item(self.recipient)
                self.amount = discord.ui.TextInput(
                    label=get_string("pebbles.balance.modal_amount_label", lang)[:45],
                    placeholder=(
                        get_string("pebbles.balance.modal_amount_transfer_ph", lang)
                        if action == "transfer"
                        else get_string("pebbles.balance.modal_amount_bank_ph", lang)
                    )[:100],
                    max_length=32,
                )
                self.add_item(self.amount)

            async def on_submit(self, submission: discord.Interaction) -> None:
                amount = self.amount.value.strip()
                if self.action == "deposit":
                    await type(economy).deposit(economy, submission, amount)
                elif self.action == "withdraw":
                    await type(economy).withdraw(economy, submission, amount)
                else:
                    try:
                        numeric_amount = int(amount)
                        if not 1 <= numeric_amount <= 100_000_000:
                            raise ValueError
                        recipient_id = int(self.recipient.value.strip().removeprefix("<@").removeprefix("!").removesuffix(">"))
                        recipient = economy.bot.get_user(recipient_id)
                        if recipient is None:
                            recipient = await economy.bot.fetch_user(recipient_id)
                    except (ValueError, discord.HTTPException):
                        await submission.response.send_message(
                            view=template.error(
                                title=get_string("pebbles.buttons.transfer", lang),
                                message=get_string("pebbles.balance.modal_transfer_invalid", lang),
                            ),
                            ephemeral=True,
                        )
                        return
                    await type(economy).pay(economy, submission, recipient, numeric_amount)

        async def deposit_form(click: discord.Interaction) -> None:
            await click.response.send_modal(BankingModal("deposit"))

        async def withdraw_form(click: discord.Interaction) -> None:
            await click.response.send_modal(BankingModal("withdraw"))

        async def transfer_form(click: discord.Interaction) -> None:
            await click.response.send_modal(BankingModal("transfer"))

        rank = await pebbles_db.get_user_rank(target.id)
        vote_hint = None
        if target.id == interaction.user.id:
            vote_hint = await maybe_get_vote_hint(interaction.user.id, lang=lang, bot=self.bot, context="balance")

        view = BalanceView(
            user=target,
            wallet=wallet,
            bank=bank,
            capacity=capacity,
            net_worth=net_worth,
            rank=rank,
            lang=lang,
            partner=partner_obj,
            on_deposit=deposit_form,
            on_withdraw=withdraw_form,
            on_transfer=transfer_form,
            vote_hint=vote_hint,
        )

        await interaction.response.send_message(view=view)

    # --------------------------------------------------------------------------
    # 2. /pebbles deposit <amount>
    # --------------------------------------------------------------------------

    @app_commands.describe(amount="Amount of pebbles to deposit, or 'all', 'max'")
    async def deposit(
        self,
        interaction: discord.Interaction,
        amount: str,
    ) -> None:
        """Deposits pebbles from liquid pouch into secure bank nest with capacity clamping."""
        if not await check_economy_active(interaction):
            return

        lang = await resolve_locale(interaction)
        amt_str = amount.strip().lower()

        account = await pebbles_db.get_account(interaction.user.id)
        wallet = account.wallet_balance
        bank = account.bank_balance
        capacity = account.bank_capacity
        space = max(0, capacity - bank)

        # Pre-flight validations
        if wallet <= 0:
            title = get_string("pebbles.deposit.title", lang)
            msg = get_string("pebbles.errors.insufficient_wallet", lang, needed=1, have=wallet)
            view = template.error(title=title, message=msg)
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        if space <= 0:
            title = get_string("pebbles.deposit.title", lang)
            msg = get_string("pebbles.errors.bank_full", lang, capacity=capacity, space=0)
            view = template.error(title=title, message=msg)
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        # Resolve deposit amount
        if amt_str in ("all", "max"):
            deposit_amount = min(wallet, space)
        else:
            try:
                numeric_val = int(amt_str)
            except ValueError:
                title = get_string("pebbles.deposit.title", lang)
                msg = get_string("pebbles.errors.invalid_amount", lang)
                view = template.error(title=title, message=msg)
                await interaction.response.send_message(view=view, ephemeral=True)
                return

            if numeric_val <= 0:
                title = get_string("pebbles.deposit.title", lang)
                msg = get_string("pebbles.errors.invalid_amount", lang)
                view = template.error(title=title, message=msg)
                await interaction.response.send_message(view=view, ephemeral=True)
                return

            if numeric_val > wallet:
                title = get_string("pebbles.deposit.title", lang)
                msg = get_string("pebbles.errors.insufficient_wallet", lang, needed=numeric_val, have=wallet)
                view = template.error(title=title, message=msg)
                await interaction.response.send_message(view=view, ephemeral=True)
                return

            # Enforce capacity clamp: deposit up to available nest space
            deposit_amount = min(numeric_val, space)

        try:
            new_wallet, new_bank = await pebbles_db.deposit(interaction.user.id, deposit_amount)
        except InsufficientFundsError:
            title = get_string("pebbles.deposit.title", lang)
            msg = get_string("pebbles.errors.insufficient_wallet", lang, needed=deposit_amount, have=wallet)
            view = template.error(title=title, message=msg)
            await interaction.response.send_message(view=view, ephemeral=True)
            return
        except BankCapacityExceededError:
            title = get_string("pebbles.deposit.title", lang)
            msg = get_string("pebbles.errors.bank_full", lang, capacity=capacity, space=space)
            view = template.error(title=title, message=msg)
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        title = get_string("pebbles.deposit.title", lang)
        view = TransactionView(
            title=title,
            amount=deposit_amount,
            new_wallet=new_wallet,
            new_bank=new_bank,
            lang=lang,
            action_type="deposit",
        )
        await interaction.response.send_message(view=view)

    # --------------------------------------------------------------------------
    # 3. /pebbles withdraw <amount>
    # --------------------------------------------------------------------------

    @app_commands.describe(amount="Amount of pebbles to withdraw, or 'all'")
    async def withdraw(
        self,
        interaction: discord.Interaction,
        amount: str,
    ) -> None:
        """Transfers pebbles from secure bank nest back to liquid pouch."""
        if not await check_economy_active(interaction):
            return

        lang = await resolve_locale(interaction)
        amt_str = amount.strip().lower()

        account = await pebbles_db.get_account(interaction.user.id)
        bank = account.bank_balance

        if bank <= 0:
            title = get_string("pebbles.withdraw.title", lang)
            msg = get_string("pebbles.errors.insufficient_bank", lang, needed=1, have=bank)
            view = template.error(title=title, message=msg)
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        if amt_str in ("all", "max"):
            withdraw_amount = bank
        else:
            try:
                numeric_val = int(amt_str)
            except ValueError:
                title = get_string("pebbles.withdraw.title", lang)
                msg = get_string("pebbles.errors.invalid_amount", lang)
                view = template.error(title=title, message=msg)
                await interaction.response.send_message(view=view, ephemeral=True)
                return

            if numeric_val <= 0:
                title = get_string("pebbles.withdraw.title", lang)
                msg = get_string("pebbles.errors.invalid_amount", lang)
                view = template.error(title=title, message=msg)
                await interaction.response.send_message(view=view, ephemeral=True)
                return

            if numeric_val > bank:
                title = get_string("pebbles.withdraw.title", lang)
                msg = get_string("pebbles.errors.insufficient_bank", lang, needed=numeric_val, have=bank)
                view = template.error(title=title, message=msg)
                await interaction.response.send_message(view=view, ephemeral=True)
                return

            withdraw_amount = numeric_val

        try:
            new_wallet, new_bank = await pebbles_db.withdraw(interaction.user.id, withdraw_amount)
        except InsufficientFundsError:
            title = get_string("pebbles.withdraw.title", lang)
            msg = get_string("pebbles.errors.insufficient_bank", lang, needed=withdraw_amount, have=bank)
            view = template.error(title=title, message=msg)
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        title = get_string("pebbles.withdraw.title", lang)
        view = TransactionView(
            title=title,
            amount=withdraw_amount,
            new_wallet=new_wallet,
            new_bank=new_bank,
            lang=lang,
            action_type="withdraw",
        )
        await interaction.response.send_message(view=view)

    # --------------------------------------------------------------------------
    # 4. /pebbles pay <target> <amount>
    # --------------------------------------------------------------------------

    @app_commands.describe(
        target="The penguin to send pebbles to",
        amount="Amount of pebbles to transfer",
    )
    async def pay(
        self,
        interaction: discord.Interaction,
        target: Union[discord.Member, discord.User],
        amount: app_commands.Range[int, 1, 100_000_000],
    ) -> None:
        """Transfers pebbles between users atomically, deducting and burning server tax."""
        if not await check_economy_active(interaction):
            return

        lang = await resolve_locale(interaction)

        # Validation: positive amount
        if amount <= 0:
            title = get_string("pebbles.pay.title", lang)
            msg = get_string("pebbles.errors.invalid_amount", lang)
            view = template.error(title=title, message=msg)
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        # Validation: cannot pay self
        if target.id == interaction.user.id:
            title = get_string("pebbles.pay.title", lang)
            msg = get_string("pebbles.errors.cannot_pay_self", lang)
            view = template.error(title=title, message=msg)
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        # Validation: cannot pay bot
        if getattr(target, "bot", False):
            title = get_string("pebbles.pay.title", lang)
            msg = get_string("pebbles.errors.cannot_pay_bot", lang)
            view = template.error(title=title, message=msg)
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        # Check sender wallet balance
        sender_acc = await pebbles_db.get_account(interaction.user.id)
        if sender_acc.wallet_balance < amount:
            title = get_string("pebbles.pay.title", lang)
            msg = get_string("pebbles.errors.insufficient_wallet", lang, needed=amount, have=sender_acc.wallet_balance)
            view = template.error(title=title, message=msg)
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        # Fetch server transfer tax rate
        tax_rate = DEFAULT_TRANSFER_TAX_RATE

        try:
            sender_bal, receiver_bal, tax_burned = await pebbles_db.transfer(
                from_user=interaction.user.id,
                to_user=target.id,
                amount=amount,
                tax_rate=tax_rate,
            )
        except SelfTransferError:
            title = get_string("pebbles.pay.title", lang)
            msg = get_string("pebbles.errors.cannot_pay_self", lang)
            view = template.error(title=title, message=msg)
            await interaction.response.send_message(view=view, ephemeral=True)
            return
        except InsufficientFundsError:
            title = get_string("pebbles.pay.title", lang)
            msg = get_string("pebbles.errors.insufficient_wallet", lang, needed=amount, have=sender_acc.wallet_balance)
            view = template.error(title=title, message=msg)
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        title = get_string("pebbles.pay.title", lang)
        view = TransactionView(
            title=title,
            amount=amount,
            new_wallet=sender_bal,
            new_bank=sender_acc.bank_balance,
            lang=lang,
            recipient=target,
            tax_burned=tax_burned,
            action_type="pay",
        )
        await interaction.response.send_message(view=view)

    # --------------------------------------------------------------------------
    # 5. /pebbles rob <target>
    # --------------------------------------------------------------------------

    @app_commands.describe(target="The penguin whose wallet pouch you want to rob")
    async def rob(
        self,
        interaction: discord.Interaction,
        target: Union[discord.Member, discord.User],
    ) -> None:
        """
        Attempts to rob liquid wallet pebbles from target.
        Protected by Padlock defenses, 2h rob immunity, server robbing toggle,
        and relative balance odds (25% to 65%). Bank nest is 100% immune.
        """
        if not await check_economy_active(interaction):
            return

        lang = await resolve_locale(interaction)

        # Validation: cannot rob self
        if target.id == interaction.user.id:
            title = get_string("pebbles.rob.title", lang)
            msg = get_string("pebbles.errors.cannot_pay_self", lang)
            view = template.error(title=title, message=msg)
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        # Validation: cannot rob bot
        if getattr(target, "bot", False):
            title = get_string("pebbles.rob.title", lang)
            msg = get_string("pebbles.errors.cannot_pay_bot", lang)
            view = template.error(title=title, message=msg)
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        # Check server configuration for robbery
        rob_cooldown = COOLDOWN_ROB

        # 1. Cooldown read-only check (do NOT update cooldown yet!)
        is_ready, rem_sec = await get_cooldown_remaining(
            pebbles_db, interaction.user.id, "rob", rob_cooldown
        )
        if not is_ready:
            view = CooldownView(command_name="rob", retry_after=rem_sec, lang=lang)
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        # 2. Pre-flight wallet balance and passive mode checks
        robber_acc = await pebbles_db.get_account(interaction.user.id)
        victim_acc = await pebbles_db.get_account(target.id)

        target_name = getattr(target, "display_name", str(target))

        # Pre-flight check for passive mode
        if robber_acc.passive_mode:
            msg = get_string("pebbles.rob.robber_passive", lang)
            if msg.startswith("[") and msg.endswith("]"):
                msg = "You are in passive mode and cannot rob other penguins!"
            view = template.error(
                title=get_string("pebbles.rob.title", lang),
                message=msg,
            )
            return await interaction.response.send_message(view=view, ephemeral=True)

        if victim_acc.passive_mode:
            msg = get_string("pebbles.rob.victim_passive", lang)
            if msg.startswith("[") and msg.endswith("]"):
                msg = f"{target_name} is in passive mode and cannot be robbed!"
            view = template.error(
                title=get_string("pebbles.rob.title", lang),
                message=msg,
            )
            return await interaction.response.send_message(view=view, ephemeral=True)

        if robber_acc.wallet_balance < MIN_ROB_WALLET_THRESHOLD:
            title = get_string("pebbles.rob.title", lang)
            msg = get_string("pebbles.rob.robber_too_poor", lang, min_amount=MIN_ROB_WALLET_THRESHOLD)
            view = template.error(title=title, message=msg)
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        if victim_acc.wallet_balance < MIN_ROB_WALLET_THRESHOLD:
            title = get_string("pebbles.rob.title", lang)
            msg = get_string("pebbles.rob.target_too_poor", lang, target=target_name, min_amount=MIN_ROB_WALLET_THRESHOLD)
            view = template.error(title=title, message=msg)
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        # 3. Check victim rob immunity shield (2 hours)
        if victim_acc.last_robbed_utc:
            v_last = victim_acc.last_robbed_utc
            if v_last.tzinfo is None:
                v_last = v_last.replace(tzinfo=datetime.timezone.utc)
            now_utc = datetime.datetime.now(datetime.timezone.utc)
            elapsed = (now_utc - v_last).total_seconds()
            if elapsed < ROB_IMMUNITY_DURATION:
                rem_immunity = int(ROB_IMMUNITY_DURATION - elapsed)
                unlock_ts = int(now_utc.timestamp() + rem_immunity)
                title = get_string("pebbles.rob.title", lang)
                msg = get_string("pebbles.rob.cooldown", lang, time_left=f"<t:{unlock_ts}:R>")
                view = template.warning(title=title, message=msg)
                await interaction.response.send_message(view=view, ephemeral=True)
                return

        # 4. Execute atomic robbery transaction in DB
        try:
            rob_result: RobResult = await pebbles_db.rob(interaction.user.id, target.id)
        except InsufficientFundsError:
            title = get_string("pebbles.rob.title", lang)
            msg = get_string("pebbles.rob.robber_too_poor", lang, min_amount=MIN_ROB_WALLET_THRESHOLD)
            view = template.error(title=title, message=msg)
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        # If transaction aborted due to pre-flight boundary conditions, do NOT burn cooldown!
        if rob_result.message_key in ("victim_too_poor", "victim_shielded", "victim_passive", "robber_passive"):
            title = get_string("pebbles.rob.title", lang)
            if rob_result.message_key == "victim_too_poor":
                msg = get_string("pebbles.rob.target_too_poor", lang, target=target_name, min_amount=MIN_ROB_WALLET_THRESHOLD)
            elif rob_result.message_key == "victim_shielded":
                msg = get_string("pebbles.rob.cooldown", lang, time_left="recently")
            elif rob_result.message_key == "victim_passive":
                msg = get_string("pebbles.rob.victim_passive", lang)
                if msg.startswith("[") and msg.endswith("]"):
                    msg = f"{target_name} is in passive mode and cannot be robbed!"
            elif rob_result.message_key == "robber_passive":
                msg = get_string("pebbles.rob.robber_passive", lang)
                if msg.startswith("[") and msg.endswith("]"):
                    msg = "You are in passive mode and cannot rob other penguins!"
            else:
                msg = get_string(f"pebbles.rob.{rob_result.message_key}", lang)
            view = template.warning(title=title, message=msg)
            return await interaction.response.send_message(view=view, ephemeral=True)

        # 5. Apply cooldown only on genuine attempts (success or caught with fine)
        now = time.time()
        if rob_result.success:
            await record_cooldown(pebbles_db, interaction.user.id, "rob", now - (rob_cooldown - COOLDOWN_ROB_SUCCESS))
        else:
            await record_cooldown(pebbles_db, interaction.user.id, "rob", now)

        title = get_string("pebbles.rob.title", lang)

        # Handle specific robbery outcomes
        if rob_result.padlock_broken or rob_result.message_key == "padlock_defended":
            msg = get_string("pebbles.rob.padlock_defended", lang, target=target_name)
            view = template.warning(title=title, message=msg)
        elif rob_result.guard_triggered or rob_result.message_key == "guard_defended":
            msg = get_string(
                "pebbles.rob.failed",
                lang,
                target=target_name,
                fine=rob_result.fine,
            )
            view = template.warning(title=title, message=msg)
        elif rob_result.success:
            msg = get_string(
                "pebbles.rob.success",
                lang,
                target=target_name,
                amount=rob_result.amount_stolen,
            )
            view = template.success(title=title, message=msg)
        else:
            msg = get_string(
                "pebbles.rob.failed",
                lang,
                target=target_name,
                fine=rob_result.fine,
            )
            view = template.error(title=title, message=msg)

        await interaction.response.send_message(view=view)

    # --------------------------------------------------------------------------
    # 6. /pebbles leaderboard [category] [scope]
    # --------------------------------------------------------------------------

    @app_commands.describe(
        category="Ranking category: net_worth, wallet, or bank",
        scope="Ranking scope: server or global",
    )
    @app_commands.choices(
        category=[
            app_commands.Choice(name="Net Worth", value="net_worth"),
            app_commands.Choice(name="Wallet Pouch", value="wallet"),
            app_commands.Choice(name="Bank Vault", value="bank"),
        ],
        scope=[
            app_commands.Choice(name="Server", value="server"),
            app_commands.Choice(name="Global", value="global"),
        ],
    )
    async def leaderboard(
        self,
        interaction: discord.Interaction,
        category: str = "net_worth",
        scope: str = "global",
    ) -> None:
        """Renders paginated wealth leaderboard filtered by category and scope."""
        if not await check_economy_active(interaction):
            return

        lang = await resolve_locale(interaction)

        # Handle Choice instances if passed
        cat_val = category.value if isinstance(category, app_commands.Choice) else (category or "net_worth")
        scope_val = scope.value if isinstance(scope, app_commands.Choice) else (scope or "server")

        # In DMs, scope is forced to global
        effective_scope = "global"
        db_sort_by = "total" if cat_val == "net_worth" else cat_val

        # Fetch accounts from DB
        raw_accounts = await pebbles_db.get_leaderboard(
            guild_id=None,
            sort_by=db_sort_by,
            limit=50,
            offset=0,
        )

        # Format entries list with resolved display names
        entries: List[Dict[str, Any]] = []
        user_rank: Optional[int] = None

        for idx, acc in enumerate(raw_accounts, start=1):
            if acc.user_id == interaction.user.id:
                user_rank = idx

            name = None
            if interaction.guild:
                member = interaction.guild.get_member(acc.user_id)
                if member:
                    name = member.display_name
            if not name and self.bot:
                user_obj = self.bot.get_user(acc.user_id)
                if user_obj:
                    name = user_obj.display_name
            if not name:
                name = f"Penguin `{str(acc.user_id)[-4:]}`"

            if cat_val == "wallet":
                bal = acc.wallet_balance
            elif cat_val == "bank":
                bal = acc.bank_balance
            else:
                bal = acc.net_worth

            entries.append({
                "id": acc.user_id,
                "name": name,
                "balance": bal,
                "wallet": acc.wallet_balance,
                "bank": acc.bank_balance,
                "net_worth": acc.net_worth,
            })

        guild_name = None
        view = LeaderboardView(
            entries=entries,
            category=cat_val,
            scope=effective_scope,
            page=1,
            user_rank=user_rank,
            lang=lang,
            guild_name=guild_name,
            author_id=interaction.user.id,
        )
        await interaction.response.send_message(view=view)


# ==============================================================================
# Cog Setup Entrypoint
# ==============================================================================

async def setup(bot: commands.Bot) -> None:
    """Standard extension loader entrypoint for discord.py."""
    await bot.add_cog(PebblesEconomy(bot))
