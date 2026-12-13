"""Safe, user-invoked maintenance for the knowledge index."""

from __future__ import annotations

import shutil
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, Iterable

from . import budget
from .health import db_path

VALID_ACTIONS = ("quick_check", "optimize", "analyze", "checkpoint", "vacuum")
DEFAULT_ACTIONS = ("quick_check", "optimize", "analyze", "checkpoint")
MIN_VACUUM_HEADROOM = 64 * 1024 * 1024


def _sizes(path: Path) -> tuple[int, int]:
    db_size = path.stat().st_size if path.is_file() else 0
    wal = Path(f"{path}-wal")
    wal_size = wal.stat().st_size if wal.is_file() else 0
    return db_size, wal_size


def inspect_database(base: str) -> dict[str, Any]:
    """Return bounded size and free-page information without taking a write lock."""
    path = db_path(base)
    db_size, wal_size = _sizes(path)
    out: dict[str, Any] = {
        "path": str(path),
        "exists": path.is_file(),
        "size_bytes": db_size,
        "wal_bytes": wal_size,
        "total_bytes": db_size + wal_size,
        "page_size": 0,
        "page_count": 0,
        "free_pages": 0,
        "reclaimable_bytes": 0,
        "vacuum_supported": False,
    }
    if not path.is_file():
        return out

    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=3)
    try:
        page_size = int(con.execute("PRAGMA page_size").fetchone()[0])
        page_count = int(con.execute("PRAGMA page_count").fetchone()[0])
        free_pages = int(con.execute("PRAGMA freelist_count").fetchone()[0])
        out.update(
            page_size=page_size,
            page_count=page_count,
            free_pages=free_pages,
            reclaimable_bytes=page_size * free_pages,
        )
    finally:
        con.close()
    usage = shutil.disk_usage(path.parent)
    out["free_disk_bytes"] = usage.free
    out["vacuum_supported"] = usage.free >= db_size + wal_size + MIN_VACUUM_HEADROOM
    return out


def _vacuum_space_required(path: Path) -> int:
    db_size, wal_size = _sizes(path)
    return db_size + wal_size + MIN_VACUUM_HEADROOM


def maintain_database(
    base: str,
    actions: Iterable[str] = DEFAULT_ACTIONS,
    *,
    vacuum_confirmed: bool = False,
    progress: Callable[[str], None] | None = None,
    stop: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Run a short, ordered maintenance plan under the base write budget."""
    selected = tuple(dict.fromkeys(actions))
    invalid = [action for action in selected if action not in VALID_ACTIONS]
    if invalid:
        raise ValueError(f"unknown maintenance action: {invalid[0]}")
    if not selected:
        raise ValueError("select at least one maintenance action")
    if "vacuum" in selected and not vacuum_confirmed:
        raise ValueError("VACUUM requires explicit confirmation")

    path = db_path(base)
    if not path.is_file():
        raise FileNotFoundError(f"knowledge index does not exist: {path}")
    if "vacuum" in selected:
        required = _vacuum_space_required(path)
        free = shutil.disk_usage(path.parent).free
        if free < required:
            raise OSError(
                f"not enough free disk space for VACUUM (need at least {required} bytes, "
                f"have {free} bytes)"
            )

    result: dict[str, Any] = {}
    with budget.background(
        path,
        "database maintenance",
        budget.PRIO_MAINTENANCE,
        timeout=10,
        on_timeout="raise",
    ):
        con = sqlite3.connect(path, timeout=30, isolation_level=None)
        con.execute("PRAGMA busy_timeout=30000")
        try:
            for action in selected:
                if stop and stop():
                    result["stopped"] = True
                    break
                if progress:
                    progress(action)
                started = time.monotonic()
                if action == "quick_check":
                    rows = [str(row[0]) for row in con.execute("PRAGMA quick_check")]
                    result[action] = {"ok": rows == ["ok"], "messages": rows[:10]}
                    if rows != ["ok"]:
                        raise sqlite3.DatabaseError("; ".join(rows[:3]))
                elif action == "optimize":
                    con.execute("PRAGMA optimize")
                    result[action] = {"ok": True}
                elif action == "analyze":
                    con.execute("ANALYZE")
                    result[action] = {"ok": True}
                elif action == "checkpoint":
                    row = con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                    result[action] = {
                        "ok": int(row[0]) == 0,
                        "busy": int(row[0]),
                        "checkpointed_pages": int(row[1]),
                        "wal_pages": int(row[2]),
                    }
                elif action == "vacuum":
                    con.execute("VACUUM")
                    result[action] = {"ok": True}
                result[action]["elapsed_ms"] = round((time.monotonic() - started) * 1000)
        finally:
            con.close()

    result["database"] = inspect_database(base)
    return result
