"""
Memory - SQLite-backed conversation memory system.

Provides persistent storage for conversation history with per-user isolation,
full-text search via FTS5, and automatic knowledge extraction.

Key Components:
    - Memory: Async conversation memory with batching and cleanup
    - AsyncSQLitePool: Connection pool for async SQLite operations
    - SQLitePool: Synchronous connection pool with idle timeout

Features:
    - Per-user database isolation (memory_{user_id}.db)
    - FTS5 full-text search with BM25 ranking
    - Automatic message cleanup (configurable retention)
    - WAL mode for better concurrency

Usage:
    from myclaw.memory import Memory

    mem = Memory(user_id="default")
    await mem.initialize()

    # Store message
    await mem.add(role="user", content="Hello!")

    # Retrieve history
    history = await mem.get_history(limit=10)

    # Search messages
    results = await mem.search("machine learning")
"""

import sqlite3
import aiosqlite
import json
import logging
import threading
import asyncio
import time
from collections import OrderedDict
from datetime import datetime, timedelta
from pathlib import Path
from contextlib import contextmanager
from typing import List, Optional
from functools import lru_cache

from .defaults import (
    CACHE_TTL_SECONDS,
    CLEANUP_CHUNK_SIZE,
    DEFAULT_BATCH_SIZE,
    DEFAULT_CACHE_SIZE,
    DEFAULT_CLEANUP_DAYS,
    HISTORY_CACHE_TTL_SECONDS,
    VACUUM_INTERVAL,
)

logger = logging.getLogger(__name__)

# ── Configuration Constants ────────────────────────────────────────────────────
MAX_DELEGATION_DEPTH = 10
DEFAULT_HISTORY_LIMIT = 20

# ── Async SQLite Connection Pool (Optimization #1) ─────────────────────────────


class AsyncSQLitePool:
    """True async connection pool for SQLite databases using aiosqlite.

    Maintains multiple connections per database (default: 3) with a
    semaphore-based checkout system to allow concurrent operations to the
    same user's DB without complete serialization. Each event loop owns its
    own locks, semaphores, and connections.

    SECURITY / STABILITY FIX (2026-04-23):
        - Tracks checked-out connections by id(conn) to prevent double-release
          and semaphore drift.
        - release_connection() now requires the connection object to ensure
          the correct semaphore slot is freed.
        - All connections are created with WAL mode and NORMAL synchronous.
    """

    _pool_size: int = 3
    _states: dict[int, "_AsyncPoolState"] = {}

    @classmethod
    def _state(cls) -> "_AsyncPoolState":
        """Return pool data owned by the current event loop."""
        loop = asyncio.get_running_loop()
        state = cls._states.get(id(loop))
        if state is None or state.loop is not loop:
            state = _AsyncPoolState(loop)
            cls._states[id(loop)] = state
        return state

    @classmethod
    async def get_connection(cls, db_path: Path) -> aiosqlite.Connection:
        """Get a pooled async connection (checkout from pool)."""
        key = str(db_path)
        state = cls._state()

        async with state.lock:
            if key not in state.semaphores:
                state.semaphores[key] = asyncio.Semaphore(cls._pool_size)
                state.checked_out[key] = set()
                state.pools[key] = []

        # Acquire semaphore (blocks if all connections are checked out)
        await state.semaphores[key].acquire()

        try:
            async with state.lock:
                pool = state.pools[key]
                checked = state.checked_out[key]

                # Return an existing free connection if available
                for conn in pool:
                    if id(conn) not in checked:
                        checked.add(id(conn))
                        return conn

                # No available connection and semaphore allows us -
                # create a new one (up to pool_size)
                if len(pool) < cls._pool_size:
                    conn = await aiosqlite.connect(db_path, check_same_thread=False)
                    await conn.execute("PRAGMA journal_mode=WAL")
                    await conn.execute("PRAGMA synchronous=NORMAL")
                    pool.append(conn)
                    checked.add(id(conn))
                    return conn

                # Invariant violation: the semaphore guarantees that when we get
                # here at least one connection must be free or creatable. Returning
                # an already-checked-out connection (the previous behavior) silently
                # corrupts callers. Raise instead so the bug is observable.
                raise RuntimeError(
                    f"AsyncSQLitePool invariant violated for {key}: "
                    f"semaphore acquired but no free connection available "
                    f"(pool={len(pool)}, checked_out={len(checked)})"
                )
        except Exception:
            # Release semaphore on error so other waiters can proceed
            state.semaphores[key].release()
            raise

    @classmethod
    async def release_connection(cls, db_path: Path, conn: aiosqlite.Connection):
        """Release a connection back to the pool (checkin).

        Args:
            db_path: Path to the database file.
            conn: The connection object that was checked out.
        """
        key = str(db_path)
        state = cls._state()
        async with state.lock:
            checked = state.checked_out.get(key, set())
            if id(conn) not in checked:
                return
            checked.remove(id(conn))
            # Only release semaphore if we actually had it checked out
            if key in state.semaphores:
                state.semaphores[key].release()

    @classmethod
    async def close_all(cls):
        """Close pools from every loop without sharing their asyncio locks."""
        current_loop = asyncio.get_running_loop()
        states = list(cls._states.values())
        for state in states:
            if state.loop is current_loop:
                await cls._close_state(state, lock=True)
            elif state.loop.is_running():
                future = asyncio.run_coroutine_threadsafe(cls._close_state(state, lock=True), state.loop)
                await asyncio.wrap_future(future)
            else:
                await cls._close_state(state, lock=False)
            cls._states.pop(id(state.loop), None)

    @classmethod
    async def _close_state(cls, state: "_AsyncPoolState", lock: bool) -> None:
        if lock:
            async with state.lock:
                await cls._close_state_connections(state)
        else:
            await cls._close_state_connections(state)

    @staticmethod
    async def _close_state_connections(state: "_AsyncPoolState") -> None:
        for conn_list in state.pools.values():
            for conn in conn_list:
                try:
                    await conn.close()
                except Exception as exc:
                    logger.warning("Could not close pooled SQLite connection: %s", exc)
        state.pools.clear()
        state.checked_out.clear()
        state.semaphores.clear()


