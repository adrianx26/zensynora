"""Remote deployment must not report success before verification and cleanup."""

import pytest

import deploy


@pytest.mark.parametrize("codes", [(1,), (0, 1), (0, 0)])
def test_deployment_checks_health_before_cleanup(monkeypatch, capsys, codes):
    commands = []
    results = iter(codes)

    def remote(ssh, command):
        commands.append(command)
        return next(results)

    monkeypatch.setattr(deploy, "run_remote", remote)
    if any(codes):
        with pytest.raises(SystemExit, match="1"):
            deploy.verify_deployment(object(), "/home/user/install source", "/home/user/staging")
        assert "failed" in capsys.readouterr().err
    else:
        deploy.verify_deployment(object(), "/home/user/install source", "/home/user/staging")
    assert "'/home/user/install source'/venv/bin/zensynora doctor" in commands[0]
    assert len(commands) == len(codes)
    if len(commands) == 2:
        assert commands[1] == "rm -rf /home/user/staging"


def test_upload_archive_packs_non_excluded_files_and_extracts(tmp_path, monkeypatch):
    import tarfile

    src = tmp_path / "src"
    src.mkdir()
    (src / "app.py").write_text("print(1)\n", encoding="utf-8")
    (src / "sub").mkdir()
    (src / "sub" / "mod.py").write_text("x = 2\n", encoding="utf-8")
    (src / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (src / "__pycache__").mkdir()
    (src / "__pycache__" / "app.pyc").write_bytes(b"0")

    uploaded = []
    commands = []

    class FakeSFTP:
        def put(self, local_path, remote_path):
            with tarfile.open(local_path, "r:gz") as tar:
                uploaded.append((remote_path, sorted(tar.getnames())))

    def fake_remote(ssh, cmd):
        commands.append(cmd)
        return 0

    monkeypatch.setattr(deploy, "run_remote", fake_remote)
    count = deploy.upload_archive(object(), FakeSFTP(), src, "/home/user/staging")
    assert count == 2
    assert uploaded == [("/home/user/staging/.deploy.tar.gz", ["app.py", "sub", "sub/mod.py"])]
    assert "tar -xzf /home/user/staging/.deploy.tar.gz -C /home/user/staging" in commands[0]

