"""XP & level importers for Nite-Pebbles Leveling.

Supports:
1. Tokenless public leaderboard APIs (MEE6, Lurkr).
2. Data export file uploads (JSON & CSV: Arcane, Lurkr, MEE6, generic).
3. Leaderboard screenshot extraction via Vision AI + guild member matching.
"""

from __future__ import annotations

import asyncio
import csv
import difflib
import io
import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple

from leveling_curves import total_xp_for_level

IMPORT_STRATEGIES: Tuple[str, ...] = ("overwrite", "merge_max", "add")
IMPORT_VALUE_MODES: Tuple[str, ...] = ("xp", "level")
API_SOURCES: Tuple[str, ...] = ("mee6", "lurkr")

MAX_IMPORT_ROWS = 10_000
MAX_API_PAGES = 25


class ImportSourceError(RuntimeError):
    """Raised when an external API or import source fails with a user-facing reason."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(detail or code)
        self.code = code
        self.detail = detail


@dataclass
class ImportRecord:
    """Normalized member XP/level record ready for import."""

    user_id: int
    xp: Optional[int] = None
    level: Optional[int] = None
    messages: int = 0
    username: str = ""


@dataclass
class ScreenshotMatchResult:
    """Result of matching Vision-extracted rows against guild members."""

    matched: List[ImportRecord] = field(default_factory=list)
    unmatched: List[Dict[str, Any]] = field(default_factory=list)
    reason: Optional[str] = None


def _parse_int(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return max(0, int(val))
    s = str(val).strip().lower().replace(",", "").replace(" ", "")
    if not s:
        return None
    # Handle compact suffixes like "12.5k" or "1.2m"
    mult = 1
    if s.endswith("k"):
        mult = 1_000
        s = s[:-1]
    elif s.endswith("m"):
        mult = 1_000_000
        s = s[:-1]
    elif s.endswith("xp"):
        s = s[:-2].strip()
    try:
        return max(0, int(round(float(s) * mult)))
    except ValueError:
        return None


def _parse_user_id(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    s = str(val).strip()
    if s.startswith("<@") and s.endswith(">"):
        s = s[2:-1].lstrip("!")
    if s.isdigit():
        uid = int(s)
        if uid > 0:
            return uid
    return None


def _extract_record_from_dict(item: Dict[str, Any]) -> Optional[ImportRecord]:
    if not isinstance(item, dict):
        return None
    uid = None
    for key in ("user_id", "userId", "id", "discord_id", "discordId", "member_id"):
        if key in item:
            uid = _parse_user_id(item[key])
            if uid is not None:
                break
    if uid is None and isinstance(item.get("user"), dict):
        uid = _parse_user_id(item["user"].get("id"))
    if uid is None:
        return None

    xp = None
    for key in ("xp", "total_xp", "totalXp", "exp", "experience", "score"):
        if key in item and item[key] is not None:
            raw_xp = item[key]
            # Lurkr / MEE6 sometimes store xp as nested dict or int
            if isinstance(raw_xp, dict):
                xp = _parse_int(raw_xp.get("total") or raw_xp.get("xp"))
            else:
                xp = _parse_int(raw_xp)
            if xp is not None:
                break

    level = None
    for key in ("level", "lvl", "rank_level"):
        if key in item and item[key] is not None:
            level = _parse_int(item[key])
            if level is not None:
                break

    if xp is None and level is None:
        return None

    messages = 0
    for key in ("messages", "message_count", "messageCount", "msg_count"):
        if key in item and item[key] is not None:
            parsed_msg = _parse_int(item[key])
            if parsed_msg is not None:
                messages = parsed_msg
                break

    username = str(item.get("username") or item.get("name") or "")
    return ImportRecord(user_id=uid, xp=xp, level=level, messages=messages, username=username)


# ---------------------------------------------------------------------------
# 1. Tokenless Public Leaderboard API Importers
# ---------------------------------------------------------------------------

async def fetch_mee6_leaderboard(
    guild_id: int,
    *,
    max_pages: int = MAX_API_PAGES,
    session: Optional[Any] = None,
) -> List[ImportRecord]:
    """Fetch public MEE6 leaderboard entries without any API token."""
    import aiohttp

    own_session = session is None
    if own_session:
        session = aiohttp.ClientSession(
            headers={"User-Agent": "NiteBot-Leveling-Importer/1.0"}
        )

    records: List[ImportRecord] = []
    seen_ids = set()
    try:
        for page in range(max(1, min(max_pages, MAX_API_PAGES))):
            url = (
                f"https://mee6.xyz/api/plugins/levels/leaderboard/{int(guild_id)}"
                f"?page={page}&limit=100"
            )
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                if resp.status == 401 or resp.status == 403:
                    raise ImportSourceError("private_leaderboard", "MEE6 leaderboard is private.")
                if resp.status == 404:
                    raise ImportSourceError("not_found", "No MEE6 leaderboard found for this server.")
                if resp.status == 429:
                    if records:
                        break
                    raise ImportSourceError("rate_limited", "MEE6 rate limit reached.")
                if resp.status != 200:
                    raise ImportSourceError("http_error", f"MEE6 returned HTTP {resp.status}.")
                payload = await resp.json(content_type=None)

            players = payload.get("players") if isinstance(payload, dict) else None
            if not players:
                break
            for p in players:
                rec = _extract_record_from_dict(p)
                if rec and rec.user_id not in seen_ids:
                    seen_ids.add(rec.user_id)
                    records.append(rec)
                if len(records) >= MAX_IMPORT_ROWS:
                    return records
            if len(players) < 100:
                break
            await asyncio.sleep(0.35)
    finally:
        if own_session:
            await session.close()

    return records


async def fetch_lurkr_leaderboard(
    guild_id: int,
    *,
    max_pages: int = MAX_API_PAGES,
    session: Optional[Any] = None,
) -> List[ImportRecord]:
    """Fetch public Lurkr leaderboard entries without any API token."""
    import aiohttp

    own_session = session is None
    if own_session:
        session = aiohttp.ClientSession(
            headers={"User-Agent": "NiteBot-Leveling-Importer/1.0"}
        )

    records: List[ImportRecord] = []
    seen_ids = set()
    try:
        for page in range(1, max(1, min(max_pages, MAX_API_PAGES)) + 1):
            url = f"https://api.lurkr.gg/v2/levels/{int(guild_id)}?page={page}&limit=100"
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                if resp.status in (401, 403):
                    raise ImportSourceError("private_leaderboard", "Lurkr leaderboard requires authentication or is private.")
                if resp.status == 404:
                    raise ImportSourceError("not_found", "No Lurkr leaderboard found for this server.")
                if resp.status == 429:
                    if records:
                        break
                    raise ImportSourceError("rate_limited", "Lurkr rate limit reached.")
                if resp.status != 200:
                    raise ImportSourceError("http_error", f"Lurkr returned HTTP {resp.status}.")
                payload = await resp.json(content_type=None)

            rows = None
            if isinstance(payload, dict):
                rows = payload.get("levels") or payload.get("users") or payload.get("data")
            elif isinstance(payload, list):
                rows = payload
            if not rows:
                break
            for item in rows:
                rec = _extract_record_from_dict(item)
                if rec and rec.user_id not in seen_ids:
                    seen_ids.add(rec.user_id)
                    records.append(rec)
                if len(records) >= MAX_IMPORT_ROWS:
                    return records
            if len(rows) < 100:
                break
            await asyncio.sleep(0.35)
    finally:
        if own_session:
            await session.close()

    return records


async def fetch_api_leaderboard(
    source: str,
    guild_id: int,
    *,
    session: Optional[Any] = None,
) -> List[ImportRecord]:
    """Dispatch tokenless API fetch by source name."""
    src = (source or "").strip().lower()
    if src == "mee6":
        return await fetch_mee6_leaderboard(guild_id, session=session)
    if src == "lurkr":
        return await fetch_lurkr_leaderboard(guild_id, session=session)
    raise ImportSourceError("unsupported_source", f"Unsupported API source: {source}")


# ---------------------------------------------------------------------------
# 2. Data Export File Parser (JSON & CSV)
# ---------------------------------------------------------------------------

def parse_export_bytes(raw_bytes: bytes, filename: str = "") -> List[ImportRecord]:
    """Parse an uploaded JSON or CSV leaderboard export into `ImportRecord`s."""
    text = raw_bytes.decode("utf-8-sig", errors="replace").strip()
    if not text:
        raise ImportSourceError("empty_file", "Uploaded file is empty.")

    lower_name = (filename or "").lower()
    looks_json = lower_name.endswith(".json") or text.startswith("{") or text.startswith("[")
    if looks_json:
        try:
            data = json.loads(text)
            return parse_export_json(data)
        except json.JSONDecodeError as exc:
            if lower_name.endswith(".json"):
                raise ImportSourceError("invalid_json", str(exc)) from exc

    return parse_export_csv(text)


def parse_export_json(data: Any) -> List[ImportRecord]:
    """Parse Arcane, Lurkr, MEE6, or generic JSON structures."""
    records: List[ImportRecord] = []
    seen = set()

    items: Optional[List[Any]] = None
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        for container_key in ("levels", "players", "users", "leaderboard", "entries", "data", "members"):
            if isinstance(data.get(container_key), list):
                items = data[container_key]
                break
            if isinstance(data.get(container_key), dict):
                # e.g. {"levels": {"12345": {"xp": 500}}}
                nested = data[container_key]
                items = []
                for k, v in nested.items():
                    if isinstance(v, dict):
                        merged = dict(v)
                        merged.setdefault("user_id", k)
                        items.append(merged)
                    else:
                        items.append({"user_id": k, "xp": v})
                break

        if items is None:
            # Flat mapping {"12345": 9000} or {"12345": {"xp": 9000, "level": 5}}
            items = []
            for k, v in data.items():
                if _parse_user_id(k) is not None:
                    if isinstance(v, dict):
                        merged = dict(v)
                        merged.setdefault("user_id", k)
                        items.append(merged)
                    else:
                        items.append({"user_id": k, "xp": v})

    if not items:
        return []

    for entry in items:
        rec = _extract_record_from_dict(entry)
        if rec and rec.user_id not in seen:
            seen.add(rec.user_id)
            records.append(rec)
        if len(records) >= MAX_IMPORT_ROWS:
            break
    return records


def parse_export_csv(text: str) -> List[ImportRecord]:
    """Parse CSV exports with flexible column names."""
    records: List[ImportRecord] = []
    seen = set()
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        return []

    for row in reader:
        normalized_row = {
            (k or "").strip().lower().replace(" ", "_"): (v or "").strip()
            for k, v in row.items()
            if k is not None
        }
        rec = _extract_record_from_dict(normalized_row)
        if rec and rec.user_id not in seen:
            seen.add(rec.user_id)
            records.append(rec)
        if len(records) >= MAX_IMPORT_ROWS:
            break
    return records


# ---------------------------------------------------------------------------
# 3. Screenshot Import (Vision AI + Guild Member Matching)
# ---------------------------------------------------------------------------

_BOT_LAYOUT_HINTS: Dict[str, str] = {
    "arcane": (
        "Bot hint: Arcane leaderboard. Typical columns left-to-right: "
        "Rank (#1, #2...), Username, Level (the SMALLER integer, e.g. 1-100), "
        "Messages (the LARGER integer under a speech-bubble icon, often with K like 6K or 289). "
        "NEVER put the Messages column into 'level' or 'xp'!"
    ),
    "mee6": (
        "Bot hint: MEE6 leaderboard. Typical columns: Rank, Username, Messages, "
        "Experience (XP), and Level (usually in a circle badge on the right). "
        "Do not confuse Messages with Level or XP."
    ),
    "amari": (
        "Bot hint: AmariBot leaderboard. Typical columns: Rank, Username, Exp (XP), Level."
    ),
    "lurkr": (
        "Bot hint: Lurkr leaderboard. Typical columns: Rank, Username, Level, XP."
    ),
}

_SCREENSHOT_PROMPT = (
    "You are extracting Discord leveling leaderboard rows from a screenshot "
    "(e.g., Arcane, MEE6, AmariBot, ProBot, Lurkr, Tatsu).\n"
    "Return ONLY a single valid JSON object (no markdown fences, no prose) with this exact shape:\n"
    '{"has_headers": true, "layout": "Rank | Username | Level | Messages", '
    '"rows": [{"rank": 1, "username": "string", "level": 10, "xp": null}], "reason": null}\n'
    "Rules:\n"
    "- Set \"has_headers\": true ONLY if column headers (like 'Level', 'XP', 'Messages', or a speech-bubble icon) are visible in THIS image; otherwise false.\n"
    "- Describe the columns left-to-right in \"layout\" (or null if no headers).\n"
    "- Always include \"rank\" (the #1, 2., 3. position integer on the left) if visible, else null.\n"
    "- When a row has TWO numbers (e.g. '7' and '289'), the SMALLER number is almost always Level and the LARGER number is Messages sent. "
    "NEVER put message counts into \"level\" or \"xp\"!\n"
    "- ONLY fill \"xp\" if there is a column explicitly labeled XP / Experience; otherwise set \"xp\": null.\n"
    "- Convert compact suffixes (e.g. 12.5k -> 12500, 1.2M -> 1200000). Use null if a field is missing.\n"
    "- Remove leading @ and rank numbers from usernames. Skip header rows and bots.\n"
    "- If no readable leaderboard entries are visible (e.g. wrong image, too blurry, cropped, no levels/XP shown), "
    'return {"has_headers": false, "layout": null, "rows": [], "reason": "<short, clear explanation for the user>"}.'
)

_RETRY_PROMPT = (
    "Your previous response was not valid JSON. "
    "Return ONLY a single raw JSON object with no markdown or extra text: "
    '{"has_headers": false, "layout": null, "rows": [{"rank": 1, "username": "...", "level": 1, "xp": null}], "reason": null}'
)

_JSON_OBJ_RE = re.compile(r"\{.*\}", re.DOTALL)
_JSON_ARRAY_RE = re.compile(r"\[.*\]", re.DOTALL)


def extract_ai_scan_meta(
    raw_text: str,
) -> Tuple[List[Dict[str, Any]], Optional[str], bool, Optional[str], bool]:
    """Parse Vision AI output into `(rows, reason, has_headers, layout, is_valid_json)`.

    Accepts either `{"has_headers": ..., "layout": ..., "rows": [...], "reason": ...}`
    or a bare JSON array `[...]`.
    """
    text = (raw_text or "").strip()
    if not text:
        return [], None, False, None, False

    parsed: Any = None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        pass

    if parsed is None:
        m_obj = _JSON_OBJ_RE.search(text)
        if m_obj:
            try:
                parsed = json.loads(m_obj.group(0))
            except json.JSONDecodeError:
                parsed = None
    if parsed is None:
        m_arr = _JSON_ARRAY_RE.search(text)
        if m_arr:
            try:
                parsed = json.loads(m_arr.group(0))
            except json.JSONDecodeError:
                parsed = None

    if parsed is None:
        return [], None, False, None, False

    reason: Optional[str] = None
    has_headers = False
    layout: Optional[str] = None
    raw_rows: Any = None
    if isinstance(parsed, dict):
        if "rows" in parsed and isinstance(parsed["rows"], list):
            raw_rows = parsed["rows"]
        elif "entries" in parsed and isinstance(parsed["entries"], list):
            raw_rows = parsed["entries"]
        else:
            return [], None, False, None, False
        raw_reason = parsed.get("reason")
        if isinstance(raw_reason, str) and raw_reason.strip():
            reason = raw_reason.strip()[:300]
        has_headers = bool(parsed.get("has_headers", False))
        raw_layout = parsed.get("layout")
        if isinstance(raw_layout, str) and raw_layout.strip():
            layout = raw_layout.strip()[:200]
    elif isinstance(parsed, list):
        raw_rows = parsed
    else:
        return [], None, False, None, False

    cleaned: List[Dict[str, Any]] = []
    for item in raw_rows:
        if not isinstance(item, dict):
            continue
        uname = str(item.get("username") or item.get("name") or "").strip().lstrip("@")
        if not uname:
            continue
        xp = _parse_int(item.get("xp"))
        lvl = _parse_int(item.get("level"))
        rank = _parse_int(item.get("rank"))
        if xp is None and lvl is None:
            continue
        cleaned.append({"rank": rank, "username": uname, "level": lvl, "xp": xp})
    return cleaned, reason, has_headers, layout, True


def extract_ai_payload_from_text(raw_text: str) -> Tuple[List[Dict[str, Any]], Optional[str], bool]:
    """Parse Vision AI output into `(rows, reason, is_valid_json)`."""
    rows, reason, _, _, is_valid = extract_ai_scan_meta(raw_text)
    return rows, reason, is_valid


def extract_json_rows_from_ai_text(raw_text: str) -> List[Dict[str, Any]]:
    """Extract a JSON array of `{username, level, xp}` rows from Vision AI output."""
    rows, _, _ = extract_ai_payload_from_text(raw_text)
    return rows


_RANK_PREFIX_RE = re.compile(r"^(?:#?\d{1,4}[\s.):\-]+)")
_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_REPEAT_CHAR_RE = re.compile(r"(.)\1+")


def _collapse_repeats(s: str) -> str:
    return _REPEAT_CHAR_RE.sub(r"\1", s)


def _clean_ocr_username(raw: str) -> Tuple[str, str, str, bool]:
    """Return `(cleaned_lower, alnum_only, collapsed_alnum, is_truncated)` for an OCR-extracted username."""
    s = (raw or "").strip().lstrip("@").strip()
    s = _RANK_PREFIX_RE.sub("", s).strip()
    # Strip legacy #0000 discriminator if present
    if "#" in s and s.rsplit("#", 1)[1].isdigit():
        s = s.rsplit("#", 1)[0].strip()
    is_truncated = s.endswith("...") or s.endswith("…")
    if is_truncated:
        s = s.rstrip(".…").strip()
    low = s.lower()
    alnum = _ALNUM_RE.sub("", low)
    collapsed = _collapse_repeats(alnum)
    return low, alnum, collapsed, is_truncated


def match_screenshot_rows_to_members(
    rows: List[Dict[str, Any]],
    members: Iterable[Any],
    *,
    reason: Optional[str] = None,
) -> ScreenshotMatchResult:
    """Match extracted `{username, level, xp}` rows against Discord guild members.

    Uses a 2-pass strategy:
    - Pass 1 (high confidence): exact, alphanumeric-only, collapsed-repeats (e.g. maaaadz_ <-> madz),
      truncated prefix, and token/substring containment (e.g. astonisx <-> Jolly AstonisX, ims_dev <-> ims).
    - Pass 2 (close-enough fallback): best fuzzy match (>= 0.58) among remaining unmatched members.
    """
    member_list = [m for m in members if not getattr(m, "bot", False)]
    exact_map: Dict[str, Any] = {}
    alnum_map: Dict[str, Any] = {}
    collapsed_map: Dict[str, Any] = {}
    # (low, alnum, collapsed, member)
    search_pool: List[Tuple[str, str, str, Any]] = []

    for m in member_list:
        seen_names = set()
        for attr in ("name", "global_name", "display_name", "nick"):
            val = getattr(m, attr, None)
            if isinstance(val, str) and val.strip():
                low = val.strip().lower()
                if low in seen_names:
                    continue
                seen_names.add(low)
                alnum = _ALNUM_RE.sub("", low)
                collapsed = _collapse_repeats(alnum)
                exact_map.setdefault(low, m)
                if len(alnum) >= 2:
                    alnum_map.setdefault(alnum, m)
                if len(collapsed) >= 3:
                    collapsed_map.setdefault(collapsed, m)
                search_pool.append((low, alnum, collapsed, m))

    result = ScreenshotMatchResult(reason=reason)
    seen_ids = set()
    deferred: List[Tuple[Dict[str, Any], str, str, str]] = []

    # Pass 1: High-confidence matches
    for row in rows:
        raw_name = str(row.get("username") or "").strip()
        key, key_alnum, key_col, is_truncated = _clean_ocr_username(raw_name)

        matched_member = exact_map.get(key)
        if matched_member is None and len(key_alnum) >= 2:
            matched_member = alnum_map.get(key_alnum)
        if matched_member is None and len(key_col) >= 3:
            matched_member = collapsed_map.get(key_col)

        # Prefix match (truncated names or username/display-name prefix)
        if matched_member is None and len(key_alnum) >= 3:
            for cand_low, cand_alnum, cand_col, cand_member in search_pool:
                if int(cand_member.id) in seen_ids:
                    continue
                if is_truncated and (cand_low.startswith(key) or cand_alnum.startswith(key_alnum)):
                    matched_member = cand_member
                    break

        # Substring / token containment (e.g. "astonisx" in "jolly astonisx", or "ims" in "ims_dev")
        if matched_member is None and len(key_alnum) >= 3:
            best_contain = None
            best_contain_ratio = 0.0
            for cand_low, cand_alnum, cand_col, cand_member in search_pool:
                if int(cand_member.id) in seen_ids or len(cand_alnum) < 3:
                    continue
                if (
                    key_alnum in cand_alnum
                    or cand_alnum in key_alnum
                    or (len(key_col) >= 3 and len(cand_col) >= 3 and (key_col in cand_col or cand_col in key_col))
                ):
                    shorter = min(len(key_alnum), len(cand_alnum))
                    longer = max(len(key_alnum), len(cand_alnum))
                    ratio = shorter / max(1, longer)
                    if ratio > best_contain_ratio:
                        best_contain_ratio = ratio
                        best_contain = cand_member
            if best_contain is not None and best_contain_ratio >= 0.35:
                matched_member = best_contain

        if matched_member is not None and int(matched_member.id) not in seen_ids:
            seen_ids.add(int(matched_member.id))
            result.matched.append(
                ImportRecord(
                    user_id=int(matched_member.id),
                    xp=row.get("xp"),
                    level=row.get("level"),
                    username=getattr(matched_member, "display_name", raw_name),
                )
            )
        else:
            deferred.append((row, key, key_alnum, key_col))

    # Pass 2: Close-enough fuzzy matching against remaining unmatched members
    for row, key, key_alnum, key_col in deferred:
        raw_name = str(row.get("username") or "").strip()
        best_score = 0.0
        best_member = None
        if key or key_alnum:
            for cand_low, cand_alnum, cand_col, cand_member in search_pool:
                if int(cand_member.id) in seen_ids:
                    continue
                s1 = difflib.SequenceMatcher(None, key, cand_low).ratio() if key else 0.0
                s2 = (
                    difflib.SequenceMatcher(None, key_alnum, cand_alnum).ratio()
                    if (key_alnum and cand_alnum)
                    else 0.0
                )
                s3 = (
                    difflib.SequenceMatcher(None, key_col, cand_col).ratio()
                    if (len(key_col) >= 3 and len(cand_col) >= 3)
                    else 0.0
                )
                score = max(s1, s2, s3)
                if score > best_score:
                    best_score = score
                    best_member = cand_member

        if best_member is not None and best_score >= 0.58:
            seen_ids.add(int(best_member.id))
            result.matched.append(
                ImportRecord(
                    user_id=int(best_member.id),
                    xp=row.get("xp"),
                    level=row.get("level"),
                    username=getattr(best_member, "display_name", raw_name),
                )
            )
        else:
            result.unmatched.append(row)

    return result


@dataclass
class ScreenshotScanRaw:
    """Raw Vision AI extraction from a single screenshot before member matching."""

    url: str
    mime: str = "image/png"
    rows: List[Dict[str, Any]] = field(default_factory=list)
    reason: Optional[str] = None
    has_headers: bool = False
    layout: Optional[str] = None
    error: Optional[Exception] = None


def _build_screenshot_prompt(
    *,
    bot_hint: Optional[str] = None,
    context_note: Optional[str] = None,
) -> str:
    parts = [_SCREENSHOT_PROMPT]
    hint_text = _BOT_LAYOUT_HINTS.get((bot_hint or "").strip().lower())
    if hint_text:
        parts.append(hint_text)
    if context_note:
        parts.append(context_note)
    return "\n\n".join(parts)


async def scan_screenshot_raw(
    image_url: str,
    *,
    image_mime: str = "image/png",
    bot_hint: Optional[str] = None,
    context_note: Optional[str] = None,
    model: str = "nite",
    max_retries: int = 1,
    ai_chat_factory: Optional[Any] = None,
) -> ScreenshotScanRaw:
    """Extract raw leaderboard rows + column layout metadata from one screenshot."""
    if ai_chat_factory is None:
        try:
            from core.ai_system import chat as ai_chat_factory
        except ImportError as exc:
            raise ImportSourceError(
                "vision_unavailable",
                "Vision AI module is not available in this environment.",
            ) from exc

    session = ai_chat_factory(
        model=model,
        system_prompt="You are a precise leaderboard data extractor. Output valid JSON only.",
        include_base_prompt=False,
    )
    prompt = _build_screenshot_prompt(bot_hint=bot_hint, context_note=context_note)

    last_raw = ""
    for attempt in range(max(0, int(max_retries)) + 1):
        if attempt == 0:
            resp = await session.send(
                prompt=prompt,
                stream=False,
                model=model,
                image=image_url,
                image_mime=image_mime,
                include_base_prompt=False,
            )
        else:
            resp = await session.send(
                prompt=_RETRY_PROMPT,
                stream=False,
                model=model,
                include_base_prompt=False,
            )
        last_raw = getattr(resp, "text", None) or str(resp or "")
        rows, reason, has_headers, layout, is_valid = extract_ai_scan_meta(last_raw)
        if is_valid:
            return ScreenshotScanRaw(
                url=image_url,
                mime=image_mime,
                rows=rows,
                reason=reason,
                has_headers=has_headers,
                layout=layout,
            )

    raise RuntimeError(f"Malformed AI response while scanning screenshot: {last_raw[:160]!r}")


def find_anchor_context(scans: List[ScreenshotScanRaw]) -> Tuple[Optional[str], Optional[int], Optional[int]]:
    """Find the ground-truth `(layout, max_level_ceiling, anchor_min_rank)` across a batch of screenshots.

    Prefers screenshots where column headers are visible (`has_headers=True`) or that contain
    Rank #1 (lowest rank numbers). Works regardless of image upload order.
    """
    valid = [s for s in scans if s.error is None and s.rows]
    if not valid:
        return None, None, None

    def _min_rank(s: ScreenshotScanRaw) -> int:
        ranks = [r["rank"] for r in s.rows if isinstance(r.get("rank"), int) and r["rank"] >= 1]
        return min(ranks) if ranks else 999_999

    def _max_level(s: ScreenshotScanRaw) -> Optional[int]:
        lvls = [r["level"] for r in s.rows if isinstance(r.get("level"), int)]
        return max(lvls) if lvls else None

    # Layout comes from any screenshot with visible headers (prefer lowest rank)
    header_scans = sorted([s for s in valid if s.has_headers], key=_min_rank)
    anchor_layout = next((s.layout for s in header_scans if s.layout), None)
    if anchor_layout is None:
        anchor_layout = next((s.layout for s in valid if s.layout), None)

    # Ground-truth ceiling comes from the screenshot with Rank #1 (or lowest rank + headers)
    ranked_top = sorted(valid, key=lambda s: (0 if s.has_headers else 1, _min_rank(s)))
    anchor_scan = ranked_top[0]
    anchor_min_rank = _min_rank(anchor_scan)
    anchor_max_lvl = _max_level(anchor_scan)

    # Only trust anchor_max_lvl as a strict ceiling if the anchor either has headers OR starts at rank <= 5
    if not anchor_scan.has_headers and anchor_min_rank > 5:
        anchor_max_lvl = None

    return anchor_layout, anchor_max_lvl, (anchor_min_rank if anchor_min_rank < 999_999 else None)


def find_suspect_scan_indices(
    scans: List[ScreenshotScanRaw],
    anchor_max_lvl: Optional[int],
    anchor_min_rank: Optional[int],
) -> List[int]:
    """Identify screenshot indices whose extracted levels contradict the anchor/header screenshot."""
    if anchor_max_lvl is None:
        return []
    suspect: List[int] = []
    for idx, s in enumerate(scans):
        if s.error is not None or not s.rows or s.has_headers:
            continue
        lvls = [r["level"] for r in s.rows if isinstance(r.get("level"), int)]
        if not lvls:
            continue
        ranks = [r["rank"] for r in s.rows if isinstance(r.get("rank"), int) and r["rank"] >= 1]
        s_min_rank = min(ranks) if ranks else None

        # If this scrolled screenshot has any level strictly higher than the Rank #1 / header ceiling,
        # the AI almost certainly read Messages instead of Level!
        if max(lvls) > anchor_max_lvl:
            if s_min_rank is None or anchor_min_rank is None or s_min_rank > anchor_min_rank:
                suspect.append(idx)
    return suspect


async def parse_leaderboard_screenshot(
    image_url: str,
    members: Iterable[Any],
    *,
    image_mime: str = "image/png",
    bot_hint: Optional[str] = None,
    model: str = "nite",
    max_retries: int = 1,
    ai_chat_factory: Optional[Any] = None,
) -> ScreenshotMatchResult:
    """Extract leaderboard rows from a single screenshot using NiteBot's local 'nite' model."""
    scan = await scan_screenshot_raw(
        image_url,
        image_mime=image_mime,
        bot_hint=bot_hint,
        model=model,
        max_retries=max_retries,
        ai_chat_factory=ai_chat_factory,
    )
    return match_screenshot_rows_to_members(scan.rows, members, reason=scan.reason)


