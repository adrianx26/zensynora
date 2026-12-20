"""Windows launcher tests without installing packages or running the application."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import uuid

import pytest


ROOT = Path(__file__).resolve().parents[1]
PORTABLE = ROOT / "install_and_run_portable.bat"
INSTALLER = ROOT / "scripts" / "install-local-llms.ps1"


def test_portable_launcher_uses_minimum_python_and_hashed_lock():
    text = PORTABLE.read_text(encoding="utf-8")
    assert "sys.version_info >= (3, 11, 5)" in text
    assert "--require-hashes" in text
    assert "-r \"%LOCK_PATH%\"" in text
    assert "--no-deps" in text
    assert "MYCLAW_HOME" in text
    assert "set \"LOCK_PATH=%BASE_PATH%requirements-lock.txt\"" in text


def test_portable_launcher_does_not_claim_managed_updater_support():
    text = PORTABLE.read_text(encoding="utf-8").lower()
    assert "symlink" not in text
    assert "managed updater" not in text
    assert "node 22" not in text


def test_llm_installer_has_install_checks_and_staging_cleanup():
    text = INSTALLER.read_text(encoding="utf-8")
    assert "Windows x64 only" in text
    assert "Checksum mismatch" in text
    assert "Close the programs using" in text
    assert "Remove-Item -LiteralPath $stage -Recurse -Force" in text


@pytest.mark.skipif(sys.platform != "win32", reason="Windows batch launcher")
@pytest.mark.parametrize("existing", [False, True])
def test_portable_bootstrap_with_fake_interpreter(existing):
    root = ROOT / (".windows-lifecycle-" + uuid.uuid4().hex)
    root.mkdir()
    try:
        # Spaces exercise quoting; the executable stubs out venv, pip and myclaw.
        base = root / "portable space"
        binary = root / "fake bin"
        base.mkdir()
        binary.mkdir()
        (base / "pyproject.toml").write_text("")
        (base / "requirements-lock.txt").write_text("")
        shutil.copyfile(PORTABLE, base / PORTABLE.name)
        source = root / "fake.cs"
        source.write_text(r'''
using System;
using System.IO;
using System.Reflection;
public class FakePython {
    public static int Main(string[] args) {
        File.AppendAllText(Environment.GetEnvironmentVariable("FAKE_LOG"),
            String.Join("|", args) + "\n");
        if (args.Length >= 3 && args[args.Length - 2] == "venv") {
            string scripts = Path.Combine(args[args.Length - 1], "Scripts");
            Directory.CreateDirectory(scripts);
            File.Copy(Assembly.GetExecutingAssembly().Location,
                Path.Combine(scripts, "python.exe"), true);
            File.WriteAllText(Path.Combine(scripts, "activate.bat"), "@echo off\r\n");
        }
        if (args.Length >= 2 && args[0] == "-m" && args[1] == "myclaw") {
            File.AppendAllText(Environment.GetEnvironmentVariable("FAKE_LOG"),
                "HOME=" + Environment.GetEnvironmentVariable("USERPROFILE") + "\n");
            return 7;
        }
        return 0;
    }
}
''')
        exe = binary / "py.exe"
        env = {
            **os.environ,
            "PATH": str(binary) + os.pathsep + os.environ["PATH"],
            "FAKE_LOG": str(root / "commands.log"),
            "FAKE_SOURCE": str(source),
            "FAKE_EXE": str(exe),
        }
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             "Add-Type -Path $env:FAKE_SOURCE -OutputAssembly $env:FAKE_EXE -OutputType ConsoleApplication"],
            env=env, check=True, capture_output=True, timeout=30,
        )
        if existing:
            scripts = base / "venv" / "Scripts"
            scripts.mkdir(parents=True)
            shutil.copyfile(exe, scripts / "python.exe")
            (scripts / "activate.bat").write_text("@echo off\n")
        result = subprocess.run(
            ["cmd.exe", "/d", "/c", "call", str(base / PORTABLE.name), "probe"],
            env=env, input="\n", text=True, capture_output=True, timeout=30,
        )
        commands = (root / "commands.log").read_text().splitlines()
        assert result.returncode == 7, result.stdout + result.stderr
        assert any("--require-hashes" in line and str(base / "requirements-lock.txt") in line
                   for line in commands)
        assert any("--no-deps" in line and str(base) in line for line in commands)
        assert "HOME=" + str(base / "data") in commands
        assert any("-m|venv|" in line for line in commands) != existing
    finally:
        shutil.rmtree(root)
