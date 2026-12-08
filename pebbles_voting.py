# nite-pebbles/pebbles_voting.py
"""
Top.gg Voting Perks & Non-Invasive Vote Hints for NiteBot Pebbles Economy.
- Hooks into core.topgg.topgg vote tracker (live votes & offline catch-up).
- Grants 100 instant pebbles (max 1x per 24h), temporary 10x earn multiplier,
  and temporary 7% shop discount.
- Provides non-invasive localized vote hints (more frequent for non-voters than voters).
"""

from __future__ import annotations

import datetime
import logging
import os
import random
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from discord.ext import commands

_CURRENT_DIR = Path(__file__).resolve().parent
_WORKSPACE_ROOT = _CURRENT_DIR.parent
for _p in [str(_CURRENT_DIR), str(_WORKSPACE_ROOT)]:
    if _p not in sys.path:
        sys.path.insert(0, _p)

from pebbles_constants import (
    VOTE_INSTANT_PEBBLES,
    VOTE_DAILY_PEBBLES_COOLDOWN,
    VOTE_EARN_MULTIPLIER,
    VOTE_SHOP_DISCOUNT_RATE,
    VOTE_SHOP_DISCOUNT_PERCENT,
    VOTE_BUFF_DURATION_SECONDS,
    VOTE_ACTIVE_WINDOW_SECONDS,
    VOTE_HINT_CHANCE_NON_VOTER,
    VOTE_HINT_CHANCE_VOTER,
    VOTE_HINT_COOLDOWN_NON_VOTER,
    VOTE_HINT_COOLDOWN_VOTER,
    BUFF_VOTE_EARN_MULT,
    BUFF_VOTE_SHOP_DISCOUNT,
    COOLDOWN_VOTE_DAILY_PEBBLES,
    COOLDOWN_VOTE_ACTIVE_WINDOW,
)
from pebbles_db import pebbles_db

try:
    from core.topgg import topgg, VoteData
except ImportError:
    topgg = None
    VoteData = None
    _topgg_path = _WORKSPACE_ROOT / "core" / "topgg.py"
    if _topgg_path.exists():
        try:
            import importlib.util
            _spec = importlib.util.spec_from_file_location("core.topgg", str(_topgg_path))
            if _spec and _spec.loader:
                _mod = importlib.util.module_from_spec(_spec)
                sys.modules["core.topgg"] = _mod
                _spec.loader.exec_module(_mod)
                topgg = _mod.topgg
                VoteData = _mod.VoteData
        except Exception:
            topgg = None
            VoteData = None

try:
    from locales import get_string, get_list
except ImportError:
    def get_string(key: str, lang: str = "en", **kwargs: Any) -> str:
        return f"[{key}]"

    def get_list(key: str, lang: str = "en") -> list[str]:
        return []

logger = logging.getLogger("pebbles_voting")

# In-memory hint throttling, RNG, and short-lived voter cache
_LAST_HINT_AT: Dict[int, float] = {}
_VOTER_STATUS_CACHE: Dict[int, Tuple[bool, float]] = {}
_HINT_RNG = random.Random()


def reset_hint_state() -> None:
    """Clears in-memory hint cooldowns and voter cache (used in tests)."""
    _LAST_HINT_AT.clear()
    _VOTER_STATUS_CACHE.clear()


def get_vote_url(bot: Optional[Any] = None) -> str:
    """Resolves the Top.gg vote URL from env, bot user ID, or fallback."""
    env_url = os.getenv("TOP_GG_VOTE_URL")
    if env_url and env_url.strip():
        return env_url.strip()
    bot_user = getattr(bot, "user", None)
    bot_id = getattr(bot_user, "id", None)
    if bot_id:
        return f"https://top.gg/bot/{bot_id}/vote"
    return "https://top.gg"


