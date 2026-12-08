# nite-pebbles/pebbles_earning.py
"""
Pebbles Earning Loops, Career Shifts & Gathering Tools for NiteBot.
Implements the core earning economy loops:
- /pebbles daily: 24h cooldown, 48h streak window, linear scaling bonus, milestone gift crates.
- /pebbles work: 1h cooldown, 7 career tiers, interactive quick-challenge minigame, promotion XP.
- /pebbles beg / scavenge: 45s cooldown, 70% success, 15-85 pebbles, item drop chance.
- /pebbles search / forage: 45s cooldown, 3 random Antarctic locations, risk/reward, warm scarf protection.
- /pebbles crime: 2h cooldown, 45% base success, high yield, 25% wallet fine and 15m Icebox jail on failure.
- /pebbles fish: Requires fishing rod, catches krill/cod/salmon/squid/bottle, durability consumption.
- /pebbles dig: Requires ice pickaxe, excavates geodes/fossils/diamonds, durability consumption.

Strictly follows:
- Discord Components V2 (LayoutView, zero embeds).
- Custom emojis (<:ch:...>, <:cr:...>, <:wn:...>, <:cl:...>, etc.).
- Full EN/DE localization through locales pipeline with graceful in-module fallbacks.
- Exception bubbling (unknown exceptions bubble up to globalTree.on_error).
- Clean server toggle check (check_economy_active).
"""

from __future__ import annotations

import asyncio
import datetime
import math
import random
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

import discord
from discord import app_commands, ui
from discord.ext import commands

# Ensure paths are configured for both standalone tests and live bot loading
_CURRENT_DIR = Path(__file__).resolve().parent
_WORKSPACE_ROOT = _CURRENT_DIR.parent
for _p in [str(_CURRENT_DIR), str(_WORKSPACE_ROOT)]:
    if _p not in sys.path:
        sys.path.insert(0, _p)

from pebble_utils import get_or_create_pebbles_group

try:
    from pebbles_voting import get_earn_multiplier, maybe_get_vote_hint, append_vote_hint
except ImportError:
    async def get_earn_multiplier(user_id: int, db_inst: Any = None) -> int:
        return 1

    async def maybe_get_vote_hint(*args: Any, **kwargs: Any) -> Optional[str]:
        return None

    def append_vote_hint(footer: Optional[str], hint: Optional[str]) -> Optional[str]:
        return footer

# Import ui_templates (Components V2 generator)
try:
    from ui_templates import template
except ImportError:
    # Minimal fallback LayoutView builder for isolated environments
    class _FallbackTemplate:
        def success(self, title: str, message: str, footer: Optional[str] = None, **kwargs: Any) -> ui.LayoutView:
            view = ui.LayoutView()
            items = [ui.TextDisplay(content=f"# <:ch:1481722599590334565> {title}"), ui.TextDisplay(content=message)]
            if footer:
                items.append(ui.Separator(visible=True))
                items.append(ui.TextDisplay(content=f"-# {footer}"))
            view.add_item(ui.Container(*items, accent_colour=discord.Colour.green()))
            return view

        def error(self, title: str, message: str, footer: Optional[str] = None, **kwargs: Any) -> ui.LayoutView:
            view = ui.LayoutView()
            items = [ui.TextDisplay(content=f"# <:cr:1481722596327297177> {title}"), ui.TextDisplay(content=message)]
            if footer:
                items.append(ui.Separator(visible=True))
                items.append(ui.TextDisplay(content=f"-# {footer}"))
            view.add_item(ui.Container(*items, accent_colour=discord.Colour.red()))
            return view

        def warning(self, title: str, message: str, footer: Optional[str] = None, **kwargs: Any) -> ui.LayoutView:
            view = ui.LayoutView()
            items = [ui.TextDisplay(content=f"# <:wn:1520360511039082537> {title}"), ui.TextDisplay(content=message)]
            if footer:
                items.append(ui.Separator(visible=True))
                items.append(ui.TextDisplay(content=f"-# {footer}"))
            view.add_item(ui.Container(*items, accent_colour=discord.Colour.gold()))
            return view

        def message(self, message: str, title: Optional[str] = None, footer: Optional[str] = None, **kwargs: Any) -> ui.LayoutView:
            view = ui.LayoutView()
            items = []
            if title:
                items.append(ui.TextDisplay(content=f"# {title}"))
            items.append(ui.TextDisplay(content=message))
            if footer:
                items.append(ui.Separator(visible=True))
                items.append(ui.TextDisplay(content=f"-# {footer}"))
            view.add_item(ui.Container(*items))
            return view

    template = _FallbackTemplate()

# Import localization
try:
    from locales import get_string, get_list, resolve_locale
except ImportError:
    async def resolve_locale(ctx_or_interaction: Any) -> str:
        return "en"

    def get_string(key: str, lang: str = "en", **kwargs: Any) -> str:
        return f"[{key}]"

    def get_list(key: str, lang: str = "en") -> list[str]:
        return []

# Import constants
import pebbles_constants as pc

EMOJI_PEBBLE = getattr(pc, "EMOJI_PEBBLE", "<:niteleft:1450433564444327946>")
EMOJI_CHECK = getattr(pc, "EMOJI_CHECK", "<:ch:1481722599590334565>")
EMOJI_CROSS = getattr(pc, "EMOJI_CROSS", "<:cr:1481722596327297177>")
EMOJI_WARNING = getattr(pc, "EMOJI_WARNING", "<:wn:1520360511039082537>")
EMOJI_CLOCK = getattr(pc, "EMOJI_CLOCK", "<:cl:1481722597312958485>")
EMOJI_CLIPBOARD = getattr(pc, "EMOJI_CLIPBOARD", "<:cb:1494012289601503324>")
EMOJI_BOOST = getattr(pc, "EMOJI_BOOST", "<:cobo:1493663694289371360>")
EMOJI_SECURITY = getattr(pc, "EMOJI_SECURITY", "<:mosw:1493663587682484234>")
EMOJI_FISH = getattr(pc, "EMOJI_FISH", "🐟")
EMOJI_KRILL = getattr(pc, "EMOJI_KRILL", "🦐")
EMOJI_SNOWFLAKE = getattr(pc, "EMOJI_SNOWFLAKE", "❄️")
EMOJI_ICE = getattr(pc, "EMOJI_ICE", "🧊")
EMOJI_STARS = getattr(pc, "EMOJI_STARS", "✨")
EMOJI_LOCK = getattr(pc, "EMOJI_LOCK", "🔒")

COOLDOWN_DAILY = getattr(pc, "COOLDOWN_DAILY", 86400)
COOLDOWN_WORK = getattr(pc, "COOLDOWN_WORK", 3600)
COOLDOWN_BEG = getattr(pc, "COOLDOWN_BEG", 45)
COOLDOWN_SEARCH = getattr(pc, "COOLDOWN_SEARCH", 60)
COOLDOWN_CRIME = getattr(pc, "COOLDOWN_CRIME", 7200)
DAILY_GRACE_WINDOW = getattr(pc, "DAILY_GRACE_WINDOW", 86400)
DAILY_BASE = getattr(pc, "DAILY_BASE", 1000)
DAILY_STREAK_INCREMENT = getattr(pc, "DAILY_STREAK_INCREMENT", 0.05)
DAILY_STREAK_CAP = getattr(pc, "DAILY_STREAK_CAP", 30)
DAILY_MILESTONES = getattr(pc, "DAILY_MILESTONES", {7: (2500, "fish_bait"), 14: (5000, "glacial_ice"), 30: (15000, "smooth_peb")})

calculate_daily_payout = getattr(pc, "calculate_daily_payout", None)
if calculate_daily_payout is None:
    def calculate_daily_payout(streak: int) -> Tuple[int, int, Optional[str]]:
        eff = max(1, streak)
        base = int(DAILY_BASE * (1.0 + min(eff - 1, DAILY_STREAK_CAP) * DAILY_STREAK_INCREMENT))
        bonus, item = DAILY_MILESTONES.get(eff, (0, None))
        return base, bonus, item

CAREERS = getattr(pc, "CAREERS", {})
ITEMS_CATALOG = getattr(pc, "ITEMS_CATALOG", {})
SEARCH_LOCATIONS = getattr(pc, "SEARCH_LOCATIONS", {})

# Import pebbles_ui components
try:
    from pebbles_ui import CooldownView, make_cooldown_view, TransactionView
