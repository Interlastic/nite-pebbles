"""
Pebbles Shop, Inventory, Items & Profile Module for NiteBot.
Provides full Discord currency bot parity tailored to penguin lore:
- /pebbles shop [category]: Paginated ShopView with item Select dropdown and Buy action buttons.
- /pebbles buy <item_id> [quantity]: Validates stock/funds, debits wallet atomically, credits inventory.
- /pebbles sell <item_id> [quantity]: Sells gathered fish, geodes, fossils, relics, and items.
- /pebbles inventory [user]: Paginated backpack showing items, quantities, durability bars, and values.
- /pebbles use <item_id>: Activates consumables, buffs, and nest bank capacity upgrades.
- /pebbles profile [user]: Rich penguin dossier displaying wallet, bank, rank, job, buffs, and badges.
- Security devices: Padlock (absorbs 1 robbery attempt), Nest Guard Pet (counter-attacks, double fine).

Zero embeds permitted (GEMINI.md Rule 2).
Mandatory localization and SQL data persistence.
"""

from __future__ import annotations

import asyncio
import datetime
import math
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

import discord
from discord import app_commands, ui
from discord.ext import commands

# Ensure sys.path includes parent and local module directories
_CURRENT_DIR = Path(__file__).resolve().parent
_WORKSPACE_ROOT = _CURRENT_DIR.parent
for _p in [str(_CURRENT_DIR), str(_WORKSPACE_ROOT)]:
    if _p not in sys.path:
        sys.path.insert(0, _p)

# UI Templates and Loading Bar
from ui_templates import template

from pebble_utils import make_loading_bar, get_or_create_pebbles_group

try:
    from pebbles_voting import get_shop_discount_rate, maybe_get_vote_hint, append_vote_hint
except ImportError:
    async def get_shop_discount_rate(user_id: int, db_inst: Any = None) -> float:
        return 0.0

    async def maybe_get_vote_hint(*args: Any, **kwargs: Any) -> Optional[str]:
        return None

    def append_vote_hint(footer: Optional[str], hint: Optional[str]) -> Optional[str]:
        return footer

try:
    from pebbles_constants import calculate_discounted_price
except ImportError:
    def calculate_discounted_price(unit_price: int, discount_rate: float = 0.07) -> int:
        if discount_rate <= 0:
            return unit_price
        return max(1, int(round(unit_price * (1.0 - discount_rate))))

# Locales
from locales import get_string, resolve_locale

# Constants
try:
    import pebbles_constants as pc
    EMOJI_PEBBLE = getattr(pc, "EMOJI_PEBBLE", "<:niteleft:1450433564444327946>")
    EMOJI_CHECK = getattr(pc, "EMOJI_CHECK", "<:ch:1481722599590334565>")
    EMOJI_CROSS = getattr(pc, "EMOJI_CROSS", "<:cr:1481722596327297177>")
    EMOJI_WARNING = getattr(pc, "EMOJI_WARNING", "<:wn:1520360511039082537>")
    EMOJI_CLOCK = getattr(pc, "EMOJI_CLOCK", "<:cl:1481722597312958485>")
    EMOJI_BANK = "🏦"
    EMOJI_CLIPBOARD = "📋"
    EMOJI_NETWORTH = getattr(pc, "EMOJI_BOOST", "<:cobo:1493663694289371360>")
    EMOJI_SWORDS = "⚔️"
    EMOJI_BULLET = getattr(pc, "EMOJI_PENDING", "<:pending:1505930291175358665>")
    EMOJI_SHOP = "🛒"
    EMOJI_FISH_ROD = getattr(pc, "EMOJI_FISH_ROD", "🎣")
    EMOJI_PICKAXE = getattr(pc, "EMOJI_PICKAXE", "⛏️")
    EMOJI_LOCK = getattr(pc, "EMOJI_LOCK", "🔒")
    EMOJI_GUARD = getattr(pc, "EMOJI_GUARD", "🐕")
    EMOJI_SCARF = getattr(pc, "EMOJI_SCARF", "🧣")
    EMOJI_STRAW = getattr(pc, "EMOJI_STRAW", "🌾")
    EMOJI_KRILL = getattr(pc, "EMOJI_KRILL", "🦐")
    EMOJI_STARS = getattr(pc, "EMOJI_STARS", "✨")
    EMOJI_COFFEE = getattr(pc, "EMOJI_COFFEE", "☕")
    EMOJI_ICE = getattr(pc, "EMOJI_ICE", "🧊")
    EMOJI_RING = getattr(pc, "EMOJI_RING", "💍")
    EMOJI_CROWN = getattr(pc, "EMOJI_CROWN", "👑")
    EMOJI_FISH = getattr(pc, "EMOJI_FISH", "🐟")
    EMOJI_DIAMOND = getattr(pc, "EMOJI_DIAMOND", "💎")
    EMOJI_TROPHY = getattr(pc, "EMOJI_TROPHY", "🏆")
    EMOJI_MEDAL = getattr(pc, "EMOJI_MEDAL", "🏅")
    EMOJI_SHIELD = getattr(pc, "EMOJI_SHIELD", "🛡️")
    EMOJI_FIRE = getattr(pc, "EMOJI_FIRE", "🔥")
    EMOJI_PENGUIN = getattr(pc, "EMOJI_PENGUIN", "<:niteleft:1450433564444327946>")
    ITEMS_CATALOG = getattr(pc, "ITEMS_CATALOG", {})
    ItemDefinition = getattr(pc, "ItemDefinition", None)
except ImportError:
    EMOJI_PEBBLE = "<:niteleft:1450433564444327946>"
    EMOJI_CHECK = "<:ch:1481722599590334565>"
    EMOJI_CROSS = "<:cr:1481722596327297177>"
    EMOJI_WARNING = "<:wn:1520360511039082537>"
    EMOJI_CLOCK = "<:cl:1481722597312958485>"
    EMOJI_BANK = "🏦"
    EMOJI_CLIPBOARD = "📋"
    EMOJI_NETWORTH = "<:cobo:1493663694289371360>"
    EMOJI_SWORDS = "⚔️"
    EMOJI_BULLET = "<:pending:1505930291175358665>"
    EMOJI_SHOP = "🛒"
    EMOJI_FISH_ROD = "🎣"
    EMOJI_PICKAXE = "⛏️"
    EMOJI_LOCK = "🔒"
    EMOJI_GUARD = "🐕"
    EMOJI_SCARF = "🧣"
    EMOJI_STRAW = "🌾"
    EMOJI_KRILL = "🦐"
    EMOJI_STARS = "✨"
    EMOJI_COFFEE = "☕"
    EMOJI_ICE = "🧊"
    EMOJI_RING = "💍"
    EMOJI_CROWN = "👑"
    EMOJI_FISH = "🐟"
    EMOJI_DIAMOND = "💎"
    EMOJI_TROPHY = "🏆"
    EMOJI_MEDAL = "🏅"
    EMOJI_SHIELD = "🛡️"
    EMOJI_FIRE = "🔥"
    EMOJI_PENGUIN = "<:niteleft:1450433564444327946>"
    ITEMS_CATALOG = {}
    ItemDefinition = None

EMOJI_ID = "<:ID:1493663589246963812>"
EMOJI_USER = "🐧"

# Feature Gating Check
async def check_economy_active(interaction: discord.Interaction) -> bool:
    """Pebbles is user-wide (not per-server), so it is always active."""
    return True


# ==============================================================================
# Master Item Registry & Aliases
# ==============================================================================

