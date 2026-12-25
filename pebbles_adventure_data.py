"""Shared, version-stable definitions for adventures and journal milestones."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Contract:
    id: str
    item: str
    quantity: int
    reward: int


CONTRACTS = (
    Contract("nursery", "common_fish", 3, 450),
    Contract("banquet", "rare_cod", 2, 1100),
    Contract("research", "ice_geode", 2, 900),
    Contract("museum", "ancient_fossil", 1, 1500),
    Contract("paving", "pebble_cluster", 4, 750),
    Contract("kitchen", "glacier_salmon", 1, 900),
)

# (id, required discoveries, one-time pebble reward)
COLLECTIONS = (
    ("ocean", ("common_fish", "rare_cod", "glacier_salmon", "emperor_squid", "sunken_bottle"), 2000),
    ("earth", ("pebble_cluster", "ice_geode", "ancient_fossil", "uncut_diamond"), 1500),
    ("explorer", ("site_coast", "site_station", "site_glacier"), 2000),
)

# Each route has three distinct encounters. A careful action yields pebbles;
# a successful risky action also finds the corresponding item.
ROUTES = {
    "coast": ("common_fish", "rare_cod", "sunken_bottle"),
    "station": ("pebble_cluster", "ice_geode", "ancient_fossil"),
    "glacier": ("ice_geode", "glacier_salmon", "uncut_diamond"),
}
EXPEDITION_COOLDOWN = 3600
SUPPLIES_COST = 100
