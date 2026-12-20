import time
import os
from pathlib import Path
from types import SimpleNamespace

from myclaw.sandbox import SecurityPolicy, SecuritySandbox


def test_legacy_runner_refuses_untrusted_code():
    sandbox = SecuritySandbox()
    events = []
    sandbox._log_audit = lambda *event: events.append(event)

    result = sandbox.execute_code("print('must not run')")

    assert not result.success
    assert "does not isolate untrusted code" in result.error
    assert events[0][0] == "untrusted_execution_refused"
    assert events[0][2] == "WARNING"


def test_trusted_runner_enforces_deadline_and_reaps_process():
    sandbox = SecuritySandbox(SecurityPolicy(max_execution_seconds=1))
    started = time.monotonic()

    result = sandbox.execute_code("import time\ntime.sleep(30)", trusted=True)

    assert not result.success and "timed out" in result.error
    assert time.monotonic() - started < 8
    assert sandbox.get_stats()["active_executions"] == 0


def test_trusted_code_runs_without_claiming_sandboxed_restrictions():
    result = SecuritySandbox().execute_code("print('trusted output')", trusted=True)

    assert result.success
    assert result.output.strip() == "trusted output"


def test_posix_resource_module_enables_preexec_limits(monkeypatch):
    import myclaw.sandbox as sandbox_module

    captured = {}
    monkeypatch.setattr(
        sandbox_module, "os", SimpleNamespace(name="posix", environ=os.environ)
    )
    monkeypatch.setattr(sandbox_module, "resource", object())
    monkeypatch.setattr(
        sandbox_module.subprocess,
        "Popen",
        lambda *args, **kwargs: captured.update(kwargs) or object(),
    )

    SecuritySandbox()._run_in_sandbox(Path("script.py"), 3, "sandbox-dir")

    assert callable(captured["preexec_fn"])
    assert captured["start_new_session"] is True
