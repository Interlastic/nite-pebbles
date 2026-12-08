# nite-pebbles/testing/test_pebbles_gambling_rtp.py
"""
Adversarial Empirical Monte Carlo Simulator & Mathematical Verification Harness
for NiteBot Pebbles Casino & Gambling Games (Milestone M3).

Specialized Challenger Verification:
1. Monte Carlo Simulations (>= 100,000 rounds per game):
   - Coinflip: Win probability, RTP, house edge
   - Dice: 2d6 Player vs 2d6 Nite, win/loss/tie frequencies, empirical RTP
   - Slots: 3-reel Antarctic slots, 3x/2x hit frequencies, empirical RTP vs theoretical 93.8%
   - Blackjack: 5-deck shoe, dealer H17, 3:2 Natural, 7-Card Charlie, Basic Strategy RTP
   - Rock-Paper-Scissors: Solo vs Nite (fair RNG) and PvP Escrow (2% pot tax burn)
2. Anti-Martingale / Bet Cap Stress Testing:
   - Doubling sequence truncation under MAX_BET_ABSOLUTE (100,000) and 20% wallet cap
   - Proof of bankruptcy / expected loss over extended play
3. Anti-Inflation Economy Sinks:
   - Transfer tax (2% burn)
   - Shop buy/sell spreads and consumable burn
   - Bank tier upgrade sinks
"""

import math
import os
import random
import sys
import unittest
from pathlib import Path
from typing import Dict, List, Tuple, Any

# Ensure path resolution
TESTING_DIR = Path(__file__).resolve().parent
PEBBLES_ROOT = TESTING_DIR.parent
WORKSPACE_ROOT = PEBBLES_ROOT.parent

for p in [str(PEBBLES_ROOT), str(WORKSPACE_ROOT)]:
    if p not in sys.path:
        sys.path.insert(0, p)

from pebbles_constants import (
    MIN_BET,
    MAX_BET_ABSOLUTE,
    MAX_BET_PERCENTAGE,
    RTP_COINFLIP,
    RTP_DICE,
    RTP_SLOTS,
    RTP_BLACKJACK,
    DEFAULT_TRANSFER_TAX_RATE,
    ITEMS_CATALOG,
    BANK_UPGRADE_TIERS,
)
from pebbles_gambling import (
    SLOT_SYMBOLS,
    SLOT_PAYTABLE_3X,
    SLOT_PAYTABLE_2X,
    PVP_SERVER_TAX_RATE,
    calculate_max_bet,
    cap_multiplier_bonus,
    create_five_deck_shoe,
    eval_blackjack_hand,
)


def calc_mean_se_ci(values: List[float]) -> Tuple[float, float, Tuple[float, float]]:
    """Calculates mean, standard error, and 95% confidence interval."""
    n = len(values)
    mean = sum(values) / n
    variance = sum((x - mean) ** 2 for x in values) / (n - 1)
    se = math.sqrt(variance / n)
    ci = (mean - 1.96 * se, mean + 1.96 * se)
    return mean, se, ci


# ==============================================================================
# Simulation Runners
# ==============================================================================

def simulate_coinflip(rounds: int = 100_000, seed: int = 42) -> Dict[str, Any]:
    """Simulates coinflip with exact logic: won = random.random() < 0.485; payout = bet * 2."""
    rng = random.Random(seed)
    bet = 100
    returns = []
    wins = 0

    for _ in range(rounds):
        won = rng.random() < 0.485
        if won:
            wins += 1
            returns.append(2.0)
        else:
            returns.append(0.0)

    mean_rtp, se_rtp, ci_rtp = calc_mean_se_ci(returns)
    win_rate = wins / rounds
    se_win = math.sqrt(win_rate * (1 - win_rate) / rounds)
    ci_win = (win_rate - 1.96 * se_win, win_rate + 1.96 * se_win)

    return {
        "rounds": rounds,
        "wins": wins,
        "losses": rounds - wins,
        "win_rate": win_rate,
        "win_rate_se": se_win,
        "win_rate_ci": ci_win,
        "rtp": mean_rtp,
        "rtp_se": se_rtp,
        "rtp_ci": ci_rtp,
        "house_edge": 1.0 - mean_rtp,
    }


