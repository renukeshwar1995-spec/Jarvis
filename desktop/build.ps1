# Builds the Jarvis desktop app and its installer.
#   powershell -ExecutionPolicy Bypass -File desktop\build.ps1
# Output: dist\Jarvis\Jarvis.exe (the app) and dist\installer\JarvisSetup-<version>.exe (what you give to users).
param([string]$Version = "1.0.0")
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$py = Join-Path $root "venv\Scripts\python.exe"
if (-not (Test-Path $py)) { python -m venv venv }
& $py -m pip install --quiet -r requirements.txt pyinstaller
if ($LASTEXITCODE -ne 0) { throw "pip install failed" }

$cfg = Get-Content jarvis_config.json -Raw | ConvertFrom-Json
if (-not $cfg.JARVIS_CLIENT_ID -or -not $cfg.JARVIS_GATEWAY_URL) {
  Write-Warning "jarvis_config.json has no JARVIS_CLIENT_ID / JARVIS_GATEWAY_URL yet: the build will run in demo mode (no Microsoft sign-in, no AI). See docs/SAAS_SETUP.md."
}

& $py -m PyInstaller desktop\jarvis.spec --noconfirm --clean --distpath dist --workpath build
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }

$iscc = @("${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe", "$env:ProgramFiles\Inno Setup 6\ISCC.exe",
          "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe") | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $iscc) {
  Write-Warning "Inno Setup 6 not found - built dist\Jarvis\Jarvis.exe but not the installer. Install it with: winget install JRSoftware.InnoSetup"
  exit 0
}
$env:JARVIS_VERSION = $Version
& $iscc desktop\installer.iss
if ($LASTEXITCODE -ne 0) { throw "Inno Setup failed" }
Write-Host "Installer: dist\installer\JarvisSetup-$Version.exe"
