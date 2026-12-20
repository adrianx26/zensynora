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
