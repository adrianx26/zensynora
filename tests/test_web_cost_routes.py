"""Cost dashboard contract against the actual Web UI application."""

import sqlite3
from types import SimpleNamespace

from fastapi.testclient import TestClient


def test_web_ui_cost_routes_and_auth(monkeypatch):
    from myclaw import cost_tracker
    from myclaw.web import settings_api
    from myclaw.web.api import app

    def seeded_db():
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.execute(
            """CREATE TABLE usage_records (
                provider TEXT, model TEXT, prompt_tokens INTEGER,
                completion_tokens INTEGER, cost_usd REAL, timestamp TEXT, month_key TEXT
            )"""
        )
        db.execute(
            """INSERT INTO usage_records VALUES
                ('openai', 'gpt-test', 12, 8, 0.25, datetime('now'), strftime('%Y-%m', 'now'))"""
        )
        return db

    monkeypatch.setattr(cost_tracker, "_get_db", seeded_db)
    key = SimpleNamespace(get_secret_value=lambda: "web-admin")
    monkeypatch.setattr(settings_api, "load_config", lambda: SimpleNamespace(
        security=SimpleNamespace(admin_api_key=key)
    ))
    client = TestClient(app, client=("198.51.100.2", 1234))
    paths = [
        "/api/v1/costs/summary",
        "/api/v1/costs/by-provider",
        "/api/v1/costs/by-model?limit=10",
        "/api/v1/costs/timeline?days=30",
    ]
    try:
        for path in paths:
            assert client.get(path).status_code == 403
        responses = [client.get(path, headers={"X-API-Key": "web-admin", "X-ZenSynora-UI": "1"}) for path in paths]
        assert [response.status_code for response in responses] == [200] * 4
        summary, providers, models, timeline = [response.json() for response in responses]
        assert summary["total_cost_usd"] == 0.25
        assert summary["total_prompt_tokens"] == 12
        assert summary["total_completion_tokens"] == 8
        assert len(summary["tracked_months"]) == 1
        assert providers["rows"][0] == {
            "provider": "openai", "total_cost": 0.25, "total_prompt": 12,
            "total_completion": 8, "request_count": 1,
        }
        assert models["rows"][0] == {**providers["rows"][0], "model": "gpt-test"}
        assert timeline["rows"][0]["total_tokens"] == 20
        assert timeline["rows"][0]["total_cost"] == 0.25
    finally:
        client.close()
