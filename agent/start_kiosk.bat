@echo off
setlocal

REM Resolve repo root (parent of agent\)
cd /d "%~dp0.."

echo [%date% %time%] Starting Kiosk Manager Agent...

REM Give Wi-Fi a few seconds to connect after boot before attempting git pull
timeout /t 8 /nobreak >nul

REM Optional auto-update via git pull (fails gracefully if offline or git is unavailable)
where git >nul 2>&1
if %errorlevel%==0 (
    echo [%date% %time%] Pulling latest updates from Git...
    git pull --ff-only
) else (
    echo [%date% %time%] git not found on PATH; skipping auto-update.
)

REM Prefer agent\.venv, then root .venv, then system python
if exist "agent\.venv\Scripts\python.exe" (
    set "PYTHON_EXE=agent\.venv\Scripts\python.exe"
) else if exist ".venv\Scripts\python.exe" (
    set "PYTHON_EXE=.venv\Scripts\python.exe"
) else (
    set "PYTHON_EXE=python"
)

echo [%date% %time%] Launching kiosk_agent.py using %PYTHON_EXE%...
"%PYTHON_EXE%" "agent\kiosk_agent.py"

endlocal
