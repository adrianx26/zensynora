"""Shared pytest hooks."""
import asyncio
import atexit
import ipaddress
import os
import shutil
import socket
import sys
import uuid
import weakref
from pathlib import Path

import pytest


# Test modules import application modules during collection. Isolate that phase
# too, before any application module can capture a real user's home path.
_COLLECTION_HOME = Path(__file__).resolve().parents[1] / f".pytest-home-{uuid.uuid4().hex}"
_COLLECTION_HOME.mkdir()
atexit.register(shutil.rmtree, _COLLECTION_HOME, ignore_errors=True)
os.environ["HOME"] = os.environ["USERPROFILE"] = str(_COLLECTION_HOME)
os.environ.pop("MYCLAW_HOME", None)
os.environ.pop("ZENSYNORA_HOME", None)
os.environ.pop("MYCLAW_BACKUP_DIR", None)
os.environ.pop("MYCLAW_LOG_FILE", None)
os.environ["MYCLAW_ENV_FILE"] = str(_COLLECTION_HOME / "absent.env")
os.environ["HF_HOME"] = str(_COLLECTION_HOME / "huggingface")
os.environ["XDG_CACHE_HOME"] = str(_COLLECTION_HOME / ".cache")
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["TRANSFORMERS_OFFLINE"] = "1"
os.environ["HF_DATASETS_OFFLINE"] = "1"

_CONNECT = socket.socket.connect
_CONNECT_EX = socket.socket.connect_ex
_LISTEN = socket.socket.listen
_GETADDRINFO = socket.getaddrinfo
_LISTENERS = weakref.WeakSet()


def _check_host(host):
    if isinstance(host, bytes):
        host = host.decode("ascii")
    if host:
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = host.lower() == "localhost"
        if not loopback:
            raise RuntimeError(f"Network disabled in tests: {host}")


def _guarded_connect(original, sock, address):
    if isinstance(address, tuple):
        _check_host(address[0])
        if not _is_test_listener(address):
            raise ConnectionRefusedError("Only test-owned loopback listeners are allowed")
    elif sock.family == socket.AF_UNIX:
        if not _is_test_listener(address):
            raise ConnectionRefusedError("Only test-owned Unix listeners are allowed")
    return original(sock, address)


def _is_test_listener(address):
    for listener in list(_LISTENERS):
        try:
            bound = listener.getsockname()
            if isinstance(address, tuple) and isinstance(bound, tuple) and bound[1] == address[1]:
                return True
            if not isinstance(address, tuple) and bound == address:
                return True
        except OSError:
            continue
    return False


def _guarded_listen(sock, *args):
    result = _LISTEN(sock, *args)
    _LISTENERS.add(sock)
    return result


def _guarded_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    # Numeric resolution never contacts DNS, including legacy IPv4 forms.
    normalized = host.decode("ascii") if isinstance(host, bytes) else host
    if normalized and str(normalized).lower() != "localhost":
        try:
            ipaddress.ip_address(normalized)
        except ValueError:
            try:
                socket.inet_aton(normalized)
            except OSError:
                _check_host(normalized)
        flags |= socket.AI_NUMERICHOST
    return _GETADDRINFO(host, port, family, type, proto, flags)


def pytest_addoption(parser):
    parser.addoption("--run-integration", action="store_true", help="allow explicitly marked live integration tests")


def pytest_configure(config):
    config.addinivalue_line("markers", "integration: requires live network or external services")
    # Keep the guard installed across collection and fixture teardown, when
    # background workers can still be active.
    socket.socket.connect = lambda sock, address: _guarded_connect(_CONNECT, sock, address)
    socket.socket.connect_ex = lambda sock, address: _guarded_connect(_CONNECT_EX, sock, address)
    socket.socket.listen = _guarded_listen
    socket.getaddrinfo = _guarded_getaddrinfo


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_teardown(item, nextitem):
    yield
    homes = getattr(item, "_isolated_homes", ())
    for home in sorted(homes, key=lambda path: len(path.parts), reverse=True):
        # Other fixtures may undo patches after ours, restoring values captured
        # when a module was first imported inside this test.
        _rebase_module_paths(home, _COLLECTION_HOME)


