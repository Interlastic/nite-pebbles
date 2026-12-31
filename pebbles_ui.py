"""
Pebbles Components V2 UI Layer for NiteBot Economy System.
Built strictly with Discord Components V2 (discord.ui.LayoutView, ui.Container, ui.Section,
ui.TextDisplay, ui.Separator, ui.ActionRow, ui.Thumbnail) and custom emojis.

Zero embeds permitted (GEMINI.md Rule 2).
"""

from __future__ import annotations

import datetime
import math
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

import discord
from discord import ui
from ui_templates import template

# Ensure workspace root and nite-pebbles are on sys.path for direct imports
_CURRENT_DIR = Path(__file__).resolve().parent
_WORKSPACE_ROOT = _CURRENT_DIR.parent
for _p in [str(_CURRENT_DIR), str(_WORKSPACE_ROOT)]:
    if _p not in sys.path:
        sys.path.insert(0, _p)

# Custom Emojis (GEMINI.md Rule 4 & explorer_ui_v2_patterns_4 report)
EMOJI_PEBBLE = "<:niteleft:1450433564444327946>"
EMOJI_PEBBLE_RIGHT = "<:niteright:1450433562825330790>"
EMOJI_CHECK = "<:ch:1481722599590334565>"
EMOJI_CROSS = "<:cr:1481722596327297177>"
EMOJI_WARNING = "<:wn:1520360511039082537>"
EMOJI_CLOCK = "<:cl:1481722597312958485>"
EMOJI_TIMEOUT = "<:tout:1493663578010550374>"
EMOJI_BANK = "🏦"
EMOJI_NETWORTH = "<:cobo:1493663694289371360>"
EMOJI_SWORDS = "⚔️"
EMOJI_BULLET = "<:pending:1505930291175358665>"
EMOJI_SHOP = "🛒"
EMOJI_USER = "🐧"
EMOJI_ID = "<:ID:1493663589246963812>"
EMOJI_LOADING = "<a:ld:1480645826803142839>"

from pebbles_constants import (
    EMOJI_RING,
    EMOJI_HEART,
    EMOJI_CROWN,
    EMOJI_STARS,
    EMOJI_SNOWFLAKE,
    EMOJI_DICE,
    EMOJI_SLOTS,
    EMOJI_FISH,
    EMOJI_PICKAXE,
    EMOJI_SHIELD,
    EMOJI_LOCK,
    EMOJI_COIN,
    EMOJI_PENGUIN,
    EMOJI_DIAMOND,
    EMOJI_CLIPBOARD,
)

from pebble_utils import make_loading_bar

# Import localization helper
try:
    from locales import get_string, resolve_locale
except ImportError:
    def get_string(key: str, lang: str = "en", **kwargs: Any) -> str:
        return f"[{key}]"

    async def resolve_locale(context: Any) -> str:
        return "en"


def _loc(key: str, lang: str = "en", fallback: str = "", **kwargs: Any) -> str:
    """
    Safely retrieves a localized string. Falls back to fallback template
    if the key is missing or unresolved.
    """
    try:
        val = get_string(key, lang, **kwargs)
        if val and not (val.startswith("[") and val.endswith("]")):
            return val
    except Exception:
        pass

    if fallback:
        try:
            return fallback.format(**kwargs)
        except Exception:
            return fallback
    return f"[{key}]"


def render_progress_bar(current: float, max_val: float, size: int = 8) -> str:
    """
    Generates a high-fidelity emoji progress bar using pebble_utils.make_loading_bar.
    Scales ratio (0.0 to 1.0) into [0, size * 10] range.
    """
    if max_val <= 0:
        ratio = 0.0
    else:
        ratio = min(1.0, max(0.0, current / max_val))
    return make_loading_bar(ratio * (size * 10), size=size)


# ===========================================================================
# 1. BalanceView
# ===========================================================================

