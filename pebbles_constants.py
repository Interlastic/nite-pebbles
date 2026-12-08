# nite-pebbles/pebbles_constants.py
# Centralized constants, mathematical formulas, career ladders, and item catalog
# for the NiteBot Pebbles economy system.

from dataclasses import dataclass, field
from typing import Optional, Dict, List, Tuple
import math
import random

# ==============================================================================
# 1. Custom Emojis (Discord Native & Thematic Emotes)
# ==============================================================================

EMOJI_PEBBLE = "<:pebble:1568716663799676948>"
EMOJI_CHECK = "<:ch:1481722599590334565>"
EMOJI_CROSS = "<:cr:1481722596327297177>"
EMOJI_WARNING = "<:wn:1520360511039082537>"
EMOJI_CLOCK = "<:cl:1481722597312958485>"
EMOJI_CLIPBOARD = "<:cb:1494012289601503324>"
EMOJI_BOOST = "<:cobo:1493663694289371360>"
EMOJI_SECURITY = "<:mosw:1493663587682484234>"
EMOJI_PENDING = "<:pending:1505930291175358665>"
EMOJI_HUB = "<:hub:1495443239237324922>"

# Pebble economy item/flavor emojis (exempt from custom-emoji-only rule per GEMINI.md Rule 4)
EMOJI_HEART = "❤️"
EMOJI_RING = "💍"
EMOJI_FISH = "🐟"
EMOJI_PICKAXE = "⛏️"
EMOJI_SHIELD = "🛡️"
EMOJI_LOCK = "🔒"
EMOJI_STARS = "✨"
EMOJI_CROWN = "👑"
EMOJI_COIN = "<:pebble:1568716663799676948>"
EMOJI_DICE = "🎲"
EMOJI_SLOTS = "🎰"
EMOJI_SNOWFLAKE = "❄️"
EMOJI_PENGUIN = "<:niteleft:1450433564444327946>"
EMOJI_DIAMOND = "💎"
EMOJI_FIRE = "🔥"
EMOJI_GIFT = "🎁"
EMOJI_MEDAL = "🏅"
EMOJI_SIREN = "🚨"
EMOJI_KRILL = "🦐"
EMOJI_COFFEE = "☕"
EMOJI_SCARF = "🧣"
EMOJI_STRAW = "🌾"
EMOJI_GUARD = "🐕"
EMOJI_TROPHY = "🏆"
EMOJI_SWORD = "⚔️"
EMOJI_PAPER = "📜"
EMOJI_SHEARS = "✂️"
EMOJI_BROKEN_HEART = "💔"
EMOJI_CALENDAR = "📅"
EMOJI_NEST = "🪺"
EMOJI_ICE = "🧊"
EMOJI_FISH_ROD = "🎣"
EMOJI_BANK = "<:cb:1494012289601503324>"


# ==============================================================================
# 2. Economy Core Constants & Invariants
# ==============================================================================

CURRENCY_NAME_DEFAULT = "Pebbles"
CURRENCY_SYMBOL_DEFAULT = EMOJI_PEBBLE

STARTING_WALLET = 500
STARTING_BANK_CAPACITY = 2500
STARTING_BANK_BALANCE = 0

DEFAULT_TRANSFER_TAX_RATE = 0.02  # 2% default P2P transfer tax burn
MIN_TRANSFER_TAX_RATE = 0.00
MAX_TRANSFER_TAX_RATE = 0.20
MIN_TRANSFER_AMOUNT = 1

# ==============================================================================
# 3. Cooldowns & Timers (in seconds)
# ==============================================================================