async def parse_leaderboard_screenshots_batch(
    image_items: List[Tuple[str, str]],
    members: Iterable[Any],
    *,
    bot_hint: Optional[str] = None,
    model: str = "nite",
    per_image_timeout: float = 45.0,
    progress_callback: Optional[Any] = None,
    ai_chat_factory: Optional[Any] = None,
    anchor_state: Optional[Dict[str, Any]] = None,
) -> Tuple[ScreenshotMatchResult, int, int, List[str], Optional[Exception]]:
    """Scan a batch of leaderboard screenshots with cross-image context linking.

    1. Pass 1 scans all screenshots concurrently (3 at a time) with bot layout hints
       (and any prior batch anchor context if provided via `anchor_state`).
    2. Extracts ground-truth column layout and Rank #1 level ceiling from whichever image
       contains the headers / top ranks (works regardless of upload order).
    3. Pass 2 automatically re-scans any scrolled screenshot whose levels exceed the
       Rank #1 ceiling (e.g. when Messages were mistaken for Level) using the linked
       column layout and ceiling from the header screenshot.

    Returns `(match_result, processed_count, failed_count, ai_reasons, last_error)`.
    """
    total = len(image_items)
    if total == 0:
        return ScreenshotMatchResult(), 0, 0, [], None

    prior_layout = anchor_state.get("layout") if isinstance(anchor_state, dict) else None
    prior_max_lvl = anchor_state.get("max_level") if isinstance(anchor_state, dict) else None
    prior_min_rank = anchor_state.get("min_rank") if isinstance(anchor_state, dict) else None

    initial_ctx: Optional[str] = None
    if prior_max_lvl is not None:
        layout_part = f"Detected columns from an earlier header screenshot: {prior_layout}. " if prior_layout else ""
        initial_ctx = (
            f"CONTEXT FROM EARLIER SCREENSHOTS IN THIS SAME IMPORT: {layout_part}"
            f"Rank #{prior_min_rank or 1} is Level {prior_max_lvl}. "
            f"Do NOT confuse Messages count with Level."
        )

    sem = asyncio.Semaphore(3)
    scans: List[Optional[ScreenshotScanRaw]] = [None] * total
    completed = 0

    async def _scan_one(idx: int, url: str, mime: str) -> None:
        nonlocal completed
        async with sem:
            try:
                scans[idx] = await asyncio.wait_for(
                    scan_screenshot_raw(
                        url,
                        image_mime=mime,
                        bot_hint=bot_hint,
                        context_note=initial_ctx,
                        model=model,
                        ai_chat_factory=ai_chat_factory,
                    ),
                    timeout=per_image_timeout,
                )
            except Exception as exc:
                scans[idx] = ScreenshotScanRaw(url=url, mime=mime, error=exc)
            finally:
                completed += 1
                if progress_callback is not None and completed < total:
                    await progress_callback(completed, total, "scanning")

    await asyncio.gather(*(_scan_one(i, u, m) for i, (u, m) in enumerate(image_items)))
    resolved_scans: List[ScreenshotScanRaw] = [
        s if s is not None else ScreenshotScanRaw(url=image_items[i][0], mime=image_items[i][1])
        for i, s in enumerate(scans)
    ]

    # Cross-image context linking: detect header/top-rank anchor & merge with any prior batch anchor
    batch_layout, batch_max_lvl, batch_min_rank = find_anchor_context(resolved_scans)
    anchor_layout = batch_layout or prior_layout
    if batch_max_lvl is not None and (
        prior_max_lvl is None
        or (batch_min_rank is not None and (prior_min_rank is None or batch_min_rank < prior_min_rank))
    ):
        anchor_max_lvl = batch_max_lvl
        anchor_min_rank = batch_min_rank
    else:
        anchor_max_lvl = prior_max_lvl if prior_max_lvl is not None else batch_max_lvl
        anchor_min_rank = prior_min_rank if prior_min_rank is not None else batch_min_rank

    if isinstance(anchor_state, dict):
        if anchor_layout:
            anchor_state["layout"] = anchor_layout
        if anchor_max_lvl is not None:
            anchor_state["max_level"] = anchor_max_lvl
        if anchor_min_rank is not None:
            anchor_state["min_rank"] = anchor_min_rank

    suspect_indices = find_suspect_scan_indices(resolved_scans, anchor_max_lvl, anchor_min_rank)

    if suspect_indices and anchor_max_lvl is not None:
        if progress_callback is not None:
            await progress_callback(total, total, "verifying")

        async def _rescan_one(idx: int) -> None:
            old = resolved_scans[idx]
            bad_lvls = [r["level"] for r in old.rows if isinstance(r.get("level"), int)]
            sample_bad = max(bad_lvls) if bad_lvls else "?"
            layout_part = f"Detected columns from the header screenshot: {anchor_layout}. " if anchor_layout else ""
            ctx_note = (
                f"IMPORTANT CROSS-IMAGE CORRECTION: {layout_part}"
                f"In the top leaderboard screenshot, Rank #{anchor_min_rank or 1} is Level {anchor_max_lvl}. "
                f"This scrolled screenshot shows lower ranks, so EVERY level in this image MUST be <= {anchor_max_lvl}. "
                f"A previous read mistakenly extracted level {sample_bad}, which is actually the Messages count! "
                f"Re-read this image carefully: pick the SMALLER number (Level, <= {anchor_max_lvl}), NOT the Messages count, "
                f"and set \"xp\": null unless an explicit XP column is shown."
            )
            async with sem:
                try:
                    rescanned = await asyncio.wait_for(
                        scan_screenshot_raw(
                            old.url,
                            image_mime=old.mime,
                            bot_hint=bot_hint,
                            context_note=ctx_note,
                            model=model,
                            ai_chat_factory=ai_chat_factory,
                        ),
                        timeout=per_image_timeout,
                    )
                    resolved_scans[idx] = rescanned
                except Exception:
                    pass

        await asyncio.gather(*(_rescan_one(i) for i in suspect_indices))

    # Merge rows across all screenshots (guarding against any remaining impossible levels > anchor_max_lvl)
    merged_rows: List[Dict[str, Any]] = []
    ai_reasons: List[str] = []
    processed = 0
    failed = 0
    last_error: Optional[Exception] = None

    for s in resolved_scans:
        if s.error is not None:
            failed += 1
            last_error = s.error
            continue
        processed += 1
        if s.reason and s.reason not in ai_reasons:
            ai_reasons.append(s.reason)
        for row in s.rows:
            lvl = row.get("level")
            rank = row.get("rank")
            # Final safety guard: never allow a lower-ranked row to exceed the Rank #1 ceiling
            if (
                anchor_max_lvl is not None
                and isinstance(lvl, int)
                and lvl > anchor_max_lvl
                and not s.has_headers
                and (rank is None or anchor_min_rank is None or rank > anchor_min_rank)
            ):
                continue
            merged_rows.append(row)

    match_res = match_screenshot_rows_to_members(merged_rows, members)
    return match_res, processed, failed, ai_reasons, last_error


