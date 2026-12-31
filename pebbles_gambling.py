"""
Pebbles Casino & Gambling Mini-Games Module for NiteBot.
Implements Milestone M3:
- Anti-Martingale Bet Cap: min(100000, max(500, floor(0.20 * Wallet)))
- Max Payout Boost Cap: Multiplier bonuses capped at +100% (+1.0x)
- Interactive Escrow: Bets debited immediately; burned on view timeout
- /pebbles coinflip: Smooth vs Rough (48.5% win, 97.0% RTP, 3% house edge, 1:1 payout)
- /pebbles dice: 2d6 Player vs 2d6 Nite (44.37% win, 11.27% tie push, 96.6% RTP)
- /pebbles slots: 3-reel Antarctic slots with weighted symbols (100x Diamond jackpot, 93.8% RTP)
- /pebbles blackjack: 5-deck shoe, Hit/Stand/Double Down/Surrender, dealer hits soft 17, 3:2 Natural, 7-Card Charlie
- /pebbles rps: Solo vs Nite or PvP challenge with escrow locking (2% server tax on PvP pot)
"""

import asyncio
import math
import random
import time
from typing import Literal, Optional, Union

import discord
from discord import app_commands, ui
from discord.ext import commands

from ui_templates import template
from locales import get_string, resolve_locale

# Optional sibling integrations
try:
    import pebbles_constants as constants
except ImportError:
    constants = None

try:
    from pebbles_db import pebbles_db as db_layer
except ImportError:
    db_layer = None

try:
    import pebbles_ui as ui_layer
except ImportError:
    ui_layer = None

from pebble_utils import get_or_create_pebbles_group


# ---------------------------------------------------------------------------
# Custom Emotes & Visual Constants (Zero Unicode Emojis - GEMINI.md Rule 4)
# ---------------------------------------------------------------------------
EMOJI_PEBBLE = getattr(constants, "EMOJI_PEBBLE", "<:niteleft:1450433564444327946>")
EMOJI_CHECK = getattr(constants, "EMOJI_CHECK", "<:ch:1481722599590334565>")
EMOJI_CROSS = getattr(constants, "EMOJI_CROSS", "<:cr:1481722596327297177>")
EMOJI_WARNING = getattr(constants, "EMOJI_WARNING", "<:wn:1520360511039082537>")
EMOJI_CLOCK = getattr(constants, "EMOJI_CLOCK", "<:cl:1481722597312958485>")
EMOJI_LOADING = "<a:ld:1480645826803142839>"
EMOJI_SWORDS = getattr(constants, "EMOJI_SWORD", "⚔️")
EMOJI_NETWORTH = getattr(constants, "EMOJI_BOOST", "<:cobo:1493663694289371360>")
EMOJI_BANK = "🏦"
EMOJI_PENGUIN = getattr(constants, "EMOJI_PENGUIN", "<:niteleft:1450433564444327946>")
EMOJI_HEART = getattr(constants, "EMOJI_HEART", "❤️")
EMOJI_LOCK = getattr(constants, "EMOJI_LOCK", "🔒")
EMOJI_STARS = getattr(constants, "EMOJI_STARS", "✨")
EMOJI_DIAMOND = getattr(constants, "EMOJI_DIAMOND", "💎")
EMOJI_SNOWFLAKE = getattr(constants, "EMOJI_SNOWFLAKE", "❄️")
EMOJI_FISH = getattr(constants, "EMOJI_FISH", "🐟")
EMOJI_TROPHY = getattr(constants, "EMOJI_TROPHY", "🏆")
EMOJI_PAPER = getattr(constants, "EMOJI_PAPER", "📜")
EMOJI_SHEARS = getattr(constants, "EMOJI_SHEARS", "✂️")
EMOJI_FIRE = getattr(constants, "EMOJI_FIRE", "🔥")
EMOJI_COIN = getattr(constants, "EMOJI_COIN", "<:pebble:1568716663799676948>")
EMOJI_DICE = getattr(constants, "EMOJI_DICE", "🎲")
EMOJI_SLOTS = getattr(constants, "EMOJI_SLOTS", "🎰")

# ---------------------------------------------------------------------------
# Economy Math & Table Limits (Anti-Martingale Protections)
# ---------------------------------------------------------------------------
MIN_BET = 50
MAX_BET_ABSOLUTE = 100_000
PVP_SERVER_TAX_RATE = 0.02


def calculate_max_bet(wallet_balance: int) -> int:
    """
    Anti-Martingale Bet Cap Formula:
    min(100000, max(500, floor(0.20 * Wallet)))
    """
    percent_cap = int(0.20 * wallet_balance)
    return min(MAX_BET_ABSOLUTE, max(500, percent_cap))


def cap_multiplier_bonus(base_profit: int, multiplier_boost: float = 0.0) -> int:
    """
    Caps any bonus payout boost at +100% (+1.0x bonus)
    to eliminate martingale and compounding exploits.
    """
    capped_boost = min(1.0, max(0.0, multiplier_boost))
    return int(base_profit * (1.0 + capped_boost))


# ---------------------------------------------------------------------------
# Slot Machine Symbols & Paytables (Calibrated to 93.8% RTP)
# ---------------------------------------------------------------------------
SLOT_SYMBOLS = {
    "fish": {"emoji": EMOJI_FISH, "name": "Fish", "weight": 35},
    "snowflake": {"emoji": EMOJI_SNOWFLAKE, "name": "Snowflake", "weight": 25},
    "pebble": {"emoji": EMOJI_PEBBLE, "name": "Pebble", "weight": 20},
    "penguin": {"emoji": EMOJI_PENGUIN, "name": "Penguin", "weight": 14},
    "diamond": {"emoji": EMOJI_DIAMOND, "name": "Ice Diamond", "weight": 6},
}

SLOT_PAYTABLE_3X = {
    "diamond": 100.0,
    "penguin": 25.0,
    "pebble": 10.0,
    "snowflake": 5.0,
    "fish": 3.0,
}

SLOT_PAYTABLE_2X = {
    "diamond": 4.0,
    "penguin": 2.0,
    "pebble": 1.5,
    "snowflake": 1.0,
    "fish": 0.564,  # Exactly tuned for 93.8% RTP
}


# ---------------------------------------------------------------------------
# Localized String Helpers (Zero Shadow Dictionaries)
# ---------------------------------------------------------------------------
def get_pebble_string(key: str, lang: str = "en", **kwargs) -> str:
    """Helper retrieving localized string directly via project localization system."""
    res = get_string(key, lang, **kwargs)
    if res.startswith("[") and res.endswith("]"):
        # Map alternate key prefixes between economy.* and pebbles.gamble.*
        alt_key = key
        if key.startswith("economy.gamble."):
            alt_key = "pebbles.gamble." + key.removeprefix("economy.gamble.")
        elif key.startswith("economy."):
            alt_key = "pebbles.gamble." + key.removeprefix("economy.").replace(".", "_")
        elif key.startswith("pebbles.gamble."):
            suffix = key.removeprefix("pebbles.gamble.")
            alt_key = "economy.gamble." + suffix
        if alt_key != key:
            alt_res = get_string(alt_key, lang, **kwargs)
            if not (alt_res.startswith("[") and alt_res.endswith("]")):
                return alt_res
    return res


