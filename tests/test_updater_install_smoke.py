"""Offline, disposable wheel installation and updater recovery smoke test.

CI supplies a freshly built wheel via ZENSYNORA_TEST_WHEEL_DIR. The managed
updater's activation and venv paths are currently POSIX-only.
"""
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

from updater import steps
from updater.layout import Layout, State
from updater.pipeline import Context, Options, Step, UpdateError, run_pipeline


@pytest.mark.skipif(os.name != "posix", reason="managed updater uses POSIX venvs and symlink activation")
def test_built_install_upgrade_and_failure_rollback(tmp_path):
    wheel_dir = os.environ.get("ZENSYNORA_TEST_WHEEL_DIR")
    if not wheel_dir:
        pytest.skip("set ZENSYNORA_TEST_WHEEL_DIR to a freshly built wheel directory")
    wheels = list(Path(wheel_dir).glob("zensynora-*.whl"))
    assert len(wheels) == 1
    wheel = wheels[0].resolve()

    layout = Layout(tmp_path / "install", tmp_path / "home" / ".myclaw")
    layout.ensure_dirs()
    layout.data_dir.mkdir(parents=True)
    (layout.data_dir / "config.json").write_text("{}")
    (layout.data_dir / "kept.txt").write_text("original")
    version = __import__("myclaw").__version__

    def install(name):
        release = layout.releases / name
        release.mkdir()
        subprocess.run([sys.executable, "-m", "venv", "--system-site-packages", release / "venv"],
                       check=True, timeout=120)
        python = steps.venv_python(release)
        subprocess.run([python, "-m", "pip", "install", "--no-index", "--no-deps",
                        "--ignore-installed", wheel], check=True, timeout=120)
        subprocess.run(
            [python, "-I", "-c",
             "import pathlib, sys, myclaw, updater; "
             "root = pathlib.Path(sys.prefix).resolve(); "
             "assert all(pathlib.Path(m.__file__).resolve().is_relative_to(root) "
             "for m in (myclaw, updater)), (myclaw.__file__, updater.__file__)"],
            cwd=tmp_path, check=True, timeout=30,
        )
        return release

    old, new = install("old"), install("new")
    old_version = "0.0.1"
    assert old_version != version
    old_init = Path(subprocess.check_output(
        [steps.venv_python(old), "-I", "-c", "import myclaw; print(myclaw.__file__)"],
        text=True, timeout=30,
    ).strip())
    old_code = old_init.read_text(encoding="utf-8")
    assert f'__version__ = "{version}"' in old_code
    old_init.write_text(old_code.replace(f'__version__ = "{version}"',
                                         f'__version__ = "{old_version}"', 1), encoding="utf-8")
    Path(importlib.util.cache_from_source(str(old_init))).unlink(missing_ok=True)
    assert subprocess.check_output(
        [steps.venv_python(old), "-I", "-c", "import myclaw; print(myclaw.__version__)"],
        text=True, timeout=30,
    ).strip() == old_version
    steps.point_source_to(layout, old)
    ctx = Context(layout, State.load(layout.state_file), Options(manage_service=False), "smoke")
    ctx.current_dir, ctx.current_version = old, old_version
    ctx.new_dir, ctx.new_version, ctx.new_id = new, version, new.name
    run_pipeline([steps.VerifyRelease(), steps.BackupUserData(), steps.MigrateUserData(),
                  steps.ActivateRelease(), steps.RestoreUserData(), steps.Finalize()], ctx)
    assert layout.current_release_dir() == new
    assert ctx.migrations_applied and (layout.data_dir / ".migrations.json").is_file()
    assert (layout.data_dir / "kept.txt").read_text() == "original"
    assert State.load(layout.state_file).current == new.name

    class FailAfterActivation(Step):
        def run(self, ctx):
            (ctx.layout.data_dir / "kept.txt").write_text("damaged")
            raise UpdateError("forced smoke failure")

    failed = Context(layout, State.load(layout.state_file), Options(manage_service=False), "failure")
    failed.current_dir, failed.current_version = new, version
    failed.new_dir, failed.new_version, failed.new_id = old, old_version, old.name
    with pytest.raises(UpdateError, match="forced smoke failure"):
        run_pipeline([steps.VerifyRelease(), steps.BackupUserData(), steps.MigrateUserData(),
                      steps.ActivateRelease(), FailAfterActivation()], failed)
    assert layout.current_release_dir() == new
    assert (layout.data_dir / "kept.txt").read_text() == "original"
    assert State.load(layout.state_file).current == new.name
