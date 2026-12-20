import asyncio
import logging

import pytest

from myclaw.backends.docker import DockerBackend
from myclaw.backends.wsl2 import WSL2Backend


@pytest.mark.parametrize(
    ("backend", "expected"),
    [
        (DockerBackend({"container": "box;echo bad"}), ["docker", "exec", "box;echo bad", "sh", "-lc",
                                                        "printf 'a; b'"]),
        (WSL2Backend({"distro": "Ubuntu;echo bad"}), ["wsl", "--distribution", "Ubuntu;echo bad",
                                                       "--exec", "sh", "-lc", "printf 'a; b'"]),
    ],
)
def test_execute_passes_command_and_configuration_as_argv(monkeypatch, backend, expected):
    seen = []

    async def run(command, timeout, backend_label):
        seen.append((command, timeout, backend_label))
        return "ok", 0

    module = "myclaw.backends.docker" if isinstance(backend, DockerBackend) else "myclaw.backends.wsl2"
    monkeypatch.setattr(f"{module}.run_argv", run)

    assert asyncio.run(backend.execute("printf 'a; b'")) == ("ok", 0)
    expected_label = "Docker" if isinstance(backend, DockerBackend) else "WSL"
    assert seen == [(expected, 30, expected_label)]


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (r"C:\Users\ada\file.txt", "/mnt/c/Users/ada/file.txt"),
        ("D:/work/output.txt", "/mnt/d/work/output.txt"),
        ("/home/ada/file.txt", "/home/ada/file.txt"),
        ("/mnt/c/work/output.txt", "/mnt/c/work/output.txt"),
        ("relative/file.txt", "relative/file.txt"),
        ("C:\\", "/mnt/c"),
    ],
)
def test_wsl_path_conversion_handles_linux_and_windows_paths(path, expected):
    assert WSL2Backend._convert_to_wsl_path(path) == expected


@pytest.mark.parametrize("path", [r"\\server\share\file", "C:relative.txt"])
def test_wsl_path_conversion_rejects_ambiguous_windows_paths(path):
    with pytest.raises(ValueError):
        WSL2Backend._convert_to_wsl_path(path)


def test_async_backend_process_is_killed_and_reaped_on_timeout(monkeypatch):
    from myclaw.backends import base

    class Process:
        returncode = None

        def __init__(self):
            self.killed = False
            self.calls = 0

        async def communicate(self):
            self.calls += 1
            if self.calls == 1:
                await asyncio.sleep(10)
            self.returncode = -9
            return b"", b""

        def kill(self):
            self.killed = True
            self.returncode = -9

    process = Process()

    async def create(*args, **kwargs):
        return process

    monkeypatch.setattr(base.asyncio, "create_subprocess_exec", create)
    output, code = asyncio.run(base.run_argv(["docker", "exec"], timeout=0.01, backend_label="Docker"))
    assert code == -1 and "Docker command timed out" in output
    assert process.killed and process.calls == 2


def test_wsl_upload_uses_bounded_argv_operations_and_cleans_temporary_path(
    monkeypatch, tmp_path
):
    backend = WSL2Backend()
    source = tmp_path / "source file; harmless.txt"
    source.write_text("data", encoding="utf-8")
    remote_calls = []

    async def remote(*args, timeout):
        remote_calls.append((args, timeout))
        return True

    monkeypatch.setattr(backend, "_remote", remote)

    assert asyncio.run(backend.upload(str(source), "/home/user/dest;not-a-command"))
    assert [args[0] for args, _ in remote_calls] == ["mkdir", "cp", "mv", "rm"]
    assert all(timeout <= 30 for _, timeout in remote_calls)
    assert remote_calls[0][0] == ("mkdir", "-p", "--", "/home/user")
    assert remote_calls[1][0][0:2] == ("cp", "--")
    assert remote_calls[1][0][2] == WSL2Backend._convert_to_wsl_path(str(source.resolve()))
    assert remote_calls[2][0][0:2] == ("mv", "--")
    assert remote_calls[2][0][2] == remote_calls[3][0][3]
    assert remote_calls[2][0][3] == "/home/user/dest;not-a-command"
    assert remote_calls[3][0][0:3] == ("rm", "-f", "--")