COOLDOWN_DAILY = 86400        # 24 hours
COOLDOWN_WORK = 3600          # 1 hour
COOLDOWN_BEG = 45             # 45 seconds
COOLDOWN_SEARCH = 60          # 60 seconds
COOLDOWN_CRIME = 7200         # 2 hours
COOLDOWN_ROB = 7200           # 2 hours
COOLDOWN_ROB_SUCCESS = 1800   # 30 minutes
COOLDOWN_GAMBLE = 10          # 10 seconds
COOLDOWN_TRANSFER = 15        # 15 seconds
COOLDOWN_DIVORCE = 604800     # 7 days
ROB_IMMUNITY_DURATION = 7200  # 2 hours victim protection shield
DAILY_GRACE_WINDOW = 86400    # 24 hours grace after cooldown (48h total before streak breaks)


# ==============================================================================
# 4. Daily Reward & Streak Scaling
# ==============================================================================

DAILY_BASE = 1000
DAILY_STREAK_INCREMENT = 0.05  # +5% per day
DAILY_STREAK_CAP = 30          # Max +150% linear streak bonus

DAILY_MILESTONES: Dict[int, Tuple[int, Optional[str]]] = {
    7: (2500, "fish_bait"),
    14: (5000, "glacial_ice"),
    30: (15000, "smooth_peb"),
    100: (100000, None),
}


def calculate_daily_payout(streak: int) -> Tuple[int, int, Optional[str]]:
    """
    Computes (base_with_streak, milestone_bonus, milestone_item).
    streak: Current streak days (>= 1).
    """
    effective_streak = max(1, streak)
    multiplier = 1.0 + min(effective_streak - 1, DAILY_STREAK_CAP) * DAILY_STREAK_INCREMENT
    base_with_streak = int(DAILY_BASE * multiplier)
    
    milestone_bonus, milestone_item = DAILY_MILESTONES.get(effective_streak, (0, None))
    return base_with_streak, milestone_bonus, milestone_item


# ==============================================================================
# 5. Anti-Martingale & Gambling Mathematics
# ==============================================================================

MIN_BET = 50
MAX_BET_ABSOLUTE = 100000
MAX_BET_PERCENTAGE = 0.20  # Max 20% of current wallet balance

RTP_COINFLIP = 0.970   # 3.0% House Edge
RTP_DICE = 0.966       # 3.4% House Edge
RTP_SLOTS = 0.938      # 6.2% House Edge
RTP_BLACKJACK = 0.965  # ~3.5% House Edge (empirical Discord play)


def calculate_max_bet(wallet_balance: int) -> int:
    """
    Calculates the maximum bet permissible for a given wallet balance,
    enforcing anti-martingale caps.
    """
    if wallet_balance < MIN_BET:
        return 0
    calculated_cap = int(wallet_balance * MAX_BET_PERCENTAGE)
    return min(MAX_BET_ABSOLUTE, max(MIN_BET, calculated_cap))


# ==============================================================================
# 6. Robbery & Crime Mathematics
# ==============================================================================

MIN_ROB_WALLET_THRESHOLD = 500  # Both attacker and victim must have at least 500 pebbles in wallet
MAX_ROB_PERCENT_DEFAULT = 50
MAX_ROB_LOOT_CAP = 50000
ROB_FINE_BURN_PERCENT = 0.40    # 40% of robbery fine is burned, 60% given to victim
PADLOCK_BREAK_CHANCE = 0.65     # 65% chance padlock breaks when deflecting a robbery
NEST_GUARD_DEFEND_CHANCE = 0.60 # 60% chance guard penguin intercepts robbery


def calculate_rob_success_rate(robber_wallet: int, victim_wallet: int) -> float:
    """
    Computes robbery success probability clamped between 0.25 (25%) and 0.65 (65%).
    Base is 0.45. If robber is richer than victim, success rate rises up to 0.60;
    if poorer, drops toward 0.30.
    """
    base = 0.45
    denom = max(1, robber_wallet + victim_wallet)
    ratio_factor = 0.15 * ((robber_wallet - victim_wallet) / denom)
    rate = base + ratio_factor
    return max(0.25, min(0.65, rate))


def calculate_rob_loot(victim_wallet: int) -> int:
    """Calculates loot stolen on successful robbery: 20% to 45% of victim's wallet, capped at 50,000."""
    percent = random.uniform(0.20, 0.45)
    loot = int(victim_wallet * percent)
    return max(1, min(MAX_ROB_LOOT_CAP, loot))


