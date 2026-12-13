from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient


def _create_index(base: str = "default"):
    from myclaw.knowledge.db import KnowledgeDB

    with KnowledgeDB(base) as db:
        db.create_entity("Test", "test", "test.md")


def test_database_maintenance_checks_and_optimizes(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    _create_index()
    from myclaw.knowledge.maintenance import inspect_database, maintain_database

    before = inspect_database("default")
    result = maintain_database("default", ["quick_check", "optimize", "analyze", "checkpoint"])

    assert before["exists"] is True
    assert before["size_bytes"] > 0
    assert result["quick_check"]["ok"] is True
    assert result["quick_check"]["messages"] == ["ok"]
    assert result["optimize"]["ok"] is True
    assert result["analyze"]["ok"] is True
    assert result["checkpoint"]["ok"] is True
    assert result["database"]["exists"] is True


def test_database_maintenance_requires_vacuum_confirmation(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    _create_index()
    from myclaw.knowledge.maintenance import maintain_database

    try:
        maintain_database("default", ["vacuum"])
    except ValueError as exc:
        assert "confirmation" in str(exc)
    else:
        raise AssertionError("VACUUM was not refused")


def test_maintenance_api_reports_database_and_job(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    _create_index()
    from myclaw.web import knowledge_health_api

    monkeypatch.setattr(
        knowledge_health_api,
        "_spawn_maintenance",
        lambda base, job: knowledge_health_api._run_maintenance(base, job),
    )
    app = FastAPI()
    app.include_router(knowledge_health_api.router)
    client = TestClient(app)

    status = client.get("/api/knowledge/maintenance")
    assert status.status_code == 200
    assert status.json()["database"]["exists"] is True

    started = client.post(
        "/api/knowledge/maintenance",
        json={"actions": ["quick_check", "optimize"], "vacuum_confirmed": False},
    )
    assert started.status_code == 202
    assert started.json()["job"]["status"] in {"running", "done"}
    completed = client.get("/api/knowledge/maintenance").json()["job"]
    assert completed["status"] == "done"
    assert completed["result"]["quick_check"]["ok"] is True
