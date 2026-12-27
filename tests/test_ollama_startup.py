import asyncio
import json
import threading

import httpx
import pytest

from myclaw.config import AppConfig
from myclaw import ollama_startup as startup


def _client(monkeypatch, handler):
    client = httpx.Client(transport=httpx.MockTransport(handler), trust_env=False)
    monkeypatch.setattr(startup.httpx, "Client", lambda **kwargs: client)


def test_fresh_default_and_saved_model_are_preserved():
    assert AppConfig().agents.defaults.provider == "ollama"
    assert AppConfig().agents.defaults.model == "phi4-mini"
    saved = AppConfig.model_validate({"agents": {"defaults": {
        "provider": "ollama", "model": "qwen3:8b",
    }}})
    assert saved.agents.defaults.model == "qwen3:8b"


def test_existing_server_warms_configured_model_without_starting_process(monkeypatch):
    config = AppConfig()
    config.agents.defaults.model = "qwen3:8b"
    config.providers.ollama.keep_alive = "10m"
    calls = []

    def handle(request):
        body = json.loads(request.content) if request.content else None
        calls.append((request.url.path, body))
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.21"})
        if request.url.path == "/api/generate":
            return httpx.Response(200, json={"done": True})
        return httpx.Response(200, json={})

    _client(monkeypatch, handle)
    monkeypatch.setattr(startup.subprocess, "Popen", lambda *a, **k: pytest.fail("server already running"))
    startup.prepare(config)
    assert calls == [
        ("/api/version", None),
        ("/api/show", {"model": "qwen3:8b"}),
        ("/api/generate", {"model": "qwen3:8b", "prompt": "", "stream": False, "keep_alive": "10m"}),
    ]
    assert startup.startup_status()["state"] == "ready"


@pytest.mark.parametrize("cpu_only", [True, False])
def test_unavailable_local_server_is_started_with_requested_cpu_mode(monkeypatch, tmp_path, cpu_only):
    import myclaw.config as config_module

    config = AppConfig()
    config.local_models.ollama_cpu_only = cpu_only
    config.providers.ollama.base_url = "http://127.0.0.1:12345"
    calls = []
    probes = 0

    def handle(request):
        nonlocal probes
        calls.append(request.url.path)
        if request.url.path == "/api/version":
            probes += 1
            if probes == 1:
                raise httpx.ConnectError("not running", request=request)
            return httpx.Response(200, json={"version": "1"})
        if request.url.path == "/api/generate":
            return httpx.Response(200, json={"done": True})
        return httpx.Response(200, json={})

    _client(monkeypatch, handle)
    monkeypatch.setattr(config_module, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(startup, "_binary", lambda: "ollama")
    monkeypatch.delenv("OLLAMA_LLM_LIBRARY", raising=False)
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    launches = []

    class Process:
        def poll(self):
            return None

    def launch(argv, **kwargs):
        launches.append((argv, kwargs))
        return Process()

    monkeypatch.setattr(startup.subprocess, "Popen", launch)
    startup.prepare(config)
    assert calls == ["/api/version", "/api/version", "/api/show", "/api/generate"]
    assert launches[0][0] == ["ollama", "serve"]
    env = launches[0][1]["env"]
    assert env["OLLAMA_HOST"] == "127.0.0.1:12345"
    assert env.get("OLLAMA_LLM_LIBRARY") == ("cpu" if cpu_only else None)
    assert env.get("CUDA_VISIBLE_DEVICES") == ("-1" if cpu_only else None)
    assert startup.startup_status()["state"] == "ready"


def test_missing_model_reports_pull_instructions_without_downloading(monkeypatch):
    config = AppConfig()
    calls = []

    def handle(request):
        calls.append(request.url.path)
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "1"})
        return httpx.Response(404, json={"error": "model not found"})

    _client(monkeypatch, handle)
    startup.prepare(config)
    assert calls == ["/api/version", "/api/show"]
    assert startup.startup_status() == {
        "state": "error",
        "message": "Model phi4-mini is not installed. Pull it in Settings → LLMs or run `ollama pull phi4-mini`.",
    }


@pytest.mark.parametrize("setting", ["disabled", "provider", "remote", "cloud"])
def test_skips_disabled_other_providers_and_remote_endpoints(monkeypatch, setting):
    config = AppConfig()
    if setting == "disabled":
        config.local_models.ollama_auto_start = False
    elif setting == "provider":
        config.agents.defaults.provider = "openai"
    elif setting == "remote":
        config.providers.ollama.base_url = "https://example.com"
    else:
        config.agents.defaults.model = "other:cloud"
    monkeypatch.setattr(startup.httpx, "Client", lambda **kwargs: pytest.fail("must not access endpoint"))
    startup.prepare(config)
    assert startup.startup_status()["state"] == "skipped"