class BalanceView(ui.LayoutView):
    """
    Components V2 Financial Overview card displaying wallet, nest bank,
    net worth, rank, and visual capacity progress bar with interactive quick-action buttons.
    """

    def __init__(
        self,
        user: Union[discord.User, discord.Member, Any],
        wallet: int,
        bank: int,
        capacity: int = 2500,
        net_worth: Optional[int] = None,
        rank: Optional[int] = None,
        lang: str = "en",
        partner: Optional[Union[discord.User, discord.Member, str]] = None,
        timeout: float = 180.0,
        on_deposit: Optional[Callable[[discord.Interaction], Any]] = None,
        on_withdraw: Optional[Callable[[discord.Interaction], Any]] = None,
        on_transfer: Optional[Callable[[discord.Interaction], Any]] = None,
        vote_hint: Optional[str] = None,
        **kwargs: Any,
    ):
        super().__init__(timeout=timeout)
        self.user = user
        self.user_id = getattr(user, "id", 0)
        self.wallet = int(wallet)
        self.bank = int(bank)
        self.capacity = int(kwargs.get("bank_max", capacity))
        self.net_worth = int(net_worth if net_worth is not None else (self.wallet + self.bank))
        self.rank = rank
        self.lang = lang
        self.partner = partner
        self.partner_bonus = str(kwargs.get("partner_bonus") or kwargs.get("bonus") or "+10% Streak")
        self.on_deposit_callback = on_deposit
        self.on_withdraw_callback = on_withdraw
        self.on_transfer_callback = on_transfer
        self.vote_hint = vote_hint
        self.message: Optional[discord.Message] = None

        self.build_ui()

    def build_ui(self) -> None:
        self.clear_items()

        user_name = getattr(self.user, "display_name", str(self.user))
        avatar_url = getattr(getattr(self.user, "display_avatar", None), "url", None)

        # Calculate progress bar for bank capacity
        bank_bar = render_progress_bar(self.bank, self.capacity, size=8)

        # Localized strings
        title = _loc("pebbles.balance.title", self.lang, "{user}'s Pebble Stash", user=user_name)
        wallet_label = _loc("pebbles.balance.wallet_label", self.lang, "Wallet")
        bank_label = _loc("pebbles.balance.bank_label", self.lang, "Nest Vault")
        net_label = _loc("pebbles.balance.networth_label", self.lang, "Net Worth")

        lines = [
            f"# {title}",
            f"{EMOJI_PEBBLE} **{wallet_label}:** {self.wallet:,} Pebbles",
            f"{EMOJI_BANK} **{bank_label}:** {self.bank:,} / {self.capacity:,} Pebbles",
            f"{bank_bar}",
            f"{EMOJI_NETWORTH} **{net_label}:** {self.net_worth:,} Pebbles",
        ]

        if self.partner:
            partner_name = getattr(self.partner, "display_name", str(self.partner))
            partner_label = _loc(
                "pebbles.balance.partner_married",
                self.lang,
                "Nest Partner: {partner} ({bonus})",
                partner=partner_name,
                bonus=self.partner_bonus,
            )
            lines.append(f"{EMOJI_RING} **{partner_label}**")

        # Create Section with avatar thumbnail accessory if available
        content_text = "\n".join(lines)
        if avatar_url:
            sec = ui.Section(
                ui.TextDisplay(content=content_text),
                accessory=ui.Thumbnail(media=avatar_url),
            )
        else:
            sec = ui.TextDisplay(content=content_text)

        # Subtext footer
        footer_parts = [f"{EMOJI_ID} ID: {self.user_id}"]
        if self.rank is not None:
            rank_str = _loc("pebbles.balance.rank_footer", self.lang, "Global Rank: #{rank}", rank=self.rank)
            footer_parts.append(rank_str)

        footer_content = f"-# {' • '.join(footer_parts)}"
        if self.vote_hint:
            footer_content += f"\n-# {self.vote_hint}"

        container = ui.Container(
            sec,
            ui.Separator(visible=True),
            ui.TextDisplay(content=footer_content),
            accent_colour=discord.Colour.gold(),
        )
        self.add_item(container)

        # Quick action buttons row
        btn_dep = ui.Button(
            label=_loc("pebbles.buttons.deposit", self.lang, "Deposit"),
            style=discord.ButtonStyle.secondary,
            custom_id="btn_bal_deposit",
        )
        btn_with = ui.Button(
            label=_loc("pebbles.buttons.withdraw", self.lang, "Withdraw"),
            style=discord.ButtonStyle.secondary,
            custom_id="btn_bal_withdraw",
        )
        btn_pay = ui.Button(
            label=_loc("pebbles.buttons.transfer", self.lang, "Transfer"),
            style=discord.ButtonStyle.secondary,
            custom_id="btn_bal_transfer",
        )

        async def _deposit_click(interaction: discord.Interaction) -> None:
            if self.on_deposit_callback:
                await self.on_deposit_callback(interaction)
            else:
                msg = _loc("pebbles.balance.deposit_prompt", self.lang, "Use `/pebbles deposit <amount>` to stash your pebbles safely.")
                view = template.info(title=_loc("pebbles.balance.title", self.lang, "Pebble Bank"), message=msg)
                await interaction.response.send_message(view=view, ephemeral=True)

        async def _withdraw_click(interaction: discord.Interaction) -> None:
            if self.on_withdraw_callback:
                await self.on_withdraw_callback(interaction)
            else:
                msg = _loc("pebbles.balance.withdraw_prompt", self.lang, "Use `/pebbles withdraw <amount>` to retrieve pebbles from your nest.")
                view = template.info(title=_loc("pebbles.balance.title", self.lang, "Pebble Bank"), message=msg)
                await interaction.response.send_message(view=view, ephemeral=True)

        async def _transfer_click(interaction: discord.Interaction) -> None:
            if self.on_transfer_callback:
                await self.on_transfer_callback(interaction)
            else:
                msg = _loc("pebbles.balance.transfer_prompt", self.lang, "Use `/pebbles pay <user> <amount>` to transfer pebbles.")
                view = template.info(title=_loc("pebbles.balance.title", self.lang, "Pebble Bank"), message=msg)
                await interaction.response.send_message(view=view, ephemeral=True)

        btn_dep.callback = _deposit_click
        btn_with.callback = _withdraw_click
        btn_pay.callback = _transfer_click

        self.add_item(ui.ActionRow(btn_dep, btn_with, btn_pay))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.user_id and interaction.user.id != self.user_id:
            msg = _loc("ui.status.not_button_owner_general", self.lang, "This menu belongs to someone else.")
            view = template.error(title=_loc("ui.status.error_title", self.lang, "Error"), message=msg)
            await interaction.response.send_message(view=view, ephemeral=True)
            return False
        return True

    async def on_timeout(self) -> None:
        try:
            for item in self.children:
                if isinstance(item, ui.ActionRow):
                    for child in item.children:
                        if hasattr(child, "disabled"):
                            setattr(child, "disabled", True)
                elif hasattr(item, "disabled"):
                    setattr(item, "disabled", True)
            if self.message:
                await self.message.edit(view=self)
        except (discord.HTTPException, discord.NotFound):
            pass


# ===========================================================================
# 2. TransactionView
# ===========================================================================

class TransactionView(ui.LayoutView):
    """
    Components V2 Transaction receipt card for deposits, withdrawals, transfers, and robs.
    """

    def __init__(
        self,
        title: str,
        amount: int,
        new_wallet: int,
        new_bank: int,
        lang: str = "en",
        recipient: Optional[Union[discord.User, discord.Member, str]] = None,
        success: bool = True,
        action_type: str = "transaction",
        tax_burned: int = 0,
        footer: Optional[str] = None,
        timeout: float = 120.0,
        **kwargs: Any,
    ):
        super().__init__(timeout=timeout)
        self.title = title
        self.amount = int(amount)
        self.new_wallet = int(kwargs.get("wallet", new_wallet))
        self.new_bank = int(kwargs.get("bank", new_bank))
        self.lang = lang
        self.recipient = recipient or kwargs.get("target_user")
        self.success = success
        self.action_type = action_type
        self.tax_burned = int(tax_burned)
        self.footer = footer

        self.build_ui()

    def build_ui(self) -> None:
        self.clear_items()

        status_emoji = EMOJI_CHECK if self.success else EMOJI_CROSS
        accent = discord.Colour.green() if self.success else discord.Colour.red()

        amount_label = _loc("pebbles.tx.amount_label", self.lang, "Amount")
        wallet_label = _loc("pebbles.tx.wallet_label", self.lang, "New Wallet")
        bank_label = _loc("pebbles.tx.bank_label", self.lang, "Nest Vault")

        header_content = f"# {status_emoji} {self.title}"

        body_lines = [
            f"{EMOJI_PEBBLE} **{amount_label}:** {self.amount:,} Pebbles",
        ]

        if self.recipient:
            recip_mention = getattr(self.recipient, "mention", str(self.recipient))
            recip_label = _loc("pebbles.tx.recipient_label", self.lang, "Recipient")
            body_lines.append(f"{EMOJI_USER} **{recip_label}:** {recip_mention}")

        if self.tax_burned > 0:
            tax_label = _loc("pebbles.tx.tax_label", self.lang, "Server Tax Burned")
            body_lines.append(f"{EMOJI_WARNING} **{tax_label}:** {self.tax_burned:,} Pebbles")

        body_lines.extend([
            f"{EMOJI_PEBBLE} **{wallet_label}:** {self.new_wallet:,} Pebbles",
            f"{EMOJI_BANK} **{bank_label}:** {self.new_bank:,} Pebbles",
        ])

        container_items = [
            ui.TextDisplay(content=header_content),
            ui.Separator(visible=True),
            ui.TextDisplay(content="\n".join(body_lines)),
        ]

        if self.footer:
            container_items.append(ui.Separator(visible=True))
            container_items.append(ui.TextDisplay(content=f"-# {self.footer}"))

        self.add_item(ui.Container(*container_items, accent_colour=accent))