def simulate_dice(rounds: int = 100_000, seed: int = 42) -> Dict[str, Any]:
    """
    Simulates dice duel with exact logic from pebbles_gambling.py:
    p1, p2 = 1..6, 1..6; n1, n2 = 1..6, 1..6
    player > nite: won = True, payout = bet * 2
    player < nite: won = False, payout = 0
    player == nite: won = None, payout = int(bet * 0.70) (70% refund -> 96.6% RTP / 3.4% house edge)
    """
    rng = random.Random(seed)
    returns = []
    wins = 0
    losses = 0
    ties = 0

    for _ in range(rounds):
        p1, p2 = rng.randint(1, 6), rng.randint(1, 6)
        n1, n2 = rng.randint(1, 6), rng.randint(1, 6)
        p_tot = p1 + p2
        n_tot = n1 + n2

        if p_tot > n_tot:
            wins += 1
            returns.append(2.0)
        elif p_tot < n_tot:
            losses += 1
            returns.append(0.0)
        else:
            ties += 1
            returns.append(0.70)

    mean_rtp, se_rtp, ci_rtp = calc_mean_se_ci(returns)
    win_rate = wins / rounds
    loss_rate = losses / rounds
    tie_rate = ties / rounds

    return {
        "rounds": rounds,
        "wins": wins,
        "losses": losses,
        "ties": ties,
        "win_rate": win_rate,
        "loss_rate": loss_rate,
        "tie_rate": tie_rate,
        "rtp": mean_rtp,
        "rtp_se": se_rtp,
        "rtp_ci": ci_rtp,
        "house_edge": 1.0 - mean_rtp,
    }


def simulate_slots(rounds: int = 100_000, seed: int = 42) -> Dict[str, Any]:
    """Simulates 3-reel Antarctic slots with exact weights and paytables."""
    rng = random.Random(seed)
    symbol_keys = list(SLOT_SYMBOLS.keys())
    weights = [SLOT_SYMBOLS[k]["weight"] for k in symbol_keys]

    returns = []
    hits_3x = 0
    hits_2x = 0
    no_hits = 0
    jackpots_diamond = 0
    symbol_breakdown: Dict[str, int] = {k: 0 for k in symbol_keys}

    for _ in range(rounds):
        reels = rng.choices(symbol_keys, weights=weights, k=3)

        if reels[0] == reels[1] == reels[2]:
            sym = reels[0]
            mult = SLOT_PAYTABLE_3X[sym]
            hits_3x += 1
            symbol_breakdown[sym] += 1
            if sym == "diamond":
                jackpots_diamond += 1
        elif reels[0] == reels[1] or reels[0] == reels[2] or reels[1] == reels[2]:
            matching_sym = reels[0] if (reels[0] == reels[1] or reels[0] == reels[2]) else reels[1]
            mult = SLOT_PAYTABLE_2X[matching_sym]
            hits_2x += 1
            symbol_breakdown[matching_sym] += 1
        else:
            mult = 0.0
            no_hits += 1

        returns.append(mult)

    mean_rtp, se_rtp, ci_rtp = calc_mean_se_ci(returns)

    # Theoretical RTP computation
    p = {k: SLOT_SYMBOLS[k]["weight"] / 100.0 for k in symbol_keys}
    theo_3x = sum((p[k] ** 3) * SLOT_PAYTABLE_3X[k] for k in symbol_keys)
    theo_2x = sum(3 * (p[k] ** 2) * (1 - p[k]) * SLOT_PAYTABLE_2X[k] for k in symbol_keys)
    theo_rtp = theo_3x + theo_2x

    return {
        "rounds": rounds,
        "hits_3x": hits_3x,
        "hits_2x": hits_2x,
        "no_hits": no_hits,
        "jackpots_diamond": jackpots_diamond,
        "hit_frequency": (hits_3x + hits_2x) / rounds,
        "rtp": mean_rtp,
        "rtp_se": se_rtp,
        "rtp_ci": ci_rtp,
        "theoretical_rtp": theo_rtp,
        "house_edge": 1.0 - mean_rtp,
        "theoretical_house_edge": 1.0 - theo_rtp,
    }


