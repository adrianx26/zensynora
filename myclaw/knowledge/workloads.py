"""Hardware-aware admission and lifecycle records for knowledge workloads."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from .. import activity

try:
    import psutil
except ImportError:  # pragma: no cover - psutil is a core dependency
    psutil = None

_OPTIONS = {
    "adaptive": True,
    "idle_seconds": 20.0,
    "cpu_max_pct": 80.0,
    "memory_min_gb": 1.0,
    "startup_delay_seconds": 15.0,
}
_LOCK = threading.RLock()
_ACTIVE: dict[str, dict[str, Any]] = {}
_LOCAL = threading.local()
_LAST_PRUNE = 0.0
_CPU_PRIMED = False
_CPU_PID = 0
RETENTION_DAYS = 31


@dataclass(frozen=True)
class Profile:
    policy: str
    weight: str = "medium"
    cpu_seconds: float = 1.0
    memory_mb: int = 128
    disk_mb: int = 8
    network: bool = False
    model: bool = False
    max_concurrent: int = 1


_PROFILES: dict[str, Profile] = {
    "semantic_embed": Profile("idle", "very_high", 30, 768, 64, model=True),
    "distillation": Profile("idle", "high", 10, 384, 32),
    "file_watch_scan": Profile("background", "low", 1, 64, 4),
    "background_sync": Profile("background", "medium", 3, 128, 16),
    "usage_snapshot": Profile("scheduled", "medium", 2, 96, 8),
    "overview_refresh": Profile("background", "high", 4, 192, 16),
    "idle_evaluation": Profile("idle", "medium", 4, 192, 8),
    "graph_page": Profile("foreground", "high", 3, 256, 8, max_concurrent=4),
    "duplicate_scan": Profile("foreground", "high", 3, 192, 8),
    "database_maintenance": Profile("manual", "high", 8, 256, 256),
    "assimilation": Profile("manual", "very_high", 30, 512, 128, network=True, model=True),
    "crawl": Profile("manual", "very_high", 30, 512, 128, network=True, model=True),
    "knowledge_search": Profile(
        "foreground", "medium", 2, 256, 4, model=True, max_concurrent=8
    ),
}


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str
    run_id: str
    estimate: dict[str, Any]
    resources: dict[str, Any]


def set_options(**values: Any) -> None:
    with _LOCK:
        if "adaptive" in values:
            _OPTIONS["adaptive"] = bool(values["adaptive"])
        if "idle_seconds" in values:
            _OPTIONS["idle_seconds"] = max(0.0, float(values["idle_seconds"]))
        if "cpu_max_pct" in values:
            _OPTIONS["cpu_max_pct"] = max(1.0, min(99.0, float(values["cpu_max_pct"])))
        if "memory_min_gb" in values:
            _OPTIONS["memory_min_gb"] = max(0.1, float(values["memory_min_gb"]))
        if "startup_delay_seconds" in values:
            _OPTIONS["startup_delay_seconds"] = max(0.0, float(values["startup_delay_seconds"]))


def db_path() -> Path:
    return Path.home() / ".myclaw" / "knowledge-workloads.db"


def _connect() -> sqlite3.Connection:
    global _LAST_PRUNE

    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=3)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS workload_runs (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, base TEXT NOT NULL,
                policy TEXT NOT NULL, trigger TEXT NOT NULL, status TEXT NOT NULL,
                reason TEXT, started_at REAL NOT NULL, finished_at REAL,
                duration_ms REAL, pid INTEGER, thread TEXT,
                estimate_json TEXT NOT NULL, start_json TEXT, actual_json TEXT,
                result_json TEXT, error TEXT
            )
            """
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS workload_runs_started ON workload_runs(started_at DESC)"
        )
        now = time.time()
        if now - _LAST_PRUNE > 3600:
            con.execute(
                "DELETE FROM workload_runs WHERE started_at < ?",
                (now - RETENTION_DAYS * 86400,),
            )
            _LAST_PRUNE = now
    except Exception:
        con.close()
        raise
    return con


