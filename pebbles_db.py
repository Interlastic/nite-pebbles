# nite-pebbles/pebbles_db.py
# High-concurrency relational database engine for NiteBot Pebbles economy.
# Supports production PostgreSQL (via asyncpg) and offline test harness (via MockAsyncPGPool backed by sqlite3).

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import random
import re
import sqlite3
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple, Union

from pebbles_constants import (
    STARTING_WALLET,
    STARTING_BANK_CAPACITY,
    STARTING_BANK_BALANCE,
    DEFAULT_TRANSFER_TAX_RATE,
    COOLDOWN_DAILY,
    COOLDOWN_WORK,
    COOLDOWN_ROB,
    ROB_IMMUNITY_DURATION,
    MIN_ROB_WALLET_THRESHOLD,
    PADLOCK_BREAK_CHANCE,
    NEST_GUARD_DEFEND_CHANCE,
    CAREERS,
    ITEMS_CATALOG,
    DAILY_GRACE_WINDOW,
    calculate_daily_payout,
    calculate_rob_success_rate,
    calculate_rob_loot,
    calculate_rob_fine,
)

logger = logging.getLogger("pebbles_db")


# ==============================================================================
# 1. Custom Exceptions
# ==============================================================================

class PebblesDatabaseError(Exception):
    """Base exception for economy database operations."""
    pass


class InsufficientFundsError(PebblesDatabaseError):
    """Raised when an operation fails due to insufficient wallet or bank balance."""
    pass


class BankCapacityExceededError(PebblesDatabaseError):
    """Raised when a deposit would exceed the user's maximum nest bank capacity."""
    pass


class AccountNotFoundError(PebblesDatabaseError):
    """Raised when a user account cannot be found."""
    pass


class CooldownActiveError(PebblesDatabaseError):
    """Raised when a command is executed before its cooldown timer expires."""
    def __init__(self, message: str, remaining_seconds: int = 0):
        super().__init__(message)
        self.remaining_seconds = remaining_seconds


class SelfTransferError(PebblesDatabaseError):
    """Raised when a user attempts to transfer pebbles to themselves."""
    pass


class AlreadyMarriedError(PebblesDatabaseError):
    """Raised when a user or target is already married."""
    pass


class NotMarriedError(PebblesDatabaseError):
    """Raised when attempting a divorce without being married."""
    pass


class TargetIneligibleError(PebblesDatabaseError):
    """Raised when a target user is ineligible (e.g. passive mode, shielded)."""
    pass


# ==============================================================================
# 2. Dataclasses / Domain Models
# ==============================================================================