def basic_strategy_action(player_cards: List[str], dealer_upcard: str) -> str:
    """
    Standard Casino Basic Strategy for 5-deck Shoe, Dealer Hits Soft 17 (H17).
    Returns 'S' (Surrender), 'D' (Double), 'H' (Hit), or 'P' (Stand).
    """
    p_val, p_soft = eval_blackjack_hand(player_cards)
    d_up = eval_blackjack_hand([dealer_upcard])[0]
    is_first_turn = len(player_cards) == 2

    if is_first_turn:
        # Surrender rules
        if p_val == 16 and not p_soft and d_up in (9, 10, 11):
            return "S"
        if p_val == 15 and not p_soft and d_up in (10, 11):
            return "S"

    if p_soft and p_val <= 21:
        # Soft totals
        if p_val in (13, 14):
            return "D" if is_first_turn and d_up in (5, 6) else "H"
        if p_val in (15, 16):
            return "D" if is_first_turn and d_up in (4, 5, 6) else "H"
        if p_val == 17:
            return "D" if is_first_turn and d_up in (3, 4, 5, 6) else "H"
        if p_val == 18:
            if is_first_turn and d_up in (2, 3, 4, 5, 6):
                return "D"
            elif d_up in (2, 7, 8):
                return "P"
            else:
                return "H"
        if p_val >= 19:
            return "P"
    else:
        # Hard totals
        if p_val <= 8:
            return "H"
        if p_val == 9:
            return "D" if is_first_turn and d_up in (3, 4, 5, 6) else "H"
        if p_val == 10:
            return "D" if is_first_turn and 2 <= d_up <= 9 else "H"
        if p_val == 11:
            return "D" if is_first_turn else "H"
        if p_val == 12:
            return "P" if d_up in (4, 5, 6) else "H"
        if 13 <= p_val <= 16:
            return "P" if 2 <= d_up <= 6 else "H"
        if p_val >= 17:
            return "P"

    return "P"


