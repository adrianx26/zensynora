"""Updater: rollback pipeline, backups, migrations, adoption, pruning.

These tests never touch the network or pip; the full end-to-end flow
(real venv build, web UI build) is exercised manually / in CI scripts.
"""
import json
import os
import shutil
import subprocess
import tarfile
import tomllib
from pathlib import Path

import pytest

from updater.backup import create_backup, restore_backup
from updater.layout import Layout, State, read_version, version_tuple
from updater.pipeline import Context, NothingToDo, Options, Step, UpdateError, run_pipeline
from updater import steps


def _layout(tmp_path) -> Layout:
    lay = Layout(base=tmp_path / "base", data_dir=tmp_path / "home" / ".myclaw")
    lay.ensure_dirs()
    return lay


def _release(path: Path, version: str) -> Path:
    (path / "myclaw").mkdir(parents=True)
    (path / "pyproject.toml").write_text(f'[project]\nname = "zensynora"\nversion = "{version}"\n')
    (path / "myclaw" / "__init__.py").write_text(f'__version__ = "{version}"\n')
    return path


def _ctx(lay, **opts) -> Context:
    return Context(layout=lay, state=State.load(lay.state_file), opts=Options(**opts), stamp="20260101T000000")


def test_sdist_manifest_includes_hashed_dependency_lock():
    root = Path(__file__).resolve().parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    sdist_files = project["tool"]["hatch"]["build"]["targets"]["sdist"]["include"]

    assert "/requirements-lock.txt" in sdist_files
    assert (root / "requirements-lock.txt").is_file()


# ── pipeline ─────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(("locked", "restored"), [(False, False), (True, False), (True, True)])
def test_build_release_installs_locked_core_and_checks_dependencies(tmp_path, monkeypatch, locked, restored):
    ctx = _ctx(_layout(tmp_path), skip_webui=True)
    ctx.new_dir = _release(tmp_path / "release", "1.0.0")
    ctx.extra["build_python"] = "build-python"
    if locked:
        (ctx.new_dir / "requirements-lock.txt").write_text("locked requirements")
    calls = []

    def run(command, **kwargs):
        calls.append([str(part) for part in command])
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    def keep_extras(self, ctx, pip):
        calls.append(["restore-extras"])
        return restored

    monkeypatch.setattr(steps, "sh", run)
    monkeypatch.setattr(steps.BuildRelease, "_keep_optional_packages", keep_extras)
    steps.BuildRelease().run(ctx)
    if locked:
        core = [call for call in calls if "--require-hashes" in call]
        expected_count = 2 if restored else 1
        assert len(core) == expected_count
        assert calls.index(core[0]) < calls.index(["restore-extras"])
        if restored:
            assert core[0] == core[1]
            assert calls[-2] == core[1]
        assert any("--no-deps" in call and "-e" in call for call in calls)
    else:
        assert not any("--require-hashes" in call for call in calls)
        assert any(str(ctx.new_dir / "requirements.txt") in call and "-e" in call for call in calls)
    assert calls[-1][-1] == "check"


def test_build_release_propagates_dependency_check_failure(tmp_path, monkeypatch):
    ctx = _ctx(_layout(tmp_path), skip_webui=True)
    ctx.new_dir = _release(tmp_path / "release", "1.0.0")
    ctx.extra["build_python"] = "build-python"

    def run(command, **kwargs):
        if command[-1] == "check":
            raise UpdateError("incompatible installed dependencies")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(steps, "sh", run)
    monkeypatch.setattr(steps.BuildRelease, "_keep_optional_packages", lambda *args: None)
    with pytest.raises(UpdateError, match="incompatible installed dependencies"):
        steps.BuildRelease().run(ctx)


class _Rec(Step):
    def __init__(self, name, log, fail=False):
        self.name, self.log, self.fail = name, log, fail

    def run(self, ctx):
        self.log.append(f"run:{self.name}")
        if self.fail:
            raise UpdateError("boom")

    def rollback(self, ctx):
        self.log.append(f"undo:{self.name}")