def _parse_datetime(val: Any) -> Optional[datetime.datetime]:
    """Safely converts string or datetime from PostgreSQL or SQLite into UTC-aware datetime."""
    if val is None:
        return None
    if isinstance(val, datetime.datetime):
        if val.tzinfo is None:
            return val.replace(tzinfo=datetime.timezone.utc)
        return val
    if isinstance(val, (int, float)):
        return datetime.datetime.fromtimestamp(val, tz=datetime.timezone.utc)
    if isinstance(val, str):
        try:
            dt = datetime.datetime.fromisoformat(val)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return dt
        except Exception:
            try:
                # Try standard SQLite format 'YYYY-MM-DD HH:MM:SS'
                return datetime.datetime.strptime(val, "%Y-%m-%d %H:%M:%S").replace(tzinfo=datetime.timezone.utc)
            except Exception:
                try:
                    return datetime.datetime.strptime(val, "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=datetime.timezone.utc)
                except Exception:
                    return None
    return None


@dataclass
class PebbleAccount:
    user_id: int
    wallet_balance: int = STARTING_WALLET
    bank_balance: int = STARTING_BANK_BALANCE
    bank_capacity: int = STARTING_BANK_CAPACITY
    daily_streak: int = 0
    last_daily_utc: Optional[datetime.datetime] = None
    last_work_utc: Optional[datetime.datetime] = None
    last_beg_utc: Optional[datetime.datetime] = None
    last_search_utc: Optional[datetime.datetime] = None
    last_crime_utc: Optional[datetime.datetime] = None
    last_rob_utc: Optional[datetime.datetime] = None
    last_robbed_utc: Optional[datetime.datetime] = None
    last_gamble_utc: Optional[datetime.datetime] = None
    passive_mode: bool = False
    passive_mode_until: Optional[datetime.datetime] = None
    spouse_id: Optional[int] = None
    love_meter: int = 0
    marriage_time: Optional[datetime.datetime] = None
    shared_bank_balance: int = 0
    job_id: str = "pebble_sorter"
    job_shifts: int = 0
    total_earned: int = 0
    total_spent: int = 0
    created_at: Optional[datetime.datetime] = None
    updated_at: Optional[datetime.datetime] = None

    @property
    def net_worth(self) -> int:
        return self.wallet_balance + self.bank_balance + self.shared_bank_balance

    @property
    def is_married(self) -> bool:
        return self.spouse_id is not None

    @classmethod
    def from_row(cls, row: Union[Dict[str, Any], Any]) -> PebbleAccount:
        if row is None:
            raise AccountNotFoundError("Account record is None.")
        d = dict(row)
        return cls(
            user_id=int(d["user_id"]),
            wallet_balance=int(d.get("wallet_balance", STARTING_WALLET)),
            bank_balance=int(d.get("bank_balance", 0)),
            bank_capacity=int(d.get("bank_capacity", STARTING_BANK_CAPACITY)),
            daily_streak=int(d.get("daily_streak", 0)),
            last_daily_utc=_parse_datetime(d.get("last_daily_utc")),
            last_work_utc=_parse_datetime(d.get("last_work_utc")),
            last_beg_utc=_parse_datetime(d.get("last_beg_utc")),
            last_search_utc=_parse_datetime(d.get("last_search_utc")),
            last_crime_utc=_parse_datetime(d.get("last_crime_utc")),
            last_rob_utc=_parse_datetime(d.get("last_rob_utc")),
            last_robbed_utc=_parse_datetime(d.get("last_robbed_utc")),
            last_gamble_utc=_parse_datetime(d.get("last_gamble_utc")),
            passive_mode=bool(d.get("passive_mode", False)),
            passive_mode_until=_parse_datetime(d.get("passive_mode_until")),
            spouse_id=int(d["spouse_id"]) if d.get("spouse_id") is not None else None,
            love_meter=int(d.get("love_meter", 0)),
            marriage_time=_parse_datetime(d.get("marriage_time")),
            shared_bank_balance=int(d.get("shared_bank_balance", 0)),
            job_id=str(d.get("job_id", "pebble_sorter")),
            job_shifts=int(d.get("job_shifts", 0)),
            total_earned=int(d.get("total_earned", 0)),
            total_spent=int(d.get("total_spent", 0)),
            created_at=_parse_datetime(d.get("created_at")),
            updated_at=_parse_datetime(d.get("updated_at")),
        )


@dataclass
class GuildPebbleConfig:
    guild_id: int
    pebbles_enabled: bool = True
    rob_enabled: bool = True
    gamble_enabled: bool = True
    work_cooldown_seconds: int = 3600
    crime_cooldown_seconds: int = 7200
    daily_cooldown_seconds: int = 86400
    rob_cooldown_seconds: int = 7200
    max_rob_percent: int = 50
    transfer_tax_rate: float = DEFAULT_TRANSFER_TAX_RATE
    currency_name: str = "Pebbles"
    currency_symbol: str = "<:niteleft:1450433564444327946>"
    updated_at: Optional[datetime.datetime] = None

    @classmethod
    def from_row(cls, row: Union[Dict[str, Any], Any]) -> GuildPebbleConfig:
        d = dict(row)
        return cls(
            guild_id=int(d["guild_id"]),
            pebbles_enabled=bool(d.get("pebbles_enabled", True)),
            rob_enabled=bool(d.get("rob_enabled", True)),
            gamble_enabled=bool(d.get("gamble_enabled", True)),
            work_cooldown_seconds=int(d.get("work_cooldown_seconds", 3600)),
            crime_cooldown_seconds=int(d.get("crime_cooldown_seconds", 7200)),
            daily_cooldown_seconds=int(d.get("daily_cooldown_seconds", 86400)),
            rob_cooldown_seconds=int(d.get("rob_cooldown_seconds", 7200)),
            max_rob_percent=int(d.get("max_rob_percent", 50)),
            transfer_tax_rate=float(d.get("transfer_tax_rate", DEFAULT_TRANSFER_TAX_RATE)),
            currency_name=str(d.get("currency_name", "Pebbles")),
            currency_symbol=str(d.get("currency_symbol", "<:niteleft:1450433564444327946>")),
            updated_at=_parse_datetime(d.get("updated_at")),
        )


@dataclass
class InventoryItem:
    user_id: int
    item_id: str
    quantity: int = 1
    durability: Optional[int] = None
    acquired_at: Optional[datetime.datetime] = None
    updated_at: Optional[datetime.datetime] = None
    name: str = ""
    description: str = ""
    item_type: str = "collectible"

    @classmethod
    def from_row(cls, row: Union[Dict[str, Any], Any]) -> InventoryItem:
        d = dict(row)
        item_id = str(d["item_id"])
        catalog_def = ITEMS_CATALOG.get(item_id)
        name = d.get("name") or (catalog_def.name if catalog_def else item_id)
        description = d.get("description") or (catalog_def.description if catalog_def else "")
        item_type = d.get("item_type") or (catalog_def.item_type if catalog_def else "collectible")
        return cls(
            user_id=int(d["user_id"]),
            item_id=item_id,
            quantity=int(d["quantity"]),
            durability=int(d["durability"]) if d.get("durability") is not None else None,
            acquired_at=_parse_datetime(d.get("acquired_at")),
            updated_at=_parse_datetime(d.get("updated_at")),
            name=name,
            description=description,
            item_type=item_type,
        )


@dataclass
class RobResult:
    success: bool
    amount_stolen: int
    fine: int
    padlock_broken: bool = False
    guard_triggered: bool = False
    message_key: str = ""


# ==============================================================================
# 3. Relational Schema DDL
# ==============================================================================

PEBBLES_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS pebbles_guild_settings (
    guild_id                    BIGINT PRIMARY KEY,
    pebbles_enabled             BOOLEAN NOT NULL DEFAULT TRUE,
    rob_enabled                 BOOLEAN NOT NULL DEFAULT TRUE,
    gamble_enabled              BOOLEAN NOT NULL DEFAULT TRUE,
    work_cooldown_seconds       INTEGER NOT NULL DEFAULT 3600 CHECK (work_cooldown_seconds >= 10),
    crime_cooldown_seconds      INTEGER NOT NULL DEFAULT 7200 CHECK (crime_cooldown_seconds >= 10),
    daily_cooldown_seconds      INTEGER NOT NULL DEFAULT 86400 CHECK (daily_cooldown_seconds >= 60),
    rob_cooldown_seconds        INTEGER NOT NULL DEFAULT 7200 CHECK (rob_cooldown_seconds >= 10),
    max_rob_percent             INTEGER NOT NULL DEFAULT 50 CHECK (max_rob_percent >= 1 AND max_rob_percent <= 100),
    transfer_tax_rate           REAL NOT NULL DEFAULT 0.02 CHECK (transfer_tax_rate >= 0.0 AND transfer_tax_rate <= 1.0),
    currency_name               TEXT NOT NULL DEFAULT 'Pebbles',
    currency_symbol             TEXT NOT NULL DEFAULT '<:niteleft:1450433564444327946>',
    updated_at                  TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS pebbles_accounts (
    user_id                     BIGINT PRIMARY KEY,
    wallet_balance              BIGINT NOT NULL DEFAULT 500 CHECK (wallet_balance >= 0),
    bank_balance                BIGINT NOT NULL DEFAULT 0 CHECK (bank_balance >= 0),
    bank_capacity               BIGINT NOT NULL DEFAULT 2500 CHECK (bank_capacity >= 0),
    daily_streak                INTEGER NOT NULL DEFAULT 0 CHECK (daily_streak >= 0),
    last_daily_utc              TIMESTAMPTZ,
    last_work_utc               TIMESTAMPTZ,
    last_beg_utc                TIMESTAMPTZ,
    last_search_utc             TIMESTAMPTZ,
    last_crime_utc              TIMESTAMPTZ,
    last_rob_utc                TIMESTAMPTZ,
    last_robbed_utc             TIMESTAMPTZ,
    last_gamble_utc             TIMESTAMPTZ,
    passive_mode                BOOLEAN NOT NULL DEFAULT FALSE,
    passive_mode_until          TIMESTAMPTZ,
    spouse_id                   BIGINT,
    love_meter                  INTEGER NOT NULL DEFAULT 0 CHECK (love_meter >= 0),
    marriage_time               TIMESTAMPTZ,
    shared_bank_balance         BIGINT NOT NULL DEFAULT 0 CHECK (shared_bank_balance >= 0),
    job_id                      TEXT NOT NULL DEFAULT 'pebble_sorter',
    job_shifts                  INTEGER NOT NULL DEFAULT 0 CHECK (job_shifts >= 0),
    total_earned                BIGINT NOT NULL DEFAULT 0 CHECK (total_earned >= 0),
    total_spent                 BIGINT NOT NULL DEFAULT 0 CHECK (total_spent >= 0),
    created_at                  TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at                  TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_pebbles_accounts_wallet ON pebbles_accounts (wallet_balance DESC);

CREATE TABLE IF NOT EXISTS pebbles_shop_items (
    item_id                     TEXT PRIMARY KEY,
    name                        TEXT NOT NULL,
    description                 TEXT NOT NULL DEFAULT '',
    buy_price                   BIGINT CHECK (buy_price >= 0),
    sell_price                  BIGINT CHECK (sell_price >= 0),
    item_type                   TEXT NOT NULL DEFAULT 'collectible',
    max_capacity                INTEGER NOT NULL DEFAULT 9999 CHECK (max_capacity > 0),
    effect_data                 TEXT NOT NULL DEFAULT '{}',
    is_active                   BOOLEAN NOT NULL DEFAULT TRUE,
    created_at                  TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS pebbles_inventory (
    user_id                     BIGINT NOT NULL,
    item_id                     TEXT NOT NULL,
    quantity                    BIGINT NOT NULL DEFAULT 1 CHECK (quantity >= 0),
    durability                  INTEGER,
    acquired_at                 TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at                  TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, item_id)
);

CREATE INDEX IF NOT EXISTS idx_pebbles_inventory_user ON pebbles_inventory (user_id);

CREATE TABLE IF NOT EXISTS pebbles_discoveries (
    user_id BIGINT NOT NULL,
    discovery_id TEXT NOT NULL,
    discovered_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, discovery_id)
);

CREATE TABLE IF NOT EXISTS pebbles_adventures (
    user_id BIGINT PRIMARY KEY,
    state TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS pebbles_active_buffs (
    user_id                     BIGINT NOT NULL,
    buff_type                   TEXT NOT NULL,
    expires_at                  TIMESTAMPTZ NOT NULL,
    metadata                    TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (user_id, buff_type)
);

CREATE INDEX IF NOT EXISTS idx_pebbles_buffs_expires ON pebbles_active_buffs (expires_at);

CREATE TABLE IF NOT EXISTS pebbles_cooldowns (
    user_id                     BIGINT NOT NULL,
    cooldown_name               TEXT NOT NULL,
    last_used_at                REAL NOT NULL,
    PRIMARY KEY (user_id, cooldown_name)
);

CREATE TABLE IF NOT EXISTS pebbles_transactions (
    id                          BIGSERIAL PRIMARY KEY,
    created_at                  TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    sender_id                   BIGINT,
    recipient_id                BIGINT,
    guild_id                    BIGINT,
    amount                      BIGINT NOT NULL CHECK (amount >= 0),
    tax_amount                  BIGINT NOT NULL DEFAULT 0,
    transaction_type            TEXT NOT NULL,
    balance_after_sender        BIGINT,
    balance_after_recipient     BIGINT,
    note                        TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_pebbles_tx_sender ON pebbles_transactions (sender_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_pebbles_tx_recipient ON pebbles_transactions (recipient_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_pebbles_tx_guild ON pebbles_transactions (guild_id, created_at DESC);

CREATE TABLE IF NOT EXISTS pebbles_marriage_state (
    user_id                 BIGINT PRIMARY KEY,
    ring_id                 TEXT,
    marriage_level          INTEGER NOT NULL DEFAULT 1,
    capacity_boost          REAL NOT NULL DEFAULT 0.25,
    love_exact              REAL NOT NULL DEFAULT 100.0,
    last_interact_ts        BIGINT NOT NULL DEFAULT 0,
    last_nuzzle_ts          BIGINT NOT NULL DEFAULT 0,
    marriage_cooldown_until BIGINT NOT NULL DEFAULT 0,
    partner_name            TEXT NOT NULL DEFAULT '',
    bonus_levels            INTEGER NOT NULL DEFAULT 0,
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


# ==============================================================================
# 4. Universal In-Memory SQLite Mock Adapter (MockAsyncPGPool)
# ==============================================================================

class AsyncRLock:
    """Async re-entrant lock allowing nested acquisitions within the same coroutine task."""
    def __init__(self):
        self._owner = None
        self._count = 0
        self._lock = asyncio.Lock()

    async def acquire(self) -> bool:
        current_task = asyncio.current_task()
        if self._owner == current_task:
            self._count += 1
            return True
        await self._lock.acquire()
        self._owner = current_task
        self._count = 1
        return True

    def release(self):
        current_task = asyncio.current_task()
        if self._owner != current_task:
            raise RuntimeError("Cannot release un-acquired lock")
        self._count -= 1
        if self._count == 0:
            self._owner = None
            self._lock.release()

    async def __aenter__(self):
        await self.acquire()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        self.release()


class MockRecord(dict):
    """Mimics asyncpg.Record, supporting column key lookup and integer index access."""
    def __init__(self, mapping: Dict[str, Any], tuple_vals: tuple):
        super().__init__(mapping)
        self._tuple_vals = tuple_vals

    def __getitem__(self, key: Union[str, int]) -> Any:
        if isinstance(key, int):
            return self._tuple_vals[key]
        return super().__getitem__(key)

    def get(self, key: Union[str, int], default: Any = None) -> Any:
        if isinstance(key, int):
            try:
                return self._tuple_vals[key]
            except IndexError:
                return default
        return super().get(key, default)


class MockTransaction:
    """Provides savepoint-backed ACID transaction semantics for in-memory SQLite."""
    def __init__(self, raw_conn: sqlite3.Connection, lock: AsyncRLock, sp_id: int):
        self.raw = raw_conn
        self.lock = lock
        self.sp_name = f"sp_tx_{sp_id}"

    async def __aenter__(self):
        await self.lock.acquire()
        self.raw.execute(f"SAVEPOINT {self.sp_name};")
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        try:
            if exc_type is not None:
                self.raw.execute(f"ROLLBACK TO SAVEPOINT {self.sp_name};")
                self.raw.execute(f"RELEASE SAVEPOINT {self.sp_name};")
            else:
                self.raw.execute(f"RELEASE SAVEPOINT {self.sp_name};")
        finally:
            self.lock.release()


class MockAsyncPGConnection:
    """Wraps sqlite3.Connection to emulate an asyncpg.Connection."""
    def __init__(self, raw_conn: sqlite3.Connection, lock: AsyncRLock):
        self._raw = raw_conn
        self._lock = lock
        self._sp_counter = 0
        self._is_mock = True

    def _translate_query(self, query: str) -> str:
        # Translate positional placeholders $1, $2 -> ?1, ?2 (SQLite numbered parameters)
        q = re.sub(r'\$(\d+)', r'?\1', query)
        # Translate types
        q = q.replace('TIMESTAMPTZ', 'TIMESTAMP')
        q = q.replace('BIGSERIAL PRIMARY KEY', 'INTEGER PRIMARY KEY AUTOINCREMENT')
        q = q.replace('SERIAL PRIMARY KEY', 'INTEGER PRIMARY KEY AUTOINCREMENT')
        q = q.replace('::jsonb', '')
        q = q.replace('JSONB', 'TEXT')
        # Strip PostgreSQL specific clauses
        q = re.sub(r'\s+FOR\s+UPDATE', '', q, flags=re.IGNORECASE)
        return q

    async def execute(self, query: str, *args) -> str:
        t_query = self._translate_query(query)
        async with self._lock:
            statements = [s.strip() for s in t_query.split(";") if s.strip()]
            if len(statements) > 1 and not args:
                for stmt in statements:
                    self._raw.execute(stmt)
                return f"EXECUTE {len(statements)}"
            else:
                cur = self._raw.execute(t_query, args)
                return f"EXECUTE {cur.rowcount}"

    async def executemany(self, query: str, args_list: List[tuple]) -> str:
        t_query = self._translate_query(query)
        async with self._lock:
            cur = self._raw.executemany(t_query, args_list)
            return f"EXECUTE {cur.rowcount}"

    async def fetch(self, query: str, *args) -> List[MockRecord]:
        t_query = self._translate_query(query)
        async with self._lock:
            cur = self._raw.execute(t_query, args)
            if not cur.description:
                return []
            cols = [col[0] for col in cur.description]
            rows = cur.fetchall()
            return [MockRecord(dict(zip(cols, row)), row) for row in rows]

    async def fetchrow(self, query: str, *args) -> Optional[MockRecord]:
        rows = await self.fetch(query, *args)
        return rows[0] if rows else None

    async def fetchval(self, query: str, *args) -> Optional[Any]:
        row = await self.fetchrow(query, *args)
        if row is not None:
            return row[0]
        return None

    def transaction(self) -> MockTransaction:
        self._sp_counter += 1
        return MockTransaction(self._raw, self._lock, self._sp_counter)


class MockAsyncPGPool:
    """Emulates asyncpg.Pool in-memory using Python's standard sqlite3 module."""
    def __init__(self):
        self._raw = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
        self._raw.execute("PRAGMA foreign_keys = ON;")
        self._lock = AsyncRLock()
        self._conn = MockAsyncPGConnection(self._raw, self._lock)
        self._is_mock = True

    def acquire(self):
        class _AcquireContext:
            def __init__(self, conn: MockAsyncPGConnection):
                self.conn = conn
            async def __aenter__(self) -> MockAsyncPGConnection:
                return self.conn
            async def __aexit__(self, exc_type, exc_val, exc_tb):
                pass
        return _AcquireContext(self._conn)

    async def execute(self, query: str, *args) -> str:
        return await self._conn.execute(query, *args)

    async def fetch(self, query: str, *args) -> List[MockRecord]:
        return await self._conn.fetch(query, *args)

    async def fetchrow(self, query: str, *args) -> Optional[MockRecord]:
        return await self._conn.fetchrow(query, *args)

    async def fetchval(self, query: str, *args) -> Optional[Any]:
        return await self._conn.fetchval(query, *args)

    async def close(self):
        self._raw.close()


# ==============================================================================
# 5. Core Pebbles Database Manager
# ==============================================================================

class PebblesDBManager:
    """
    Production-grade database manager for NiteBot Pebbles economy.
    Provides ACID transaction guarantees, compare-and-swap balance debits,
    deterministic lock ordering against deadlocks, and offline test harness support.
    """
    def __init__(self, pool: Optional[Any] = None):
        self._pool = pool
        self._is_mock = False
        self._init_lock = asyncio.Lock()
        self._tables_ensured = False

    async def get_pool(self) -> Any:
        """Returns the active asyncpg.Pool or MockAsyncPGPool."""
        if self._pool is not None:
            return self._pool

        # Attempt to bind to existing production DBManager if connected
        try:
            from core.db_manager import db
            if db and db.enabled and db.pool:
                self._pool = db.pool
                self._is_mock = False
                return self._pool
        except Exception:
            pass

        # Fallback to in-memory MockAsyncPGPool
        if self._pool is None:
            self._pool = MockAsyncPGPool()
            self._is_mock = True

        return self._pool

    def set_mock_pool(self, mock_pool: Optional[MockAsyncPGPool] = None) -> MockAsyncPGPool:
        """Explicitly assigns an in-memory SQLite mock pool (ideal for test suites)."""
        if mock_pool is None:
            mock_pool = MockAsyncPGPool()
        self._pool = mock_pool
        self._is_mock = True
        self._tables_ensured = False
        return mock_pool

    @asynccontextmanager
    async def acquire(self):
        """Acquires a database connection context."""
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            yield conn

    async def ensure_tables(self):
        """Idempotently executes DDL tables and seeds default shop catalog."""
        async with self._init_lock:
            if self._tables_ensured:
                return

            pool = await self.get_pool()
            async with pool.acquire() as conn:
                await conn.execute(PEBBLES_SCHEMA_SQL)
                await self._seed_catalog(conn)

            self._tables_ensured = True

    async def _seed_catalog(self, conn):
        """Seeds default shop item definitions if missing."""
        for item in ITEMS_CATALOG.values():
            effect_json = json.dumps(item.effect_data)
            await conn.execute("""
                INSERT INTO pebbles_shop_items (
                    item_id, name, description, buy_price, sell_price, item_type, max_capacity, effect_data, is_active
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, TRUE)
                ON CONFLICT (item_id) DO UPDATE SET
                    name = EXCLUDED.name,
                    description = EXCLUDED.description,
                    buy_price = EXCLUDED.buy_price,
                    sell_price = EXCLUDED.sell_price,
                    item_type = EXCLUDED.item_type,
                    effect_data = EXCLUDED.effect_data;
            """, item.item_id, item.name, item.description, item.buy_price, item.sell_price,
                 item.item_type, item.max_capacity, effect_json)

    # --------------------------------------------------------------------------
    # Account & Balance Management
    # --------------------------------------------------------------------------

    async def get_account(self, user_id: int) -> PebbleAccount:
        """Fetches a user's PebbleAccount, automatically provisioning defaults if new."""
        await self.ensure_tables()
        async with self.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM pebbles_accounts WHERE user_id = $1", user_id)
            if not row:
                await conn.execute("""
                    INSERT INTO pebbles_accounts (user_id, wallet_balance, bank_balance, bank_capacity)
                    VALUES ($1, $2, $3, $4)
                    ON CONFLICT (user_id) DO NOTHING
                """, user_id, STARTING_WALLET, STARTING_BANK_BALANCE, STARTING_BANK_CAPACITY)
                row = await conn.fetchrow("SELECT * FROM pebbles_accounts WHERE user_id = $1", user_id)

            return PebbleAccount.from_row(row)

    async def deposit(self, user_id: int, amount: int) -> Tuple[int, int]:
        """
        Deposits pebbles from wallet to bank.
        Returns: (new_wallet_balance, new_bank_balance)
        Raises: ValueError, InsufficientFundsError, BankCapacityExceededError
        """
        if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
            raise ValueError(f"Amount must be a positive integer, got {type(amount).__name__}: {amount}")

        await self.ensure_tables()
        async with self.acquire() as conn:
            async with conn.transaction():
                # Ensure account exists
                await conn.execute("""
                    INSERT INTO pebbles_accounts (user_id, wallet_balance, bank_balance, bank_capacity)
                    VALUES ($1, $2, $3, $4)
                    ON CONFLICT (user_id) DO NOTHING
                """, user_id, STARTING_WALLET, STARTING_BANK_BALANCE, STARTING_BANK_CAPACITY)

                # Atomic compare-and-swap deposit
                row = await conn.fetchrow("""
                    UPDATE pebbles_accounts
                    SET wallet_balance = wallet_balance - $2,
                        bank_balance = bank_balance + $2,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE user_id = $1
                      AND wallet_balance >= $2
                      AND (bank_balance + $2) <= bank_capacity
                    RETURNING wallet_balance, bank_balance
                """, user_id, amount)

                if row:
                    w_bal = int(row["wallet_balance"])
                    b_bal = int(row["bank_balance"])
                    await conn.execute("""
                        INSERT INTO pebbles_transactions (
                            sender_id, recipient_id, amount, transaction_type,
                            balance_after_sender, balance_after_recipient, note
                        ) VALUES ($1, $1, $2, 'deposit', $3, $4, 'Bank deposit')
                    """, user_id, amount, w_bal, b_bal)
                    return w_bal, b_bal

                # Diagnose exact failure cause
                acc_row = await conn.fetchrow(
                    "SELECT wallet_balance, bank_balance, bank_capacity FROM pebbles_accounts WHERE user_id = $1",
                    user_id
                )
                if not acc_row or int(acc_row["wallet_balance"]) < amount:
                    raise InsufficientFundsError("Insufficient pebbles in your wallet to complete deposit.")
                if int(acc_row["bank_balance"]) + amount > int(acc_row["bank_capacity"]):
                    raise BankCapacityExceededError(
                        f"Deposit would exceed your nest bank capacity ({acc_row['bank_capacity']:,} pebbles)."
                    )
                raise InsufficientFundsError("Deposit could not be completed.")

    async def withdraw(self, user_id: int, amount: int) -> Tuple[int, int]:
        """
        Withdraws pebbles from bank to wallet.
        Returns: (new_wallet_balance, new_bank_balance)
        Raises: ValueError, InsufficientFundsError
        """
        if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
            raise ValueError(f"Amount must be a positive integer, got {type(amount).__name__}: {amount}")

        await self.ensure_tables()
        async with self.acquire() as conn:
            async with conn.transaction():
                await conn.execute("""
                    INSERT INTO pebbles_accounts (user_id, wallet_balance, bank_balance, bank_capacity)
                    VALUES ($1, $2, $3, $4)
                    ON CONFLICT (user_id) DO NOTHING
                """, user_id, STARTING_WALLET, STARTING_BANK_BALANCE, STARTING_BANK_CAPACITY)

                row = await conn.fetchrow("""
                    UPDATE pebbles_accounts
                    SET wallet_balance = wallet_balance + $2,
                        bank_balance = bank_balance - $2,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE user_id = $1 AND bank_balance >= $2
                    RETURNING wallet_balance, bank_balance
                """, user_id, amount)

                if not row:
                    raise InsufficientFundsError("Insufficient pebbles in your nest bank to withdraw.")

                w_bal = int(row["wallet_balance"])
                b_bal = int(row["bank_balance"])
                await conn.execute("""
                    INSERT INTO pebbles_transactions (
                        sender_id, recipient_id, amount, transaction_type,
                        balance_after_sender, balance_after_recipient, note
                    ) VALUES ($1, $1, $2, 'withdraw', $3, $4, 'Bank withdrawal')
                """, user_id, amount, w_bal, b_bal)
                return w_bal, b_bal

    async def transfer(
        self,
        from_user: int,
        to_user: int,
        amount: int,
        tax_rate: float = DEFAULT_TRANSFER_TAX_RATE
    ) -> Tuple[int, int, int]:
        """
        Transfers pebbles between users with deterministic lock ordering to prevent deadlocks.
        Returns: (sender_wallet, receiver_wallet, tax_burned)
        Raises: SelfTransferError, ValueError, InsufficientFundsError
        """
        if from_user == to_user:
            raise SelfTransferError("Cannot transfer pebbles to yourself.")
        if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
            raise ValueError(f"Amount must be a positive integer, got {type(amount).__name__}: {amount}")
        if tax_rate < 0.0 or tax_rate > 1.0:
            raise ValueError("Transfer tax rate must be between 0.0 and 1.0.")

        tax_burned = int(amount * tax_rate)
        credit_amount = amount - tax_burned

        # Canonical ascending lock ordering
        first_id = min(from_user, to_user)
        second_id = max(from_user, to_user)

        await self.ensure_tables()
        async with self.acquire() as conn:
            async with conn.transaction():
                # Ensure both accounts exist
                for uid in (first_id, second_id):
                    await conn.execute("""
                        INSERT INTO pebbles_accounts (user_id, wallet_balance, bank_balance, bank_capacity)
                        VALUES ($1, $2, $3, $4)
                        ON CONFLICT (user_id) DO NOTHING
                    """, uid, STARTING_WALLET, STARTING_BANK_BALANCE, STARTING_BANK_CAPACITY)

                # Acquire row locks in deterministic sequence
                await conn.execute("SELECT 1 FROM pebbles_accounts WHERE user_id = $1 FOR UPDATE", first_id)
                await conn.execute("SELECT 1 FROM pebbles_accounts WHERE user_id = $1 FOR UPDATE", second_id)

                # Atomic debit from sender
                sender_row = await conn.fetchrow("""
                    UPDATE pebbles_accounts
                    SET wallet_balance = wallet_balance - $2,
                        total_spent = total_spent + $2,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE user_id = $1 AND wallet_balance >= $2
                    RETURNING wallet_balance
                """, from_user, amount)

                if not sender_row:
                    raise InsufficientFundsError("Insufficient wallet balance for transfer.")

                # Credit receiver
                receiver_row = await conn.fetchrow("""
                    UPDATE pebbles_accounts
                    SET wallet_balance = wallet_balance + $2,
                        total_earned = total_earned + $2,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE user_id = $1
                    RETURNING wallet_balance
                """, to_user, credit_amount)

                sender_bal = int(sender_row["wallet_balance"])
                receiver_bal = int(receiver_row["wallet_balance"])

                await conn.execute("""
                    INSERT INTO pebbles_transactions (
                        sender_id, recipient_id, amount, tax_amount, transaction_type,
                        balance_after_sender, balance_after_recipient, note
                    ) VALUES ($1, $2, $3, $4, 'pay', $5, $6, 'Peer-to-peer transfer')
                """, from_user, to_user, amount, tax_burned, sender_bal, receiver_bal)

                return sender_bal, receiver_bal, tax_burned

    async def rob(self, robber_id: int, victim_id: int) -> RobResult:
        """
        Executes a robbery attempt with atomic checks, padlock defense, guard defenses,
        and fine levies.
        Returns: RobResult
        """
        if robber_id == victim_id:
            raise ValueError("Cannot rob yourself.")

        first_id = min(robber_id, victim_id)
        second_id = max(robber_id, victim_id)

        await self.ensure_tables()
        async with self.acquire() as conn:
            async with conn.transaction():
                # Provision accounts if needed
                for uid in (first_id, second_id):
                    await conn.execute("""
                        INSERT INTO pebbles_accounts (user_id, wallet_balance, bank_balance, bank_capacity)
                        VALUES ($1, $2, $3, $4)
                        ON CONFLICT (user_id) DO NOTHING
                    """, uid, STARTING_WALLET, STARTING_BANK_BALANCE, STARTING_BANK_CAPACITY)

                # Acquire locks
                await conn.execute("SELECT 1 FROM pebbles_accounts WHERE user_id = $1 FOR UPDATE", first_id)
                await conn.execute("SELECT 1 FROM pebbles_accounts WHERE user_id = $1 FOR UPDATE", second_id)

                robber_acc = await conn.fetchrow("SELECT * FROM pebbles_accounts WHERE user_id = $1", robber_id)
                victim_acc = await conn.fetchrow("SELECT * FROM pebbles_accounts WHERE user_id = $1", victim_id)

                r_wallet = int(robber_acc["wallet_balance"])
                v_wallet = int(victim_acc["wallet_balance"])

                if r_wallet < MIN_ROB_WALLET_THRESHOLD:
                    raise InsufficientFundsError(
                        f"You need at least {MIN_ROB_WALLET_THRESHOLD} pebbles in your wallet as collateral."
                    )

                if v_wallet < MIN_ROB_WALLET_THRESHOLD:
                    return RobResult(success=False, amount_stolen=0, fine=0, message_key="victim_too_poor")

                if bool(victim_acc["passive_mode"]):
                    return RobResult(success=False, amount_stolen=0, fine=0, message_key="victim_passive")

                if bool(robber_acc["passive_mode"]):
                    return RobResult(success=False, amount_stolen=0, fine=0, message_key="robber_passive")

                # Check victim immunity shield
                v_robbed_dt = _parse_datetime(victim_acc.get("last_robbed_utc"))
                if v_robbed_dt:
                    now_utc = datetime.datetime.now(datetime.timezone.utc)
                    if (now_utc - v_robbed_dt).total_seconds() < ROB_IMMUNITY_DURATION:
                        return RobResult(success=False, amount_stolen=0, fine=0, message_key="victim_shielded")

                # Check defense item: Ice Padlock
                padlock_row = await conn.fetchrow("""
                    SELECT quantity FROM pebbles_inventory
                    WHERE user_id = $1 AND item_id = 'padlock' AND quantity > 0
                """, victim_id)

                if padlock_row:
                    padlock_broken = (random.random() < PADLOCK_BREAK_CHANCE)
                    if padlock_broken:
                        await conn.execute("""
                            UPDATE pebbles_inventory
                            SET quantity = quantity - 1, updated_at = CURRENT_TIMESTAMP
                            WHERE user_id = $1 AND item_id = 'padlock'
                        """, victim_id)
                        await conn.execute("""
                            DELETE FROM pebbles_inventory
                            WHERE user_id = $1 AND item_id = 'padlock' AND quantity <= 0
                        """, victim_id)

                    fine = calculate_rob_fine(r_wallet)
                    actual_fine = min(r_wallet, fine)
                    victim_comp = int(actual_fine * 0.60)

                    await conn.execute("""
                        UPDATE pebbles_accounts
                        SET wallet_balance = wallet_balance - $2,
                            total_spent = total_spent + $2,
                            last_rob_utc = CURRENT_TIMESTAMP
                        WHERE user_id = $1
                    """, robber_id, actual_fine)

                    await conn.execute("""
                        UPDATE pebbles_accounts
                        SET wallet_balance = wallet_balance + $2,
                            total_earned = total_earned + $2
                        WHERE user_id = $1
                    """, victim_id, victim_comp)

                    await conn.execute("""
                        INSERT INTO pebbles_transactions (
                            sender_id, recipient_id, amount, transaction_type, note
                        ) VALUES ($1, $2, $3, 'rob_padlock', 'Robbery blocked by Ice Padlock defense fine')
                    """, robber_id, victim_id, actual_fine)

                    return RobResult(
                        success=False,
                        amount_stolen=0,
                        fine=actual_fine,
                        padlock_broken=padlock_broken,
                        message_key="padlock_defended"
                    )

                # Check defense item: Nest Guard Pet
                guard_row = await conn.fetchrow("""
                    SELECT quantity, durability FROM pebbles_inventory
                    WHERE user_id = $1 AND item_id = 'nest_guard' AND quantity > 0
                """, victim_id)

                if guard_row and (random.random() < NEST_GUARD_DEFEND_CHANCE):
                    curr_dur = guard_row["durability"] if guard_row["durability"] is not None else 14
                    new_dur = curr_dur - 1
                    if new_dur <= 0:
                        await conn.execute("""
                            UPDATE pebbles_inventory
                            SET quantity = quantity - 1, durability = 14, updated_at = CURRENT_TIMESTAMP
                            WHERE user_id = $1 AND item_id = 'nest_guard'
                        """, victim_id)
                        await conn.execute("""
                            DELETE FROM pebbles_inventory
                            WHERE user_id = $1 AND item_id = 'nest_guard' AND quantity <= 0
                        """, victim_id)
                    else:
                        await conn.execute("""
                            UPDATE pebbles_inventory
                            SET durability = $2, updated_at = CURRENT_TIMESTAMP
                            WHERE user_id = $1 AND item_id = 'nest_guard'
                        """, victim_id, new_dur)

                    fine = calculate_rob_fine(r_wallet)
                    actual_fine = min(r_wallet, fine)

                    await conn.execute("""
                        UPDATE pebbles_accounts
                        SET wallet_balance = wallet_balance - $2,
                            total_spent = total_spent + $2,
                            last_rob_utc = CURRENT_TIMESTAMP
                        WHERE user_id = $1
                    """, robber_id, actual_fine)

                    await conn.execute("""
                        UPDATE pebbles_accounts
                        SET wallet_balance = wallet_balance + $2,
                            total_earned = total_earned + $2
                        WHERE user_id = $1
                    """, victim_id, actual_fine)

                    await conn.execute("""
                        INSERT INTO pebbles_transactions (
                            sender_id, recipient_id, amount, transaction_type, note
                        ) VALUES ($1, $2, $3, 'rob_guard', 'Robbery repelled by Guard Penguin defense fine')
                    """, robber_id, victim_id, actual_fine)

                    return RobResult(
                        success=False,
                        amount_stolen=0,
                        fine=actual_fine,
                        guard_triggered=True,
                        message_key="guard_defended"
                    )

                # Roll success rate
                prob = calculate_rob_success_rate(r_wallet, v_wallet)
                if random.random() < prob:
                    # SUCCESS
                    loot = calculate_rob_loot(v_wallet)
                    actual_loot = min(v_wallet, loot)

                    await conn.execute("""
                        UPDATE pebbles_accounts
                        SET wallet_balance = wallet_balance - $2,
                            total_spent = total_spent + $2,
                            last_robbed_utc = CURRENT_TIMESTAMP
                        WHERE user_id = $1
                    """, victim_id, actual_loot)

                    await conn.execute("""
                        UPDATE pebbles_accounts
                        SET wallet_balance = wallet_balance + $2,
                            total_earned = total_earned + $2,
                            last_rob_utc = CURRENT_TIMESTAMP
                        WHERE user_id = $1
                    """, robber_id, actual_loot)

                    await conn.execute("""
                        INSERT INTO pebbles_transactions (
                            sender_id, recipient_id, amount, transaction_type, note
                        ) VALUES ($1, $2, $3, 'rob', 'Successful robbery')
                    """, victim_id, robber_id, actual_loot)

                    return RobResult(
                        success=True,
                        amount_stolen=actual_loot,
                        fine=0,
                        message_key="rob_success"
                    )
                else:
                    # FAILURE
                    fine = calculate_rob_fine(r_wallet)
                    actual_fine = min(r_wallet, fine)
                    victim_comp = int(actual_fine * 0.60)

                    await conn.execute("""
                        UPDATE pebbles_accounts
                        SET wallet_balance = wallet_balance - $2,
                            total_spent = total_spent + $2,
                            last_rob_utc = CURRENT_TIMESTAMP
                        WHERE user_id = $1
                    """, robber_id, actual_fine)

                    await conn.execute("""
                        UPDATE pebbles_accounts
                        SET wallet_balance = wallet_balance + $2,
                            total_earned = total_earned + $2
                        WHERE user_id = $1
                    """, victim_id, victim_comp)

                    await conn.execute("""
                        INSERT INTO pebbles_transactions (
                            sender_id, recipient_id, amount, transaction_type, note
                        ) VALUES ($1, $2, $3, 'rob_failed', 'Failed robbery fine')
                    """, robber_id, victim_id, actual_fine)

                    return RobResult(
                        success=False,
                        amount_stolen=0,
                        fine=actual_fine,
                        message_key="rob_failed"
                    )

    async def atomic_debit_wallet(self, user_id: int, amount: int) -> bool:
        """
        Atomically debits wallet balance only if sufficient funds exist.
        Returns: True if successful, False if insufficient balance.
        """
        if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
            raise ValueError(f"Amount must be a positive integer, got {type(amount).__name__}: {amount}")

        await self.ensure_tables()
        async with self.acquire() as conn:
            await conn.execute("""
                INSERT INTO pebbles_accounts (user_id, wallet_balance, bank_balance, bank_capacity)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (user_id) DO NOTHING
            """, user_id, STARTING_WALLET, STARTING_BANK_BALANCE, STARTING_BANK_CAPACITY)

            row = await conn.fetchrow("""
                UPDATE pebbles_accounts
                SET wallet_balance = wallet_balance - $2,
                    total_spent = total_spent + $2,
                    updated_at = CURRENT_TIMESTAMP
                WHERE user_id = $1 AND wallet_balance >= $2
                RETURNING wallet_balance
            """, user_id, amount)
            return row is not None

    async def atomic_credit_wallet(self, user_id: int, amount: int) -> int:
        """
        Atomically credits wallet balance, ensuring account exists.
        Returns: new_wallet_balance
        """
        if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
            raise ValueError(f"Amount must be a positive integer, got {type(amount).__name__}: {amount}")

        await self.ensure_tables()
        async with self.acquire() as conn:
            await conn.execute("""
                INSERT INTO pebbles_accounts (user_id, wallet_balance, bank_balance, bank_capacity)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (user_id) DO NOTHING
            """, user_id, STARTING_WALLET, STARTING_BANK_BALANCE, STARTING_BANK_CAPACITY)

            row = await conn.fetchrow("""
                UPDATE pebbles_accounts
                SET wallet_balance = wallet_balance + $2,
                    total_earned = total_earned + $2,
                    updated_at = CURRENT_TIMESTAMP
                WHERE user_id = $1
                RETURNING wallet_balance
            """, user_id, amount)

            return int(row["wallet_balance"]) if row else 0

    async def admin_give(self, user_id: int, amount: int, admin_id: int = 0, reason: str = "Admin grant") -> int:
        """Atomically credits pebbles to a user's wallet with ledger logging."""
        if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
            raise ValueError(f"Amount must be a positive integer, got {type(amount).__name__}: {amount}")
        await self.ensure_tables()
        async with self.acquire() as conn:
            async with conn.transaction():
                await conn.execute("""
                    INSERT INTO pebbles_accounts (user_id, wallet_balance, bank_balance, bank_capacity)
                    VALUES ($1, $2, $3, $4)
                    ON CONFLICT (user_id) DO NOTHING
                """, user_id, STARTING_WALLET, STARTING_BANK_BALANCE, STARTING_BANK_CAPACITY)

                row = await conn.fetchrow("""
                    UPDATE pebbles_accounts
                    SET wallet_balance = wallet_balance + $2,
                        total_earned = total_earned + $2,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE user_id = $1
                    RETURNING wallet_balance, bank_balance
                """, user_id, amount)

                w_bal = int(row["wallet_balance"])
                b_bal = int(row["bank_balance"])
                await conn.execute("""
                    INSERT INTO pebbles_transactions (
                        sender_id, recipient_id, amount, transaction_type,
                        balance_after_sender, balance_after_recipient, note
                    ) VALUES ($1, $2, $3, 'admin_give', $4, $5, $6)
                """, admin_id, user_id, amount, w_bal, b_bal, reason)
                return w_bal

    async def admin_take(self, user_id: int, amount: int, admin_id: int = 0, reason: str = "Admin penalty") -> int:
        """Atomically debits pebbles from a user's wallet (clamped to 0) with ledger logging."""
        if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
            raise ValueError(f"Amount must be a positive integer, got {type(amount).__name__}: {amount}")
        await self.ensure_tables()
        async with self.acquire() as conn:
            async with conn.transaction():
                await conn.execute("""
                    INSERT INTO pebbles_accounts (user_id, wallet_balance, bank_balance, bank_capacity)
                    VALUES ($1, $2, $3, $4)
                    ON CONFLICT (user_id) DO NOTHING
                """, user_id, STARTING_WALLET, STARTING_BANK_BALANCE, STARTING_BANK_CAPACITY)

                row = await conn.fetchrow("""
                    UPDATE pebbles_accounts
                    SET wallet_balance = CASE WHEN wallet_balance >= $2 THEN wallet_balance - $2 ELSE 0 END,
                        total_spent = total_spent + $2,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE user_id = $1
                    RETURNING wallet_balance, bank_balance
                """, user_id, amount)

                w_bal = int(row["wallet_balance"])
                b_bal = int(row["bank_balance"])
                await conn.execute("""
                    INSERT INTO pebbles_transactions (
                        sender_id, recipient_id, amount, transaction_type,
                        balance_after_sender, balance_after_recipient, note
                    ) VALUES ($1, $2, $3, 'admin_take', $4, $5, $6)
                """, admin_id, user_id, amount, w_bal, b_bal, reason)
                return w_bal

    async def admin_reset(self, user_id: int, admin_id: int = 0, reason: str = "Admin reset") -> PebbleAccount:
        """Resets user's account to default starting balances with ledger logging."""
        await self.ensure_tables()
        async with self.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow("""
                    INSERT INTO pebbles_accounts (user_id, wallet_balance, bank_balance, bank_capacity)
                    VALUES ($1, $2, $3, $4)
                    ON CONFLICT (user_id) DO UPDATE
                    SET wallet_balance = $2,
                        bank_balance = $3,
                        bank_capacity = $4,
                        updated_at = CURRENT_TIMESTAMP
                    RETURNING *
                """, user_id, STARTING_WALLET, STARTING_BANK_BALANCE, STARTING_BANK_CAPACITY)

                await conn.execute("""
                    INSERT INTO pebbles_transactions (
                        sender_id, recipient_id, amount, transaction_type,
                        balance_after_sender, balance_after_recipient, note
                    ) VALUES ($1, $2, 0, 'admin_reset', $3, $4, $5)
                """, admin_id, user_id, STARTING_WALLET, STARTING_BANK_BALANCE, reason)
                return PebbleAccount.from_row(row)

    async def atomic_check_and_update_cooldown(
        self,
        user_id: int,
        cooldown_name: str,
        duration_sec: int
    ) -> Tuple[bool, int]:
        """
        Atomically verifies and consumes a named cooldown in a single statement.
        Returns: (is_ready, remaining_seconds)
        """
        now = time.time()
        await self.ensure_tables()
        async with self.acquire() as conn:
            row = await conn.fetchrow("""
                INSERT INTO pebbles_cooldowns (user_id, cooldown_name, last_used_at)
                VALUES ($1, $2, $3)
                ON CONFLICT (user_id, cooldown_name) DO UPDATE
                SET last_used_at = $3
                WHERE pebbles_cooldowns.last_used_at + $4 <= $3
                RETURNING last_used_at
            """, user_id, cooldown_name, now, duration_sec)

            if row:
                return True, 0

            existing = await conn.fetchrow("""
                SELECT last_used_at FROM pebbles_cooldowns
                WHERE user_id = $1 AND cooldown_name = $2
            """, user_id, cooldown_name)

            if existing:
                last_used = float(existing["last_used_at"])
                remaining = max(1, int(last_used + duration_sec - now) + 1)
                return False, remaining

            return True, 0

    async def get_cooldown_remaining(self, user_id: int, cooldown_name: str, duration_sec: int) -> Tuple[bool, int]:
        """
        Non-mutating cooldown check.
        Returns: (is_ready, remaining_seconds)
        """
        now = time.time()
        await self.ensure_tables()
        async with self.acquire() as conn:
            row = await conn.fetchrow("""
                SELECT last_used_at FROM pebbles_cooldowns
                WHERE user_id = $1 AND cooldown_name = $2
            """, user_id, cooldown_name)
            if row:
                last_used = float(row["last_used_at"])
                remaining = int(last_used + duration_sec - now)
                if remaining > 0:
                    return False, remaining + 1
            return True, 0

    async def record_cooldown(self, user_id: int, cooldown_name: str, effective_last_used: float) -> None:
        """Sets or updates the last_used_at timestamp for a cooldown."""
        await self.ensure_tables()
        async with self.acquire() as conn:
            await conn.execute("""
                INSERT INTO pebbles_cooldowns (user_id, cooldown_name, last_used_at)
                VALUES ($1, $2, $3)
                ON CONFLICT (user_id, cooldown_name) DO UPDATE
                SET last_used_at = $3
            """, user_id, cooldown_name, effective_last_used)

    # --------------------------------------------------------------------------
    # Inventory & Items
    # --------------------------------------------------------------------------

    async def get_inventory(self, user_id: int) -> List[InventoryItem]:
        """Returns all items currently held in the user's backpack."""
        await self.ensure_tables()
        async with self.acquire() as conn:
            rows = await conn.fetch("""
                SELECT i.user_id, i.item_id, i.quantity, i.durability, i.acquired_at, i.updated_at,
                       COALESCE(s.name, i.item_id) as name,
                       COALESCE(s.description, '') as description,
                       COALESCE(s.item_type, 'collectible') as item_type
                FROM pebbles_inventory i
                LEFT JOIN pebbles_shop_items s ON i.item_id = s.item_id
                WHERE i.user_id = $1 AND i.quantity > 0
                ORDER BY i.quantity DESC, i.item_id ASC
            """, user_id)
            return [InventoryItem.from_row(r) for r in rows]

    async def modify_item(
        self,
        user_id: int,
        item_id: str,
        delta_qty: int,
        durability: Optional[int] = None
    ) -> bool:
        """
        Adds, subtracts, or updates item quantity and durability.
        Returns: True if operation succeeded, False if insufficient item quantity.
        """
        await self.ensure_tables()
        async with self.acquire() as conn:
            async with conn.transaction():
                if delta_qty > 0:
                    await conn.execute("""
                        INSERT INTO pebbles_inventory (user_id, item_id, quantity, durability)
                        VALUES ($1, $2, $3, $4)
                        ON CONFLICT (user_id, item_id) DO UPDATE
                        SET quantity = pebbles_inventory.quantity + $3,
                            durability = COALESCE($4, pebbles_inventory.durability),
                            updated_at = CURRENT_TIMESTAMP
                    """, user_id, item_id, delta_qty, durability)
                    await conn.execute("""
                        INSERT INTO pebbles_discoveries (user_id, discovery_id)
                        VALUES ($1, $2) ON CONFLICT (user_id, discovery_id) DO NOTHING
                    """, user_id, item_id)
                    return True
                elif delta_qty < 0:
                    abs_delta = abs(delta_qty)
                    row = await conn.fetchrow("""
                        UPDATE pebbles_inventory
                        SET quantity = quantity - $3,
                            durability = COALESCE($4, durability),
                            updated_at = CURRENT_TIMESTAMP
                        WHERE user_id = $1 AND item_id = $2 AND quantity >= $3
                        RETURNING quantity
                    """, user_id, item_id, abs_delta, durability)

                    if not row:
                        return False

                    if int(row["quantity"]) <= 0:
                        await conn.execute("""
                            DELETE FROM pebbles_inventory
                            WHERE user_id = $1 AND item_id = $2
                        """, user_id, item_id)
                    return True
                else:
                    if durability is not None:
                        await conn.execute("""
                            UPDATE pebbles_inventory
                            SET durability = $3, updated_at = CURRENT_TIMESTAMP
                            WHERE user_id = $1 AND item_id = $2
                        """, user_id, item_id, durability)
                    return True

    # --------------------------------------------------------------------------
    # Courtship & Marriage
    # --------------------------------------------------------------------------

    async def propose(self, proposer_id: int, target_id: int, ring_item: str) -> bool:
        """
        Executes penguin proposal: consumes proposal ring from proposer and bonds both penguins.
        Returns: True if proposal succeeded, False if already married or ring missing.
        """
        if proposer_id == target_id:
            return False

        first_id = min(proposer_id, target_id)
        second_id = max(proposer_id, target_id)

        await self.ensure_tables()
        async with self.acquire() as conn:
            async with conn.transaction():
                for uid in (first_id, second_id):
                    await conn.execute("""
                        INSERT INTO pebbles_accounts (user_id, wallet_balance, bank_balance, bank_capacity)
                        VALUES ($1, $2, $3, $4)
                        ON CONFLICT (user_id) DO NOTHING
                    """, uid, STARTING_WALLET, STARTING_BANK_BALANCE, STARTING_BANK_CAPACITY)

                await conn.execute("SELECT 1 FROM pebbles_accounts WHERE user_id = $1 FOR UPDATE", first_id)
                await conn.execute("SELECT 1 FROM pebbles_accounts WHERE user_id = $1 FOR UPDATE", second_id)

                p_row = await conn.fetchrow("SELECT spouse_id FROM pebbles_accounts WHERE user_id = $1", proposer_id)
                t_row = await conn.fetchrow("SELECT spouse_id FROM pebbles_accounts WHERE user_id = $1", target_id)

                if p_row["spouse_id"] is not None or t_row["spouse_id"] is not None:
                    return False

                # Deduct courtship pebble/ring from proposer
                ring_row = await conn.fetchrow("""
                    UPDATE pebbles_inventory
                    SET quantity = quantity - 1, updated_at = CURRENT_TIMESTAMP
                    WHERE user_id = $1 AND item_id = $2 AND quantity >= 1
                    RETURNING quantity
                """, proposer_id, ring_item)

                if not ring_row:
                    return False

                if int(ring_row["quantity"]) <= 0:
                    await conn.execute("""
                        DELETE FROM pebbles_inventory
                        WHERE user_id = $1 AND item_id = $2
                    """, proposer_id, ring_item)

                now_ts = datetime.datetime.now(datetime.timezone.utc)
                await conn.execute("""
                    UPDATE pebbles_accounts
                    SET spouse_id = $2, love_meter = 100, marriage_time = $3, updated_at = CURRENT_TIMESTAMP
                    WHERE user_id = $1
                """, proposer_id, target_id, now_ts)

                await conn.execute("""
                    UPDATE pebbles_accounts
                    SET spouse_id = $2, love_meter = 100, marriage_time = $3, updated_at = CURRENT_TIMESTAMP
                    WHERE user_id = $1
                """, target_id, proposer_id, now_ts)

                return True

    async def divorce(self, user_id: int) -> bool:
        """
        Dissolves marriage for user and their spouse.
        Returns: True if divorced, False if not currently married.
        """
        await self.ensure_tables()
        async with self.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow("SELECT spouse_id FROM pebbles_accounts WHERE user_id = $1", user_id)
                if not row or row["spouse_id"] is None:
                    return False

                spouse_id = int(row["spouse_id"])

                await conn.execute("""
                    UPDATE pebbles_accounts
                    SET spouse_id = NULL, love_meter = 0, marriage_time = NULL, updated_at = CURRENT_TIMESTAMP
                    WHERE user_id IN ($1, $2)
                """, user_id, spouse_id)

                return True

    # --------------------------------------------------------------------------
    # Server Guild Settings
    # --------------------------------------------------------------------------

    async def get_guild_config(self, guild_id: int) -> GuildPebbleConfig:
        """Retrieves server configuration for Pebbles, provisioning defaults if needed."""
        await self.ensure_tables()
        async with self.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM pebbles_guild_settings WHERE guild_id = $1", guild_id)
            if not row:
                await conn.execute("""
                    INSERT INTO pebbles_guild_settings (guild_id) VALUES ($1)
                    ON CONFLICT (guild_id) DO NOTHING
                """, guild_id)
                row = await conn.fetchrow("SELECT * FROM pebbles_guild_settings WHERE guild_id = $1", guild_id)

            return GuildPebbleConfig.from_row(row)

    async def update_guild_config(self, guild_id: int, **kwargs) -> GuildPebbleConfig:
        """Updates server configuration options dynamically."""
        await self.ensure_tables()
        valid_fields = {
            "pebbles_enabled", "rob_enabled", "gamble_enabled",
            "work_cooldown_seconds", "crime_cooldown_seconds", "daily_cooldown_seconds",
            "rob_cooldown_seconds", "max_rob_percent", "transfer_tax_rate",
            "currency_name", "currency_symbol"
        }

        async with self.acquire() as conn:
            await conn.execute("""
                INSERT INTO pebbles_guild_settings (guild_id) VALUES ($1)
                ON CONFLICT (guild_id) DO NOTHING
            """, guild_id)

            set_clauses = []
            values = [guild_id]
            idx = 2
            for key, val in kwargs.items():
                if key in valid_fields:
                    set_clauses.append(f"{key} = ${idx}")
                    values.append(val)
                    idx += 1

            if set_clauses:
                set_clauses.append("updated_at = CURRENT_TIMESTAMP")
                query = f"UPDATE pebbles_guild_settings SET {', '.join(set_clauses)} WHERE guild_id = $1 RETURNING *"
                row = await conn.fetchrow(query, *values)
                return GuildPebbleConfig.from_row(row)
            else:
                return await self.get_guild_config(guild_id)

    # --------------------------------------------------------------------------
    # Leaderboards & Analytics
    # --------------------------------------------------------------------------

    async def get_leaderboard(
        self,
        guild_id: Optional[int] = None,
        sort_by: str = "total",
        limit: int = 10,
        offset: int = 0
    ) -> List[PebbleAccount]:
        """Returns top penguin accounts sorted by total net worth, wallet, or bank."""
        await self.ensure_tables()
        order_clause = {
            "wallet": "wallet_balance DESC",
            "bank": "bank_balance DESC",
            "total": "(wallet_balance + bank_balance + shared_bank_balance) DESC"
        }.get(sort_by, "(wallet_balance + bank_balance + shared_bank_balance) DESC")

        async with self.acquire() as conn:
            query = f"""
                SELECT * FROM pebbles_accounts
                ORDER BY {order_clause}
                LIMIT $1 OFFSET $2
            """
            rows = await conn.fetch(query, limit, offset)
            return [PebbleAccount.from_row(r) for r in rows]

    async def get_user_rank(self, user_id: int) -> int:
        """Returns 1-based global net-worth rank for user_id."""
        await self.get_account(user_id)
        async with self.acquire() as conn:
            rank = await conn.fetchval("""
                SELECT COUNT(*) + 1 FROM pebbles_accounts
                WHERE (wallet_balance + bank_balance + shared_bank_balance) > (
                    SELECT wallet_balance + bank_balance + shared_bank_balance
                    FROM pebbles_accounts WHERE user_id = $1
                )
            """, user_id)
            return int(rank) if rank is not None else 1

    async def has_active_buff(self, user_id: int, buff_type: str) -> bool:
        """Returns True if the user currently has an unexpired buff of buff_type."""
        await self.ensure_tables()
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        async with self.acquire() as conn:
            row = await conn.fetchrow("""
                SELECT expires_at FROM pebbles_active_buffs
                WHERE user_id = $1 AND buff_type = $2
            """, user_id, buff_type)
            if not row:
                return False
            exp = _parse_datetime(row["expires_at"])
            return bool(exp and exp > now_utc)

    async def consume_active_buff(self, user_id: int, buff_type: str) -> bool:
        """Atomically consumes an unexpired buff if present. Returns True if consumed."""
        await self.ensure_tables()
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        async with self.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow("""
                    SELECT expires_at FROM pebbles_active_buffs
                    WHERE user_id = $1 AND buff_type = $2
                    FOR UPDATE
                """, user_id, buff_type)
                if not row:
                    return False
                exp = _parse_datetime(row["expires_at"])
                await conn.execute("""
                    DELETE FROM pebbles_active_buffs
                    WHERE user_id = $1 AND buff_type = $2
                """, user_id, buff_type)
                return bool(exp and exp > now_utc)

    async def set_active_buff(
        self,
        user_id: int,
        buff_type: str,
        duration_sec: int,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> datetime.datetime:
        """Sets or refreshes an active buff with expiration duration_sec from now."""
        await self.ensure_tables()
        expires_at = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=duration_sec)
        meta_json = json.dumps(metadata or {})
        async with self.acquire() as conn:
            await conn.execute("""
                INSERT INTO pebbles_active_buffs (user_id, buff_type, expires_at, metadata)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (user_id, buff_type) DO UPDATE
                SET expires_at = $3, metadata = $4
            """, user_id, buff_type, expires_at, meta_json)
        return expires_at

    async def get_active_buff_expiry(
        self,
        user_id: int,
        buff_type: str,
    ) -> Optional[datetime.datetime]:
        """Returns the UTC expiration datetime if the user has an unexpired buff, else None."""
        await self.ensure_tables()
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        async with self.acquire() as conn:
            row = await conn.fetchrow("""
                SELECT expires_at FROM pebbles_active_buffs
                WHERE user_id = $1 AND buff_type = $2
            """, user_id, buff_type)
            if not row:
                return None
            exp = _parse_datetime(row["expires_at"])
            return exp if (exp and exp > now_utc) else None

    async def get_marriage_record(self, user_id: int) -> Dict[str, Any]:
        """Reads unified marriage/account/inventory state from pebbles_db tables."""
        acc = await self.get_account(user_id)
        async with self.acquire() as conn:
            m_row = await conn.fetchrow(
                "SELECT * FROM pebbles_marriage_state WHERE user_id = $1", user_id
            )
            inv_rows = await conn.fetch("""
                SELECT item_id, quantity, durability FROM pebbles_inventory
                WHERE user_id = $1 AND quantity > 0
            """, user_id)

        inv: Dict[str, Dict[str, Any]] = {}
        for r in inv_rows:
            inv[str(r["item_id"])] = {
                "quantity": int(r["quantity"]),
                "durability": r["durability"],
            }

        m_dict = dict(m_row) if m_row else {}
        marriage_obj = None
        if acc.spouse_id is not None:
            married_at = (
                int(acc.marriage_time.timestamp())
                if acc.marriage_time is not None
                else int(m_dict.get("last_interact_ts") or 0)
            )
            ring_id = m_dict.get("ring_id") or "smooth_peb"
            marriage_obj = {
                "partner_id": acc.spouse_id,
                "partner_name": m_dict.get("partner_name") or "",
                "married_at": married_at,
                "level": int(m_dict.get("marriage_level") or 1),
                "love": float(m_dict["love_exact"]) if m_dict.get("love_exact") is not None else float(acc.love_meter),
                "last_interact": int(m_dict.get("last_interact_ts") or married_at),
                "last_nuzzle": int(m_dict.get("last_nuzzle_ts") or 0),
                "ring": ring_id,
                "capacity_boost": float(m_dict["capacity_boost"]) if m_dict.get("capacity_boost") is not None else 0.25,
                "bonus_levels": int(m_dict.get("bonus_levels") or 0),
            }

        return {
            "wallet": acc.wallet_balance,
            "bank": acc.bank_balance,
            "capacity": acc.bank_capacity,
            "daily_streak": acc.daily_streak,
            "marriage": marriage_obj,
            "marriage_cooldown_until": int(m_dict.get("marriage_cooldown_until") or 0),
            "inventory": inv,
        }

    async def save_marriage_record(self, user_id: int, account: Dict[str, Any]) -> None:
        """Persists unified marriage/account/inventory state atomically into pebbles_db."""
        await self.get_account(user_id)
        marriage = account.get("marriage")
        wallet = int(account.get("wallet", STARTING_WALLET))
        capacity = int(account.get("capacity", STARTING_BANK_CAPACITY))
        cd_until = int(account.get("marriage_cooldown_until") or 0)
        inv = account.get("inventory") or {}

        if isinstance(marriage, dict) and marriage.get("partner_id") is not None:
            spouse_id = int(marriage["partner_id"])
            love_exact = float(marriage.get("love", 100.0))
            love_meter = max(0, int(round(love_exact)))
            married_at = int(marriage.get("married_at") or time.time())
            marriage_time = datetime.datetime.fromtimestamp(married_at, tz=datetime.timezone.utc)
            ring_id = str(marriage.get("ring") or "smooth_peb")
            m_level = int(marriage.get("level") or 1)
            cap_boost = float(marriage.get("capacity_boost", 0.25))
            last_interact = int(marriage.get("last_interact") or married_at)
            last_nuzzle = int(marriage.get("last_nuzzle") or 0)
            partner_name = str(marriage.get("partner_name") or "")
            bonus_levels = int(marriage.get("bonus_levels") or 0)
        else:
            spouse_id = None
            love_exact = 0.0
            love_meter = 0
            marriage_time = None
            ring_id = None
            m_level = 1
            cap_boost = 0.25
            last_interact = 0
            last_nuzzle = 0
            partner_name = ""
            bonus_levels = 0

        ring_keys = ("smooth_peb", "polished_pebble", "shiny_ring", "golden_band")
        async with self.acquire() as conn:
            async with conn.transaction():
                await conn.execute("""
                    UPDATE pebbles_accounts
                    SET wallet_balance = $2,
                        bank_capacity = $3,
                        spouse_id = $4,
                        love_meter = $5,
                        marriage_time = $6,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE user_id = $1
                """, user_id, wallet, capacity, spouse_id, love_meter, marriage_time)

                await conn.execute("""
                    INSERT INTO pebbles_marriage_state (
                        user_id, ring_id, marriage_level, capacity_boost,
                        love_exact, last_interact_ts, last_nuzzle_ts,
                        marriage_cooldown_until, partner_name, bonus_levels, updated_at
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, CURRENT_TIMESTAMP)
                    ON CONFLICT (user_id) DO UPDATE SET
                        ring_id = EXCLUDED.ring_id,
                        marriage_level = EXCLUDED.marriage_level,
                        capacity_boost = EXCLUDED.capacity_boost,
                        love_exact = EXCLUDED.love_exact,
                        last_interact_ts = EXCLUDED.last_interact_ts,
                        last_nuzzle_ts = EXCLUDED.last_nuzzle_ts,
                        marriage_cooldown_until = EXCLUDED.marriage_cooldown_until,
                        partner_name = EXCLUDED.partner_name,
                        bonus_levels = EXCLUDED.bonus_levels,
                        updated_at = CURRENT_TIMESTAMP
                """, user_id, ring_id, m_level, cap_boost, love_exact, last_interact, last_nuzzle, cd_until, partner_name, bonus_levels)

                for rk in ring_keys:
                    if rk in inv and int(inv[rk].get("quantity", 0)) > 0:
                        qty = int(inv[rk]["quantity"])
                        dur = inv[rk].get("durability")
                        await conn.execute("""
                            INSERT INTO pebbles_inventory (user_id, item_id, quantity, durability)
                            VALUES ($1, $2, $3, $4)
                            ON CONFLICT (user_id, item_id) DO UPDATE SET
                                quantity = EXCLUDED.quantity,
                                updated_at = CURRENT_TIMESTAMP
                        """, user_id, rk, qty, dur)
                    else:
                        await conn.execute("""
                            DELETE FROM pebbles_inventory
                            WHERE user_id = $1 AND item_id = $2
                        """, user_id, rk)


# Global singleton instance
pebbles_db = PebblesDBManager()


def _register_pebbles_db_settings():
    try:
        from core.settings_registry import SettingValidationError, register_setting
    except ImportError:
        return

    def _make_db_field_handlers(field_name: str, default_val: Any):
        async def _getter(settings_dict: dict, ctx: dict):
            guild_id = ctx.get("guild_id") or getattr(ctx.get("guild"), "id", None)
            if not guild_id:
                return default_val, False
            try:
                cfg = await pebbles_db.get_guild_config(int(guild_id))
                val = getattr(cfg, field_name, default_val)
                return val, val != default_val
            except Exception:
                return default_val, False

        async def _setter(settings_dict: dict, new_raw: Any, ctx: dict):
            guild_id = ctx.get("guild_id") or getattr(ctx.get("guild"), "id", None)
            if not guild_id:
                raise SettingValidationError(f"Guild context is required to update pebbles.{field_name}.")
            await pebbles_db.update_guild_config(int(guild_id), **{field_name: new_raw})

        return _getter, _setter

    specs = [
        ("gamble_enabled", "Enable or disable Pebbles gambling commands in this server.", "bool", True, {}),
        ("max_rob_percent", "Maximum percentage of a target's wallet that can be stolen in one robbery (1-100).", "int", 50, {"min_value": 1, "max_value": 100}),
        ("transfer_tax_rate", "Tax rate applied to /pebbles pay transfers (0.0 to 0.5).", "float", DEFAULT_TRANSFER_TAX_RATE, {"min_value": 0.0, "max_value": 0.5}),
        ("currency_name", "Display name for the economy currency in this server.", "str", "Pebbles", {"min_length": 1, "max_length": 32}),
        ("work_cooldown_seconds", "Cooldown in seconds between /pebbles work uses (60-86400).", "int", 3600, {"min_value": 60, "max_value": 86400}),
        ("crime_cooldown_seconds", "Cooldown in seconds between /pebbles crime uses (60-86400).", "int", 7200, {"min_value": 60, "max_value": 86400}),
        ("rob_cooldown_seconds", "Cooldown in seconds between /pebbles rob attempts (60-86400).", "int", 7200, {"min_value": 60, "max_value": 86400}),
    ]
    for field, desc, vtype, default, extra in specs:
        g_fn, s_fn = _make_db_field_handlers(field, default)
        register_setting(
            key=f"pebbles.{field}",
            description=desc,
            value_type=vtype,
            default=default,
            getter=g_fn,
            setter=s_fn,
            category="pebbles",
            source="pebbles_db",
            **extra,
        )


_register_pebbles_db_settings()