def test_server_error_does_not_launch_a_second_server(monkeypatch):
    config = AppConfig()
    _client(monkeypatch, lambda request: httpx.Response(403, request=request))
    monkeypatch.setattr(startup.subprocess, "Popen", lambda *a, **k: pytest.fail("must not launch"))
    startup.prepare(config)
    assert startup.startup_status()["state"] == "error"
    assert "403" in startup.startup_status()["message"]


def test_invalid_warmup_response_is_reported(monkeypatch):
    def handle(request):
        if request.url.path == "/api/version":
            return httpx.Response(200, json={"version": "1"})
        if request.url.path == "/api/generate":
            return httpx.Response(200, json={"error": "could not load"})
        return httpx.Response(200, json={})

    _client(monkeypatch, handle)
    startup.prepare(AppConfig())
    assert startup.startup_status()["state"] == "error"
    assert "could not load" in startup.startup_status()["message"]


def test_no_warmup_when_model_keep_alive_is_zero(monkeypatch):
    config = AppConfig()
    config.providers.ollama.keep_alive = "0"
    calls = []

    def handle(request):
        calls.append(request.url.path)
        return httpx.Response(200, json={"version": "1"})

    _client(monkeypatch, handle)
    startup.prepare(config)
    assert calls == ["/api/version", "/api/show"]
    assert "warm-up is disabled" in startup.startup_status()["message"]


def test_missing_executable_reports_action(monkeypatch):
    config = AppConfig()

    def offline(request):
        raise httpx.ConnectError("not running", request=request)

    _client(monkeypatch, offline)
    monkeypatch.setattr(startup, "_binary", lambda: None)
    startup.prepare(config)
    assert "Install Ollama" in startup.startup_status()["message"]


def test_background_preparation_is_nonblocking_and_not_duplicated(monkeypatch):
    entered = threading.Event()
    finish = threading.Event()
    calls = []

    def prepare(config):
        calls.append(config)
        entered.set()
        assert finish.wait(5)

    monkeypatch.setattr(startup, "prepare", prepare)
    monkeypatch.setattr(startup, "_thread", None)
    config = AppConfig()
    try:
        startup.start_background(config)
        assert entered.wait(1)
        startup.start_background(config)
        assert calls == [config]
    finally:
        finish.set()
        startup._thread.join(timeout=5)


def test_unexpected_background_failure_is_reported(monkeypatch, caplog):
    def fail(config):
        raise RuntimeError("unexpected failure")

    monkeypatch.setattr(startup, "prepare", fail)
    startup._run_worker(AppConfig())
    assert startup.startup_status()["state"] == "error"
    assert "unexpected failure" in caplog.text


def test_successful_pull_of_default_model_retries_startup(monkeypatch):
    from myclaw.web import local_models_api

    config = AppConfig()
    monkeypatch.setattr(local_models_api, "_config", lambda: config)
    monkeypatch.setattr(local_models_api, "_ollama_endpoint", lambda: {"url": "http://localhost:11434", "key": ""})
    monkeypatch.setattr(local_models_api, "_ollama_headers", lambda: {})
    calls = []
    monkeypatch.setattr(startup, "start_background", calls.append)
    client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"status": "success"})
    ))
    monkeypatch.setattr(local_models_api.httpx, "AsyncClient", lambda **kwargs: client)
    result = asyncio.run(local_models_api.ollama_pull(local_models_api.OllamaPull(model="phi4-mini:latest")))
    assert result["status"] == "success"
    assert calls == [config]


def test_web_startup_dispatches_background_worker(monkeypatch):
    from myclaw.web import api

    config = AppConfig()
    calls = []
    monkeypatch.setattr(api, "load_config", lambda: config)
    monkeypatch.setattr(startup, "start_background", calls.append)
    asyncio.run(api._start_default_ollama())
    assert calls == [config]


def test_timeout_terminates_spawned_ollama_process(monkeypatch, tmp_path):
    terminated = []

    class FakeProc:
        returncode = None

        def poll(self):
            return None

        def terminate(self):
            terminated.append("terminate")

        def wait(self, timeout=None):
            return 0

    def offline(request):
        raise httpx.ConnectError("not running", request=request)

    _client(monkeypatch, offline)
    monkeypatch.setattr(startup, "_binary", lambda: "ollama")
    monkeypatch.setattr("myclaw.config.CONFIG_DIR", tmp_path)
    monkeypatch.setattr(startup.subprocess, "Popen", lambda *a, **kw: FakeProc())
    ticks = iter([0.0, 31.0])
    monkeypatch.setattr(startup.time, "monotonic", lambda: next(ticks, 31.0))

    startup.prepare(AppConfig())
    assert terminated == ["terminate"]
    assert startup.startup_status()["state"] == "error"

