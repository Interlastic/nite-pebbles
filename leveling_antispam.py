"""Customizable anti-spam & behavior penalty engine for Nite-Pebbles Leveling.

Detects duplicate/repeated messages, character/symbol/caps spam, low-effort
word spam, and rapid-fire burst messaging during cooldown. Each rule supports
customizable thresholds and selectable actions (`reduce_xp`, `zero_xp`,
`subtract_xp`, `extend_cooldown`).
"""

from __future__ import annotations

import copy
import difflib
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, List, Optional, Tuple

PENALTY_ACTIONS: Tuple[str, ...] = (
    "reduce_xp",
    "zero_xp",
    "subtract_xp",
    "extend_cooldown",
)

DEFAULT_ANTISPAM_CONFIG: Dict[str, Any] = {
    "enabled": False,
    # 1. Duplicate / repeated message detection
    "duplicate_enabled": True,
    "duplicate_window_seconds": 120,
    "duplicate_history_size": 5,
    "duplicate_similarity": 0.90,
    "duplicate_action": "zero_xp",
    "duplicate_penalty_value": 50,
    # 2. Character / symbol / caps spam detection
    "char_spam_enabled": True,
    "max_repeated_chars": 5,
    "min_unique_ratio": 0.25,
    "max_caps_ratio": 0.85,
    "char_spam_action": "reduce_xp",
    "char_spam_penalty_value": 75,
    # 3. Low-effort / short word spam detection
    "low_effort_enabled": False,
    "min_word_count": 2,
    "low_effort_action": "reduce_xp",
    "low_effort_penalty_value": 50,
    # 4. Rapid-fire / burst during cooldown
    "burst_enabled": False,
    "burst_threshold": 3,
    "burst_extra_cooldown": 30,
}

_WHITESPACE_RE = re.compile(r"\s+")
_MAX_TRACKED_USERS = 20_000


def normalize_antispam_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Normalize and clamp a guild's anti-spam configuration dict."""
    cfg = copy.deepcopy(DEFAULT_ANTISPAM_CONFIG)
    if not isinstance(raw, dict):
        return cfg

    for bkey in (
        "enabled",
        "duplicate_enabled",
        "char_spam_enabled",
        "low_effort_enabled",
        "burst_enabled",
    ):
        cfg[bkey] = bool(raw.get(bkey, cfg[bkey]))

    def _clamp_int(key: str, lo: int, hi: int) -> None:
        try:
            cfg[key] = max(lo, min(hi, int(raw.get(key, cfg[key]))))
        except (TypeError, ValueError):
            pass

    def _clamp_float(key: str, lo: float, hi: float) -> None:
        try:
            cfg[key] = round(max(lo, min(hi, float(raw.get(key, cfg[key])))), 2)
        except (TypeError, ValueError):
            pass

    _clamp_int("duplicate_window_seconds", 10, 3600)
    _clamp_int("duplicate_history_size", 1, 20)
    _clamp_float("duplicate_similarity", 0.50, 1.00)
    _clamp_int("duplicate_penalty_value", 0, 1000)

    _clamp_int("max_repeated_chars", 3, 50)
    _clamp_float("min_unique_ratio", 0.05, 0.80)
    _clamp_float("max_caps_ratio", 0.50, 1.00)
    _clamp_int("char_spam_penalty_value", 0, 1000)

    _clamp_int("min_word_count", 1, 20)
    _clamp_int("low_effort_penalty_value", 0, 1000)

    _clamp_int("burst_threshold", 1, 20)
    _clamp_int("burst_extra_cooldown", 5, 600)

    for akey in ("duplicate_action", "char_spam_action", "low_effort_action"):
        val = str(raw.get(akey, cfg[akey])).strip().lower()
        if val in PENALTY_ACTIONS:
            cfg[akey] = val

    return cfg


def _normalize_text(content: str) -> str:
    return _WHITESPACE_RE.sub(" ", (content or "").strip().lower())


def has_char_spam(content: str, cfg: Dict[str, Any]) -> bool:
    """Return True if `content` violates repeated-character, unique-ratio, or caps rules."""
    text = (content or "").strip()
    if not text:
        return False

    # 1. Long run of identical characters (e.g., "aaaaaaa", "!!!!!!")
    max_rep = int(cfg.get("max_repeated_chars", 5))
    if max_rep >= 3:
        run = 1
        prev = ""
        for ch in text.lower():
            if ch == prev and not ch.isspace():
                run += 1
                if run >= max_rep:
                    return True
            else:
                run = 1
                prev = ch

    # 2. Low unique-character ratio (e.g., "abababababab") on messages >= 8 non-space chars
    compact = "".join(ch for ch in text.lower() if not ch.isspace())
    min_unique = float(cfg.get("min_unique_ratio", 0.25))
    if len(compact) >= 8 and min_unique > 0:
        ratio = len(set(compact)) / len(compact)
        if ratio < min_unique:
            return True

    # 3. Excessive ALL-CAPS ratio on messages >= 10 alphabetic chars (1.0 disables)
    max_caps = float(cfg.get("max_caps_ratio", 0.85))
    if max_caps < 1.0:
        alpha = [ch for ch in text if ch.isalpha()]
        if len(alpha) >= 10:
            caps_ratio = sum(1 for ch in alpha if ch.isupper()) / len(alpha)
            if caps_ratio >= max_caps:
                return True

    return False


