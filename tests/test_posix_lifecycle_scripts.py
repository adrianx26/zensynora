"""Offline lifecycle checks with disposable projects and stubbed external tools."""

import os
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
BASH = (
    str(Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "bin" / "bash.exe")
    if os.name == "nt"
    else shutil.which("bash")
)
pytestmark = pytest.mark.skipif(not BASH or not Path(BASH).exists(), reason="Bash unavailable")


def run_script(script, args, home, log, *, prelude="", env=None):
    variables = dict(os.environ, HOME=str(home), TEST_LOG=str(log))
    variables.update(env or {})
    return subprocess.run(
        [BASH, "-c", prelude + '\nbash "$@"', "fixture", str(script), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=variables,
        timeout=30,
    )


def make_fake_venv(project):
    bin_dir = project / "venv" / "bin"
    bin_dir.mkdir(parents=True)
    python = bin_dir / "python"
    python.write_text(
        "#!/usr/bin/env bash\n"
        'printf "python: %s\\n" "$*" >> "$TEST_LOG"\n'
        'if [[ "$*" == *"sys.prefix == sys.base_prefix"* && "${OLD_VENV:-0}" == 1 ]]; then exit 1; fi\n'
        'if [[ "$*" == *"--require-hashes"* && "${FAIL_LOCK:-0}" == 1 ]]; then exit 9; fi\n'
        "exit 0\n",
        encoding="utf-8",
    )
    python.chmod(0o755)
    (bin_dir / "activate").write_text("# fake activation\n", encoding="utf-8")
    zensynora = bin_dir / "zensynora"
    zensynora.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    zensynora.chmod(0o755)


def project_fixture(tmp_path, script_name):
    project = tmp_path / "project with spaces"
    project.mkdir()
    shutil.copyfile(ROOT / script_name, project / script_name)
    (project / "pyproject.toml").write_text("# fake\n", encoding="utf-8")
    (project / "requirements-lock.txt").write_text("# fake\n", encoding="utf-8")
    make_fake_venv(project)
    home = tmp_path / "home"
    home.mkdir()
    return project, home, tmp_path / "calls"


def test_portable_installs_locked_dependencies_and_propagates_errors(tmp_path):
    project, home, log = project_fixture(tmp_path, "install_and_run_portable.sh")
    script = project / "install_and_run_portable.sh"
    result = run_script(script, ["--help"], home, log)
    assert result.returncode == 0, result.stderr
    calls = log.read_text(encoding="utf-8")
    assert "install --quiet --require-hashes -r " in calls
    assert "install --quiet --no-deps -e " in calls
    assert "-m pip check" in calls
    assert "-m myclaw --help" in calls

    log.unlink()
    result = run_script(script, [], home, log, env={"FAIL_LOCK": "1"})
    assert result.returncode != 0
    assert "--no-deps" not in log.read_text(encoding="utf-8")
    assert "-m myclaw" not in log.read_text(encoding="utf-8")


def test_portable_rejects_old_existing_venv(tmp_path):
    project, home, log = project_fixture(tmp_path, "install_and_run_portable.sh")
    result = run_script(project / "install_and_run_portable.sh", [], home, log,
                        prelude='read() { return 1; }; export -f read',
                        env={"OLD_VENV": "1"})
    assert result.returncode != 0
    assert "pip install" not in log.read_text(encoding="utf-8")


def test_traditional_installer_uses_lock_and_installs_package_without_dependencies(tmp_path):
    project, home, log = project_fixture(tmp_path, "install.sh")
    prelude = (
        'uname() { [[ "$1" == -s ]] && echo Linux || echo x86_64; }; '
        'docker() { return 1; }; dpkg-query() { echo "install ok installed"; }; '
        'sudo() { return 0; }; git() { :; }; curl() { :; }; sqlite3() { :; }; '
        'cc() { :; }; jq() { :; }; export -f uname docker dpkg-query sudo git curl sqlite3 cc jq'
    )
    result = run_script(project / "install.sh", ["--no-docker", "--no-optional", "--no-node"],
                        home, log, prelude=prelude,
                        env={"ZENSYNORA_PYTHON": str(project / "venv" / "bin" / "python")})
    assert result.returncode == 0, result.stderr
    calls = log.read_text(encoding="utf-8")
    assert "--require-hashes -r " in calls
    assert "--no-deps -e " in calls
    assert "-m pip check" in calls
    log.unlink()
    result = run_script(project / "install.sh", ["--no-docker", "--no-optional", "--no-node"],
                        home, log, prelude=prelude,
                        env={"ZENSYNORA_PYTHON": str(project / "venv" / "bin" / "python"), "FAIL_LOCK": "1"})
    assert result.returncode != 0
    assert "--no-deps" not in log.read_text(encoding="utf-8")


def test_docker_installer_quotes_project_path_and_tag(tmp_path):
    project, home, log = project_fixture(tmp_path, "install.sh")
    prelude = (
        'uname() { [[ "$1" == -s ]] && echo Linux || echo x86_64; }; '
        'docker() { printf "docker: %s\\n" "$@" >> "$TEST_LOG"; '
        '[[ "$1" == inspect ]] && echo healthy; return 0; }; '
        'sleep() { :; }; export -f uname docker sleep'
    )
    result = run_script(project / "install.sh", ["--docker", "--yes", "--docker-tag", "tag;inert"],
                        home, log, prelude=prelude)
    assert result.returncode == 0, result.stderr
    calls = log.read_text(encoding="utf-8").splitlines()
    assert "docker: tag;inert" in calls
    assert any(line.endswith("/project with spaces/Dockerfile") for line in calls)
    assert any(line.endswith("/project with spaces/docker-compose.yml") for line in calls)


@pytest.mark.parametrize("flags,preserved", [(["--yes"], True), (["--yes", "--keep-data", "--purge"], True),
                                            (["--yes", "--purge"], False)])
def test_uninstall_requires_explicit_data_removal(tmp_path, flags, preserved):
    base = tmp_path / "managed base"
    project = base / "releases" / "current"
    project.mkdir(parents=True)
    shutil.copyfile(ROOT / "uninstall.sh", project / "uninstall.sh")
    (base / "backups").mkdir()
    (base / "releases" / "old").mkdir()
    (project / "data").mkdir()
    home = tmp_path / "home"
    data = home / ".myclaw"
    data.mkdir(parents=True)
    for name in ("scheduler_jobs.jsonl", "memory_user.db", "cost_tracking.db",
                 "vectors.db", "prompts.jsonl", "knowledge_gaps.jsonl"):
        (data / name).write_text("data", encoding="utf-8")
    log = tmp_path / "calls"
    prelude = (
        'docker() { return 1; }; systemctl() { return 1; }; pgrep() { return 1; };\n'
        'rm() { printf "rm: %s\\n" "$@" >> "$TEST_LOG"; }; export -f docker systemctl pgrep rm'
    )
    result = run_script(project / "uninstall.sh", ["--traditional-only", *flags],
                        home, log, prelude=prelude)
    assert result.returncode == 0, result.stderr
    calls = log.read_text(encoding="utf-8") if log.exists() else ""
    data_deletions = [line for line in calls.splitlines()
                      if ".myclaw" in line or line.endswith(("/backups", "/data", "/managed base", "/releases/old"))]
    assert bool(data_deletions) is not preserved, calls


def test_updater_rejects_non_linux_before_invoking_python(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    log = tmp_path / "calls"
    result = run_script(ROOT / "update.sh", ["--help"], home, log,
                        prelude='uname() { echo Darwin; }; export -f uname')
    assert result.returncode != 0
    assert "Linux/WSL only" in result.stderr
    assert not log.exists()


def test_systemd_unit_quotes_paths():
    script = (ROOT / "install.sh").read_text(encoding="utf-8")
    assert 'WorkingDirectory="$SERVICE_DIR"' in script
    assert 'EnvironmentFile="-$SERVICE_DIR/.env"' in script
    assert 'ExecStart="$CLI_PATH" gateway' in script
