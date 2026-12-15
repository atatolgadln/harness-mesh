<#
.SYNOPSIS
    Build HarnessMesh standalone Windows NSIS installer.
.DESCRIPTION
    1. Builds standalone Python backend (harness-mesh-server.exe) with PyInstaller (onedir mode).
    2. Copies entire backend directory (dist/harness-mesh-server/*) to desktop/backend/.
    3. Runs electron-builder to produce NSIS installer in desktop/dist/.
#>
param(
    [switch]$SkipBackend,
    [switch]$DirOnly
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$BackendDir = Join-Path $RepoRoot "desktop\backend"

Push-Location $RepoRoot
try {
    if (-not $SkipBackend) {
        Write-Host "==> [1/3] Building standalone backend with PyInstaller..." -ForegroundColor Cyan
        & $VenvPython -m PyInstaller --clean --noconfirm (Join-Path $RepoRoot "harness-mesh-server.spec")
        if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed." }

        Write-Host "==> [2/3] Staging backend directory into desktop/backend/..." -ForegroundColor Cyan
        # Clean the backend directory first
        if (Test-Path $BackendDir) {
            Remove-Item -Recurse -Force -Path $BackendDir
        }
        New-Item -ItemType Directory -Force -Path $BackendDir | Out-Null
        # Copy entire onedir bundle (harness-mesh-server.exe + all dependencies)
        $BackendDist = Join-Path $RepoRoot "dist\harness-mesh-server"
        Copy-Item -Force -Recurse "$BackendDist\*" $BackendDir
    }

    Write-Host "==> [3/3] Packaging Electron Desktop App..." -ForegroundColor Cyan
    Push-Location (Join-Path $RepoRoot "desktop")
    try {
        if ($DirOnly) {
            npm run pack:win
        } else {
            npm run dist:win
        }
        if ($LASTEXITCODE -ne 0) { throw "electron-builder failed." }
    } finally {
        Pop-Location
    }

    Write-Host "`nBuild complete! Outputs in desktop/dist/:" -ForegroundColor Green
    Get-ChildItem (Join-Path $RepoRoot "desktop\dist") -File | Select-Object Name, @{N="SizeMB";E={[math]::Round($_.Length/1MB, 2)}}
} finally {
    Pop-Location
}