SHOP_CATALOG: Dict[str, Dict[str, Any]] = {
    # --- Tools ---
    "fish_rod": {
        "id": "fish_rod",
        "name": "Fishing Rod",
        "category": "tools",
        "buy_price": 4500,
        "sell_price": 1500,
        "durability": 25,
        "max_durability": 25,
        "description": "A sturdy rod to fish for Antarctic silverfish, toothfish, and sunken relics.",
        "icon": EMOJI_FISH_ROD,
        "aliases": ["fishing_rod", "rod"]
    },
    "ice_pick": {
        "id": "ice_pick",
        "name": "Glacial Pickaxe",
        "category": "tools",
        "buy_price": 7000,
        "sell_price": 2300,
        "durability": 30,
        "max_durability": 30,
        "description": "A sharpened pickaxe to excavate geodes and fossils from ancient ice sheets.",
        "icon": EMOJI_PICKAXE,
        "aliases": ["pickaxe", "pick"]
    },

    # --- Defenses & Security Devices ---
    "padlock": {
        "id": "padlock",
        "name": "Ice Padlock",
        "category": "defense",
        "buy_price": 2000,
        "sell_price": 600,
        "durability": 1,
        "max_durability": 1,
        "description": "Secures your wallet against 1 robbery attempt. Shatters upon defending.",
        "icon": EMOJI_LOCK,
        "aliases": ["lock", "ice_padlock"]
    },
    "nest_guard": {
        "id": "nest_guard",
        "name": "Guard Penguin Pet",
        "category": "defense",
        "buy_price": 15000,
        "sell_price": 4500,
        "durability": 5,
        "max_durability": 5,
        "description": "Fierce guard penguin that fights off robbers and inflicts a double fine on the thief.",
        "icon": EMOJI_GUARD,
        "aliases": ["guard", "nestguard", "pet", "husky"]
    },
    "warm_scarf": {
        "id": "warm_scarf",
        "name": "Polar Fleece Scarf",
        "category": "defense",
        "buy_price": 3500,
        "sell_price": 1000,
        "durability": 10,
        "max_durability": 10,
        "description": "Keeps you cozy along blustery shores; protects from injury during /search.",
        "icon": EMOJI_SCARF,
        "aliases": ["scarf", "polar_scarf"]
    },

    # --- Upgrades ---
    "straw": {
        "id": "straw",
        "name": "Nesting Straw",
        "category": "upgrades",
        "buy_price": 8000,
        "sell_price": 2500,
        "description": "Soft insulating straw. Permanently expands nest bank capacity by +15,000 pebbles.",
        "icon": EMOJI_STRAW,
        "aliases": ["nesting_straw", "banknote", "upgrade"]
    },

    # --- Consumables & Buffs ---
    "krill_snack": {
        "id": "krill_snack",
        "name": "Krill Snack",
        "category": "consumables",
        "buy_price": 1200,
        "sell_price": 400,
        "duration_sec": 3600,
        "description": "Nutrient-dense krill cluster. Boosts /work shift earnings by +25% for 1 hour.",
        "icon": EMOJI_KRILL,
        "aliases": ["snack", "krill"]
    },
    "lucky_pebble": {
        "id": "lucky_pebble",
        "name": "Lucky Pebble",
        "category": "consumables",
        "buy_price": 5000,
        "sell_price": 1500,
        "duration_sec": 1800,
        "description": "Smooth speckled stone. Boosts casino gambling luck and exploration drops for 30 minutes.",
        "icon": EMOJI_STARS,
        "aliases": ["lucky", "clover"]
    },
    "fish_bait": {
        "id": "fish_bait",
        "name": "Krill Bait",
        "category": "consumables",
        "buy_price": 250,
        "sell_price": 80,
        "description": "Premium fishing bait. Increases rare fish encounter rates by +35%.",
        "icon": EMOJI_FISH,
        "aliases": ["bait"]
    },
    "arctic_coffee": {
        "id": "arctic_coffee",
        "name": "Arctic Coffee",
        "category": "consumables",
        "buy_price": 3000,
        "sell_price": 900,
        "description": "Steaming hot thermal coffee. Instantly clears your /work shift cooldown.",
        "icon": EMOJI_COFFEE,
        "aliases": ["coffee"]
    },
    "glacial_ice": {
        "id": "glacial_ice",
        "name": "Glacial Ice",
        "category": "consumables",
        "buy_price": 8500,
        "sell_price": 2500,
        "description": "Preserving ice. Protects or restores a broken daily streak within 48 hours.",
        "icon": EMOJI_ICE,
        "aliases": ["ice"]
    },

    # --- Courtship & Proposals ---
    "smooth_peb": {
        "id": "smooth_peb",
        "name": "Smooth Courtship Pebble",
        "category": "courtship",
        "buy_price": 1000,
        "sell_price": 500,
        "description": "Pristine volcanic stone. Used with /pebbles marriage propose to propose lifelong partnership.",
        "icon": EMOJI_PEBBLE,
        "aliases": ["smooth_pebble", "pebble"]
    },
    "polished_pebble": {
        "id": "polished_pebble",
        "name": "Polished Pebble",
        "category": "courtship",
        "buy_price": 5000,
        "sell_price": 2500,
        "description": "Hand-buffed to a mirror-like gloss. Starts marriage at Level 2 (+35% bank capacity).",
        "icon": EMOJI_STARS,
        "aliases": ["polished"]
    },
    "shiny_ring": {
        "id": "shiny_ring",
        "name": "Diamond Pebble Ring",
        "category": "courtship",
        "buy_price": 25000,
        "sell_price": 12500,
        "description": "Forged from deep glacial ice and diamonds. Unlocks Level 5 marriage bond & badge.",
        "icon": EMOJI_RING,
        "aliases": ["ring", "shiny_pebble_ring"]
    },
    "golden_band": {
        "id": "golden_band",
        "name": "Golden Pebble Band",
        "category": "courtship",
        "buy_price": 100000,
        "sell_price": 50000,
        "description": "Imperial 24-karat gold band encrusted with radiant pebbles. Starts at Level 10 (+100% bank capacity).",
        "icon": EMOJI_CROWN,
        "aliases": ["band", "gold_band"]
    },

    # --- Prestige Collectibles ---
    "golden_crown": {
        "id": "golden_crown",
        "name": "Golden Emperor Crown",
        "category": "courtship",
        "buy_price": 1000000,
        "sell_price": 500000,
        "description": "Legendary crown of the Antarctic colony. The ultimate symbol of pebble supremacy.",
        "icon": EMOJI_CROWN,
        "aliases": ["crown", "emperor_crown"]
    },

    # --- Gathered Resources (Sellable only) ---
    "common_fish": {
        "id": "common_fish",
        "name": "Antarctic Silverfish",
        "category": "resources",
        "buy_price": None,
        "sell_price": 120,
        "description": "A small silvery fish caught off the colony coast.",
        "icon": EMOJI_FISH,
        "aliases": ["silverfish", "fish"]
    },
    "rare_cod": {
        "id": "rare_cod",
        "name": "Antarctic Toothfish",
        "category": "resources",
        "buy_price": None,
        "sell_price": 450,
        "description": "A prized, hefty deep-sea catch from under the ice shelf.",
        "icon": EMOJI_FISH,
        "aliases": ["toothfish", "cod"]
    },
    "ice_geode": {
        "id": "ice_geode",
        "name": "Sparkling Ice Geode",
        "category": "resources",
        "buy_price": None,
        "sell_price": 350,
        "description": "A hollow rock filled with sparkling glacial crystal formations.",
        "icon": EMOJI_DIAMOND,
        "aliases": ["geode"]
    },
    "ancient_fossil": {
        "id": "ancient_fossil",
        "name": "Prehistoric Penguin Fossil",
        "category": "resources",
        "buy_price": None,
        "sell_price": 1200,
        "description": "A preserved fossil of an ancient giant penguin ancestor.",
        "icon": EMOJI_TROPHY,
        "aliases": ["fossil", "trilobite"]
    },
    "pebble_cluster": {
        "id": "pebble_cluster",
        "name": "Rough Pebble Cluster",
        "category": "resources",
        "buy_price": None,
        "sell_price": 60,
        "description": "A cluster of rough pebbles excavated from the frozen earth.",
        "icon": EMOJI_PEBBLE,
        "aliases": ["cluster"]
    },
    "seaweed": {
        "id": "seaweed",
        "name": "Antarctic Kelp",
        "category": "resources",
        "buy_price": None,
        "sell_price": 25,
        "description": "Salty nutrient-rich kelp washed ashore by high tides.",
        "icon": EMOJI_STRAW,
        "aliases": ["kelp"]
    },
    "ancient_shell": {
        "id": "ancient_shell",
        "name": "Ancient Spiral Shell",
        "category": "resources",
        "buy_price": None,
        "sell_price": 600,
        "description": "A lustrous spiral shell preserved from an ancient warm era.",
        "icon": EMOJI_MEDAL,
        "aliases": ["shell"]
    },
}


# Use the central gathering definitions for expedition loot, including resources
# that previously lacked shop entries. Preserve useful existing aliases.
for _resource_id in ("glacier_salmon", "emperor_squid", "sunken_bottle", "pebble_cluster", "uncut_diamond"):
    _resource = ITEMS_CATALOG.get(_resource_id)
    if _resource is not None:
        SHOP_CATALOG[_resource_id] = {
            **SHOP_CATALOG.get(_resource_id, {}),
            "id": _resource_id, "name": _resource.name, "category": "resources",
            "buy_price": None, "sell_price": _resource.sell_price,
            "description": _resource.description, "icon": EMOJI_PEBBLE,
            "aliases": SHOP_CATALOG.get(_resource_id, {}).get("aliases", []),
        }


def resolve_item(query: str) -> Optional[Dict[str, Any]]:
    """Resolves an item query by exact ID, alias, or case-insensitive name match."""
    q = query.strip().lower().replace(" ", "_")
    if q in SHOP_CATALOG:
        return SHOP_CATALOG[q]

    for item_id, item in SHOP_CATALOG.items():
        if q == item_id.lower():
            return item
        if q == item["name"].lower().replace(" ", "_"):
            return item
        for alias in item.get("aliases", []):
            if q == alias.lower():
                return item

    for item_id, item in SHOP_CATALOG.items():
        if q in item_id.lower() or q in item["name"].lower():
            return item
    return None


def _loc(key: str, lang: str = "en", fallback: str = "", **kwargs: Any) -> str:
    """Safely retrieves a localized string with robust fallback."""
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


def _parse_datetime(val: Any) -> Optional[datetime.datetime]:
    if val is None:
        return None
    if isinstance(val, datetime.datetime):
        return val
    if isinstance(val, (int, float)):
        return datetime.datetime.fromtimestamp(val, tz=datetime.timezone.utc)
    if isinstance(val, str):
        try:
            return datetime.datetime.fromisoformat(val)
        except Exception:
            try:
                return datetime.datetime.strptime(val, "%Y-%m-%d %H:%M:%S").replace(tzinfo=datetime.timezone.utc)
            except Exception:
                return None
    return None


# ==============================================================================
# Database Persistence Adapter & Concurrency Locks
# ==============================================================================

_USER_LOCKS: Dict[int, asyncio.Lock] = {}

def _get_user_lock(user_id: int) -> asyncio.Lock:
    if user_id not in _USER_LOCKS:
        _USER_LOCKS[user_id] = asyncio.Lock()
    return _USER_LOCKS[user_id]


async def _get_db():
    try:
        from pebbles_db import pebbles_db
        await pebbles_db.ensure_tables()
        return pebbles_db
    except Exception:
        pass
    try:
        from core.db_manager import db
        return db
    except Exception:
        return None


async def get_user_account_data(user_id: int) -> Dict[str, Any]:
    """Retrieves full account and economy record for a user."""
    db_inst = await _get_db()

    # 1. Try relational pebbles_db
    if hasattr(db_inst, "get_account"):
        try:
            acc = await db_inst.get_account(user_id)
            if acc:
                job_shifts = getattr(acc, "job_shifts", 0)
                job_title = getattr(acc, "job_id", "krill_sifter").replace("_", " ").title()
                try:
                    from pebbles_earning import get_career_for_shifts
                    job_title = get_career_for_shifts(job_shifts)["title"]
                except Exception:
                    pass
                return {
                    "wallet": getattr(acc, "wallet_balance", 500),
                    "bank": getattr(acc, "bank_balance", 0),
                    "capacity": getattr(acc, "bank_capacity", 2500),
                    "level": getattr(acc, "level", 1),
                    "xp": getattr(acc, "total_earned", 0),
                    "job": job_title,
                    "job_xp": job_shifts,
                    "daily_streak": getattr(acc, "daily_streak", 0),
                    "spouse_id": getattr(acc, "spouse_id", None),
                    "love_meter": getattr(acc, "love_meter", 0),
                }
        except Exception:
            pass

    # 2. Fallback to core db_manager JSONB / mock
    if db_inst and hasattr(db_inst, "get_user_info"):
        data = await db_inst.get_user_info(user_id, "pebbles") or {}
        return {
            "wallet": data.get("wallet", 500),
            "bank": data.get("bank", 0),
            "capacity": data.get("capacity", 2500),
            "level": data.get("level", 1),
            "xp": data.get("xp", 0),
            "job": data.get("job", "Pebble Sorter"),
            "job_xp": data.get("job_xp", 0),
            "daily_streak": data.get("daily_streak", 0),
            "spouse_id": data.get("marriage", {}).get("partner_id") if isinstance(data.get("marriage"), dict) else None,
            "love_meter": data.get("marriage", {}).get("love", 0) if isinstance(data.get("marriage"), dict) else 0,
        }

    return {"wallet": 500, "bank": 0, "capacity": 2500, "level": 1, "xp": 0, "job": "Pebble Sorter", "job_xp": 0, "daily_streak": 0}


async def get_user_inventory_data(user_id: int) -> Dict[str, Dict[str, Any]]:
    """Retrieves user's inventory dictionary: {item_id: {quantity: N, durability: D}}."""
    db_inst = await _get_db()

    if hasattr(db_inst, "get_inventory"):
        try:
            inv_list = await db_inst.get_inventory(user_id)
            res = {}
            for row in inv_list:
                item_id = getattr(row, "item_id", None) or (row.get("item_id") if isinstance(row, dict) else None)
                qty = getattr(row, "quantity", None) or (row.get("quantity", 0) if isinstance(row, dict) else 0)
                dur = getattr(row, "durability", None) or (row.get("durability") if isinstance(row, dict) else None)
                if item_id and qty > 0:
                    res[item_id] = {"quantity": qty, "durability": dur}
            return res
        except Exception:
            pass

    if db_inst and hasattr(db_inst, "get_user_info"):
        data = await db_inst.get_user_info(user_id, "pebbles") or {}
        return data.get("inventory", {})

    return {}


async def get_user_active_buffs(user_id: int) -> Dict[str, Any]:
    """Retrieves active buffs: {buff_id: expires_timestamp_utc}."""
    db_inst = await _get_db()

    if hasattr(db_inst, "acquire"):
        try:
            async with db_inst.acquire() as conn:
                rows = await conn.fetch("""
                    SELECT buff_type, expires_at FROM pebbles_active_buffs
                    WHERE user_id = $1
                """, user_id)
                res = {}
                now_ts = datetime.datetime.now(datetime.timezone.utc).timestamp()
                for r in rows:
                    b_type = r["buff_type"]
                    exp = _parse_datetime(r["expires_at"])
                    if exp and exp.timestamp() > now_ts:
                        res[b_type] = exp.timestamp()
                return res
        except Exception:
            pass

    if db_inst and hasattr(db_inst, "get_user_info"):
        data = await db_inst.get_user_info(user_id, "pebbles") or {}
        buffs = data.get("active_buffs", {})
        now_ts = datetime.datetime.now(datetime.timezone.utc).timestamp()
        return {k: v for k, v in buffs.items() if (v if isinstance(v, (int, float)) else v.get("expires_at", 0)) > now_ts}

    return {}