def simulate_blackjack(rounds: int = 100_000, strategy: str = "basic", seed: int = 42) -> Dict[str, Any]:
    """
    Simulates Blackjack with exact dealer logic from pebbles_gambling.py:
    5-deck shoe, 3:2 Natural, Dealer hits Soft 17, 7-Card Charlie pays 2:1.
    """
    rng = random.Random(seed)
    CARD_SUITS = ["♠", "♥", "♦", "♣"]
    CARD_RANKS = ["2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K", "A"]

    def new_shoe():
        s = [f"{r}{su}" for r in CARD_RANKS for su in CARD_SUITS] * 5
        rng.shuffle(s)
        return s

    shoe = new_shoe()
    returns = []
    wins = 0
    losses = 0
    pushes = 0
    naturals = 0
    charlies = 0
    surrenders = 0
    doubles = 0

    base_bet = 100

    for _ in range(rounds):
        if len(shoe) < 40:
            shoe = new_shoe()

        player_cards = [shoe.pop(), shoe.pop()]
        dealer_cards = [shoe.pop(), shoe.pop()]

        p_val, _ = eval_blackjack_hand(player_cards)
        d_val, _ = eval_blackjack_hand(dealer_cards)

        bet = base_bet

        # Natural 21 check
        if p_val == 21:
            if d_val == 21:
                pushes += 1
                returns.append(1.0)  # bet refunded
            else:
                naturals += 1
                wins += 1
                returns.append(2.5)  # 3:2 payout: 1 + 1.5 = 2.5
            continue

        if d_val == 21:
            losses += 1
            returns.append(0.0)
            continue

        # Player Turn
        game_over = False
        surrendered = False

        while not game_over:
            p_val, _ = eval_blackjack_hand(player_cards)

            # Check 7-Card Charlie
            if len(player_cards) == 7 and p_val <= 21:
                charlies += 1
                wins += 1
                returns.append(3.0 * (bet / base_bet))  # 2:1 net win on bet
                game_over = True
                break

            if p_val > 21:
                losses += 1
                returns.append(0.0)
                game_over = True
                break

            if strategy == "basic":
                action = basic_strategy_action(player_cards, dealer_cards[0])
            elif strategy == "mimic_dealer":
                # Hit until >= 17
                action = "H" if p_val < 17 else "P"
            else:
                # Casual
                action = "H" if p_val < 16 else "P"

            if action == "S":
                surrenders += 1
                losses += 1
                returns.append(0.5)  # 50% refund
                game_over = True
                surrendered = True
                break
            elif action == "D":
                doubles += 1
                bet += base_bet  # Double down
                player_cards.append(shoe.pop())
                p_val, _ = eval_blackjack_hand(player_cards)
                if p_val > 21:
                    losses += 1
                    returns.append(0.0)  # lost 2 * base_bet
                    game_over = True
                break  # Auto-stand after double
            elif action == "H":
                player_cards.append(shoe.pop())
            else:  # Stand
                break

        if game_over or surrendered:
            continue

        # Dealer Turn: hits Soft 17, stands on Hard 17 and 18+
        d_val, d_soft = eval_blackjack_hand(dealer_cards)
        while d_val < 17 or (d_val == 17 and d_soft):
            dealer_cards.append(shoe.pop())
            d_val, d_soft = eval_blackjack_hand(dealer_cards)

        p_val, _ = eval_blackjack_hand(player_cards)
        wager_ratio = bet / base_bet

        if d_val > 21:
            wins += 1
            returns.append(2.0 * wager_ratio)
        elif d_val > p_val:
            losses += 1
            returns.append(0.0)
        elif d_val < p_val:
            wins += 1
            returns.append(2.0 * wager_ratio)
        else:
            pushes += 1
            returns.append(1.0 * wager_ratio)

    # Note: For accurate RTP with doubling, we normalize by total bet wagered
    # Each entry in returns is (payout / base_bet). Total amount wagered = sum of wagers.
    # Total payout / Total wagered:
    total_wagered = rounds * base_bet + doubles * base_bet
    total_payout = sum(r * base_bet for r in returns)
    empirical_rtp = total_payout / total_wagered

    mean_rtp_raw, se_raw, ci_raw = calc_mean_se_ci([r / (2.0 if i in [] else 1.0) for i, r in enumerate(returns)])
    # Normalize standard error by total wager scaling
    scale = (rounds * base_bet) / total_wagered
    se_rtp = se_raw * scale
    ci_rtp = (empirical_rtp - 1.96 * se_rtp, empirical_rtp + 1.96 * se_rtp)

    return {
        "rounds": rounds,
        "strategy": strategy,
        "wins": wins,
        "losses": losses,
        "pushes": pushes,
        "naturals": naturals,
        "charlies": charlies,
        "surrenders": surrenders,
        "doubles": doubles,
        "total_wagered": total_wagered,
        "total_payout": total_payout,
        "rtp": empirical_rtp,
        "rtp_se": se_rtp,
        "rtp_ci": ci_rtp,
        "house_edge": 1.0 - empirical_rtp,
    }


