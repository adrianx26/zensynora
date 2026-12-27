"""Hardware-aware Knowledge workload admission and lifecycle history."""

from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager

import pytest


@pytest.fixture(autouse=True)
def _reset_workload_policy():
    from myclaw import activity
    from myclaw.knowledge import workloads

    yield
    workloads.set_options(
        adaptive=True, idle_seconds=20, cpu_max_pct=80, memory_min_gb=1,
        startup_delay_seconds=15,
    )
    with workloads._LOCK:
        workloads._ACTIVE.clear()
    with activity._lock:
        activity._ui_sessions.clear()
    workloads._CPU_PRIMED = False
    workloads._CPU_PID = 0


def _resources(**overrides):
    data = {
        "cpu_pct": 20.0,
        "ram_available_gb": 8.0,
        "ram_used_pct": 40.0,
        "disk_free_gb": 20.0,
        "process_rss_mb": 100.0,
        "process_cpu_seconds": 2.0,
        "process_threads": 8,
        "process_name": "python",
        "process_id": 123,
        "ui": {"active": False, "knowledge_active": False, "tabs": 0, "idle_seconds": None},
    }
    data.update(overrides)
    return data


def test_ui_active_defers_automatic_heavy_work_but_manual_work_is_allowed(monkeypatch):
    from myclaw.knowledge import workloads

    workloads.set_options(adaptive=True, idle_seconds=0)
    monkeypatch.setattr(workloads, "resource_snapshot", lambda: _resources(
        ui={"active": True, "knowledge_active": True, "tabs": 1, "idle_seconds": 1.0}
    ))
    monkeypatch.setattr(workloads.activity, "idle_seconds", lambda: 120.0)

    automatic = workloads.admit("semantic_embed", "default", trigger="startup")
    manual = workloads.admit("semantic_embed", "default", trigger="user", user_requested=True)

    assert not automatic.allowed and automatic.reason == "ui-active"
    assert manual.allowed
    workloads._ACTIVE.pop(manual.run_id, None)


def test_hardware_pressure_defers_costly_work_and_medic_tunes_policy(monkeypatch):
    from myclaw.knowledge import workloads

    workloads.set_options(
        adaptive=True, idle_seconds=5, cpu_max_pct=50, memory_min_gb=2, startup_delay_seconds=10,
    )
    snapshot = _resources(
        cpu_pct=95.0,
        ram_available_gb=0.5,
    )
    monkeypatch.setattr(workloads, "resource_snapshot", lambda: snapshot)
    monkeypatch.setattr(workloads.activity, "idle_seconds", lambda: 100.0)

    decision = workloads.admit("distillation", "default", trigger="schedule")
    policy = workloads.tune_from_resources()

    assert not decision.allowed and decision.reason == "cpu-pressure"
    assert policy["changed"]
    assert policy["after"]["idle_seconds"] >= 120
    assert policy["resources"]["cpu_pct"] == 95.0


def test_workload_lifecycle_records_result_resources_and_errors(monkeypatch):
    from myclaw.knowledge import workloads

    workloads.set_options(adaptive=True, idle_seconds=0)
    monkeypatch.setattr(workloads, "resource_snapshot", lambda: _resources())
    monkeypatch.setattr(workloads.activity, "idle_seconds", lambda: 100.0)

    with workloads.run("overview_refresh", "default", trigger="stale") as work:
        assert work is not None
        work.result = {"notes": 123, "source": "C:/private/request.md", "overview": {"title": "secret"}}
        work.update(notes=123, generation_ms=4.5, peak_process_rss_mb=999.0)

    failed = None
    try:
        with workloads.run("overview_refresh", "default", trigger="test") as work:
            assert work is not None
            raise RuntimeError("broken")
    except RuntimeError as exc:
        failed = exc
    assert failed is not None

    rows = workloads.history(1)
    assert rows[0]["status"] == "error"
    assert rows[1]["status"] == "ok"
    assert rows[1]["result"] == {"notes": 123}
    assert rows[1]["actual"]["process_rss_mb"] == 100.0
    assert rows[1]["actual"]["peak_process_rss_mb"] == 999.0
    assert rows[0]["error"] == "RuntimeError"
    assert "broken" not in json.dumps(rows[0])
    assert "result_json" not in rows[0]
    assert "C:/private" not in json.dumps(rows[1])


