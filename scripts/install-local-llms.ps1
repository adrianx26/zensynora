<#
.SYNOPSIS
    Install/update Ollama and the official CPU-only llama.cpp build on Windows.
.DESCRIPTION
    Requires Windows x64 and winget for Ollama installation/upgrades.
    Preserves ZenSynora settings, models, and a backup of any replaced llama.cpp.
    Does not stop servers. Close llama-server before updating its installation.
    Start Ollama with start-ollama-cpu.ps1 to keep GPU discovery disabled.
    Ollama's official package includes optional GPU libraries; this script does
    not install separate CUDA/ROCm toolkits or GPU builds of llama.cpp.
.PARAMETER SkipOllama
    Leave Ollama's installation untouched.
.PARAMETER SkipLlamaCpp
    Leave llama.cpp's installation untouched.
.PARAMETER InstallDir
    Alternate llama.cpp folder for a side-by-side install while a server runs.
.EXAMPLE
    powershell -File scripts\install-local-llms.ps1
#>
[CmdletBinding()]
param(
    [switch]$SkipOllama,
    [switch]$SkipLlamaCpp,
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA 'Programs\llama.cpp')
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

function Invoke-Native([string]$exe, [string]$argumentLine) {
    # Windows PowerShell treats redirected native stderr as an error record.
    $info = New-Object System.Diagnostics.ProcessStartInfo
    $info.FileName = $exe
    $info.Arguments = $argumentLine
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $process = New-Object System.Diagnostics.Process
    $process.StartInfo = $info
    try {
        [void]$process.Start()
        $stdout = $process.StandardOutput.ReadToEndAsync()
        $stderr = $process.StandardError.ReadToEndAsync()
        $process.WaitForExit()
        $output = ($stdout.Result + $stderr.Result).Trim()
        if ($process.ExitCode -ne 0) {
            throw "$exe exited with code $($process.ExitCode): $output"
        }
        return $output
    } finally {
        $process.Dispose()
    }
}

function Assert-CpuBuild([string]$directory, [string]$build) {
    $version = Invoke-Native (Join-Path $directory 'llama-server.exe') '--version'
    if ($version -notmatch "\bbuild $build\b") {
        throw "Expected llama.cpp build $build; got: $version"
    }
    $accelerators = @(Get-ChildItem -LiteralPath $directory -Filter 'ggml-*.dll' |
        Where-Object { $_.Name -match '^ggml-(cuda|vulkan|hip|sycl|opencl|openvino)' })
    if ($accelerators.Count -gt 0) {
        throw "The installation at $directory contains accelerator backends."
    }
    Write-Host $version
}

if ($env:OS -ne 'Windows_NT' -or
    [Environment]::GetEnvironmentVariable('PROCESSOR_ARCHITECTURE', 'Machine') -ne 'AMD64') {
    throw 'This installer supports Windows x64 only.'
}
$headers = @{ 'User-Agent' = 'zensynora-installer' }