def make_transaction_view(
    title: str,
    amount: int,
    new_wallet: int,
    new_bank: int,
    lang: str = "en",
    recipient: Optional[Union[discord.User, discord.Member, str]] = None,
    success: bool = True,
    **kwargs: Any,
) -> TransactionView:
    """Helper factory for TransactionView."""
    return TransactionView(
        title=title,
        amount=amount,
        new_wallet=new_wallet,
        new_bank=new_bank,
        lang=lang,
        recipient=recipient,
        success=success,
        **kwargs,
    )


# ===========================================================================
# 3. GambleResultView
# ===========================================================================

class GambleResultView(ui.LayoutView):
    """
    Components V2 outcome card for Casino / Gambling mini-games.
    Color-coded: Green (win), Red (loss), Blue (tie/push).
    Features Play Again and Double Down replay buttons.
    """

    def __init__(
        self,
        user_id: int,
        game: str,
        won: Optional[bool],
        bet: int,
        payout: int,
        new_bal: int,
        details: str,
        lang: str = "en",
        on_play_again: Optional[Callable[[discord.Interaction], Any]] = None,
        on_double_down: Optional[Callable[[discord.Interaction], Any]] = None,
        timeout: float = 60.0,
        **kwargs: Any,
    ):
        super().__init__(timeout=timeout)
        self.user_id = user_id
        self.game = game or kwargs.get("game_name", "Casino Duel")
        self.won = won  # True = win, False = loss, None = tie/push
        self.bet = int(bet)
        self.payout = int(payout)
        self.new_bal = int(kwargs.get("new_balance", new_bal))
        self.details = details
        self.lang = lang
        self.on_play_again = on_play_again
        self.on_double_down = on_double_down
        self.message: Optional[discord.Message] = None

        self.build_ui()

    def build_ui(self) -> None:
        self.clear_items()

        if self.won is True:
            accent = discord.Colour.green()
            emoji = EMOJI_CHECK
            outcome_text = _loc("pebbles.gamble.won_title", self.lang, "Victory!")
            net_change = f"+{self.payout:,}"
        elif self.won is False:
            accent = discord.Colour.red()
            emoji = EMOJI_CROSS
            outcome_text = _loc("pebbles.gamble.lost_title", self.lang, "Bust!")
            net_change = f"-{self.bet:,}"
        else:  # Tie / Push
            accent = discord.Colour.blue()
            emoji = EMOJI_WARNING
            outcome_text = _loc("pebbles.gamble.tie_title", self.lang, "Push!")
            net_change = "±0"

        profit_label = _loc("pebbles.gamble.profit_label", self.lang, "Profit / Loss")
        bal_label = _loc("pebbles.gamble.balance_label", self.lang, "Wallet Balance")

        header = f"# {emoji} {outcome_text} — {self.game}"
        metrics = (
            f"{EMOJI_PEBBLE} **{profit_label}:** {net_change} Pebbles\n"
            f"{EMOJI_PEBBLE} **{bal_label}:** {self.new_bal:,} Pebbles"
        )

        container_items = [
            ui.TextDisplay(content=f"{header}\n{self.details}"),
            ui.Separator(visible=True),
            ui.TextDisplay(content=metrics),
        ]
        self.add_item(ui.Container(*container_items, accent_colour=accent))

        # Replay buttons row
        btn_replay = ui.Button(
            label=_loc("ui.buttons.play_again", self.lang, "Play Again"),
            style=discord.ButtonStyle.primary,
            custom_id="gamble_replay",
        )
        btn_double = ui.Button(
            label=_loc("pebbles.buttons.double_down", self.lang, "Double Bet"),
            style=discord.ButtonStyle.secondary,
            custom_id="gamble_double",
        )

        async def _replay_click(interaction: discord.Interaction) -> None:
            if self.on_play_again:
                await self.on_play_again(interaction)
            else:
                msg = _loc("pebbles.gamble.replay_prompt", self.lang, "Place another bet with `/{game} {bet}`!", game=self.game.lower(), bet=self.bet)
                view = template.info(title=_loc("pebbles.gamble.title", self.lang, "Pebble Casino"), message=msg)
                await interaction.response.send_message(view=view, ephemeral=True)

        async def _double_click(interaction: discord.Interaction) -> None:
            if self.on_double_down:
                await self.on_double_down(interaction)
            else:
                msg = _loc("pebbles.gamble.double_prompt", self.lang, "Double your bet with `/{game} {bet}`!", game=self.game.lower(), bet=self.bet * 2)
                view = template.info(title=_loc("pebbles.gamble.title", self.lang, "Pebble Casino"), message=msg)
                await interaction.response.send_message(view=view, ephemeral=True)

        btn_replay.callback = _replay_click
        btn_double.callback = _double_click

        self.add_item(ui.ActionRow(btn_replay, btn_double))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.user_id and interaction.user.id != self.user_id:
            msg = _loc("ui.status.not_button_owner_general", self.lang, "This game belongs to someone else.")
            view = template.error(title=_loc("ui.status.error_title", self.lang, "Error"), message=msg)
            await interaction.response.send_message(view=view, ephemeral=True)
            return False
        return True

    async def on_timeout(self) -> None:
        try:
            for item in self.children:
                if isinstance(item, ui.ActionRow):
                    for child in item.children:
                        if hasattr(child, "disabled"):
                            setattr(child, "disabled", True)
                elif hasattr(item, "disabled"):
                    setattr(item, "disabled", True)
            if self.message:
                await self.message.edit(view=self)
        except (discord.HTTPException, discord.NotFound):
            pass


def make_gamble_result_view(
    user_id: int,
    game: str,
    won: Optional[bool],
    bet: int,
    payout: int,
    new_bal: int,
    details: str,
    lang: str = "en",
    **kwargs: Any,
) -> GambleResultView:
    """Helper factory for GambleResultView."""
    return GambleResultView(
        user_id=user_id,
        game=game,
        won=won,
        bet=bet,
        payout=payout,
        new_bal=new_bal,
        details=details,
        lang=lang,
        **kwargs,
    )


# ===========================================================================
# 4. CooldownView
# ===========================================================================