def test_docker_upload_uses_argv_and_bounded_copy(monkeypatch, tmp_path):
    from myclaw.backends import docker

    backend = DockerBackend({"container": "container;not-a-command"})
    source = tmp_path / "source file; harmless.txt"
    source.write_text("data", encoding="utf-8")
    remote_calls = []
    copy_calls = []

    async def remote(*args, timeout):
        remote_calls.append((args, timeout))
        return True

    async def run(command, timeout, backend_label):
        copy_calls.append((command, timeout))
        assert backend_label == "Docker"
        return "", 0

    monkeypatch.setattr(backend, "_remote", remote)
    monkeypatch.setattr(docker, "run_argv", run)

    assert asyncio.run(backend.upload(str(source), "/home/user/dest;not-a-command"))
    assert remote_calls[0] == (("mkdir", "-p", "--", "/home/user"), 10)
    assert remote_calls[1][0][0:2] == ("mv", "--")
    assert remote_calls[2][0][0:3] == ("rm", "-f", "--")
    assert copy_calls[0][0][:3] == [
        "docker", "cp", str(source.resolve())
    ]
    assert copy_calls[0][0][3].startswith("container;not-a-command:/home/user/dest;not-a-command.zensynora-")
    assert copy_calls[0][1] == 30


@pytest.mark.parametrize("backend_type", ["docker", "wsl2"])
def test_failed_download_preserves_existing_destination(monkeypatch, tmp_path, backend_type):
    backend = DockerBackend() if backend_type == "docker" else WSL2Backend()
    destination = tmp_path / "existing.txt"
    destination.write_text("keep", encoding="utf-8")

    async def fail(*_args, **_kwargs):
        return False if backend_type == "wsl2" else ("copy failed", 1)

    if backend_type == "wsl2":
        monkeypatch.setattr(backend, "_remote", fail)
    else:
        from myclaw.backends import docker

        monkeypatch.setattr(docker, "run_argv", fail)

    assert not asyncio.run(backend.download("/remote/source", str(destination)))
    assert destination.read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize("backend_type", ["docker", "wsl2"])
def test_remote_file_operation_logs_exit_code_without_output(
    monkeypatch, caplog, backend_type
):
    from myclaw.backends import docker, wsl2

    backend = DockerBackend() if backend_type == "docker" else WSL2Backend()
    module = docker if backend_type == "docker" else wsl2

    async def fail(_command, _timeout, _label):
        return "", 23

    monkeypatch.setattr(module, "run_argv", fail)
    with caplog.at_level(logging.WARNING):
        assert not asyncio.run(backend._remote("mkdir", "-p", "/remote"))

    assert "exit code 23" in caplog.text
    assert "(no output)" in caplog.text


@pytest.mark.parametrize("operation", ["upload", "download"])
def test_docker_copy_failure_logs_exit_code_without_output(
    monkeypatch, caplog, tmp_path, operation
):
    from myclaw.backends import docker

    backend = DockerBackend()
    monkeypatch.setattr(backend, "_remote", _async_true)

    async def fail(_command, _timeout, _label):
        return "", 17

    monkeypatch.setattr(docker, "run_argv", fail)
    with caplog.at_level(logging.ERROR):
        if operation == "upload":
            source = tmp_path / "source.txt"
            source.write_text("data", encoding="utf-8")
            succeeded = asyncio.run(backend.upload(str(source), "/remote/file.txt"))
            expected = "upload copy failed"
        else:
            succeeded = asyncio.run(
                backend.download("/remote/file.txt", str(tmp_path / "download.txt"))
            )
            expected = "download copy failed"

    assert not succeeded
    assert expected in caplog.text
    assert "exit code 17" in caplog.text
    assert "(no output)" in caplog.text


async def _async_true(*_args, **_kwargs):
    return True