async def get_user_protections(user_id: int) -> Dict[str, Any]:
    """Retrieves user protections (padlock, nest_guard)."""
    inv = await get_user_inventory_data(user_id)
    protections = {}
    if "padlock" in inv and inv["padlock"].get("quantity", 0) > 0:
        protections["padlock"] = {"active": True, "durability": 1}
    if "nest_guard" in inv and inv["nest_guard"].get("quantity", 0) > 0:
        dur = inv["nest_guard"].get("durability") or 5
        protections["nest_guard"] = {"active": True, "durability": dur}

    # Also check JSONB fallback if applicable
    db_inst = await _get_db()
    if db_inst and hasattr(db_inst, "get_user_info"):
        try:
            data = await db_inst.get_user_info(user_id, "pebbles") or {}
            protections.update(data.get("protections", {}))
        except Exception:
            pass

    return protections


async def atomic_modify_wallet_and_inventory(
    user_id: int,
    wallet_delta: int,
    item_id: Optional[str] = None,
    item_qty_delta: int = 0,
    durability: Optional[int] = None,
    capacity_delta: int = 0,
    new_buff: Optional[Tuple[str, float]] = None,
    new_protection: Optional[Tuple[str, Dict[str, Any]]] = None,
) -> Tuple[bool, str, int, Dict[str, Any]]:
    """
    Atomically updates user's wallet, inventory, capacity, buffs, and protections.
    Protected by user-level asyncio lock to prevent double-spending or race conditions.
    Returns (success, error_message, new_wallet, updated_inventory).
    """
    lock = _get_user_lock(user_id)
    async with lock:
        db_inst = await _get_db()

        # 1. Primary: relational pebbles_db
        if hasattr(db_inst, "atomic_debit_wallet") and hasattr(db_inst, "modify_item"):
            await db_inst.get_account(user_id)
            error = ""
            async with db_inst.acquire() as conn:
                async with conn.transaction():
                    account = await conn.fetchrow(
                        "SELECT wallet_balance FROM pebbles_accounts WHERE user_id = $1 FOR UPDATE", user_id
                    )
                    wallet = int(account["wallet_balance"])
                    if wallet + wallet_delta < 0:
                        error = "insufficient_wallet"
                    if not error and item_id and item_qty_delta < 0:
                        removed = await conn.fetchrow("""
                            UPDATE pebbles_inventory SET quantity = quantity + $3,
                                updated_at = CURRENT_TIMESTAMP
                            WHERE user_id = $1 AND item_id = $2 AND quantity >= -$3
                            RETURNING quantity
                        """, user_id, item_id, item_qty_delta)
                        if removed is None:
                            error = "not_enough_items"
                        else:
                            if int(removed["quantity"]) <= 0:
                                await conn.execute("""
                                    DELETE FROM pebbles_inventory
                                    WHERE user_id = $1 AND item_id = $2
                                """, user_id, item_id)
                            await conn.execute("""
                                INSERT INTO pebbles_discoveries (user_id, discovery_id) VALUES ($1, $2)
                                ON CONFLICT (user_id, discovery_id) DO NOTHING
                            """, user_id, item_id)
                    if not error:
                        if item_id and item_qty_delta > 0:
                            await conn.execute("""
                                INSERT INTO pebbles_inventory (user_id, item_id, quantity, durability)
                                VALUES ($1, $2, $3, $4)
                                ON CONFLICT (user_id, item_id) DO UPDATE
                                SET quantity = pebbles_inventory.quantity + $3,
                                    durability = COALESCE($4, pebbles_inventory.durability),
                                    updated_at = CURRENT_TIMESTAMP
                            """, user_id, item_id, item_qty_delta, durability)
                            await conn.execute("""
                                INSERT INTO pebbles_discoveries (user_id, discovery_id) VALUES ($1, $2)
                                ON CONFLICT (user_id, discovery_id) DO NOTHING
                            """, user_id, item_id)
                        await conn.execute("""
                            UPDATE pebbles_accounts SET wallet_balance = wallet_balance + $2,
                                bank_capacity = bank_capacity + $3,
                                total_earned = total_earned + $4, total_spent = total_spent + $5,
                                updated_at = CURRENT_TIMESTAMP WHERE user_id = $1
                        """, user_id, wallet_delta, max(0, capacity_delta), max(0, wallet_delta), max(0, -wallet_delta))
                        if new_buff:
                            b_name, b_dur = new_buff
                            exp_dt = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=b_dur)
                            await conn.execute("""
                                INSERT INTO pebbles_active_buffs (user_id, buff_type, expires_at) VALUES ($1, $2, $3)
                                ON CONFLICT (user_id, buff_type) DO UPDATE SET expires_at = $3
                            """, user_id, b_name, exp_dt)
                        if new_protection:
                            p_name, p_data = new_protection
                            await conn.execute("""
                                UPDATE pebbles_inventory SET durability = $3, updated_at = CURRENT_TIMESTAMP
                                WHERE user_id = $1 AND item_id = $2
                            """, user_id, p_name, p_data.get("durability", 1))
                        elif item_id and durability is not None and item_qty_delta <= 0:
                            await conn.execute("""
                                UPDATE pebbles_inventory SET durability = $3, updated_at = CURRENT_TIMESTAMP
                                WHERE user_id = $1 AND item_id = $2
                            """, user_id, item_id, durability)
            acc_final = await db_inst.get_account(user_id)
            inv_final = await get_user_inventory_data(user_id)
            return not error, error, acc_final.wallet_balance, inv_final

        # 2. Secondary: JSONB / MockDB transaction update
        if db_inst and hasattr(db_inst, "get_user_info"):
            data = await db_inst.get_user_info(user_id, "pebbles") or {}
            wallet = data.get("wallet", 500)
            bank = data.get("bank", 0)
            capacity = data.get("capacity", 2500)
            inv = data.get("inventory", {})
            buffs = data.get("active_buffs", {})
            protections = data.get("protections", {})

            # Wallet validation
            new_wallet = wallet + wallet_delta
            if new_wallet < 0:
                return False, "insufficient_wallet", wallet, inv

            # Inventory deduction validation
            if item_id and item_qty_delta < 0:
                curr_qty = inv.get(item_id, {}).get("quantity", 0)
                if curr_qty < abs(item_qty_delta):
                    return False, "not_enough_items", wallet, inv

            # Apply inventory change
            if item_id and item_qty_delta != 0:
                curr = inv.get(item_id, {"quantity": 0, "durability": None})
                curr_qty = curr.get("quantity", 0) + item_qty_delta
                if curr_qty <= 0:
                    inv.pop(item_id, None)
                else:
                    curr["quantity"] = curr_qty
                    if durability is not None:
                        curr["durability"] = durability
                    inv[item_id] = curr

            # Apply capacity change
            if capacity_delta != 0:
                capacity = max(capacity, capacity + capacity_delta)

            # Apply buff
            now_ts = datetime.datetime.now(datetime.timezone.utc).timestamp()
            if new_buff:
                b_name, b_duration = new_buff
                curr_expiry = buffs.get(b_name, 0)
                if isinstance(curr_expiry, dict):
                    curr_expiry = curr_expiry.get("expires_at", 0)
                base_time = max(now_ts, curr_expiry)
                buffs[b_name] = base_time + b_duration

            # Apply protection
            if new_protection:
                p_name, p_data = new_protection
                protections[p_name] = p_data

            # Clean expired buffs
            clean_buffs = {k: v for k, v in buffs.items() if (v if isinstance(v, (int, float)) else v.get("expires_at", 0)) > now_ts}

            data["wallet"] = new_wallet
            data["bank"] = bank
            data["capacity"] = capacity
            data["inventory"] = inv
            data["active_buffs"] = clean_buffs
            data["protections"] = protections

            await db_inst.save_user_info(user_id, "pebbles", data)
            return True, "", new_wallet, inv

        return False, "no_database", 0, {}


# ==============================================================================
# Security Devices API (Padlock & Nest Guard Pet)
# ==============================================================================

async def check_security_defense(victim_id: int) -> Tuple[bool, Optional[str], Optional[str], float]:
    """
    Checks if a victim is protected by a security device when targeted by /rob.
    Returns: (is_defended, device_id, device_name, fine_multiplier)
    - Padlock: Absorbs 1 rob attempt (shatters upon defense).
    - Nest Guard Pet: Fights off robber, charges decrease, robber pays 2x fine!
    """
    lock = _get_user_lock(victim_id)
    async with lock:
        db_inst = await _get_db()

        # 1. Relational pebbles_db implementation
        if hasattr(db_inst, "acquire"):
            try:
                async with db_inst.acquire() as conn:
                    async with conn.transaction():
                        # Check Nest Guard Pet
                        ng_row = await conn.fetchrow("""
                            SELECT quantity, durability FROM pebbles_inventory
                            WHERE user_id = $1 AND item_id = 'nest_guard' AND quantity > 0
                        """, victim_id)
                        if ng_row:
                            dur = ng_row.get("durability")
                            if dur is None:
                                dur = 5
                            dur -= 1
                            if dur <= 0:
                                new_qty = ng_row["quantity"] - 1
                                if new_qty <= 0:
                                    await conn.execute("DELETE FROM pebbles_inventory WHERE user_id = $1 AND item_id = 'nest_guard'", victim_id)
                                else:
                                    await conn.execute("UPDATE pebbles_inventory SET quantity = $2, durability = 5, updated_at = CURRENT_TIMESTAMP WHERE user_id = $1 AND item_id = 'nest_guard'", victim_id, new_qty)
                            else:
                                await conn.execute("UPDATE pebbles_inventory SET durability = $2, updated_at = CURRENT_TIMESTAMP WHERE user_id = $1 AND item_id = 'nest_guard'", victim_id, dur)
                            return True, "nest_guard", "Guard Penguin Pet", 2.0

                        # Check Padlock
                        pad_row = await conn.fetchrow("""
                            SELECT quantity FROM pebbles_inventory
                            WHERE user_id = $1 AND item_id = 'padlock' AND quantity > 0
                        """, victim_id)
                        if pad_row:
                            new_qty = pad_row["quantity"] - 1
                            if new_qty <= 0:
                                await conn.execute("DELETE FROM pebbles_inventory WHERE user_id = $1 AND item_id = 'padlock'", victim_id)
                            else:
                                await conn.execute("UPDATE pebbles_inventory SET quantity = $2, updated_at = CURRENT_TIMESTAMP WHERE user_id = $1 AND item_id = 'padlock'", victim_id, new_qty)
                            return True, "padlock", "Ice Padlock", 1.0
            except Exception:
                pass

        # 2. JSONB / MockDB Fallback
        if db_inst and hasattr(db_inst, "get_user_info"):
            data = await db_inst.get_user_info(victim_id, "pebbles") or {}
            inv = data.get("inventory", {})

            # Check Nest Guard
            if "nest_guard" in inv and inv["nest_guard"].get("quantity", 0) > 0:
                ng = inv["nest_guard"]
                dur = ng.get("durability") or 5
                dur -= 1
                if dur <= 0:
                    new_qty = ng.get("quantity", 1) - 1
                    if new_qty <= 0:
                        inv.pop("nest_guard", None)
                    else:
                        inv["nest_guard"] = {"quantity": new_qty, "durability": 5}
                else:
                    inv["nest_guard"]["durability"] = dur
                data["inventory"] = inv
                await db_inst.save_user_info(victim_id, "pebbles", data)
                return True, "nest_guard", "Guard Penguin Pet", 2.0

            # Check Padlock
            if "padlock" in inv and inv["padlock"].get("quantity", 0) > 0:
                new_qty = inv["padlock"].get("quantity", 1) - 1
                if new_qty <= 0:
                    inv.pop("padlock", None)
                else:
                    inv["padlock"]["quantity"] = new_qty
                data["inventory"] = inv
                await db_inst.save_user_info(victim_id, "pebbles", data)
                return True, "padlock", "Ice Padlock", 1.0

        return False, None, None, 1.0


