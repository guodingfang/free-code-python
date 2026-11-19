# Starts free-agent and keeps it alive.
#
# Why: if the process dies, free-gateway has no upstream for /api/agent/**
# and the frontend sees an opaque 500. This script restarts it automatically.
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File scripts/run-agent.ps1
#   powershell -ExecutionPolicy Bypass -File scripts/run-agent.ps1 -Port 8085 -NoRestart

param(
    [int]$Port = 8085,
    [switch]$NoRestart
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.venv\Scripts\python.exe'

if (-not (Test-Path $python)) {
    throw "venv not found: $python"
}

Set-Location $root

while ($true) {
    Write-Host "[run-agent] starting uvicorn on $Port $(Get-Date -Format 'HH:mm:ss')"
    & $python -m uvicorn free_agent.main:app --host 127.0.0.1 --port $Port --log-level info
    $code = $LASTEXITCODE
    Write-Host "[run-agent] exited with $code $(Get-Date -Format 'HH:mm:ss')"
    if ($NoRestart) {
        exit $code
    }
    Start-Sleep -Seconds 3
}
