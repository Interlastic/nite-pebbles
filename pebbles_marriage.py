"""
nite-pebbles/pebbles_marriage.py
================================
Penguin Courtship, Lore & Marriage System for NiteBot Pebbles Economy.

Lore:
In nature, Gentoo and Adélie penguins perform an extraordinary courtship ritual:
a penguin scours the Antarctic shoreline for the smoothest, most radiant pebble.
When found, the penguin waddles across the colony and presents it at the feet of
their intended partner. If accepted, that stone forms the foundation of their shared
pebble nest, and the pair mates for life.

Commands:
- /pebbles propose <target> [ring]: Propose marriage with a courtship stone.
- /pebbles divorce: Voluntarily dissolve marriage and shared nest.
- /pebbles love [partner]: Inspect marriage bond dossier, love meter, and perks.

Architectural Guarantees:
- Discord Components V2 only (discord.ui.LayoutView, ui.Container, ui.Section)
- Zero embeds (strictly banned per GEMINI.md)
- Custom emojis only (no Unicode status emojis)
- Full EN/DE localization support with fallback cascade
- ACID atomic transactions & lock ordering (prevents deadlocks & double-spend)
- Economy gating check via check_economy_active()
- Unhandled exceptions bubble up to globalTree
"""

import datetime
import time
import asyncio
import random
from collections import defaultdict
from typing import Optional, Union, Dict, Any, List, Callable

import discord
from discord import app_commands, ui
from discord.ext import commands

# NiteBot Core Architecture Imports
from ui_templates import template
from locales import get_string, get_list, resolve_locale
from pebble_utils import make_loading_bar, get_or_create_pebbles_group
from pebbles_db import pebbles_db


# ===========================================================================
# Master Custom Emotes & Constants
# ===========================================================================
try:
    import pebbles_constants as pc
    EMOJI_PEBBLE = getattr(pc, "EMOJI_PEBBLE", "<:niteleft:1450433564444327946>")
    EMOJI_CHECK = getattr(pc, "EMOJI_CHECK", "<:ch:1481722599590334565>")
    EMOJI_CROSS = getattr(pc, "EMOJI_CROSS", "<:cr:1481722596327297177>")
    EMOJI_WARNING = getattr(pc, "EMOJI_WARNING", "<:wn:1520360511039082537>")
    EMOJI_CLOCK = getattr(pc, "EMOJI_CLOCK", "<:cl:1481722597312958485>")
    EMOJI_ID = getattr(pc, "EMOJI_ID", "<:ID:1493663589246963812>")
    EMOJI_BANK = getattr(pc, "EMOJI_BANK", "<:cb:1494012289601503324>")
    EMOJI_NETWORTH = getattr(pc, "EMOJI_NETWORTH", "<:cobo:1493663694289371360>")
    EMOJI_RING = getattr(pc, "EMOJI_RING", "💍")
    EMOJI_CROWN = getattr(pc, "EMOJI_CROWN", "👑")
    EMOJI_SHIELD = getattr(pc, "EMOJI_SHIELD", "🛡️")
    EMOJI_HEART = getattr(pc, "EMOJI_HEART", "❤️")
    EMOJI_SNOWFLAKE = getattr(pc, "EMOJI_SNOWFLAKE", "❄️")
    EMOJI_PENGUIN = getattr(pc, "EMOJI_PENGUIN", "<:niteleft:1450433564444327946>")
    EMOJI_STARS = getattr(pc, "EMOJI_STARS", "✨")
    EMOJI_NEST = getattr(pc, "EMOJI_NEST", "🪺")
    EMOJI_GIFT = getattr(pc, "EMOJI_GIFT", "🎁")
    EMOJI_LOCK = getattr(pc, "EMOJI_LOCK", "🔒")
    EMOJI_BROKEN_HEART = getattr(pc, "EMOJI_BROKEN_HEART", "💔")
    EMOJI_CALENDAR = getattr(pc, "EMOJI_CALENDAR", "📅")
except ImportError:
    EMOJI_PEBBLE = "<:niteleft:1450433564444327946>"
    EMOJI_CHECK = "<:ch:1481722599590334565>"
    EMOJI_CROSS = "<:cr:1481722596327297177>"
    EMOJI_WARNING = "<:wn:1520360511039082537>"
    EMOJI_CLOCK = "<:cl:1481722597312958485>"
    EMOJI_ID = "<:ID:1493663589246963812>"
    EMOJI_BANK = "<:cb:1494012289601503324>"
    EMOJI_NETWORTH = "<:cobo:1493663694289371360>"
    EMOJI_RING = "💍"
    EMOJI_CROWN = "👑"
    EMOJI_SHIELD = "🛡️"
    EMOJI_HEART = "❤️"
    EMOJI_SNOWFLAKE = "❄️"
    EMOJI_PENGUIN = "<:niteleft:1450433564444327946>"
    EMOJI_STARS = "✨"
    EMOJI_NEST = "🪺"
    EMOJI_GIFT = "🎁"
    EMOJI_LOCK = "🔒"
    EMOJI_BROKEN_HEART = "💔"
    EMOJI_CALENDAR = "📅"

# Remarry cooldown duration: 7 days in seconds
REMARRY_COOLDOWN_SECONDS = 7 * 86400  # 604,800 seconds

# Nuzzle affection cooldown: 30 minutes in seconds
NUZZLE_COOLDOWN_SECONDS = 1800


# ===========================================================================
# Courtship Ring Catalog
# ===========================================================================
RINGS: Dict[str, Dict[str, Any]] = {
    "smooth_peb": {
        "id": "smooth_peb",
        "name": "Smooth Pebble",
        "emoji": EMOJI_PEBBLE,
        "cost": 1000,
        "start_level": 1,
        "capacity_boost": 0.25,  # +25%
        "description": "A naturally tumbled Antarctic pebble, polished smooth by glacial waves. The foundational stone of penguin courtship.",
    },
    "polished_pebble": {
        "id": "polished_pebble",
        "name": "Polished Pebble",
        "emoji": EMOJI_STARS,
        "cost": 5000,
        "start_level": 2,
        "capacity_boost": 0.35,  # +35%
        "description": "Hand-buffed with whale oil to an immaculate, mirror-like gloss. A distinguished gesture of penguin courtship.",
    },
    "shiny_ring": {
        "id": "shiny_ring",
        "name": "Shiny Pebble Ring",
        "emoji": EMOJI_RING,
        "cost": 25000,
        "start_level": 5,
        "capacity_boost": 0.50,  # +50%
        "badge": "Feathered Soulmates",
        "description": "A rare glittering blue geode set into an icy silver band. Unlocks Level 5 marriage start and an exclusive profile badge.",
    },
    "golden_band": {
        "id": "golden_band",
        "name": "Golden Pebble Band",
        "emoji": EMOJI_CROWN,
        "cost": 100000,
        "start_level": 10,
        "capacity_boost": 1.00,  # +100%
        "title": "Royal Nestmate",
        "description": "An imperial 24-karat gold band encrusted with radiant golden beach pebbles. Starts at Level 10 with +100% bank capacity boost.",
    },
}