def calculate_rob_fine(robber_wallet: int, target_loot: int = 0) -> int:
    """Calculates fine levied on failed robbery."""
    fine_from_wallet = int(0.25 * robber_wallet)
    fine_from_target = int(0.50 * target_loot) if target_loot > 0 else 0
    return max(250, fine_from_wallet, fine_from_target)


# ==============================================================================
# 7. Careers & Work Ladder
# ==============================================================================

@dataclass(frozen=True)
class Career:
    id: str
    title: str
    shifts_required: int
    pay_min: int
    pay_max: int
    blunder_chance: float  # Chance of accidental slip-up (0 pay)
    description: str


CAREERS: Dict[str, Career] = {
    "pebble_sorter": Career(
        id="pebble_sorter",
        title="Pebble Sorter",
        shifts_required=0,
        pay_min=200,
        pay_max=350,
        blunder_chance=0.05,
        description="Sort shoreline pebbles by smoothness and size."
    ),
    "ice_scout": Career(
        id="ice_scout",
        title="Ice Floe Scout",
        shifts_required=15,
        pay_min=400,
        pay_max=650,
        blunder_chance=0.08,
        description="Scout shifting ice sheets for stable nesting grounds."
    ),
    "nest_builder": Career(
        id="nest_builder",
        title="Nest Architect",
        shifts_required=40,
        pay_min=800,
        pay_max=1200,
        blunder_chance=0.10,
        description="Engineer wind-resistant rock mounds for penguin eggs."
    ),
    "colony_guard": Career(
        id="colony_guard",
        title="Colony Guard",
        shifts_required=90,
        pay_min=1500,
        pay_max=2200,
        blunder_chance=0.12,
        description="Defend the rookery borders against sneaky pebble thieves."
    ),
    "emperor_escort": Career(
        id="emperor_escort",
        title="Emperor Escort",
        shifts_required=180,
        pay_min=2800,
        pay_max=4000,
        blunder_chance=0.15,
        description="Guide high-ranking Emperor penguins across the Antarctic interior."
    ),
}


# ==============================================================================
# 8. Shop Items Catalog & Definitions
# ==============================================================================

@dataclass(frozen=True)
class ItemDefinition:
    item_id: str
    name: str
    description: str
    buy_price: Optional[int]    # None = not purchasable from shop
    sell_price: Optional[int]   # None = not sellable to shop
    item_type: str              # 'tool', 'defense', 'consumable', 'boost', 'collectible', 'ring'
    max_capacity: int = 9999
    durability: Optional[int] = None
    effect_data: Dict = field(default_factory=dict)