def test_pipeline_rolls_back_completed_steps_in_reverse(tmp_path):
    log = []
    with pytest.raises(UpdateError):
        run_pipeline([_Rec("a", log), _Rec("b", log), _Rec("c", log, fail=True)], _ctx(_layout(tmp_path)))
    assert log == ["run:a", "run:b", "run:c", "undo:c", "undo:b", "undo:a"]


@pytest.mark.parametrize("action", ["continue", "skip", "abort"])
def test_interactive_optional_step_records_real_outcome_and_rollback(tmp_path, action):
    from updater.progress import capture

    calls, events = [], []
    control = tmp_path / "decisions"
    control.mkdir()
    optional = _Rec("optional", calls)
    optional.skippable = True

    def record(event):
        events.append(event)
        if event["status"] == "waiting":
            (control / f"{event['request']}.json").write_text(json.dumps({"action": action}))

    with capture(record):
        with pytest.raises(UpdateError):
            run_pipeline([_Rec("mandatory", calls), optional, _Rec("failure", calls, fail=True)],
                         _ctx(_layout(tmp_path), interactive=True, control_dir=str(control)))
    assert events[0]["step"] == "mandatory" and events[0]["status"] == "running"
    assert sum(event["status"] == "waiting" for event in events) == 1
    assert not list(control.iterdir())  # the decision is consumed, not reused
    if action == "continue":
        assert calls == ["run:mandatory", "run:optional", "run:failure",
                         "undo:failure", "undo:optional", "undo:mandatory"]
    elif action == "skip":
        assert calls == ["run:mandatory", "run:failure", "undo:failure", "undo:mandatory"]
        assert any(e["step"] == "optional" and e["status"] == "skipped" for e in events)
    else:
        assert calls == ["run:mandatory", "undo:mandatory"]
        assert any(e["step"] == "optional" and e["status"] == "failed" for e in events)


def test_interactive_without_terminal_aborts_before_optional_work(tmp_path, monkeypatch):
    import updater.pipeline as pipeline

    monkeypatch.setattr(pipeline.sys.stdin, "isatty", lambda: False)
    calls = []
    step = _Rec("optional", calls)
    step.skippable = True
    with pytest.raises(UpdateError, match="requires a terminal"):
        run_pipeline([_Rec("mandatory", calls), step], _ctx(_layout(tmp_path), interactive=True))
    assert calls == ["run:mandatory", "undo:mandatory"]


def test_handoff_is_successful_transfer_without_rollback(tmp_path):
    from updater.pipeline import Handoff
    from updater.progress import capture

    calls, events = [], []

    class Transfer(_Rec):
        def run(self, ctx):
            raise Handoff(tmp_path / "new")

    with capture(events.append), pytest.raises(Handoff):
        run_pipeline([_Rec("fetch", calls), Transfer("handoff", calls)], _ctx(_layout(tmp_path)))
    assert calls == ["run:fetch"]
    assert [(e["step"], e["status"]) for e in events] == [
        ("fetch", "running"), ("fetch", "ok"), ("handoff", "running"), ("handoff", "ok")]


def test_failed_rollback_is_recorded_without_hiding_original_failure(tmp_path):
    from updater.progress import capture

    class BrokenRollback(_Rec):
        def rollback(self, ctx):
            raise OSError("cannot restore old folder")

    events = []
    ctx = _ctx(_layout(tmp_path))
    with capture(events.append), pytest.raises(UpdateError, match="boom"):
        run_pipeline([BrokenRollback("backup-app", []), _Rec("build", [], fail=True)], ctx)
    assert ctx.extra["rollback_failed"]
    assert events[-1]["status"] == "rollback-failed"
    assert "cannot restore old folder" in events[-1]["text"]


# ── versions ─────────────────────────────────────────────────────────────────
def test_version_helpers(tmp_path):
    assert read_version(_release(tmp_path / "r", "1.2.3")) == "1.2.3"
    assert version_tuple("0.10.0") > version_tuple("0.9.9")
    assert version_tuple("0.5.0") == version_tuple("0.5.0")