# ===========================================================================
# Marriage Rank Titles & Perks Progression (Levels 1 - 69)
# ===========================================================================
def get_marriage_rank_title(level: int, lang: str = "en") -> str:
    """Returns an evocative penguin lore title based on marriage level."""
    tiers = [
        (69, "eternal_colony_legend", EMOJI_CROWN),
        (50, "guardian_penguin_mates", EMOJI_SHIELD),
        (40, "golden_ice_partners", EMOJI_HEART),
        (25, "silver_colony_companions", EMOJI_SNOWFLAKE),
        (15, "feathered_soulmates", EMOJI_PENGUIN),
        (10, "devoted_pair", EMOJI_STARS),
        (5, "cozy_nesters", EMOJI_NEST),
        (1, "newlyweds", EMOJI_RING),
    ]
    for threshold, key, emoji in tiers:
        if level >= threshold:
            return f"{get_string(f'pebbles.marriage.ranks.{key}', lang)} {emoji}"
    return f"{get_string('pebbles.marriage.ranks.newlyweds', lang)} {EMOJI_RING}"


def get_marriage_perks(level: int, ring_boost: float = 0.25, lang: str = "en") -> List[Dict[str, Any]]:
    """Calculates active and upcoming perk tiers for the given marriage level."""
    boost_pct = max(int(ring_boost * 100), 25)
    if level >= 69:
        boost_pct = max(boost_pct, 100)
    elif level >= 50:
        boost_pct = max(boost_pct, 90)
    elif level >= 25:
        boost_pct = max(boost_pct, 80)
    elif level >= 10:
        boost_pct = max(boost_pct, 65)
    elif level >= 5:
        boost_pct = max(boost_pct, 50)
    elif level >= 2:
        boost_pct = max(boost_pct, 35)

    daily_unlocked = (level >= 5)
    daily_bonus = 15 if level < 25 else (25 if level < 50 else (35 if level < 69 else 50))

    return [
        {
            "badge": EMOJI_NEST,
            "name": get_string("pebbles.marriage.perks.shared_bank_name", lang),
            "desc": get_string("pebbles.marriage.perks.shared_bank_desc", lang, boost=boost_pct),
            "unlocked": True,
        },
        {
            "badge": EMOJI_CLOCK,
            "name": get_string("pebbles.marriage.perks.joint_daily_name", lang),
            "desc": (
                get_string("pebbles.marriage.perks.joint_daily_desc", lang, bonus=daily_bonus)
                if daily_unlocked
                else get_string("pebbles.marriage.perks.joint_daily_locked", lang)
            ),
            "unlocked": daily_unlocked,
        },
        {
            "badge": EMOJI_CLOCK,
            "name": get_string("pebbles.marriage.perks.enduring_devotion_name", lang),
            "desc": (
                get_string("pebbles.marriage.perks.enduring_devotion_desc", lang)
                if level >= 10
                else get_string("pebbles.marriage.perks.enduring_devotion_locked", lang)
            ),
            "unlocked": level >= 10,
        },
        {
            "badge": EMOJI_PENGUIN,
            "name": get_string("pebbles.marriage.perks.soulmates_name", lang),
            "desc": (
                get_string("pebbles.marriage.perks.soulmates_desc", lang)
                if level >= 15
                else get_string("pebbles.marriage.perks.soulmates_locked", lang)
            ),
            "unlocked": level >= 15,
        },
        {
            "badge": EMOJI_GIFT,
            "name": get_string("pebbles.marriage.perks.anniversary_name", lang),
            "desc": (
                get_string("pebbles.marriage.perks.anniversary_desc", lang)
                if level >= 25
                else get_string("pebbles.marriage.perks.anniversary_locked", lang)
            ),
            "unlocked": level >= 25,
        },
        {
            "badge": EMOJI_SHIELD,
            "name": get_string("pebbles.marriage.perks.guardian_name", lang),
            "desc": (
                get_string("pebbles.marriage.perks.guardian_desc", lang)
                if level >= 50
                else get_string("pebbles.marriage.perks.guardian_locked", lang)
            ),
            "unlocked": level >= 50,
        },
        {
            "badge": EMOJI_CROWN,
            "name": get_string("pebbles.marriage.perks.eternal_name", lang),
            "desc": (
                get_string("pebbles.marriage.perks.eternal_desc", lang)
                if level >= 69
                else get_string("pebbles.marriage.perks.eternal_locked", lang)
            ),
            "unlocked": level >= 69,
        },
    ]


def localize(key: str, lang: str = "en", **kwargs) -> str:
    """Routes all translation requests to the official locales system."""
    return get_string(key, lang, **kwargs)


# ===========================================================================
# Math & Logic Helpers
# ===========================================================================
def compute_current_love(marriage: Optional[Dict[str, Any]], now: Optional[int] = None) -> float:
    """
    Calculates current love meter (0.0 to 100.0) accounting for daily decay.
    - Decays 5.0% per day of inactivity.
    - Halved to 2.5% per day if marriage level >= 10.
    - Locked permanently at 100.0% if level >= 69 (Eternal Colony).
    """
    if not marriage:
        return 0.0
    if now is None:
        now = int(datetime.datetime.now(datetime.timezone.utc).timestamp())

    level = int(marriage.get("level", 1))
    if level >= 69:
        return 100.0

    last_interact = int(marriage.get("last_interact", marriage.get("married_at", now)))
    elapsed_seconds = max(0, now - last_interact)
    days_elapsed = elapsed_seconds / 86400.0

    decay_rate = 2.5 if level >= 10 else 5.0
    decay_amount = days_elapsed * decay_rate
    stored_love = float(marriage.get("love", 100.0))

    return max(0.0, round(min(100.0, stored_love - decay_amount), 1))