ITEMS_CATALOG: Dict[str, ItemDefinition] = {
    # Tools
    "fish_rod": ItemDefinition(
        item_id="fish_rod",
        name="Fishing Rod",
        description="A sturdy rod to fish for Antarctic silverfish, toothfish, and sunken treasures.",
        buy_price=4500,
        sell_price=1500,
        item_type="tool",
        durability=25,
        effect_data={"tool_type": "fishing", "max_durability": 25}
    ),
    "ice_pick": ItemDefinition(
        item_id="ice_pick",
        name="Glacial Pickaxe",
        description="A sharpened pickaxe to excavate geodes and fossils from ancient ice sheets.",
        buy_price=7000,
        sell_price=2300,
        item_type="tool",
        durability=30,
        effect_data={"tool_type": "mining", "max_durability": 30}
    ),

    # Defenses & Security
    "padlock": ItemDefinition(
        item_id="padlock",
        name="Ice Padlock",
        description="Locks your pebble nest. 100% blocks the next robbery attempt (65% chance to shatter).",
        buy_price=2000,
        sell_price=600,
        item_type="defense",
        effect_data={"defense_type": "padlock", "break_chance": 0.65}
    ),
    "nest_guard": ItemDefinition(
        item_id="nest_guard",
        name="Guard Penguin Pet",
        description="A fierce Adelie guard penguin that pecks robbers and seizes fines for you.",
        buy_price=15000,
        sell_price=4500,
        item_type="defense",
        durability=14,  # 14 days or charges
        effect_data={"defense_type": "nest_guard", "counter_chance": 0.60}
    ),

    # Consumables & Bank Upgrades
    "straw": ItemDefinition(
        item_id="straw",
        name="Nesting Straw",
        description="Soft insulating straw. Consuming permanently expands your nest bank capacity by 15,000.",
        buy_price=8000,
        sell_price=2500,
        item_type="consumable",
        effect_data={"expand_bank_capacity": 15000}
    ),
    "krill_snack": ItemDefinition(
        item_id="krill_snack",
        name="Krill Snack",
        description="A nutrient-dense krill cluster. Boosts work earnings by +25% for 1 hour.",
        buy_price=1200,
        sell_price=400,
        item_type="consumable",
        effect_data={"work_bonus": 0.25, "duration_sec": 3600}
    ),
    "lucky_pebble": ItemDefinition(
        item_id="lucky_pebble",
        name="Lucky Pebble",
        description="A smooth speckled pebble said to bring good fortune. Boosts gambling odds for 30 minutes.",
        buy_price=5000,
        sell_price=1500,
        item_type="consumable",
        effect_data={"gambling_boost": 0.03, "duration_sec": 1800}
    ),
    "warm_scarf": ItemDefinition(
        item_id="warm_scarf",
        name="Polar Fleece Scarf",
        description="Keeps you cozy along the blustery shoreline. Enhances foraging and begging drops by +15%.",
        buy_price=3500,
        sell_price=1000,
        item_type="boost",
        effect_data={"scavenge_bonus": 0.15}
    ),
    "fish_bait": ItemDefinition(
        item_id="fish_bait",
        name="Krill Bait",
        description="Premium fishing bait. Increases rare fish encounter rates by +35%.",
        buy_price=250,
        sell_price=80,
        item_type="consumable",
        effect_data={"fishing_rare_boost": 0.35}
    ),
    "arctic_coffee": ItemDefinition(
        item_id="arctic_coffee",
        name="Arctic Coffee",
        description="Steaming hot thermal coffee. Instantly clears your /work shift cooldown.",
        buy_price=3000,
        sell_price=900,
        item_type="consumable",
        effect_data={"reset_cooldown": "work"}
    ),
    "glacial_ice": ItemDefinition(
        item_id="glacial_ice",
        name="Glacial Ice",
        description="Magical preserving ice. Protects or restores a broken daily streak within 48 hours.",
        buy_price=8500,
        sell_price=2500,
        item_type="consumable",
        effect_data={"streak_restore": True}
    ),

    # Courtship & Proposal Rings
    "smooth_peb": ItemDefinition(
        item_id="smooth_peb",
        name="Smooth Courtship Pebble",
        description="A pristine volcanic pebble chosen for proposing to that special penguin.",
        buy_price=1000,
        sell_price=500,
        item_type="ring",
        effect_data={"marriage_tier": "standard", "start_level": 1, "capacity_boost": 0.25}
    ),
    "polished_pebble": ItemDefinition(
        item_id="polished_pebble",
        name="Polished Pebble",
        description="Hand-buffed to a mirror-like gloss. Starts marriage at Level 2 (+35% bank capacity).",
        buy_price=5000,
        sell_price=2500,
        item_type="ring",
        effect_data={"marriage_tier": "polished", "start_level": 2, "capacity_boost": 0.35}
    ),
    "shiny_ring": ItemDefinition(
        item_id="shiny_ring",
        name="Diamond Pebble Ring",
        description="An exquisite ring forged from deep glacial ice and diamonds. Starts marriage at Level 5 (+50% bank capacity).",
        buy_price=25000,
        sell_price=12500,
        item_type="ring",
        effect_data={"marriage_tier": "luxury", "start_level": 5, "capacity_boost": 0.50}
    ),
    "golden_band": ItemDefinition(
        item_id="golden_band",
        name="Golden Pebble Band",
        description="An imperial 24-karat gold band encrusted with radiant golden pebbles. Starts at Level 10 (+100% bank capacity).",
        buy_price=100000,
        sell_price=50000,
        item_type="ring",
        effect_data={"marriage_tier": "royal", "start_level": 10, "capacity_boost": 1.00}
    ),

    # Prestige Collectibles
    "golden_crown": ItemDefinition(
        item_id="golden_crown",
        name="Golden Emperor Crown",
        description="The legendary crown of the Antarctic colony. An undisputed symbol of pebble supremacy.",
        buy_price=1000000,
        sell_price=500000,
        item_type="collectible",
        effect_data={"prestige_badge": "Emperor"}
    ),

    # Sellable Goods (Fish, Fossils, Geodes)
    "common_fish": ItemDefinition(
        item_id="common_fish",
        name="Antarctic Silverfish",
        description="A small silvery fish caught off the colony coast.",
        buy_price=None,
        sell_price=120,
        item_type="collectible"
    ),
    "rare_cod": ItemDefinition(
        item_id="rare_cod",
        name="Antarctic Toothfish",
        description="A prized, hefty deep-sea catch.",
        buy_price=None,
        sell_price=450,
        item_type="collectible"
    ),
    "ice_geode": ItemDefinition(
        item_id="ice_geode",
        name="Sparkling Ice Geode",
        description="A hollow rock filled with glacial crystal formations.",
        buy_price=None,
        sell_price=350,
        item_type="collectible"
    ),
    "ancient_fossil": ItemDefinition(
        item_id="ancient_fossil",
        name="Prehistoric Penguin Fossil",
        description="A remarkably preserved fossil of an ancient giant penguin ancestor.",
        buy_price=None,
        sell_price=1200,
        item_type="collectible"
    ),
}