# ── backups ──────────────────────────────────────────────────────────────────
def test_backup_and_restore_roundtrip(tmp_path):
    lay = _layout(tmp_path)
    lay.data_dir.mkdir(parents=True)
    (lay.data_dir / "config.json").write_text('{"a": 1}')
    (lay.data_dir / "semantic_cache").mkdir()
    (lay.data_dir / "semantic_cache" / "big.bin").write_text("cache")
    bdir = create_backup(lay, "t")
    manifest = json.loads((bdir / "manifest.json").read_text())
    assert "user-data.tar.gz" in manifest["files"]
    if os.name == "posix":  # Windows does not enforce POSIX permission bits.
        assert oct(bdir.stat().st_mode & 0o777) == "0o700"

    (lay.data_dir / "config.json").write_text("{CORRUPT")
    restore_backup(lay, bdir, take_safety_copy=False)
    assert (lay.data_dir / "config.json").read_text() == '{"a": 1}'
    # excluded cache folder is kept from the live data, not lost
    assert (lay.data_dir / "semantic_cache" / "big.bin").exists()


def test_restore_refuses_corrupted_backup(tmp_path):
    lay = _layout(tmp_path)
    lay.data_dir.mkdir(parents=True)
    (lay.data_dir / "x").write_text("1")
    bdir = create_backup(lay, "t")
    with open(bdir / "user-data.tar.gz", "ab") as f:
        f.write(b"garbage")
    with pytest.raises(RuntimeError, match="corrupted"):
        restore_backup(lay, bdir)
    assert (lay.data_dir / "x").read_text() == "1"


def test_backup_of_live_data_keeps_sqlite_and_nested_user_folders(tmp_path):
    import sqlite3

    lay = _layout(tmp_path)
    (lay.data_dir / "knowledge" / "notes" / "logs").mkdir(parents=True)
    (lay.data_dir / "knowledge" / "notes" / "logs" / "trip.md").write_text("my note")
    (lay.data_dir / "logs").mkdir()
    (lay.data_dir / "logs" / "zensynora.log").write_text("regenerable")
    db = sqlite3.connect(lay.data_dir / "jobs.db")  # stays open: rows only in the -wal file
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA wal_autocheckpoint=0")
    db.execute("CREATE TABLE t (v TEXT)")
    db.execute("INSERT INTO t VALUES ('kept')")
    db.commit()
    assert (lay.data_dir / "jobs.db-wal").stat().st_size > 0

    bdir = create_backup(lay, "t")
    db.close()
    with tarfile.open(bdir / "user-data.tar.gz") as tar:
        names = tar.getnames()
    assert ".myclaw/knowledge/notes/logs/trip.md" in names
    assert ".myclaw/logs/zensynora.log" not in names
    assert not any(n.endswith(("-wal", "-shm")) for n in names)

    shutil.rmtree(lay.data_dir / "knowledge")
    (lay.data_dir / "jobs.db").unlink()
    for side in ("jobs.db-wal", "jobs.db-shm"):
        (lay.data_dir / side).unlink(missing_ok=True)
    restore_backup(lay, bdir, take_safety_copy=False)
    assert (lay.data_dir / "knowledge" / "notes" / "logs" / "trip.md").read_text() == "my note"
    with sqlite3.connect(lay.data_dir / "jobs.db") as check:
        assert check.execute("SELECT v FROM t").fetchall() == [("kept",)]


def test_failed_backup_leaves_nothing_and_names_never_collide(tmp_path, monkeypatch):
    import updater.backup as backup

    lay = _layout(tmp_path)
    lay.data_dir.mkdir(parents=True)
    (lay.data_dir / "config.json").write_text("{}")
    monkeypatch.setattr(backup, "timestamp", lambda: "20260101T000000")
    first, second = create_backup(lay, "t"), create_backup(lay, "t")
    assert first != second and (second / "manifest.json").exists()

    def broken(*a, **k):
        raise OSError("No space left on device")

    monkeypatch.setattr(backup, "_verify_archive", broken)
    with pytest.raises(OSError, match="No space"):
        create_backup(lay, "t")
    assert sorted(p.name for p in lay.backups.iterdir()) == sorted([first.name, second.name])