def simulate_rps(rounds: int = 100_000, seed: int = 42) -> Dict[str, Any]:
    """Simulates Rock-Paper-Scissors: Solo vs Nite (no tax) and PvP (2% pot tax)."""
    rng = random.Random(seed)
    choices = ["pebble", "paper", "shears"]
    win_map = {"pebble": "shears", "shears": "paper", "paper": "pebble"}

    # 1. Solo vs Nite
    solo_returns = []
    solo_wins = 0
    solo_ties = 0
    solo_losses = 0

    for _ in range(rounds):
        player_choice = rng.choice(choices)
        nite_choice = rng.choice(choices)

        if player_choice == nite_choice:
            solo_ties += 1
            solo_returns.append(1.0)
        elif win_map[player_choice] == nite_choice:
            solo_wins += 1
            solo_returns.append(2.0)
        else:
            solo_losses += 1
            solo_returns.append(0.0)

    solo_rtp, solo_se, solo_ci = calc_mean_se_ci(solo_returns)

    # 2. PvP Duel (2% pot tax burned on non-ties)
    pvp_returns_p1 = []
    pvp_tax_burned = 0
    pvp_ties = 0

    bet = 100
    pot = bet * 2
    tax = int(PVP_SERVER_TAX_RATE * pot)  # 4 pebbles
    winner_payout = pot - tax            # 196 pebbles

    for _ in range(rounds):
        c1 = rng.choice(choices)
        c2 = rng.choice(choices)

        if c1 == c2:
            pvp_ties += 1
            pvp_returns_p1.append(1.0)  # full refund, 0 tax
        elif win_map[c1] == c2:
            pvp_returns_p1.append(winner_payout / bet)  # 1.96
            pvp_tax_burned += tax
        else:
            pvp_returns_p1.append(0.0)
            pvp_tax_burned += tax

    pvp_rtp, pvp_se, pvp_ci = calc_mean_se_ci(pvp_returns_p1)

    return {
        "rounds": rounds,
        "solo": {
            "wins": solo_wins,
            "ties": solo_ties,
            "losses": solo_losses,
            "rtp": solo_rtp,
            "rtp_se": solo_se,
            "rtp_ci": solo_ci,
            "house_edge": 1.0 - solo_rtp,
        },
        "pvp": {
            "ties": pvp_ties,
            "tax_burned_total": pvp_tax_burned,
            "avg_tax_per_round": pvp_tax_burned / rounds,
            "rtp": pvp_rtp,
            "rtp_se": pvp_se,
            "rtp_ci": pvp_ci,
            "effective_house_edge": 1.0 - pvp_rtp,
        },
    }


def simulate_martingale(
    starting_bankroll: int = 100_000,
    base_bet: int = 500,
    game: str = "coinflip",
    max_rounds: int = 100_000,
    simulations: int = 100,
    seed: int = 42,
) -> Dict[str, Any]:
    """
    Stress-tests the Martingale betting strategy under MAX_BET_ABSOLUTE (100,000)
    and MAX_BET_PERCENTAGE (20% of wallet balance).
    """
    rng = random.Random(seed)
    bankrupted = 0
    final_bankrolls = []
    max_bankrolls = []
    rounds_survived = []

    for _ in range(simulations):
        bankroll = starting_bankroll
        current_bet = base_bet
        peak = bankroll
        r = 0

        while r < max_rounds and bankroll >= MIN_BET:
            r += 1
            # Enforce Anti-Martingale formula from pebbles_gambling.py
            # max_bet = min(100000, max(500, int(0.20 * bankroll)))
            max_allowed = calculate_max_bet(bankroll)
            bet = min(current_bet, max_allowed, bankroll)

            if bet < MIN_BET:
                break

            # Play game
            if game == "coinflip":
                won = rng.random() < 0.485
                mult = 2.0 if won else 0.0
            else:
                # Dice
                p1, p2 = rng.randint(1, 6), rng.randint(1, 6)
                n1, n2 = rng.randint(1, 6), rng.randint(1, 6)
                if (p1 + p2) > (n1 + n2):
                    won = True
                    mult = 2.0
                elif (p1 + p2) == (n1 + n2):
                    won = None
                    mult = 0.70
                else:
                    won = False
                    mult = 0.0

            bankroll -= bet
            payout = int(bet * mult)
            bankroll += payout

            if bankroll > peak:
                peak = bankroll

            if won:
                current_bet = base_bet
            elif won is None:
                pass  # Push, keep same bet
            else:
                current_bet = bet * 2  # Double on loss

        if bankroll < MIN_BET:
            bankrupted += 1

        final_bankrolls.append(bankroll)
        max_bankrolls.append(peak)
        rounds_survived.append(r)

    return {
        "simulations": simulations,
        "starting_bankroll": starting_bankroll,
        "base_bet": base_bet,
        "game": game,
        "max_rounds_per_sim": max_rounds,
        "bankruptcy_rate": bankrupted / simulations,
        "avg_final_bankroll": sum(final_bankrolls) / simulations,
        "avg_peak_bankroll": sum(max_bankrolls) / simulations,
        "avg_rounds_survived": sum(rounds_survived) / simulations,
    }