def _recover_stale() -> None:
    if psutil is None:
        return
    try:
        with _connect() as con:
            rows = con.execute(
                "SELECT id, pid FROM workload_runs WHERE status = 'running'"
            ).fetchall()
            for run_id, pid in rows:
                if int(pid or 0) != os.getpid() and not psutil.pid_exists(int(pid or 0)):
                    con.execute(
                        """
                        UPDATE workload_runs
                        SET status='interrupted', finished_at=?, reason='process-exited',
                            error='The process exited before recording workload completion'
                        WHERE id=? AND status='running'
                        """,
                        (time.time(), run_id),
                    )
    except (sqlite3.Error, TypeError, ValueError):
        pass


def resource_snapshot() -> dict[str, Any]:
    global _CPU_PID, _CPU_PRIMED

    out: dict[str, Any] = {
        "captured_at": time.time(),
        "cpu_pct": None,
        "ram_total_gb": None,
        "ram_available_gb": None,
        "ram_used_pct": None,
        "disk_free_gb": None,
        "process_rss_mb": None,
        "process_cpu_seconds": None,
        "process_threads": None,
        "ui": activity.ui_status(),
    }
    if psutil is not None:
        try:
            out.update(
                cpu_pct=round(
                    psutil.cpu_percent(
                        interval=0.0 if _CPU_PRIMED and _CPU_PID == os.getpid() else 0.05
                    ), 1
                ),
            )
            _CPU_PRIMED = True
            _CPU_PID = os.getpid()
        except Exception:
            pass
        try:
            mem = psutil.virtual_memory()
            out.update(
                ram_total_gb=round(mem.total / (1024**3), 2),
                ram_available_gb=round(mem.available / (1024**3), 2),
                ram_used_pct=round(mem.percent, 1),
            )
        except Exception:
            pass
        try:
            proc = psutil.Process(os.getpid())
            cpu = proc.cpu_times()
            out.update(
                process_rss_mb=round(proc.memory_info().rss / (1024**2), 1),
                process_cpu_seconds=round((cpu.user + cpu.system), 3),
                process_threads=proc.num_threads(),
                process_name=proc.name(),
                process_id=proc.pid,
            )
        except Exception:
            pass
        try:
            disk = psutil.disk_usage(str(Path.home()))
            out["disk_free_gb"] = round(disk.free / (1024**3), 2)
        except Exception:
            pass
    return out


def _profile(name: str) -> Profile:
    return _PROFILES.get(name, Profile("background"))


def _history(name: str, base: str, limit: int = 20) -> list[dict[str, Any]]:
    try:
        with _connect() as con:
            rows = con.execute(
                """
                SELECT duration_ms, actual_json FROM workload_runs
                WHERE name = ? AND base = ? AND status IN ('ok', 'error')
                  AND duration_ms IS NOT NULL
                ORDER BY started_at DESC LIMIT ?
                """,
                (name, base, limit),
            ).fetchall()
        out = []
        for duration, raw in rows:
            try:
                actual = json.loads(raw or "{}")
            except (TypeError, ValueError):
                actual = {}
            out.append({"duration_ms": duration, **actual})
        return out
    except sqlite3.Error:
        return []


def estimate(name: str, base: str = "default", work_units: int = 1) -> dict[str, Any]:
    profile = _profile(name)
    history = _history(name, base)
    fallback_ms = max(1.0, profile.cpu_seconds * 1000 * max(1, work_units))
    durations = sorted(float(row["duration_ms"]) for row in history if row.get("duration_ms"))
    p95_ms = durations[min(len(durations) - 1, int(len(durations) * 0.95))] if durations else fallback_ms
    peak_rss = [float(row["peak_process_rss_mb"]) for row in history if row.get("peak_process_rss_mb")]
    return {
        "duration_ms": round(p95_ms, 1),
        "cpu_seconds": round(profile.cpu_seconds * max(1, work_units), 2),
        "memory_mb": round(max(profile.memory_mb, max(peak_rss) if peak_rss else 0), 1),
        "disk_mb": profile.disk_mb,
        "network": profile.network,
        "model": profile.model,
        "weight": profile.weight,
        "policy": profile.policy,
        "history_samples": len(history),
    }