def test_prune_removes_interrupted_backups(tmp_path):
    lay = _layout(tmp_path)
    stale = lay.backups / "20260101T000000-0.5.0-to-0.6.0.partial"
    stale.mkdir()
    (stale / "user-data.tar.gz").write_bytes(b"half")
    removed = steps.prune(lay, State.load(lay.state_file), keep_releases=3, keep_backups=5)
    assert f"backups/{stale.name}" in removed and not stale.exists()


# ── migrations ───────────────────────────────────────────────────────────────
def test_migrations_run_once_and_are_recorded(tmp_path):
    from updater.migrations import pending, read_ledger, run_pending

    data = tmp_path / ".myclaw"
    data.mkdir()
    (data / "config.json").write_text("{}")
    os.chmod(data / "config.json", 0o644)
    first = run_pending(data, "0.6.0")
    assert "0001_data_layout" in first
    assert (data / "knowledge").is_dir()
    if os.name == "posix":
        assert oct((data / "config.json").stat().st_mode & 0o777) == "0o600"
    assert run_pending(data, "0.6.0") == []
    assert pending(data) == []
    assert read_ledger(data)["applied"][0]["app_version"] == "0.6.0"


# ── fetch / version policy ───────────────────────────────────────────────────
def test_fetch_from_dir_and_version_policy(tmp_path):
    lay = _layout(tmp_path)
    _release(lay.source, "0.5.0")
    src_same = _release(tmp_path / "same", "0.5.0")
    src_old = _release(tmp_path / "old", "0.4.0")
    src_new = _release(tmp_path / "new", "0.6.0")

    for src, exc in ((src_same, NothingToDo), (src_old, UpdateError)):
        ctx = _ctx(lay, source_kind="dir", source_value=str(src))
        ctx.current_dir, ctx.current_version = lay.source, "0.5.0"
        with pytest.raises(exc):
            run_pipeline([steps.FetchRelease()], ctx)
        assert not any(p.name.startswith("0.") for p in lay.releases.iterdir())  # cleaned up

    ctx = _ctx(lay, source_kind="dir", source_value=str(src_new))
    ctx.current_dir, ctx.current_version = lay.source, "0.5.0"
    run_pipeline([steps.FetchRelease()], ctx)
    assert ctx.new_version == "0.6.0" and (ctx.new_dir / "pyproject.toml").exists()


# ── activation / adoption ────────────────────────────────────────────────────
@pytest.mark.skipif(os.name != "posix", reason="managed updater activation uses POSIX symlinks")
def test_adopts_legacy_install_and_rollback_restores_it(tmp_path):
    lay = _layout(tmp_path)
    _release(lay.source, "0.5.0")
    (lay.source / ".env").write_text("X=1")
    new = _release(lay.releases / "0.6.0-x", "0.6.0")

    ctx = _ctx(lay)
    ctx.current_dir, ctx.current_version, ctx.new_dir = lay.source, "0.5.0", new
    act = steps.ActivateRelease()
    act.run(ctx)
    assert lay.source.is_symlink() and lay.source.resolve() == new.resolve()
    assert (lay.releases / ctx.adopted_legacy_as / ".env").exists()

    act.rollback(ctx)
    assert not lay.source.is_symlink() and (lay.source / ".env").read_text() == "X=1"


@pytest.mark.skipif(os.name != "posix", reason="managed updater activation uses POSIX symlinks")
def test_switch_between_releases_is_atomic_symlink(tmp_path):
    lay = _layout(tmp_path)
    a = _release(lay.releases / "a", "1.0.0")
    b = _release(lay.releases / "b", "1.1.0")
    steps.point_source_to(lay, a)
    steps.point_source_to(lay, b)
    assert os.readlink(lay.source) == "releases/b"