async def get_user_security_status(user_id: int) -> Dict[str, Any]:
    """Retrieves current security defenses status for profile and inspection."""
    protections = await get_user_protections(user_id)
    inv = await get_user_inventory_data(user_id)

    has_padlock = bool(protections.get("padlock")) or ("padlock" in inv and inv["padlock"].get("quantity", 0) > 0)
    has_guard = bool(protections.get("nest_guard")) or ("nest_guard" in inv and inv["nest_guard"].get("quantity", 0) > 0)
    guard_charges = protections.get("nest_guard", {}).get("durability") or inv.get("nest_guard", {}).get("durability", 5)

    return {
        "padlock_active": has_padlock,
        "nest_guard_active": has_guard,
        "nest_guard_charges": guard_charges if has_guard else 0,
    }


# ==============================================================================
# UI Components V2 Views: ShopView, InventoryView, ProfileView
# ==============================================================================

class BuyQuantityModal(ui.Modal):
    """Discord Modal prompting user for a custom quantity to purchase."""

    def __init__(self, cog: "PebblesShopCog", item_id: str, item_name: str, item_price: int, lang: str):
        super().__init__(title=_loc("pebbles.shop.buy_modal_title", lang, "Buy {item}", item=item_name)[:45])
        self.cog = cog
        self.item_id = item_id
        self.item_price = item_price
        self.lang = lang

        self.quantity_input = ui.TextInput(
            label=_loc("pebbles.shop.buy_modal_label", lang, "Quantity"),
            placeholder=_loc("pebbles.shop.buy_modal_placeholder", lang, "Enter quantity to purchase (1-100)..."),
            default="1",
            min_length=1,
            max_length=4,
            required=True
        )
        self.add_item(self.quantity_input)

    async def on_submit(self, interaction: discord.Interaction):
        val = self.quantity_input.value.strip()
        try:
            qty = int(val)
            if qty <= 0:
                raise ValueError()
        except ValueError:
            msg = _loc("pebbles.errors.invalid_amount", self.lang, "Please enter a valid, positive integer quantity.")
            await interaction.response.send_message(view=template.error(title=_loc("pebbles.titles.invalid_quantity", self.lang, "Invalid Quantity"), message=msg), ephemeral=True)
            return

        await self.cog.execute_buy(interaction, self.item_id, qty)


class ShopView(ui.LayoutView):
    """
    Paginated Components V2 catalog container with item select dropdown,
    Buy 1 button, Buy Custom button, and page navigation.
    """

    def __init__(
        self,
        cog: "PebblesShopCog",
        user: Union[discord.User, discord.Member],
        items: List[Dict[str, Any]],
        user_wallet: int,
        category: str = "all",
        lang: str = "en",
        items_per_page: int = 4,
        timeout: float = 180.0,
        discount_rate: float = 0.0,
        vote_hint: Optional[str] = None,
    ):
        super().__init__(timeout=timeout)
        self.cog = cog
        self.user = user
        self.user_id = user.id
        self.items = items
        self.user_wallet = user_wallet
        self.category = category
        self.lang = lang
        self.items_per_page = max(1, items_per_page)
        self.discount_rate = float(discount_rate or 0.0)
        self.vote_hint = vote_hint
        self.current_page = 0
        self.total_pages = max(1, math.ceil(len(self.items) / self.items_per_page))
        self.selected_item_id = self.items[0]["id"] if self.items else None
        self.message: Optional[discord.Message] = None

        self.build_ui()

    def _get_page_items(self) -> List[Dict[str, Any]]:
        start = self.current_page * self.items_per_page
        return self.items[start : start + self.items_per_page]

    def build_ui(self) -> None:
        self.clear_items()
        page_items = self._get_page_items()

        cat_display = self.category.capitalize() if self.category != "all" else _loc("pebbles.shop.all_goods", self.lang, "All Goods")
        title = _loc("pebbles.shop.title", self.lang, "Antarctic Pebble Emporium")
        wallet_str = _loc("pebbles.shop.wallet_label", self.lang, "Your Wallet")

        header_lines = [
            f"# {title} — {cat_display}",
            f"{EMOJI_PEBBLE} **{wallet_str}:** {self.user_wallet:,} Pebbles",
        ]
        if self.discount_rate > 0:
            pct = int(round(self.discount_rate * 100))
            banner = _loc("pebbles.vote.shop_discount_banner", self.lang, "{percent}% Top.gg voter discount active!", percent=pct)
            header_lines.append(f"{EMOJI_STARS} **{banner}**")
        header_lines.append("")

        if not page_items:
            empty_msg = _loc("pebbles.shop.empty", self.lang, "No items available in this category.")
            header_lines.append(f"*{empty_msg}*")
        else:
            for item in page_items:
                name = item["name"]
                price = item["buy_price"]
                desc = item["description"]
                icon = item.get("icon", EMOJI_PEBBLE)
                item_id = item["id"]
                if self.discount_rate > 0:
                    eff_price = calculate_discounted_price(price, self.discount_rate)
                    price_str = f"~~{price:,}~~ **{eff_price:,}** Pebbles"
                else:
                    price_str = f"{price:,} Pebbles"
                header_lines.append(f"{EMOJI_BULLET} {icon} **{name}** (`{item_id}`) — {EMOJI_PEBBLE} {price_str}\n-# {desc}")

        footer_hint = _loc("pebbles.shop.footer_hint", self.lang, "Select an item below to buy or inspect")
        footer_text = _loc("pebbles.shop.page_footer", self.lang, "Page {page}/{total} • {hint}", page=self.current_page + 1, total=self.total_pages, hint=footer_hint)
        footer_text = append_vote_hint(footer_text, self.vote_hint) or footer_text

        container = ui.Container(
            ui.TextDisplay(content="\n".join(header_lines)),
            ui.Separator(visible=True),
            ui.TextDisplay(content=f"-# {footer_text}"),
            accent_colour=discord.Colour.gold(),
        )
        self.add_item(container)

        # Select dropdown for current page items
        if page_items:
            options = []
            for item in page_items:
                i_id = item["id"]
                name = item["name"]
                price = item["buy_price"]
                eff_price = calculate_discounted_price(price, self.discount_rate) if self.discount_rate > 0 else price
                is_selected = (i_id == self.selected_item_id)
                options.append(
                    discord.SelectOption(
                        label=name[:100],
                        value=i_id,
                        description=f"{eff_price:,} Pebbles — {item.get('category', 'item').capitalize()}"[:100],
                        default=is_selected,
                    )
                )

            select = ui.Select(
                placeholder=_loc("pebbles.shop.select_placeholder", self.lang, "Choose an item to purchase..."),
                options=options,
                custom_id="shop_item_select",
            )

            async def _on_select(interaction: discord.Interaction):
                self.selected_item_id = select.values[0]
                self.build_ui()
                await interaction.response.edit_message(view=self)

            select.callback = _on_select
            self.add_item(ui.ActionRow(select))

        # Action Buttons Row
        action_buttons: List[ui.Item] = []

        if self.total_pages > 1:
            btn_prev = ui.Button(
                label="<",
                style=discord.ButtonStyle.secondary,
                disabled=(self.current_page <= 0),
                custom_id="shop_prev",
            )
            btn_page = ui.Button(
                label=f"{self.current_page + 1}/{self.total_pages}",
                style=discord.ButtonStyle.secondary,
                disabled=True,
                custom_id="shop_page_indicator",
            )
            btn_next = ui.Button(
                label=">",
                style=discord.ButtonStyle.secondary,
                disabled=(self.current_page >= self.total_pages - 1),
                custom_id="shop_next",
            )

            async def _prev_page(interaction: discord.Interaction):
                if self.current_page > 0:
                    self.current_page -= 1
                    p_items = self._get_page_items()
                    if p_items:
                        self.selected_item_id = p_items[0]["id"]
                    self.build_ui()
                    await interaction.response.edit_message(view=self)

            async def _next_page(interaction: discord.Interaction):
                if self.current_page < self.total_pages - 1:
                    self.current_page += 1
                    p_items = self._get_page_items()
                    if p_items:
                        self.selected_item_id = p_items[0]["id"]
                    self.build_ui()
                    await interaction.response.edit_message(view=self)

            btn_prev.callback = _prev_page
            btn_next.callback = _next_page
            action_buttons.extend([btn_prev, btn_page, btn_next])

        # Buy 1 button
        btn_buy_one = ui.Button(
            label=_loc("pebbles.buttons.buy_one", self.lang, "Buy 1"),
            style=discord.ButtonStyle.success,
            disabled=(not page_items),
            custom_id="shop_buy_1",
        )

        async def _buy_one_click(interaction: discord.Interaction):
            if not self.selected_item_id:
                v = template.warning(
                    title=_loc("pebbles.titles.item_not_found", self.lang, "Item Not Found"),
                    message=_loc("pebbles.errors.select_item_first", self.lang, "Please select an item first.")
                )
                return await interaction.response.send_message(view=v, ephemeral=True)
            await self.cog.execute_buy(interaction, self.selected_item_id, 1)

        btn_buy_one.callback = _buy_one_click
        action_buttons.append(btn_buy_one)

        # Buy Custom Modal button
        btn_buy_custom = ui.Button(
            label=_loc("pebbles.buttons.buy_custom", self.lang, "Buy Amount..."),
            style=discord.ButtonStyle.secondary,
            disabled=(not page_items),
            custom_id="shop_buy_modal",
        )

        async def _buy_custom_click(interaction: discord.Interaction):
            if not self.selected_item_id:
                v = template.warning(
                    title=_loc("pebbles.titles.item_not_found", self.lang, "Item Not Found"),
                    message=_loc("pebbles.errors.select_item_first", self.lang, "Please select an item first.")
                )
                return await interaction.response.send_message(view=v, ephemeral=True)
            it = resolve_item(self.selected_item_id)
            name = it["name"] if it else self.selected_item_id
            price = it["buy_price"] if it else 0
            modal = BuyQuantityModal(self.cog, self.selected_item_id, name, price, self.lang)
            await interaction.response.send_modal(modal)

        btn_buy_custom.callback = _buy_custom_click
        action_buttons.append(btn_buy_custom)

        self.add_item(ui.ActionRow(*action_buttons))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            msg = _loc("ui.status.not_button_owner_general", self.lang, "This shop catalog belongs to another penguin.")
            v = template.error(
                title=_loc("pebbles.titles.channel_restricted", self.lang, "Interaction Restricted"),
                message=msg
            )
            await interaction.response.send_message(view=v, ephemeral=True)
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