class CooldownView(ui.LayoutView):
    """
    Components V2 Gold Container alerting user of an active command cooldown
    with relative Discord timestamp <t:timestamp:R>.
    """

    def __init__(
        self,
        command_name: str,
        retry_after: float,
        lang: str = "en",
        footer: Optional[str] = None,
        **kwargs: Any,
    ):
        super().__init__(timeout=None)
        self.command_name = command_name.lstrip("/")
        self.retry_after = max(0.0, float(retry_after))
        self.lang = lang
        self.footer = footer

        self.build_ui()

    def build_ui(self) -> None:
        self.clear_items()

        now_ts = datetime.datetime.now(datetime.timezone.utc).timestamp()
        unlock_ts = int(now_ts + self.retry_after)

        title = _loc("pebbles.cooldown.title", self.lang, "Slow Down!")
        msg = _loc(
            "pebbles.cooldown.message",
            self.lang,
            "You can run `/{command}` again {time}.",
            command=self.command_name,
            time=f"<t:{unlock_ts}:R>",
            time_left=f"<t:{unlock_ts}:R>",
        )
        footer_text = self.footer or _loc(
            "pebbles.cooldown.footer",
            self.lang,
            "Cooldowns prevent spam and protect the Antarctic economy.",
        )

        container = ui.Container(
            ui.TextDisplay(content=f"# {EMOJI_WARNING} {title}"),
            ui.TextDisplay(content=f"{EMOJI_CLOCK} {msg}"),
            ui.Separator(visible=True),
            ui.TextDisplay(content=f"-# {footer_text}"),
            accent_colour=discord.Colour.gold(),
        )
        self.add_item(container)


def make_cooldown_view(command_name: str, retry_after: float, lang: str = "en", **kwargs: Any) -> CooldownView:
    """Helper factory for CooldownView."""
    return CooldownView(command_name=command_name, retry_after=retry_after, lang=lang, **kwargs)


# ===========================================================================
# 5. ShopView
# ===========================================================================

class ShopView(ui.LayoutView):
    """
    Paginated Components V2 catalog container with item select dropdown,
    Buy 1 button, Buy Custom button, and page navigation.
    """

    def __init__(
        self,
        items: List[Dict[str, Any]],
        user_wallet: int,
        lang: str = "en",
        user: Optional[Union[discord.User, discord.Member]] = None,
        user_id: Optional[int] = None,
        items_per_page: int = 4,
        on_buy: Optional[Callable[[discord.Interaction, str, int], Any]] = None,
        timeout: float = 180.0,
        **kwargs: Any,
    ):
        super().__init__(timeout=timeout)
        self.items = items or []
        self.user_wallet = int(user_wallet)
        self.lang = lang
        self.user = user
        self.user_id = user_id or (getattr(user, "id", None))
        self.items_per_page = max(1, items_per_page)
        self.on_buy_callback = on_buy
        self.current_page = 0
        self.total_pages = max(1, math.ceil(len(self.items) / self.items_per_page))
        self.selected_item_id = self.items[0].get("id") if self.items else None
        self.message: Optional[discord.Message] = None

        self.build_ui()

    def _get_page_items(self) -> List[Dict[str, Any]]:
        start = self.current_page * self.items_per_page
        return self.items[start : start + self.items_per_page]

    def build_ui(self) -> None:
        self.clear_items()

        page_items = self._get_page_items()
        title = _loc("pebbles.shop.title", self.lang, "Pebble Market")
        wallet_str = _loc("pebbles.shop.wallet_label", self.lang, "Your Wallet")

        header_lines = [
            f"# {title}",
            f"{EMOJI_PEBBLE} **{wallet_str}:** {self.user_wallet:,} Pebbles\n",
        ]

        if not page_items:
            empty_msg = _loc("pebbles.shop.empty", self.lang, "No items available in the catalog today.")
            header_lines.append(f"*{empty_msg}*")
        else:
            for item in page_items:
                name = item.get("name", "Unknown Item")
                price = item.get("price", 0)
                desc = item.get("description") or item.get("desc", "")
                header_lines.append(f"{EMOJI_BULLET} **{name}** — {EMOJI_PEBBLE} {price:,} Pebbles\n-# {desc}")

        footer_hint = _loc("pebbles.shop.footer_hint", self.lang, "Select an item below to purchase")
        footer_text = _loc(
            "pebbles.shop.page_footer",
            self.lang,
            "Page {page}/{total} • {hint}",
            page=self.current_page + 1,
            total=self.total_pages,
            hint=footer_hint,
        )

        container = ui.Container(
            ui.TextDisplay(content="\n".join(header_lines)),
            ui.Separator(visible=True),
            ui.TextDisplay(content=f"-# {footer_text}"),
            accent_colour=discord.Colour.blurple(),
        )
        self.add_item(container)

        # Select menu for current page items
        if page_items:
            options = []
            for item in page_items:
                item_id = str(item.get("id"))
                name = str(item.get("name", item_id))
                price = item.get("price", 0)
                is_selected = (item_id == str(self.selected_item_id))
                options.append(
                    discord.SelectOption(
                        label=name[:100],
                        value=item_id,
                        description=f"{price:,} Pebbles"[:100],
                        default=is_selected,
                    )
                )

            select = ui.Select(
                placeholder=_loc("pebbles.shop.select_placeholder", self.lang, "Choose an item to inspect or buy..."),
                options=options,
                custom_id="shop_item_select",
            )

            async def _on_select(interaction: discord.Interaction) -> None:
                self.selected_item_id = select.values[0]
                self.build_ui()
                await interaction.response.edit_message(view=self)

            select.callback = _on_select
            self.add_item(ui.ActionRow(select))

        # Controls Row
        control_buttons: List[ui.Item] = []

        if self.total_pages > 1:
            btn_prev = ui.Button(
                label="<",
                style=discord.ButtonStyle.secondary,
                disabled=(self.current_page <= 0),
                custom_id="shop_page_prev",
            )
            btn_page = ui.Button(
                label=f"{self.current_page + 1} / {self.total_pages}",
                style=discord.ButtonStyle.secondary,
                disabled=True,
                custom_id="shop_page_num",
            )
            btn_next = ui.Button(
                label=">",
                style=discord.ButtonStyle.secondary,
                disabled=(self.current_page >= self.total_pages - 1),
                custom_id="shop_page_next",
            )

            async def _prev_page(interaction: discord.Interaction) -> None:
                if self.current_page > 0:
                    self.current_page -= 1
                    page_items_new = self._get_page_items()
                    if page_items_new:
                        self.selected_item_id = page_items_new[0].get("id")
                    self.build_ui()
                    await interaction.response.edit_message(view=self)

            async def _next_page(interaction: discord.Interaction) -> None:
                if self.current_page < self.total_pages - 1:
                    self.current_page += 1
                    page_items_new = self._get_page_items()
                    if page_items_new:
                        self.selected_item_id = page_items_new[0].get("id")
                    self.build_ui()
                    await interaction.response.edit_message(view=self)

            btn_prev.callback = _prev_page
            btn_next.callback = _next_page
            control_buttons.extend([btn_prev, btn_page, btn_next])

        # Buy buttons
        btn_buy_one = ui.Button(
            label=_loc("pebbles.buttons.buy_one", self.lang, "Buy 1"),
            style=discord.ButtonStyle.success,
            disabled=(not page_items),
            custom_id="shop_buy_1",
        )
        btn_buy_modal = ui.Button(
            label=_loc("pebbles.buttons.buy_custom", self.lang, "Buy Amount..."),
            style=discord.ButtonStyle.secondary,
            disabled=(not page_items),
            custom_id="shop_buy_amount",
        )

        async def _buy_one_click(interaction: discord.Interaction) -> None:
            if not self.selected_item_id:
                view = template.error(
                    title=_loc("pebbles.shop.title", self.lang, "Colony Shop"),
                    message=_loc("pebbles.shop.select_item_first", self.lang, "Please select an item first.")
                )
                return await interaction.response.send_message(view=view, ephemeral=True)
            if self.on_buy_callback:
                await self.on_buy_callback(interaction, str(self.selected_item_id), 1)
            else:
                msg = _loc("pebbles.shop.buy_prompt", self.lang, "Use `/pebbles buy {item} 1` to confirm purchase.", item=self.selected_item_id)
                view = template.info(title=_loc("pebbles.shop.title", self.lang, "Colony Shop"), message=msg)
                await interaction.response.send_message(view=view, ephemeral=True)

        async def _buy_custom_click(interaction: discord.Interaction) -> None:
            if not self.selected_item_id:
                view = template.error(
                    title=_loc("pebbles.shop.title", self.lang, "Colony Shop"),
                    message=_loc("pebbles.shop.select_item_first", self.lang, "Please select an item first.")
                )
                return await interaction.response.send_message(view=view, ephemeral=True)
            msg = _loc("pebbles.shop.buy_custom_prompt", self.lang, "Use `/pebbles buy {item} <amount>` to buy in bulk.", item=self.selected_item_id)
            view = template.info(title=_loc("pebbles.shop.title", self.lang, "Colony Shop"), message=msg)
            await interaction.response.send_message(view=view, ephemeral=True)

        btn_buy_one.callback = _buy_one_click
        btn_buy_modal.callback = _buy_custom_click

        control_buttons.extend([btn_buy_one, btn_buy_modal])
        self.add_item(ui.ActionRow(*control_buttons))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.user_id and interaction.user.id != self.user_id:
            msg = _loc("ui.status.not_button_owner_general", self.lang, "This shop menu belongs to someone else.")
            view = template.error(title=_loc("pebbles.shop.title", self.lang, "Colony Shop"), message=msg)
            await interaction.response.send_message(view=view, ephemeral=True)
            return False
        return True

    async def on_timeout(self) -> None:
        try:
            for item in self.children:
                if isinstance(item, ui.ActionRow):
                    for child in item.children:
                        if hasattr(child, "disabled"):
                            setattr(child, "disabled", True)
                elif hasattr(item, "disabled"):
                    setattr(item, "disabled", True)
            if self.message:
                await self.message.edit(view=self)
        except (discord.HTTPException, discord.NotFound):
            pass