async def handle_topgg_vote(vote: Any, db_inst: Optional[Any] = None) -> Dict[str, Any]:
    """
    Processes an incoming Top.gg VoteData event:
    - Grants 100 pebbles at most once per 24h.
    - Activates temporary 10x earn multiplier and 7% shop discount if vote is still active.
    """
    user_id = getattr(vote, "discord_id", None)
    if user_id is None:
        platform_id = getattr(vote, "platform_id", None)
        if platform_id is not None and str(platform_id).isdigit():
            user_id = int(str(platform_id))

    if user_id is None:
        logger.warning("Ignoring Top.gg vote without a valid Discord user ID: %r", vote)
        return {"handled": False, "reason": "no_discord_id"}

    pdb = db_inst or pebbles_db
    await pdb.ensure_tables()

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    expires_at = getattr(vote, "expires_at", None)
    if isinstance(expires_at, datetime.datetime) and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=datetime.timezone.utc)
    vote_still_active = (expires_at is None) or (expires_at > now_utc)

    # 1. One-time per day 100 pebbles reward
    pebbles_granted = 0
    is_ready, _ = await pdb.atomic_check_and_update_cooldown(
        user_id, COOLDOWN_VOTE_DAILY_PEBBLES, VOTE_DAILY_PEBBLES_COOLDOWN
    )
    if is_ready:
        new_bal = await pdb.atomic_credit_wallet(user_id, VOTE_INSTANT_PEBBLES)
        pebbles_granted = VOTE_INSTANT_PEBBLES
        try:
            async with pdb.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO pebbles_transactions (
                        sender_id, recipient_id, amount, transaction_type,
                        balance_after_recipient, note
                    ) VALUES (NULL, $1, $2, 'vote_reward', $3, 'Top.gg daily vote reward')
                    """,
                    user_id,
                    VOTE_INSTANT_PEBBLES,
                    new_bal,
                )
        except Exception as e:
            logger.warning("Failed to log vote_reward transaction for user %s: %s", user_id, e)

    # 2. Temporary buffs & active voter window
    if vote_still_active:
        await pdb.set_active_buff(
            user_id,
            BUFF_VOTE_EARN_MULT,
            VOTE_BUFF_DURATION_SECONDS,
            {"multiplier": VOTE_EARN_MULTIPLIER},
        )
        await pdb.set_active_buff(
            user_id,
            BUFF_VOTE_SHOP_DISCOUNT,
            VOTE_BUFF_DURATION_SECONDS,
            {"discount_rate": VOTE_SHOP_DISCOUNT_RATE},
        )
        await pdb.record_cooldown(user_id, COOLDOWN_VOTE_ACTIVE_WINDOW, time.time())
        _VOTER_STATUS_CACHE[user_id] = (True, time.time() + 300.0)

    return {
        "handled": True,
        "user_id": user_id,
        "pebbles_granted": pebbles_granted,
        "buffs_granted": vote_still_active,
    }


async def get_earn_multiplier(user_id: int, db_inst: Optional[Any] = None) -> int:
    """Returns VOTE_EARN_MULTIPLIER if user has an active vote earn buff, else 1."""
    pdb = db_inst or pebbles_db
    try:
        if await pdb.has_active_buff(user_id, BUFF_VOTE_EARN_MULT):
            return VOTE_EARN_MULTIPLIER
    except Exception:
        pass
    return 1


async def get_shop_discount_rate(user_id: int, db_inst: Optional[Any] = None) -> float:
    """Returns VOTE_SHOP_DISCOUNT_RATE if user has an active vote shop discount buff, else 0.0."""
    pdb = db_inst or pebbles_db
    try:
        if await pdb.has_active_buff(user_id, BUFF_VOTE_SHOP_DISCOUNT):
            return VOTE_SHOP_DISCOUNT_RATE
    except Exception:
        pass
    return 0.0


async def is_active_voter(user_id: int, db_inst: Optional[Any] = None) -> bool:
    """Returns True if the user currently has active vote buffs or voted within the 12h window."""
    pdb = db_inst or pebbles_db
    try:
        if await pdb.has_active_buff(user_id, BUFF_VOTE_EARN_MULT):
            return True
        if await pdb.has_active_buff(user_id, BUFF_VOTE_SHOP_DISCOUNT):
            return True
        is_ready, _ = await pdb.get_cooldown_remaining(
            user_id, COOLDOWN_VOTE_ACTIVE_WINDOW, VOTE_ACTIVE_WINDOW_SECONDS
        )
        if not is_ready:
            return True
    except Exception:
        pass

    cached = _VOTER_STATUS_CACHE.get(user_id)
    if cached and cached[1] > time.time():
        return cached[0]
    return False


async def maybe_get_vote_hint(
    user_id: int,
    lang: str = "en",
    bot: Optional[Any] = None,
    context: str = "general",
    db_inst: Optional[Any] = None,
    rng: Optional[random.Random] = None,
) -> Optional[str]:
    """
    Probabilistically returns a localized, non-invasive vote hint.
    Non-voters see hints more often (25%, 3m cooldown) than voters (5%, 15m cooldown).
    """
    voter = await is_active_voter(user_id, db_inst=db_inst)
    now = time.time()
    cooldown = VOTE_HINT_COOLDOWN_VOTER if voter else VOTE_HINT_COOLDOWN_NON_VOTER
    last_hint = _LAST_HINT_AT.get(user_id, 0.0)
    if now - last_hint < cooldown:
        return None

    rand_src = rng or _HINT_RNG
    chance = VOTE_HINT_CHANCE_VOTER if voter else VOTE_HINT_CHANCE_NON_VOTER
    if rand_src.random() >= chance:
        return None

    _LAST_HINT_AT[user_id] = now
    vote_url = get_vote_url(bot)

    if voter:
        mult = await get_earn_multiplier(user_id, db_inst=db_inst)
        disc = await get_shop_discount_rate(user_id, db_inst=db_inst)
        if mult > 1 or disc > 0:
            return get_string(
                "pebbles.vote.hint_voter_active",
                lang,
                multiplier=VOTE_EARN_MULTIPLIER,
                discount=VOTE_SHOP_DISCOUNT_PERCENT,
            )
        return get_string("pebbles.vote.hint_voter_thanks", lang, url=vote_url)

    hints = get_list("pebbles.vote.hints_non_voter", lang)
    if hints:
        template_str = rand_src.choice(hints)
        try:
            return template_str.format(
                pebbles=VOTE_INSTANT_PEBBLES,
                multiplier=VOTE_EARN_MULTIPLIER,
                discount=VOTE_SHOP_DISCOUNT_PERCENT,
                url=vote_url,
            )
        except Exception:
            return template_str
    return None


def append_vote_hint(footer: Optional[str], hint: Optional[str]) -> Optional[str]:
    """Appends a vote hint as a second subtext line without breaking ui_templates footer prefixing."""
    if not hint:
        return footer
    if not footer:
        return hint
    return f"{footer}\n-# {hint}"


class PebblesVoting(commands.Cog, name="PebblesVoting"):
    """Registers the Top.gg vote handler for Pebbles economy perks."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        if topgg is not None:
            topgg.add_vote_handler(self._on_vote)

    async def cog_unload(self) -> None:
        if topgg is not None:
            topgg.remove_vote_handler(self._on_vote)

    async def _on_vote(self, vote: Any) -> None:
        try:
            await handle_topgg_vote(vote)
        except Exception as e:
            logger.error("Failed to handle Top.gg vote %r: %s", vote, e, exc_info=True)


async def setup(bot: commands.Bot) -> None:
    """Extension loader entry point."""
    await bot.add_cog(PebblesVoting(bot))