# ==============================================================================
# 9. Bank Upgrade Tiers
# ==============================================================================

# Gathering and expedition loot must share sell values with the shop catalog.
ITEMS_CATALOG.update({
    item_id: ItemDefinition(
        item_id=item_id, name=name, description=description,
        buy_price=None, sell_price=value, item_type="collectible",
    )
    for item_id, name, description, value in (
        ("glacier_salmon", "Glacier Salmon", "A rare salmon from glacial waters.", 750),
        ("emperor_squid", "Emperor Squid", "An elusive deep-water squid.", 1500),
        ("sunken_bottle", "Message in a Bottle", "A sealed message recovered from the sea.", 3000),
        ("pebble_cluster", "Smooth Pebble Cluster", "A cluster of water-polished stones.", 150),
        ("uncut_diamond", "Uncut Glacial Diamond", "A sparkling diamond preserved in ancient ice.", 3500),
        ("seaweed", "Antarctic Kelp", "Salty nutrient-rich kelp washed ashore by high tides.", 25),
        ("ancient_shell", "Ancient Spiral Shell", "A lustrous spiral shell preserved from an ancient warm era.", 600),
    )
})

@dataclass(frozen=True)
class BankUpgradeTier:
    tier: int
    name: str
    capacity: int
    upgrade_cost: int


BANK_UPGRADE_TIERS: List[BankUpgradeTier] = [
    BankUpgradeTier(tier=0, name="Basic Nest", capacity=2500, upgrade_cost=0),
    BankUpgradeTier(tier=1, name="Pebble Nest", capacity=10000, upgrade_cost=3500),
    BankUpgradeTier(tier=2, name="Moss Lining", capacity=35000, upgrade_cost=12000),
    BankUpgradeTier(tier=3, name="Granite Fort", capacity=100000, upgrade_cost=35000),
    BankUpgradeTier(tier=4, name="Colony Vault", capacity=350000, upgrade_cost=120000),
    BankUpgradeTier(tier=5, name="Emperor Citadel", capacity=1000000, upgrade_cost=400000),
]