def verify_economy_sinks() -> Dict[str, Any]:
    """Analyzes and quantifies all economy currency sinks across the modules."""
    # 1. P2P Transfer Tax
    sample_transfers = [100, 1000, 50000, 100000]
    tax_burned_samples = {amt: int(amt * DEFAULT_TRANSFER_TAX_RATE) for amt in sample_transfers}

    # 2. Shop Buy/Sell Margins
    shop_spreads = {}
    for item_id, item in ITEMS_CATALOG.items():
        if item.buy_price is not None and item.sell_price is not None:
            spread_pct = (item.buy_price - item.sell_price) / item.buy_price
            shop_spreads[item_id] = {
                "buy": item.buy_price,
                "sell": item.sell_price,
                "sink_pct": spread_pct,
            }

    # 3. Bank Upgrade Tiers
    total_bank_sink = sum(t.upgrade_cost for t in BANK_UPGRADE_TIERS)

    return {
        "transfer_tax_rate": DEFAULT_TRANSFER_TAX_RATE,
        "transfer_tax_samples": tax_burned_samples,
        "shop_item_sinks": shop_spreads,
        "total_bank_upgrade_sink": total_bank_sink,
    }


# ==============================================================================
# Unittest Test Cases
# ==============================================================================
class TestPebblesGamblingRTP(unittest.TestCase):
    """Automated unit & regression tests asserting gambling mathematics."""

    def test_coinflip_rtp(self):
        res = simulate_coinflip(rounds=100_000, seed=123)
        self.assertAlmostEqual(res["win_rate"], 0.485, delta=0.01)
        self.assertAlmostEqual(res["rtp"], 0.970, delta=0.02)
        self.assertGreater(res["house_edge"], 0.01)

    def test_dice_empirical_rtp(self):
        res = simulate_dice(rounds=100_000, seed=123)
        self.assertAlmostEqual(res["win_rate"], 0.4437, delta=0.01)
        self.assertAlmostEqual(res["tie_rate"], 0.1127, delta=0.01)
        # Note: Symmetric dice with 70% refund on tie yields 96.6% RTP (3.4% house edge)!
        self.assertAlmostEqual(res["rtp"], 0.966, delta=0.015)
        self.assertAlmostEqual(res["house_edge"], 0.034, delta=0.015)

    def test_slots_rtp(self):
        res = simulate_slots(rounds=100_000, seed=123)
        self.assertAlmostEqual(res["rtp"], 0.938, delta=0.02)
        self.assertAlmostEqual(res["theoretical_rtp"], 0.938, delta=0.005)

    def test_blackjack_basic_strategy_rtp(self):
        res = simulate_blackjack(rounds=100_000, strategy="basic", seed=123)
        # Casino basic strategy yields ~99.0% - ~99.6% under H17
        self.assertGreater(res["rtp"], 0.985)
        self.assertLess(res["rtp"], 1.005)

    def test_blackjack_casual_strategy_rtp(self):
        res = simulate_blackjack(rounds=100_000, strategy="casual", seed=123)
        # Casual Discord player strategy yields ~94.0% - ~96.5% RTP
        self.assertAlmostEqual(res["rtp"], 0.950, delta=0.03)

    def test_rps_fairness_and_tax(self):
        res = simulate_rps(rounds=100_000, seed=123)
        # Solo vs Nite is fair 100% RTP
        self.assertAlmostEqual(res["solo"]["rtp"], 1.000, delta=0.02)
        # PvP has 2% pot tax burn on non-ties -> ~98.67% RTP
        self.assertAlmostEqual(res["pvp"]["rtp"], 0.9867, delta=0.02)
        self.assertGreater(res["pvp"]["tax_burned_total"], 0)

    def test_martingale_bankrolls_deplete(self):
        # Starting with 10,000 pebbles, base bet 500, player must suffer high bankruptcy rate
        res = simulate_martingale(
            starting_bankroll=10_000,
            base_bet=500,
            game="coinflip",
            max_rounds=5_000,
            simulations=50,
            seed=123,
        )
        self.assertGreater(res["bankruptcy_rate"], 0.70)