# ===========================================================================
# 6. InventoryView
# ===========================================================================

class InventoryView(ui.LayoutView):
    """
    Components V2 paginated backpack container showing item counts,
    estimated values, and durability progress bars.
    """

    def __init__(
        self,
        user: Union[discord.User, discord.Member, Any],
        items: List[Dict[str, Any]],
        lang: str = "en",
        items_per_page: int = 5,
        timeout: float = 180.0,
        on_use: Optional[Callable[[discord.Interaction, str], Any]] = None,
        **kwargs: Any,
    ):
        super().__init__(timeout=timeout)
        self.user = user
        self.user_id = getattr(user, "id", 0)
        self.items = items or []
        self.lang = lang
        self.items_per_page = max(1, items_per_page)
        self.on_use_callback = on_use
        self.current_page = 0
        self.total_pages = max(1, math.ceil(len(self.items) / self.items_per_page))
        self.message: Optional[discord.Message] = None

        self.build_ui()

    def _get_page_items(self) -> List[Dict[str, Any]]:
        start = self.current_page * self.items_per_page
        return self.items[start : start + self.items_per_page]

    def build_ui(self) -> None:
        self.clear_items()

        user_name = getattr(self.user, "display_name", str(self.user))
        avatar_url = getattr(getattr(self.user, "display_avatar", None), "url", None)
        page_items = self._get_page_items()

        total_count = sum(int(it.get("quantity", 1)) for it in self.items)
        total_value = sum(int(it.get("value", 0)) * int(it.get("quantity", 1)) for it in self.items)

        stats_line = _loc(
            "pebbles.inventory.stats_line",
            self.lang,
            "{clipboard} **Items Owned:** {count:,} • {networth} **Market Asset Value:** {value:,} {pebble}\n",
            clipboard=EMOJI_CLIPBOARD,
            count=total_count,
            networth=EMOJI_NETWORTH,
            value=total_value,
            pebble=EMOJI_PEBBLE,
        )
        sell_value_label = _loc("pebbles.inventory.sell_value_label", self.lang, "Sell Value")
        title = _loc("pebbles.inventory.title", self.lang, "{user}'s Backpack", user=user_name)
        header_text = [
            f"# {EMOJI_PEBBLE} {title}",
            stats_line,
        ]

        if not page_items:
            empty_msg = _loc("pebbles.inventory.empty", self.lang, "Your backpack is empty! Visit the shoreline or `/pebbles shop` to find items.")
            header_text.append(f"*{empty_msg}*")
        else:
            for it in page_items:
                name = it.get("name", "Unknown Item")
                qty = it.get("quantity", 1)
                val = it.get("value", 0)
                desc = it.get("description") or it.get("desc", "")

                line = f"{EMOJI_BULLET} **{name}** x{qty:,} — {sell_value_label}: {val:,} Pebbles\n-# {desc}"

                # Render durability bar if durability is present
                dur = it.get("durability")
                max_dur = it.get("max_durability", 100)
                if dur is not None and max_dur > 0:
                    dur_bar = render_progress_bar(dur, max_dur, size=6)
                    dur_label = _loc("pebbles.inventory.durability", self.lang, "Durability")
                    line += f"\n-# {dur_label}: {dur}/{max_dur} {dur_bar}"

                header_text.append(line)

        content_str = "\n".join(header_text)
        if avatar_url:
            sec = ui.Section(
                ui.TextDisplay(content=content_str),
                accessory=ui.Thumbnail(media=avatar_url),
            )
        else:
            sec = ui.TextDisplay(content=content_str)

        footer_text = _loc(
            "pebbles.inventory.page_footer",
            self.lang,
            "Page {page}/{total} • User ID: {user_id}",
            page=self.current_page + 1,
            total=self.total_pages,
            user_id=self.user_id,
        )
        container = ui.Container(
            sec,
            ui.Separator(visible=True),
            ui.TextDisplay(content=f"-# {footer_text}"),
            accent_colour=discord.Colour.teal(),
        )
        self.add_item(container)

        # Pagination row
        if self.total_pages > 1:
            btn_prev = ui.Button(
                label="<",
                style=discord.ButtonStyle.secondary,
                disabled=(self.current_page <= 0),
                custom_id="inv_page_prev",
            )
            btn_page = ui.Button(
                label=f"{self.current_page + 1} / {self.total_pages}",
                style=discord.ButtonStyle.secondary,
                disabled=True,
                custom_id="inv_page_num",
            )
            btn_next = ui.Button(
                label=">",
                style=discord.ButtonStyle.secondary,
                disabled=(self.current_page >= self.total_pages - 1),
                custom_id="inv_page_next",
            )

            async def _prev(interaction: discord.Interaction) -> None:
                if self.current_page > 0:
                    self.current_page -= 1
                    self.build_ui()
                    await interaction.response.edit_message(view=self)

            async def _next(interaction: discord.Interaction) -> None:
                if self.current_page < self.total_pages - 1:
                    self.current_page += 1
                    self.build_ui()
                    await interaction.response.edit_message(view=self)

            btn_prev.callback = _prev
            btn_next.callback = _next
            self.add_item(ui.ActionRow(btn_prev, btn_page, btn_next))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.user_id and interaction.user.id != self.user_id:
            msg = _loc("ui.status.not_button_owner_general", self.lang, "This backpack belongs to someone else.")
            view = template.error(title=_loc("ui.status.error_title", self.lang, "Error"), message=msg)
            await interaction.response.send_message(view=view, ephemeral=True)
            return False
        return True

    async def on_timeout(self) -> None:
        try:
            for item in self.children:
                if isinstance(item, ui.ActionRow):
                    for child in item.children:
                        if hasattr(child, "disabled"):
                            setattr(child, "disabled", True)
                elif hasattr(item, "disabled"):
                    setattr(item, "disabled", True)
            if self.message:
                await self.message.edit(view=self)
        except (discord.HTTPException, discord.NotFound):
            pass