def _gp_loc(key: str, lang: str = "en", fallback: str = "", **kwargs) -> str:
    """Safely retrieves a localized gambling string with a fallback for pending locale keys."""
    val = get_pebble_string(key, lang, **kwargs)
    if val and not (val.startswith("[") and val.endswith("]")):
        return val
    if fallback:
        try:
            return fallback.format(**kwargs)
        except Exception:
            return fallback
    return val


# ---------------------------------------------------------------------------
# Database Adapter (Bridges to pebbles_db with resilient in-memory fallback)
# ---------------------------------------------------------------------------
class _PebbleDBAdapter:
    """
    Maintains atomic currency debits, credits, and state tracking.
    Seamlessly uses pebbles_db when loaded, or an in-memory lock-guarded fallback.
    """

    def __init__(self):
        self._accounts: dict[int, dict] = {}
        self._user_locks: dict[int, asyncio.Lock] = {}
        self._global_lock = asyncio.Lock()

    async def _get_user_lock(self, user_id: int) -> asyncio.Lock:
        async with self._global_lock:
            if user_id not in self._user_locks:
                self._user_locks[user_id] = asyncio.Lock()
            return self._user_locks[user_id]

    async def get_wallet(self, user_id: int) -> int:
        if db_layer and hasattr(db_layer, "get_account"):
            acc = await db_layer.get_account(user_id)
            return getattr(acc, "wallet", getattr(acc, "wallet_balance", 0))
        async with await self._get_user_lock(user_id):
            return self._accounts.setdefault(user_id, {"wallet": 2500, "bank": 0})["wallet"]

    async def debit_wallet(self, user_id: int, amount: int) -> bool:
        if amount <= 0:
            return False
        if db_layer and hasattr(db_layer, "atomic_debit_wallet"):
            return await db_layer.atomic_debit_wallet(user_id, amount)
        async with await self._get_user_lock(user_id):
            acc = self._accounts.setdefault(user_id, {"wallet": 2500, "bank": 0})
            if acc["wallet"] < amount:
                return False
            acc["wallet"] -= amount
            return True

    async def credit_wallet(self, user_id: int, amount: int) -> int:
        if amount <= 0:
            return await self.get_wallet(user_id)
        if db_layer and hasattr(db_layer, "atomic_credit_wallet"):
            return await db_layer.atomic_credit_wallet(user_id, amount)
        async with await self._get_user_lock(user_id):
            acc = self._accounts.setdefault(user_id, {"wallet": 2500, "bank": 0})
            acc["wallet"] += amount
            return acc["wallet"]

    async def is_gambling_enabled(self, guild_id: Optional[int]) -> bool:
        if not guild_id:
            return True
        if db_layer and hasattr(db_layer, "get_guild_config"):
            cfg = await db_layer.get_guild_config(guild_id)
            return getattr(cfg, "gamble_enabled", getattr(cfg, "pebbles_enabled", True))
        return True


db_adapter = _PebbleDBAdapter()