# ==============================================================================
# 10. Foraging / Search Locations
# ==============================================================================

@dataclass(frozen=True)
class SearchLocation:
    location_id: str
    name: str
    risk_level: str  # 'low', 'medium', 'high', 'very_high'
    success_rate: float
    min_reward: int
    max_reward: int
    penalty_on_fail: int
    item_drop_chance: float
    drop_item_id: Optional[str] = None


SEARCH_LOCATIONS: Dict[str, SearchLocation] = {
    "rocky_beach": SearchLocation(
        location_id="rocky_beach",
        name="Rocky Beach",
        risk_level="low",
        success_rate=0.90,
        min_reward=80,
        max_reward=200,
        penalty_on_fail=0,
        item_drop_chance=0.15,
        drop_item_id="common_fish"
    ),
    "seaweed_bank": SearchLocation(
        location_id="seaweed_bank",
        name="Seaweed Bank",
        risk_level="low",
        success_rate=0.85,
        min_reward=100,
        max_reward=250,
        penalty_on_fail=50,
        item_drop_chance=0.20,
        drop_item_id="common_fish"
    ),
    "iceberg_edge": SearchLocation(
        location_id="iceberg_edge",
        name="Iceberg Edge",
        risk_level="medium",
        success_rate=0.70,
        min_reward=250,
        max_reward=500,
        penalty_on_fail=150,
        item_drop_chance=0.25,
        drop_item_id="ice_geode"
    ),
    "abandoned_shack": SearchLocation(
        location_id="abandoned_shack",
        name="Abandoned Explorer Shack",
        risk_level="high",
        success_rate=0.50,
        min_reward=600,
        max_reward=1200,
        penalty_on_fail=300,
        item_drop_chance=0.30,
        drop_item_id="ancient_fossil"
    ),
    "deep_trench": SearchLocation(
        location_id="deep_trench",
        name="Abyssal Trench",
        risk_level="very_high",
        success_rate=0.35,
        min_reward=1500,
        max_reward=3000,
        penalty_on_fail=500,
        item_drop_chance=0.35,
        drop_item_id="ancient_fossil"
    ),
}


# ==============================================================================
# 11. Top.gg Voting Perks & Hints
# ==============================================================================

VOTE_INSTANT_PEBBLES = 100
VOTE_DAILY_PEBBLES_COOLDOWN = 86400        # 24 hours (1x per day cap)
VOTE_EARN_MULTIPLIER = 10                  # 10x multiplier on earn commands
VOTE_SHOP_DISCOUNT_RATE = 0.07             # 7% discount on shop items
VOTE_SHOP_DISCOUNT_PERCENT = 7
VOTE_BUFF_DURATION_SECONDS = 3600          # 1 hour temporary perks
VOTE_ACTIVE_WINDOW_SECONDS = 43200         # 12 hours (Top.gg vote window)

VOTE_HINT_CHANCE_NON_VOTER = 0.25          # 25% chance for non-voters
VOTE_HINT_CHANCE_VOTER = 0.05              # 5% chance for active voters
VOTE_HINT_COOLDOWN_NON_VOTER = 180         # 3 minutes between hints
VOTE_HINT_COOLDOWN_VOTER = 900             # 15 minutes between hints

BUFF_VOTE_EARN_MULT = "vote_earn_mult"
BUFF_VOTE_SHOP_DISCOUNT = "vote_shop_discount"
COOLDOWN_VOTE_DAILY_PEBBLES = "vote_daily_pebbles"
COOLDOWN_VOTE_ACTIVE_WINDOW = "vote_active_window"


def calculate_discounted_price(unit_price: int, discount_rate: float = VOTE_SHOP_DISCOUNT_RATE) -> int:
    """Computes discounted shop unit price, returning at least 1 pebble when discounted."""
    if discount_rate <= 0:
        return unit_price
    return max(1, int(round(unit_price * (1.0 - discount_rate))))

