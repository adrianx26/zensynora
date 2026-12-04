<#
.SYNOPSIS
    Run Ollama on loopback with CPU-only inference until Ctrl+C.
.DESCRIPTION
    GPU visibility is changed only for this process and its children.
    No system/user environment settings, model stores or other servers change.
    Close an existing Ollama server first; this launcher never stops it for you.
#>
[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
$exe = Join-Path $env:LOCALAPPDATA 'Programs\Ollama\ollama.exe'
if (-not (Test-Path -LiteralPath $exe)) { throw "Ollama was not found at $exe" }
$values = @{
    OLLAMA_HOST = '127.0.0.1:11434'
    OLLAMA_LLM_LIBRARY = 'cpu'
    OLLAMA_VULKAN = 'false'
    CUDA_VISIBLE_DEVICES = '-1'
    HIP_VISIBLE_DEVICES = '-1'
    ROCR_VISIBLE_DEVICES = '-1'
    GGML_VK_VISIBLE_DEVICES = '-1'
}
$previous = @{}
try {
    foreach ($name in $values.Keys) {
        $previous[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
        [Environment]::SetEnvironmentVariable($name, $values[$name], 'Process')
    }
    & $exe serve
    if ($LASTEXITCODE -ne 0) { throw "Ollama exited with code $LASTEXITCODE" }
} finally {
    foreach ($name in $previous.Keys) {
        [Environment]::SetEnvironmentVariable($name, $previous[$name], 'Process')
    }
}