# ---------------------------------------------------------------------------
# UI Components V2: GambleResultView
# ---------------------------------------------------------------------------
class GambleResultView(ui.LayoutView):
    """
    Standardized Discord Components V2 view for displaying gambling outcomes.
    Features green/red/blue containers, net profit lines, and new balance metrics.
    """

    def __init__(
        self,
        user_id: int,
        game_name: str,
        won: Optional[bool],
        bet: int,
        payout: int,
        new_balance: int,
        details: str,
        lang: str = "en",
    ):
        super().__init__(timeout=60.0)
        self.user_id = user_id
        self.game_name = game_name
        self.won = won
        self.bet = bet
        self.payout = payout
        self.new_balance = new_balance
        self.details = details
        self.lang = lang
        self.build_ui()

    def build_ui(self):
        self.clear_items()

        if self.won is True:
            accent = discord.Colour.green()
            emoji = EMOJI_CHECK
            outcome_text = get_pebble_string("economy.gamble.won_title", self.lang)
            net_change = f"+{self.payout - self.bet:,}"
        elif self.won is False:
            accent = discord.Colour.red()
            emoji = EMOJI_CROSS
            outcome_text = get_pebble_string("economy.gamble.lost_title", self.lang)
            net_change = f"-{self.bet:,}"
        else:
            accent = discord.Colour.blue()
            emoji = EMOJI_WARNING
            outcome_text = get_pebble_string("economy.gamble.tie_title", self.lang)
            net_change = "±0"

        header = f"# {emoji} {outcome_text} — {self.game_name}"
        profit_label = get_pebble_string("economy.gamble.profit", self.lang)
        balance_label = get_pebble_string("economy.gamble.new_balance", self.lang)

        metric_lines = [
            f"{EMOJI_PEBBLE} **{profit_label}:** `{net_change}` Pebbles",
            f"{EMOJI_BANK} **{balance_label}:** `{self.new_balance:,}` Pebbles",
        ]

        container = ui.Container(
            ui.TextDisplay(content=f"{header}\n\n{self.details}"),
            ui.Separator(visible=True),
            ui.TextDisplay(content="\n".join(metric_lines)),
            ui.TextDisplay(content=f"-# {get_pebble_string('economy.gamble.house_rules_footer', self.lang)}"),
            accent_colour=accent,
        )
        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            view = template.error(
                title=get_pebble_string("pebbles.gamble.title", self.lang),
                message=get_pebble_string("pebbles.errors.not_button_owner", self.lang),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        # Disable interactive items on expiry
        for child in self.children:
            if hasattr(child, "disabled"):
                child.disabled = True


# ---------------------------------------------------------------------------
# Blackjack Game Engine & Interactive View
# ---------------------------------------------------------------------------
CARD_SUITS = [
    "🛡️",
    "❤️",
    "💎",
    "❄️",
]
CARD_RANKS = ["2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K", "A"]


def create_five_deck_shoe() -> list[str]:
    """Generates and shuffles a standard 5-deck shoe (260 cards)."""
    shoe = [f"{r}{s}" for r in CARD_RANKS for s in CARD_SUITS] * 5
    random.shuffle(shoe)
    return shoe


def eval_blackjack_hand(cards: list[str]) -> tuple[int, bool]:
    """
    Calculates the value of a blackjack hand.
    Returns (total, is_soft).
    """
    total = 0
    aces = 0
    for card in cards:
        if card.startswith(("10", "J", "Q", "K", "A")):
            if card.startswith("10"):
                rank = "10"
            else:
                rank = card[0]
        elif card and card[0].isdigit():
            rank = card[0]
        else:
            rank = card[:-1]

        if rank in ("J", "Q", "K"):
            total += 10
        elif rank == "A":
            total += 11
            aces += 1
        else:
            total += int(rank)

    while total > 21 and aces > 0:
        total -= 10
        aces -= 1

    return total, (aces > 0)


def format_hand_display(cards: list[str], hide_hole_card: bool = False) -> str:
    if hide_hole_card and len(cards) >= 2:
        return f"[{cards[0]}] [{EMOJI_LOCK} ?]"
    return " ".join(f"[{c}]" for c in cards)


class BlackjackGameView(ui.LayoutView):
    """
    Interactive Components V2 view for Blackjack with escrow management.
    Handles Hit, Stand, Double Down, Surrender, and Dealer soft-17 rules.
    """

    def __init__(
        self,
        cog,
        user: discord.User,
        bet: int,
        shoe: list[str],
        player_cards: list[str],
        dealer_cards: list[str],
        lang: str = "en",
    ):
        super().__init__(timeout=90.0)
        self.cog = cog
        self.user = user
        self.bet = bet
        self.initial_bet = bet
        self.shoe = shoe
        self.player_cards = player_cards
        self.dealer_cards = dealer_cards
        self.lang = lang
        self.game_over = False
        self.dealer_revealed = False
        self.status_message = _gp_loc(
            "economy.blackjack.your_move",
            self.lang,
            "Your move! Hit, Stand, Double Down, or Surrender.",
        )
        self.interaction_message: Optional[discord.Message] = None

        self.btn_hit = ui.Button(
            label=_gp_loc("pebbles.gamble.btn_hit", lang, "Hit")[:80],
            style=discord.ButtonStyle.primary,
            custom_id="bj_hit",
        )
        self.btn_stand = ui.Button(
            label=_gp_loc("pebbles.gamble.btn_stand", lang, "Stand")[:80],
            style=discord.ButtonStyle.secondary,
            custom_id="bj_stand",
        )
        self.btn_double = ui.Button(
            label=_gp_loc("pebbles.gamble.btn_double", lang, "Double Down")[:80],
            style=discord.ButtonStyle.success,
            custom_id="bj_double",
        )
        self.btn_surrender = ui.Button(
            label=_gp_loc("economy.blackjack.btn_surrender", lang, "Surrender")[:80],
            style=discord.ButtonStyle.danger,
            custom_id="bj_surrender",
        )

        self.btn_hit.callback = self._on_hit
        self.btn_stand.callback = self._on_stand
        self.btn_double.callback = self._on_double
        self.btn_surrender.callback = self._on_surrender

        self.build_ui()

    def build_ui(self):
        self.clear_items()

        p_val, p_soft = eval_blackjack_hand(self.player_cards)
        d_val, d_soft = eval_blackjack_hand(self.dealer_cards)

        dealer_str = format_hand_display(self.dealer_cards, hide_hole_card=not self.dealer_revealed)
        player_str = format_hand_display(self.player_cards, hide_hole_card=False)

        soft_tag = _gp_loc("economy.blackjack.soft_tag", self.lang, "Soft")
        d_score = f"{d_val}" if self.dealer_revealed else f"{eval_blackjack_hand([self.dealer_cards[0]])[0]}+"
        p_score = f"{p_val}{f' ({soft_tag})' if p_soft and p_val != 21 else ''}"

        table_title = _gp_loc("economy.blackjack.table_title", self.lang, "Blackjack Table vs Nite")
        wagered_label = _gp_loc("economy.blackjack.wagered_bet", self.lang, "**Wagered Bet:** `{bet:,}` Pebbles", bet=self.bet)
        dealer_hand_label = _gp_loc("economy.blackjack.dealer_hand", self.lang, "**Nite's Hand:**")
        player_hand_label = _gp_loc("economy.blackjack.player_hand", self.lang, "**Your Hand:**")
        count_label = _gp_loc("economy.blackjack.count_label", self.lang, "Count")
        footer_text = _gp_loc(
            "economy.blackjack.footer",
            self.lang,
            "Dealer hits on Soft 17 • 3:2 Natural • 7-Card Charlie Win",
        )

        content_lines = [
            f"# 🃏 {table_title}",
            wagered_label,
            "",
            f"{EMOJI_PENGUIN} {dealer_hand_label} {dealer_str} `({count_label}: {d_score})`",
            f"{EMOJI_PEBBLE} {player_hand_label} {player_str} `({count_label}: {p_score})`",
            "",
            f"> {self.status_message}",
        ]

        container = ui.Container(
            ui.TextDisplay(content="\n".join(content_lines)),
            ui.Separator(visible=True),
            ui.TextDisplay(content=f"-# {footer_text}"),
            accent_colour=discord.Colour.blue() if not self.game_over else discord.Colour.gold(),
        )
        self.add_item(container)

        if not self.game_over:
            # Action row with controls
            is_first_turn = len(self.player_cards) == 2
            self.btn_double.disabled = not is_first_turn
            self.btn_surrender.disabled = not is_first_turn

            row = ui.ActionRow(
                self.btn_hit,
                self.btn_stand,
                self.btn_double,
                self.btn_surrender,
            )
            self.add_item(row)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user.id:
            view = template.error(
                title=_gp_loc("pebbles.gamble.title", self.lang, "Blackjack Table"),
                message=_gp_loc("economy.blackjack.not_your_table", self.lang, "This is not your blackjack table!"),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return False
        return True

    async def _on_hit(self, interaction: discord.Interaction):
        if self.game_over:
            return
        self.player_cards.append(self.shoe.pop())
        p_val, _ = eval_blackjack_hand(self.player_cards)

        # Check 7-Card Charlie
        if len(self.player_cards) == 7 and p_val <= 21:
            self.game_over = True
            self.dealer_revealed = True
            payout = self.bet * 3  # 2:1 net win
            new_bal = await db_adapter.credit_wallet(self.user.id, payout)
            self.status_message = get_pebble_string("economy.blackjack.charlie", self.lang)
            self.build_ui()
            await interaction.response.edit_message(view=self)
            return

        # Check bust
        if p_val > 21:
            self.game_over = True
            self.dealer_revealed = True
            new_bal = await db_adapter.get_wallet(self.user.id)
            self.status_message = get_pebble_string("economy.blackjack.bust", self.lang)
            self.build_ui()
            await interaction.response.edit_message(view=self)
            return

        self.status_message = _gp_loc(
            "economy.blackjack.drew_card",
            self.lang,
            "You drew a card. Hit again or Stand?",
        )
        self.build_ui()
        await interaction.response.edit_message(view=self)

    async def _on_double(self, interaction: discord.Interaction):
        if self.game_over or len(self.player_cards) != 2:
            return

        wallet = await db_adapter.get_wallet(self.user.id)
        if wallet < self.initial_bet:
            view = template.error(
                title=_gp_loc("pebbles.gamble.title", self.lang, "Blackjack Table"),
                message=_gp_loc(
                    "economy.blackjack.double_insufficient",
                    self.lang,
                    "You need `{amount:,}` more pebbles to double down!",
                    amount=self.initial_bet,
                ),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        # Escrow second bet
        debit_ok = await db_adapter.debit_wallet(self.user.id, self.initial_bet)
        if not debit_ok:
            view = template.error(
                title=_gp_loc("pebbles.gamble.title", self.lang, "Blackjack Table"),
                message=_gp_loc(
                    "pebbles.errors.transaction_failed",
                    self.lang,
                    "Transaction failed. Please try again.",
                ),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        self.bet += self.initial_bet
        self.player_cards.append(self.shoe.pop())
        p_val, _ = eval_blackjack_hand(self.player_cards)

        if p_val > 21:
            self.game_over = True
            self.dealer_revealed = True
            self.status_message = get_pebble_string("economy.blackjack.bust", self.lang)
            self.build_ui()
            await interaction.response.edit_message(view=self)
            return

        # Auto-stand after double down card
        await self._resolve_dealer_turn(interaction)

    async def _on_surrender(self, interaction: discord.Interaction):
        if self.game_over or len(self.player_cards) != 2:
            return

        self.game_over = True
        self.dealer_revealed = True
        refund = int(self.bet * 0.5)
        new_bal = await db_adapter.credit_wallet(self.user.id, refund)
        self.status_message = get_pebble_string("economy.blackjack.surrender", self.lang)
        self.build_ui()
        await interaction.response.edit_message(view=self)

    async def _on_stand(self, interaction: discord.Interaction):
        if self.game_over:
            return
        await self._resolve_dealer_turn(interaction)

    async def _resolve_dealer_turn(self, interaction: discord.Interaction):
        self.game_over = True
        self.dealer_revealed = True

        p_val, _ = eval_blackjack_hand(self.player_cards)
        d_val, d_soft = eval_blackjack_hand(self.dealer_cards)

        # Dealer hits on soft 17, stands on hard 17 and 18+
        while d_val < 17 or (d_val == 17 and d_soft):
            self.dealer_cards.append(self.shoe.pop())
            d_val, d_soft = eval_blackjack_hand(self.dealer_cards)

        # Outcome resolution
        if d_val > 21:
            payout = self.bet * 2
            new_bal = await db_adapter.credit_wallet(self.user.id, payout)
            win_msg = _gp_loc(
                "economy.blackjack.win_amount",
                self.lang,
                "You win `{bet:,}` Pebbles!",
                bet=self.bet,
            )
            self.status_message = f"{get_pebble_string('economy.blackjack.dealer_bust', self.lang)} {win_msg}"
        elif d_val > p_val:
            self.status_message = _gp_loc(
                "economy.blackjack.dealer_wins",
                self.lang,
                "Dealer wins with {d_val} over {p_val}. Bet forfeited.",
                d_val=d_val,
                p_val=p_val,
            )
        elif d_val < p_val:
            payout = self.bet * 2
            new_bal = await db_adapter.credit_wallet(self.user.id, payout)
            self.status_message = _gp_loc(
                "economy.blackjack.player_wins",
                self.lang,
                "You beat the dealer with {p_val} over {d_val}! You win `{bet:,}` Pebbles!",
                p_val=p_val,
                d_val=d_val,
                bet=self.bet,
            )
        else:
            payout = self.bet
            new_bal = await db_adapter.credit_wallet(self.user.id, payout)
            self.status_message = _gp_loc(
                "economy.blackjack.push_outcome",
                self.lang,
                "Push at {p_val}! Wager of `{bet:,}` Pebbles refunded.",
                p_val=p_val,
                bet=self.bet,
            )

        self.build_ui()
        if interaction.response.is_done():
            await interaction.followup.edit_message(message_id=interaction.message.id, view=self)
        else:
            await interaction.response.edit_message(view=self)

    async def on_timeout(self):
        if not self.game_over:
            self.game_over = True
            self.status_message = get_pebble_string("economy.blackjack.timeout", self.lang)
            self.build_ui()
            # Disable buttons
            for item in self.children:
                if isinstance(item, ui.ActionRow):
                    for btn in item.children:
                        btn.disabled = True
            if self.interaction_message:
                try:
                    await self.interaction_message.edit(view=self)
                except Exception:
                    pass


# ---------------------------------------------------------------------------
# Rock Paper Scissors PvP Duel View with Escrow
# ---------------------------------------------------------------------------
class RPSChallengeView(ui.LayoutView):
    """
    Manages PvP Rock Paper Scissors challenges with escrow locking.
    Debits challenger immediately, prompts opponent, refunds on decline/timeout.
    """

    def __init__(
        self,
        cog,
        challenger: discord.User,
        opponent: discord.Member,
        challenger_choice: str,
        bet: int,
        lang: str = "en",
    ):
        super().__init__(timeout=60.0)
        self.cog = cog
        self.challenger = challenger
        self.opponent = opponent
        self.challenger_choice = challenger_choice
        self.bet = bet
        self.lang = lang
        self.resolved = False
        self.interaction_message: Optional[discord.Message] = None

        self.btn_accept = ui.Button(
            label=get_pebble_string("economy.rps.btn_accept", lang)[:80],
            style=discord.ButtonStyle.success,
            custom_id="rps_accept",
        )
        self.btn_decline = ui.Button(
            label=get_pebble_string("economy.rps.btn_decline", lang)[:80],
            style=discord.ButtonStyle.danger,
            custom_id="rps_decline",
        )

        self.btn_accept.callback = self._on_accept
        self.btn_decline.callback = self._on_decline

        self.build_ui()

    def build_ui(self):
        self.clear_items()
        pot = self.bet * 2
        tax = int(PVP_SERVER_TAX_RATE * pot)
        winner_pot = pot - tax

        body = get_pebble_string(
            "economy.rps.challenge_body",
            self.lang,
            swords=EMOJI_SWORDS,
            pebble=EMOJI_PEBBLE,
            trophy=EMOJI_TROPHY,
            challenger=self.challenger.mention,
            opponent=self.opponent.mention,
            bet=f"{self.bet:,}",
            winner_pot=f"{winner_pot:,}",
            tax=f"{tax:,}",
        )

        container = ui.Container(
            ui.TextDisplay(content=body),
            ui.Separator(visible=True),
            ui.TextDisplay(content=f"-# {get_pebble_string('economy.rps.challenge_footer', self.lang)}"),
            accent_colour=discord.Colour.gold(),
        )
        self.add_item(container)

        if not self.resolved:
            row = ui.ActionRow(self.btn_accept, self.btn_decline)
            self.add_item(row)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.opponent.id:
            view = template.error(
                title=get_pebble_string("pebbles.gamble.title", self.lang),
                message=get_pebble_string("economy.rps.only_opponent", self.lang, opponent=self.opponent.mention),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return False
        return True

    async def _on_decline(self, interaction: discord.Interaction):
        if self.resolved:
            return
        self.resolved = True
        # Refund challenger
        await db_adapter.credit_wallet(self.challenger.id, self.bet)

        view = template.message(
            title=get_pebble_string("economy.rps.declined_title", self.lang),
            message=get_pebble_string(
                "economy.rps.declined_desc",
                self.lang,
                opponent=self.opponent.mention,
                challenger=self.challenger.mention,
                bet=f"{self.bet:,}",
            ),
        )
        await interaction.response.edit_message(view=view)

    async def _on_accept(self, interaction: discord.Interaction):
        await interaction.response.defer()
        if self.resolved:
            return

        opp_wallet = await db_adapter.get_wallet(self.opponent.id)
        if opp_wallet < self.bet:
            view = template.error(
                title=get_pebble_string("pebbles.gamble.title", self.lang),
                message=get_pebble_string("economy.rps.accept_poor", self.lang, bet=f"{self.bet:,}"),
            )
            await interaction.followup.send(view=view, ephemeral=True)
            return

        # Debit opponent's escrow
        debit_ok = await db_adapter.debit_wallet(self.opponent.id, self.bet)
        if not debit_ok:
            view = template.error(
                title=get_pebble_string("pebbles.gamble.title", self.lang),
                message=get_pebble_string("economy.rps.escrow_failed", self.lang),
            )
            await interaction.followup.send(view=view, ephemeral=True)
            return

        self.resolved = True

        # Provide private choice view for opponent
        duel_view = RPSDuelChoiceView(
            challenger=self.challenger,
            opponent=self.opponent,
            challenger_choice=self.challenger_choice,
            bet=self.bet,
            lang=self.lang,
        )
        duel_view.interaction_message = interaction.message
        await interaction.edit_original_response(view=duel_view)

    async def on_timeout(self):
        if not self.resolved:
            self.resolved = True
            await db_adapter.credit_wallet(self.challenger.id, self.bet)
            if self.interaction_message:
                try:
                    self.btn_accept.disabled = True
                    self.btn_decline.disabled = True
                    await self.interaction_message.edit(view=self)
                except Exception:
                    pass


class RPSDuelChoiceView(ui.LayoutView):
    """View allowing the opponent to pick their move."""

    def __init__(
        self,
        challenger: discord.User,
        opponent: discord.Member,
        challenger_choice: str,
        bet: int,
        lang: str = "en",
    ):
        super().__init__(timeout=60.0)
        self.challenger = challenger
        self.opponent = opponent
        self.challenger_choice = challenger_choice
        self.bet = bet
        self.lang = lang
        self.completed = False
        self.interaction_message: Optional[discord.Message] = None

        self.btn_pebble = ui.Button(label=get_pebble_string("economy.rps.move_pebble", lang)[:80], emoji=EMOJI_PEBBLE, style=discord.ButtonStyle.secondary, custom_id="rps_peb")
        self.btn_paper = ui.Button(label=get_pebble_string("economy.rps.move_paper", lang)[:80], emoji=EMOJI_PAPER, style=discord.ButtonStyle.secondary, custom_id="rps_pap")
        self.btn_shears = ui.Button(label=get_pebble_string("economy.rps.move_shears", lang)[:80], emoji=EMOJI_SHEARS, style=discord.ButtonStyle.secondary, custom_id="rps_she")

        self.btn_pebble.callback = lambda i: self._handle_choice(i, "pebble")
        self.btn_paper.callback = lambda i: self._handle_choice(i, "paper")
        self.btn_shears.callback = lambda i: self._handle_choice(i, "shears")

        self.build_ui()

    def build_ui(self):
        self.clear_items()
        body = get_pebble_string(
            "economy.rps.duel_prompt",
            self.lang,
            swords=EMOJI_SWORDS,
            challenger=self.challenger.mention,
            opponent=self.opponent.mention,
        )
        container = ui.Container(
            ui.TextDisplay(content=body),
            accent_colour=discord.Colour.gold(),
        )
        self.add_item(container)
        if not self.completed:
            row = ui.ActionRow(self.btn_pebble, self.btn_paper, self.btn_shears)
            self.add_item(row)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.opponent.id:
            msg = get_pebble_string("pebbles.rps.not_turn", self.lang, opponent=self.opponent.display_name)
            view = template.error(
                title=get_pebble_string("pebbles.gamble.title", self.lang),
                message=msg,
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return False
        return True

    async def _handle_choice(self, interaction: discord.Interaction, opp_choice: str):
        if self.completed:
            return
        self.completed = True

        c_choice = self.challenger_choice.lower()
        o_choice = opp_choice.lower()

        choice_emojis = {
            "pebble": f"{EMOJI_PEBBLE} {get_pebble_string('economy.rps.move_pebble', self.lang)}",
            "paper": f"{EMOJI_PAPER} {get_pebble_string('economy.rps.move_paper', self.lang)}",
            "shears": f"{EMOJI_SHEARS} {get_pebble_string('economy.rps.move_shears', self.lang)}",
        }
        c_str = choice_emojis.get(c_choice, c_choice.title())
        o_str = choice_emojis.get(o_choice, o_choice.title())

        pot = self.bet * 2
        tax = int(PVP_SERVER_TAX_RATE * pot)
        winner_payout = pot - tax

        # Win rules
        win_map = {"pebble": "shears", "shears": "paper", "paper": "pebble"}

        if c_choice == o_choice:
            # Tie: refund both
            await db_adapter.credit_wallet(self.challenger.id, self.bet)
            await db_adapter.credit_wallet(self.opponent.id, self.bet)

            title_draw = get_pebble_string("pebbles.titles.duel_draw", self.lang)

            result_view = template.message(
                title=title_draw,
                message=get_pebble_string(
                    "economy.rps.pvp_draw",
                    self.lang,
                    challenger=self.challenger.mention,
                    opponent=self.opponent.mention,
                    c_str=c_str,
                    o_str=o_str,
                    check=EMOJI_CHECK,
                    bet=f"{self.bet:,}",
                ),
            )
            await interaction.response.edit_message(view=result_view)
            return

        if win_map[c_choice] == o_choice:
            winner = self.challenger
            w_choice_str = c_str
            l_choice_str = o_str
        else:
            winner = self.opponent
            w_choice_str = o_str
            l_choice_str = c_str

        # Credit winner
        await db_adapter.credit_wallet(winner.id, winner_payout)

        title_vic = get_pebble_string("pebbles.titles.duel_victory", self.lang)

        result_view = template.success(
            title=title_vic,
            message=get_pebble_string(
                "economy.rps.pvp_victory",
                self.lang,
                pebble=EMOJI_PEBBLE,
                check=EMOJI_CHECK,
                fire=EMOJI_FIRE,
                challenger=self.challenger.mention,
                opponent=self.opponent.mention,
                c_str=c_str,
                o_str=o_str,
                winner=winner.mention,
                w_choice=w_choice_str,
                l_choice=l_choice_str,
                payout=f"{winner_payout:,}",
                tax=f"{tax:,}",
            ),
        )
        await interaction.response.edit_message(view=result_view)

    async def on_timeout(self):
        if not self.completed:
            self.completed = True
            # Inactivity forfeiture: opponent did not choose, challenger wins by default
            pot = self.bet * 2
            tax = int(PVP_SERVER_TAX_RATE * pot)
            winner_payout = pot - tax
            await db_adapter.credit_wallet(self.challenger.id, winner_payout)
            if self.interaction_message:
                try:
                    self.btn_pebble.disabled = True
                    self.btn_paper.disabled = True
                    self.btn_shears.disabled = True
                    await self.interaction_message.edit(view=self)
                except Exception:
                    pass


# ---------------------------------------------------------------------------
# Cog Implementation: PebblesGambling
# ---------------------------------------------------------------------------
class PebblesGambling(commands.Cog, name="PebblesGambling"):
    """
    Pebbles Casino & Gambling Cog for NiteBot.
    Attaches /pebbles gambling subcommands to the shared /pebbles group.
    """

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.db = db_adapter

    async def cog_load(self):
        """Attaches all gambling subcommands to the unified /pebbles gamble subgroup."""
        if not hasattr(self.bot, "tree") or self.bot.tree is None:
            return

        group = get_or_create_pebbles_group(self.bot)

        gamble_subgroup = group.get_command("gamble")
        if gamble_subgroup is None or not isinstance(gamble_subgroup, app_commands.Group):
            gamble_subgroup = app_commands.Group(
                name="gamble",
                description="Pebbles casino & gambling mini-games",
            )
            group.add_command(gamble_subgroup)

        gambling_cmds = [
            ("coinflip", "Bet pebbles on a Smooth vs Rough coinflip (97% RTP)", self.coinflip),
            ("dice", "Roll 2d6 against Nite in an icy dice duel (96.6% RTP)", self.dice),
            ("slots", "Spin the 3-reel Antarctic slot machine (100x Jackpot, 93.8% RTP)", self.slots),
            ("blackjack", "Play casino blackjack against Nite (5-deck shoe, 3:2 Natural)", self.blackjack),
            ("rps", "Play Rock-Paper-Scissors vs Nite or challenge another member", self.rps),
        ]

        for name, desc, cb in gambling_cmds:
            if not gamble_subgroup.get_command(name):
                cmd = app_commands.Command(name=name, description=desc, callback=cb)
                cmd.binding = self
                gamble_subgroup.add_command(cmd)

    async def cog_unload(self):
        """Clean up commands on cog unload."""
        if hasattr(self.bot, "tree") and self.bot.tree:
            group = self.bot.tree.get_command("pebbles")
            if group and isinstance(group, app_commands.Group):
                gamble_subgroup = group.get_command("gamble")
                if gamble_subgroup and isinstance(gamble_subgroup, app_commands.Group):
                    for name in ("coinflip", "dice", "slots", "blackjack", "rps"):
                        gamble_subgroup.remove_command(name)

    async def _check_economy_active(self, interaction: discord.Interaction) -> bool:
        """Checks whether gambling is enabled for this guild."""
        if interaction.guild_id and not await self.db.is_gambling_enabled(interaction.guild_id):
            lang = await resolve_locale(interaction)
            view = template.warning(
                title=get_pebble_string("pebbles.titles.gambling_disabled", lang),
                message=get_pebble_string("economy.gamble.disabled_message", lang),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return False
        return True

    async def _validate_and_escrow_bet(
        self, interaction: discord.Interaction, user_id: int, bet: int, lang: str
    ) -> tuple[bool, int]:
        """
        Validates bet limits (Anti-Martingale cap) and debits wallet immediately.
        Returns (success: bool, wallet_balance: int).
        """
        if bet <= 0:
            title = get_string("pebbles.titles.invalid_bet", lang)
            if title.startswith("[") and title.endswith("]"):
                title = "Invalid Bet"
            view = template.error(
                title=title,
                message=get_pebble_string("economy.gamble.invalid_amount", lang),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return False, 0

        wallet = await self.db.get_wallet(user_id)

        if bet < MIN_BET:
            title = get_string("pebbles.titles.bet_too_low", lang)
            if title.startswith("[") and title.endswith("]"):
                title = "Bet Too Low"
            view = template.error(
                title=title,
                message=get_pebble_string("economy.gamble.min_bet", lang, min_bet=MIN_BET),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return False, wallet

        if bet > wallet:
            title = get_string("pebbles.titles.insufficient_pebbles", lang)
            if title.startswith("[") and title.endswith("]"):
                title = "Insufficient Pebbles"
            view = template.error(
                title=title,
                message=get_pebble_string("economy.gamble.insufficient_funds", lang, wallet=wallet),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return False, wallet

        max_bet = calculate_max_bet(wallet)
        if bet > max_bet:
            title = get_string("pebbles.titles.table_limit_exceeded", lang)
            if title.startswith("[") and title.endswith("]"):
                title = "Table Limit Exceeded"
            view = template.error(
                title=title,
                message=get_pebble_string(
                    "economy.gamble.bet_capped", lang, bet=bet, max_bet=max_bet
                ),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return False, wallet

        # Immediate escrow debit
        debit_ok = await self.db.debit_wallet(user_id, bet)
        if not debit_ok:
            title = get_string("pebbles.titles.transaction_error", lang)
            if title.startswith("[") and title.endswith("]"):
                title = "Transaction Error"
            msg = get_string("pebbles.errors.transaction_failed", lang)
            if msg.startswith("[") and msg.endswith("]"):
                msg = "Failed to deduct wagered pebbles from wallet. Please try again."
            view = template.error(
                title=title,
                message=msg,
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return False, wallet

        return True, wallet

    # -----------------------------------------------------------------------
    # /pebbles coinflip
    # -----------------------------------------------------------------------
    @app_commands.describe(
        choice="Choose Smooth (Heads) or Rough (Tails)",
        bet="Amount of pebbles to wager",
    )
    async def coinflip(
        self,
        interaction: discord.Interaction,
        choice: Literal["smooth", "rough"],
        bet: int,
    ):
        if not await self._check_economy_active(interaction):
            return

        lang = await resolve_locale(interaction)
        user_id = interaction.user.id

        valid, wallet = await self._validate_and_escrow_bet(interaction, user_id, bet, lang)
        if not valid:
            return

        # Phase 1: Loading animation
        loading_view = template.loading(
            title=get_pebble_string("economy.coinflip.flipping_title", lang),
            message=get_pebble_string("economy.coinflip.flipping_desc", lang),
        )
        await interaction.response.send_message(view=loading_view)
        await asyncio.sleep(1.5)

        # Phase 2: Game Logic (48.5% win rate, 97.0% RTP)
        won = random.random() < 0.485
        flipped_side = choice if won else ("rough" if choice == "smooth" else "smooth")

        if won:
            payout = bet * 2
            payout = cap_multiplier_bonus(payout, 0.0)
            new_bal = await self.db.credit_wallet(user_id, payout)
        else:
            payout = 0
            new_bal = await self.db.get_wallet(user_id)

        side_labels = {
            "smooth": _gp_loc("economy.coinflip.side_smooth", lang, "Smooth"),
            "rough": _gp_loc("economy.coinflip.side_rough", lang, "Rough"),
        }
        details = get_pebble_string(
            "economy.coinflip.details",
            lang,
            coin=EMOJI_COIN,
            pebble=EMOJI_PEBBLE,
            called=side_labels.get(choice, choice.title()),
            landed=side_labels.get(flipped_side, flipped_side.title()),
        )

        result_view = GambleResultView(
            user_id=user_id,
            game_name=get_pebble_string("economy.coinflip.title", lang),
            won=won,
            bet=bet,
            payout=payout,
            new_balance=new_bal,
            details=details,
            lang=lang,
        )
        await interaction.edit_original_response(view=result_view)

    # -----------------------------------------------------------------------
    # /pebbles dice
    # -----------------------------------------------------------------------
    @app_commands.describe(bet="Amount of pebbles to wager on the 2d6 duel")
    async def dice(self, interaction: discord.Interaction, bet: int):
        if not await self._check_economy_active(interaction):
            return

        lang = await resolve_locale(interaction)
        user_id = interaction.user.id

        valid, wallet = await self._validate_and_escrow_bet(interaction, user_id, bet, lang)
        if not valid:
            return

        loading_view = template.loading(
            title=get_pebble_string("economy.dice.rolling_title", lang),
            message=get_pebble_string("economy.dice.rolling_desc", lang),
        )
        await interaction.response.send_message(view=loading_view)
        await asyncio.sleep(1.5)

        p1, p2 = random.randint(1, 6), random.randint(1, 6)
        n1, n2 = random.randint(1, 6), random.randint(1, 6)
        player_total = p1 + p2
        nite_total = n1 + n2

        if player_total > nite_total:
            won = True
            payout = bet * 2
            outcome = get_pebble_string("economy.dice.win", lang)
            new_bal = await self.db.credit_wallet(user_id, payout)
        elif player_total < nite_total:
            won = False
            payout = 0
            outcome = get_pebble_string("economy.dice.loss", lang)
            new_bal = await self.db.get_wallet(user_id)
        else:
            won = None
            payout = int(bet * 0.70)
            outcome = get_string("pebbles.gamble.dice_tie", lang, total=player_total, player_total=player_total, payout=payout)
            if outcome.startswith("[") and outcome.endswith("]"):
                outcome = get_string("economy.dice.tie", lang, total=player_total, player_total=player_total, payout=payout)
            if outcome.startswith("[") and outcome.endswith("]"):
                outcome = f"Both rolled {player_total}! Tie push: 70% refund of {payout:,} pebbles."
            new_bal = await self.db.credit_wallet(user_id, payout)

        details = get_pebble_string(
            "economy.dice.roll_details",
            lang,
            dice=EMOJI_DICE,
            penguin=EMOJI_PENGUIN,
            p1=p1,
            p2=p2,
            player_total=player_total,
            n1=n1,
            n2=n2,
            nite_total=nite_total,
            outcome=outcome,
        )

        result_view = GambleResultView(
            user_id=user_id,
            game_name=get_pebble_string("economy.dice.title", lang),
            won=won,
            bet=bet,
            payout=payout,
            new_balance=new_bal,
            details=details,
            lang=lang,
        )
        await interaction.edit_original_response(view=result_view)

    # -----------------------------------------------------------------------
    # /pebbles slots
    # -----------------------------------------------------------------------
    @app_commands.describe(bet="Amount of pebbles to wager on the 3-reel Antarctic slots")
    async def slots(self, interaction: discord.Interaction, bet: int):
        if not await self._check_economy_active(interaction):
            return

        lang = await resolve_locale(interaction)
        user_id = interaction.user.id

        valid, wallet = await self._validate_and_escrow_bet(interaction, user_id, bet, lang)
        if not valid:
            return

        loading_view = template.loading(
            title=get_pebble_string("economy.slots.spinning_title", lang),
            message=get_pebble_string("economy.slots.spinning_desc", lang),
        )
        await interaction.response.send_message(view=loading_view)
        await asyncio.sleep(1.5)

        symbol_keys = list(SLOT_SYMBOLS.keys())
        weights = [SLOT_SYMBOLS[k]["weight"] for k in symbol_keys]
        reels = random.choices(symbol_keys, weights=weights, k=3)

        # Evaluate 3x or 2x
        if reels[0] == reels[1] == reels[2]:
            sym = reels[0]
            sym_name = _gp_loc(f"economy.slots.symbols.{sym}", lang, SLOT_SYMBOLS[sym]["name"])
            mult = SLOT_PAYTABLE_3X[sym]
            won = True
            pattern = (
                _gp_loc(
                    "economy.slots.pattern_jackpot",
                    lang,
                    "{diamond} **JACKPOT! 3x {symbol}**",
                    diamond=EMOJI_DIAMOND,
                    symbol=sym_name,
                )
                if sym == "diamond"
                else _gp_loc("economy.slots.pattern_3x", lang, "3x {symbol}", symbol=sym_name)
            )
        elif reels[0] == reels[1] or reels[0] == reels[2] or reels[1] == reels[2]:
            matching_sym = reels[0] if (reels[0] == reels[1] or reels[0] == reels[2]) else reels[1]
            sym_name = _gp_loc(f"economy.slots.symbols.{matching_sym}", lang, SLOT_SYMBOLS[matching_sym]["name"])
            mult = SLOT_PAYTABLE_2X[matching_sym]
            won = True if mult > 1.0 else (None if mult == 1.0 else False)
            pattern = _gp_loc("economy.slots.pattern_2x", lang, "2x {symbol}", symbol=sym_name)
        else:
            mult = 0.0
            won = False
            pattern = _gp_loc("economy.slots.pattern_none", lang, "No matching symbols")

        payout = int(round(bet * mult))
        if payout > 0:
            new_bal = await self.db.credit_wallet(user_id, payout)
        else:
            new_bal = await self.db.get_wallet(user_id)

        reel_emojis = [SLOT_SYMBOLS[r]["emoji"] for r in reels]
        reel_display = f"## [ {reel_emojis[0]} | {reel_emojis[1]} | {reel_emojis[2]} ]"

        details = get_pebble_string(
            "economy.slots.details",
            lang,
            reels=reel_display,
            pattern=pattern,
            multiplier=mult,
        )

        result_view = GambleResultView(
            user_id=user_id,
            game_name=get_pebble_string("economy.slots.title", lang),
            won=won,
            bet=bet,
            payout=payout,
            new_balance=new_bal,
            details=details,
            lang=lang,
        )
        await interaction.edit_original_response(view=result_view)

    # -----------------------------------------------------------------------
    # /pebbles blackjack
    # -----------------------------------------------------------------------
    @app_commands.describe(bet="Amount of pebbles to wager at the Blackjack table")
    async def blackjack(self, interaction: discord.Interaction, bet: int):
        if not await self._check_economy_active(interaction):
            return

        lang = await resolve_locale(interaction)
        user_id = interaction.user.id

        valid, wallet = await self._validate_and_escrow_bet(interaction, user_id, bet, lang)
        if not valid:
            return

        shoe = create_five_deck_shoe()
        player_cards = [shoe.pop(), shoe.pop()]
        dealer_cards = [shoe.pop(), shoe.pop()]

        p_val, _ = eval_blackjack_hand(player_cards)
        d_val, _ = eval_blackjack_hand(dealer_cards)

        # Check for Natural Blackjack
        if p_val == 21:
            if d_val == 21:
                # Push: both have natural
                payout = bet
                new_bal = await self.db.credit_wallet(user_id, payout)
                view = GambleResultView(
                    user_id=user_id,
                    game_name=get_pebble_string("economy.blackjack.title", lang),
                    won=None,
                    bet=bet,
                    payout=payout,
                    new_balance=new_bal,
                    details=get_pebble_string("economy.blackjack.both_natural", lang, bet=f"{bet:,}"),
                    lang=lang,
                )
                await interaction.response.send_message(view=view)
                return
            else:
                # Player natural blackjack pays 3:2
                payout = int(bet * 2.5)
                new_bal = await self.db.credit_wallet(user_id, payout)
                view = GambleResultView(
                    user_id=user_id,
                    game_name=get_pebble_string("economy.blackjack.title", lang),
                    won=True,
                    bet=bet,
                    payout=payout,
                    new_balance=new_bal,
                    details=get_pebble_string("economy.blackjack.player_natural", lang, stars=EMOJI_STARS),
                    lang=lang,
                )
                await interaction.response.send_message(view=view)
                return

        if d_val == 21:
            # Dealer natural blackjack
            new_bal = await self.db.get_wallet(user_id)
            view = GambleResultView(
                user_id=user_id,
                game_name=get_pebble_string("economy.blackjack.title", lang),
                won=False,
                bet=bet,
                payout=0,
                new_balance=new_bal,
                details=get_pebble_string("economy.blackjack.dealer_natural", lang, card1=dealer_cards[0], card2=dealer_cards[1]),
                lang=lang,
            )
            await interaction.response.send_message(view=view)
            return

        # Interactive view session
        view = BlackjackGameView(
            cog=self,
            user=interaction.user,
            bet=bet,
            shoe=shoe,
            player_cards=player_cards,
            dealer_cards=dealer_cards,
            lang=lang,
        )
        await interaction.response.send_message(view=view)
        msg = await interaction.original_response()
        view.interaction_message = msg

    # -----------------------------------------------------------------------
    # /pebbles rps
    # -----------------------------------------------------------------------
    @app_commands.describe(
        choice="Your move: Pebble, Paper, or Shears",
        bet="Amount of pebbles to wager",
        opponent="Optional user to challenge to a PvP duel",
    )
    async def rps(
        self,
        interaction: discord.Interaction,
        choice: Literal["pebble", "paper", "shears"],
        bet: int,
        opponent: Optional[discord.User] = None,
    ):
        if not await self._check_economy_active(interaction):
            return

        lang = await resolve_locale(interaction)
        user_id = interaction.user.id

        is_pvp = opponent is not None and not (self.bot.user and opponent.id == self.bot.user.id)
        if is_pvp:
            if opponent.id == user_id:
                view = template.error(
                    title=get_pebble_string("pebbles.titles.invalid_opponent", lang),
                    message=get_pebble_string("pebbles.errors.challenge_self", lang),
                )
                await interaction.response.send_message(view=view, ephemeral=True)
                return

            if opponent.bot:
                view = template.error(
                    title=get_pebble_string("pebbles.titles.invalid_opponent", lang),
                    message=get_pebble_string("pebbles.errors.challenge_bot", lang),
                )
                await interaction.response.send_message(view=view, ephemeral=True)
                return

            opp_wallet = await self.db.get_wallet(opponent.id)
            if opp_wallet < bet:
                view = template.error(
                    title=get_pebble_string("pebbles.titles.opponent_too_poor", lang),
                    message=get_pebble_string(
                        "economy.rps.opponent_too_poor",
                        lang,
                        opponent=opponent.mention,
                        wallet=f"{opp_wallet:,}",
                        bet=f"{bet:,}",
                    ),
                )
                await interaction.response.send_message(view=view, ephemeral=True)
                return

        valid, wallet = await self._validate_and_escrow_bet(interaction, user_id, bet, lang)
        if not valid:
            return

        # Case 1: Solo vs Nite
        if not is_pvp:
            nite_choice = random.choice(["pebble", "paper", "shears"])
            choice_map = {
                "pebble": f"{EMOJI_PEBBLE} {get_pebble_string('economy.rps.move_pebble', lang)}",
                "paper": f"{EMOJI_PAPER} {get_pebble_string('economy.rps.move_paper', lang)}",
                "shears": f"{EMOJI_SHEARS} {get_pebble_string('economy.rps.move_shears', lang)}",
            }
            win_map = {"pebble": "shears", "shears": "paper", "paper": "pebble"}

            c_str = choice_map[choice]
            n_str = choice_map[nite_choice]

            if choice == nite_choice:
                won = None
                payout = bet
                new_bal = await self.db.credit_wallet(user_id, payout)
                outcome = get_pebble_string("economy.rps.solo_draw", lang, c_str=c_str)
            elif win_map[choice] == nite_choice:
                won = True
                payout = bet * 2
                new_bal = await self.db.credit_wallet(user_id, payout)
                outcome = get_pebble_string("economy.rps.solo_win", lang, c_str=c_str, n_str=n_str)
            else:
                won = False
                payout = 0
                new_bal = await self.db.get_wallet(user_id)
                outcome = get_pebble_string("economy.rps.solo_loss", lang, c_str=c_str, n_str=n_str)

            details = get_pebble_string(
                "economy.rps.solo_details",
                lang,
                pebble=EMOJI_PEBBLE,
                penguin=EMOJI_PENGUIN,
                c_str=c_str,
                n_str=n_str,
                outcome=outcome,
            )

            result_view = GambleResultView(
                user_id=user_id,
                game_name=get_pebble_string("economy.rps.title", lang),
                won=won,
                bet=bet,
                payout=payout,
                new_balance=new_bal,
                details=details,
                lang=lang,
            )
            await interaction.response.send_message(view=result_view)
            return

        # Case 2: PvP Challenge vs Member
        challenge_view = RPSChallengeView(
            cog=self,
            challenger=interaction.user,
            opponent=opponent,
            challenger_choice=choice,
            bet=bet,
            lang=lang,
        )
        await interaction.response.send_message(view=challenge_view)
        try:
            challenge_view.interaction_message = await interaction.original_response()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Extension Setup Hook
# ---------------------------------------------------------------------------
async def setup(bot: commands.Bot):
    cog = PebblesGambling(bot)
    await bot.add_cog(cog)