# ===========================================================================
# 7. ProposalView
# ===========================================================================

class ProposalView(ui.LayoutView):
    """
    Components V2 Courtship Proposal card.
    Themed around penguins presenting a smooth pebble to propose partnership.
    Guarded so ONLY the target user can accept or decline.
    """

    def __init__(
        self,
        proposer: Union[discord.User, discord.Member, Any],
        target: Union[discord.User, discord.Member, Any],
        ring_name: str = "Courtship Pebble",
        lang: str = "en",
        on_accept: Optional[Callable[[discord.Interaction], Any]] = None,
        on_decline: Optional[Callable[[discord.Interaction], Any]] = None,
        timeout: float = 120.0,
        **kwargs: Any,
    ):
        super().__init__(timeout=timeout)
        self.proposer = proposer
        self.target = target
        self.proposer_id = getattr(proposer, "id", 0)
        self.target_id = getattr(target, "id", 0)
        self.ring_name = ring_name or kwargs.get("ring_item", "Courtship Pebble")
        self.lang = lang
        self.on_accept_callback = on_accept
        self.on_decline_callback = on_decline
        self.message: Optional[discord.Message] = None
        self.created_at = datetime.datetime.now(datetime.timezone.utc)
        self.expires_at = int(self.created_at.timestamp() + timeout)

        self.build_ui()

    def build_ui(self) -> None:
        self.clear_items()

        proposer_mention = getattr(self.proposer, "mention", str(self.proposer))
        target_mention = getattr(self.target, "mention", str(self.target))
        avatar_url = getattr(getattr(self.target, "display_avatar", None), "url", None)

        title = _loc("pebbles.proposal.title", self.lang, "Pebble Courtship Proposal!")
        story = _loc(
            "pebbles.proposal.story",
            self.lang,
            "{proposer} has waddled through the Antarctic snow to present a pristine **{ring}** to {target}!\n\n"
            "> *\"In penguin courtship, presenting a pebble is the highest declaration of love, companionship, and shared nests.\"*\n\n"
            "{target}, will you accept this pebble and share a nest?",
            proposer=proposer_mention,
            ring=self.ring_name,
            target=target_mention,
        )

        content_str = f"# {EMOJI_RING} {title}\n\n{story}"
        if avatar_url:
            sec = ui.Section(
                ui.TextDisplay(content=content_str),
                accessory=ui.Thumbnail(media=avatar_url),
            )
        else:
            sec = ui.TextDisplay(content=content_str)

        footer_text = _loc(
            "pebbles.proposal.footer",
            self.lang,
            "Proposal expires {time} • Only {target} can respond.",
            time=f"<t:{self.expires_at}:R>",
            target=getattr(self.target, "display_name", str(self.target)),
        )

        container = ui.Container(
            sec,
            ui.Separator(visible=True),
            ui.TextDisplay(content=f"-# {EMOJI_CLOCK} {footer_text}"),
            accent_colour=discord.Colour.fuchsia(),
        )
        self.add_item(container)

        # ActionRow with Accept and Decline buttons
        btn_accept = ui.Button(
            label=_loc("pebbles.proposal.btn_accept", self.lang, "Accept Pebble"),
            style=discord.ButtonStyle.success,
            custom_id="proposal_accept",
        )
        btn_decline = ui.Button(
            label=_loc("pebbles.proposal.btn_decline", self.lang, "Waddle Away"),
            style=discord.ButtonStyle.danger,
            custom_id="proposal_decline",
        )

        async def _accept_click(interaction: discord.Interaction) -> None:
            if self.on_accept_callback:
                await self.on_accept_callback(interaction)
            else:
                accepted_msg = _loc(
                    "pebbles.proposal.accepted",
                    self.lang,
                    "{target} accepted {proposer}'s pebble! May your nest be forever warm and filled with shiny stones!",
                    target=target_mention,
                    proposer=proposer_mention,
                )
                self.clear_items()
                self.add_item(
                    ui.Container(
                        ui.TextDisplay(content=f"# {EMOJI_RING} {title}\n\n{accepted_msg}"),
                        accent_colour=discord.Colour.green(),
                    )
                )
                await interaction.response.edit_message(view=self)

        async def _decline_click(interaction: discord.Interaction) -> None:
            if self.on_decline_callback:
                await self.on_decline_callback(interaction)
            else:
                declined_msg = _loc(
                    "pebbles.proposal.declined",
                    self.lang,
                    "{target} politely returned the pebble to {proposer}. Perhaps another day on the icy shores.",
                    target=target_mention,
                    proposer=proposer_mention,
                )
                self.clear_items()
                self.add_item(
                    ui.Container(
                        ui.TextDisplay(content=f"# {EMOJI_CROSS} {title}\n\n{declined_msg}"),
                        accent_colour=discord.Colour.red(),
                    )
                )
                await interaction.response.edit_message(view=self)

        btn_accept.callback = _accept_click
        btn_decline.callback = _decline_click

        self.add_item(ui.ActionRow(btn_accept, btn_decline))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # STRICT RULE: ONLY the target can accept or decline!
        if interaction.user.id == self.proposer_id:
            msg = _loc("pebbles.proposal.cant_self_respond", self.lang, "You cannot respond to your own proposal! Please wait for your partner to decide.")
            view = template.warning(title=_loc("pebbles.proposal.title", self.lang, "Courtship Proposal"), message=msg)
            await interaction.response.send_message(view=view, ephemeral=True)
            return False

        if self.target_id and interaction.user.id != self.target_id:
            msg = _loc("pebbles.proposal.not_target", self.lang, "This proposal was not presented to you.")
            view = template.error(title=_loc("pebbles.proposal.title", self.lang, "Courtship Proposal"), message=msg)
            await interaction.response.send_message(view=view, ephemeral=True)
            return False

        return True

    async def on_timeout(self) -> None:
        try:
            target_mention = getattr(self.target, "mention", str(self.target))
            self.clear_items()
            expired_text = _loc(
                "pebbles.proposal.expired",
                self.lang,
                "The Antarctic wind blew the pebble into the sea. {target} did not respond in time.",
                target=target_mention,
            )
            timeout_title = _loc("pebbles.proposal.timeout_title", self.lang, "Proposal Timed Out")
            self.add_item(
                ui.Container(
                    ui.TextDisplay(content=f"# {EMOJI_TIMEOUT} {timeout_title}\n\n{expired_text}"),
                    accent_colour=discord.Colour.dark_grey(),
                )
            )
            if self.message:
                await self.message.edit(view=self)
        except (discord.HTTPException, discord.NotFound):
            pass


