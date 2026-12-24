<#
.SYNOPSIS
    Launch SwiftDesk Agent Desktop Client (zero extra toolchains, project-local Python 3.12 .venv).
.DESCRIPTION
    Starts the native Windows system tray + floating command overlay + 127.0.0.1 authenticated IPC.
    Does NOT register auto-start or modify Windows Registry.
#>
[CmdletBinding()]
param(
    [int]$Port = 18765,
    [ValidateSet("ctrl+alt+space", "alt+space", "off")]
    [string]$Hotkey = "ctrl+alt+space",
    [switch]$Hidden,
    [switch]$NoF12Kill,
    [ValidateSet("hcu", "cua")]
    [string]$Engine = "hcu"
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $ProjectRoot

# Keep all caches strictly on D:\
$env:UV_CACHE_DIR = "$ProjectRoot\.cache\uv"
$env:PIP_CACHE_DIR = "$ProjectRoot\.cache\pip"
$env:TMP = Join-Path (Get-Location) '.cache\tmp'
New-Item -ItemType Directory -Path $env:TMP -Force | Out-Null
$env:TEMP = $env:TMP
$env:TMPDIR = $env:TMP
$env:PYTHONDONTWRITEBYTECODE = "1"
$env:PYTHONNOUSERSITE = "1"
$env:PYTHONUTF8 = "1"
$env:HF_HOME = "$ProjectRoot\.cache\hf"

# Prevent accidental duplicate desktop client instances
$rtFile = "$ProjectRoot\config\ui_ipc_runtime.json"
if (Test-Path -LiteralPath $rtFile) {
    try {
        $rt = Get-Content -LiteralPath $rtFile -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($rt.pid -and (Get-Process -Id $rt.pid -ErrorAction SilentlyContinue)) {
            Write-Host "[SwiftDesk] Already running (PID=$($rt.pid), IPC=127.0.0.1:$($rt.port)). Showing overlay..." -ForegroundColor Cyan
            try {
                Invoke-RestMethod -Uri "http://127.0.0.1:$($rt.port)/ui/show" -Method Post -Headers @{ "X-SwiftDesk-Token" = $rt.token } -Body "{}" -ContentType "application/json" -TimeoutSec 2 | Out-Null
                exit 0
            } catch {
                throw "SwiftDesk is already running but did not respond. Do not start a second controller."
            }
        }
    } catch { throw }
}

$pyArgs = @(
    "$ProjectRoot\src\ui\desktop_client.py",
    "--port", "$Port",
    "--hotkey", "$Hotkey",
    "--engine", "$Engine"
)
if ($Hidden) { $pyArgs += "--start-hidden" }
if ($NoF12Kill) { $pyArgs += "--no-f12-kill" }

& "$ProjectRoot\.venv\Scripts\python.exe" @pyArgs
