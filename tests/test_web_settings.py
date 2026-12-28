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


def test_root_access_is_saved_and_applied(client):
    """2026-12-03: Settings → Security → "Run agents as ROOT" reaches the tools."""
    from myclaw.tools import core

    c, cfg_file = client
    assert core.root_access() is False
    r = c.put("/api/settings", json={"changes": {"security.agent_root_access": True}})
    assert r.status_code == 200, r.text
    assert json.loads(cfg_file.read_text(encoding="utf-8"))["security"]["agent_root_access"] is True
    # the settings save applies it to the tools at once (no restart)
    assert core.root_access() is True
    r = c.put("/api/settings", json={"changes": {"security.agent_root_access": False}})
    assert r.status_code == 200, r.text
    assert core.root_access() is False


# ── 2026-12-03: Settings → LLMs (shared model folder, llama.cpp, Ollama) ─────
@pytest.fixture
def llms(tmp_path, monkeypatch):
    """The LLMs router with the model folder in a temp dir and no real servers."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import myclaw.config as cfg_mod
    from myclaw.web import local_models_api, settings_api

    cfg_file = tmp_path / "config.json"
    monkeypatch.setattr(cfg_mod, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(settings_api, "CONFIG_FILE", cfg_file)
    cfg_mod._cached_config = None
    folder = tmp_path / "models"
    monkeypatch.setattr(local_models_api, "models_dir", lambda: folder)
    monkeypatch.setattr(local_models_api, "_ollama_models",
                        _async({"ok": False, "error": "not running", "models": []}))
    app = FastAPI()
    app.include_router(local_models_api.router)
    app.dependency_overrides[settings_api.require_local_or_admin] = lambda: None
    with TestClient(app) as c:
        yield c, folder
    cfg_mod._cached_config = None


def _async(value):
    async def inner(*_a, **_k):
        return value

    return inner


def test_llms_overview_lists_the_folder(llms):
    c, folder = llms
    folder.mkdir()
    (folder / "tiny.gguf").write_bytes(b"x" * 2048)
    (folder / "notes.txt").write_text("not a model", encoding="utf-8")
    r = c.get("/api/llms")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["folder"] == str(folder)
    names = {f["name"]: f for f in body["files"]}
    assert names["tiny.gguf"]["model"] is True and names["tiny.gguf"]["size"] == 2048
    assert names["notes.txt"]["model"] is False
    assert body["llamacpp"]["running"] is False
    assert body["ollama"]["ok"] is False


def test_llms_upload_download_and_delete(llms, monkeypatch):
    c, folder = llms
    r = c.post("/api/llms/upload?name=model.gguf", content=b"GGUF" * 100,
               headers={"Content-Type": "application/octet-stream"})
    assert r.status_code == 200, r.text
    assert (folder / "model.gguf").read_bytes() == b"GGUF" * 100

    # a download from a public address (the network is stubbed)
    import httpx
    import socket

    class FakeStream:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def raise_for_status(self):
            return None

        async def aiter_bytes(self, _n=0):
            yield b"DOWNLOADED"

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, *_a, **_k):
            return FakeStream()

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, **kwargs: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))
    ])
    r = c.post("/api/llms/download", json={"url": "https://example.com/other.gguf"})
    assert r.status_code == 200, r.text
    assert (folder / "other.gguf").read_bytes() == b"DOWNLOADED"

    r = c.delete("/api/llms/file/model.gguf")
    assert r.status_code == 200 and not (folder / "model.gguf").exists()
    assert c.delete("/api/llms/file/model.gguf").status_code == 404


def test_llms_refuses_a_path_outside_the_folder(llms):
    c, folder = llms
    folder.mkdir()
    r = c.post("/api/llms/upload?name=../escape.gguf", content=b"x")
    assert r.status_code == 200, r.text
    # the name is reduced to its base name, so nothing lands outside the folder
    assert (folder / "escape.gguf").exists()
    assert not (folder.parent / "escape.gguf").exists()
    assert c.delete("/api/llms/file/..%2Fescape.gguf").status_code in (200, 404)


def test_llms_upload_limit_is_a_setting(llms, monkeypatch):
    c, folder = llms
    from myclaw.web import local_models_api

    monkeypatch.setattr(local_models_api, "_max_bytes", lambda: 10)
    r = c.post("/api/llms/upload?name=big.gguf", content=b"x" * 100)
    assert r.status_code == 413
    assert not (folder / "big.gguf").exists()


def test_llms_llamacpp_start_needs_a_program(llms, monkeypatch):
    c, folder = llms
    folder.mkdir()
    (folder / "m.gguf").write_bytes(b"x")
    from myclaw.web import local_models_api

    monkeypatch.setattr(local_models_api, "_llamacpp_binary", lambda: "")
    r = c.post("/api/llms/llamacpp/start", json={"model": "m.gguf"})
    assert r.status_code == 400 and "llama-server was not found" in r.json()["detail"]
    assert c.post("/api/llms/llamacpp/start", json={"model": "missing.gguf"}).status_code == 404


def test_llms_split_gguf_only_first_shard_is_runnable(llms):
    c, folder = llms
    folder.mkdir()
    part1 = "Qwen4-35B-A3B-UD-Q4_K_S-00001-of-00002.gguf"
    part2 = "Qwen4-35B-A3B-UD-Q4_K_S-00002-of-00002.gguf"
    (folder / part1).write_bytes(b"x")
    (folder / part2).write_bytes(b"y")

    files = {f["name"]: f for f in c.get("/api/llms").json()["files"]}
    assert files[part1]["model"] is True
    assert files[part1]["runnable"] is True
    assert files[part1]["shard_index"] == 1
    assert files[part1]["shard_total"] == 2
    assert files[part2]["model"] is True
    assert files[part2]["runnable"] is False
    assert files[part2]["shard_index"] == 2
    assert files[part2]["shard_total"] == 2

    r = c.post("/api/llms/llamacpp/start", json={"model": part2})
    assert r.status_code == 400
    assert part1 in r.json()["detail"]


def test_llms_finds_per_user_llamacpp_installation(llms, tmp_path, monkeypatch):
    from myclaw.web import local_models_api

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(local_models_api.shutil, "which", lambda name: None)
    monkeypatch.setattr(local_models_api.Path, "home", lambda: tmp_path / "home")
    assert local_models_api._llamacpp_binary() == ""
    binary = tmp_path / "Programs" / "llama.cpp" / "llama-server.exe"
    binary.parent.mkdir(parents=True)
    binary.touch()
    assert local_models_api._llamacpp_binary() == str(binary)
    monkeypatch.setattr(local_models_api.shutil, "which", lambda name: "from-path")
    assert local_models_api._llamacpp_binary() == "from-path"


def test_llms_configured_binary_takes_priority(llms, tmp_path, monkeypatch):
    import myclaw.config as cfg_mod
    from myclaw.web import local_models_api

    configured = str(tmp_path / "custom" / "llama-server.exe")
    config = cfg_mod.AppConfig()
    config.local_models.llamacpp_binary = configured
    monkeypatch.setattr(cfg_mod, "load_config", lambda: config)
    monkeypatch.setattr(local_models_api.shutil, "which", lambda name: "from-path")
    assert local_models_api._llamacpp_binary() == configured


def test_llms_llamacpp_start_and_stop(llms, monkeypatch):
    c, folder = llms
    folder.mkdir()
    (folder / "m.gguf").write_bytes(b"x")
    from myclaw.web import local_models_api

    started = {}

    class FakeProc:
        pid = 4242

        def __init__(self, argv, **kw):
            started["argv"] = argv
            self.stdout = iter(["llama_model_loader: loaded\n"])

        def poll(self):
            return None

        def terminate(self):
            started["terminated"] = True

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(local_models_api, "_llamacpp_binary", lambda: "/usr/bin/llama-server")
    monkeypatch.setattr(local_models_api.subprocess, "Popen", FakeProc)
    r = c.post("/api/llms/llamacpp/start", json={"model": "m.gguf", "extra_args": "-ngl 99"})
    assert r.status_code == 200, r.text
    assert r.json()["running"] is True and r.json()["model"] == "m.gguf"
    argv = started["argv"]
    assert argv[0] == "/usr/bin/llama-server" and "-m" in argv and "-ngl" in argv
    assert str(folder / "m.gguf") in argv
    # a second start is refused while one runs
    assert c.post("/api/llms/llamacpp/start", json={"model": "m.gguf"}).status_code == 409
    r = c.post("/api/llms/llamacpp/stop")
    assert r.status_code == 200 and started.get("terminated") is True


def test_llms_ollama_pull_and_delete(llms, monkeypatch):
    c, _ = llms
    import httpx

    calls = []

    class FakeResponse:
        def raise_for_status(self):
            return None

        async def aiter_lines(self):
            yield json.dumps({"status": "pulling manifest"})
            yield json.dumps({"status": "success"})

    class FakeStream:
        async def __aenter__(self):
            return FakeResponse()

        async def __aexit__(self, *a):
            return False

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, method, url, **kw):
            calls.append((method, url, kw.get("json")))
            return FakeStream()

        async def request(self, method, url, **kw):
            calls.append((method, url, kw.get("json")))
            return FakeResponse()

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    r = c.post("/api/llms/ollama/pull", json={"model": "qwen2.5:0.5b"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "success"
    assert calls[0][1].endswith("/api/pull") and calls[0][2]["model"] == "qwen2.5:0.5b"
    r = c.delete("/api/llms/ollama/model/qwen2.5:0.5b")
    assert r.status_code == 200, r.text
    assert calls[-1][0] == "DELETE" and calls[-1][1].endswith("/api/delete")
    assert c.post("/api/llms/ollama/pull", json={"model": "bad name!"}).status_code == 400


def test_llms_test_reports_a_missing_server(llms):
    c, _ = llms
    r = c.post("/api/llms/test", json={"target": "llamacpp"})
    assert r.status_code == 200 and r.json()["ok"] is False
    assert "not running" in r.json()["error"]
    assert c.post("/api/llms/test", json={"target": "nope"}).status_code == 400


def test_llms_find_and_overview_diagnostics(llms, tmp_path, monkeypatch):
    import myclaw.config as cfg_mod
    from myclaw.web import local_models_api

    c, _ = llms
    config = cfg_mod.AppConfig()
    saved = []
    monkeypatch.setattr(cfg_mod, "load_config", lambda: config)
    monkeypatch.setattr(cfg_mod, "save_config", lambda cfg: saved.append(cfg.local_models.llamacpp_binary))

    fake_llama = str(tmp_path / "llama-server.exe")
    fake_ollama = str(tmp_path / "ollama.exe")
    monkeypatch.setattr(local_models_api.shutil, "which", lambda name: fake_llama if "llama-server" in name else fake_ollama)
    monkeypatch.setattr(
        local_models_api,
        "_probe_binary",
        lambda binary, parser: (True, "1.1.1-dev (build 12997)" if "llama-server" in binary else "0.40.21", ""),
    )

    r = c.post("/api/llms/find", json={"target": "all", "save": True})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["llamacpp"]["found"] is True
    assert body["llamacpp"]["binary"] == fake_llama
    assert body["llamacpp"]["version"] == "1.1.1-dev (build 12997)"
    assert body["llamacpp"]["saved"] is True
    assert saved == [fake_llama]
    assert body["ollama"]["found"] is True
    assert body["ollama"]["version"] == "0.40.21"

    ov = c.get("/api/llms").json()
    assert ov["llamacpp"]["ok"] is True
    assert ov["llamacpp"]["profile"] == "balance"
    assert "--jinja" in ov["llamacpp"]["effective_args"]
    assert ov["llamacpp"]["auto_start"] is False


def test_llms_install_llamacpp_downloads_and_verifies(llms, tmp_path, monkeypatch):
    import io
    import zipfile
    import httpx
    import myclaw.config as cfg_mod
    from myclaw.web import local_models_api

    c, _ = llms
    config = cfg_mod.AppConfig()
    monkeypatch.setattr(cfg_mod, "load_config", lambda: config)
    monkeypatch.setattr(cfg_mod, "save_config", lambda cfg: None)
    monkeypatch.setattr(local_models_api, "_find_llamacpp_working", lambda: ("", "", ""))
    install_dir = tmp_path / "bin" / "llama.cpp"
    monkeypatch.setattr(local_models_api, "_llamacpp_install_dir", lambda: install_dir)
    monkeypatch.setattr(local_models_api.platform, "system", lambda: "Windows")
    monkeypatch.setattr(local_models_api.platform, "machine", lambda: "AMD64")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("llama-server.exe", b"MZ-fake")
    archive_bytes = buf.getvalue()

    class FakeReleaseResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "tag_name": "b12997",
                "assets": [{
                    "name": "llama-b12997-bin-win-cpu-x64.zip",
                    "browser_download_url": "https://example.invalid/llama.zip",
                }],
            }

    class FakeDownloadStream:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def raise_for_status(self):
            return None

        async def aiter_bytes(self, _chunk):
            yield archive_bytes

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, **kw):
            return FakeReleaseResp()

        def stream(self, method, url, **kw):
            return FakeDownloadStream()

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(
        local_models_api,
        "_probe_binary",
        lambda binary, parser: (True, "1.1.1-dev (build 12997)", ""),
    )

    r = c.post("/api/llms/install", json={"target": "llamacpp"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["already_installed"] is False
    assert (install_dir / "llama-server.exe").is_file()
    assert config.local_models.llamacpp_binary == str(install_dir / "llama-server.exe")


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