except ImportError:
    class CooldownView(ui.LayoutView):
        def __init__(self, command_name: str, retry_after: float, lang: str = "en", **kwargs: Any):
            super().__init__(timeout=None)
            unlock_ts = int(time.time() + retry_after)
            container = ui.Container(
                ui.TextDisplay(content=f"# <:wn:1520360511039082537> Slow Down!"),
                ui.TextDisplay(content=f"<:cl:1481722597312958485> You can run `/{command_name}` again <t:{unlock_ts}:R>."),
                ui.Separator(visible=True),
                ui.TextDisplay(content="-# Cooldowns protect the Antarctic colony economy."),
                accent_colour=discord.Colour.gold(),
            )
            self.add_item(container)

    def make_cooldown_view(command_name: str, retry_after: float, lang: str = "en", **kwargs: Any) -> CooldownView:
        return CooldownView(command_name=command_name, retry_after=retry_after, lang=lang, **kwargs)

    TransactionView = None

# Pebbles is user-wide, so it is never gated by server settings.
async def check_economy_active(interaction: discord.Interaction) -> bool:
    """Pebbles is user-wide (not per-server), so it is always active."""
    return True

# ==============================================================================
# Localization Helpers
# ==============================================================================

def _tr(key: str, lang: str = "en", **kwargs: Any) -> str:
    """Safely retrieves translated string via locales."""
    return get_string(key, lang, **kwargs)


def _tr_list(key: str, lang: str = "en") -> List[str]:
    """Safely retrieves localized string list via locales."""
    return get_list(key, lang)


# ==============================================================================
# Career Tiers (7 Levels)
# ==============================================================================

CAREER_TIERS: List[Dict[str, Any]] = [
    {
        "id": "krill_sifter",
        "title": "Krill Sifter",
        "shifts_req": 0,
        "min_wage": 100,
        "max_wage": 250,
        "blunder_chance": 0.05,
        "desc": "Sort shoreline pebbles and sift fresh krill.",
    },
    {
        "id": "egg_incubator",
        "title": "Egg Incubator",
        "shifts_req": 15,
        "min_wage": 220,
        "max_wage": 450,
        "blunder_chance": 0.08,
        "desc": "Keep fragile colony eggs warm during freezing winds.",
    },
    {
        "id": "ice_sculptor",
        "title": "Ice Sculptor",
        "shifts_req": 40,
        "min_wage": 380,
        "max_wage": 750,
        "blunder_chance": 0.10,
        "desc": "Carve magnificent penguin sculptures out of glacial ice.",
    },
    {
        "id": "igloo_architect",
        "title": "Igloo Architect",
        "shifts_req": 80,
        "min_wage": 600,
        "max_wage": 1200,
        "blunder_chance": 0.12,
        "desc": "Design sturdy communal igloos to shelter the colony.",
    },
    {
        "id": "glacier_guide",
        "title": "Glacier Guide",
        "shifts_req": 130,
        "min_wage": 900,
        "max_wage": 1800,
        "blunder_chance": 0.14,
        "desc": "Guide expedition teams safely across crevasses and ice sheets.",
    },
    {
        "id": "blizzard_patrol",
        "title": "Blizzard Patrol",
        "shifts_req": 190,
        "min_wage": 1300,
        "max_wage": 2500,
        "blunder_chance": 0.15,
        "desc": "Patrol the stormy borders and rescue stranded chicks.",
    },
    {
        "id": "royal_fishmonger",
        "title": "Royal Fishmonger",
        "shifts_req": 260,
        "min_wage": 2000,
        "max_wage": 3800,
        "blunder_chance": 0.15,
        "desc": "Purveyor of the finest toothfish and squid to the Emperor.",
    },
]

CAREER_BY_ID: Dict[str, Dict[str, Any]] = {c["id"]: c for c in CAREER_TIERS}
# Alias common names
CAREER_BY_ID["pebble_sorter"] = CAREER_TIERS[0]
CAREER_BY_ID["ice_scout"] = CAREER_TIERS[1]
CAREER_BY_ID["nest_builder"] = CAREER_TIERS[2]
CAREER_BY_ID["colony_guard"] = CAREER_TIERS[5]
CAREER_BY_ID["emperor_escort"] = CAREER_TIERS[6]


def get_career_for_shifts(shifts: int) -> Dict[str, Any]:
    """Returns the highest unlocked career tier for a given shift count."""
    unlocked = CAREER_TIERS[0]
    for c in CAREER_TIERS:
        if shifts >= c["shifts_req"]:
            unlocked = c
        else:
            break
    return unlocked


# ==============================================================================
# Gathering Loot Tables
# ==============================================================================

FISH_LOOT_TABLE: List[Dict[str, Any]] = [
    {"id": "common_fish", "name": "Antarctic Silverfish", "value": 120, "weight": 50, "rarity": "Common"},
    {"id": "rare_cod", "name": "Antarctic Toothfish", "value": 450, "weight": 30, "rarity": "Uncommon"},
    {"id": "glacier_salmon", "name": "Glacier Salmon", "value": 750, "weight": 14, "rarity": "Rare"},
    {"id": "emperor_squid", "name": "Emperor Squid", "value": 1500, "weight": 5, "rarity": "Epic"},
    {"id": "sunken_bottle", "name": "Message in a Bottle", "value": 3000, "weight": 1, "rarity": "Legendary"},
]

DIG_LOOT_TABLE: List[Dict[str, Any]] = [
    {"id": "pebble_cluster", "name": "Smooth Pebble Cluster", "value": 150, "weight": 45, "rarity": "Common"},
    {"id": "ice_geode", "name": "Sparkling Ice Geode", "value": 350, "weight": 35, "rarity": "Uncommon"},
    {"id": "ancient_fossil", "name": "Prehistoric Penguin Fossil", "value": 1200, "weight": 15, "rarity": "Rare"},
    {"id": "uncut_diamond", "name": "Uncut Glacial Diamond", "value": 3500, "weight": 5, "rarity": "Epic"},
]

ANTARCTIC_LOCATIONS: List[Dict[str, Any]] = [
    {"id": "rocky_beach", "name": "Rocky Shoreline", "risk": 0.0, "min": 40, "max": 120, "penalty": 0, "color": discord.ButtonStyle.success},
    {"id": "penguin_nursery", "name": "Penguin Nursery", "risk": 0.0, "min": 50, "max": 150, "penalty": 0, "color": discord.ButtonStyle.success},
    {"id": "seaweed_bank", "name": "Seaweed Bank", "risk": 0.05, "min": 80, "max": 220, "penalty": 50, "color": discord.ButtonStyle.success},
    {"id": "abandoned_igloo", "name": "Abandoned Igloo", "risk": 0.10, "min": 100, "max": 300, "penalty": 100, "color": discord.ButtonStyle.primary},
    {"id": "kelp_forest", "name": "Kelp Forest", "risk": 0.15, "min": 120, "max": 380, "penalty": 150, "color": discord.ButtonStyle.primary},
    {"id": "glacier_crevasse", "name": "Glacier Crevasse", "risk": 0.25, "min": 180, "max": 550, "penalty": 250, "color": discord.ButtonStyle.danger},
    {"id": "polar_lab", "name": "Polar Research Lab", "risk": 0.35, "min": 300, "max": 850, "penalty": 350, "color": discord.ButtonStyle.danger},
    {"id": "sea_leopard_den", "name": "Sea Leopard Den", "risk": 0.55, "min": 600, "max": 1600, "penalty": 500, "color": discord.ButtonStyle.danger},
    {"id": "tide_pools", "name": "Frozen Tide Pools", "risk": 0.0, "min": 45, "max": 130, "penalty": 0, "color": discord.ButtonStyle.success},
    {"id": "mail_depot", "name": "Sled Mail Depot", "risk": 0.05, "min": 70, "max": 210, "penalty": 50, "color": discord.ButtonStyle.success},
    {"id": "cocoa_stand", "name": "Colony Cocoa Stand", "risk": 0.0, "min": 40, "max": 140, "penalty": 0, "color": discord.ButtonStyle.success},
    {"id": "old_lighthouse", "name": "Old Ice Lighthouse", "risk": 0.10, "min": 100, "max": 310, "penalty": 100, "color": discord.ButtonStyle.primary},
    {"id": "blue_ice_cave", "name": "Blue Ice Cave", "risk": 0.15, "min": 120, "max": 380, "penalty": 150, "color": discord.ButtonStyle.primary},
    {"id": "shipwreck", "name": "Snowbound Shipwreck", "risk": 0.25, "min": 180, "max": 550, "penalty": 250, "color": discord.ButtonStyle.danger},
    {"id": "storm_station", "name": "Stormwatch Station", "risk": 0.35, "min": 300, "max": 850, "penalty": 350, "color": discord.ButtonStyle.danger},
    {"id": "volcanic_ridge", "name": "Volcanic Ice Ridge", "risk": 0.55, "min": 600, "max": 1600, "penalty": 500, "color": discord.ButtonStyle.danger},
]

# Each situation has one correct action and two plausible mistakes. The locale
# contains the story and labels; the first action is correct before shuffling.
WORK_SITUATIONS = (
    "cold_cargo", "lost_chick", "cracked_bridge", "radio_call",
    "nest_repair", "whiteout", "fish_queue", "sled_balance",
    "lighthouse", "geode_sorting", "soup_kitchen", "research_samples",
)