# ── pruning ──────────────────────────────────────────────────────────────────
@pytest.mark.skipif(os.name != "posix", reason="managed updater activation uses POSIX symlinks")
def test_prune_keeps_current_and_rollback_target(tmp_path):
    lay = _layout(tmp_path)
    rels = []
    for i in range(5):
        r = _release(lay.releases / f"0.{i}.0-x", f"0.{i}.0")
        os.utime(r, (1000 + i, 1000 + i))
        rels.append(r)
    steps.point_source_to(lay, rels[4])
    st = State.load(lay.state_file)
    st.current = rels[4].name
    st.record({"action": "update", "id": rels[4].name, "from_id": rels[0].name})
    removed = steps.prune(lay, st, keep_releases=2, keep_backups=5)
    left = {p.name for p in lay.releases.iterdir()}
    assert rels[4].name in left and rels[3].name in left   # newest two
    assert rels[0].name in left                            # rollback target protected
    assert "releases/" + rels[1].name in removed


def test_no_backup_requires_force_before_any_work(tmp_path):
    calls = []
    with pytest.raises(UpdateError, match="--no-backup requires --force"):
        run_pipeline([_Rec("work", calls)], _ctx(_layout(tmp_path), no_backup=True))
    assert calls == []


@pytest.mark.parametrize("no_backup", [False, True])
def test_no_backup_excludes_archives_but_keeps_release_user_files(tmp_path, no_backup):
    from updater import app_backup
    from updater.progress import capture

    lay = _layout(tmp_path)
    lay.data_dir.mkdir(parents=True)
    (lay.data_dir / "config.json").write_text('{"saved": true}')
    old = _release(lay.releases / "old", "0.8.5")
    (old / ".env").write_text("LOCAL_SETTING=keep")
    new = _release(lay.releases / "new", "0.8.5")
    ctx = _ctx(lay, force=True, no_backup=no_backup)
    ctx.current_dir, ctx.new_dir = old, new
    ctx.current_version = ctx.new_version = "0.8.5"
    events = []
    with capture(events.append):
        run_pipeline([steps.BackupUserData(), steps.BackupAppFolder(),
                      steps.CarryOverUserFiles(), steps.RestoreUserData()], ctx)
    assert (new / ".env").read_text() == "LOCAL_SETTING=keep"
    assert (lay.data_dir / "config.json").read_text() == '{"saved": true}'
    if no_backup:
        assert ctx.backup_dir is None and not list(lay.backups.iterdir())
        assert {e["step"] for e in events if e["status"] == "skipped"} == {
            "backup", "backup-app", "restore-data"}
    else:
        assert (ctx.backup_dir / "user-data.tar.gz").is_file()
        assert (ctx.backup_dir / app_backup.ARCHIVE).is_file()


@pytest.mark.parametrize("no_backup", [False, True])
def test_no_backup_failed_migration_reports_unrecoverable_data(tmp_path, no_backup):
    from updater.progress import capture

    lay = _layout(tmp_path)
    lay.data_dir.mkdir(parents=True)
    config = lay.data_dir / "config.json"
    config.write_text('{"before": true}')
    ctx = _ctx(lay, force=True, no_backup=no_backup)
    ctx.current_dir = _release(lay.releases / "old", "0.8.5")
    ctx.current_version = ctx.new_version = "0.8.5"

    class PartialMigration(steps.MigrateUserData):
        def run(self, ctx):
            ctx.extra["migrate_attempted"] = True
            config.write_text('{"partially_migrated": true}')
            raise UpdateError("migration failed")

    events = []
    with capture(events.append), pytest.raises(UpdateError, match="migration failed"):
        run_pipeline([steps.BackupUserData(), PartialMigration()], ctx)
    if no_backup:
        assert config.read_text() == '{"partially_migrated": true}'
        assert ctx.extra["rollback_failed"]
        assert any(e["step"] == "migrate" and e["status"] == "rollback-failed"
                   and "disabled recovery" in e["text"] for e in events)
    else:
        assert config.read_text() == '{"before": true}'
        assert not ctx.extra.get("rollback_failed")


