"""Windows PowerShell installer regressions without network or real installations."""
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell scripts")
INSTALLER = Path(__file__).resolve().parents[1] / "scripts" / "install-local-llms.ps1"
LAUNCHER = INSTALLER.with_name("start-ollama-cpu.ps1")


def run_powershell(code, **environment):
    executable = shutil.which("powershell")
    if not executable:
        pytest.skip("Windows PowerShell is not installed")
    result = subprocess.run(
        [executable, "-NoProfile", "-NonInteractive", "-Command", code],
        capture_output=True, text=True, timeout=60,
        env={**os.environ, "INSTALLER": str(INSTALLER), "LAUNCHER": str(LAUNCHER), **environment},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def test_local_llm_scripts_parse_in_windows_powershell():
    run_powershell("""
        $ErrorActionPreference = 'Stop'
        foreach ($file in @($env:INSTALLER, $env:LAUNCHER)) {
            $tokens = $null; $errors = $null
            [void][System.Management.Automation.Language.Parser]::ParseFile(
                $file, [ref]$tokens, [ref]$errors)
            if ($errors.Count) { throw ($errors | Out-String) }
        }
    """)


@pytest.mark.parametrize("exit_code", [0, 7])
def test_native_stderr_and_exit_status(exit_code):
    output = run_powershell("""
        $ErrorActionPreference = 'Stop'
        $ast = [System.Management.Automation.Language.Parser]::ParseFile(
            $env:INSTALLER, [ref]$null, [ref]$null)
        $fn = $ast.Find({param($n)
            $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
            $n.Name -eq 'Invoke-Native'
        }, $true)
        Invoke-Expression $fn.Extent.Text
        $arguments = '-c "import sys; print(''out''); print(''version'', file=sys.stderr); sys.exit(' +
            $env:EXIT_CODE + ')"'
        if ($env:EXIT_CODE -eq '0') {
            Invoke-Native $env:PYTHON_EXE $arguments
        } else {
            try { Invoke-Native $env:PYTHON_EXE $arguments; throw 'Failure swallowed' }
            catch {
                if ($_.Exception.Message -notmatch 'exited with code 7:') { throw }
                Write-Output $_.Exception.Message
            }
        }
    """, PYTHON_EXE=sys.executable, EXIT_CODE=str(exit_code))
    assert "out" in output and "version" in output


@pytest.mark.parametrize("gpu_backend", [False, True])
def test_installer_idempotency_and_cpu_replacement(tmp_path, gpu_backend):
    installation = tmp_path / "Programs" / "llama.cpp"
    installation.mkdir(parents=True)
    (installation / "llama-server.exe").write_bytes(b"old")
    if gpu_backend:
        (installation / "ggml-cuda.dll").touch()
    sentinel = tmp_path / "config.json"
    sentinel.write_bytes(b"existing-settings")
    output = run_powershell("""
        $ErrorActionPreference = 'Stop'
        $ast = [System.Management.Automation.Language.Parser]::ParseFile(
            $env:INSTALLER, [ref]$null, [ref]$null)
        $body = ($ast.EndBlock.Statements | Where-Object {
            $_ -isnot [System.Management.Automation.Language.FunctionDefinitionAst]
        } | ForEach-Object { $_.Extent.Text }) -join "`n"
        $assert = $ast.Find({param($n)
            $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
            $n.Name -eq 'Assert-CpuBuild'
        }, $true)
        Invoke-Expression $assert.Extent.Text
        function Invoke-Native($exe, $arguments) {
            if (-not (Test-Path -LiteralPath $exe)) { throw 'Missing executable' }
            return 'version: 1.1.1-dev (build 12345, commit test)'
        }
        function Invoke-RestMethod {
            $asset = [pscustomobject]@{name='llama-b12345-bin-win-cpu-x64.zip';
                size=3; digest=''; browser_download_url='https://example.invalid/build'}
            return @([pscustomobject]@{tag_name='v1.1.1'; assets=@()},
                [pscustomobject]@{tag_name='b12345'; assets=@($asset)})
        }
        function Invoke-WebRequest($OutFile) {
            [IO.File]::WriteAllBytes($OutFile, [byte[]]@(1,2,3))
        }
        function Expand-Archive($DestinationPath) {
            New-Item -ItemType Directory -Path $DestinationPath | Out-Null
            [IO.File]::WriteAllText((Join-Path $DestinationPath 'llama-server.exe'), 'new')
        }
        function Get-CimInstance { return @() }
        $SkipOllama = $true; $SkipLlamaCpp = $false
        $InstallDir = Join-Path $env:LOCALAPPDATA 'Programs\\llama.cpp'
        Invoke-Expression $body
    """, LOCALAPPDATA=str(tmp_path))
    assert sentinel.read_bytes() == b"existing-settings"
    if gpu_backend:
        assert (installation / "llama-server.exe").read_bytes() == b"new"
        assert not (installation / "ggml-cuda.dll").exists()
        backups = list(installation.parent.glob("llama.cpp-backup-*"))
        assert len(backups) == 1 and (backups[0] / "ggml-cuda.dll").exists()
        assert not list(installation.parent.glob("llama.cpp-stage-*"))
    else:
        assert "nothing downloaded" in output
        assert (installation / "llama-server.exe").read_bytes() == b"old"


@pytest.mark.parametrize("exit_code", [0, 5])
def test_cpu_launcher_scopes_environment_and_reports_failure(tmp_path, exit_code):
    run_powershell("""
        $ErrorActionPreference = 'Stop'
        $folder = Join-Path $env:LOCALAPPDATA 'Programs\\Ollama'
        New-Item -ItemType Directory -Path $folder -Force | Out-Null
        $source = @'
using System;
public class FakeOllama {
    public static int Main(string[] args) {
        if (args.Length != 1 || args[0] != "serve") return 10;
        if (Environment.GetEnvironmentVariable("OLLAMA_HOST") != "127.0.0.1:11434") return 11;
        if (Environment.GetEnvironmentVariable("OLLAMA_LLM_LIBRARY") != "cpu") return 12;
        if (Environment.GetEnvironmentVariable("OLLAMA_VULKAN") != "false") return 13;
        foreach (string key in new[] {"CUDA_VISIBLE_DEVICES", "HIP_VISIBLE_DEVICES",
                                     "ROCR_VISIBLE_DEVICES", "GGML_VK_VISIBLE_DEVICES"}) {
            if (Environment.GetEnvironmentVariable(key) != "-1") return 14;
        }
        return Int32.Parse(Environment.GetEnvironmentVariable("EXIT_CODE"));
    }
}
'@
        Add-Type -TypeDefinition $source -OutputAssembly (Join-Path $folder 'ollama.exe') `
            -OutputType ConsoleApplication
        $env:OLLAMA_LLM_LIBRARY = 'original'
        $env:CUDA_VISIBLE_DEVICES = '0'
        try {
            & $env:LAUNCHER
            if ($env:EXIT_CODE -ne '0') { throw 'Failure swallowed' }
        } catch {
            if ($env:EXIT_CODE -eq '0' -or
                $_.Exception.Message -notmatch 'Ollama exited with code 5') { throw }
        }
        if ($env:OLLAMA_LLM_LIBRARY -ne 'original' -or $env:CUDA_VISIBLE_DEVICES -ne '0') {
            throw 'Launcher changed the parent environment'
        }
        Write-Output 'Launcher environment restored'
        exit 0
    """, LOCALAPPDATA=str(tmp_path), EXIT_CODE=str(exit_code))
