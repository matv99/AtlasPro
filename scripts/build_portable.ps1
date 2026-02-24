param(
    [switch]$Clean
)

$ErrorActionPreference = "Stop"

$projectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $projectRoot

if ($Clean) {
    Write-Host "Cleaning previous build outputs..."
    if (Test-Path "build") { Remove-Item "build" -Recurse -Force }
    if (Test-Path "dist") { Remove-Item "dist" -Recurse -Force }
}

Write-Host "Ensuring PyInstaller is available..."
python -m pip show pyinstaller | Out-Null
if ($LASTEXITCODE -ne 0) {
    python -m pip install pyinstaller
}

$iconPath = Join-Path $projectRoot "assets\icons\atlaspro.ico"
if (-not (Test-Path $iconPath)) {
    throw "Icon not found at $iconPath. Run: python scripts\generate_app_icon.py"
}

Write-Host "Building portable Atlas Pro bundle..."
python -m PyInstaller `
    --noconfirm `
    --clean `
    --windowed `
    --name AtlasPro `
    --icon $iconPath `
    --add-data "map.html;." `
    --add-data "assets;assets" `
    --collect-submodules PySide6.QtWebEngineCore `
    --collect-submodules PySide6.QtWebEngineWidgets `
    --collect-submodules PySide6.QtWebChannel `
    main.py

if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller build failed."
}

Write-Host ""
Write-Host "Portable build complete:"
Write-Host "  $projectRoot\dist\AtlasPro"
Write-Host ""
Write-Host "Share the whole dist\AtlasPro folder with your tester."