def _rebase_module_paths(old, new, patch=None):
    """Rebase import-time application Path constants, including imported aliases."""
    for name, module in list(sys.modules.items()):
        if not module or not (name == "myclaw" or name.startswith("myclaw.") or
                              name == "updater" or name.startswith("updater.") or
                              name.startswith("test_") or name.startswith("tests.")):
            continue
        for key, value in list(vars(module).items()):
            is_string = isinstance(value, str)
            if not isinstance(value, Path) and not (is_string and value.startswith(str(old) + os.sep)):
                continue
            try:
                relative = Path(value).relative_to(old)
            except ValueError:
                continue
            replacement = new / relative
            if is_string:
                replacement = str(replacement)
            if patch:
                patch.setattr(module, key, replacement)
            else:
                setattr(module, key, replacement)


@pytest.fixture(autouse=True)
def _isolated_home_and_network(request, tmp_path, monkeypatch):
    if request.node.get_closest_marker("integration") and not request.config.getoption("--run-integration"):
        pytest.skip("live integration requires --run-integration")
    home = tmp_path / "_isolated_home"
    home.mkdir(exist_ok=True)
    request.node._isolated_homes = {home}
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("MYCLAW_HOME", raising=False)
    monkeypatch.delenv("ZENSYNORA_HOME", raising=False)
    monkeypatch.delenv("MYCLAW_BACKUP_DIR", raising=False)
    monkeypatch.delenv("MYCLAW_LOG_FILE", raising=False)
    monkeypatch.setenv("MYCLAW_ENV_FILE", str(home / "absent.env"))
    monkeypatch.setenv("HF_HOME", str(home / "huggingface"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))
    # Existing fixtures commonly change HOME only. Keep the native Windows
    # Path.home() view in sync, rather than changing Path.home's semantics.
    setenv = monkeypatch.setenv

    def setenv_with_profile(name, value, prepend=None):
        if name == "HOME" and prepend is None:
            candidate = Path(str(value))
            if candidate.is_relative_to(tmp_path):
                request.node._isolated_homes.add(candidate)
        if name == "HOME" and os.name == "nt":
            setenv("USERPROFILE", value, prepend=prepend)
        setenv(name, value, prepend=prepend)

    monkeypatch.setattr(monkeypatch, "setenv", setenv_with_profile)
    _rebase_module_paths(_COLLECTION_HOME, home, monkeypatch)
    from myclaw import config
    monkeypatch.setattr(config, "_cached_config", None)
    monkeypatch.setattr(config, "_config_mtime", None)

    if request.node.get_closest_marker("integration") and request.config.getoption("--run-integration"):
        monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
        monkeypatch.delenv("TRANSFORMERS_OFFLINE", raising=False)
        monkeypatch.delenv("HF_DATASETS_OFFLINE", raising=False)
        monkeypatch.setattr(socket.socket, "connect", _CONNECT)
        monkeypatch.setattr(socket.socket, "connect_ex", _CONNECT_EX)
        monkeypatch.setattr(socket.socket, "listen", _LISTEN)
        monkeypatch.setattr(socket, "getaddrinfo", _GETADDRINFO)
    try:
        yield
    finally:
        # Modules first imported during a test must not retain its home.
        _rebase_module_paths(home, _COLLECTION_HOME)


