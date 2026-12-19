# Builds dist\KhataShop.exe (one file; the shop computers need nothing else installed).
# Run from this folder in PowerShell:   .\build.ps1
Set-Location $PSScriptRoot

function Step($what) { if ($LASTEXITCODE -ne 0) { Write-Host "FAILED: $what" -ForegroundColor Red; exit 1 } }

if (-not (Test-Path ".venv\Scripts\python.exe")) {
    py -3.12 -m venv .venv; Step "creating .venv"
}
& .venv\Scripts\python.exe -m pip install --quiet --disable-pip-version-check pywebview==6.2.1 pyinstaller==6.22.3
Step "installing pywebview and pyinstaller"

# Copy the web app's current Generate Bill / sign-in screens, CSS and JS (the web app is only read).
if (Test-Path "..\khatashop_python\app\__init__.py") {
    & .venv\Scripts\python.exe tools\import_web_ui.py --webapp ..\khatashop_python
    Step "copying the web app's screens"
} else {
    Write-Host "Web app folder not found: building with the screens copied last time."
}

& .venv\Scripts\pyinstaller.exe --noconfirm --clean --onefile --windowed `
    --name KhataShop `
    --icon desktop\ui\khatashop.ico `
    --add-data "desktop\ui;desktop\ui" `
    --exclude-module PIL --exclude-module tkinter `
    --log-level WARN `
    run_desktop.py
Step "building the exe"
Remove-Item -Recurse -Force build -ErrorAction SilentlyContinue

Write-Host ""
Write-Host "Built: $PSScriptRoot\dist\KhataShop.exe" -ForegroundColor Green