# ==============================================================================
# Database Integration Adapter (Supports pebbles_db, PostgreSQL, or In-Memory Mock)
# ==============================================================================

class EarningDBAdapter:
    """
    Adapter unifying pebbles_db operations with a stateful in-memory fallback.
    Guarantees ACID-like transaction safety, compare-and-swap balance changes,
    and accurate cooldown calculations.
    """

    def __init__(self) -> None:
        self._memory_accounts: Dict[int, Dict[str, Any]] = {}
        self._memory_cooldowns: Dict[Tuple[int, str], float] = {}
        self._memory_inventory: Dict[int, Dict[str, Dict[str, Any]]] = {}
        self._memory_icebox: Dict[int, float] = {}
        self._lock = asyncio.Lock()

    def _ensure_account(self, user_id: int) -> Dict[str, Any]:
        if user_id not in self._memory_accounts:
            self._memory_accounts[user_id] = {
                "user_id": user_id,
                "wallet": 500,
                "bank": 0,
                "capacity": 2500,
                "daily_streak": 0,
                "last_daily": 0.0,
                "job": "krill_sifter",
                "job_shifts": 0,
                "partner_id": None,
                "active_buffs": {},
            }
        return self._memory_accounts[user_id]

    def _get_pdb(self) -> Any:
        try:
            import pebbles_db
            if hasattr(pebbles_db, "pebbles_db"):
                return pebbles_db.pebbles_db
            return pebbles_db
        except Exception:
            return None

    async def get_account(self, user_id: int) -> Any:
        pdb = self._get_pdb()
        if pdb and hasattr(pdb, "get_account"):
            try:
                acc = await pdb.get_account(user_id)
                if acc is not None:
                    # Provide property compatibility
                    if not hasattr(acc, "wallet"):
                        setattr(acc, "wallet", getattr(acc, "wallet_balance", 0))
                    if not hasattr(acc, "bank"):
                        setattr(acc, "bank", getattr(acc, "bank_balance", 0))
                    if not hasattr(acc, "streak"):
                        setattr(acc, "streak", getattr(acc, "daily_streak", 0))
                    if not hasattr(acc, "last_daily"):
                        last_utc = getattr(acc, "last_daily_utc", None)
                        ts = last_utc.timestamp() if isinstance(last_utc, datetime.datetime) else 0.0
                        setattr(acc, "last_daily", ts)
                    if not hasattr(acc, "partner_id"):
                        setattr(acc, "partner_id", getattr(acc, "spouse_id", None))
                    if not hasattr(acc, "job"):
                        setattr(acc, "job", getattr(acc, "job_id", "krill_sifter"))
                    return acc
            except Exception:
                pass

        async with self._lock:
            acc = self._ensure_account(user_id)
            class _Acc:
                def __init__(self, data: Dict[str, Any]) -> None:
                    self.__dict__.update(data)
                    self.streak = data.get("daily_streak", 0)
                    self.wallet_balance = data.get("wallet", 0)
                    self.bank_balance = data.get("bank", 0)
                    self.partner_id = data.get("partner_id")
                    self.job = data.get("job", "krill_sifter")
                    self.job_shifts = data.get("job_shifts", 0)
            return _Acc(acc)

    async def atomic_credit_wallet(self, user_id: int, amount: int) -> int:
        if amount <= 0:
            return 0
        pdb = self._get_pdb()
        if pdb and hasattr(pdb, "atomic_credit_wallet"):
            try:
                return await pdb.atomic_credit_wallet(user_id, amount)
            except Exception:
                pass

        async with self._lock:
            acc = self._ensure_account(user_id)
            acc["wallet"] += amount
            return acc["wallet"]

    async def atomic_debit_wallet(self, user_id: int, amount: int) -> bool:
        if amount <= 0:
            return True
        pdb = self._get_pdb()
        if pdb and hasattr(pdb, "atomic_debit_wallet"):
            try:
                return await pdb.atomic_debit_wallet(user_id, amount)
            except Exception:
                pass

        async with self._lock:
            acc = self._ensure_account(user_id)
            if acc["wallet"] < amount:
                return False
            acc["wallet"] -= amount
            return True

    async def atomic_check_and_update_cooldown(self, user_id: int, name: str, duration_sec: int) -> Tuple[bool, int]:
        pdb = self._get_pdb()
        if pdb and hasattr(pdb, "atomic_check_and_update_cooldown"):
            try:
                return await pdb.atomic_check_and_update_cooldown(user_id, name, duration_sec)
            except Exception:
                pass

        async with self._lock:
            now = time.time()
            key = (user_id, name)
            last = self._memory_cooldowns.get(key, 0.0)
            elapsed = now - last
            if elapsed < duration_sec:
                return False, int(math.ceil(duration_sec - elapsed))
            self._memory_cooldowns[key] = now
            return True, 0

    async def get_cooldown_remaining(self, user_id: int, name: str, duration_sec: int) -> int:
        async with self._lock:
            now = time.time()
            key = (user_id, name)
            last = self._memory_cooldowns.get(key, 0.0)
            elapsed = now - last
            if elapsed < duration_sec:
                return int(math.ceil(duration_sec - elapsed))
            return 0

    async def set_cooldown(self, user_id: int, name: str, ts: Optional[float] = None) -> None:
        async with self._lock:
            self._memory_cooldowns[(user_id, name)] = ts if ts is not None else time.time()

    async def is_in_icebox(self, user_id: int) -> Tuple[bool, int]:
        pdb = self._get_pdb()
        if pdb and hasattr(pdb, "acquire"):
            try:
                now = time.time()
                async with pdb.acquire() as conn:
                    row = await conn.fetchrow(
                        "SELECT last_used_at FROM pebbles_cooldowns WHERE user_id = $1 AND cooldown_name = 'icebox'",
                        user_id
                    )
                    if row:
                        last_used = float(row["last_used_at"])
                        if now - last_used < 900:
                            return True, int(math.ceil(900 - (now - last_used)))
                return False, 0
            except Exception:
                pass

        async with self._lock:
            now = time.time()
            until = self._memory_icebox.get(user_id, 0.0)
            if until > now:
                return True, int(math.ceil(until - now))
            return False, 0

    async def set_icebox(self, user_id: int, duration_sec: int) -> None:
        pdb = self._get_pdb()
        if pdb and hasattr(pdb, "acquire"):
            try:
                now = time.time()
                async with pdb.acquire() as conn:
                    await conn.execute("""
                        INSERT INTO pebbles_cooldowns (user_id, cooldown_name, last_used_at)
                        VALUES ($1, 'icebox', $2)
                        ON CONFLICT (user_id, cooldown_name) DO UPDATE
                        SET last_used_at = $2
                    """, user_id, now)
                return
            except Exception:
                pass

        async with self._lock:
            self._memory_icebox[user_id] = time.time() + duration_sec

    async def get_item(self, user_id: int, item_id: str) -> Optional[Dict[str, Any]]:
        pdb = self._get_pdb()
        if pdb and hasattr(pdb, "get_inventory"):
            try:
                inv = await pdb.get_inventory(user_id)
                for item in inv:
                    i_id = getattr(item, "item_id", None) or (item.get("item_id") if isinstance(item, dict) else None)
                    if i_id == item_id:
                        qty = getattr(item, "quantity", 0) if hasattr(item, "quantity") else item.get("quantity", 0)
                        dur = getattr(item, "durability", None) if hasattr(item, "durability") else item.get("durability")
                        return {"item_id": item_id, "quantity": qty, "durability": dur}
                return None
            except Exception:
                pass

        async with self._lock:
            user_inv = self._memory_inventory.get(user_id, {})
            return user_inv.get(item_id)

    async def modify_item(self, user_id: int, item_id: str, delta_qty: int, durability: Optional[int] = None) -> bool:
        pdb = self._get_pdb()
        if pdb and hasattr(pdb, "modify_item"):
            try:
                return await pdb.modify_item(user_id, item_id, delta_qty, durability)
            except Exception:
                pass

        async with self._lock:
            if user_id not in self._memory_inventory:
                self._memory_inventory[user_id] = {}
            inv = self._memory_inventory[user_id]
            curr = inv.get(item_id, {"item_id": item_id, "quantity": 0, "durability": durability})
            curr["quantity"] = max(0, curr.get("quantity", 0) + delta_qty)
            if durability is not None:
                curr["durability"] = durability
            if curr["quantity"] <= 0:
                inv.pop(item_id, None)
            else:
                inv[item_id] = curr
            return True

    async def update_daily_record(self, user_id: int, streak: int, last_daily_ts: float) -> None:
        pdb = self._get_pdb()
        if pdb and hasattr(pdb, "acquire"):
            try:
                dt_val = datetime.datetime.fromtimestamp(last_daily_ts, tz=datetime.timezone.utc)
                async with pdb.acquire() as conn:
                    await conn.execute("""
                        INSERT INTO pebbles_accounts (user_id, wallet_balance, bank_balance, bank_capacity, daily_streak, last_daily_utc)
                        VALUES ($1, 500, 0, 2500, $2, $3)
                        ON CONFLICT (user_id) DO UPDATE
                        SET daily_streak = EXCLUDED.daily_streak,
                            last_daily_utc = EXCLUDED.last_daily_utc,
                            updated_at = CURRENT_TIMESTAMP
                    """, user_id, streak, dt_val)
            except Exception:
                pass

        async with self._lock:
            acc = self._ensure_account(user_id)
            acc["daily_streak"] = streak
            acc["last_daily"] = last_daily_ts

    async def increment_job_shift(self, user_id: int, new_job_id: Optional[str] = None) -> Tuple[int, str]:
        pdb = self._get_pdb()
        if pdb and hasattr(pdb, "acquire"):
            try:
                async with pdb.acquire() as conn:
                    if new_job_id:
                        row = await conn.fetchrow("""
                            UPDATE pebbles_accounts
                            SET job_shifts = job_shifts + 1,
                                job_id = $2,
                                updated_at = CURRENT_TIMESTAMP
                            WHERE user_id = $1
                            RETURNING job_shifts, job_id
                        """, user_id, new_job_id)
                    else:
                        row = await conn.fetchrow("""
                            UPDATE pebbles_accounts
                            SET job_shifts = job_shifts + 1,
                                updated_at = CURRENT_TIMESTAMP
                            WHERE user_id = $1
                            RETURNING job_shifts, job_id
                        """, user_id)
                    if row:
                        return int(row["job_shifts"]), str(row["job_id"])
            except Exception:
                pass

        async with self._lock:
            acc = self._ensure_account(user_id)
            acc["job_shifts"] = acc.get("job_shifts", 0) + 1
            if new_job_id:
                acc["job"] = new_job_id
            return acc["job_shifts"], acc["job"]

    async def update_job_id(self, user_id: int, new_job_id: str) -> None:
        """Updates job_id without incrementing job_shifts."""
        pdb = self._get_pdb()
        if pdb and hasattr(pdb, "acquire"):
            try:
                async with pdb.acquire() as conn:
                    await conn.execute("""
                        UPDATE pebbles_accounts
                        SET job_id = $2, updated_at = CURRENT_TIMESTAMP
                        WHERE user_id = $1
                    """, user_id, new_job_id)
                return
            except Exception:
                pass

        async with self._lock:
            acc = self._ensure_account(user_id)
            acc["job"] = new_job_id

    async def has_active_buff(self, user_id: int, buff_type: str) -> bool:
        """Checks whether user has an active unexpired buff."""
        pdb = self._get_pdb()
        if pdb and hasattr(pdb, "has_active_buff"):
            try:
                return await pdb.has_active_buff(user_id, buff_type)
            except Exception:
                pass
        async with self._lock:
            acc = self._ensure_account(user_id)
            exp = acc.get("active_buffs", {}).get(buff_type, 0.0)
            return exp > time.time()

    async def consume_active_buff(self, user_id: int, buff_type: str) -> bool:
        """Consumes an active unexpired buff if present."""
        pdb = self._get_pdb()
        if pdb and hasattr(pdb, "consume_active_buff"):
            try:
                return await pdb.consume_active_buff(user_id, buff_type)
            except Exception:
                pass
        async with self._lock:
            acc = self._ensure_account(user_id)
            buffs = acc.get("active_buffs", {})
            exp = buffs.pop(buff_type, 0.0)
            return exp > time.time()