def is_low_effort_message(content: str, cfg: Dict[str, Any]) -> bool:
    """Return True if `content` has fewer words than `min_word_count`."""
    min_words = int(cfg.get("min_word_count", 2))
    if min_words <= 1:
        return False
    words = [w for w in _WHITESPACE_RE.split((content or "").strip()) if w]
    return len(words) < min_words


def _text_similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return difflib.SequenceMatcher(None, a, b).ratio()


@dataclass
class AntiSpamResult:
    """Result of evaluating a message against the anti-spam penalty engine."""

    xp_delta: int
    extra_cooldown: int = 0
    triggered_rules: List[str] = field(default_factory=list)
    blocked: bool = False


class AntiSpamTracker:
    """RAM-only rolling message history and cooldown-burst tracker."""

    def __init__(self) -> None:
        # (guild_id, user_id) -> deque[(timestamp, normalized_text)]
        self._history: Dict[Tuple[int, int], Deque[Tuple[float, str]]] = {}
        # (guild_id, user_id) -> count of messages sent during active cooldown
        self._burst_counts: Dict[Tuple[int, int], int] = {}

    def _evict_if_needed(self) -> None:
        if len(self._history) > _MAX_TRACKED_USERS:
            # Drop oldest 25% of keys
            drop_n = _MAX_TRACKED_USERS // 4
            for key in list(self._history.keys())[:drop_n]:
                self._history.pop(key, None)
        if len(self._burst_counts) > _MAX_TRACKED_USERS:
            drop_n = _MAX_TRACKED_USERS // 4
            for key in list(self._burst_counts.keys())[:drop_n]:
                self._burst_counts.pop(key, None)

    def record_cooldown_burst(
        self,
        guild_id: int,
        user_id: int,
        config: Dict[str, Any],
    ) -> int:
        """Record a message sent while on cooldown; return extra cooldown seconds if threshold hit."""
        cfg = normalize_antispam_config(config)
        if not cfg["enabled"] or not cfg["burst_enabled"]:
            return 0
        key = (int(guild_id), int(user_id))
        self._evict_if_needed()
        count = self._burst_counts.get(key, 0) + 1
        self._burst_counts[key] = count
        if count >= int(cfg["burst_threshold"]):
            self._burst_counts[key] = 0
            return int(cfg["burst_extra_cooldown"])
        return 0

    def reset_burst(self, guild_id: int, user_id: int) -> None:
        self._burst_counts.pop((int(guild_id), int(user_id)), None)

    def evaluate(
        self,
        guild_id: int,
        user_id: int,
        content: str,
        base_xp: int,
        config: Dict[str, Any],
        *,
        now: Optional[float] = None,
    ) -> AntiSpamResult:
        """Evaluate `content` and return adjusted XP delta and any extra cooldown."""
        cfg = normalize_antispam_config(config)
        if not cfg["enabled"]:
            return AntiSpamResult(xp_delta=int(base_xp))

        ts = time.monotonic() if now is None else float(now)
        key = (int(guild_id), int(user_id))
        norm = _normalize_text(content)
        self._evict_if_needed()

        triggered: List[Tuple[str, str, int]] = []

        # 1. Duplicate / repeated message check
        if cfg["duplicate_enabled"] and norm:
            window = int(cfg["duplicate_window_seconds"])
            hist_size = int(cfg["duplicate_history_size"])
            sim_thresh = float(cfg["duplicate_similarity"])
            hist = self._history.get(key)
            is_dup = False
            if hist:
                for prev_ts, prev_text in list(hist):
                    if (ts - prev_ts) <= window:
                        if _text_similarity(norm, prev_text) >= sim_thresh:
                            is_dup = True
                            break
            if is_dup:
                triggered.append(
                    ("duplicate", cfg["duplicate_action"], int(cfg["duplicate_penalty_value"]))
                )
            # Record current message in bounded history
            if hist is None:
                hist = deque(maxlen=max(1, hist_size))
                self._history[key] = hist
            elif hist.maxlen != hist_size:
                hist = deque(hist, maxlen=max(1, hist_size))
                self._history[key] = hist
            hist.append((ts, norm))

        # 2. Character / symbol / caps spam check
        if cfg["char_spam_enabled"] and has_char_spam(content, cfg):
            triggered.append(
                ("char_spam", cfg["char_spam_action"], int(cfg["char_spam_penalty_value"]))
            )

        # 3. Low-effort / short word spam check
        if cfg["low_effort_enabled"] and is_low_effort_message(content, cfg):
            triggered.append(
                ("low_effort", cfg["low_effort_action"], int(cfg["low_effort_penalty_value"]))
            )

        if not triggered:
            return AntiSpamResult(xp_delta=int(base_xp))

        xp_delta = int(base_xp)
        extra_cd = 0
        blocked = False
        rule_names: List[str] = []

        for rule_name, action, val in triggered:
            rule_names.append(rule_name)
            if action == "zero_xp":
                xp_delta = 0
                blocked = True
            elif action == "reduce_xp":
                if not blocked:
                    pct = max(0, min(100, val))
                    xp_delta = max(0, int(round(xp_delta * (1.0 - pct / 100.0))))
                    if xp_delta == 0:
                        blocked = True
            elif action == "subtract_xp":
                penalty = max(1, val)
                xp_delta = -penalty
                blocked = True
            elif action == "extend_cooldown":
                extra_cd += max(5, val)

        return AntiSpamResult(
            xp_delta=xp_delta,
            extra_cooldown=extra_cd,
            triggered_rules=rule_names,
            blocked=blocked,
        )