def pytest_sessionfinish(session, exitstatus):
    # Pooled aiosqlite connections run on non-daemon threads; close them so
    # the pytest process can exit instead of hanging after the summary line.
    try:
        from myclaw.memory import AsyncSQLitePool

        if AsyncSQLitePool._states:
            asyncio.run(AsyncSQLitePool.close_all())
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _isolate_knowledge_state(request, tmp_path, monkeypatch):
    """Keep KB tests independent despite process-wide caches and workers."""
    name = Path(str(request.node.fspath)).name
    if not (name.startswith("test_kb") or name.startswith("test_knowledge")):
        yield
        return

    # Several callers use Path.home() while the knowledge storage layer checks
    # HOME first.  Keep both views pointed at the same disposable directory.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("MYCLAW_HOME", raising=False)

    from myclaw import config
    from myclaw.knowledge import (
        benchmarks, decay, recall, relevance, semantic, storage, sync, usage, watch,
    )

    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path / ".myclaw")
    monkeypatch.setattr(config, "CONFIG_FILE", config.CONFIG_DIR / "config.json")
    monkeypatch.setattr(config, "_cached_config", None)
    monkeypatch.setattr(config, "_config_mtime", None)

    def reset_runtime():
        config._cached_config = None
        config._config_mtime = None
        sync.clear_note_cache()
        sync.reset_sync_failures()
        benchmarks.clear_cache()
        semantic._stop_worker()
        if isinstance(getattr(semantic, "_WORKER", None), semantic._Worker):
            semantic._WORKER = semantic._Worker()
        semantic._reset_caches()
        semantic._OPTIONS.clear()
        semantic._OPTIONS.update({
            "semantic_search": True,
            "embedding_model": semantic.DEFAULT_MODEL,
            "kb_enabled": False,
            "min_score": 0.0,
            "fusion_fts_weight": semantic.FUSION_FTS_WEIGHT,
            "fusion_sem_weight": semantic.FUSION_SEM_WEIGHT,
            "fusion_keep_fts": semantic.FUSION_KEEP_FTS,
            "chunk_chars": 0,
            "chunk_overlap": semantic.CHUNK_OVERLAP,
        })
        semantic._APPLIED = False
        semantic._factory = None
        semantic._LAST.clear()
        semantic._LOGGED.clear()

        decay._OPTIONS.clear()
        decay._OPTIONS.update({
            "half_life_days": 0.0, "floor": 0.3, "categories": {}, "ai": False,
        })
        decay._LAST_USED.clear()

        usage.flush(2.0)
        usage._queue.clear()
        usage._wake.clear()
        usage._idle.set()
        usage._warned.clear()
        usage._schema_done.clear()
        usage._snapshot_done.clear()
        usage._inserted = 0
        usage.TURN.set(None)
        usage.REASON.set(None)
        usage._OPTIONS.clear()
        usage._OPTIONS.update({
            "usage_log": True, "kb_enabled": True,
            "retention_days": 90, "max_rows": 200_000,
        })

        relevance._CACHE.clear()
        watch.stop_background()
        watch._SELF.clear()
        watch._OPTIONS.clear()
        watch._OPTIONS.update({"watch_files": False, "kb_enabled": True})

        try:
            storage.set_knowledge_root(None)
        except Exception:
            # A test may intentionally replace the setter to verify that config
            # loading remains non-fatal.
            pass
        recall._OPTIONS.clear()
        recall._OPTIONS.update({"enabled": True, "timeout_seconds": 1.5})

    reset_runtime()
    try:
        yield
    finally:
        reset_runtime()


UI_HEADERS = {"X-ZenSynora-UI": "1"}


@pytest.fixture(autouse=True)
def _web_ui_header(monkeypatch):
    """2026-10-28: state-changing guarded routes need the header the Web UI sends.

    Test clients behave like the Web UI unless a test passes ``headers=...``
    itself (``headers={}`` = a plain client such as curl, which gets 403).
    """
    try:
        from fastapi.testclient import TestClient
    except ImportError:  # pragma: no cover
        return
    original = TestClient.__init__

    def init(self, *args, headers=None, **kwargs):
        original(self, *args, headers=dict(UI_HEADERS) if headers is None else headers, **kwargs)

    monkeypatch.setattr(TestClient, "__init__", init)