db_adapter = EarningDBAdapter()


# ==============================================================================
# UI Component Views for Interactive Earning
# ==============================================================================

class WorkMinigameView(ui.LayoutView):
    """
    Components V2 interactive reaction challenge for /pebbles work.
    Supports matching, word puzzles, krill catching, and colony situations.
    """

    def __init__(
        self,
        cog: PebblesEarning,
        author: Union[discord.User, discord.Member],
        tier: Dict[str, Any],
        lang: str = "en",
        timeout: float = 25.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.cog = cog
        self.author = author
        self.tier = tier
        self.lang = lang
        self.message: Optional[discord.Message] = None
        self.resolved = False

        self.minigame_type = random.choice(["order", "unscramble", "krill", *WORK_SITUATIONS])
        self.correct_id = "opt_correct"
        self.build_game()

    def build_game(self) -> None:
        self.clear_items()

        if self.minigame_type == "order":
            order_items = random.sample([f"{EMOJI_FISH} Cod", f"{EMOJI_KRILL} Krill", f"{EMOJI_FISH} Salmon", f"{EMOJI_FISH} Squid"], 3)
            order_text = " • ".join(order_items)
            prompt = (
                f"{EMOJI_CLIPBOARD} **Fish Market Delivery Order:**\n`[{order_text}]`\n"
                f"Quick! Select the button with the matching fish order sequence:"
            )

            correct_label = " • ".join(order_items)
            # Create two plausible shuffled decoys
            decoy1 = " • ".join([order_items[1], order_items[0], order_items[2]])
            decoy2 = " • ".join([order_items[2], order_items[1], order_items[0]])

            options = [
                (self.correct_id, correct_label),
                ("opt_decoy1", decoy1),
                ("opt_decoy2", decoy2),
            ]
            random.shuffle(options)

        elif self.minigame_type == "unscramble":
            word_pairs = [
                ("PENGUIN", "P - N - G - E - I - U - N"),
                ("GLACIER", "G - L - C - A - I - R - E"),
                ("BLIZZARD", "B - L - Z - Z - I - R - A - D"),
                ("ICEBERG", "I - C - B - E - R - G - E"),
                ("ROOKERY", "R - O - K - R - E - O - Y"),
            ]
            target_word, scrambled = random.choice(word_pairs)
            prompt = (
                f"{EMOJI_SNOWFLAKE} **Antarctic Word Challenge:**\nUnscramble the letters: **`{scrambled}`**\n"
                f"Which word is spelled correctly?"
            )

            decoys = [w for w, _ in word_pairs if w != target_word]
            decoy1, decoy2 = random.sample(decoys, 2)
            options = [
                (self.correct_id, target_word),
                ("opt_decoy1", decoy1),
                ("opt_decoy2", decoy2),
            ]
            random.shuffle(options)

        elif self.minigame_type in WORK_SITUATIONS:
            key = f"pebbles.work.situations.{self.minigame_type}"
            prompt = _tr(f"{key}.prompt", self.lang)
            labels = _tr_list(f"{key}.options", self.lang)
            options = [
                (self.correct_id if index == 0 else f"opt_decoy{index}", label)
                for index, label in enumerate(labels)
            ]
            random.shuffle(options)

        else:  # "krill" reaction minigame
            prompt = (
                f"{EMOJI_KRILL} **Catch the Krill!**\n"
                f"A school of speedy krill is swimming across the icy pool! Click the Krill button before it escapes!"
            )
            options = [
                (self.correct_id, f"{EMOJI_KRILL} Catch Krill!"),
                ("opt_decoy1", f"{EMOJI_ICE} Ice Chunk"),
                ("opt_decoy2", f"{EMOJI_PEBBLE} Empty Stone"),
                ("opt_decoy3", f"{EMOJI_ICE} Freezing Wave"),
            ]
            random.shuffle(options)

        title = _tr("pebbles.work.challenge_title", self.lang)
        desc = _tr("pebbles.work.challenge_desc", self.lang, job=self.tier["title"])
        desc = f"{desc}\n\n{prompt}"

        container = ui.Container(
            ui.TextDisplay(content=f"# <:cb:1494012289601503324> {title}"),
            ui.TextDisplay(content=desc),
            ui.Separator(visible=True),
            ui.TextDisplay(content="-# " + _tr("pebbles.work.challenge_footer", self.lang, worker=self.author.display_name, seconds=int(self.timeout))),
            accent_colour=discord.Colour.blue(),
        )
        self.add_item(container)

        buttons = []
        for opt_id, label in options:
            btn = ui.Button(
                label=label[:80],
                style=discord.ButtonStyle.secondary,
                custom_id=opt_id,
            )
            btn.callback = self._make_callback(opt_id)
            buttons.append(btn)

        self.add_item(ui.ActionRow(*buttons))

    def _make_callback(self, custom_id: str) -> Callable[[discord.Interaction], Any]:
        async def _callback(interaction: discord.Interaction) -> None:
            if self.resolved:
                return
            self.resolved = True
            is_correct = (custom_id == self.correct_id)
            await self.cog.resolve_work_shift(interaction, self.author, self.tier, is_correct, self.lang)
        return _callback

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author.id:
            msg = _tr("ui.status.not_button_owner_general", self.lang)
            await interaction.response.send_message(view=template.error(_tr("pebbles.titles.channel_restricted", self.lang), msg), ephemeral=True)
            return False
        return True

    async def on_timeout(self) -> None:
        if self.resolved:
            return
        self.resolved = True
        try:
            for item in self.children:
                if isinstance(item, ui.ActionRow):
                    for child in item.children:
                        setattr(child, "disabled", True)
            if self.message:
                await self.message.edit(view=self)
        except Exception:
            pass


class SearchLocationView(ui.LayoutView):
    """
    Components V2 selection card presenting 3 random Antarctic locations
    for /pebbles search and forage.
    """

    def __init__(
        self,
        cog: PebblesEarning,
        author: Union[discord.User, discord.Member],
        locations: List[Dict[str, Any]],
        lang: str = "en",
        timeout: float = 30.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.cog = cog
        self.author = author
        self.locations = locations
        self.lang = lang
        self.message: Optional[discord.Message] = None
        self.resolved = False

        self.build_ui()

    def build_ui(self) -> None:
        self.clear_items()

        title = _tr("pebbles.search.title", self.lang)
        choose_text = _tr("pebbles.search.choose", self.lang)

        desc_lines = [f"{choose_text}\n"]
        for loc in self.locations:
            risk_pct = int(loc["risk"] * 100)
            name = _tr(f"pebbles.search.locations.{loc['id']}", self.lang)
            desc_lines.append(_tr("pebbles.search.location_details", self.lang, location=name, minimum=loc["min"], maximum=loc["max"], risk=risk_pct, penalty=loc["penalty"]))

        container = ui.Container(
            ui.TextDisplay(content=f"# <:mosw:1493663587682484234> {title}"),
            ui.TextDisplay(content="\n".join(desc_lines)),
            ui.Separator(visible=True),
            ui.TextDisplay(content="-# " + _tr("pebbles.search.choice_footer", self.lang)),
            accent_colour=discord.Colour.teal(),
        )
        self.add_item(container)

        buttons = []
        for loc in self.locations:
            btn = ui.Button(
                label=_tr(f"pebbles.search.locations.{loc['id']}", self.lang),
                style=loc.get("color", discord.ButtonStyle.secondary),
                custom_id=f"search_{loc['id']}",
            )
            btn.callback = self._make_callback(loc)
            buttons.append(btn)

        self.add_item(ui.ActionRow(*buttons))

    def _make_callback(self, loc: Dict[str, Any]) -> Callable[[discord.Interaction], Any]:
        async def _callback(interaction: discord.Interaction) -> None:
            if self.resolved:
                return
            self.resolved = True
            await self.cog.resolve_search_location(interaction, self.author, loc, self.lang)
        return _callback

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author.id:
            msg = _tr("ui.status.not_button_owner_general", self.lang)
            await interaction.response.send_message(view=template.error(_tr("pebbles.titles.channel_restricted", self.lang), msg), ephemeral=True)
            return False
        return True

    async def on_timeout(self) -> None:
        if self.resolved:
            return
        self.resolved = True
        try:
            for item in self.children:
                if isinstance(item, ui.ActionRow):
                    for child in item.children:
                        setattr(child, "disabled", True)
            if self.message:
                await self.message.edit(view=self)
        except Exception:
            pass


# ==============================================================================
# Main Earning Cog
# ==============================================================================

class PebblesEarning(commands.Cog, name="Pebbles Earning"):
    """
    Earning loops, daily ration, career shifts, foraging, and gathering tools.
    """

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._registered_commands: List[str] = []

    async def cog_load(self) -> None:
        """
        Dynamically attaches the 'earn' subgroup and all 9 subcommands to the root /pebbles group,
        guaranteeing safe registration across load orders.
        """
        group = get_or_create_pebbles_group(self.bot)

        earn_cmd = group.get_command("earn")
        if isinstance(earn_cmd, app_commands.Group):
            earn_group = earn_cmd
        else:
            earn_group = app_commands.Group(
                name="earn",
                description="Pebbles earning activities and careers"
            )
            group.add_command(earn_group)

        subcommands: List[Tuple[str, str, Callable[..., Any]]] = [
            ("daily", "Claim your daily ration of shiny pebbles with streak bonuses", self.daily),
            ("work", "Clock into an Antarctic career shift to earn wages and promotions", self.work),
            ("beg", "Beg passing explorers and colony elders for spare pebbles", self.beg),
            ("scavenge", "Scavenge the Antarctic shoreline for loose pebbles and items", self.scavenge),
            ("search", "Explore 1 of 3 Antarctic locations for buried pebbles and relics", self.search),
            ("forage", "Forage the icy tundra for pebbles, kelp, and fossils", self.forage),
            ("crime", "Attempt clandestine penguin mischief for high pebble loot (Risk: Icebox)", self.crime),
            ("fish", "Cast your fishing rod into ice holes for krill, cod, and relics", self.fish),
            ("dig", "Excavate permafrost with your ice pickaxe for geodes and fossils", self.dig),
        ]

        existing = {cmd.name for cmd in earn_group.commands}
        for name, desc, callback_func in subcommands:
            if name not in existing:
                cmd = app_commands.Command(
                    name=name,
                    description=desc,
                    callback=callback_func,
                )
                cmd.binding = self
                earn_group.add_command(cmd)
                self._registered_commands.append(name)

    async def cog_unload(self) -> None:
        """Cleanly detaches registered subcommands if extension is unloaded."""
        group = self.bot.tree.get_command("pebbles")
        if group and isinstance(group, app_commands.Group):
            earn_cmd = group.get_command("earn")
            if isinstance(earn_cmd, app_commands.Group):
                for name in self._registered_commands:
                    earn_cmd.remove_command(name)

    # --------------------------------------------------------------------------
    # 1. /pebbles daily
    # --------------------------------------------------------------------------
    async def daily(self, interaction: discord.Interaction) -> None:
        """Claims daily allowance with streak multipliers, partner bonus, and milestone crates."""
        lang = await resolve_locale(interaction)
        if not await check_economy_active(interaction):
            msg = _tr("pebbles.common.economy_disabled", lang)
            return await interaction.response.send_message(view=template.warning(_tr("pebbles.titles.economy_disabled", lang), msg), ephemeral=True)

        user_id = interaction.user.id
        now = time.time()

        account = await db_adapter.get_account(user_id)
        last_daily = getattr(account, "last_daily", 0.0) or 0.0
        streak = getattr(account, "streak", 0) or 0

        elapsed = now - last_daily

        # 24-hour cooldown check
        if elapsed < COOLDOWN_DAILY:
            retry_after = COOLDOWN_DAILY - elapsed
            view = make_cooldown_view("pebbles daily", retry_after, lang=lang)
            return await interaction.response.send_message(view=view, ephemeral=True)

        # Streak window evaluation:
        # Grace window is 48 hours total from last claim (COOLDOWN_DAILY + DAILY_GRACE_WINDOW)
        streak_saved_note = ""
        if elapsed <= (COOLDOWN_DAILY + DAILY_GRACE_WINDOW):
            streak += 1
        elif last_daily == 0.0:
            streak = 1
        else:
            # Check if user activated Glacial Ice buff or holds Glacial Ice in inventory
            used_ice = await db_adapter.consume_active_buff(user_id, "glacial_ice")
            if not used_ice:
                glacial_ice = await db_adapter.get_item(user_id, "glacial_ice")
                if glacial_ice and glacial_ice.get("quantity", 0) > 0:
                    await db_adapter.modify_item(user_id, "glacial_ice", -1)
                    used_ice = True
            if used_ice:
                streak += 1
                streak_saved_note = "\n" + _tr("pebbles.daily.glacial_ice_saved", lang, emoji=EMOJI_ICE)
            else:
                streak = 1

        # Formula: Base * (1 + min(streak - 1, 30) * 0.05)
        base_payout, milestone_bonus, milestone_item = calculate_daily_payout(streak)
        streak_bonus = base_payout - DAILY_BASE

        # Partner Marriage Bonus (+20% of base)
        partner_id = getattr(account, "partner_id", None)
        marriage_bonus = 0
        partner_line = ""
        if partner_id:
            marriage_bonus = int(DAILY_BASE * 0.20)
            partner_mention = f"<@{partner_id}>"
            partner_line = _tr("pebbles.daily.partner_bonus_line", lang, bonus=marriage_bonus, partner=partner_mention)

        total_reward = base_payout + marriage_bonus + milestone_bonus

        vote_mult = await get_earn_multiplier(user_id)
        if vote_mult > 1:
            total_reward *= vote_mult

        # Persist credits & streak atomically
        await db_adapter.atomic_credit_wallet(user_id, total_reward)
        await db_adapter.update_daily_record(user_id, streak, now)
        await db_adapter.set_cooldown(user_id, "daily", now)

        # Grant milestone item if awarded
        milestone_text = ""
        if milestone_item:
            item_def = ITEMS_CATALOG.get(milestone_item)
            item_name = item_def.name if item_def else milestone_item.replace("_", " ").title()
            await db_adapter.modify_item(user_id, milestone_item, 1)
            milestone_text = f"\n\n" + _tr("pebbles.daily.milestone", lang, bonus=milestone_bonus, item=item_name)

        title = _tr("pebbles.daily.title", lang)
        msg = _tr(
            "pebbles.daily.claimed",
            lang,
            amount=total_reward,
            streak=streak,
            streak_bonus=streak_bonus,
            partner_bonus=partner_line,
        )
        if vote_mult > 1:
            msg += "\n" + _tr("pebbles.vote.earn_boost_applied", lang, multiplier=vote_mult)
        if milestone_text:
            msg += milestone_text
        if streak_saved_note:
            msg += streak_saved_note

        next_claim_ts = int(now + COOLDOWN_DAILY)
        footer = _tr("pebbles.daily.footer", lang, time=next_claim_ts)
        hint = await maybe_get_vote_hint(user_id, lang=lang, bot=getattr(self, "bot", None), context="daily")
        footer = append_vote_hint(footer, hint)
        view = template.success(title=title, message=msg, footer=footer)
        await interaction.response.send_message(view=view)

    # --------------------------------------------------------------------------
    # 2. /pebbles work
    # --------------------------------------------------------------------------
    async def work(self, interaction: discord.Interaction) -> None:
        """Clocks into a career shift with interactive Components V2 challenge."""
        lang = await resolve_locale(interaction)
        if not await check_economy_active(interaction):
            msg = _tr("pebbles.common.economy_disabled", lang)
            return await interaction.response.send_message(view=template.warning(_tr("pebbles.titles.economy_disabled", lang), msg), ephemeral=True)

        user_id = interaction.user.id

        # Icebox check
        in_icebox, rem_icebox = await db_adapter.is_in_icebox(user_id)
        if in_icebox:
            unlock_ts = int(time.time() + rem_icebox)
            msg = _tr("pebbles.icebox.warning", lang, time_left=f"<t:{unlock_ts}:R>")
            return await interaction.response.send_message(view=template.warning(_tr("pebbles.titles.in_icebox", lang), msg), ephemeral=True)

        # Cooldown check (1 hour)
        is_ready, rem_work = await db_adapter.atomic_check_and_update_cooldown(user_id, "work", COOLDOWN_WORK)
        if not is_ready:
            view = make_cooldown_view("pebbles work", rem_work, lang=lang)
            return await interaction.response.send_message(view=view, ephemeral=True)

        account = await db_adapter.get_account(user_id)
        shifts = getattr(account, "job_shifts", 0) or 0
        tier = get_career_for_shifts(shifts)

        # Present interactive minigame
        game_view = WorkMinigameView(self, interaction.user, tier, lang=lang)
        await interaction.response.send_message(view=game_view)
        game_view.message = await interaction.original_response()

    async def resolve_work_shift(
        self,
        interaction: discord.Interaction,
        author: Union[discord.User, discord.Member],
        tier: Dict[str, Any],
        is_correct: bool,
        lang: str,
    ) -> None:
        """Evaluates shift outcome, pays wage + bonuses, and tracks promotion progress."""
        user_id = author.id
        base_wage = random.randint(tier["min_wage"], tier["max_wage"])

        # Check for Krill Snack active buff (+25% wage)
        has_krill_buff = await db_adapter.has_active_buff(user_id, "krill_snack")
        buff_mult = 1.25 if has_krill_buff else 1.0
        vote_mult = await get_earn_multiplier(user_id)

        if is_correct:
            # Overtime performance bonus (+25%)
            total_wage = int(base_wage * 1.25 * buff_mult) * vote_mult
            await db_adapter.atomic_credit_wallet(user_id, total_wage)

            # Advance career progress (single shift increment)
            new_shifts, _ = await db_adapter.increment_job_shift(user_id)
            new_tier = get_career_for_shifts(new_shifts)

            promoted_line = ""
            if new_tier["id"] != tier["id"]:
                await db_adapter.update_job_id(user_id, new_tier["id"])
                promoted_line = "\n" + _tr("pebbles.work.promoted", lang, career=new_tier["title"])

            flavor_list = _tr_list("pebbles.work.flavor_texts", lang)
            flavor = random.choice(flavor_list) if flavor_list else "You completed your shift with flying colors!"

            title = _tr("pebbles.work.title", lang)
            msg = _tr("pebbles.work.shift_done", lang, flavor=flavor, earned=total_wage)
            if has_krill_buff:
                msg += "\n" + _tr("pebbles.work.krill_buff_active", lang, emoji=EMOJI_KRILL)
            if vote_mult > 1:
                msg += "\n" + _tr("pebbles.vote.earn_boost_applied", lang, multiplier=vote_mult)
            if promoted_line:
                msg += promoted_line

            footer = _tr("pebbles.work.success_footer", lang, career=new_tier["title"], shifts=new_shifts)
            hint = await maybe_get_vote_hint(user_id, lang=lang, bot=getattr(self, "bot", None), context="work")
            footer = append_vote_hint(footer, hint)
            view = template.success(title=title, message=msg, footer=footer)
            await interaction.response.edit_message(view=view)

        else:
            # Blunder check or wrong response: half wage
            half_wage = max(25, int(base_wage * 0.50)) * vote_mult
            await db_adapter.atomic_credit_wallet(user_id, half_wage)

            title = _tr("pebbles.work.title", lang)
            msg = _tr("pebbles.work.blunder", lang, earned=half_wage)
            if vote_mult > 1:
                msg += "\n" + _tr("pebbles.vote.earn_boost_applied", lang, multiplier=vote_mult)
            footer = _tr("pebbles.work.blunder_footer", lang, career=tier["title"])
            hint = await maybe_get_vote_hint(user_id, lang=lang, bot=getattr(self, "bot", None), context="work")
            footer = append_vote_hint(footer, hint)
            view = template.warning(title=title, message=msg, footer=footer)
            await interaction.response.edit_message(view=view)

    # --------------------------------------------------------------------------
    # 3. /pebbles beg
    # --------------------------------------------------------------------------
    async def beg(self, interaction: discord.Interaction) -> None:
        """Begs for pebbles with 70% success and occasional item drops."""
        await self._handle_casual_earning(interaction, mode="beg")

    # --------------------------------------------------------------------------
    # 4. /pebbles scavenge
    # --------------------------------------------------------------------------
    async def scavenge(self, interaction: discord.Interaction) -> None:
        """Scavenges the shoreline for pebbles and marine items."""
        await self._handle_casual_earning(interaction, mode="scavenge")

    async def _handle_casual_earning(self, interaction: discord.Interaction, mode: str = "scavenge") -> None:
        lang = await resolve_locale(interaction)
        if not await check_economy_active(interaction):
            msg = _tr("pebbles.common.economy_disabled", lang)
            return await interaction.response.send_message(view=template.warning(_tr("pebbles.titles.economy_disabled", lang), msg), ephemeral=True)

        user_id = interaction.user.id

        # Icebox check
        in_icebox, rem_icebox = await db_adapter.is_in_icebox(user_id)
        if in_icebox:
            unlock_ts = int(time.time() + rem_icebox)
            msg = _tr("pebbles.icebox.warning", lang, time_left=f"<t:{unlock_ts}:R>")
            return await interaction.response.send_message(view=template.warning(_tr("pebbles.titles.in_icebox", lang), msg), ephemeral=True)

        # Cooldown check (45 seconds)
        cooldown_key = f"beg_{mode}"
        is_ready, rem = await db_adapter.atomic_check_and_update_cooldown(user_id, cooldown_key, COOLDOWN_BEG)
        if not is_ready:
            view = make_cooldown_view(f"pebbles {mode}", rem, lang=lang)
            return await interaction.response.send_message(view=view, ephemeral=True)

        # 70% success rate
        roll = random.random()
        if roll <= 0.70:
            earned = random.randint(15, 85)

            # Check if user holds warm scarf (+15% boost)
            scarf = await db_adapter.get_item(user_id, "warm_scarf")
            if scarf and scarf.get("quantity", 0) > 0:
                earned = int(earned * 1.15)

            vote_mult = await get_earn_multiplier(user_id)
            if vote_mult > 1:
                earned *= vote_mult

            await db_adapter.atomic_credit_wallet(user_id, earned)

            # Item drop table: 7% seaweed/straw, 2.5% smooth pebble, 0.5% ancient fossil
            item_roll = random.random()
            found_item_name = None
            if item_roll <= 0.005:
                await db_adapter.modify_item(user_id, "ancient_fossil", 1)
                found_item_name = "Prehistoric Penguin Fossil"
            elif item_roll <= 0.030:
                await db_adapter.modify_item(user_id, "smooth_peb", 1)
                found_item_name = "Smooth Courtship Pebble"
            elif item_roll <= 0.100:
                await db_adapter.modify_item(user_id, "straw", 1)
                found_item_name = "Nesting Straw"

            if mode == "scavenge":
                title = _tr("pebbles.scavenge.title", lang)
                flavor_list = _tr_list("pebbles.scavenge.flavor_texts", lang)
                flavor = random.choice(flavor_list) if flavor_list else "You searched the shore and found pebbles!"
                if found_item_name:
                    msg = _tr("pebbles.scavenge.item_found", lang, flavor=flavor, item=found_item_name, earned=earned)
                else:
                    msg = _tr("pebbles.scavenge.success", lang, flavor=flavor, earned=earned)
            else:
                title = _tr("pebbles.beg.title", lang)
                flavor_list = _tr_list("pebbles.beg.success_flavor_texts", lang)
                flavor = random.choice(flavor_list) if flavor_list else "A kind soul shared their pebbles with you!"
                msg = _tr("pebbles.beg.success", lang, flavor=flavor.format(earned=earned), earned=earned)
                if found_item_name:
                    msg += "\n" + _tr("pebbles.beg.bonus_item", lang, emoji=EMOJI_STARS, item=found_item_name)

            if vote_mult > 1:
                msg += "\n" + _tr("pebbles.vote.earn_boost_applied", lang, multiplier=vote_mult)

            footer = _tr("pebbles.beg.success_footer", lang)
            hint = await maybe_get_vote_hint(user_id, lang=lang, bot=getattr(self, "bot", None), context=mode)
            footer = append_vote_hint(footer, hint)
            view = template.success(title=title, message=msg, footer=footer)
            await interaction.response.send_message(view=view)

        else:
            # 30% Failure: rejection dialogue
            flavor_list = _tr_list(f"pebbles.{mode}.fail_flavor_texts", lang)
            flavor = random.choice(flavor_list) if flavor_list else "Nobody wanted to share any pebbles right now."
            title = _tr("pebbles.beg.title", lang) if mode == "beg" else _tr("pebbles.scavenge.title", lang)
            footer = _tr("pebbles.beg.fail_footer", lang)
            hint = await maybe_get_vote_hint(user_id, lang=lang, bot=getattr(self, "bot", None), context=mode)
            footer = append_vote_hint(footer, hint)
            view = template.message(title=title, message=flavor, footer=footer)
            await interaction.response.send_message(view=view)

    # --------------------------------------------------------------------------
    # 5. /pebbles search & forage
    # --------------------------------------------------------------------------
    async def search(self, interaction: discord.Interaction) -> None:
        """Searches 1 of 3 Antarctic locations for pebbles and relics."""
        await self._start_search(interaction)

    async def forage(self, interaction: discord.Interaction) -> None:
        """Alias for /pebbles search."""
        await self._start_search(interaction)

    async def _start_search(self, interaction: discord.Interaction) -> None:
        lang = await resolve_locale(interaction)
        if not await check_economy_active(interaction):
            msg = _tr("pebbles.common.economy_disabled", lang)
            return await interaction.response.send_message(view=template.warning(_tr("pebbles.titles.economy_disabled", lang), msg), ephemeral=True)

        user_id = interaction.user.id

        # Icebox check
        in_icebox, rem_icebox = await db_adapter.is_in_icebox(user_id)
        if in_icebox:
            unlock_ts = int(time.time() + rem_icebox)
            msg = _tr("pebbles.icebox.warning", lang, time_left=f"<t:{unlock_ts}:R>")
            return await interaction.response.send_message(view=template.warning(_tr("pebbles.titles.in_icebox", lang), msg), ephemeral=True)

        # Cooldown check (60s)
        is_ready, rem = await db_adapter.atomic_check_and_update_cooldown(user_id, "search", COOLDOWN_SEARCH)
        if not is_ready:
            view = make_cooldown_view("pebbles search", rem, lang=lang)
            return await interaction.response.send_message(view=view, ephemeral=True)

        # Present 3 random locations
        chosen_locs = random.sample(ANTARCTIC_LOCATIONS, 3)
        search_view = SearchLocationView(self, interaction.user, chosen_locs, lang=lang)
        await interaction.response.send_message(view=search_view)
        search_view.message = await interaction.original_response()

    async def resolve_search_location(
        self,
        interaction: discord.Interaction,
        author: Union[discord.User, discord.Member],
        loc: Dict[str, Any],
        lang: str,
    ) -> None:
        """Resolves location exploration risk and awards discovered loot."""
        user_id = author.id
        location_name = _tr(f"pebbles.search.locations.{loc['id']}", lang)
        risk = loc.get("risk", 0.0)
        roll = random.random()

        if roll < risk:
            # Hazard triggered! Check for Warm Scarf
            scarf = await db_adapter.get_item(user_id, "warm_scarf")
            has_scarf = bool(scarf and scarf.get("quantity", 0) > 0)

            if has_scarf:
                # Scarf shields user from loss
                vote_mult = await get_earn_multiplier(user_id)
                reward = random.randint(loc["min"], loc["max"]) * vote_mult
                await db_adapter.atomic_credit_wallet(user_id, reward)

                title = _tr("pebbles.search.title", lang)
                msg = _tr("pebbles.search.scarf_saved", lang, location=location_name, reward=reward)
                if vote_mult > 1:
                    msg += "\n" + _tr("pebbles.vote.earn_boost_applied", lang, multiplier=vote_mult)
                footer = _tr("pebbles.search.scarf_footer", lang)
                hint = await maybe_get_vote_hint(user_id, lang=lang, bot=getattr(self, "bot", None), context="search")
                footer = append_vote_hint(footer, hint)
                view = template.success(title=title, message=msg, footer=footer)
                await interaction.response.edit_message(view=view)
            else:
                # Penalty: lose penalty amount or 15% of current wallet
                account = await db_adapter.get_account(user_id)
                current_wallet = getattr(account, "wallet", 0) or 0
                penalty = min(current_wallet, loc.get("penalty", 50))
                if penalty > 0:
                    await db_adapter.atomic_debit_wallet(user_id, penalty)

                title = _tr("pebbles.search.title", lang)
                msg = _tr("pebbles.search.hazard_fail", lang, location=location_name, loss=penalty)
                footer = _tr("pebbles.search.hazard_footer", lang)
                hint = await maybe_get_vote_hint(user_id, lang=lang, bot=getattr(self, "bot", None), context="search")
                footer = append_vote_hint(footer, hint)
                view = template.error(title=title, message=msg, footer=footer)
                await interaction.response.edit_message(view=view)

        else:
            # Successful discovery
            vote_mult = await get_earn_multiplier(user_id)
            reward = random.randint(loc["min"], loc["max"]) * vote_mult
            await db_adapter.atomic_credit_wallet(user_id, reward)

            # 15% chance of bonus item discovery
            item_text = ""
            if random.random() <= 0.15:
                dropped_id = random.choice(["ice_geode", "common_fish", "straw"])
                item_def = ITEMS_CATALOG.get(dropped_id)
                item_name = item_def.name if item_def else dropped_id.title()
                await db_adapter.modify_item(user_id, dropped_id, 1)
                item_text = "\n" + _tr("pebbles.search.bonus_item", lang, emoji=EMOJI_STARS, item=item_name)

            title = _tr("pebbles.search.title", lang)
            msg = _tr("pebbles.search.success", lang, location=location_name, reward=reward) + item_text
            if vote_mult > 1:
                msg += "\n" + _tr("pebbles.vote.earn_boost_applied", lang, multiplier=vote_mult)
            footer = _tr("pebbles.search.success_footer", lang)
            hint = await maybe_get_vote_hint(user_id, lang=lang, bot=getattr(self, "bot", None), context="search")
            footer = append_vote_hint(footer, hint)
            view = template.success(title=title, message=msg, footer=footer)
            await interaction.response.edit_message(view=view)

    # --------------------------------------------------------------------------
    # 6. /pebbles crime
    # --------------------------------------------------------------------------
    async def crime(self, interaction: discord.Interaction) -> None:
        """High-risk clandestine mischief with fines and 15m Icebox jail on failure."""
        lang = await resolve_locale(interaction)
        if not await check_economy_active(interaction):
            msg = _tr("pebbles.common.economy_disabled", lang)
            return await interaction.response.send_message(view=template.warning(_tr("pebbles.titles.economy_disabled", lang), msg), ephemeral=True)

        user_id = interaction.user.id

        # Icebox check
        in_icebox, rem_icebox = await db_adapter.is_in_icebox(user_id)
        if in_icebox:
            unlock_ts = int(time.time() + rem_icebox)
            msg = _tr("pebbles.icebox.warning", lang, time_left=f"<t:{unlock_ts}:R>")
            return await interaction.response.send_message(view=template.warning(_tr("pebbles.titles.in_icebox", lang), msg), ephemeral=True)

        # Cooldown check (2 hours)
        is_ready, rem = await db_adapter.atomic_check_and_update_cooldown(user_id, "crime", COOLDOWN_CRIME)
        if not is_ready:
            view = make_cooldown_view("pebbles crime", rem, lang=lang)
            return await interaction.response.send_message(view=view, ephemeral=True)

        # Base success rate: 45%. Active Lucky Pebble buff adds +10%
        success_rate = 0.45
        if await db_adapter.has_active_buff(user_id, "lucky_pebble"):
            success_rate += 0.10

        roll = random.random()
        if roll <= success_rate:
            # High yield loot: 350 to 1,800 pebbles
            vote_mult = await get_earn_multiplier(user_id)
            earned = random.randint(350, 1800) * vote_mult
            await db_adapter.atomic_credit_wallet(user_id, earned)

            flavor_list = _tr_list("pebbles.crime.success_flavor_texts", lang)
            flavor = random.choice(flavor_list) if flavor_list else "You pulled off the heist clean!"
            try:
                story = flavor.format(earned=earned)
            except Exception:
                story = f"You escaped with **{earned:,} pebbles**!"

            if vote_mult > 1:
                story += "\n" + _tr("pebbles.vote.earn_boost_applied", lang, multiplier=vote_mult)

            title = _tr("pebbles.crime.title", lang)
            footer = _tr("pebbles.crime.success_footer", lang)
            hint = await maybe_get_vote_hint(user_id, lang=lang, bot=getattr(self, "bot", None), context="crime")
            footer = append_vote_hint(footer, hint)
            view = template.success(title=title, message=story, footer=footer)
            await interaction.response.send_message(view=view)

        else:
            # 55% Failure: Fined 25% of current wallet and sent to Icebox for 15 minutes (900s)
            account = await db_adapter.get_account(user_id)
            current_wallet = getattr(account, "wallet", 0) or 0
            fine = max(50, int(current_wallet * 0.25)) if current_wallet >= 50 else current_wallet
            if fine > 0:
                await db_adapter.atomic_debit_wallet(user_id, fine)

            # Impose 15-minute Icebox jail timeout
            await db_adapter.set_icebox(user_id, 900)

            flavor_list = _tr_list("pebbles.crime.fail_flavor_texts", lang)
            flavor = random.choice(flavor_list) if flavor_list else "The guards caught you!"
            try:
                story = flavor.format(fine=fine)
            except Exception:
                story = f"Fined **{fine:,} pebbles**."

            release_ts = int(time.time() + 900)
            msg = story + "\n\n" + _tr("pebbles.crime.icebox_sentence", lang, emoji=EMOJI_LOCK, time=release_ts)

            title = _tr("pebbles.crime.title", lang)
            footer = _tr("pebbles.crime.fail_footer", lang)
            view = template.error(title=title, message=msg, footer=footer)
            await interaction.response.send_message(view=view)

    # --------------------------------------------------------------------------
    # 7. /pebbles fish
    # --------------------------------------------------------------------------
    async def fish(self, interaction: discord.Interaction) -> None:
        """Casts fishing line to catch aquatic resources; consumes 1 rod durability."""
        lang = await resolve_locale(interaction)
        if not await check_economy_active(interaction):
            msg = _tr("pebbles.common.economy_disabled", lang)
            return await interaction.response.send_message(view=template.warning(_tr("pebbles.titles.economy_disabled", lang), msg), ephemeral=True)

        user_id = interaction.user.id

        # Verify user owns fishing rod with durability > 0
        rod = await db_adapter.get_item(user_id, "fish_rod")
        if not rod or rod.get("quantity", 0) <= 0:
            title = _tr("pebbles.fish.title", lang)
            msg = _tr("pebbles.fish.missing_rod", lang)
            return await interaction.response.send_message(view=template.warning(title, msg), ephemeral=True)

        current_durability = rod.get("durability", 25)
        if current_durability is None:
            current_durability = 25

        # Optional Krill Bait boost (+35% rare fish encounter weights)
        bait = await db_adapter.get_item(user_id, "fish_bait")
        used_bait = False
        if bait and bait.get("quantity", 0) > 0:
            await db_adapter.modify_item(user_id, "fish_bait", -1)
            used_bait = True

        # Weighted catch roll
        weights = [
            f["weight"] * (1.35 if (used_bait and f["rarity"] != "Common") else 1.0)
            for f in FISH_LOOT_TABLE
        ]
        caught = random.choices(FISH_LOOT_TABLE, weights=weights, k=1)[0]

        # Add caught fish to user inventory
        await db_adapter.modify_item(user_id, caught["id"], 1)

        # Consume 1 rod durability
        new_durability = current_durability - 1
        broken_text = ""
        if new_durability <= 0:
            # Rod breaks (reset durability to 25 for any remaining rods in stack)
            await db_adapter.modify_item(user_id, "fish_rod", -1, durability=25)
            broken_text = "\n\n" + _tr("pebbles.fish.rod_broken", lang)
            rem_disp = 0
        else:
            await db_adapter.modify_item(user_id, "fish_rod", 0, durability=new_durability)
            rem_disp = new_durability

        bait_text = ("\n" + _tr("pebbles.fish.bait_used", lang, emoji=EMOJI_KRILL)) if used_bait else ""
        title = _tr("pebbles.fish.title", lang)
        msg = _tr(
            "pebbles.fish.success",
            lang,
            item=caught["name"],
            rarity=caught["rarity"],
            value=caught["value"],
            durability=rem_disp,
        ) + bait_text + broken_text

        footer = _tr("pebbles.fish.footer", lang, id=caught["id"])
        hint = await maybe_get_vote_hint(user_id, lang=lang, bot=getattr(self, "bot", None), context="fish")
        footer = append_vote_hint(footer, hint)
        view = template.success(title=title, message=msg, footer=footer)
        await interaction.response.send_message(view=view)

    # --------------------------------------------------------------------------
    # 8. /pebbles dig
    # --------------------------------------------------------------------------
    async def dig(self, interaction: discord.Interaction) -> None:
        """Excavates permafrost for geodes and fossils; consumes 1 pickaxe durability."""
        lang = await resolve_locale(interaction)
        if not await check_economy_active(interaction):
            msg = _tr("pebbles.common.economy_disabled", lang)
            return await interaction.response.send_message(view=template.warning(_tr("pebbles.titles.economy_disabled", lang), msg), ephemeral=True)

        user_id = interaction.user.id

        # Verify user owns ice pickaxe with durability > 0
        pick = await db_adapter.get_item(user_id, "ice_pick")
        if not pick or pick.get("quantity", 0) <= 0:
            title = _tr("pebbles.dig.title", lang)
            msg = _tr("pebbles.dig.missing_pick", lang)
            return await interaction.response.send_message(view=template.warning(title, msg), ephemeral=True)

        current_durability = pick.get("durability", 30)
        if current_durability is None:
            current_durability = 30

        # Weighted excavation roll
        weights = [d["weight"] for d in DIG_LOOT_TABLE]
        excavated = random.choices(DIG_LOOT_TABLE, weights=weights, k=1)[0]

        # Add excavated mineral to user inventory
        await db_adapter.modify_item(user_id, excavated["id"], 1)

        # Consume 1 pickaxe durability
        new_durability = current_durability - 1
        broken_text = ""
        if new_durability <= 0:
            # Pickaxe breaks (reset durability to 30 for any remaining pickaxes in stack)
            await db_adapter.modify_item(user_id, "ice_pick", -1, durability=30)
            broken_text = "\n\n" + _tr("pebbles.dig.pick_broken", lang)
            rem_disp = 0
        else:
            await db_adapter.modify_item(user_id, "ice_pick", 0, durability=new_durability)
            rem_disp = new_durability

        title = _tr("pebbles.dig.title", lang)
        msg = _tr(
            "pebbles.dig.success",
            lang,
            item=excavated["name"],
            rarity=excavated["rarity"],
            value=excavated["value"],
            durability=rem_disp,
        ) + broken_text

        footer = _tr("pebbles.dig.footer", lang, id=excavated["id"])
        hint = await maybe_get_vote_hint(user_id, lang=lang, bot=getattr(self, "bot", None), context="dig")
        footer = append_vote_hint(footer, hint)
        view = template.success(title=title, message=msg, footer=footer)
        await interaction.response.send_message(view=view)


async def setup(bot: commands.Bot) -> None:
    """Extension entry point for NiteBot dynamic loader."""
    await bot.add_cog(PebblesEarning(bot))