class InventoryView(ui.LayoutView):
    """
    Paginated Components V2 backpack container displaying user items, quantities,
    durability bars, estimated market values, and active buffs.
    """

    def __init__(
        self,
        cog: "PebblesShopCog",
        target_user: Union[discord.User, discord.Member],
        inv_data: Dict[str, Dict[str, Any]],
        active_buffs: Dict[str, Any],
        viewer_id: int,
        lang: str = "en",
        items_per_page: int = 5,
        timeout: float = 180.0,
    ):
        super().__init__(timeout=timeout)
        self.cog = cog
        self.target_user = target_user
        self.inv_data = inv_data
        self.active_buffs = active_buffs
        self.viewer_id = viewer_id
        self.lang = lang
        self.items_per_page = max(1, items_per_page)
        self.current_page = 0
        self.message: Optional[discord.Message] = None

        # Build list of display items
        self.items_list = []
        for item_id, it_info in inv_data.items():
            qty = it_info.get("quantity", 0)
            if qty > 0:
                cat_info = resolve_item(item_id) or {
                    "id": item_id,
                    "name": item_id.replace("_", " ").title(),
                    "description": "Gathered item or consumable.",
                    "sell_price": 0,
                    "icon": EMOJI_PEBBLE,
                }
                self.items_list.append({
                    "id": item_id,
                    "name": cat_info["name"],
                    "quantity": qty,
                    "durability": it_info.get("durability"),
                    "max_durability": cat_info.get("max_durability", 25),
                    "sell_price": cat_info.get("sell_price", 0),
                    "description": cat_info.get("description", ""),
                    "icon": cat_info.get("icon", EMOJI_PEBBLE),
                })

        # Sort items: highest sell value first
        self.items_list.sort(key=lambda x: (x.get("sell_price") or 0), reverse=True)
        self.total_pages = max(1, math.ceil(len(self.items_list) / self.items_per_page))

        self.build_ui()

    def _get_page_items(self) -> List[Dict[str, Any]]:
        start = self.current_page * self.items_per_page
        return self.items_list[start : start + self.items_per_page]

    def build_ui(self) -> None:
        self.clear_items()
        page_items = self._get_page_items()

        total_items_count = sum(it["quantity"] for it in self.items_list)
        total_market_value = sum((it.get("sell_price") or 0) * it["quantity"] for it in self.items_list)

        title = _loc("pebbles.inventory.title", self.lang, "{user}'s Backpack", user=self.target_user.display_name)
        stats_line = _loc(
            "pebbles.inventory.stats_line",
            self.lang,
            "{clipboard} **Items Owned:** {count:,} • {networth} **Market Asset Value:** {value:,} {pebble}\n",
            clipboard="",
            count=total_items_count,
            networth=EMOJI_NETWORTH,
            value=total_market_value,
            pebble=EMOJI_PEBBLE,
        ).lstrip()
        header_lines = [
            f"# {title}",
            stats_line,
        ]

        if not page_items:
            empty_msg = _loc(
                "pebbles.inventory.empty",
                self.lang,
                "Your backpack is completely empty!\nVisit `/pebbles shop` to purchase supplies, or run `/pebbles earn fish` and `/pebbles earn dig` to collect resources."
            )
            header_lines.append(f"*{empty_msg}*")
        else:
            sell_label = _loc("pebbles.inventory.sell_value_label", self.lang, "Sell Value")
            dur_label = _loc("pebbles.inventory.durability", self.lang, "Durability")
            for it in page_items:
                name = it["name"]
                qty = it["quantity"]
                sell_val = (it.get("sell_price") or 0) * qty
                icon = it["icon"]
                item_id = it["id"]
                desc = it["description"]

                line = f"{EMOJI_BULLET} {icon} **{name}** (`{item_id}`) x{qty:,} — {sell_label}: {EMOJI_PEBBLE} {sell_val:,}"
                dur = it.get("durability")
                max_dur = it.get("max_durability", 25)
                if dur is not None:
                    pct = min(1.0, max(0.0, dur / max_dur)) if max_dur > 0 else 0
                    dur_bar = make_loading_bar(pct * 60, size=6)
                    line += f"\n-# {dur_label}: {dur}/{max_dur} {dur_bar}"
                else:
                    line += f"\n-# {desc}"
                header_lines.append(line)

        # Active buffs section
        if self.active_buffs:
            header_lines.append(_loc("pebbles.inventory.active_buffs_header", self.lang, "\n**Active Consumable Buffs:**"))
            now_ts = datetime.datetime.now(datetime.timezone.utc).timestamp()
            for b_name, b_val in self.active_buffs.items():
                exp = b_val if isinstance(b_val, (int, float)) else b_val.get("expires_at", 0)
                if exp > now_ts:
                    if b_name == "vote_earn_mult":
                        disp_name = _loc("pebbles.vote.buff_earn_mult_name", self.lang, "2x Vote Earn Multiplier")
                    elif b_name == "vote_shop_discount":
                        disp_name = _loc("pebbles.vote.buff_shop_discount_name", self.lang, "7% Vote Shop Discount")
                    else:
                        disp_name = b_name.replace("_", " ").title()
                    header_lines.append(_loc("pebbles.inventory.buff_expires", self.lang, "{clock} **{name}:** Expires <t:{exp}:R>", clock=EMOJI_CLOCK, name=disp_name, exp=int(exp)))

        content_str = "\n".join(header_lines)
        avatar_url = getattr(getattr(self.target_user, "display_avatar", None), "url", None)
        if avatar_url:
            sec = ui.Section(
                ui.TextDisplay(content=content_str),
                accessory=ui.Thumbnail(media=avatar_url)
            )
        else:
            sec = ui.TextDisplay(content=content_str)

        footer_text = _loc("pebbles.inventory.page_footer", self.lang, "Page {page}/{total} • User ID: {user_id}", page=self.current_page + 1, total=self.total_pages, user_id=self.target_user.id)
        container = ui.Container(
            sec,
            ui.Separator(visible=True),
            ui.TextDisplay(content=f"-# {EMOJI_ID} {footer_text}"),
            accent_colour=discord.Colour.teal(),
        )
        self.add_item(container)

        # Pagination Action Row
        if self.total_pages > 1:
            btn_prev = ui.Button(
                label="<",
                style=discord.ButtonStyle.secondary,
                disabled=(self.current_page <= 0),
                custom_id="inv_prev",
            )
            btn_page = ui.Button(
                label=f"{self.current_page + 1}/{self.total_pages}",
                style=discord.ButtonStyle.secondary,
                disabled=True,
                custom_id="inv_page_indicator",
            )
            btn_next = ui.Button(
                label=">",
                style=discord.ButtonStyle.secondary,
                disabled=(self.current_page >= self.total_pages - 1),
                custom_id="inv_next",
            )

            async def _prev_page(interaction: discord.Interaction):
                if self.current_page > 0:
                    self.current_page -= 1
                    self.build_ui()
                    await interaction.response.edit_message(view=self)

            async def _next_page(interaction: discord.Interaction):
                if self.current_page < self.total_pages - 1:
                    self.current_page += 1
                    self.build_ui()
                    await interaction.response.edit_message(view=self)

            btn_prev.callback = _prev_page
            btn_next.callback = _next_page
            self.add_item(ui.ActionRow(btn_prev, btn_page, btn_next))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.viewer_id:
            msg = _loc("ui.status.not_button_owner_general", self.lang, "This backpack view belongs to another penguin.")
            v = template.error(
                title=_loc("pebbles.titles.channel_restricted", self.lang, "Interaction Restricted"),
                message=msg
            )
            await interaction.response.send_message(view=v, ephemeral=True)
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


