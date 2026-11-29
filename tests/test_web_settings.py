"""Web UI settings API: read/update config, secret handling, access guard."""
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    import myclaw.config as cfg_mod
    from myclaw.web import settings_api

    cfg_file = tmp_path / "config.json"
    monkeypatch.setattr(cfg_mod, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(settings_api, "CONFIG_FILE", cfg_file)
    cfg_mod._cached_config = None

    app = FastAPI()
    app.include_router(settings_api.router)
    yield TestClient(app), cfg_file
    cfg_mod._cached_config = None


def test_get_settings_masks_secrets(client):
    c, _ = client
    r = c.get("/api/settings")
    assert r.status_code == 200
    body = r.json()
    assert "ollama" in body["providers"]
    assert body["config"]["providers"]["openai"]["api_key"] == ""
    assert "providers.openai.api_key" in body["secret_paths"]


def test_update_writes_config_and_keeps_secret_when_blank(client):
    c, cfg_file = client
    r = c.put("/api/settings", json={"changes": {
        "agents.defaults.model": "qwen3",
        "providers.openai.api_key": "sk-abc",
    }})
    assert r.status_code == 200, r.text
    saved = json.loads(cfg_file.read_text())
    assert saved["agents"]["defaults"]["model"] == "qwen3"
    assert saved["providers"]["openai"]["api_key"] == "sk-abc"

    # Empty secret in a later save means "keep".
    c.put("/api/settings", json={"changes": {"providers.openai.api_key": ""}})
    assert json.loads(cfg_file.read_text())["providers"]["openai"]["api_key"] == "sk-abc"
    assert "providers.openai.api_key" in c.get("/api/settings").json()["secrets_set"]

    # Explicit clear removes it.
    c.put("/api/settings", json={"changes": {}, "clear_secrets": ["providers.openai.api_key"]})
    assert json.loads(cfg_file.read_text())["providers"]["openai"]["api_key"] == ""


def test_rejects_unknown_paths_and_providers(client):
    c, _ = client
    assert c.put("/api/settings", json={"changes": {"nope.x": 1}}).status_code == 400
    assert c.put("/api/settings", json={"changes": {"agents.defaults.provider": "bogus"}}).status_code == 400
    bad_agent = {"agents.named": [{"name": "default", "model": "m"}]}
    assert c.put("/api/settings", json={"changes": bad_agent}).status_code == 400


def test_knowledge_decision_settings_require_a_loopback_model(client):
    c, _ = client
    missing_model = c.put("/api/settings", json={"changes": {
        "knowledge.decision_mode": "local",
    }})
    assert missing_model.status_code == 400
    assert "Choose a local model" in missing_model.json()["detail"]

    remote = c.put("/api/settings", json={"changes": {
        "knowledge.decision_mode": "local",
        "knowledge.decision_provider": "llamacpp",
        "knowledge.decision_model": "small",
        "providers.llamacpp.base_url": "https://example.com/v1",
    }})
    assert remote.status_code == 400
    assert "loopback" in remote.json()["detail"]

    saved = c.put("/api/settings", json={"changes": {
        "knowledge.decision_mode": "rules_then_local",
        "knowledge.decision_provider": "ollama",
        "knowledge.decision_model": "small-local",
    }})
    assert saved.status_code == 200
    assert c.get("/api/settings").json()["config"]["knowledge"]["decision_model"] == "small-local"


def test_cloud_decisions_require_explicit_cloud_strategy(client, monkeypatch):
    from myclaw.knowledge import decision

    monkeypatch.setattr(decision, "set_options", lambda **kwargs: None)
    c, _ = client
    change = {"knowledge.decision_provider": "openai", "knowledge.decision_model": "gpt-4o-mini"}
    assert c.put("/api/settings", json={"changes": {**change, "knowledge.decision_mode": "local"}}).status_code == 400
    assert c.put("/api/settings", json={"changes": {
        **change, "knowledge.decision_mode": "cloud",
    }}).status_code == 400
    saved = c.put("/api/settings", json={"changes": {
        **change, "knowledge.decision_mode": "cloud", "providers.openai.api_key": "test-key",
    }})
    assert saved.status_code == 200, saved.text
    assert c.get("/api/settings").json()["config"]["knowledge"]["decision_mode"] == "cloud"
    assert c.put("/api/settings", json={"changes": {
        "knowledge.decision_provider": "ollama",
    }}).status_code == 400


def test_decision_download_rejects_bad_names_and_remote_server(client):
    c, _ = client
    assert c.post("/api/settings/decision-download", json={"model": "../bad name"}).status_code == 400
    assert c.put("/api/settings", json={"changes": {
        "providers.ollama.base_url": "https://example.com",
    }}).status_code == 200
    response = c.post("/api/settings/decision-download", json={"model": "qwen2.5:0.5b"})
    assert response.status_code == 400
    assert "loopback" in response.json()["detail"]


def test_decision_download_routes_report_success(client, monkeypatch):
    import time
    from myclaw.web import settings_api

    class Stream:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def raise_for_status(self):
            pass

        async def aiter_lines(self):
            yield '{"status":"success"}'

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def stream(self, *args, **kwargs):
            return Stream()

    monkeypatch.setattr(settings_api, "_decision_download_task", None)
    monkeypatch.setattr(settings_api, "_decision_download", {"state": "idle"})
    monkeypatch.setattr(settings_api.httpx, "AsyncClient", Client)
    c, _ = client
    with c:
        assert c.post("/api/settings/decision-download", json={"model": "qwen2.5:0.5b"}).status_code == 200
        deadline = time.monotonic() + 2
        status = c.get("/api/settings/decision-download").json()
        while status["state"] == "downloading" and time.monotonic() < deadline:
            time.sleep(0.01)
            status = c.get("/api/settings/decision-download").json()
        assert status["state"] == "complete"


@pytest.mark.asyncio
async def test_decision_download_streams_and_reports_completion(monkeypatch):
    from myclaw.web import settings_api
    from myclaw import provider

    requests = []

    class Stream:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def raise_for_status(self):
            pass

        async def aiter_lines(self):
            yield '{"status":"pulling"}'
            yield '{"status":"success"}'

    class Client:
        def __init__(self, **kwargs):
            assert kwargs["trust_env"] is False
            assert kwargs["follow_redirects"] is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def stream(self, method, url, **kwargs):
            requests.append((method, url, kwargs["json"]))
            return Stream()

    monkeypatch.setattr(settings_api, "_decision_download_task", None)
    monkeypatch.setattr(settings_api, "_decision_download", {"state": "idle"})
    monkeypatch.setattr(settings_api.httpx, "AsyncClient", Client)
    monkeypatch.setattr(provider, "provider_endpoint", lambda *_: {
        "base_url": "http://localhost:11434", "api_key": ""})
    response = await settings_api.decision_download(settings_api.DecisionDownload(model="qwen2.5:0.5b"))
    assert response["state"] == "downloading"
    await settings_api._decision_download_task
    assert (await settings_api.decision_download_status())["state"] == "complete"
    assert requests == [("POST", "http://127.0.0.1:11434/api/pull",
                         {"model": "qwen2.5:0.5b", "stream": True})]


@pytest.mark.asyncio
async def test_decision_download_reports_ollama_failure(monkeypatch):
    from myclaw.web import settings_api
    from myclaw import provider

    class FailedStream:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def raise_for_status(self):
            pass

        async def aiter_lines(self):
            yield '{"error":"model not found"}'

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def stream(self, *args, **kwargs):
            return FailedStream()

    monkeypatch.setattr(settings_api, "_decision_download_task", None)
    monkeypatch.setattr(settings_api, "_decision_download", {"state": "idle"})
    monkeypatch.setattr(settings_api.httpx, "AsyncClient", Client)
    monkeypatch.setattr(provider, "provider_endpoint", lambda *_: {
        "base_url": "http://127.0.0.1:11434", "api_key": ""})
    await settings_api.decision_download(settings_api.DecisionDownload(model="missing"))
    await settings_api._decision_download_task
    status = await settings_api.decision_download_status()
    assert status["state"] == "failed"
    assert "model not found" in status["message"]


def test_remote_clients_are_refused(client):
    from myclaw.web import settings_api

    c, _ = client
    app = c.app
    remote = TestClient(app, client=("192.168.1.50", 5000))
    assert remote.get("/api/settings").status_code == 403
    assert settings_api  # imported for clarity


def test_chat_changes_an_agents_provider_and_model(client):
    """2026-11-08: the chat window sets each agent's provider and model (through the normal save)."""
    c, cfg_file = client
    c.put("/api/settings", json={"changes": {"agents.named": [
        {"name": "Mindy", "provider": "lmstudio", "model": "qwen"}, {"name": "Coder", "model": "llama3.2"}]}})
    rows = {a["agent"]: a for a in c.get("/api/settings/agent-models").json()["agents"]}
    assert rows["Mindy"]["provider"] == "lmstudio" and rows["Coder"]["inherits"]
    assert "openrouter" in c.get("/api/settings/agent-models").json()["providers"]
    r = c.put("/api/settings/agent-model", json={"agent": "Mindy", "provider": "openrouter", "model": "qwen/qwen3-32b"})
    assert r.status_code == 200, r.text
    saved = json.loads(cfg_file.read_text())
    mindy = [a for a in saved["agents"]["named"] if a["name"] == "Mindy"][0]
    assert (mindy["provider"], mindy["model"]) == ("openrouter", "qwen/qwen3-32b")
    assert [a["name"] for a in saved["agents"]["named"]] == ["Mindy", "Coder"]   # the others untouched
    assert c.put("/api/settings/agent-model", json={"agent": "default", "provider": "ollama", "model": "qwen3"}).status_code == 200
    assert json.loads(cfg_file.read_text())["agents"]["defaults"]["model"] == "qwen3"
    assert c.put("/api/settings/agent-model", json={"agent": "Ghost", "provider": "ollama", "model": "x"}).status_code == 404
    assert c.put("/api/settings/agent-model", json={"agent": "Mindy", "provider": "nope", "model": "x"}).status_code == 400
    assert c.put("/api/settings/agent-model", json={"agent": "Mindy", "provider": "ollama", "model": " "}).status_code == 400


def test_damage_control_run_command_direct_and_policy_and_guards(client):
    c, _ = client

    # Blank command rejected
    assert c.post("/api/settings/damage-control/run", json={"command": "   "}).status_code == 400

    # Direct operator command works on localhost with UI header
    direct = c.post("/api/settings/damage-control/run", json={"command": "echo hello-dc", "mode": "direct"})
    assert direct.status_code == 200, direct.text
    body = direct.json()
    assert body["ok"] is True
    assert body["mode"] == "direct"
    assert body["exit_code"] == 0
    assert "hello-dc" in body["output"]

    # Policy mode checks agent shell rules (blocks python interpreter)
    blocked = c.post("/api/settings/damage-control/run", json={"command": "python -V", "mode": "policy"})
    assert blocked.status_code == 200
    assert blocked.json()["ok"] is False
    assert blocked.json()["mode"] == "policy"

    # Missing UI header is refused
    plain = TestClient(c.app, headers={})
    assert plain.post("/api/settings/damage-control/run", json={"command": "echo no"}).status_code == 403

    # Remote client without admin key is refused
    remote = TestClient(c.app, client=("192.168.1.50", 5000))
    assert remote.post("/api/settings/damage-control/run", json={"command": "echo no"}).status_code == 403