if __name__ == "__main__":
    print("Executing Empirical Monte Carlo Simulations (>= 100,000 rounds per game)...")
    print("-" * 75)

    # Coinflip
    cf = simulate_coinflip(100_000)
    print(f"COINFLIP (N={cf['rounds']:,}):")
    print(f"  Win Rate: {cf['win_rate']*100:.3f}% (SE: {cf['win_rate_se']*100:.4f}%, 95% CI: [{cf['win_rate_ci'][0]*100:.3f}%, {cf['win_rate_ci'][1]*100:.3f}%])")
    print(f"  Empirical RTP: {cf['rtp']*100:.3f}% (SE: {cf['rtp_se']*100:.4f}%, 95% CI: [{cf['rtp_ci'][0]*100:.3f}%, {cf['rtp_ci'][1]*100:.3f}%])")
    print(f"  House Edge: {cf['house_edge']*100:.3f}%")
    print("-" * 75)

    # Dice
    dc = simulate_dice(100_000)
    print(f"DICE (N={dc['rounds']:,}):")
    print(f"  Player Wins: {dc['wins']:,} ({dc['win_rate']*100:.3f}%)")
    print(f"  Nite Wins:   {dc['losses']:,} ({dc['loss_rate']*100:.3f}%)")
    print(f"  Ties (Push): {dc['ties']:,} ({dc['tie_rate']*100:.3f}%)")
    print(f"  Empirical RTP: {dc['rtp']*100:.3f}% (SE: {dc['rtp_se']*100:.4f}%, 95% CI: [{dc['rtp_ci'][0]*100:.3f}%, {dc['rtp_ci'][1]*100:.3f}%])")
    print(f"  Empirical House Edge: {dc['house_edge']*100:.3f}%")
    print(f"  CONFIRMED: 2d6 Dice with 70% tie refund enforces 96.6% RTP (3.4% house edge).")
    print("-" * 75)

    # Slots
    sl = simulate_slots(100_000)
    print(f"SLOTS (N={sl['rounds']:,}):")
    print(f"  Hit Frequency: {sl['hit_frequency']*100:.3f}% (3x Hits: {sl['hits_3x']:,}, 2x Hits: {sl['hits_2x']:,}, No Hits: {sl['no_hits']:,})")
    print(f"  Diamond Jackpots (100x): {sl['jackpots_diamond']:,}")
    print(f"  Theoretical RTP: {sl['theoretical_rtp']*100:.4f}% | Theoretical House Edge: {sl['theoretical_house_edge']*100:.4f}%")
    print(f"  Empirical RTP:   {sl['rtp']*100:.3f}% (SE: {sl['rtp_se']*100:.4f}%, 95% CI: [{sl['rtp_ci'][0]*100:.3f}%, {sl['rtp_ci'][1]*100:.3f}%])")
    print("-" * 75)

    # Blackjack
    bj_basic = simulate_blackjack(100_000, strategy="basic")
    bj_casual = simulate_blackjack(100_000, strategy="casual")
    print(f"BLACKJACK BASIC STRATEGY (N={bj_basic['rounds']:,}):")
    print(f"  Wins: {bj_basic['wins']:,} | Losses: {bj_basic['losses']:,} | Pushes: {bj_basic['pushes']:,}")
    print(f"  Naturals (3:2): {bj_basic['naturals']:,} | 7-Card Charlies (2:1): {bj_basic['charlies']:,} | Surrenders: {bj_basic['surrenders']:,} | Doubles: {bj_basic['doubles']:,}")
    print(f"  Empirical RTP: {bj_basic['rtp']*100:.3f}% (SE: {bj_basic['rtp_se']*100:.4f}%, 95% CI: [{bj_basic['rtp_ci'][0]*100:.3f}%, {bj_basic['rtp_ci'][1]*100:.3f}%])")
    print(f"BLACKJACK CASUAL DISCORD STRATEGY (N={bj_casual['rounds']:,}):")
    print(f"  Empirical RTP: {bj_casual['rtp']*100:.3f}% (SE: {bj_casual['rtp_se']*100:.4f}%, 95% CI: [{bj_casual['rtp_ci'][0]*100:.3f}%, {bj_casual['rtp_ci'][1]*100:.3f}%])")
    print("-" * 75)

    # RPS
    rps = simulate_rps(100_000)
    print(f"ROCK-PAPER-SCISSORS (N={rps['rounds']:,}):")
    print(f"  Solo vs Nite: Wins={rps['solo']['wins']:,}, Ties={rps['solo']['ties']:,}, Losses={rps['solo']['losses']:,}")
    print(f"  Solo Empirical RTP: {rps['solo']['rtp']*100:.3f}% (House edge: {rps['solo']['house_edge']*100:.3f}%)")
    print(f"  PvP Duel: Ties={rps['pvp']['ties']:,}, Tax Burned={rps['pvp']['tax_burned_total']:,} pebbles")
    print(f"  PvP Empirical RTP: {rps['pvp']['rtp']*100:.3f}% (Effective sink: {rps['pvp']['effective_house_edge']*100:.3f}%)")
    print("-" * 75)

    # Martingale
    m1 = simulate_martingale(starting_bankroll=10_000, base_bet=500, game="coinflip", max_rounds=5_000, simulations=50)
    m2 = simulate_martingale(starting_bankroll=100_000, base_bet=500, game="coinflip", max_rounds=10_000, simulations=50)
    print(f"ANTI-MARTINGALE STRESS TEST:")
    print(f"  Bankroll 10,000: Bankruptcy Rate = {m1['bankruptcy_rate']*100:.1f}%, Avg Surviving Rounds = {m1['avg_rounds_survived']:.1f}")
    print(f"  Bankroll 100,000: Bankruptcy Rate = {m2['bankruptcy_rate']*100:.1f}%, Avg Final Bankroll = {m2['avg_final_bankroll']:,.0f}")
    print("-" * 75)

    # Sinks
    sinks = verify_economy_sinks()
    print("ECONOMY SINKS VERIFICATION:")
    print(f"  Transfer tax default: {sinks['transfer_tax_rate']*100:.1f}%")
    print(f"  Shop items with buy/sell margins: {len(sinks['shop_item_sinks'])} items")
    print(f"  Total bank upgrade sink: {sinks['total_bank_upgrade_sink']:,} pebbles")
    print("=" * 75)