class ProfileView(ui.LayoutView):
    """
    Rich penguin dossier displaying wallet, bank, bank capacity bar, rank,
    career tier, marriage partner, active buffs, and unlockable badges.
    """

    def __init__(
        self,
        target_user: Union[discord.User, discord.Member],
        account_data: Dict[str, Any],
        inv_data: Dict[str, Dict[str, Any]],
        active_buffs: Dict[str, Any],
        protections: Dict[str, Any],
        rank: int = 1,
        marriage_info: Optional[Dict[str, Any]] = None,
        lang: str = "en",
    ):
        super().__init__(timeout=120.0)
        self.target_user = target_user
        self.account_data = account_data
        self.inv_data = inv_data
        self.active_buffs = active_buffs
        self.protections = protections
        self.rank = rank
        self.marriage_info = marriage_info
        self.lang = lang
        self.message: Optional[discord.Message] = None

        self.build_ui()

    def build_ui(self) -> None:
        self.clear_items()

        wallet = self.account_data.get("wallet", 500)
        bank = self.account_data.get("bank", 0)
        capacity = max(1, self.account_data.get("capacity", 2500))
        net_worth = wallet + bank
        level = self.account_data.get("level", 1)
        job = self.account_data.get("job", "Pebble Sorter")
        job_xp = self.account_data.get("job_xp", 0)
        streak = self.account_data.get("daily_streak", 0)

        # Bank capacity bar
        pct = min(1.0, max(0.0, bank / capacity))
        bank_bar = make_loading_bar(pct * 80, size=8)

        # Compute Badges
        badges = []
        if net_worth >= 500000 or "golden_crown" in self.inv_data:
            badges.append(f"{EMOJI_CROWN} {_loc('pebbles.profile.badges.emperor', self.lang, 'Emperor')}")
        if net_worth >= 50000:
            badges.append(f"{EMOJI_DIAMOND} {_loc('pebbles.profile.badges.high_roller', self.lang, 'High Roller')}")
        if wallet >= 10000:
            badges.append(f"{EMOJI_PEBBLE} {_loc('pebbles.profile.badges.pebble_hoarder', self.lang, 'Pebble Hoarder')}")
        if bank >= 35000:
            badges.append(f"{EMOJI_BANK} {_loc('pebbles.profile.badges.vault_master', self.lang, 'Vault Master')}")
        if self.marriage_info and self.marriage_info.get("partner_id"):
            badges.append(f"{EMOJI_RING} {_loc('pebbles.profile.badges.soulmates', self.lang, 'Soulmates')}")
        if "fish_rod" in self.inv_data:
            badges.append(f"{EMOJI_FISH_ROD} {_loc('pebbles.profile.badges.angler', self.lang, 'Angler')}")
        if "ice_pick" in self.inv_data:
            badges.append(f"{EMOJI_PICKAXE} {_loc('pebbles.profile.badges.miner', self.lang, 'Miner')}")
        if self.protections.get("padlock") or self.protections.get("nest_guard"):
            badges.append(f"{EMOJI_SHIELD} {_loc('pebbles.profile.badges.fortified', self.lang, 'Fortified')}")
        if streak >= 7:
            badges.append(f"{EMOJI_FIRE} {_loc('pebbles.profile.badges.loyal_bird', self.lang, 'Loyal Bird')}")
        if not badges:
            badges.append(f"{EMOJI_PENGUIN} {_loc('pebbles.profile.badges.young_waddler', self.lang, 'Young Waddler')}")
        badges_str = " • ".join(badges)

        # Marriage line
        if self.marriage_info and self.marriage_info.get("partner_id"):
            partner_id = self.marriage_info["partner_id"]
            m_level = self.marriage_info.get("level", 1)
            love = self.marriage_info.get("love", 100.0)
            partner_str = _loc("pebbles.profile.married_status", self.lang, "{ring} Married to <@{partner_id}> • Nest Level {level} • Love: {love:.0f}%", ring=EMOJI_RING, partner_id=partner_id, level=m_level, love=love)
        elif self.account_data.get("spouse_id"):
            spouse_id = self.account_data["spouse_id"]
            partner_str = _loc("pebbles.profile.married_simple", self.lang, "{ring} Married to <@{spouse_id}> • Love: {love}%", ring=EMOJI_RING, spouse_id=spouse_id, love=self.account_data.get("love_meter", 100))
        else:
            partner_str = _loc("pebbles.profile.single_status", self.lang, "{pebble} Single • Ready for Courtship (/pebbles marriage propose)", pebble=EMOJI_PEBBLE)

        # Defenses line
        sec_parts = []
        if self.protections.get("padlock") or ("padlock" in self.inv_data and self.inv_data["padlock"].get("quantity", 0) > 0):
            sec_parts.append(_loc("pebbles.profile.padlock_active", self.lang, "{lock} Ice Padlock (Active)", lock=EMOJI_LOCK))
        if self.protections.get("nest_guard") or ("nest_guard" in self.inv_data and self.inv_data["nest_guard"].get("quantity", 0) > 0):
            charges = self.protections.get("nest_guard", {}).get("durability") or self.inv_data.get("nest_guard", {}).get("durability", 5)
            sec_parts.append(_loc("pebbles.profile.guard_active", self.lang, "{guard} Guard Pet ({charges} charges)", guard=EMOJI_GUARD, charges=charges))
        defenses_str = " • ".join(sec_parts) if sec_parts else _loc("pebbles.profile.defenses_none", self.lang, "None (Vulnerable to /rob)")

        # Buffs line
        now_ts = datetime.datetime.now(datetime.timezone.utc).timestamp()
        buff_parts = []
        for b_name, b_val in self.active_buffs.items():
            exp = b_val if isinstance(b_val, (int, float)) else b_val.get("expires_at", 0)
            if exp > now_ts:
                if b_name == "vote_earn_mult":
                    disp_name = _loc("pebbles.vote.buff_earn_mult_name", self.lang, "2x Vote Earn Multiplier")
                elif b_name == "vote_shop_discount":
                    disp_name = _loc("pebbles.vote.buff_shop_discount_name", self.lang, "7% Vote Shop Discount")
                else:
                    disp_name = b_name.replace("_", " ").title()
                buff_parts.append(f"{disp_name} (<t:{int(exp)}:R>)")
        buffs_str = " • ".join(buff_parts) if buff_parts else _loc("pebbles.profile.buffs_none", self.lang, "None")

        # Dossier content
        dossier_title = _loc("pebbles.profile.title", self.lang, "Penguin Dossier: {user}", user=self.target_user.display_name)
        content_lines = [
            f"# {EMOJI_USER} {dossier_title}",
            _loc("pebbles.profile.wallet_line", self.lang, "{pebble} **Wallet:** {wallet:,} Pebbles", pebble=EMOJI_PEBBLE, wallet=wallet),
            _loc("pebbles.profile.bank_line", self.lang, "{bank} **Nest Vault:** {bank_val:,} / {capacity:,} Pebbles", bank=EMOJI_BANK, bank_val=bank, capacity=capacity),
            f"{bank_bar}",
            _loc("pebbles.profile.networth_line", self.lang, "{networth} **Total Net Worth:** {net_worth:,} Pebbles", networth=EMOJI_NETWORTH, net_worth=net_worth),
            _loc("pebbles.profile.career_line", self.lang, "\n**Career & Level:** Level {level} {job} (Shift XP: {job_xp:,})", level=level, job=job, job_xp=job_xp),
            _loc("pebbles.profile.streak_line", self.lang, "**Daily Streak:** {streak} days", streak=streak),
            _loc("pebbles.profile.partner_line", self.lang, "**Nest Partnership:** {partner}", partner=partner_str),
            _loc("pebbles.profile.defenses_line", self.lang, "**Security & Defenses:** {defenses}", defenses=defenses_str),
            _loc("pebbles.profile.buffs_line", self.lang, "**Active Buffs:** {buffs}", buffs=buffs_str),
            _loc("pebbles.profile.badges_line", self.lang, "\n**Earned Badges:** {badges}", badges=badges_str),
        ]

        avatar_url = getattr(getattr(self.target_user, "display_avatar", None), "url", None)
        if avatar_url:
            sec = ui.Section(
                ui.TextDisplay(content="\n".join(content_lines)),
                accessory=ui.Thumbnail(media=avatar_url)
            )
        else:
            sec = ui.TextDisplay(content="\n".join(content_lines))

        footer_text = _loc("pebbles.profile.footer", self.lang, "ID: {user_id} • Rank: #{rank} Global • Colony Member", user_id=self.target_user.id, rank=self.rank)
        container = ui.Container(
            sec,
            ui.Separator(visible=True),
            ui.TextDisplay(content=f"-# {EMOJI_ID} {footer_text}"),
            accent_colour=discord.Colour.gold(),
        )
        self.add_item(container)


# ==============================================================================
# PebblesShopCog Implementation
# ==============================================================================

