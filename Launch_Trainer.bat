@echo off
setlocal
cd /d "%~dp0"

set "PY_CMD="
where py >nul 2>nul
if not errorlevel 1 (
    py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
    if not errorlevel 1 set "PY_CMD=py -3"
)
if not defined PY_CMD (
    where python >nul 2>nul
    if not errorlevel 1 (
        python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
        if not errorlevel 1 set "PY_CMD=python"
    )
)
if not defined PY_CMD (
    echo Spirit City Trainer requires Python 3.10 or newer with tkinter.
    echo Install Python from https://www.python.org/downloads/ or use the packaged exe build.
    pause
    exit /b 1
)

%PY_CMD% -B spirit_city_trainer.py
if errorlevel 1 pause
endlocal
