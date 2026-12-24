[CmdletBinding()]
param(
    [string]$Python = "python",
    [switch]$Dev,
    [string]$HcuDir
)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Push-Location -LiteralPath $Root
try {
    if ($Root -notmatch '^D:\\') { throw "Use a local D: drive checkout for project-local caches." }
    $Cache = Join-Path $Root ".cache"
    $TempDir = Join-Path $Cache "tmp"
    New-Item -ItemType Directory -Force -Path $TempDir | Out-Null
    $env:TMP = $env:TEMP = $env:TMPDIR = $TempDir
    $env:PIP_CACHE_DIR = Join-Path $Cache "pip"
    $env:PIP_DISABLE_PIP_VERSION_CHECK = "1"
    $env:PYTHONNOUSERSITE = $env:PYTHONDONTWRITEBYTECODE = $env:PYTHONUTF8 = "1"
    $venv = Join-Path $Root ".venv\Scripts\python.exe"
    if (-not (Test-Path -LiteralPath $venv)) {
        & $Python -I -B -c 'import sys; sys.exit(int(sys.version_info[:2] != (3,12) or sys.maxsize < 2**32))'
        if ($LASTEXITCODE) { throw "Use 64-bit Python 3.12." }
        & $Python -I -B -m venv .venv
        if ($LASTEXITCODE) { throw "Unable to create the Python environment." }
    }
    $requirements = if ($Dev) { "requirements-dev.txt" } else { "requirements.txt" }
    & $venv -B -m pip install --only-binary=:all: --no-compile -r $requirements
    if ($LASTEXITCODE) { throw "Python dependency installation failed." }
    & $venv -B scripts\configure.py
    if ($LASTEXITCODE) { throw "Configuration failed." }
    if ($HcuDir) {
        & $venv -B scripts\import_hcu.py $HcuDir
        if ($LASTEXITCODE) { throw "HCU import failed." }
    }
} finally {
    Pop-Location
}