@pytest.mark.parametrize("applied, completed, fails", [([], True, False), (["change"], True, True), ([], False, True)])
def test_no_backup_migration_rollback_distinguishes_noop_from_changes(tmp_path, applied, completed, fails):
    ctx = _ctx(_layout(tmp_path), force=True, no_backup=True)
    ctx.extra.update(migrate_attempted=True, migrate_completed=completed)
    ctx.migrations_applied = applied
    if fails:
        with pytest.raises(UpdateError, match="--no-backup disabled recovery"):
            steps.MigrateUserData().rollback(ctx)
    else:
        steps.MigrateUserData().rollback(ctx)


def test_no_backup_cli_option_is_explicit_and_survives_handoff(monkeypatch, capsys):
    import sys
    import types

    if os.name == "nt":
        monkeypatch.setitem(sys.modules, "fcntl", types.ModuleType("fcntl"))
    from updater import __main__ as cli

    args = cli.build_parser().parse_args(["update", "--force", "--no-backup"])
    assert "--no-backup" in cli._passthrough(args) and "--force" in cli._passthrough(args)
    assert not cli.build_parser().parse_args(["update", "--force"]).no_backup
    assert cli.build_parser().parse_args(["update"]).app_backup == "code"
    assert Options().app_backup == "code"
    monkeypatch.setattr(cli, "_layout", lambda args: pytest.fail("Invalid flags must not touch the installation"))
    assert cli.main(["--no-backup"]) == 1
    assert "--no-backup requires --force" in capsys.readouterr().err


def test_backup_verification_checks_written_bytes_without_decompression(tmp_path, monkeypatch):
    import updater.backup as backup

    archive = tmp_path / "snapshot.tar.gz"
    archive.write_bytes(b"written archive bytes")
    expected = backup._sha256(archive)
    monkeypatch.setattr(backup.tarfile, "open", lambda *a, **k: pytest.fail("must not decompress"))
    backup._verify_archive(archive, expected)
    with pytest.raises(RuntimeError, match="checksum mismatch"):
        backup._verify_archive(archive, "0" * 64)


def test_optional_program_backup_skips_cleanly_when_disk_space_is_low(tmp_path, monkeypatch):
    lay = _layout(tmp_path)
    old = _release(lay.releases / "old", "0.8.5")
    ctx = _ctx(lay)
    ctx.current_dir = old
    ctx.current_version = ctx.new_version = "0.8.5"
    ctx.backup_dir = create_backup(lay, "space-test")
    monkeypatch.setattr(steps.shutil, "disk_usage", lambda path: type(
        "Usage", (), {"free": 1})())

    step = steps.BackupAppFolder()
    step.run(ctx)

    assert ctx.extra["app_backup_mode"] == "none"
    assert not (ctx.backup_dir / "app-folder.tar.gz").exists()
    assert any("mandatory user-data backup remains" in note for note in ctx.notes)


def test_default_program_backup_omits_rebuildable_venv(tmp_path):
    import tarfile

    lay = _layout(tmp_path)
    old = _release(lay.releases / "old", "0.8.5")
    (old / "venv" / "site-packages").mkdir(parents=True)
    (old / "venv" / "site-packages" / "dependency.bin").write_bytes(b"package")
    ctx = _ctx(lay)
    ctx.current_dir = old
    ctx.current_version = ctx.new_version = "0.8.5"
    ctx.backup_dir = create_backup(lay, "code-test")

    steps.BackupAppFolder().run(ctx)

    with tarfile.open(ctx.backup_dir / "app-folder.tar.gz") as tar:
        names = tar.getnames()
    assert "app/pyproject.toml" in names
    assert not any(name.startswith("app/venv/") for name in names)


