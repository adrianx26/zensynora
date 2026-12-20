import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


@pytest.mark.parametrize("action", ["setup", "verify", "disable"])
def test_unavailable_mfa_returns_http_503(monkeypatch, action):
    from myclaw.web import api

    monkeypatch.setattr(api._mfa, "is_available", lambda: False)
    app = FastAPI()
    app.add_api_route(f"/mfa/{action}", getattr(api, f"mfa_{action}"), methods=["POST"])

    response = TestClient(app).post(f"/mfa/{action}", params={"user_id": "user", "code": "123456"})

    assert response.status_code == 503
    assert response.json()["detail"].startswith("MFA not available")