class PebblesShopCog(commands.Cog, name="PebblesShop"):
    """
    Shop, items, inventory, item usage, and profile commands for Pebbles currency system.
    """

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        if hasattr(self.bot, "tree") and self.bot.tree is not None:
            self._register_slash_commands()

    async def cog_load(self) -> None:
        """Dynamically mounts shop commands when cog is loaded."""
        self._register_slash_commands()

    def cog_unload(self) -> None:
        """Cleanly unregisters shop subcommands on unload."""
        group = self.bot.tree.get_command("pebbles")
        if isinstance(group, app_commands.Group):
            shop_group = None
            for cmd in group.commands:
                if isinstance(cmd, app_commands.Group) and cmd.name == "shop":
                    shop_group = cmd
                    break
            if shop_group:
                for name in ["browse", "buy", "sell", "inventory", "use", "profile"]:
                    shop_group.remove_command(name)
                if getattr(self, "_added_group", False) and len(shop_group.commands) == 0:
                    group.remove_command("shop")

    def _register_slash_commands(self) -> None:
        """Dynamically registers shop subcommands onto the shared /pebbles shop subgroup."""
        if not hasattr(self.bot, "tree") or self.bot.tree is None:
            return
        group = get_or_create_pebbles_group(self.bot)

        # Get or create 'shop' subgroup under /pebbles
        shop_group = None
        for cmd in group.commands:
            if isinstance(cmd, app_commands.Group) and cmd.name == "shop":
                shop_group = cmd
                break
        if shop_group is None:
            shop_group = app_commands.Group(
                name="shop",
                description="Pebbles marketplace, inventory, and profile"
            )
            group.add_command(shop_group)
            self._added_group = True
        else:
            self._added_group = False

        existing_cmds = {c.name for c in shop_group.commands}

        # 1. /pebbles shop browse
        if "browse" not in existing_cmds:
            @app_commands.command(name="browse", description="Browse tools, defenses, consumables, and rings in the shop")
            @app_commands.describe(category="Filter items by category (all, tools, defense, consumables, upgrades, courtship)")
            @app_commands.choices(category=[
                app_commands.Choice(name="All Items", value="all"),
                app_commands.Choice(name="Tools & Gathering", value="tools"),
                app_commands.Choice(name="Defenses & Security", value="defense"),
                app_commands.Choice(name="Consumables & Buffs", value="consumables"),
                app_commands.Choice(name="Upgrades", value="upgrades"),
                app_commands.Choice(name="Courtship & Rings", value="courtship"),
            ])
            async def cmd_shop(interaction: discord.Interaction, category: Optional[str] = "all"):
                await self.shop(interaction, category)

            shop_group.add_command(cmd_shop)

        # 2. /pebbles shop buy
        if "buy" not in existing_cmds:
            @app_commands.command(name="buy", description="Purchase items from the shop using your wallet pebbles")
            @app_commands.describe(
                item_id="The item ID or name to purchase",
                quantity="Number of items to buy (default: 1)"
            )
            @app_commands.autocomplete(item_id=self._autocomplete_buy_item)
            async def cmd_buy(interaction: discord.Interaction, item_id: str, quantity: Optional[app_commands.Range[int, 1, 1000]] = 1):
                await self.buy(interaction, item_id, quantity)

            shop_group.add_command(cmd_buy)

        # 3. /pebbles shop sell
        if "sell" not in existing_cmds:
            @app_commands.command(name="sell", description="Sell gathered fish, geodes, fossils, relics, and items for pebbles")
            @app_commands.describe(
                item_id="The item ID or name to sell",
                quantity="Amount to sell or 'all' (default: 1)"
            )
            @app_commands.autocomplete(item_id=self._autocomplete_sell_item)
            async def cmd_sell(interaction: discord.Interaction, item_id: str, quantity: Optional[str] = "1"):
                await self.sell(interaction, item_id, quantity)

            shop_group.add_command(cmd_sell)

        # 4. /pebbles shop inventory
        if "inventory" not in existing_cmds:
            @app_commands.command(name="inventory", description="Inspect your backpack items, durability, and asset valuations")
            @app_commands.describe(user="The penguin whose backpack you want to inspect (optional)")
            async def cmd_inventory(interaction: discord.Interaction, user: Optional[discord.User] = None):
                await self.inventory(interaction, user)

            shop_group.add_command(cmd_inventory)

        # 5. /pebbles shop use
        if "use" not in existing_cmds:
            @app_commands.command(name="use", description="Activate a consumable buff, equip a defense, or expand nest capacity")
            @app_commands.describe(item_id="The item ID or name to consume or equip")
            @app_commands.autocomplete(item_id=self._autocomplete_use_item)
            async def cmd_use(interaction: discord.Interaction, item_id: str):
                await self.use(interaction, item_id)

            shop_group.add_command(cmd_use)

        # 6. /pebbles shop profile
        if "profile" not in existing_cmds:
            @app_commands.command(name="profile", description="View a comprehensive penguin dossier with balances, badges, and status")
            @app_commands.describe(user="The penguin whose profile you want to view (optional)")
            async def cmd_profile(interaction: discord.Interaction, user: Optional[discord.User] = None):
                await self.profile(interaction, user)

            shop_group.add_command(cmd_profile)

    # ==========================================================================
    # Autocomplete Handlers
    # ==========================================================================

    async def _autocomplete_buy_item(
        self, interaction: discord.Interaction, current: str
    ) -> List[app_commands.Choice[str]]:
        choices = []
        q = current.lower()
        for item_id, it in SHOP_CATALOG.items():
            if it.get("buy_price") is not None:
                name = it["name"]
                price = it["buy_price"]
                if q in item_id.lower() or q in name.lower():
                    choices.append(app_commands.Choice(
                        name=f"{name} ({price:,} Pebbles)"[:100],
                        value=item_id
                    ))
            if len(choices) >= 25:
                break
        return choices

    async def _autocomplete_sell_item(
        self, interaction: discord.Interaction, current: str
    ) -> List[app_commands.Choice[str]]:
        choices = []
        q = current.lower()
        inv = await get_user_inventory_data(interaction.user.id)
        for item_id, it_info in inv.items():
            qty = it_info.get("quantity", 0)
            if qty > 0:
                cat_info = resolve_item(item_id)
                if cat_info and cat_info.get("sell_price") is not None:
                    name = cat_info["name"]
                    s_price = cat_info["sell_price"]
                    if q in item_id.lower() or q in name.lower():
                        choices.append(app_commands.Choice(
                            name=f"{name} (Own: {qty} • {s_price:,} each)"[:100],
                            value=item_id
                        ))
            if len(choices) >= 25:
                break
        return choices

    async def _autocomplete_use_item(
        self, interaction: discord.Interaction, current: str
    ) -> List[app_commands.Choice[str]]:
        choices = []
        q = current.lower()
        inv = await get_user_inventory_data(interaction.user.id)
        for item_id, it_info in inv.items():
            qty = it_info.get("quantity", 0)
            if qty > 0:
                cat_info = resolve_item(item_id)
                if cat_info and cat_info.get("category") in ["consumables", "upgrades", "defense"]:
                    name = cat_info["name"]
                    if q in item_id.lower() or q in name.lower():
                        choices.append(app_commands.Choice(
                            name=f"{name} (Own: {qty})"[:100],
                            value=item_id
                        ))
            if len(choices) >= 25:
                break
        return choices

    # ==========================================================================
    # Command Implementations
    # ==========================================================================

    async def shop(self, interaction: discord.Interaction, category: Optional[str] = "all"):
        """Displays browseable catalog of tools, defenses, consumables, and rings."""
        if not await check_economy_active(interaction):
            return

        lang = await resolve_locale(interaction)
        cat = (category or "all").lower()

        # Filter items
        filtered_items = []
        for item_id, it in SHOP_CATALOG.items():
            if it.get("buy_price") is not None:
                if cat == "all" or it.get("category") == cat:
                    filtered_items.append(it)

        # Sort items by price
        filtered_items.sort(key=lambda x: x.get("buy_price", 0))

        # Get user wallet
        acc = await get_user_account_data(interaction.user.id)
        wallet = acc["wallet"]
        discount_rate = await get_shop_discount_rate(interaction.user.id)
        vote_hint = await maybe_get_vote_hint(interaction.user.id, lang=lang, bot=self.bot, context="shop")

        view = ShopView(
            cog=self,
            user=interaction.user,
            items=filtered_items,
            user_wallet=wallet,
            category=cat,
            lang=lang,
            discount_rate=discount_rate,
            vote_hint=vote_hint,
        )
        await interaction.response.send_message(view=view)
        view.message = await interaction.original_response()

    async def buy(self, interaction: discord.Interaction, item_id: str, quantity: int = 1):
        """Purchases items from the shop using wallet pebbles."""
        if not await check_economy_active(interaction):
            return
        await self.execute_buy(interaction, item_id, quantity)

    async def execute_buy(self, interaction: discord.Interaction, item_id: str, quantity: int):
        """Core atomic purchase execution."""
        lang = await resolve_locale(interaction)
        it = resolve_item(item_id)
        if not it or it.get("buy_price") is None:
            msg = _loc("pebbles.errors.item_not_found", lang, "Could not find an item matching `{query}` in the shop catalog.", query=item_id)
            err_view = template.error(title=_loc("pebbles.titles.item_not_found", lang, "Item Not Found"), message=msg)
            if interaction.response.is_done():
                await interaction.followup.send(view=err_view, ephemeral=True)
            else:
                await interaction.response.send_message(view=err_view, ephemeral=True)
            return

        if quantity <= 0:
            msg = _loc("pebbles.errors.invalid_amount", lang, "Please enter a valid, positive integer quantity.")
            err_view = template.error(title=_loc("pebbles.titles.invalid_quantity", lang, "Invalid Quantity"), message=msg)
            if interaction.response.is_done():
                await interaction.followup.send(view=err_view, ephemeral=True)
            else:
                await interaction.response.send_message(view=err_view, ephemeral=True)
            return

        resolved_id = it["id"]
        base_unit_price = it["buy_price"]
        discount_rate = await get_shop_discount_rate(interaction.user.id)
        unit_price = calculate_discounted_price(base_unit_price, discount_rate) if discount_rate > 0 else base_unit_price
        total_cost = unit_price * quantity
        savings = (base_unit_price * quantity) - total_cost

        # Check straw upgrade limit
        if resolved_id == "straw":
            acc = await get_user_account_data(interaction.user.id)
            if acc["capacity"] + (quantity * 15000) > 1000000:
                msg = _loc("pebbles.shop.straw_limit", lang, "Purchasing this much straw would exceed the maximum nest capacity (1,000,000 pebbles)!")
                err_view = template.warning(title=_loc("pebbles.titles.nest_limit_reached", lang, "Nest Limit Reached"), message=msg)
                if interaction.response.is_done():
                    await interaction.followup.send(view=err_view, ephemeral=True)
                else:
                    await interaction.response.send_message(view=err_view, ephemeral=True)
                return

        # Attempt atomic wallet deduction and inventory addition
        durability = it.get("durability")
        ok, err_code, new_wallet, _ = await atomic_modify_wallet_and_inventory(
            user_id=interaction.user.id,
            wallet_delta=-total_cost,
            item_id=resolved_id,
            item_qty_delta=quantity,
            durability=durability,
        )

        if not ok:
            acc = await get_user_account_data(interaction.user.id)
            have_wallet = acc["wallet"]
            msg = _loc(
                "pebbles.errors.insufficient_wallet",
                lang,
                "You don't have enough pebbles in your wallet!\nRequired: **{needed:,} pebbles** (You have: **{have:,} pebbles**)",
                needed=total_cost,
                have=have_wallet
            )
            err_view = template.error(title=_loc("pebbles.titles.insufficient_pebbles", lang, "Insufficient Pebbles"), message=msg)
            if interaction.response.is_done():
                await interaction.followup.send(view=err_view, ephemeral=True)
            else:
                await interaction.response.send_message(view=err_view, ephemeral=True)
            return

        # Success!
        title = _loc("pebbles.shop.buy_title", lang, "Purchase Successful")
        msg = _loc(
            "pebbles.shop.buy_success",
            lang,
            "Successfully purchased **{quantity}x {item}** for **{cost:,} pebbles**!\nNew Wallet Balance: **{wallet:,} pebbles**",
            quantity=quantity,
            item=it["name"],
            cost=total_cost,
            wallet=new_wallet
        )
        if savings > 0:
            pct = int(round(discount_rate * 100))
            msg += "\n" + _loc("pebbles.vote.shop_discount_applied", lang, "Top.gg voter discount (-{percent}%): saved **{saved:,} pebbles**!", percent=pct, saved=savings)
        footer = _loc("pebbles.shop.buy_footer", lang, "View your backpack with `/pebbles shop inventory` or use with `/pebbles shop use {id}`", id=resolved_id)
        vote_hint = await maybe_get_vote_hint(interaction.user.id, lang=lang, bot=self.bot, context="buy")
        footer = append_vote_hint(footer, vote_hint)
        succ_view = template.success(title=title, message=msg, footer=footer)

        if interaction.response.is_done():
            await interaction.followup.send(view=succ_view)
        else:
            await interaction.response.send_message(view=succ_view)

    async def sell(self, interaction: discord.Interaction, item_id: str, quantity: Optional[str] = "1"):
        """Sells gathered fish, geodes, fossils, relics, and items back to the shop."""
        if not await check_economy_active(interaction):
            return

        lang = await resolve_locale(interaction)
        it = resolve_item(item_id)
        if not it or it.get("sell_price") is None:
            msg = _loc("pebbles.errors.unsellable", lang, "This item cannot be sold back to the shop.")
            return await interaction.response.send_message(view=template.error(title=_loc("pebbles.titles.unsellable_item", lang, "Unsellable Item"), message=msg), ephemeral=True)

        resolved_id = it["id"]
        inv = await get_user_inventory_data(interaction.user.id)
        owned_qty = inv.get(resolved_id, {}).get("quantity", 0)

        if owned_qty <= 0:
            msg = _loc("pebbles.errors.not_enough_items", lang, "You do not own any **{item}** in your backpack.", item=it["name"])
            return await interaction.response.send_message(view=template.error(title=_loc("pebbles.titles.no_items_owned", lang, "No Items Owned"), message=msg), ephemeral=True)

        # Parse quantity string
        qty_str = (quantity or "1").strip().lower()
        if qty_str == "all":
            sell_qty = owned_qty
        else:
            try:
                sell_qty = int(qty_str)
                if sell_qty <= 0:
                    raise ValueError()
            except ValueError:
                msg = _loc("pebbles.errors.invalid_amount", lang, "Please enter a valid positive quantity or 'all'.")
                return await interaction.response.send_message(view=template.error(title=_loc("pebbles.titles.invalid_quantity", lang, "Invalid Quantity"), message=msg), ephemeral=True)

        if sell_qty > owned_qty:
            msg = _loc("pebbles.errors.not_enough_items", lang, "You only have **{have}x {item}** in your backpack.", have=owned_qty, item=it["name"])
            return await interaction.response.send_message(view=template.error(title=_loc("pebbles.titles.insufficient_items", lang, "Insufficient Items"), message=msg), ephemeral=True)

        unit_sell_price = it["sell_price"]
        total_earned = unit_sell_price * sell_qty

        # Atomically remove item from inventory and credit wallet
        ok, _, new_wallet, _ = await atomic_modify_wallet_and_inventory(
            user_id=interaction.user.id,
            wallet_delta=total_earned,
            item_id=resolved_id,
            item_qty_delta=-sell_qty,
        )

        if not ok:
            msg = _loc("pebbles.errors.generic_sell_fail", lang, "Failed to sell items due to a concurrent transaction.")
            return await interaction.response.send_message(view=template.error(title=_loc("pebbles.titles.transaction_failed", lang, "Transaction Failed"), message=msg), ephemeral=True)

        title = _loc("pebbles.shop.sell_title", lang, "Items Sold")
        msg = _loc(
            "pebbles.shop.sell_success",
            lang,
            "Sold **{quantity}x {item}** back to the shop for **{earned:,} pebbles**!\nNew Wallet Balance: **{wallet:,} pebbles**",
            quantity=sell_qty,
            item=it["name"],
            earned=total_earned,
            wallet=new_wallet
        )
        succ_view = template.success(title=title, message=msg)
        await interaction.response.send_message(view=succ_view)

    async def inventory(self, interaction: discord.Interaction, user: Optional[Union[discord.Member, discord.User]] = None):
        """Paginated backpack showing items, quantities, durability bars, and values."""
        if not await check_economy_active(interaction):
            return

        target_user = user or interaction.user
        lang = await resolve_locale(interaction)

        inv_data = await get_user_inventory_data(target_user.id)
        active_buffs = await get_user_active_buffs(target_user.id)

        view = InventoryView(
            cog=self,
            target_user=target_user,
            inv_data=inv_data,
            active_buffs=active_buffs,
            viewer_id=interaction.user.id,
            lang=lang,
        )
        await interaction.response.send_message(view=view)
        view.message = await interaction.original_response()

    async def use(self, interaction: discord.Interaction, item_id: str):
        """Activates a consumable buff, equips a security device, or upgrades bank capacity."""
        if not await check_economy_active(interaction):
            return

        lang = await resolve_locale(interaction)
        it = resolve_item(item_id)
        if not it:
            msg = _loc("pebbles.errors.item_not_found", lang, "Could not find an item matching `{query}`.", query=item_id)
            return await interaction.response.send_message(view=template.error(title=_loc("pebbles.titles.item_not_found", lang, "Item Not Found"), message=msg), ephemeral=True)

        resolved_id = it["id"]
        inv = await get_user_inventory_data(interaction.user.id)
        owned_qty = inv.get(resolved_id, {}).get("quantity", 0)

        if owned_qty <= 0:
            msg = _loc(
                "pebbles.errors.not_enough_items",
                lang,
                "You do not own any **{item}** in your backpack! Visit `/pebbles shop` to purchase it.",
                item=it["name"]
            )
            return await interaction.response.send_message(view=template.error(title=_loc("pebbles.titles.item_not_owned", lang, "Item Not Owned"), message=msg), ephemeral=True)

        cat = it.get("category")

        # 1. Non-consumable courtship items
        if cat == "courtship":
            msg = _loc(
                "pebbles.use.courtship_hint",
                lang,
                "**{item}** is a sacred courtship stone! You cannot consume it. Present it to your intended partner using `/pebbles marriage propose @partner`!",
                item=it["name"]
            )
            return await interaction.response.send_message(view=template.info(title=_loc("pebbles.titles.courtship_pebble", lang, "Courtship Pebble"), message=msg), ephemeral=True)

        # 2. Non-consumable tools
        if cat == "tools":
            msg = _loc(
                "pebbles.use.tool_hint",
                lang,
                "**{item}** is a gathering tool! Equip it by running its activity command: `/pebbles earn fish` or `/pebbles earn dig`.",
                item=it["name"]
            )
            return await interaction.response.send_message(view=template.info(title=_loc("pebbles.titles.equip_tool", lang, "Equip Tool"), message=msg), ephemeral=True)

        # 3. Non-consumable resources
        if cat == "resources":
            msg = _loc(
                "pebbles.use.resource_hint",
                lang,
                "**{item}** is a trade resource! Sell it to the shop for pebbles using `/pebbles shop sell {id}`.",
                item=it["name"],
                id=resolved_id
            )
            return await interaction.response.send_message(view=template.info(title=_loc("pebbles.titles.trade_resource", lang, "Trade Resource"), message=msg), ephemeral=True)

        # 4. Bank Capacity Upgrade (straw)
        if resolved_id == "straw":
            acc = await get_user_account_data(interaction.user.id)
            if acc["capacity"] >= 1000000:
                msg = _loc("pebbles.use.straw_max", lang, "Your pebble nest has already reached maximum bank capacity (1,000,000 pebbles)!")
                return await interaction.response.send_message(view=template.warning(title=_loc("pebbles.titles.nest_maximum", lang, "Nest Maximum"), message=msg), ephemeral=True)

            ok, _, _, _ = await atomic_modify_wallet_and_inventory(
                user_id=interaction.user.id,
                wallet_delta=0,
                item_id="straw",
                item_qty_delta=-1,
                capacity_delta=15000,
            )
            if not ok:
                v = template.error(
                    title=_loc("pebbles.titles.transaction_failed", lang, "Transaction Failed"),
                    message=_loc("pebbles.errors.generic_use_fail", lang, "Failed to use item.")
                )
                return await interaction.response.send_message(view=v, ephemeral=True)

            new_acc = await get_user_account_data(interaction.user.id)
            title = _loc("pebbles.use.title", lang, "Nest Expanded")
            msg = _loc(
                "pebbles.use.straw_success",
                lang,
                "You lined your pebble nest with soft nesting straw!\nNest Bank Capacity permanently expanded by **+15,000 pebbles**.\nNew Nest Capacity: **{capacity:,} pebbles**",
                capacity=new_acc["capacity"]
            )
            return await interaction.response.send_message(view=template.success(title=title, message=msg))

        # 5. Consumable Work Boost (krill_snack)
        if resolved_id == "krill_snack":
            ok, _, _, _ = await atomic_modify_wallet_and_inventory(
                user_id=interaction.user.id,
                wallet_delta=0,
                item_id="krill_snack",
                item_qty_delta=-1,
                new_buff=("krill_snack", 3600),
            )
            if not ok:
                v = template.error(
                    title=_loc("pebbles.titles.transaction_failed", lang, "Transaction Failed"),
                    message=_loc("pebbles.errors.generic_use_fail", lang, "Failed to use item.")
                )
                return await interaction.response.send_message(view=v, ephemeral=True)

            buffs = await get_user_active_buffs(interaction.user.id)
            exp_ts = int(buffs.get("krill_snack", 0))
            title = _loc("pebbles.use.title", lang, "Item Consumed")
            msg = _loc(
                "pebbles.use.krill_success",
                lang,
                "You devoured a nutrient-dense krill snack!\nYour flippers feel energized: **+25% bonus wage on all /work shifts** for 1 hour (Expires <t:{time}:R>).",
                time=exp_ts
            )
            return await interaction.response.send_message(view=template.success(title=title, message=msg))

        # 6. Consumable Gambling/Search Luck Boost (lucky_pebble)
        if resolved_id == "lucky_pebble":
            ok, _, _, _ = await atomic_modify_wallet_and_inventory(
                user_id=interaction.user.id,
                wallet_delta=0,
                item_id="lucky_pebble",
                item_qty_delta=-1,
                new_buff=("lucky_pebble", 1800),
            )
            if not ok:
                v = template.error(
                    title=_loc("pebbles.titles.transaction_failed", lang, "Transaction Failed"),
                    message=_loc("pebbles.errors.generic_use_fail", lang, "Failed to use item.")
                )
                return await interaction.response.send_message(view=v, ephemeral=True)

            buffs = await get_user_active_buffs(interaction.user.id)
            exp_ts = int(buffs.get("lucky_pebble", 0))
            title = _loc("pebbles.use.title", lang, "Item Activated")
            msg = _loc(
                "pebbles.use.lucky_success",
                lang,
                "You rubbed your lucky pebble until it radiated cold blue light!\n**+10% luck on casino games and exploration loot** for 30 minutes (Expires <t:{time}:R>).",
                time=exp_ts
            )
            return await interaction.response.send_message(view=template.success(title=title, message=msg))

        # 7. Arctic Coffee (Work Cooldown Reset)
        if resolved_id == "arctic_coffee":
            ok, _, _, _ = await atomic_modify_wallet_and_inventory(
                user_id=interaction.user.id,
                wallet_delta=0,
                item_id="arctic_coffee",
                item_qty_delta=-1,
            )
            if not ok:
                v = template.error(
                    title=_loc("pebbles.titles.transaction_failed", lang, "Transaction Failed"),
                    message=_loc("pebbles.errors.generic_use_fail", lang, "Failed to use item.")
                )
                return await interaction.response.send_message(view=v, ephemeral=True)

            db_inst = await _get_db()
            if hasattr(db_inst, "acquire"):
                try:
                    async with db_inst.acquire() as conn:
                        await conn.execute("DELETE FROM pebbles_cooldowns WHERE user_id = $1 AND cooldown_name = 'work'", interaction.user.id)
                except Exception:
                    pass

            title = _loc("pebbles.use.title", lang, "Item Consumed")
            msg = _loc(
                "pebbles.use.coffee_success",
                lang,
                "You drank a steaming cup of Arctic Coffee!\nAll drowsiness vanishes instantly—your **/work shift cooldown has been reset**!"
            )
            return await interaction.response.send_message(view=template.success(title=title, message=msg))

        # 8. Glacial Ice (Restore / Shield Daily Streak)
        if resolved_id == "glacial_ice":
            ok, _, _, _ = await atomic_modify_wallet_and_inventory(
                user_id=interaction.user.id,
                wallet_delta=0,
                item_id="glacial_ice",
                item_qty_delta=-1,
                new_buff=("glacial_ice", 7 * 86400),
            )
            if not ok:
                v = template.error(
                    title=_loc("pebbles.titles.transaction_failed", lang, "Transaction Failed"),
                    message=_loc("pebbles.errors.generic_use_fail", lang, "Failed to use item.")
                )
                return await interaction.response.send_message(view=v, ephemeral=True)

            title = _loc("pebbles.use.title", lang, "Item Activated")
            msg = _loc(
                "pebbles.use.ice_success",
                lang,
                "You invoked the ancient glacial ice!\nYour **daily streak has been shielded and preserved** from breaking."
            )
            return await interaction.response.send_message(view=template.success(title=title, message=msg))

        # 9. Security Device: Ice Padlock (passive backpack defense; do NOT consume on /use)
        if resolved_id == "padlock":
            dur = inv.get("padlock", {}).get("durability")
            if dur is None or dur <= 0:
                await atomic_modify_wallet_and_inventory(
                    user_id=interaction.user.id,
                    wallet_delta=0,
                    item_id="padlock",
                    item_qty_delta=0,
                    durability=1,
                )

            title = _loc("pebbles.use.title", lang, "Security Device Secured")
            msg = _loc(
                "pebbles.use.padlock_armed",
                lang,
                "Your **Ice Padlock** is armed in your backpack!\nIt automatically deflects the next robbery attempt while you hold it."
            )
            return await interaction.response.send_message(view=template.info(title=title, message=msg), ephemeral=True)

        # 10. Security Device: Guard Penguin Pet (passive backpack defense; do NOT consume on /use)
        if resolved_id == "nest_guard":
            dur = inv.get("nest_guard", {}).get("durability")
            if dur is None or dur <= 0:
                await atomic_modify_wallet_and_inventory(
                    user_id=interaction.user.id,
                    wallet_delta=0,
                    item_id="nest_guard",
                    item_qty_delta=0,
                    durability=5,
                )

            title = _loc("pebbles.use.title", lang, "Guard Pet On Duty")
            msg = _loc(
                "pebbles.use.guard_armed",
                lang,
                "Your loyal **Guard Penguin Pet** is already on duty from your backpack!\nIt automatically defends your pebbles against robbery attempts while you hold it."
            )
            return await interaction.response.send_message(view=template.info(title=title, message=msg), ephemeral=True)

        # 11. Generic consumable fallback
        ok, _, _, _ = await atomic_modify_wallet_and_inventory(
            user_id=interaction.user.id,
            wallet_delta=0,
            item_id=resolved_id,
            item_qty_delta=-1,
        )
        title = _loc("pebbles.use.title", lang, "Item Used")
        msg = _loc("pebbles.use.generic_success", lang, "You used **{item}**!", item=it["name"])
        return await interaction.response.send_message(view=template.success(title=title, message=msg))

    async def profile(self, interaction: discord.Interaction, user: Optional[Union[discord.Member, discord.User]] = None):
        """Rich penguin dossier displaying wallet, bank, rank, job, buffs, and badges."""
        if not await check_economy_active(interaction):
            return

        target_user = user or interaction.user
        lang = await resolve_locale(interaction)

        account_data = await get_user_account_data(target_user.id)
        inv_data = await get_user_inventory_data(target_user.id)
        active_buffs = await get_user_active_buffs(target_user.id)
        protections = await get_user_protections(target_user.id)

        # Marriage info
        marriage_info = None
        if account_data.get("spouse_id"):
            m_love = account_data.get("love_meter", 100)
            m_level = 1
            try:
                from pebbles_marriage import get_marriage_data
                m_data = await get_marriage_data(target_user.id)
                if m_data:
                    m_love = m_data.get("computed_love", m_love)
                    m_level = m_data.get("computed_level", m_level)
            except Exception:
                pass
            marriage_info = {
                "partner_id": account_data["spouse_id"],
                "love": m_love,
                "level": m_level,
            }

        # Rank calculation
        rank = 1
        db_inst = await _get_db()
        if db_inst and hasattr(db_inst, "get_user_rank"):
            try:
                rank = await db_inst.get_user_rank(target_user.id)
            except Exception:
                rank = 1

        view = ProfileView(
            target_user=target_user,
            account_data=account_data,
            inv_data=inv_data,
            active_buffs=active_buffs,
            protections=protections,
            rank=rank,
            marriage_info=marriage_info,
            lang=lang,
        )
        await interaction.response.send_message(view=view)
        view.message = await interaction.original_response()


async def setup(bot: commands.Bot):
    """Extension loader entry point."""
    await bot.add_cog(PebblesShopCog(bot))