# ===========================================================================
# 8. LeaderboardView
# ===========================================================================

class LeaderboardView(ui.LayoutView):
    """
    Components V2 Wealth Leaderboard card with rank badges (#01, #02, #03)
    and interactive pagination.
    """

    def __init__(
        self,
        entries: List[Dict[str, Any]],
        category: str = "net_worth",
        scope: str = "server",
        page: int = 1,
        total_pages: Optional[int] = None,
        user_rank: Optional[int] = None,
        lang: str = "en",
        guild_name: Optional[str] = None,
        items_per_page: int = 10,
        author_id: Optional[int] = None,
        timeout: float = 180.0,
        on_page_change: Optional[Callable[[discord.Interaction, int], Any]] = None,
        **kwargs: Any,
    ):
        super().__init__(timeout=timeout)
        self.entries = entries or []
        self.category = category  # "wallet", "bank", "net_worth"
        self.scope = scope        # "server", "global"
        self.current_page = max(0, page - 1)
        self.items_per_page = max(1, items_per_page)
        self.total_pages = total_pages or max(1, math.ceil(len(self.entries) / self.items_per_page))
        self.user_rank = user_rank
        self.lang = lang
        self.guild_name = guild_name
        self.author_id = author_id
        self.on_page_change = on_page_change
        self.message: Optional[discord.Message] = None

        self.build_ui()

    def _get_page_entries(self) -> List[Dict[str, Any]]:
        start = self.current_page * self.items_per_page
        return self.entries[start : start + self.items_per_page]

    def build_ui(self) -> None:
        self.clear_items()

        cat_title = self.category.replace("_", " ").title()
        scope_title = f"{self.guild_name}" if (self.scope == "server" and self.guild_name) else self.scope.title()

        title = _loc("pebbles.leaderboard.title", self.lang, "Richest Penguins ({category} • {scope})", category=cat_title, scope=scope_title)
        lines = [
            f"# {EMOJI_NETWORTH} {title}",
            ui.Separator(visible=True),
        ]

        page_entries = self._get_page_entries()
        if not page_entries:
            empty_msg = _loc("pebbles.leaderboard.empty", self.lang, "No penguins have collected pebbles yet in this ranking!")
            lines.append(f"*{empty_msg}*")
        else:
            for idx, entry in enumerate(page_entries, start=self.current_page * self.items_per_page + 1):
                name = entry.get("name") or entry.get("username", f"Penguin {idx}")
                bal = entry.get("balance", entry.get("net_worth", entry.get("wallet", 0)))

                if idx == 1:
                    badge = "`#01`"
                elif idx == 2:
                    badge = "`#02`"
                elif idx == 3:
                    badge = "`#03`"
                else:
                    badge = f"`#{idx:02d}`"

                lines.append(f"{badge} **{name}** — {EMOJI_PEBBLE} {bal:,} Pebbles")

        if self.user_rank is not None:
            user_rank_str = _loc("pebbles.leaderboard.your_rank", self.lang, "Your Rank: #{rank}", rank=self.user_rank)
            lines.append(f"\n-# {EMOJI_USER} {user_rank_str}")

        footer_hint = _loc("pebbles.leaderboard.footer", self.lang, "Updated dynamically")
        footer_text = _loc(
            "pebbles.leaderboard.page_footer",
            self.lang,
            "Page {page}/{total} • {hint}",
            page=self.current_page + 1,
            total=self.total_pages,
            hint=footer_hint,
        )

        container_children: List[ui.Item] = []
        for line in lines:
            if isinstance(line, str):
                container_children.append(ui.TextDisplay(content=line))
            elif isinstance(line, ui.Item):
                container_children.append(line)

        container_children.extend([
            ui.Separator(visible=True),
            ui.TextDisplay(content=f"-# {footer_text}"),
        ])

        container = ui.Container(*container_children, accent_colour=discord.Colour.gold())
        self.add_item(container)

        # Pagination controls row
        if self.total_pages > 1:
            btn_prev = ui.Button(
                label="<",
                style=discord.ButtonStyle.secondary,
                disabled=(self.current_page <= 0),
                custom_id="lb_page_prev",
            )
            btn_page = ui.Button(
                label=f"{self.current_page + 1} / {self.total_pages}",
                style=discord.ButtonStyle.secondary,
                disabled=True,
                custom_id="lb_page_num",
            )
            btn_next = ui.Button(
                label=">",
                style=discord.ButtonStyle.secondary,
                disabled=(self.current_page >= self.total_pages - 1),
                custom_id="lb_page_next",
            )

            async def _prev_click(interaction: discord.Interaction) -> None:
                if self.current_page > 0:
                    self.current_page -= 1
                    if self.on_page_change:
                        await self.on_page_change(interaction, self.current_page + 1)
                    else:
                        self.build_ui()
                        await interaction.response.edit_message(view=self)

            async def _next_click(interaction: discord.Interaction) -> None:
                if self.current_page < self.total_pages - 1:
                    self.current_page += 1
                    if self.on_page_change:
                        await self.on_page_change(interaction, self.current_page + 1)
                    else:
                        self.build_ui()
                        await interaction.response.edit_message(view=self)

            btn_prev.callback = _prev_click
            btn_next.callback = _next_click

            self.add_item(ui.ActionRow(btn_prev, btn_page, btn_next))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.author_id and interaction.user.id != self.author_id:
            msg = _loc("ui.status.not_button_owner_general", self.lang, "This leaderboard view belongs to someone else.")
            view = template.error(title=_loc("ui.status.error_title", self.lang, "Error"), message=msg)
            await interaction.response.send_message(view=view, ephemeral=True)
            return False
        return True

    async def on_timeout(self) -> None:
        try:
            for item in self.children:
                if isinstance(item, ui.ActionRow):
                    for child in item.children:
                        if hasattr(child, "disabled"):
                            setattr(child, "disabled", True)
                elif hasattr(item, "disabled"):
                    setattr(item, "disabled", True)
            if self.message:
                await self.message.edit(view=self)
        except (discord.HTTPException, discord.NotFound):
            pass