if (-not $SkipOllama) {
    $ollamaExe = Join-Path $env:LOCALAPPDATA 'Programs\Ollama\ollama.exe'
    $release = Invoke-RestMethod 'https://api.github.com/repos/ollama/ollama/releases/latest' `
        -Headers $headers -TimeoutSec 30
    $latest = $release.tag_name.TrimStart('v')
    $installed = if (Test-Path -LiteralPath $ollamaExe) {
        Invoke-Native $ollamaExe '--version'
    } else { '' }
    if ($installed -notmatch "\b$([regex]::Escape($latest))\b") {
        $winget = (Get-Command winget -ErrorAction Stop).Source
        $action = if (Test-Path -LiteralPath $ollamaExe) { 'upgrade' } else { 'install' }
        Write-Host (Invoke-Native $winget "$action --id Ollama.Ollama --exact --accept-package-agreements --accept-source-agreements --silent")
        $installed = Invoke-Native $ollamaExe '--version'
        if ($installed -notmatch "\b$([regex]::Escape($latest))\b") {
            throw "Ollama did not reach release ${latest}: $installed"
        }
    }
    Write-Host "Ollama: $installed"
}

if (-not $SkipLlamaCpp) {
    $llamaDir = [IO.Path]::GetFullPath($InstallDir)
    $releases = Invoke-RestMethod 'https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=10' `
        -Headers $headers -TimeoutSec 30
    # The latest semantic-version tag may contain no binaries; use a build release.
    $release = $releases | Where-Object {
        $_.tag_name -match '^b\d+$' -and
        @($_.assets | Where-Object { $_.name -match 'bin-win-cpu-x64\.zip$' }).Count -gt 0
    } | Select-Object -First 1
    if (-not $release) { throw 'No official Windows x64 CPU build was found.' }
    $asset = $release.assets | Where-Object { $_.name -match 'bin-win-cpu-x64\.zip$' } |
        Select-Object -First 1
    $build = $release.tag_name.Substring(1)
    $serverExe = Join-Path $llamaDir 'llama-server.exe'
    $current = if (Test-Path -LiteralPath $serverExe) {
        Invoke-Native $serverExe '--version'
    } else { '' }
    $accelerators = @()
    if (Test-Path -LiteralPath $llamaDir) {
        $accelerators = @(Get-ChildItem -LiteralPath $llamaDir -Filter 'ggml-*.dll' |
            Where-Object { $_.Name -match '^ggml-(cuda|vulkan|hip|sycl|opencl|openvino)' })
    }
    if ($current -match "\bbuild $build\b" -and $accelerators.Count -eq 0) {
        Assert-CpuBuild $llamaDir $build
        Write-Host 'llama.cpp CPU build is already current; nothing downloaded.'
    } else {
        $running = @(Get-CimInstance Win32_Process |
            Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith(
                "$llamaDir\", [StringComparison]::OrdinalIgnoreCase) })
        if ($running.Count -gt 0) {
            throw "Close the programs using $llamaDir before upgrading (PIDs: $($running.ProcessId -join ', '))."
        }
        $stage = Join-Path (Split-Path $llamaDir) ("llama.cpp-stage-" + [Guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path $stage -Force | Out-Null
        $zip = Join-Path $stage $asset.name
        $unpacked = Join-Path $stage 'unpacked'
        $backup = "$llamaDir-backup-$([Guid]::NewGuid().ToString('N'))"
        try {
            Write-Host "Downloading $($asset.name)..."
            Invoke-WebRequest $asset.browser_download_url -OutFile $zip -UseBasicParsing -TimeoutSec 1800
            if ((Get-Item -LiteralPath $zip).Length -ne $asset.size) {
                throw "Incomplete download at $zip; installation unchanged."
            }
            if ($asset.digest -match '^sha256:(.+)$') {
                if ((Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash -ne (([string]$Matches[1]).ToUpperInvariant())) {
                    throw "Checksum mismatch for $zip; installation unchanged."
                }
            } else {
                Write-Warning 'Release provides no SHA256 digest; validating archive size and executable.'
            }
            Expand-Archive -LiteralPath $zip -DestinationPath $unpacked
            Assert-CpuBuild $unpacked $build
            if (Test-Path -LiteralPath $llamaDir) {
                Move-Item -LiteralPath $llamaDir -Destination $backup
            }
            Move-Item -LiteralPath $unpacked -Destination $llamaDir
        } catch {
            if (Test-Path -LiteralPath $backup) {
                if (-not (Test-Path -LiteralPath $llamaDir)) {
                    Move-Item -LiteralPath $backup -Destination $llamaDir
                }
            }
            throw
        } finally {
            if (Test-Path -LiteralPath $stage) {
                Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue
            }
        }
        if (Test-Path -LiteralPath $backup) { Write-Host "Previous installation retained at $backup" }
        Write-Host "Installed llama.cpp CPU build $build in $llamaDir"
    }
}

Write-Host 'Settings and models were not changed.'
Write-Host 'Start CPU Ollama: powershell -File scripts\start-ollama-cpu.ps1'
Write-Host 'Start llama.cpp: Settings -> LLMs -> choose a GGUF -> Run.'
