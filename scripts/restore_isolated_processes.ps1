<#
.SYNOPSIS
    Read-only self-check and explicit-confirmation restoration script for isolated desktop-control processes.
.DESCRIPTION
    Reads $ProjectRoot\config\suspended_processes.json.
    By default runs in dry-run (-WhatIf) mode: inspects each recorded executable path and live process state
    WITHOUT launching or modifying anything.
    Pass -Apply to actually restore stopped processes (prompts for interactive confirmation unless -Force is set).
#>
[CmdletBinding()]
param(
    [switch]$Apply,
    [switch]$Force,
    [string]$ConfigPath = ""
)

$ErrorActionPreference = "Stop"
if (-not $ConfigPath) {
    $ConfigPath = Join-Path (Split-Path -Parent $PSScriptRoot) "config\suspended_processes.json"
}

Write-Host "=== SwiftDesk Isolated Process Self-Check & Safe Restore ===" -ForegroundColor Cyan
Write-Host "Config: $ConfigPath"
Write-Host "Mode  : $(if ($Apply) { 'APPLY (Explicit Restore)' } else { 'WHAT-IF DRY-RUN (Read-Only, zero changes)' })" -ForegroundColor $(if ($Apply) { 'Yellow' } else { 'Green' })

if (-not (Test-Path -LiteralPath $ConfigPath)) {
    Write-Host "[INFO] No suspended_processes.json found; nothing isolated to restore. No process was started." -ForegroundColor Green
    exit 0
}

$entries = Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
if (-not $entries) {
    Write-Host "[INFO] suspended_processes.json is empty. No process was started." -ForegroundColor Green
    exit 0
}

$runningNames = @{}
Get-Process | ForEach-Object { $runningNames[$_.ProcessName.ToLower()] = $true }

$toRestore = @()
foreach ($item in $entries) {
    $name = [string]$item.name
    $exe = [string]$item.exe
    $baseName = [System.IO.Path]::GetFileNameWithoutExtension($name).ToLower()
    $exists = Test-Path -LiteralPath $exe
    $isRunning = $runningNames.ContainsKey($baseName)
    $isHelperChild = ($name -match "computer-use|codex-computer-use-swift")

    Write-Host ("- {0} | running={1} | exists={2} | helper={3} | path={4}" -f $name, $isRunning, $exists, $isHelperChild, $exe)
    if ($exists -and (-not $isRunning) -and (-not $isHelperChild)) {
        $toRestore += $item
    }
}

if (-not $Apply) {
    Write-Host ""
    Write-Host "[WHAT-IF] Dry-run complete. No process was started." -ForegroundColor Green
    if ($toRestore.Count -gt 0) {
        Write-Host ("  Candidate top-level app(s) ready to restore with -Apply: {0}" -f (($toRestore | ForEach-Object { $_.name }) -join ", "))
    } else {
        Write-Host "  All candidate top-level apps are already running or managed by their parent app."
    }
    exit 0
}

if ($toRestore.Count -eq 0) {
    Write-Host "[INFO] No stopped top-level process needs manual restoration (child helper processes are auto-managed by their parent app)." -ForegroundColor Green
    exit 0
}

if (-not $Force) {
    $namesStr = ($toRestore | ForEach-Object { $_.name }) -join ", "
    $ans = Read-Host "Confirm restoring [$namesStr]? Type YES to proceed"
    if ($ans -ne "YES") {
        Write-Host "[CANCELLED] Restoration aborted by user." -ForegroundColor Yellow
        exit 0
    }
}

foreach ($item in $toRestore) {
    Write-Host "[RESTORE] Starting $($item.name) ($($item.exe))..." -ForegroundColor Yellow
    Start-Process -FilePath $item.exe
}
Write-Host "[DONE] Selected processes restored." -ForegroundColor Green