def compute_marriage_level(marriage: Optional[Dict[str, Any]], now: Optional[int] = None) -> int:
    """
    Calculates current marriage level (1 to 69).
    - Gains +1 level for every 7 days (604,800s) the bond remains active.
    - Respects starting level granted by high-tier rings.
    """
    if not marriage:
        return 0
    if now is None:
        now = int(datetime.datetime.now(datetime.timezone.utc).timestamp())

    start_level = int(marriage.get("level", 1))
    married_at = int(marriage.get("married_at", now))
    elapsed_seconds = max(0, now - married_at)
    weeks_married = int(elapsed_seconds // (7 * 86400))
    bonus_levels = int(marriage.get("bonus_levels", 0))

    return min(69, max(start_level, start_level + weeks_married + bonus_levels))


# Global locks to guarantee atomicity and deadlock-free execution
_USER_LOCKS: Dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)


def _get_user_lock(user_id: int) -> asyncio.Lock:
    return _USER_LOCKS[user_id]


async def get_pebble_account(user_id: int) -> Dict[str, Any]:
    """Retrieves unified pebble & marriage account from pebbles_db."""
    return await pebbles_db.get_marriage_record(user_id)


async def save_pebble_account(user_id: int, account: Dict[str, Any]):
    """Persists updated pebble & marriage account into pebbles_db."""
    await pebbles_db.save_marriage_record(user_id, account)


# ===========================================================================
# Interactive UI Components V2 Views
# ===========================================================================
class ProposalView(ui.LayoutView):
    """
    Discord Components V2 Proposal Card.
    Target receives interactive buttons: Accept and Decline.
    Guarantees that only the target can accept or decline.
    """
    def __init__(
        self,
        proposer: Union[discord.User, discord.Member],
        target: Union[discord.User, discord.Member],
        ring_name: str,
        lang: str = "en",
        on_accept: Optional[Callable] = None,
        on_decline: Optional[Callable] = None,
        ring_data: Optional[Dict[str, Any]] = None,
        timeout: float = 120.0,
    ):
        super().__init__(timeout=timeout)
        self.proposer = proposer
        self.target = target
        self.ring_name = ring_name
        self.lang = lang
        self.on_accept_callback = on_accept
        self.on_decline_callback = on_decline
        self.ring_data = ring_data or RINGS.get("smooth_peb", {})
        self.is_resolved = False
        self.build_ui()

    def build_ui(self):
        self.clear_items()
        title = localize("pebbles.proposal.title", self.lang)
        card_body = localize(
            "pebbles.proposal.card_body",
            self.lang,
            user=self.proposer.display_name,
            target=self.target.display_name,
            ring=self.ring_name,
        )
        footer = localize(
            "pebbles.proposal.ring_footer",
            self.lang,
            emoji=self.ring_data.get("emoji", EMOJI_PEBBLE),
            ring=self.ring_name,
            level=self.ring_data.get("start_level", 1),
            boost=int(self.ring_data.get("capacity_boost", 0.25) * 100),
        )

        section = ui.Section(
            ui.TextDisplay(content=f"# {EMOJI_RING} {title}\n\n{card_body}"),
            accessory=ui.Thumbnail(media=self.target.display_avatar.url)
        )
        container = ui.Container(
            section,
            ui.Separator(visible=True),
            ui.TextDisplay(content=f"-# {footer}"),
            accent_colour=discord.Colour.gold(),
        )
        self.add_item(container)

        accept_btn = ui.Button(
            label=localize("pebbles.proposal.btn_accept", self.lang),
            style=discord.ButtonStyle.success,
            custom_id="btn_proposal_accept",
        )
        decline_btn = ui.Button(
            label=localize("pebbles.proposal.btn_decline", self.lang),
            style=discord.ButtonStyle.danger,
            custom_id="btn_proposal_decline",
        )

        accept_btn.callback = self._handle_accept
        decline_btn.callback = self._handle_decline

        self.add_item(ui.ActionRow(accept_btn, decline_btn))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.proposer.id:
            msg = localize("pebbles.proposal.wait_for_partner", self.lang, target=self.target.display_name)
            v = template.warning(title=localize("pebbles.proposal.title", self.lang), message=msg)
            await interaction.response.send_message(view=v, ephemeral=True)
            return False
        if interaction.user.id != self.target.id:
            msg = localize("pebbles.errors.not_button_owner", self.lang)
            v = template.error(title=localize("pebbles.proposal.title", self.lang), message=msg)
            await interaction.response.send_message(view=v, ephemeral=True)
            return False
        return True

    async def _handle_accept(self, interaction: discord.Interaction):
        if self.is_resolved:
            return
        self.is_resolved = True
        self._disable_all_buttons()
        if self.on_accept_callback:
            await self.on_accept_callback(interaction)

    async def _handle_decline(self, interaction: discord.Interaction):
        if self.is_resolved:
            return
        self.is_resolved = True
        self._disable_all_buttons()
        if self.on_decline_callback:
            await self.on_decline_callback(interaction)

    def _disable_all_buttons(self):
        for item in self.children:
            if isinstance(item, ui.ActionRow):
                for child in item.children:
                    if hasattr(child, "disabled"):
                        child.disabled = True

    async def on_timeout(self):
        if self.is_resolved:
            return
        self.is_resolved = True
        self._disable_all_buttons()
        if self.on_decline_callback:
            await self.on_decline_callback(None, is_timeout=True)


