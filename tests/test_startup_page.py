"""Tests for Settings -> Startup configuration, runner, and API endpoints."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from myclaw import startup
from myclaw.config import AppConfig, StartupScript
from myclaw.web.api import app


@pytest.fixture(autouse=True)
def _reset_startup():
    with startup._lock:
        startup._llamacpp_status.update(state="idle", message="")
        startup._script_statuses.clear()
        startup._script_procs.clear()
    yield
    startup.stop_startup_tasks()


def test_startup_summary_reports_llms_services_and_scripts(monkeypatch, tmp_path):
    cfg = AppConfig()
    cfg.local_models.llamacpp_auto_start = True
    cfg.local_models.llamacpp_auto_model = "qwen.gguf"
    cfg.startup.scripts = [StartupScript(name="Tunnel", command="echo ok", enabled=True)]

    monkeypatch.setattr("myclaw.web.local_models_api._files", lambda: [
        {"name": "qwen.gguf", "size": 100, "modified": 1, "model": True},
    ])
    monkeypatch.setattr("myclaw.web.local_models_api._llamacpp_state", lambda: {
        "running": False, "model": "", "pid": None, "started": 0, "url": "http://127.0.0.1:8080", "binary": ""
    })

    summary = startup.startup_summary(cfg)
    assert summary["llms"]["llamacpp"]["auto_start"] is True
    assert summary["llms"]["llamacpp"]["auto_model"] == "qwen.gguf"
    assert summary["llms"]["llamacpp"]["models"] == ["qwen.gguf"]
    assert any(s["id"] == "jobs_scheduler" and s["enabled"] is True for s in summary["services"])
    assert len(summary["scripts"]) == 1
    assert summary["scripts"][0]["name"] == "Tunnel"


def test_startup_prepare_runs_enabled_scripts_and_stops_on_shutdown(monkeypatch):
    launched = []

    class FakeProc:
        pid = 4321

        def poll(self):
            return None

        def terminate(self):
            launched.append("terminated")

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(startup.subprocess, "Popen", lambda argv, **kw: launched.append(argv) or FakeProc())

    cfg = AppConfig()
    cfg.local_models.llamacpp_auto_start = False
    cfg.startup.scripts = [
        StartupScript(name="Helper", command="python helper.py --port 9000", enabled=True),
        StartupScript(name="Off", command="python off.py", enabled=False),
    ]

    startup.prepare(cfg)
    assert startup.llamacpp_startup_status()["state"] == "skipped"
    assert launched == [["python", "helper.py", "--port", "9000"]]
    assert startup._script_runtime(0)["state"] == "running"
    assert startup._script_runtime(1)["state"] == "skipped"

    startup.stop_startup_tasks()
    assert "terminated" in launched


def test_startup_api_endpoints_and_settings_update(monkeypatch):
    cfg = AppConfig()
    monkeypatch.setattr("myclaw.config.load_config", lambda *a, **k: cfg)
    monkeypatch.setattr("myclaw.web.local_models_api._files", lambda: [])
    monkeypatch.setattr("myclaw.web.local_models_api._llamacpp_state", lambda: {
        "running": False, "model": "", "pid": None, "started": 0, "url": "http://127.0.0.1:8080", "binary": ""
    })

    client = TestClient(app)
    res = client.get("/api/startup")
    assert res.status_code == 200
    body = res.json()
    assert "llms" in body and "services" in body and "scripts" in body

    r_missing = client.post("/api/startup/scripts/run", json={"index": 0})
    assert r_missing.status_code == 404


def test_llamacpp_profile_presets_and_override():
    from myclaw.config import LocalModelsConfig
    from myclaw.web.local_models_api import effective_llamacpp_args

    low = LocalModelsConfig(llamacpp_profile="low")
    bal = LocalModelsConfig(llamacpp_profile="balance")
    high = LocalModelsConfig(llamacpp_profile="high")
    custom = LocalModelsConfig(llamacpp_profile="low", llamacpp_extra_args="--jinja -c 4096")

    assert "-c 8192" in effective_llamacpp_args(low)
    assert "-c 16384" in effective_llamacpp_args(bal)
    assert "-c 32768" in effective_llamacpp_args(high) and "--load-mode mmap" in effective_llamacpp_args(high)
    assert effective_llamacpp_args(custom) == "--jinja -c 4096"


def test_recommended_models_state_reports_downloaded_downloading_and_not_downloaded(tmp_path):
    from myclaw.web.local_models_api import RECOMMENDED_MODELS, _downloads, _downloads_lock, _recommended_models_state

    with _downloads_lock:
        _downloads.clear()
    first = RECOMMENDED_MODELS[0]["name"]
    second = RECOMMENDED_MODELS[1]["name"]
    (tmp_path / first).write_bytes(b"gguf-bytes")
    (tmp_path / f"{second}.part").write_bytes(b"partial")

    rows = {r["name"]: r for r in _recommended_models_state(tmp_path)}
    assert rows[first]["state"] == "downloaded" and rows[first]["size"] == 10
    assert rows[second]["state"] == "downloading" and rows[second]["size"] == 7
    assert rows[RECOMMENDED_MODELS[2]["name"]]["state"] == "not_downloaded"


def test_hf_blob_normalization_and_shard_expansion(tmp_path):
    from myclaw.web.local_models_api import (
        RECOMMENDED_MODELS,
        _downloads,
        _downloads_lock,
        _expand_shard_urls,
        _normalize_download_url,
        _recommended_models_state,
    )

    blob = "https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/blob/main/UD-Q4_K_S/Qwen4-35B-A3B-UD-Q4_K_S-00001-of-00002.gguf"
    res = _normalize_download_url(blob)
    assert "/resolve/main/" in res

    shards = _expand_shard_urls(blob)
    assert shards == [
        "https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/resolve/main/UD-Q4_K_S/Qwen4-35B-A3B-UD-Q4_K_S-00001-of-00002.gguf",
        "https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/resolve/main/UD-Q4_K_S/Qwen4-35B-A3B-UD-Q4_K_S-00002-of-00002.gguf",
    ]

    with _downloads_lock:
        _downloads.clear()
    high = RECOMMENDED_MODELS[2]
    shard1 = high["files"][0]["name"]
    shard2 = high["files"][1]["name"]
    (tmp_path / shard1).write_bytes(b"part1")
    partial = {r["name"]: r for r in _recommended_models_state(tmp_path)}[high["name"]]
    assert partial["state"] == "partial"
    assert partial["downloaded_files"] == 1 and partial["total_files"] == 2

    (tmp_path / shard2).write_bytes(b"part2")
    complete = {r["name"]: r for r in _recommended_models_state(tmp_path)}[high["name"]]
    assert complete["state"] == "downloaded"
    assert complete["downloaded_files"] == 2 and complete["size"] == 10