class _AsyncPoolState:
    def __init__(self, loop: asyncio.AbstractEventLoop):
        self.loop = loop
        self.lock = asyncio.Lock()
        self.pools: dict[str, list[aiosqlite.Connection]] = {}
        self.checked_out: dict[str, set[int]] = {}
        self.semaphores: dict[str, asyncio.Semaphore] = {}


# ── Sync SQLite Connection Pool (legacy, for backwards compatibility) ─────────


class SQLitePool:
    """Simple connection pool for SQLite databases with idle timeout."""

    _pools: dict[str, sqlite3.Connection] = {}
    _locks: dict[str, threading.Lock] = {}
    _refcounts: dict[str, int] = {}
    _last_used: dict[str, float] = {}
    _pool_lock = threading.Lock()
    IDLE_TIMEOUT = 300  # 5 minutes

    @classmethod
    def get_connection(cls, db_path: Path) -> sqlite3.Connection:
        """Get or create a pooled connection."""
        key = str(db_path)

        with cls._pool_lock:
            if key not in cls._locks:
                cls._locks[key] = threading.Lock()
                cls._refcounts[key] = 0

        # Use lock for this specific DB
        cls._locks[key].acquire()

        if key not in cls._pools:
            conn = sqlite3.connect(db_path, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")  # Enable WAL for better concurrency
            conn.execute("PRAGMA synchronous=NORMAL")  # Balance safety/speed
            cls._pools[key] = conn

        with cls._pool_lock:
            cls._refcounts[key] += 1
            cls._last_used[key] = time.time()

        return cls._pools[key]

    @classmethod
    def release_connection(cls, db_path: Path):
        """Release a connection back to the pool."""
        key = str(db_path)
        with cls._pool_lock:
            cls._refcounts[key] -= 1
            if cls._refcounts[key] <= 0:
                cls._last_used[key] = time.time()

        if key in cls._locks:
            cls._locks[key].release()

    @classmethod
    def close_all(cls):
        """Close all pooled connections."""
        with cls._pool_lock:
            for conn in cls._pools.values():
                try:
                    conn.close()
                except Exception:
                    pass
            cls._pools.clear()
            cls._refcounts.clear()
            cls._last_used.clear()

    @classmethod
    def cleanup_idle(cls):
        """Close connections idle for longer than IDLE_TIMEOUT."""
        now = time.time()
        with cls._pool_lock:
            idle_keys = [
                key
                for key, last in cls._last_used.items()
                if cls._refcounts.get(key, 0) <= 0 and (now - last) > cls.IDLE_TIMEOUT
            ]
            for key in idle_keys:
                try:
                    cls._pools[key].close()
                except Exception:
                    pass
                cls._pools.pop(key, None)
                cls._refcounts.pop(key, None)
                cls._last_used.pop(key, None)
                cls._locks.pop(key, None)


async def cleanup_on_shutdown():
    """Call this on application shutdown to clean up resources."""
    await AsyncSQLitePool.close_all()
    logger.info("Async memory pool shutdown complete")


class Memory:
    """Async SQLite-backed conversation memory with per-user isolation."""

    _cleanup_count: int = 0

    def __init__(
        self,
        user_id: Optional[str] = None,
        auto_cleanup_days: int = DEFAULT_CLEANUP_DAYS,
        auto_cleanup_enabled: bool = True,
    ):
        # Sprint 11: derive the effective user_id from tenancy context when
        # the caller didn't pass one. ``effective_user_id`` returns
        # ``"default"`` when nothing is bound, preserving the historical
        # single-user behavior; multi-tenant deployments get per-tenant
        # isolation for free as long as their middleware binds a UserContext.
        from .tenancy import effective_user_id
        resolved_user_id = effective_user_id(user_id)
        self.user_id = resolved_user_id
        db_path = Path.home() / ".myclaw" / f"memory_{resolved_user_id}.db"
        self.db = db_path
        self.db.parent.mkdir(parents=True, exist_ok=True)
        self.auto_cleanup_days = auto_cleanup_days
        self.auto_cleanup_enabled = auto_cleanup_enabled
        self.cleanup_count = 0
        self.vacuum_interval = VACUUM_INTERVAL
        self._history_cache: OrderedDict[int, tuple[float, list[dict]]] = OrderedDict()
        self._cache_max_size = DEFAULT_CACHE_SIZE
        self._history_cache_ttl = HISTORY_CACHE_TTL_SECONDS
        self._pending_messages = []
        self._batch_size = DEFAULT_BATCH_SIZE
        self._batch_timeout = CACHE_TTL_SECONDS
        self._last_flush = datetime.now()
        self._cleanup_chunk_size = CLEANUP_CHUNK_SIZE
        self.conn: Optional[aiosqlite.Connection] = None
        self._initialized = False
        self._schema_initialized = False
        self._cleanup_task: Optional[asyncio.Task] = None
        self._last_used = time.monotonic()

    async def initialize(self):
        """Initialize async connection and schema. Call before using other methods."""
        if self._initialized and self.conn is not None:
            self._last_used = time.monotonic()
            return
        self.conn = await AsyncSQLitePool.get_connection(self.db)
        self._last_used = time.monotonic()

        if not self._schema_initialized:
            await self.conn.execute("""CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY,
                role TEXT,
                content TEXT,
                timestamp TEXT
            )""")
            await self.conn.execute("CREATE INDEX IF NOT EXISTS idx_timestamp ON messages(timestamp)")
            # Composite index for queries that filter by role then sort by time
            # (common shape: "last N messages from `user`/`assistant`/`tool`").
            # Without this the planner falls back to a full table scan and a
            # filesort. Matters once a single user has thousands of messages.
            await self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_role_timestamp ON messages(role, timestamp)"
            )
            await self.conn.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
                content,
                content=messages,
                content_rowid=id
            )""")
            await self.conn.execute("""CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
                INSERT INTO messages_fts(rowid, content) VALUES (new.id, new.content);
            END""")
            await self.conn.execute("""CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
                INSERT INTO messages_fts(messages_fts, rowid, content) VALUES('delete', old.id, old.content);
            END""")
            await self.conn.execute("""CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE ON messages BEGIN
                INSERT INTO messages_fts(messages_fts, rowid, content) VALUES('delete', old.id, old.content);
                INSERT INTO messages_fts(rowid, content) VALUES (new.id, new.content);
            END""")
            await self.conn.commit()
            self._schema_initialized = True
            self._initialized = True
            if self.auto_cleanup_enabled:
                has_rows = await (await self.conn.execute("SELECT 1 FROM messages LIMIT 1")).fetchone()
                if has_rows is not None:
                    self._cleanup_task = asyncio.create_task(self._run_initial_cleanup())
        else:
            self._initialized = True

    async def _run_initial_cleanup(self) -> None:
        """Run initial retention cleanup off the initialize() critical path."""
        try:
            if self._initialized and self.conn is not None:
                await self.cleanup(self.auto_cleanup_days)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.debug(f"Background initial cleanup skipped: {e}")

    async def __aenter__(self):
        await self.initialize()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.close()

    async def release_connection(self) -> None:
        """Flush pending messages and return the pooled connection without losing schema state."""
        if self._cleanup_task is not None and not self._cleanup_task.done():
            self._cleanup_task.cancel()
            try:
                await self._cleanup_task
            except asyncio.CancelledError:
                pass
            self._cleanup_task = None
        await self.flush()
        if self.conn is not None:
            try:
                await AsyncSQLitePool.release_connection(self.db, self.conn)
                logger.info(f"Async database connection released: {self.db.name}")
            except Exception as e:
                logger.error(f"Error releasing database connection: {e}")
            self.conn = None
        self._initialized = False

    async def release_if_idle(self, max_idle_seconds: float) -> bool:
        """Release the pooled connection if idle for at least ``max_idle_seconds``."""
        if self.conn is None:
            return False
        if (time.monotonic() - self._last_used) < max_idle_seconds:
            return False
        await self.release_connection()
        return True

    async def close(self):
        """Close the database connection."""
        await self.release_connection()

    async def flush(self) -> int:
        """Flush any pending messages to the database."""
        if not self._pending_messages:
            return 0

        try:
            await self.conn.executemany(
                "INSERT INTO messages (role, content, timestamp) VALUES (?, ?, ?)",
                self._pending_messages,
            )
            await self.conn.commit()

            count = len(self._pending_messages)
            self._pending_messages = []
            self._last_flush = datetime.now()
            self._history_cache.clear()

            logger.info(f"Flushed {count} messages to database")
            return count
        except Exception as e:
            logger.error(f"Error flushing messages: {e}")
            return 0

    async def add(self, role: str, content: str):
        """Add a message to the conversation history (with batching)."""
        if not self._initialized:
            await self.initialize()
        self._last_used = time.monotonic()

        self._pending_messages.append((role, content, datetime.now().isoformat()))

        should_flush = (
            len(self._pending_messages) >= self._batch_size
            or (datetime.now() - self._last_flush).total_seconds() >= self._batch_timeout
        )

        if should_flush:
            await self.flush()

    async def get_history(
        self, limit: int = DEFAULT_HISTORY_LIMIT, columns: Optional[List[str]] = None
    ) -> list:
        """Get the last N messages in chronological order, efficiently with LRU+TTL caching."""
        if not self._initialized:
            await self.initialize()
        self._last_used = time.monotonic()

        # Messages buffered by add() are not in the DB yet; without this the
        # most recent turns (up to batch_size) were missing from the history.
        if self._pending_messages:
            await self.flush()

        is_default_columns = columns is None or columns == ["role", "content"]
        cache_key = limit
        if is_default_columns and self._history_cache_ttl > 0:
            cached = self._history_cache.get(cache_key)
            if cached is not None:
                cached_at, cached_rows = cached
                if (time.monotonic() - cached_at) < self._history_cache_ttl:
                    self._history_cache.move_to_end(cache_key)
                    return list(cached_rows)
                del self._history_cache[cache_key]

        try:
            if columns is None:
                columns = ["role", "content"]
            allowed_columns = {"id", "role", "content", "timestamp"}
            if not set(columns).issubset(allowed_columns):
                raise ValueError(f"Invalid column(s). Allowed columns are: {allowed_columns}")

            inner_columns = list(dict.fromkeys(columns + ["id"]))
            inner_select = ", ".join(inner_columns)
            outer_select = ", ".join(columns)
            query = f"""
                SELECT {outer_select} 
                FROM (
                    SELECT {inner_select} 
                    FROM messages 
                    ORDER BY id DESC 
                    LIMIT ?
                ) 
                ORDER BY id ASC
            """
            cur = await self.conn.execute(query, (limit,))
            rows = await cur.fetchall()

            if is_default_columns:
                result = [{"role": r, "content": c} for r, c in rows]
            else:
                result = [dict(zip(columns, row)) for row in rows]

            if is_default_columns and self._history_cache_ttl > 0 and self._cache_max_size > 0:
                while len(self._history_cache) >= self._cache_max_size:
                    self._history_cache.popitem(last=False)
                self._history_cache[cache_key] = (time.monotonic(), result)

            return list(result) if is_default_columns else result

        except Exception as e:
            logger.error(f"Error getting history: {e}")
            return []

    async def cleanup(self, days: int = None) -> int:
        """Delete messages older than specified days in chunks."""
        if not self._initialized:
            await self.initialize()
        if (
            self._cleanup_task is not None
            and not self._cleanup_task.done()
            and asyncio.current_task() is not self._cleanup_task
        ):
            self._cleanup_task.cancel()
            try:
                await self._cleanup_task
            except asyncio.CancelledError:
                pass
            self._cleanup_task = None
        self._last_used = time.monotonic()

        if days is None:
            days = self.auto_cleanup_days

        total_deleted = 0

        try:
            cutoff = datetime.now() - timedelta(days=days)

            while True:
                # QUALITY FIX (2026-04-23): Standard SQLite does not support
                # DELETE ... LIMIT. Use rowid subquery instead.
                cursor = await self.conn.execute(
                    "DELETE FROM messages WHERE rowid IN ("
                    "SELECT rowid FROM messages WHERE timestamp < ? LIMIT ?)",
                    (cutoff.isoformat(), self._cleanup_chunk_size),
                )
                await self.conn.commit()
                deleted = cursor.rowcount

                if deleted == 0:
                    break

                total_deleted += deleted
                logger.debug(f"Cleaned up chunk of {deleted} messages (total: {total_deleted})")

            if total_deleted > 0:
                self.cleanup_count += 1
                if self.cleanup_count >= self.vacuum_interval:
                    await self.conn.execute("VACUUM")
                    self.cleanup_count = 0
                    logger.info(f"VACUUM performed after {self.vacuum_interval} cleanups")

                self._history_cache.clear()
                logger.info(f"Cleaned up {total_deleted} old messages")

            return total_deleted

        except Exception as e:
            logger.error(f"Error during cleanup: {e}")
            return total_deleted

    async def clear(self) -> int:
        """Delete every stored message for this user. Returns rows removed."""
        if not self._initialized:
            await self.initialize()
        self._pending_messages = []
        self._history_cache.clear()
        cur = await self.conn.execute("DELETE FROM messages")
        await self.conn.commit()
        return cur.rowcount if cur.rowcount is not None else 0

    async def get_stats(self) -> dict:
        """Get memory statistics."""
        if not self._initialized:
            await self.initialize()
        try:
            cur = await self.conn.execute(
                "SELECT COUNT(*), MIN(timestamp), MAX(timestamp) FROM messages"
            )
            count, oldest, newest = await cur.fetchone()
            return {"total_messages": count, "oldest_message": oldest, "newest_message": newest}
        except Exception as e:
            logger.error(f"Error getting stats: {e}")
            return {"error": str(e)}

    # 2026-10-23 (KB phase 0): removed extract_knowledge_candidates() and
    # save_extracted_knowledge() — never called anywhere, and broken
    # (``async for`` over ``fetchall()`` always failed). Knowledge is extracted
    # by myclaw.knowledge.extract / the agent's auto-extraction instead.

    async def search(self, query: str, limit: int = 20, boost_recent: bool = True) -> list:
        """Search messages using full-text search with intelligent query processing."""
        if not self._initialized:
            await self.initialize()
        self._last_used = time.monotonic()

        try:
            # Fixed 2026-10-13 (v0.7.1): text such as "write: x" or "a-b" was
            # read as FTS5 syntax (column filters / operators) and failed.
            # Every word is now quoted; short queries also match word prefixes.
            from .knowledge.db import sanitize_fts_query
            processed_query = sanitize_fts_query(query)
            if processed_query == "*":
                return []
            terms = processed_query.split(" ")
            if len(terms) <= 3:
                processed_query = " ".join(t if t.endswith("*") else t + "*" for t in terms)

            if boost_recent:
                sql = """
                    SELECT m.role, m.content, m.timestamp,
                           bm25(messages_fts) as score,
                           CAST(m.id as real) / 1000000 as recency_score
                    FROM messages m
                    JOIN messages_fts fts ON m.id = fts.rowid
                    WHERE messages_fts MATCH ?
                    ORDER BY bm25(messages_fts) + (recency_score * 0.1) DESC
                    LIMIT ?
                """
            else:
                sql = """
                    SELECT m.role, m.content, m.timestamp
                    FROM messages m
                    JOIN messages_fts fts ON m.id = fts.rowid
                    WHERE messages_fts MATCH ?
                    ORDER BY rank
                    LIMIT ?
                """

            cur = await self.conn.execute(sql, (processed_query, limit))
            rows = await cur.fetchall()

            if boost_recent:
                return [
                    {"role": r, "content": c, "timestamp": t, "score": s} for r, c, t, s, _ in rows
                ]
            else:
                return [{"role": r, "content": c, "timestamp": t} for r, c, t in rows]

        except Exception as e:
            logger.error(f"Error searching: {e}")
            return []


# ── Public API surface ───────────────────────────────────────────────
# Listing __all__ explicitly so `from this_module import *` doesn't leak
# internal helpers (e.g. _profile_cache, _LAST_ACTIVE_TIME). Names that
# aren't here are still importable by direct attribute access — they
# just don't participate in star imports.
__all__ = ['Memory', 'AsyncSQLitePool']
