@echo off
setlocal
title Imperium - Developer Setup
cd /d "%~dp0"

set "NO_PAUSE=%IMPERIUM_NO_PAUSE%"
if /i "%~1"=="--no-pause" set "NO_PAUSE=1"

echo Imperium developer setup
echo This source checkout uses Python only for development. Release packages include a private runtime.

set "BOOTSTRAP_PY="
python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
if not errorlevel 1 set "BOOTSTRAP_PY=python"
if not defined BOOTSTRAP_PY (
    py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
    if not errorlevel 1 set "BOOTSTRAP_PY=py -3"
)
if not defined BOOTSTRAP_PY (
    echo Python 3.10+ was not found. Download a self-contained Imperium release, or install Python 3.10+ for development.
    if not "%NO_PAUSE%"=="1" pause
    exit /b 1
)

if exist ".venv\Scripts\python.exe" if exist "STOP.bat" (
    echo Stopping any running local Imperium instance before updating .venv...
    call "%~dp0STOP.bat" >nul 2>nul
)

if not exist ".venv\Scripts\python.exe" (
    %BOOTSTRAP_PY% -m venv .venv
    if errorlevel 1 (
        echo Failed to create .venv virtual environment.
        if not "%NO_PAUSE%"=="1" pause
        exit /b 1
    )
)

".venv\Scripts\python.exe" -m pip install --disable-pip-version-check --upgrade pip >nul
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -e ".[dev,mcp,agents]"
if errorlevel 1 (
    echo Dependency installation failed. Ensure no background Python process is locking .venv and retry.
    if not "%NO_PAUSE%"=="1" pause
    exit /b 1
)

if not exist ".env" if exist ".env.example" copy ".env.example" ".env" >nul
for /f "usebackq delims=" %%V in (`".venv\Scripts\python.exe" -c "from local_model_router import __version__; print(__version__)"`) do set "IMPERIUM_VERSION=%%V"
echo Setup complete (Imperium v%IMPERIUM_VERSION%). START.bat will open the first-run wizard when no configuration exists.
if not "%NO_PAUSE%"=="1" pause