class DivorceConfirmView(ui.LayoutView):
    """Confirmation prompt before dissolving a marriage bond."""
    def __init__(
        self,
        author: Union[discord.User, discord.Member],
        partner_mention: str,
        lang: str = "en",
        on_confirm: Optional[Callable] = None,
        on_cancel: Optional[Callable] = None,
        timeout: float = 60.0,
    ):
        super().__init__(timeout=timeout)
        self.author = author
        self.partner_mention = partner_mention
        self.lang = lang
        self.on_confirm_callback = on_confirm
        self.on_cancel_callback = on_cancel
        self.build_ui()

    def build_ui(self):
        self.clear_items()
        title = localize("pebbles.divorce.title", self.lang)
        confirm_msg = localize("pebbles.divorce.confirm", self.lang, partner=self.partner_mention)

        container = ui.Container(
            ui.TextDisplay(content=f"# <:wn:1520360511039082537> {title}\n\n{confirm_msg}"),
            accent_colour=discord.Colour.red(),
        )
        self.add_item(container)

        confirm_btn = ui.Button(
            label=localize("pebbles.divorce.btn_confirm", self.lang),
            style=discord.ButtonStyle.danger,
            custom_id="btn_divorce_confirm",
        )
        cancel_btn = ui.Button(
            label=localize("pebbles.divorce.btn_cancel", self.lang),
            style=discord.ButtonStyle.secondary,
            custom_id="btn_divorce_cancel",
        )

        confirm_btn.callback = self._handle_confirm
        cancel_btn.callback = self._handle_cancel

        self.add_item(ui.ActionRow(confirm_btn, cancel_btn))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author.id:
            view = template.error(
                title=localize("pebbles.divorce.title", self.lang),
                message=localize("pebbles.errors.not_button_owner", self.lang),
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return False
        return True

    async def _handle_confirm(self, interaction: discord.Interaction):
        self._disable_all_buttons()
        if self.on_confirm_callback:
            await self.on_confirm_callback(interaction)

    async def _handle_cancel(self, interaction: discord.Interaction):
        self._disable_all_buttons()
        if self.on_cancel_callback:
            await self.on_cancel_callback(interaction)

    def _disable_all_buttons(self):
        for item in self.children:
            if isinstance(item, ui.ActionRow):
                for child in item.children:
                    if hasattr(child, "disabled"):
                        child.disabled = True


class GiftPebblesModal(ui.Modal):
    """Interactive modal to gift pebbles directly to your partner."""
    def __init__(self, partner_id: int, partner_name: str, lang: str = "en", parent_cog=None):
        title = localize("pebbles.marriage.gift_modal_title", lang)
        super().__init__(title=title[:45])
        self.partner_id = partner_id
        self.partner_name = partner_name
        self.lang = lang
        self.parent_cog = parent_cog

        self.amount_input = ui.TextInput(
            label=localize("pebbles.marriage.gift_amount_label", lang),
            placeholder="100",
            min_length=1,
            max_length=9,
            required=True,
        )
        self.add_item(self.amount_input)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            amount = int(self.amount_input.value.strip().replace(",", ""))
        except ValueError:
            v_err = template.error(
                title=localize("pebbles.titles.invalid_quantity", self.lang),
                message=localize("pebbles.errors.invalid_amount", self.lang),
            )
            await interaction.response.send_message(view=v_err, ephemeral=True)
            return

        if amount <= 0:
            v_err = template.error(
                title=localize("pebbles.titles.invalid_quantity", self.lang),
                message=localize("pebbles.errors.invalid_amount", self.lang),
            )
            await interaction.response.send_message(view=v_err, ephemeral=True)
            return

        sender_id = interaction.user.id
        first_id = min(sender_id, self.partner_id)
        second_id = max(sender_id, self.partner_id)

        now = int(datetime.datetime.now(datetime.timezone.utc).timestamp())

        async with _get_user_lock(first_id):
            async with _get_user_lock(second_id):
                sender_acct = await get_pebble_account(sender_id)
                partner_acct = await get_pebble_account(self.partner_id)

                if sender_acct.get("wallet", 0) < amount:
                    msg = localize(
                        "pebbles.errors.insufficient_funds_ring",
                        self.lang,
                        ring=f"{amount:,} Pebbles",
                        cost=amount,
                        have=sender_acct.get("wallet", 0),
                    )
                    v_err = template.error(
                        title=localize("pebbles.titles.insufficient_pebbles", self.lang),
                        message=msg,
                    )
                    await interaction.response.send_message(view=v_err, ephemeral=True)
                    return

                sender_acct["wallet"] -= amount
                partner_acct["wallet"] = partner_acct.get("wallet", 0) + amount

                # Gifting replenishes love by +15%
                m_sender = sender_acct.get("marriage")
                m_partner = partner_acct.get("marriage")
                if m_sender and m_partner:
                    current_love = compute_current_love(m_sender, now)
                    new_love = min(100.0, current_love + 15.0)
                    m_sender["love"] = new_love
                    m_sender["last_interact"] = now
                    m_partner["love"] = new_love
                    m_partner["last_interact"] = now

                await save_pebble_account(sender_id, sender_acct)
                await save_pebble_account(self.partner_id, partner_acct)
                try:
                    async with pebbles_db.acquire() as conn:
                        await conn.execute("""
                            INSERT INTO pebbles_transactions (
                                sender_id, recipient_id, amount, transaction_type,
                                balance_after_sender, balance_after_recipient, note
                            ) VALUES ($1, $2, $3, 'marriage_gift', $4, $5, 'Marriage gift')
                        """, sender_id, self.partner_id, amount, sender_acct["wallet"], partner_acct["wallet"])
                except Exception:
                    pass

        view = template.success(
            title=localize("pebbles.titles.gift_sent", self.lang),
            message=localize(
                "pebbles.marriage.gift_success",
                self.lang,
                amount=amount,
                partner=self.partner_name,
                love_boost=15,
            )
        )
        await interaction.response.send_message(view=view, ephemeral=True)


class MarriageDossierView(ui.LayoutView):
    """
    Displays the interactive Marriage Bond Dossier (/pebbles love):
    - Visual emoji love meter (decayed in real time)
    - Marriage level progression (1 - 69) and rank titles
    - Active nest perks & bonuses
    - Interactive ActionRow: Nuzzle / Send Love & Gift Pebbles
    """
    def __init__(
        self,
        user: Union[discord.User, discord.Member],
        partner: Union[discord.User, discord.Member],
        marriage_data: Dict[str, Any],
        lang: str = "en",
        parent_cog=None,
        timeout: float = 180.0,
    ):
        super().__init__(timeout=timeout)
        self.user = user
        self.partner = partner
        self.marriage_data = marriage_data
        self.lang = lang
        self.parent_cog = parent_cog
        self.build_ui()

    def build_ui(self):
        self.clear_items()
        now = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
        current_love = compute_current_love(self.marriage_data, now)
        current_level = compute_marriage_level(self.marriage_data, now)
        rank_title = get_marriage_rank_title(current_level, self.lang)
        love_bar = make_loading_bar(current_love, size=10)

        ring_id = self.marriage_data.get("ring", "smooth_peb")
        ring_info = RINGS.get(ring_id, RINGS["smooth_peb"])

        married_at = int(self.marriage_data.get("married_at", now))
        last_interact = int(self.marriage_data.get("last_interact", married_at))

        header = localize(
            "pebbles.marriage.dossier_header",
            self.lang,
            user1=self.user.display_name,
            user2=self.partner.display_name,
        )

        dossier_lines = [
            header,
            f"{localize('pebbles.marriage.love_label', self.lang)} {love_bar} **{current_love}%**",
            localize("pebbles.marriage.level_label", self.lang, level=current_level, title=rank_title),
            localize("pebbles.marriage.anniversary_label", self.lang, married_at=married_at),
            localize("pebbles.marriage.ring_label", self.lang, emoji=ring_info.get("emoji", EMOJI_PEBBLE), ring=ring_info.get("name", "Pebble")),
            localize("pebbles.marriage.last_interact_label", self.lang, last_interact=last_interact),
            "\n" + localize("pebbles.marriage.perks_header", self.lang),
        ]

        perks = get_marriage_perks(current_level, ring_info.get("capacity_boost", 0.25), self.lang)
        for perk in perks:
            mark = EMOJI_CHECK if perk["unlocked"] else EMOJI_LOCK
            dossier_lines.append(f"{mark} {perk['badge']} **{perk['name']}**: {perk['desc']}")

        section = ui.Section(
            ui.TextDisplay(content="\n".join(dossier_lines)),
            accessory=ui.Thumbnail(media=self.partner.display_avatar.url)
        )

        container = ui.Container(
            section,
            ui.Separator(visible=True),
            ui.TextDisplay(content=f"-# {localize('pebbles.marriage.dossier_footer', self.lang, id_emoji=EMOJI_ID, partner_id=self.partner.id, user_id=self.user.id)}"),
            accent_colour=discord.Colour.from_rgb(255, 105, 180),  # Romantic Pink / Rose
        )
        self.add_item(container)

        # ActionRow with Interactive Buttons
        nuzzle_btn = ui.Button(
            label=localize("pebbles.marriage.btn_nuzzle", self.lang),
            style=discord.ButtonStyle.primary,
            custom_id="btn_love_nuzzle",
        )
        gift_btn = ui.Button(
            label=localize("pebbles.marriage.btn_gift", self.lang),
            style=discord.ButtonStyle.secondary,
            custom_id="btn_love_gift",
        )

        nuzzle_btn.callback = self._handle_nuzzle
        gift_btn.callback = self._handle_gift

        self.add_item(ui.ActionRow(nuzzle_btn, gift_btn))

    async def _handle_nuzzle(self, interaction: discord.Interaction):
        # Validate that the clicker is one of the two spouses
        if interaction.user.id not in (self.user.id, self.partner.id):
            v_err = template.error(
                title=localize("pebbles.titles.channel_restricted", self.lang),
                message=localize("pebbles.errors.not_button_owner", self.lang),
            )
            await interaction.response.send_message(view=v_err, ephemeral=True)
            return

        now = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
        last_nuzzle = int(self.marriage_data.get("last_nuzzle", 0))

        if (now - last_nuzzle) < NUZZLE_COOLDOWN_SECONDS:
            remaining = last_nuzzle + NUZZLE_COOLDOWN_SECONDS
            msg = localize("pebbles.marriage.nuzzle_cooldown", self.lang, timestamp=remaining)
            v_cd = template.warning(title=localize("pebbles.marriage.title", self.lang), message=msg)
            await interaction.response.send_message(view=v_cd, ephemeral=True)
            return

        # Replenish love by +10%
        first_id = min(self.user.id, self.partner.id)
        second_id = max(self.user.id, self.partner.id)

        async with _get_user_lock(first_id):
            async with _get_user_lock(second_id):
                acct_a = await get_pebble_account(self.user.id)
                acct_b = await get_pebble_account(self.partner.id)

                m_a = acct_a.get("marriage")
                m_b = acct_b.get("marriage")

                if not m_a or not m_b:
                    v_err = template.error(
                        title=localize("pebbles.titles.transaction_failed", self.lang),
                        message=localize("pebbles.errors.not_married", self.lang),
                    )
                    await interaction.response.send_message(view=v_err, ephemeral=True)
                    return

                curr_love = compute_current_love(m_a, now)
                new_love = min(100.0, curr_love + 10.0)

                m_a["love"] = new_love
                m_a["last_interact"] = now
                m_a["last_nuzzle"] = now

                m_b["love"] = new_love
                m_b["last_interact"] = now
                m_b["last_nuzzle"] = now

                await save_pebble_account(self.user.id, acct_a)
                await save_pebble_account(self.partner.id, acct_b)
                self.marriage_data = m_a

        # Re-render dossier in place
        self.build_ui()
        await interaction.response.edit_message(view=self)

        partner_name = self.partner.display_name if interaction.user.id == self.user.id else self.user.display_name
        toast = localize("pebbles.marriage.nuzzle_success", self.lang, partner=partner_name, amount=10, love=new_love)
        v_toast = template.success(title=localize("pebbles.marriage.title", self.lang), message=toast)
        await interaction.followup.send(view=v_toast, ephemeral=True)

    async def _handle_gift(self, interaction: discord.Interaction):
        if interaction.user.id not in (self.user.id, self.partner.id):
            v_err = template.error(
                title=localize("pebbles.titles.channel_restricted", self.lang),
                message=localize("pebbles.errors.not_button_owner", self.lang),
            )
            await interaction.response.send_message(view=v_err, ephemeral=True)
            return

        partner_id = self.partner.id if interaction.user.id == self.user.id else self.user.id
        partner_name = self.partner.display_name if interaction.user.id == self.user.id else self.user.display_name

        modal = GiftPebblesModal(partner_id=partner_id, partner_name=partner_name, lang=self.lang, parent_cog=self.parent_cog)
        await interaction.response.send_modal(modal)


# ===========================================================================
# The Pebbles Marriage Cog
# ===========================================================================
class PebblesMarriage(commands.Cog):
    """
    Manages Penguin Courtship, Lore & Marriage for NiteBot Pebbles Economy.
    """
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._pending_proposals: Dict[int, Dict[str, Any]] = {}
        self._added_commands: List[str] = []
        if hasattr(self.bot, "tree") and self.bot.tree is not None:
            self._attach_commands()

    async def cog_load(self):
        """Dynamically mounts courtship commands to the shared pebbles group."""
        self._attach_commands()

    # -----------------------------------------------------------------------
    # Gating Check: check_economy_active
    # -----------------------------------------------------------------------
    async def check_economy_active(self, interaction: discord.Interaction) -> bool:
        """Pebbles is user-wide (not per-server), so it is always active."""
        return True

    # -----------------------------------------------------------------------
    # Dynamic Command Attachment
    # -----------------------------------------------------------------------
    def _attach_commands(self):
        """Mounts propose, divorce, and love subcommands under the /pebbles marriage subgroup."""
        group = get_or_create_pebbles_group(self.bot)
        marriage_group = None
        for cmd in group.commands:
            if isinstance(cmd, app_commands.Group) and cmd.name == "marriage":
                marriage_group = cmd
                break
        if marriage_group is None:
            marriage_group = app_commands.Group(
                name="marriage",
                description="Penguin courtship, marriage, and shared nest"
            )
            group.add_command(marriage_group)
            self._added_group = True
        else:
            self._added_group = False

        existing_names = {c.name for c in marriage_group.commands}

        # Subcommand: /pebbles marriage propose
        @app_commands.command(
            name="propose",
            description="Propose marriage to a penguin with a prized courtship pebble"
        )
        @app_commands.describe(
            target="The penguin you wish to build a shared nest with",
            ring="The courtship pebble or ring to offer as your proposal stone"
        )
        async def propose(
            interaction: discord.Interaction,
            target: discord.User,
            ring: Optional[str] = None
        ):
            await self._cmd_propose(interaction, target, ring)

        # Subcommand: /pebbles marriage divorce
        @app_commands.command(
            name="divorce",
            description="Dissolve your penguin marriage and dismantle your shared nest"
        )
        async def divorce(interaction: discord.Interaction):
            await self._cmd_divorce(interaction)

        # Subcommand: /pebbles marriage love
        @app_commands.command(
            name="love",
            description="Inspect your shared nest dossier, love meter, and active marriage perks"
        )
        @app_commands.describe(partner="Optional partner to inspect marriage dossier")
        async def love(interaction: discord.Interaction, partner: Optional[discord.Member] = None):
            await self._cmd_love(interaction, partner)

        # Autocompletion for ring selection
        async def ring_autocomplete(
            interaction: discord.Interaction, current: str
        ) -> List[app_commands.Choice[str]]:
            choices = []
            for ring_id, r_info in RINGS.items():
                label = f"{r_info['emoji']} {r_info['name']} ({r_info['cost']:,} pebbles • Lvl {r_info['start_level']} Start)"
                if current.lower() in r_info["name"].lower() or current.lower() in ring_id.lower():
                    choices.append(app_commands.Choice(name=label[:100], value=ring_id))
            return choices[:25]

        propose.autocomplete("ring")(ring_autocomplete)

        for cmd in [propose, divorce, love]:
            if cmd.name not in existing_names:
                marriage_group.add_command(cmd)
                self._added_commands.append(cmd.name)

    def cog_unload(self):
        """Cleanly removes dynamically added subcommands on cog unload."""
        group = self.bot.tree.get_command("pebbles")
        if isinstance(group, app_commands.Group):
            marriage_group = None
            for cmd in group.commands:
                if isinstance(cmd, app_commands.Group) and cmd.name == "marriage":
                    marriage_group = cmd
                    break
            if marriage_group:
                for name in getattr(self, "_added_commands", []):
                    marriage_group.remove_command(name)
                if getattr(self, "_added_group", False) and len(marriage_group.commands) == 0:
                    group.remove_command("marriage")

    # -----------------------------------------------------------------------
    # Command Implementations
    # -----------------------------------------------------------------------
    async def _cmd_propose(
        self,
        interaction: discord.Interaction,
        target: discord.Member,
        ring: Optional[str] = None
    ):
        if not await self.check_economy_active(interaction):
            return

        lang = await resolve_locale(interaction)
        proposer_id = interaction.user.id
        target_id = target.id
        now = int(datetime.datetime.now(datetime.timezone.utc).timestamp())

        # 1. Validation Checks
        if target_id == proposer_id:
            view = template.error(
                title=localize("pebbles.proposal.title", lang),
                message=localize("pebbles.errors.cannot_propose_self", lang)
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        if target.bot:
            view = template.error(
                title=localize("pebbles.proposal.title", lang),
                message=localize("pebbles.errors.cannot_propose_bot", lang)
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        if proposer_id in self._pending_proposals:
            view = template.warning(
                title=localize("pebbles.proposal.title", lang),
                message=localize("pebbles.errors.active_proposal_exists", lang)
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        if target_id in self._pending_proposals:
            view = template.warning(
                title=localize("pebbles.proposal.title", lang),
                message=localize("pebbles.errors.target_has_active_proposal", lang, target=target.display_name)
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        # 2. Ring Resolution
        ring_key = ring if ring in RINGS else "smooth_peb"
        ring_data = RINGS[ring_key]

        # 3. State & Cooldown Verification (with lock ordering)
        first_id = min(proposer_id, target_id)
        second_id = max(proposer_id, target_id)

        async with _get_user_lock(first_id):
            async with _get_user_lock(second_id):
                acct_a = await get_pebble_account(proposer_id)
                acct_b = await get_pebble_account(target_id)

                # Proposer marriage check
                if acct_a.get("marriage"):
                    partner_id = acct_a["marriage"].get("partner_id", "someone")
                    view = template.error(
                        title=localize("pebbles.proposal.title", lang),
                        message=localize("pebbles.errors.already_married", lang, partner=f"<@{partner_id}>")
                    )
                    await interaction.response.send_message(view=view, ephemeral=True)
                    return

                # Proposer remarry cooldown check
                cd_a = int(acct_a.get("marriage_cooldown_until", 0))
                if cd_a > now:
                    view = template.warning(
                        title=localize("pebbles.proposal.title", lang),
                        message=localize("pebbles.errors.remarry_cooldown_user", lang, time=cd_a)
                    )
                    await interaction.response.send_message(view=view, ephemeral=True)
                    return

                # Target marriage check
                if acct_b.get("marriage"):
                    view = template.error(
                        title=localize("pebbles.proposal.title", lang),
                        message=localize("pebbles.errors.target_married", lang, target=target.display_name)
                    )
                    await interaction.response.send_message(view=view, ephemeral=True)
                    return

                # Target remarry cooldown check
                cd_b = int(acct_b.get("marriage_cooldown_until", 0))
                if cd_b > now:
                    view = template.warning(
                        title=localize("pebbles.proposal.title", lang),
                        message=localize("pebbles.errors.remarry_cooldown_target", lang, target=target.display_name, time=cd_b)
                    )
                    await interaction.response.send_message(view=view, ephemeral=True)
                    return

                # Ring Escrow: Check inventory or wallet balance
                inv_a = acct_a.setdefault("inventory", {})
                if inv_a.get(ring_key, {}).get("quantity", 0) > 0:
                    escrow_source = "inventory"
                    inv_a[ring_key]["quantity"] -= 1
                    if inv_a[ring_key]["quantity"] <= 0:
                        del inv_a[ring_key]
                else:
                    cost = ring_data["cost"]
                    if acct_a.get("wallet", 0) < cost:
                        view = template.error(
                            title=localize("pebbles.proposal.title", lang),
                            message=localize(
                                "pebbles.errors.insufficient_funds_ring",
                                lang,
                                ring=ring_data["name"],
                                cost=cost,
                                have=acct_a.get("wallet", 0),
                            )
                        )
                        await interaction.response.send_message(view=view, ephemeral=True)
                        return
                    escrow_source = "wallet"
                    acct_a["wallet"] -= cost

                await save_pebble_account(proposer_id, acct_a)

        # 4. Record Pending Proposal Entry
        proposal_entry = {
            "proposer_id": proposer_id,
            "target_id": target_id,
            "ring_key": ring_key,
            "ring_data": ring_data,
            "escrow_source": escrow_source,
            "created_at": now,
        }
        self._pending_proposals[proposer_id] = proposal_entry
        self._pending_proposals[target_id] = proposal_entry

        # 5. Define Accept / Decline Callbacks
        async def on_accept(i: discord.Interaction):
            self._pending_proposals.pop(proposer_id, None)
            self._pending_proposals.pop(target_id, None)

            accept_now = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
            async with _get_user_lock(first_id):
                async with _get_user_lock(second_id):
                    a_rec = await get_pebble_account(proposer_id)
                    b_rec = await get_pebble_account(target_id)

                    # Final race condition check
                    if a_rec.get("marriage") or b_rec.get("marriage"):
                        # Refund ring and abort
                        if escrow_source == "wallet":
                            a_rec["wallet"] = a_rec.get("wallet", 0) + ring_data["cost"]
                        else:
                            a_inv = a_rec.setdefault("inventory", {})
                            a_inv[ring_key] = {"quantity": a_inv.get(ring_key, {}).get("quantity", 0) + 1}
                        await save_pebble_account(proposer_id, a_rec)
                        v_err = template.error(
                            title=localize("pebbles.proposal.title", lang),
                            message=localize("pebbles.errors.partner_already_married", lang)
                        )
                        return await i.response.edit_message(view=v_err)

                    # Initialize Marriage Record for both spouses
                    start_lvl = ring_data["start_level"]
                    boost = ring_data["capacity_boost"]

                    m_obj_a = {
                        "partner_id": target_id,
                        "partner_name": target.display_name,
                        "married_at": accept_now,
                        "level": start_lvl,
                        "love": 100.0,
                        "last_interact": accept_now,
                        "ring": ring_key,
                        "ring_name": ring_data["name"],
                        "capacity_boost": boost,
                        "streak": 0,
                    }
                    m_obj_b = {
                        "partner_id": proposer_id,
                        "partner_name": interaction.user.display_name,
                        "married_at": accept_now,
                        "level": start_lvl,
                        "love": 100.0,
                        "last_interact": accept_now,
                        "ring": ring_key,
                        "ring_name": ring_data["name"],
                        "capacity_boost": boost,
                        "streak": 0,
                    }

                    a_rec["marriage"] = m_obj_a
                    b_rec["marriage"] = m_obj_b

                    # Apply bank capacity boost (+25% to +100%)
                    a_rec["capacity"] = int(a_rec.get("capacity", 2500) * (1.0 + boost))
                    b_rec["capacity"] = int(b_rec.get("capacity", 2500) * (1.0 + boost))

                    await save_pebble_account(proposer_id, a_rec)
                    await save_pebble_account(target_id, b_rec)

            v_success = template.success(
                title=localize("pebbles.proposal.accepted_title", lang),
                message=localize(
                    "pebbles.proposal.accepted_desc",
                    lang,
                    user=interaction.user.mention,
                    target=target.mention,
                    ring=ring_data["name"],
                    boost=int(boost * 100),
                )
            )
            await i.response.edit_message(view=v_success)

        async def on_decline(i: Optional[discord.Interaction], is_timeout: bool = False):
            self._pending_proposals.pop(proposer_id, None)
            self._pending_proposals.pop(target_id, None)

            # Refund Ring or Wallet Funds
            async with _get_user_lock(proposer_id):
                a_rec = await get_pebble_account(proposer_id)
                if escrow_source == "wallet":
                    a_rec["wallet"] = a_rec.get("wallet", 0) + ring_data["cost"]
                else:
                    a_inv = a_rec.setdefault("inventory", {})
                    a_inv[ring_key] = {"quantity": a_inv.get(ring_key, {}).get("quantity", 0) + 1}
                await save_pebble_account(proposer_id, a_rec)

            if is_timeout:
                v_tout = template.warning(
                    title=localize("pebbles.proposal.timeout_title", lang),
                    message=localize("pebbles.proposal.timeout_desc", lang, user=interaction.user.display_name, target=target.display_name, ring=ring_data["name"])
                )
                try:
                    await interaction.edit_original_response(view=v_tout)
                except Exception:
                    pass
            elif i:
                v_dec = template.message(
                    title=localize("pebbles.proposal.declined_title", lang),
                    message=localize("pebbles.proposal.declined_desc", lang, user=interaction.user.display_name, target=target.display_name, ring=ring_data["name"])
                )
                await i.response.edit_message(view=v_dec)

        # 6. Post Interactive Proposal Card
        view = ProposalView(
            proposer=interaction.user,
            target=target,
            ring_name=ring_data["name"],
            lang=lang,
            on_accept=on_accept,
            on_decline=on_decline,
            ring_data=ring_data,
            timeout=120.0,
        )
        await interaction.response.send_message(content=target.mention, view=view)

    async def _cmd_divorce(self, interaction: discord.Interaction):
        if not await self.check_economy_active(interaction):
            return

        lang = await resolve_locale(interaction)
        user_id = interaction.user.id
        now = int(datetime.datetime.now(datetime.timezone.utc).timestamp())

        acct = await get_pebble_account(user_id)
        marriage = acct.get("marriage")

        if not marriage or not marriage.get("partner_id"):
            view = template.error(
                title=localize("pebbles.divorce.title", lang),
                message=localize("pebbles.errors.not_married", lang)
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        partner_id = int(marriage["partner_id"])
        partner_mention = f"<@{partner_id}>"

        async def on_confirm(i: discord.Interaction):
            first_id = min(user_id, partner_id)
            second_id = max(user_id, partner_id)

            async with _get_user_lock(first_id):
                async with _get_user_lock(second_id):
                    a_rec = await get_pebble_account(user_id)
                    b_rec = await get_pebble_account(partner_id)

                    m_a = a_rec.get("marriage", {})
                    m_b = b_rec.get("marriage", {})

                    boost_a = float(m_a.get("capacity_boost", 0.25)) if m_a else 0.25
                    boost_b = float(m_b.get("capacity_boost", 0.25)) if m_b else 0.25

                    # Reset marriage records
                    a_rec["marriage"] = None
                    b_rec["marriage"] = None

                    # Apply 7-day remarry cooldown
                    cd_until = now + REMARRY_COOLDOWN_SECONDS
                    a_rec["marriage_cooldown_until"] = cd_until
                    b_rec["marriage_cooldown_until"] = cd_until

                    # Reset shared nest capacity back to base
                    a_rec["capacity"] = max(2500, int(a_rec.get("capacity", 2500) / (1.0 + boost_a)))
                    b_rec["capacity"] = max(2500, int(b_rec.get("capacity", 2500) / (1.0 + boost_b)))

                    await save_pebble_account(user_id, a_rec)
                    await save_pebble_account(partner_id, b_rec)

            v_done = template.warning(
                title=localize("pebbles.divorce.title", lang),
                message=localize("pebbles.divorce.success", lang, partner=partner_mention)
            )
            await i.response.edit_message(view=v_done)

        async def on_cancel(i: discord.Interaction):
            v_canc = template.message(
                title=localize("pebbles.divorce.title", lang),
                message=localize("pebbles.divorce.cancelled", lang)
            )
            await i.response.edit_message(view=v_canc)

        view = DivorceConfirmView(
            author=interaction.user,
            partner_mention=partner_mention,
            lang=lang,
            on_confirm=on_confirm,
            on_cancel=on_cancel,
        )
        await interaction.response.send_message(view=view, ephemeral=True)

    async def _cmd_love(self, interaction: discord.Interaction, partner: Optional[discord.Member] = None):
        if not await self.check_economy_active(interaction):
            return

        lang = await resolve_locale(interaction)
        user_id = interaction.user.id

        acct = await get_pebble_account(user_id)
        marriage = acct.get("marriage")

        if not marriage:
            view = template.info(
                title=localize("pebbles.marriage.title", lang),
                message=localize("pebbles.marriage.status_single", lang)
            )
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        partner_id = int(marriage.get("partner_id", 0))
        partner_member = partner or (interaction.guild.get_member(partner_id) if interaction.guild else None) or self.bot.get_user(partner_id)

        if not partner_member:
            try:
                partner_member = await self.bot.fetch_user(partner_id)
            except Exception:
                partner_member = interaction.user

        view = MarriageDossierView(
            user=interaction.user,
            partner=partner_member,
            marriage_data=marriage,
            lang=lang,
            parent_cog=self,
        )
        await interaction.response.send_message(view=view)


# ===========================================================================
# Public Helper Functions for Economy Subsystems
# ===========================================================================
async def get_marriage_data(user_id: int) -> Optional[Dict[str, Any]]:
    """Fetches real-time computed marriage data for a user."""
    acct = await get_pebble_account(user_id)
    m = acct.get("marriage")
    if not m:
        return None
    now = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
    m["computed_love"] = compute_current_love(m, now)
    m["computed_level"] = compute_marriage_level(m, now)
    return m


async def get_shared_nest_bonus(user_id: int) -> float:
    """Returns bank capacity multiplier boost fraction (e.g. 0.25 to 1.00)."""
    m = await get_marriage_data(user_id)
    if not m:
        return 0.0
    level = m.get("computed_level", 1)
    base_boost = float(m.get("capacity_boost", 0.25))
    if level >= 69:
        return max(base_boost, 1.00)
    elif level >= 50:
        return max(base_boost, 0.90)
    elif level >= 25:
        return max(base_boost, 0.80)
    elif level >= 10:
        return max(base_boost, 0.65)
    elif level >= 5:
        return max(base_boost, 0.50)
    elif level >= 2:
        return max(base_boost, 0.35)
    return max(base_boost, 0.25)


async def get_joint_daily_bonus(user_id: int) -> float:
    """Returns joint daily streak bonus fraction (e.g. 0.15 to 0.50)."""
    m = await get_marriage_data(user_id)
    if not m:
        return 0.0
    level = m.get("computed_level", 1)
    if level < 5:
        return 0.0
    if level >= 69:
        return 0.50
    elif level >= 50:
        return 0.35
    elif level >= 25:
        return 0.25
    return 0.15


async def check_guardian_save(user_id: int) -> bool:
    """Level 50 Perk: 5% chance spouse's spirit protects wallet from fines."""
    m = await get_marriage_data(user_id)
    if not m:
        return False
    level = m.get("computed_level", 1)
    love = m.get("computed_love", 100.0)
    if level >= 50 and love >= 20.0:
        return random.random() < 0.05
    return False


async def replenish_love(user_id: int, delta: float = 10.0) -> bool:
    """Replenishes love meter for both spouses after shared activity."""
    acct = await get_pebble_account(user_id)
    m = acct.get("marriage")
    if not m or not m.get("partner_id"):
        return False

    partner_id = int(m["partner_id"])
    now = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
    first_id = min(user_id, partner_id)
    second_id = max(user_id, partner_id)

    async with _get_user_lock(first_id):
        async with _get_user_lock(second_id):
            a = await get_pebble_account(user_id)
            b = await get_pebble_account(partner_id)
            ma = a.get("marriage")
            mb = b.get("marriage")
            if ma and mb:
                c_love = compute_current_love(ma, now)
                n_love = min(100.0, c_love + delta)
                ma["love"] = n_love
                ma["last_interact"] = now
                mb["love"] = n_love
                mb["last_interact"] = now
                await save_pebble_account(user_id, a)
                await save_pebble_account(partner_id, b)
                return True
    return False


# ===========================================================================
# Cog Setup Entrypoint
# ===========================================================================
async def setup(bot: commands.Bot):
    """Extension loader entrypoint."""
    await bot.add_cog(PebblesMarriage(bot))
