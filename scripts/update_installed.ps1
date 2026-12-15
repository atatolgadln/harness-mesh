<#
.SYNOPSIS
    Silently installs/updates HarnessMesh from the latest NSIS installer (zero wizard clicks).
.EXAMPLE
    .\scripts\update_installed.ps1              # Silent update using existing Setup .exe
    .\scripts\update_installed.ps1 -Build       # Rebuild NSIS first, then silent update
    .\scripts\update_installed.ps1 -Launch      # Silent update and launch HarnessMesh
#>
param(
    [switch]$Build,
    [switch]$Launch
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot

if ($Build) {
    & (Join-Path $PSScriptRoot "build_windows.ps1")
    if ($LASTEXITCODE -ne 0) { throw "Build failed." }
}

$Installer = Get-ChildItem (Join-Path $RepoRoot "desktop\dist\HarnessMesh Setup *.exe") |
    Sort-Object LastWriteTime -Descending |
    Select-Object -First 1

if (-not $Installer) {
    throw "No NSIS installer found in desktop/dist/. Run with -Build first."
}

Write-Host "==> Silent install: $($Installer.Name)" -ForegroundColor Cyan
$proc = Start-Process -FilePath $Installer.FullName -ArgumentList "/S" -Wait -PassThru
if ($proc.ExitCode -ne 0) {
    throw "Silent installer exited with code $($proc.ExitCode)."
}

Write-Host "==> HarnessMesh updated silently!" -ForegroundColor Green

if ($Launch) {
    $InstalledExe = Join-Path $env:LOCALAPPDATA "Programs\HarnessMesh\HarnessMesh.exe"
    if (Test-Path $InstalledExe) {
        Start-Process -FilePath $InstalledExe
    }
}
