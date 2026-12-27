"""Security regression tests for APIServer auth and SSRF redirect guards."""

from __future__ import annotations

from datetime import datetime
import pytest
from fastapi.testclient import TestClient

from myclaw.api_server import APIKey, APIServer


def _make_client():
    srv = APIServer(agent_registry={})
    srv._api_keys["valid-key"] = APIKey(
        key="valid-key",
        name="tester",
        created_at=datetime.now(),
        permissions=["read", "write"],
        active=True,
    )
    return TestClient(srv.create_app())


def test_api_server_rejects_unauthenticated_agent_tool_and_memory_routes():
    client = _make_client()
    for method, path, kwargs in [
        ("GET", "/api/v1/agents", {}),
        ("POST", "/api/v1/agents/unknown/execute", {"json": {"message": "hi"}}),
        ("GET", "/api/v1/tools", {}),
        ("POST", "/api/v1/tools/execute", {"json": {"tool": "shell", "params": {}}}),
        ("GET", "/api/v1/memory/history", {}),
        ("POST", "/api/v1/memory/add", {"json": {"role": "user", "content": "hi"}}),
    ]:
        res = client.request(method, path, **kwargs)
        assert res.status_code == 401, (method, path, res.status_code)

    headers = {"X-API-Key": "valid-key"}
    assert client.get("/api/v1/agents", headers=headers).status_code == 200
    assert client.get("/api/v1/tools", headers=headers).status_code == 200
    assert client.get("/api/v1/memory/history", headers=headers).status_code == 200


def test_api_server_websocket_requires_valid_key_and_origin():
    from starlette.websockets import WebSocketDisconnect

    client = _make_client()
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws"):
            pass

    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(
            "/ws?api_key=valid-key",
            headers={"origin": "https://evil.example"},
        ):
            pass

    with client.websocket_connect("/ws", headers={"x-api-key": "valid-key"}) as ws:
        ws.send_json({"type": "ping"})
        assert ws.receive_json()["type"] == "pong"


@pytest.mark.asyncio
async def test_browse_blocks_redirect_to_loopback(monkeypatch):
    import httpx
    from myclaw.tools import web

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "http://127.0.0.1:8080/secret"})

    monkeypatch.setattr(web, "_is_safe_url", lambda u: (not u.startswith("http://127.0.0.1"), "blocked loopback"))
    transport = httpx.MockTransport(handler)
    orig_client = httpx.AsyncClient
    monkeypatch.setattr(
        web.httpx,
        "AsyncClient",
        lambda **kw: orig_client(transport=transport, **{k: v for k, v in kw.items() if k != "transport"}),
    )

    out = await web.browse("https://example.com/start")
    assert "Error:" in out and "blocked loopback" in out