# ---------------------------------------------------------------------------
# 4. Apply Imported Records to LevelingStore
# ---------------------------------------------------------------------------

async def apply_import_records(
    store: Any,
    guild_id: int,
    records: List[ImportRecord],
    *,
    strategy: str = "merge_max",
    value_mode: str = "xp",
    curve_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, int]:
    """Write `records` into `store` using the requested strategy and value mode.

    Returns a summary dict: `{"imported": int, "skipped": int, "total": int}`.
    """
    strat = strategy if strategy in IMPORT_STRATEGIES else "merge_max"
    vmode = value_mode if value_mode in IMPORT_VALUE_MODES else "xp"
    imported = 0
    skipped = 0

    for rec in records:
        target_xp: Optional[int] = None
        if vmode == "level":
            if rec.level is not None:
                target_xp = total_xp_for_level(rec.level, curve_config)
            elif rec.xp is not None:
                target_xp = rec.xp
        else:
            if rec.xp is not None:
                target_xp = rec.xp
            elif rec.level is not None:
                target_xp = total_xp_for_level(rec.level, curve_config)

        if target_xp is None or target_xp < 0:
            skipped += 1
            continue

        target_xp = min(100_000_000, int(target_xp))
        if strat == "overwrite":
            await store.set_xp(guild_id, rec.user_id, target_xp)
            imported += 1
        elif strat == "merge_max":
            cur = await store.get_user_stats(guild_id, rec.user_id)
            if target_xp > int(cur.get("xp", 0)):
                await store.set_xp(guild_id, rec.user_id, target_xp)
                imported += 1
            else:
                skipped += 1
        elif strat == "add":
            if target_xp > 0:
                await store.add_xp(
                    guild_id,
                    rec.user_id,
                    target_xp,
                    increment_messages=False,
                    track_periods=False,
                )
                imported += 1
            else:
                skipped += 1

    return {"imported": imported, "skipped": skipped, "total": len(records)}
