import pytest
import asyncio
import os
from pathlib import Path
from myclaw.memory import Memory, AsyncSQLitePool


@pytest.fixture
def memory(tmp_path):
    import unittest.mock

    with unittest.mock.patch("pathlib.Path.home", return_value=tmp_path):
        mem = Memory(user_id="test_user")
        yield mem
        asyncio.get_event_loop().run_until_complete(mem.close())


# ── AsyncSQLitePool Tests ───────────────────────────────────────────────────


@pytest.fixture(autouse=True)
async def reset_pool():
    """Reset the pool singleton state before each test."""
    await AsyncSQLitePool.close_all()
    AsyncSQLitePool._states.clear()


@pytest.mark.asyncio
async def test_pool_checkout_release(tmp_path):
    """Pool should checkout and release connections correctly."""
    db_path = tmp_path / "pool.db"
    conn = await AsyncSQLitePool.get_connection(db_path)
    assert conn is not None
    cursor = await conn.execute("SELECT 42")
    row = await cursor.fetchone()
    assert row[0] == 42
    await AsyncSQLitePool.release_connection(db_path, conn)
    await AsyncSQLitePool.close_all()


@pytest.mark.asyncio
async def test_pool_concurrent_access(tmp_path):
    """Multiple concurrent workers should share pool safely."""
    db_path = tmp_path / "pool_concurrent.db"

    async def worker(n):
        conn = await AsyncSQLitePool.get_connection(db_path)
        await asyncio.sleep(0.01)
        await conn.execute(f"CREATE TABLE IF NOT EXISTS t{n} (id INTEGER)")
        await AsyncSQLitePool.release_connection(db_path, conn)
        return n

    results = await asyncio.gather(*[worker(i) for i in range(8)])
    assert sorted(results) == list(range(8))
    await AsyncSQLitePool.close_all()


@pytest.mark.asyncio
async def test_pool_exhaustion_and_reuse(tmp_path):
    """Pool should reuse connections when all are checked out."""
    db_path = tmp_path / "pool_exhaust.db"
    AsyncSQLitePool._pool_size = 2

    # Acquire 2 connections (max pool size)
    c1 = await AsyncSQLitePool.get_connection(db_path)
    c2 = await AsyncSQLitePool.get_connection(db_path)

    # Release one and acquire again — should reuse the same connection
    await AsyncSQLitePool.release_connection(db_path, c1)
    c3 = await AsyncSQLitePool.get_connection(db_path)

    # c3 should reuse c1's connection object
    assert id(c3) == id(c1)

    await AsyncSQLitePool.release_connection(db_path, c2)
    await AsyncSQLitePool.release_connection(db_path, c3)
    await AsyncSQLitePool.close_all()


@pytest.mark.asyncio
async def test_pool_state_is_isolated_by_event_loop(tmp_path):
    db_path = tmp_path / "pool_loop.db"
    first = await AsyncSQLitePool.get_connection(db_path)

    def use_another_loop():
        async def open_and_release():
            conn = await AsyncSQLitePool.get_connection(db_path)
            await AsyncSQLitePool.release_connection(db_path, conn)
            return conn
        return asyncio.run(open_and_release())

    second = await asyncio.to_thread(use_another_loop)

    assert second is not first
    assert len(AsyncSQLitePool._states) == 2
    await AsyncSQLitePool.release_connection(db_path, first)
    await AsyncSQLitePool.close_all()
    assert not AsyncSQLitePool._states


@pytest.mark.asyncio
async def test_memory_initialization(memory):
    await memory.initialize()
    assert memory.conn is not None
    assert memory.auto_cleanup_days == 30


@pytest.mark.asyncio
async def test_add_and_get_history(memory):
    await memory.initialize()
    await memory.add("user", "Hello World")
    await memory.add("assistant", "Hi there!")

    history = await memory.get_history()
    assert len(history) == 2
    assert history[0]["role"] == "user"
    assert history[0]["content"] == "Hello World"
    assert history[1]["role"] == "assistant"
    assert history[1]["content"] == "Hi there!"


@pytest.mark.asyncio
async def test_cleanup_old_messages(memory):
    await memory.initialize()

    old_time = "2000-01-01T00:00:00.000000"
    await memory.conn.execute(
        "INSERT INTO messages (role, content, timestamp) VALUES (?, ?, ?)",
        ("user", "Old message", old_time),
    )
    await memory.conn.commit()

    new_time = "2099-01-01T00:00:00.000000"
    await memory.conn.execute(
        "INSERT INTO messages (role, content, timestamp) VALUES (?, ?, ?)",
        ("user", "New message", new_time),
    )
    await memory.conn.commit()

    deleted = await memory.cleanup(30)
    assert deleted >= 1

    history = await memory.get_history()
    assert len(history) == 1
    assert history[0]["content"] == "New message"


@pytest.mark.asyncio
async def test_pool_double_release_does_not_over_release_semaphore(tmp_path):
    """Releasing the same connection twice must not inflate the pool semaphore."""
    db_path = tmp_path / "pool_double_release.db"
    AsyncSQLitePool._pool_size = 1
    conn = await AsyncSQLitePool.get_connection(db_path)
    await AsyncSQLitePool.release_connection(db_path, conn)
    await AsyncSQLitePool.release_connection(db_path, conn)  # no-op

    c1 = await AsyncSQLitePool.get_connection(db_path)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(AsyncSQLitePool.get_connection(db_path), timeout=0.05)

    await AsyncSQLitePool.release_connection(db_path, c1)
    await AsyncSQLitePool.close_all()


@pytest.mark.asyncio
async def test_history_cache_lru_and_ttl(memory, monkeypatch):
    """History cache evicts LRU entries and expires entries after TTL."""
    import myclaw.memory as mem_mod

    now = [100.0]
    monkeypatch.setattr(mem_mod.time, "monotonic", lambda: now[0])

    await memory.initialize()
    memory._cache_max_size = 2
    memory._history_cache_ttl = 5.0
    await memory.add("user", "m1")
    await memory.add("assistant", "m2")

    h1 = await memory.get_history(limit=1)
    h2 = await memory.get_history(limit=2)
    assert len(h1) == 1 and len(h2) == 2

    # Touch limit=1 so limit=2 becomes LRU, then insert limit=3
    await memory.get_history(limit=1)
    await memory.get_history(limit=3)
    assert set(memory._history_cache.keys()) == {1, 3}

    # Advance past TTL and ensure cache misses and refreshes
    now[0] += 6.0
    await memory.conn.execute(
        "INSERT INTO messages (role, content, timestamp) VALUES (?, ?, ?)",
        ("user", "m3", "2099-01-01T00:00:00"),
    )
    await memory.conn.commit()
    refreshed = await memory.get_history(limit=1)
    assert refreshed == [{"role": "user", "content": "m3"}]


@pytest.mark.asyncio
async def test_memory_release_if_idle_and_reacquire(memory, monkeypatch):
    """Idle Memory releases its pooled connection and re-acquires transparently."""
    import myclaw.memory as mem_mod

    now = [200.0]
    monkeypatch.setattr(mem_mod.time, "monotonic", lambda: now[0])

    await memory.initialize()
    await memory.add("user", "hello")
    assert memory.conn is not None
    assert await memory.release_if_idle(10.0) is False

    now[0] += 15.0
    assert await memory.release_if_idle(10.0) is True
    assert memory.conn is None

    # Next operation re-acquires transparently and sees flushed message
    history = await memory.get_history()
    assert memory.conn is not None
    assert history == [{"role": "user", "content": "hello"}]

