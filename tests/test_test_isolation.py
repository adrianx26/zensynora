import os
import socket
from pathlib import Path

import pytest


def test_home_and_imported_config_paths_are_disposable(tmp_path):
    from myclaw import config, defaults

    assert Path.home() == tmp_path / "_isolated_home"
    assert os.environ["HOME"] == os.environ["USERPROFILE"] == str(Path.home())
    assert config.CONFIG_DIR == Path.home() / ".myclaw"
    assert defaults.MYCLAW_HOME == Path.home() / ".myclaw"


def test_external_network_is_blocked_before_dns():
    with pytest.raises(RuntimeError, match="Network disabled"):
        socket.getaddrinfo("example.com", 443)


def test_unowned_local_service_is_not_contacted():
    with socket.socket() as client:
        with pytest.raises(ConnectionRefusedError, match="test-owned"):
            client.connect(("127.0.0.1", 11434))


def test_test_owned_local_listener_is_reachable():
    with socket.socket() as server, socket.socket() as client:
        server.bind(("127.0.0.1", 0))
        server.listen()
        client.connect(server.getsockname())
        conn, _ = server.accept()
        conn.close()


def test_home_fixture_overrides_work_on_windows(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert Path.home() == tmp_path