@pytest.mark.parametrize("supported, update_code", [(True, 0), (False, 0), (True, 7)])
def test_no_backup_script_downloads_main_and_refuses_unsupported_updater(tmp_path, supported, update_code):
    bash = shutil.which("bash")
    if os.name == "nt":
        git_bash = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "bin" / "bash.exe"
        bash = str(git_bash) if git_bash.exists() else None
    if not bash:
        pytest.skip("Bash is required for the Linux bootstrap fixture")
    base = tmp_path / "install base"
    (base / "source").mkdir(parents=True)
    source = tmp_path / "downloaded"
    (source / "updater").mkdir(parents=True)
    (source / "updater" / "steps.py").write_text("# fixture")
    args_file = tmp_path / "arguments"
    (source / "update.sh").write_text(
        '#!/usr/bin/env bash\n'
        'if [[ "$*" == "update --help" ]]; then\n'
        f'  echo "options: {"--no-backup" if supported else "--force"}"; exit 0\n'
        'fi\n'
        'printf "%s\\n" "$@" > "$TEST_ARGUMENTS"\n'
        f'exit {update_code}\n')
    archive = tmp_path / "source.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(source, arcname="zensynora-main")
    script = Path(__file__).resolve().parents[1] / "force-update-no-backup.sh"
    launcher = (
        'uname() { printf "Linux\\n"; }; export -f uname\n'
        'curl() {\n'
        '  [[ "$*" == *"https://codeload.github.com/adrianx26/zensynora/tar.gz/main"* ]] || return 9\n'
        '  while [[ $# -gt 0 ]]; do\n'
        '    if [[ "$1" == --output ]]; then cp "$TEST_ARCHIVE" "$2"; return; fi\n'
        '    shift\n'
        '  done\n'
        '  return 8\n'
        '}; export -f curl\n'
        'bash "$1" "$2"\n')
    env = dict(os.environ, TEST_ARCHIVE=str(archive), TEST_ARGUMENTS=str(args_file),
               ZENSYNORA_DATA_DIR=str(tmp_path / "user data"))
    result = subprocess.run([bash, "-c", launcher, "fixture", str(script), str(base)],
                            env=env, capture_output=True, text=True, timeout=30)
    if supported:
        assert result.returncode == update_code, result.stderr
        args = args_file.read_text().splitlines()
        assert "--force" in args and "--no-backup" in args
        assert args[args.index("--base") + 1] == str(base)
        assert args[args.index("--data-dir") + 1] == str(tmp_path / "user data")
        assert not Path(args[args.index("--from-dir") + 1]).exists()
    else:
        assert result.returncode != 0 and "does not yet support --no-backup" in result.stderr
        assert not args_file.exists()


def test_backup_excludes_models_and_bin_and_preserves_on_restore(tmp_path):
    lay = _layout(tmp_path)
    (lay.data_dir / "models").mkdir(parents=True)
    (lay.data_dir / "models" / "big.gguf").write_bytes(b"weights")
    (lay.data_dir / "bin" / "llama.cpp").mkdir(parents=True)
    (lay.data_dir / "bin" / "llama.cpp" / "llama-server").write_bytes(b"bin")
    (lay.data_dir / "config.json").write_text('{"ok": true}', encoding="utf-8")

    bdir = create_backup(lay, "exclude-models-bin")
    with tarfile.open(bdir / "user-data.tar.gz", "r:gz") as tar:
        names = tar.getnames()
    assert any(n.endswith("/config.json") for n in names)
    assert not any("/models" in n or "/bin" in n for n in names)

    (lay.data_dir / "config.json").write_text('{"ok": false}', encoding="utf-8")
    restore_backup(lay, bdir, take_safety_copy=False)
    assert (lay.data_dir / "config.json").read_text(encoding="utf-8") == '{"ok": true}'
    assert (lay.data_dir / "models" / "big.gguf").read_bytes() == b"weights"
    assert (lay.data_dir / "bin" / "llama.cpp" / "llama-server").read_bytes() == b"bin"