# ===========================================================================
# 9. PebblesDashboardView (Server Settings Integration)
# ===========================================================================

class PebblesDashboardView(ui.LayoutView):
    """
    Sub-Dashboard LayoutView for /dashboard integration, allowing server admins
    to configure economy toggles, robbing, and channels.
    """

    def __init__(
        self,
        bot: Any,
        server_settings: Any,
        guild: discord.Guild,
        user: Union[discord.User, discord.Member],
        lang: Optional[str] = None,
    ):
        super().__init__(timeout=None)
        self.bot = bot
        self.server_settings = server_settings
        self.guild = guild
        self.user = user
        self._lang = lang

    async def _resolve_lang(self, interaction: Optional[discord.Interaction] = None) -> str:
        if interaction is not None:
            lang = await resolve_locale(interaction)
            self._lang = lang
            return lang
        if self._lang:
            return self._lang
        member = self.guild.get_member(self.user.id) if self.guild else None
        lang = await resolve_locale(member or self.user or self.guild)
        self._lang = lang
        return lang

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user.id:
            lang = await self._resolve_lang(interaction)
            view = template.error(
                title=_loc("ui.status.error_title", lang, "Error"),
                message=_loc("ui.status.not_button_owner_general", lang, "This interaction component was invoked by another user.")
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return False
        perms = getattr(interaction.user, "guild_permissions", None)
        if perms and not perms.manage_guild:
            lang = await self._resolve_lang(interaction)
            view = template.error(
                title=_loc("pebbles.admin.title", lang, "Economy Administration"),
                message=_loc("pebbles.errors.missing_manage_server", lang, "You do not possess the required permissions to execute this command.")
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return False
        return True

    async def build(self, lang: Optional[str] = None) -> None:
        self.clear_items()
        settings = await self.server_settings.get_settings(self.guild.id)
        config = settings.get("pebbles_economy", {})
        enabled = config.get("enabled", True)
        robbing = config.get("robbing_enabled", False)
        lang = lang or await self._resolve_lang()
        self._lang = lang

        status_str = _loc("server_stats.status.enabled" if enabled else "server_stats.status.disabled", lang, "Enabled" if enabled else "Disabled")
        robbing_str = _loc("server_stats.status.enabled" if robbing else "server_stats.status.disabled", lang, "Enabled" if robbing else "Disabled")

        title = _loc("pebbles.dashboard.title", lang, "Pebble Economy Settings")
        status_label = _loc("pebbles.dashboard.status_label", lang, "Economy System")
        robbing_label = _loc("pebbles.dashboard.robbing_label", lang, "Player Robbery")

        container = ui.Container(
            ui.TextDisplay(content=f"# {EMOJI_PEBBLE} {title}"),
            ui.Separator(visible=True),
            ui.TextDisplay(content=f"**{status_label}:** {status_str}\n**{robbing_label}:** {robbing_str}"),
            accent_colour=discord.Colour.green() if enabled else discord.Colour.red(),
        )
        self.add_item(container)

        # Buttons
        toggle_btn = ui.Button(
            label=_loc(
                "pebbles.dashboard.btn_toggle_disable" if enabled else "pebbles.dashboard.btn_toggle_enable",
                lang,
                "Disable Economy" if enabled else "Enable Economy",
            ),
            style=discord.ButtonStyle.danger if enabled else discord.ButtonStyle.success,
        )

        async def _on_toggle(interaction: discord.Interaction) -> None:
            config["enabled"] = not enabled
            settings["pebbles_economy"] = config
            await self.server_settings.update_settings(self.guild.id, settings)
            await self.build(lang=await self._resolve_lang(interaction))
            await interaction.response.edit_message(view=self)

        toggle_btn.callback = _on_toggle

        toggle_rob_btn = ui.Button(
            label=_loc("pebbles.buttons.toggle_robbing", lang, "Toggle Robbery"),
            style=discord.ButtonStyle.secondary,
        )

        async def _on_toggle_rob(interaction: discord.Interaction) -> None:
            config["robbing_enabled"] = not robbing
            settings["pebbles_economy"] = config
            await self.server_settings.update_settings(self.guild.id, settings)
            await self.build(lang=await self._resolve_lang(interaction))
            await interaction.response.edit_message(view=self)

        toggle_rob_btn.callback = _on_toggle_rob

        self.add_item(ui.ActionRow(toggle_btn, toggle_rob_btn))


# ===========================================================================
# 10. Helper Pagination Generator
# ===========================================================================

def make_leaderboard_pages(leaderboard_entries: List[Dict[str, Any]], user_rank: Optional[int] = None, lang: str = "en") -> List[str]:
    """
    Splits sorted user entries into 10-item markdown strings suitable for PaginatedLayoutView.
    """
    PAGE_SIZE = 10
    pages: List[str] = []
    total = len(leaderboard_entries)

    for i in range(0, total, PAGE_SIZE):
        chunk = leaderboard_entries[i : i + PAGE_SIZE]
        lines = []
        for rank_idx, entry in enumerate(chunk, start=i + 1):
            if rank_idx == 1:
                badge = f"{EMOJI_NETWORTH} `#01`"
            elif rank_idx == 2:
                badge = "`#02`"
            elif rank_idx == 3:
                badge = "`#03`"
            else:
                badge = f"`#{rank_idx:02d}`"

            name = entry.get("name", "Penguin")
            bal = entry.get("balance", entry.get("net_worth", 0))
            lines.append(f"{badge} **{name}** — {EMOJI_PEBBLE} {bal:,} Pebbles")

        if user_rank is not None:
            lines.append(f"\n-# {EMOJI_USER} {_loc('pebbles.leaderboard.your_rank', lang, 'Your Rank: #{rank}', rank=user_rank)}")

        pages.append("\n".join(lines))

    return pages or [_loc("pebbles.leaderboard.empty", lang, "No penguins have collected pebbles yet!")]


def _register_pebbles_ui_settings():
    try:
        from core.settings_registry import register_setting
    except ImportError:
        return

    register_setting(
        key="pebbles_economy.enabled",
        description="Enable or disable the Pebbles economy dashboard toggle for this server.",
        value_type="bool",
        default=True,
        storage_path=("pebbles_economy", "enabled"),
        category="pebbles",
        source="pebbles_ui",
    )
    register_setting(
        key="pebbles_economy.robbing_enabled",
        description="Allow or disallow player robbery (/pebbles rob) in this server.",
        value_type="bool",
        default=False,
        storage_path=("pebbles_economy", "robbing_enabled"),
        category="pebbles",
        source="pebbles_ui",
    )


_register_pebbles_ui_settings()