def test_concurrent_admission_reserves_single_worker_atomically(monkeypatch):
    from myclaw.knowledge import workloads

    workloads.set_options(adaptive=False)
    monkeypatch.setattr(workloads, "resource_snapshot", lambda: _resources())
    gate = threading.Barrier(8)
    decisions = []

    def one():
        gate.wait()
        decisions.append(workloads.admit("distillation", "default", trigger="test"))

    threads = [threading.Thread(target=one) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    allowed = [decision for decision in decisions if decision.allowed]
    assert len(allowed) == 1
    with workloads._LOCK:
        workloads._ACTIVE.clear()


def test_cancelled_workload_is_not_recorded_as_success(monkeypatch):
    from myclaw.knowledge import workloads

    workloads.set_options(adaptive=False)
    monkeypatch.setattr(workloads, "resource_snapshot", lambda: _resources())
    with workloads.run("database_maintenance", "default", trigger="user") as work:
        assert work is not None
        work.cancel("user-stopped")
    assert workloads.history(1)[0]["status"] == "cancelled"


def test_watcher_deferral_requeues_without_consuming_error_retries(tmp_path, monkeypatch):
    from myclaw.knowledge import watch, workloads

    watcher = watch.Watcher(root=lambda: tmp_path, only_indexed_bases=False)
    watcher.pending = {"default": {"note.md"}}
    watcher.first_event = watcher.last_event = watcher.clock()
    calls = []
    watcher.reindex = lambda *args: calls.append(args) or {}

    @contextmanager
    def deferred(*args, **kwargs):
        yield None

    monkeypatch.setattr(workloads, "run", deferred)
    assert watcher.flush(force=True) == {}
    assert watcher.pending["default"] == {"note.md"}
    assert watcher.retries == {}
    assert watcher.stats["deferrals"] == 1
    assert calls == []


def test_batch_import_cancellation_reaches_workload_history():
    from myclaw.web import knowledge_import_api as imports
    from myclaw.knowledge import workloads

    class Result:
        def to_dict(self):
            return {"created": 0, "updated": 0, "notes": [], "stopped": ""}

    job_id = imports._new_job("import", "fixture", "default", seconds=30)
    imports._start(job_id, lambda budget: (budget.cancel.set(), Result())[1], seconds=30)
    end = time.time() + 3
    while time.time() < end and imports._jobs[job_id]["status"] == "running":
        time.sleep(0.02)

    assert imports._jobs[job_id]["status"] == "stopped"
    assert workloads.history(1)[0]["status"] == "cancelled"


def test_startup_workloads_are_staggered():
    from myclaw.knowledge import workloads

    workloads.set_options(idle_seconds=20, startup_delay_seconds=15)
    assert workloads.startup_delay("usage_snapshot") == 20
    assert workloads.startup_delay("semantic_embed") == 30
    assert workloads.startup_delay("distillation") == 45

    workloads.set_options(adaptive=False)
    assert workloads.startup_delay("distillation") == 0


def test_ui_activity_endpoint_tracks_only_aggregate_presence():
    from fastapi.testclient import TestClient
    from myclaw.web.api import app

    client = TestClient(app)
    response = client.post(
        "/api/ui/activity",
        json={"tab_id": "opaque-tab-123", "active": True, "view": "knowledge"},
        headers={"X-ZenSynora-UI": "1"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["active"] is True and body["knowledge_active"] is True
    assert "opaque-tab-123" not in json.dumps(body)
    client.post(
        "/api/ui/activity",
        json={"tab_id": "opaque-tab-123", "active": False, "view": "knowledge"},
        headers={"X-ZenSynora-UI": "1"},
    )


def test_resource_snapshot_primes_cpu_and_tolerates_disk_failure(monkeypatch):
    from myclaw.knowledge import workloads

    intervals = []
    workloads._CPU_PRIMED = False
    monkeypatch.setattr(
        workloads.psutil, "cpu_percent",
        lambda interval=0.0: intervals.append(interval) or 42.0,
    )
    monkeypatch.setattr(
        workloads.psutil, "disk_usage",
        lambda path: (_ for _ in ()).throw(OSError("drive unavailable")),
    )

    first = workloads.resource_snapshot()
    second = workloads.resource_snapshot()

    assert intervals == [0.05, 0.0]
    assert first["cpu_pct"] == 42.0 and first["ram_available_gb"] is not None
    assert first["process_rss_mb"] is not None and first["disk_free_gb"] is None
    assert second["cpu_pct"] == 42.0
    monkeypatch.setattr(workloads.os, "getpid", lambda: 987654321)
    workloads.resource_snapshot()
    assert intervals[-1] == 0.05


def test_ui_idle_uses_monotonic_clock(monkeypatch):
    import itertools
    from myclaw import activity

    clock = itertools.chain([100.0, 105.0], itertools.repeat(105.0))
    monkeypatch.setattr(activity.time, "monotonic", lambda: next(clock))
    activity.ui_activity("opaque-tab", True, "knowledge")
    status = activity.ui_status()
    assert status["active"] and status["idle_seconds"] == 5.0


def test_workloads_connect_closes_connection_on_init_error(tmp_path, monkeypatch):
    from myclaw.knowledge import workloads

    closed = []

    class BrokenCon:
        def execute(self, *a, **kw):
            raise RuntimeError("disk I/O error")

        def close(self):
            closed.append(True)

    monkeypatch.setattr(workloads, "db_path", lambda: tmp_path / "w.db")
    monkeypatch.setattr(workloads.sqlite3, "connect", lambda *a, **kw: BrokenCon())
    with pytest.raises(RuntimeError, match="disk I/O error"):
        workloads._connect()
    assert closed == [True]