def test_backup_sqlite_cache_reuses_unchanged_db(tmp_path):
    import sqlite3

    lay = _layout(tmp_path)
    lay.data_dir.mkdir(parents=True, exist_ok=True)
    db_path = lay.data_dir / "knowledge_default.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, title TEXT)")
    conn.execute("INSERT INTO notes (title) VALUES ('hello')")
    conn.commit()
    conn.close()

    b1 = create_backup(lay, "first")
    m1 = json.loads((b1 / "manifest.json").read_text(encoding="utf-8"))
    assert m1["files"]["user-data.tar.gz"]["sqlite_cache_hits"] == 0

    b2 = create_backup(lay, "second")
    m2 = json.loads((b2 / "manifest.json").read_text(encoding="utf-8"))
    assert m2["files"]["user-data.tar.gz"]["sqlite_cache_hits"] == 1


def test_parallel_backup_and_build_runs_both_branches_and_rolls_back(tmp_path, monkeypatch):
    lay = _layout(tmp_path)
    lay.data_dir.mkdir(parents=True, exist_ok=True)
    old = _release(lay.releases / "old", "0.8.5")
    new = _release(lay.releases / "new", "0.8.6")
    (lay.data_dir / "config.json").write_text("{}", encoding="utf-8")
    ctx = _ctx(lay, skip_webui=True)
    ctx.current_dir = old
    ctx.new_dir = new
    ctx.current_version = "0.8.5"
    ctx.new_version = "0.8.6"
    ctx.extra["build_python"] = "build-python"

    seen = []
    monkeypatch.setattr(steps.BuildRelease, "run", lambda self, c: seen.append("build"))

    def fake_backup(self, c):
        c.backup_dir = lay.backups / "mock"
        seen.append("backup")

    monkeypatch.setattr(steps.BackupUserData, "run", fake_backup)
    monkeypatch.setattr(steps.BackupAppFolder, "run", lambda self, c: seen.append("app-backup"))
    monkeypatch.setattr(steps.CarryOverUserFiles, "run", lambda self, c: seen.append("carry"))

    steps.ParallelBackupAndBuild().run(ctx)
    assert set(seen) == {"backup", "app-backup", "carry", "build"}


def test_build_webui_reuses_dist_when_sources_unchanged(tmp_path):
    lay = _layout(tmp_path)
    old = _release(lay.releases / "old", "0.8.5")
    new = _release(lay.releases / "new", "0.8.6")
    for rel in (old, new):
        (rel / "webui" / "src").mkdir(parents=True)
        (rel / "webui" / "package.json").write_text('{"name":"webui"}', encoding="utf-8")
        (rel / "webui" / "src" / "App.tsx").write_text("export default () => null;", encoding="utf-8")
    (old / "webui" / "dist").mkdir(parents=True)
    (old / "webui" / "dist" / "index.html").write_text("<html>cached</html>", encoding="utf-8")

    ctx = _ctx(lay)
    ctx.current_dir = old
    ctx.new_dir = new
    steps.BuildRelease()._build_webui(ctx)
    assert (new / "webui" / "dist" / "index.html").read_text(encoding="utf-8") == "<html>cached</html>"


def test_build_python_uses_seed_with_uv(tmp_path, monkeypatch):
    lay = _layout(tmp_path)
    ctx = _ctx(lay, skip_webui=True)
    ctx.current_dir = _release(lay.releases / "old", "0.8.11a0")
    ctx.new_dir = _release(lay.releases / "new", "0.8.12a0")
    (ctx.new_dir / "requirements-lock.txt").write_text("locked\n", encoding="utf-8")
    ctx.extra["build_python"] = "build-python"

    calls = []
    monkeypatch.setattr(steps.shutil, "which", lambda name: "/usr/bin/uv" if name == "uv" else None)
    monkeypatch.delenv("ZENSYNORA_NO_UV", raising=False)
    monkeypatch.setattr(steps, "sh", lambda cmd, **kw: (
        calls.append([str(c) for c in cmd]),
        subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""),
    )[1])
    monkeypatch.setattr(steps.BuildRelease, "_keep_optional_packages", lambda *args: False)

    steps.BuildRelease().run(ctx)
    assert calls[0][:3] == ["/usr/bin/uv", "venv", "--seed"]
