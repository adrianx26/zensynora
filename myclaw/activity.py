"""Agent activity (2026-11-03) and the activity log (2026-11-05).

Idle time: work that should only run while the app is idle.

Every agent turn (Web UI, Telegram, jobs, delegation) calls
:func:`turn_started` / :func:`turn_ended`. :func:`idle_seconds` is 0 while a
turn runs, otherwise the time since the last turn ended. Per process.
"""

from __future__ import annotations

import json as _json
import logging as _logging
import logging.handlers as _handlers
import threading
import time
from contextlib import contextmanager
from datetime import datetime as _dt, timezone as _tz
from pathlib import Path as _Path
from typing import Any, Callable

_lock = threading.Lock()
_active = 0
_last = time.monotonic()   # a fresh start counts as activity
_ui_sessions: dict[str, dict[str, Any]] = {}
_UI_EXPIRE_SECONDS = 90.0


def turn_started() -> None:
    global _active, _last
    with _lock:
        _active += 1
        _last = time.monotonic()


def turn_ended() -> None:
    global _active, _last
    with _lock:
        _active = max(0, _active - 1)
        _last = time.monotonic()


def idle_seconds() -> float:
    with _lock:
        return 0.0 if _active else max(0.0, time.monotonic() - _last)


def ui_activity(tab_id: str, active: bool, view: str = "other") -> None:
    """Record coarse, content-free Web UI presence for one opaque browser tab."""
    now = time.monotonic()
    key = str(tab_id)[:64]
    with _lock:
        _ui_sessions[key] = {
            "active": bool(active),
            "view": "knowledge" if view == "knowledge" else "other",
            "last": now,
        }
        stale = [k for k, state in _ui_sessions.items() if now - state["last"] > _UI_EXPIRE_SECONDS]
        for old in stale:
            _ui_sessions.pop(old, None)


def ui_status() -> dict[str, Any]:
    """Aggregate Web UI presence; never exposes tab identifiers."""
    now = time.monotonic()
    with _lock:
        stale = [k for k, state in _ui_sessions.items() if now - state["last"] > _UI_EXPIRE_SECONDS]
        for old in stale:
            _ui_sessions.pop(old, None)
        active = [state for state in _ui_sessions.values() if state["active"]]
        latest = max((state["last"] for state in _ui_sessions.values()), default=0.0)
    return {
        "active": bool(active),
        "knowledge_active": any(state["view"] == "knowledge" for state in active),
        "tabs": len(active),
        "idle_seconds": max(0.0, now - latest) if latest else None,
    }


def ui_idle_seconds() -> float:
    status = ui_status()
    return float(status["idle_seconds"]) if status["idle_seconds"] is not None else float("inf")


# ── 2026-11-05: activity log (Doctor → Logs) ────────────────────────────────
# One JSON line per action the app does — agent turns, tools and scripts, jobs, model
# calls, settings saves (key names only), updates, backups, knowledge writes — in
# ~/.myclaw/logs/activity.jsonl (10 MB, 5 old files kept). Secrets are redacted.

_writer: "_logging.Logger | None" = None
_writer_path: "_Path | None" = None
_writer_lock = threading.Lock()   # tools run in threads: open the file once


def activity_file() -> _Path:
    return _Path.home() / ".myclaw" / "logs" / "activity.jsonl"


def _get_writer() -> "_logging.Logger":
    global _writer, _writer_path
    path = activity_file()
    with _writer_lock:
        if _writer is None or _writer_path != path:   # HOME can change (tests)
            log = _logging.getLogger("zensynora.activity")
            log.propagate = False
            log.setLevel(_logging.INFO)
            for h in list(log.handlers):
                log.removeHandler(h)
                h.close()
            path.parent.mkdir(parents=True, exist_ok=True)
            h = _handlers.RotatingFileHandler(path, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8")
            h.setFormatter(_logging.Formatter("%(message)s"))
            log.addHandler(h)
            _writer, _writer_path = log, path
        return _writer


def record(kind: str, name: str, status: str = "ok", seconds: "float | None" = None,
           agent: str = "", detail: str = "") -> None:
    """Write one activity line. Never raises (the action itself must not fail because of it)."""
    try:
        from .doctor.logscan import redact

        if not agent:
            try:
                from .events import CURRENT_AGENT

                agent = CURRENT_AGENT.get() or ""
            except Exception:
                agent = ""
        row = {"ts": _dt.now(_tz.utc).isoformat(timespec="milliseconds"), "kind": kind,
               "name": redact(" ".join(str(name).split()))[:160], "status": status,
               "ms": None if seconds is None else int(round(seconds * 1000)), "agent": agent,
               "detail": redact(" ".join(str(detail or "").split()))[:400]}
        _get_writer().info(_json.dumps(row, ensure_ascii=False))
    except Exception:  # pragma: no cover - logging must never break the app
        pass


@contextmanager
def timed(name: str, **attributes: Any):
    """Monotonic phase timing in Doctor's activity log and optional tracing."""
    from .observability import span

    started = time.perf_counter()
    status = "error"
    try:
        with span(name, **attributes):
            yield
        status = "ok"
    except BaseException as exc:
        if not isinstance(exc, Exception):
            status = "cancelled"
        raise
    finally:
        record("performance", name, status, time.perf_counter() - started)


def recorded(kind: str, name_of: Callable[..., str]) -> Callable:
    """Decorator: record each call of a function (sync or async) as one activity line."""
    import functools
    import inspect

    def deco(fn: Callable) -> Callable:
        def _name(a: tuple, k: dict) -> str:
            try:
                return name_of(*a, **k)
            except Exception:
                return fn.__name__

        if inspect.iscoroutinefunction(fn):
            @functools.wraps(fn)
            async def awrapper(*a: Any, **k: Any) -> Any:
                t = time.time()
                try:
                    out = await fn(*a, **k)
                except Exception as e:
                    record(kind, _name(a, k), "error", time.time() - t, detail=str(e))
                    raise
                record(kind, _name(a, k), "ok", time.time() - t)
                return out
            awrapper.__signature__ = inspect.signature(fn, eval_str=True)
            return awrapper

        @functools.wraps(fn)
        def wrapper(*a: Any, **k: Any) -> Any:
            t = time.time()
            try:
                out = fn(*a, **k)
            except Exception as e:
                record(kind, _name(a, k), "error", time.time() - t, detail=str(e))
                raise
            record(kind, _name(a, k), "ok", time.time() - t)
            return out
        wrapper.__signature__ = inspect.signature(fn, eval_str=True)
        return wrapper
    return deco