def _save(row: dict[str, Any]) -> None:
    with _connect() as con:
        con.execute(
            """
            INSERT INTO workload_runs(
                id,name,base,policy,trigger,status,reason,started_at,pid,thread,estimate_json,start_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                row["id"], row["name"], row["base"], row["policy"], row["trigger"],
                row["status"], row.get("reason"), row["started_at"], row["pid"], row["thread"],
                json.dumps(row["estimate"], separators=(",", ":")),
                json.dumps(row["start"], separators=(",", ":")),
            ),
        )


_RESULT_KEYS = {
    "ok", "partial", "busy", "stopped", "cancelled",
    "created", "updated", "unchanged", "kept", "deleted",
    "notes", "facts", "scenarios", "pages", "chunks", "embedded",
    "selected", "evaluated", "invalid", "valid", "done", "total",
    "nodes", "edges", "pairs", "snapshots", "actions", "files",
    "covered", "changed", "errors", "skipped", "retries",
    "duration", "duration_ms", "generation_ms", "coverage",
    "read_units", "total_units", "elements", "entities", "timeline",
}


def _safe_result(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if not isinstance(value, dict):
        return None
    out: dict[str, Any] = {}
    for key, item in value.items():
        if key not in _RESULT_KEYS:
            continue
        if isinstance(item, (list, tuple, set)):
            out[key] = len(item)
        elif isinstance(item, (bool, int, float)) or item is None:
            out[key] = item
        elif key == "stopped" and isinstance(item, str):
            out[key] = bool(item)
    return out


def _safe_error(error: str) -> str:
    if not error:
        return ""
    head = str(error).strip().split(":", 1)[0]
    if head and len(head) <= 120 and all(ch.isalnum() or ch in "._-" for ch in head):
        return head
    return "reported-error"


def _finish(run_id: str, status: str, result: Any = None, error: str = "") -> None:
    try:
        with _connect() as con:
            con.execute(
                """
                UPDATE workload_runs
                SET status=?, finished_at=?, duration_ms=?, actual_json=?, result_json=?, error=?
                WHERE id=?
                """,
                (
                    status, time.time(),
                    (time.monotonic() - _ACTIVE.get(run_id, {}).get("mono", time.monotonic())) * 1000,
                    json.dumps(_ACTIVE.get(run_id, {}).get("actual", resource_snapshot()), default=str),
                    json.dumps(_safe_result(result)),
                    _safe_error(error),
                    run_id,
                ),
            )
    except sqlite3.Error:
        pass


def _log_lifecycle(name: str, status: str, run_id: str, **fields: Any) -> None:
    safe = dict(fields)
    if safe.get("error"):
        safe["error"] = _safe_error(str(safe["error"]))
    detail = json.dumps({"run_id": run_id, "name": name, **safe}, separators=(",", ":"), default=str)
    activity.record("knowledge_workload", name, status, fields.get("seconds"), detail=detail)
    try:
        from ..metrics import get_metrics

        get_metrics().record_knowledge_workload(name, status, fields.get("seconds"))
    except Exception:
        pass


def admit(
    name: str,
    base: str = "default",
    *,
    trigger: str = "automatic",
    user_requested: bool = False,
    work_units: int = 1,
    foreground: bool = False,
) -> Decision:
    profile = _profile(name)
    resources = resource_snapshot()
    estimate_data = estimate(name, base, work_units)
    run_id = uuid.uuid4().hex
    allowed = True
    reason = "admitted"
    with _LOCK:
        same = [row for row in _ACTIVE.values() if row.get("name") == name and row.get("base") == base]
        active_heavy = [
            row for row in _ACTIVE.values()
            if _profile(str(row.get("name"))).weight in ("high", "very_high")
        ]
    app_idle = activity.idle_seconds()
    if len(same) >= profile.max_concurrent:
        allowed, reason = False, "same-workload-running"
    elif (
        _OPTIONS["adaptive"]
        and not user_requested
        and not foreground
        and profile.policy in ("idle", "background", "scheduled")
        and resources["ui"]["active"]
    ):
        allowed, reason = False, "ui-active"
    elif (
        _OPTIONS["adaptive"]
        and not user_requested
        and profile.policy in ("idle", "background", "scheduled")
        and app_idle < _OPTIONS["idle_seconds"]
    ):
        allowed, reason = False, "agent-or-job-active"
    elif (
        _OPTIONS["adaptive"]
        and not user_requested
        and profile.policy in ("idle", "background", "scheduled")
        and resources["ui"]["idle_seconds"] is not None
        and resources["ui"]["idle_seconds"] < _OPTIONS["idle_seconds"]
    ):
        allowed, reason = False, "ui-idle-window"
    elif (
        _OPTIONS["adaptive"] and not user_requested
        and profile.weight in ("high", "very_high") and active_heavy
    ):
        allowed, reason = False, "heavy-workload-running"
    elif (
        _OPTIONS["adaptive"]
        and not user_requested
        and profile.weight in ("high", "very_high")
        and resources.get("cpu_pct") is not None
        and resources["cpu_pct"] > _OPTIONS["cpu_max_pct"]
    ):
        allowed, reason = False, "cpu-pressure"
    elif (
        _OPTIONS["adaptive"]
        and resources.get("ram_available_gb") is not None
        and resources["ram_available_gb"] < _OPTIONS["memory_min_gb"]
    ):
        allowed, reason = False, "memory-pressure"

    row = {
        "id": run_id, "name": name, "base": base, "policy": profile.policy, "trigger": trigger,
        "status": "running" if allowed else "deferred", "reason": reason,
        "started_at": time.time(), "pid": os.getpid(), "thread": threading.current_thread().name,
        "estimate": estimate_data, "start": resources,
        "mono": time.monotonic(), "actual": resources,
    }
    if allowed:
        with _LOCK:
            same = [item for item in _ACTIVE.values()
                    if item.get("name") == name and item.get("base") == base]
            heavy = [
                item for item in _ACTIVE.values()
                if _profile(str(item.get("name"))).weight in ("high", "very_high")
            ]
            if len(same) >= profile.max_concurrent:
                allowed, reason = False, "same-workload-running"
            elif (
                _OPTIONS["adaptive"] and not user_requested
                and profile.weight in ("high", "very_high") and heavy
            ):
                allowed, reason = False, "heavy-workload-running"
            else:
                _ACTIVE[run_id] = row
            row["status"] = "running" if allowed else "deferred"
            row["reason"] = reason
    try:
        _save(row)
        if not allowed:
            _finish(run_id, "deferred", error=reason)
    except sqlite3.Error:
        pass
    if allowed:
        _log_lifecycle(name, "started", run_id, **estimate_data, base=base, trigger=trigger)
    else:
        _log_lifecycle(name, "deferred", run_id, reason=reason, base=base, trigger=trigger)
    return Decision(allowed, reason, run_id, estimate_data, resources)


class Workload:
    def __init__(self, decision: Decision, name: str, base: str) -> None:
        self.decision = decision
        self.name = name
        self.base = base
        self.result: Any = None
        self.error = ""
        self.outcome = ""
        self._stop = threading.Event()
        self._monitor: threading.Thread | None = None

    def start_monitoring(self) -> None:
        if _profile(self.name).weight not in ("high", "very_high"):
            return
        self._monitor = threading.Thread(
            target=self._sample,
            name=f"kb-resource-{self.name}",
            daemon=True,
        )
        self._monitor.start()

    def stop_monitoring(self) -> None:
        self._stop.set()
        if self._monitor is not None and self._monitor is not threading.current_thread():
            self._monitor.join(timeout=1.0)

    def _sample(self) -> None:
        while not self._stop.wait(2.0):
            snapshot = resource_snapshot()
            with _LOCK:
                row = _ACTIVE.get(self.decision.run_id)
                if row is None:
                    return
                actual = row["actual"]
                for key in ("process_rss_mb", "cpu_pct", "ram_used_pct", "process_cpu_seconds"):
                    if snapshot.get(key) is not None:
                        peak_key = f"peak_{key}"
                        actual[peak_key] = max(
                            float(actual.get(peak_key) or 0),
                            float(snapshot[key] or 0),
                        )

    def update(self, **actual: Any) -> None:
        with _LOCK:
            row = _ACTIVE.get(self.decision.run_id)
            if row is not None:
                row["actual"].update(actual)

    def cancel(self, reason: str) -> None:
        self.outcome = "cancelled"
        self.error = _safe_error(reason)


@contextmanager
def run(
    name: str,
    base: str = "default",
    *,
    trigger: str = "automatic",
    user_requested: bool = False,
    work_units: int = 1,
    foreground: bool = False,
    decision: Decision | None = None,
) -> Iterator[Workload | None]:
    admission = decision or admit(
        name, base, trigger=trigger, user_requested=user_requested,
        work_units=work_units, foreground=foreground,
    )
    if not admission.allowed:
        yield None
        return
    workload = Workload(admission, name, base)
    workload.start_monitoring()
    old = getattr(_LOCAL, "workload", None)
    _LOCAL.workload = workload
    try:
        yield workload
    except BaseException as exc:
        workload.stop_monitoring()
        status = "cancelled" if not isinstance(exc, Exception) else "error"
        error = f"{type(exc).__name__}: {exc}"
        with _LOCK:
            row = _ACTIVE.get(admission.run_id)
            if row is not None:
                end = resource_snapshot()
                row["actual"].update(
                    end_process_rss_mb=end.get("process_rss_mb"),
                    peak_process_rss_mb=max(
                        float(row["actual"].get("peak_process_rss_mb") or 0),
                        float(row["start"].get("process_rss_mb") or 0),
                        float(end.get("process_rss_mb") or 0),
                    ),
                    end_cpu_pct=end.get("cpu_pct"),
                    cpu_delta_seconds=max(
                        0.0,
                        float(end.get("process_cpu_seconds") or 0)
                        - float(row["start"].get("process_cpu_seconds") or 0),
                    ),
                )
        _finish(admission.run_id, status, error=error)
        with _LOCK:
            _ACTIVE.pop(admission.run_id, None)
        _log_lifecycle(name, status, admission.run_id, error=error, base=base)
        raise
    else:
        workload.stop_monitoring()
        with _LOCK:
            row = _ACTIVE.get(admission.run_id)
            seconds = (time.monotonic() - row["mono"]) if row else 0.0
            if row is not None:
                end = resource_snapshot()
                row["actual"].update(
                    end_process_rss_mb=end.get("process_rss_mb"),
                    peak_process_rss_mb=max(
                        float(row["actual"].get("peak_process_rss_mb") or 0),
                        float(row["start"].get("process_rss_mb") or 0),
                        float(end.get("process_rss_mb") or 0),
                    ),
                    end_cpu_pct=end.get("cpu_pct"),
                    cpu_delta_seconds=max(
                        0.0,
                        float(end.get("process_cpu_seconds") or 0)
                        - float(row["start"].get("process_cpu_seconds") or 0),
                    ),
                )
        finish_status = workload.outcome or ("error" if workload.error else "ok")
        _finish(admission.run_id, finish_status, workload.result, workload.error)
        with _LOCK:
            _ACTIVE.pop(admission.run_id, None)
        _log_lifecycle(
            name, finish_status, admission.run_id, seconds=seconds,
            base=base, error=workload.error,
        )
    finally:
        _LOCAL.workload = old


def current() -> Workload | None:
    return getattr(_LOCAL, "workload", None)


def startup_delay(name: str) -> float:
    if not _OPTIONS["adaptive"]:
        return 0.0
    profile = _profile(name)
    order = {
        "usage_snapshot": 1,
        "file_watch_scan": 1,
        "semantic_embed": 2,
        "distillation": 3,
        "overview_refresh": 1,
        "idle_evaluation": 4,
    }
    stagger = _OPTIONS["startup_delay_seconds"] * order.get(name, 1)
    idle = _OPTIONS["idle_seconds"] if profile.policy in ("idle", "background", "scheduled") else 0.0
    return max(stagger, idle)


def tune_from_resources() -> dict[str, Any]:
    """Apply a conservative in-process policy for the current hardware headroom."""
    resources = resource_snapshot()
    before = dict(_OPTIONS)
    cpu = float(resources.get("cpu_pct") or 0)
    available = resources.get("ram_available_gb")
    if cpu > _OPTIONS["cpu_max_pct"]:
        set_options(
            adaptive=True,
            idle_seconds=max(_OPTIONS["idle_seconds"], 60.0),
            startup_delay_seconds=max(_OPTIONS["startup_delay_seconds"], 30.0),
        )
    if available is not None and float(available) < _OPTIONS["memory_min_gb"]:
        set_options(
            adaptive=True,
            idle_seconds=max(_OPTIONS["idle_seconds"], 120.0),
            startup_delay_seconds=max(_OPTIONS["startup_delay_seconds"], 60.0),
        )
    return {
        "resources": resources,
        "changed": before != _OPTIONS,
        "before": before,
        "after": dict(_OPTIONS),
        "recommendations": recommendations(),
    }


def history(hours: float = 24, limit: int = 500) -> list[dict[str, Any]]:
    _recover_stale()
    cutoff = time.time() - hours * 3600
    try:
        with _connect() as con:
            con.row_factory = sqlite3.Row
            rows = con.execute(
                """
                SELECT * FROM workload_runs WHERE started_at >= ?
                ORDER BY started_at DESC LIMIT ?
                """,
                (cutoff, limit),
            ).fetchall()
        out = []
        for row in rows:
            public = dict(row)
            for key in ("estimate_json", "start_json", "actual_json", "result_json"):
                public.pop(key, None)
            public.update(
                estimate=json.loads(row["estimate_json"]),
                start=json.loads(row["start_json"] or "{}"),
                actual=json.loads(row["actual_json"] or "{}"),
                result=_safe_result(json.loads(row["result_json"] or "{}")),
                error=_safe_error(str(row["error"] or "")),
            )
            out.append(public)
        return out
    except sqlite3.Error:
        return []


def status() -> dict[str, Any]:
    _recover_stale()
    with _LOCK:
        active = [
            {
                "id": run_id, "name": row["name"], "base": row["base"],
                "policy": row["policy"], "trigger": row["trigger"],
                "started_at": row["started_at"], "estimate": row["estimate"],
                "elapsed_ms": round((time.monotonic() - row["mono"]) * 1000, 1),
            }
            for run_id, row in _ACTIVE.items()
        ]
    return {"active": active, "ui": activity.ui_status(), "resources": resource_snapshot()}


def recommendations(hours: float = 24) -> list[dict[str, Any]]:
    rows = history(hours)
    completed = [row for row in rows if row["status"] in ("ok", "error")]
    deferred = [row for row in rows if row["status"] == "deferred"]
    out: list[dict[str, Any]] = []
    for name in sorted({row["name"] for row in rows}):
        own = [row for row in completed if row["name"] == name]
        waits = [row for row in deferred if row["name"] == name]
        failures = [row for row in own if row["status"] == "error"]
        if waits and len(waits) / max(1, len(own) + len(waits)) >= 0.25:
            reasons: dict[str, int] = {}
            for row in waits:
                reason = str(row.get("reason") or "unknown")
                reasons[reason] = reasons.get(reason, 0) + 1
            top = max(reasons, key=reasons.get)
            out.append({
                "name": name, "severity": "medium",
                "finding": f"{len(waits)} run(s) were deferred; most common reason: {top}.",
                "action": "Keep this workload idle/scheduled and reduce its frequency if the delay is not useful.",
            })
        if failures:
            out.append({
                "name": name, "severity": "high",
                "finding": f"{len(failures)} of {len(own)} completed run(s) failed.",
                "action": "Inspect the workload errors before increasing concurrency or model size.",
            })
        if own:
            times = sorted(float(row["duration_ms"] or 0) for row in own)
            p95 = times[min(len(times) - 1, int(len(times) * 0.95))]
            expected = float(own[0].get("estimate", {}).get("duration_ms") or 0)
            if expected and p95 > expected * 1.5:
                out.append({
                    "name": name, "severity": "medium",
                    "finding": f"Observed p95 duration {p95:.0f} ms exceeds estimate {expected:.0f} ms.",
                    "action": "Lower its concurrency/batch size or schedule it in a longer idle window.",
                })
    resources = resource_snapshot()
    if (resources.get("cpu_pct") or 0) > _OPTIONS["cpu_max_pct"]:
        out.append({
            "name": "system", "severity": "high",
            "finding": f"CPU usage is {resources['cpu_pct']}%.",
            "action": "Defer high/very-high-cost Knowledge Base work and avoid parallel model work.",
        })
    if resources.get("ram_available_gb") is not None and resources["ram_available_gb"] < _OPTIONS["memory_min_gb"]:
        out.append({
            "name": "system", "severity": "high",
            "finding": f"Only {resources['ram_available_gb']} GB RAM is available.",
            "action": "Defer embeddings/distillation and prefer a smaller embedding model.",
        })
    return out
