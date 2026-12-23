"""Revisioned, persistent cache for the Knowledge overview.

The Markdown files remain authoritative.  SQLite triggers only mark the
derived overview as stale; the cached JSON is never used as source data.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .health import db_path

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
REFRESH_DEBOUNCE_SECONDS = 3.0
DYNAMIC_TTL_SECONDS = 60.0


def ensure_schema(conn: sqlite3.Connection, base: str) -> None:
    """Create revision, counter and snapshot tables, then install invalidation triggers."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS knowledge_overview_state (
            base TEXT PRIMARY KEY,
            revision INTEGER NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute(
        "INSERT OR IGNORE INTO knowledge_overview_state(base) VALUES (?)",
        (base,),
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS knowledge_overview_cache (
            base TEXT PRIMARY KEY,
            revision INTEGER NOT NULL,
            schema_version INTEGER NOT NULL,
            generated_at REAL NOT NULL,
            generation_ms REAL NOT NULL DEFAULT 0,
            payload TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'ready'
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS knowledge_overview_counters (
            base TEXT PRIMARY KEY,
            notes INTEGER NOT NULL DEFAULT 0,
            facts INTEGER NOT NULL DEFAULT 0,
            links INTEGER NOT NULL DEFAULT 0,
            pending_links INTEGER NOT NULL DEFAULT 0,
            conflicts INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    inserted = conn.execute(
        "INSERT OR IGNORE INTO knowledge_overview_counters(base) VALUES (?)",
        (base,),
    ).rowcount
    if inserted:
        # A new counter row is initialized once. Normal changes are maintained
        # by triggers, so opening KnowledgeDB does not recount a large base.
        notes = (
            conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
            if _has_table(conn, "entities")
            else 0
        )
        facts = (
            conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0]
            if _has_table(conn, "observations")
            else 0
        )
        links = (
            conn.execute("SELECT COUNT(*) FROM relations").fetchone()[0]
            if _has_table(conn, "relations")
            else 0
        )
        pending = (
            conn.execute("SELECT COUNT(*) FROM pending_relations").fetchone()[0]
            if _has_table(conn, "pending_relations")
            else 0
        )
        conflicts = (
            conn.execute("SELECT COUNT(*) FROM conflicts WHERE status = 'open'").fetchone()[0]
            if _has_table(conn, "conflicts")
            else 0
        )
        conn.execute(
            """
            UPDATE knowledge_overview_counters
            SET notes = ?, facts = ?, links = ?, pending_links = ?, conflicts = ?
            WHERE base = ?
            """,
            (notes, facts, links, pending, conflicts, base),
        )

    for table, on_update in (
        ("entities", True),
        ("observations", True),
        ("relations", True),
        ("pending_relations", True),
        ("conflicts", True),
        ("note_embed_state", True),
    ):
        if not _has_table(conn, table):
            continue
        for operation in ("INSERT", "DELETE") + (("UPDATE",) if on_update else ()):
            conn.execute(
                f"""
                CREATE TRIGGER IF NOT EXISTS knowledge_overview_revision_{table}_{operation.lower()}
                AFTER {operation} ON {table}
                BEGIN
                    UPDATE knowledge_overview_state
                    SET revision = revision + 1,
                        updated_at = CAST(strftime('%s', 'now') AS INTEGER)
                    WHERE base = {sqlite_quoted(base)};
                END
                """
            )

    # These exact aggregate counters cover the hot toolbar totals and avoid a
    # full COUNT query before the materialized overview job has caught up.
    _counter_trigger(conn, "entities", "INSERT", "notes + 1")
    _counter_trigger(conn, "entities", "DELETE", "notes - 1")
    _counter_trigger(conn, "observations", "INSERT", "facts + 1")
    _counter_trigger(conn, "observations", "DELETE", "facts - 1")
    _counter_trigger(conn, "relations", "INSERT", "links + 1")
    _counter_trigger(conn, "relations", "DELETE", "links - 1")
    _counter_trigger(conn, "pending_relations", "INSERT", "pending_links + 1")
    _counter_trigger(conn, "pending_relations", "DELETE", "pending_links - 1")
    if _has_table(conn, "conflicts"):
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS knowledge_overview_counter_conflicts_insert
            AFTER INSERT ON conflicts
            WHEN new.status = 'open'
            BEGIN
                UPDATE knowledge_overview_counters SET conflicts = conflicts + 1;
            END
            """
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS knowledge_overview_counter_conflicts_delete
            AFTER DELETE ON conflicts
            WHEN old.status = 'open'
            BEGIN
                UPDATE knowledge_overview_counters SET conflicts = conflicts - 1;
            END
            """
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS knowledge_overview_counter_conflicts_update
            AFTER UPDATE OF status ON conflicts
            WHEN old.status != new.status
            BEGIN
                UPDATE knowledge_overview_counters
                SET conflicts = conflicts
                    + CASE WHEN new.status = 'open' THEN 1 ELSE 0 END
                    - CASE WHEN old.status = 'open' THEN 1 ELSE 0 END;
            END
            """
        )


def sqlite_quoted(value: str) -> str:
    """Quote a trusted SQLite string literal used while creating triggers."""
    return "'" + value.replace("'", "''") + "'"


def _has_table(conn: sqlite3.Connection, table: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        is not None
    )


def _counter_trigger(
    conn: sqlite3.Connection, table: str, operation: str, expression: str
) -> None:
    if not _has_table(conn, table):
        return
    column = {
        ("entities", "notes"): "notes",
        ("observations", "facts"): "facts",
        ("relations", "links"): "links",
        ("pending_relations", "pending_links"): "pending_links",
    }.get((table, expression.split()[0]))
    if column is None:
        column = expression.split()[0]
    conn.execute(
        f"""
        CREATE TRIGGER IF NOT EXISTS knowledge_overview_counter_{table}_{operation.lower()}
        AFTER {operation} ON {table}
        BEGIN
            UPDATE knowledge_overview_counters SET {column} = {expression};
        END
        """
    )


def current_revision(base: str, path: Path | None = None) -> int:
    """Read the materialized-overview revision without initializing the index."""
    path = path or db_path(base)
    if not path.is_file():
        return 0
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=3)
    con.row_factory = sqlite3.Row
    try:
        if not _has_table(con, "knowledge_overview_state"):
            return 0
        row = con.execute(
            "SELECT revision FROM knowledge_overview_state WHERE base = ?",
            (base,),
        ).fetchone()
        return int(row["revision"]) if row else 0
    except sqlite3.Error:
        return 0
    finally:
        con.close()


def counters(base: str) -> dict[str, int]:
    path = db_path(base)
    if not path.is_file():
        return {"notes": 0, "facts": 0, "links": 0, "pending_links": 0, "conflicts": 0}
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=3)
    con.row_factory = sqlite3.Row
    try:
        if not _has_table(con, "knowledge_overview_counters"):
            # First startup of an older database has no materialized counters.
            # These five indexed COUNTs are still bounded and are far cheaper
            # than rebuilding topology, growth and attention statistics.
            return {
                "notes": con.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
                if _has_table(con, "entities") else 0,
                "facts": con.execute("SELECT COUNT(*) FROM observations").fetchone()[0]
                if _has_table(con, "observations") else 0,
                "links": con.execute("SELECT COUNT(*) FROM relations").fetchone()[0]
                if _has_table(con, "relations") else 0,
                "pending_links": con.execute("SELECT COUNT(*) FROM pending_relations").fetchone()[0]
                if _has_table(con, "pending_relations") else 0,
                "conflicts": con.execute(
                    "SELECT COUNT(*) FROM conflicts WHERE status = 'open'"
                ).fetchone()[0] if _has_table(con, "conflicts") else 0,
            }
        row = con.execute(
            "SELECT notes, facts, links, pending_links, conflicts "
            "FROM knowledge_overview_counters WHERE base = ?",
            (base,),
        ).fetchone()
        if row is None:
            return {"notes": 0, "facts": 0, "links": 0, "pending_links": 0, "conflicts": 0}
        return {key: int(row[key]) for key in row.keys()}
    except sqlite3.Error:
        return {"notes": 0, "facts": 0, "links": 0, "pending_links": 0, "conflicts": 0}
    finally:
        con.close()


def _fast_payload(base: str) -> dict[str, Any]:
    from .overview import empty_overview

    totals = counters(base)
    result = empty_overview(base)
    result["totals"].update(
        notes=totals["notes"],
        facts=totals["facts"],
        links=totals["links"],
    )
    result["attention"] = [
        {
            "id": "missing",
            "label": "Linked notes that do not exist",
            "count": totals["pending_links"],
            "share": round(
                totals["pending_links"] / max(1, totals["notes"]),
                3,
            ),
            "examples": [],
            "hint": "Create the missing note or remove the link.",
        },
        {
            "id": "conflicts",
            "label": "Open conflicts (contradicting facts)",
            "count": totals["conflicts"],
            "share": round(totals["conflicts"] / max(1, totals["notes"]), 3),
            "examples": [],
            "hint": "Resolve them in the note's side panel.",
        },
    ]
    return result


def _read_snapshot(base: str) -> dict[str, Any] | None:
    path = db_path(base)
    if not path.is_file():
        return None
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=3)
    con.row_factory = sqlite3.Row
    try:
        if not _has_table(con, "knowledge_overview_cache"):
            return None
        row = con.execute(
            """
            SELECT revision, schema_version, generated_at, generation_ms, payload, status
            FROM knowledge_overview_cache WHERE base = ?
            """,
            (base,),
        ).fetchone()
        if row is None or int(row["schema_version"]) != SCHEMA_VERSION:
            return None
        payload = json.loads(row["payload"])
        if not isinstance(payload, dict):
            return None
        payload["cached_revision"] = int(row["revision"])
        payload["snapshot_status"] = row["status"]
        payload["snapshot_generated_at"] = float(row["generated_at"])
        payload["generation_ms"] = float(row["generation_ms"])
        return payload
    except (sqlite3.Error, json.JSONDecodeError, TypeError, ValueError):
        logger.warning("Knowledge: overview snapshot for %s is unreadable", base, exc_info=True)
        return None
    finally:
        con.close()


@dataclass
class _RefreshJob:
    thread: threading.Thread
    due: float
    force: bool = False


_jobs_lock = threading.Lock()
_jobs: dict[str, _RefreshJob] = {}


def _is_running(base: str) -> bool:
    with _jobs_lock:
        job = _jobs.get(base)
        return bool(job and job.thread.is_alive())


def get_overview(
    base: str,
    *,
    section: str = "full",
    known_revision: int | None = None,
) -> tuple[dict[str, Any], bool]:
    """Return a snapshot immediately and queue refresh if it is stale.

    The boolean is True when ``known_revision`` still names a fresh snapshot
    and the caller can reuse its browser copy.
    """
    revision = current_revision(base)
    payload = _read_snapshot(base)
    now = time.time()
    fresh = False
    if payload is not None:
        cached_revision = int(payload.get("cached_revision") or 0)
        generated_at = float(payload.get("snapshot_generated_at") or 0)
        revision_fresh = cached_revision == revision
        dynamic_fresh = now - generated_at <= DYNAMIC_TTL_SECONDS
        fresh = revision_fresh and dynamic_fresh
    else:
        payload = _fast_payload(base)
        payload.update(
            cached_revision=0,
            snapshot_generated_at=now,
            generation_ms=0.0,
        )

    running = _is_running(base)
    if not fresh:
        schedule_refresh(base)
        running = _is_running(base)
    payload.update(
        revision=revision,
        schema_version=SCHEMA_VERSION,
        cache_status=(
            "refreshing"
            if running
            else "fresh"
            if fresh
            else "stale"
            if payload.get("cached_revision")
            else "cold"
        ),
        next_refresh_at=time.time() + (
            DYNAMIC_TTL_SECONDS
            if fresh
            else REFRESH_DEBOUNCE_SECONDS
        ),
    )
    payload["stale"] = not fresh
    if known_revision is not None and fresh and not running and known_revision == revision:
        return {}, True
    return _section(payload, section), False


def _section(payload: dict[str, Any], section: str) -> dict[str, Any]:
    if section == "full":
        return payload
    common = {
        key: payload.get(key)
        for key in (
            "base",
            "computed_at",
            "error",
            "revision",
            "cached_revision",
            "schema_version",
            "cache_status",
            "stale",
            "generation_ms",
            "next_refresh_at",
            "snapshot_generated_at",
        )
    }
    if section == "analytics":
        return {
            **common,
            "growth": payload.get("growth", []),
            "groups": payload.get("groups", {}),
            "attention": payload.get("attention", []),
        }
    return {
        **common,
        "totals": payload.get("totals", {}),
        "change": payload.get("change", {}),
        "groups": {
            "count": payload.get("groups", {}).get("count", 0),
            "largest": payload.get("groups", {}).get("largest", 0),
        },
        "usage": payload.get("usage", {}),
        "cache": payload.get("cache", {}),
        "embeddings": payload.get("embeddings"),
        "tags_stats": payload.get("tags_stats", {}),
    }


def schedule_refresh(base: str, *, force: bool = False) -> bool:
    """Queue one debounced refresh per base; callers never wait for computation."""
    now = time.time()
    with _jobs_lock:
        existing = _jobs.get(base)
        if existing and existing.thread.is_alive():
            if force:
                existing.force = True
                existing.due = min(existing.due, now)
            return False
        thread = threading.Thread(
            target=_refresh_worker,
            args=(base,),
            name=f"knowledge-overview-{base}",
            daemon=True,
        )
        _jobs[base] = _RefreshJob(
            thread=thread,
            due=now if force else now + REFRESH_DEBOUNCE_SECONDS,
            force=force,
        )
    thread.start()
    return True


def _refresh_worker(base: str) -> None:
    while True:
        with _jobs_lock:
            job = _jobs.get(base)
            if job is None:
                return
            wait = max(0.0, job.due - time.time())
        if wait:
            time.sleep(wait)
        revision = current_revision(base)
        try:
            from . import workloads

            with workloads.run("overview_refresh", base, trigger="stale-cache") as workload:
                if workload is None:
                    with _jobs_lock:
                        job = _jobs.get(base)
                        if job is not None:
                            job.due = time.time() + max(15.0, workloads.startup_delay("overview_refresh"))
                    continue
                snapshot = refresh_now(base, revision=revision)
                workload.result = snapshot
                workload.update(
                    generation_ms=snapshot.get("generation_ms"),
                    notes=snapshot.get("totals", {}).get("notes"),
                )
        except Exception as exc:
            logger.error("Knowledge: overview refresh of %s failed: %s", base, exc, exc_info=True)
            with _jobs_lock:
                _jobs.pop(base, None)
            return
        if current_revision(base) != revision:
            # Writes that arrive during a rebuild leave the old snapshot
            # readable but force one more coalesced pass after debounce.
            with _jobs_lock:
                job = _jobs.get(base)
                if job is not None:
                    job.due = time.time() + REFRESH_DEBOUNCE_SECONDS
                    continue
        with _jobs_lock:
            _jobs.pop(base, None)
        return


def refresh_now(base: str, revision: int | None = None) -> dict[str, Any]:
    """Compute and persist one snapshot. Intended for tests and worker threads."""
    from .overview import overview

    started = time.perf_counter()
    revision = current_revision(base) if revision is None else revision
    payload = overview(base, benchmark_max_age=0)
    generation_ms = (time.perf_counter() - started) * 1000
    path = db_path(base)
    path.parent.mkdir(parents=True, exist_ok=True)
    from . import budget

    # Snapshot generation is read-only; the short cache write shares the same
    # per-base budget as index writers, so it cannot pin the SQLite write lock.
    with budget.background(
        path,
        "overview snapshot",
        budget.PRIO_MAINTENANCE,
        timeout=10,
        on_timeout="raise",
    ):
        con = sqlite3.connect(path, timeout=30)
        try:
            ensure_schema(con, base)
            con.execute(
                """
                INSERT INTO knowledge_overview_cache
                    (base, revision, schema_version, generated_at, generation_ms, payload, status)
                VALUES (?, ?, ?, ?, ?, ?, 'ready')
                ON CONFLICT(base) DO UPDATE SET
                    revision = excluded.revision,
                    schema_version = excluded.schema_version,
                    generated_at = excluded.generated_at,
                    generation_ms = excluded.generation_ms,
                    payload = excluded.payload,
                    status = excluded.status
                """,
                (
                    base,
                    revision,
                    SCHEMA_VERSION,
                    time.time(),
                    generation_ms,
                    json.dumps(payload, ensure_ascii=False),
                ),
            )
            con.commit()
        finally:
            con.close()
    return payload
