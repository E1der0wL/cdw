@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
    echo CDW needs the Python virtual environment in .venv. See README.md.
    pause
    exit /b 1
)
set "PYTHONPATH=%~dp0src"
start "" "%~dp0.venv\Scripts\pythonw.exe" -m cdw --data-dir "%~dp0.artifacts\test-data"
