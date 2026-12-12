@echo off
setlocal
cd /d "%~dp0"
title Imperium - Local Model Router

if /i "%~1"=="--no-browser" set "IMPERIUM_NO_BROWSER=1"

if exist ".env" (
    for /f "usebackq eol=# tokens=1,* delims==" %%A in (".env") do (
        if not "%%A"=="" if not defined %%A set "%%A=%%B"
    )
)

if not defined IMPERIUM_HOME set "IMPERIUM_HOME=%LOCALAPPDATA%\Imperium"
if exist "%IMPERIUM_HOME%\.env" (
    for /f "usebackq eol=# tokens=1,* delims==" %%A in ("%IMPERIUM_HOME%\.env") do (
        if not "%%A"=="" if not defined %%A set "%%A=%%B"
    )
)
if not defined A0_LMM_ROUTER_CONFIG (
    if exist "conf\llama_cpp_servers.yaml" (
        set "A0_LMM_ROUTER_CONFIG=%CD%\conf\llama_cpp_servers.yaml"
    ) else (
        set "A0_LMM_ROUTER_CONFIG=%IMPERIUM_HOME%\conf\llama_cpp_servers.yaml"
    )
) else (
    if not exist "%A0_LMM_ROUTER_CONFIG%" if exist "%IMPERIUM_HOME%\conf\llama_cpp_servers.yaml" (
        set "A0_LMM_ROUTER_CONFIG=%IMPERIUM_HOME%\conf\llama_cpp_servers.yaml"
    )
)
for %%F in ("%A0_LMM_ROUTER_CONFIG%") do (
    set "A0_LMM_ROUTER_CONFIG=%%~fF"
    set "IMPERIUM_CONFIG_DIR=%%~dpF"
)

if not defined OBSERVER_HOST set "OBSERVER_HOST=127.0.0.1"
if not defined OBSERVER_PORT set "OBSERVER_PORT=9000"
set "PROBE_HOST=%OBSERVER_HOST%"
if "%PROBE_HOST%"=="0.0.0.0" set "PROBE_HOST=127.0.0.1"
if "%PROBE_HOST%"=="::" set "PROBE_HOST=127.0.0.1"
if "%PROBE_HOST%"=="[::]" set "PROBE_HOST=127.0.0.1"
set "BASE_URL=http://%PROBE_HOST%:%OBSERVER_PORT%"
if not defined A0_LMM_ROUTER_AGENT_BASE_URL set "A0_LMM_ROUTER_AGENT_BASE_URL=%BASE_URL%/v1"
if exist "%IMPERIUM_CONFIG_DIR%hermes_gpu_profiles.yaml" if not defined A0_LMM_ROUTER_ENABLE_FLEET_CONTROL set "A0_LMM_ROUTER_ENABLE_FLEET_CONTROL=1"

set "PYTHON=.venv\Scripts\python.exe"
if exist "runtime\python\python.exe" set "PYTHON=runtime\python\python.exe"
if not exist "%PYTHON%" (
    echo Imperium runtime is missing. Run SETUP.bat or install a release package.
    pause
    exit /b 1
)

powershell -NoProfile -Command "try{$health=Invoke-RestMethod '%BASE_URL%/health' -TimeoutSec 2;if($health.service -eq 'lmm-router-observer'){exit 0};exit 1}catch{exit 1}" >nul 2>nul
if not errorlevel 1 (
    echo Imperium is already running at %BASE_URL%.
    echo Run STOP.bat before START.bat to load updated code or configuration.
    rem A manual start must not leave autostart off; the running router is kept.
    if exist "scripts\imperium_autostart.ps1" powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "scripts\imperium_autostart.ps1" -Action on -RouterRoot "%CD%" >nul 2>nul
    if not "%IMPERIUM_NO_BROWSER%"=="1" start "" "%BASE_URL%/ui"
    exit /b 0
)

if not exist "%A0_LMM_ROUTER_CONFIG%" (
    echo Opening first-run setup. Docker is not required.
    "%PYTHON%" -m local_model_router setup
    if errorlevel 1 exit /b 1
    exit /b 0
)

if not exist "%IMPERIUM_CONFIG_DIR%hermes_gpu_profiles.yaml" if exist "%IMPERIUM_HOME%\state\installation-manifest.json" (
    "%PYTHON%" -m local_model_router setup --start-runtime >nul 2>nul
)

rem With autostart installed for this folder, START turns it back on and lets
rem its supervisor run the router. Exit 3 means no autostart task for this folder.
if exist "scripts\imperium_autostart.ps1" (
    powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "scripts\imperium_autostart.ps1" -Action on -RouterRoot "%CD%"
    if not errorlevel 3 (
        if errorlevel 1 (
            echo Imperium autostart could not start the router. See the message above.
            exit /b 1
        )
        if not "%IMPERIUM_NO_BROWSER%"=="1" start "" "%BASE_URL%/ui"
        echo Imperium is running in the background at %BASE_URL%/ui. STOP.bat stops it.
        exit /b 0
    )
)

if not "%IMPERIUM_NO_BROWSER%"=="1" (
    start "" /min powershell -NoProfile -WindowStyle Hidden -Command "for($i=0;$i -lt 60;$i++){try{Invoke-WebRequest '%BASE_URL%/health' -UseBasicParsing -TimeoutSec 2|Out-Null;Start-Process '%BASE_URL%/ui';break}catch{Start-Sleep 1}}"
)
echo Imperium is starting at %BASE_URL%/ui (bind %OBSERVER_HOST%:%OBSERVER_PORT%)
echo Keep this window open. Press Ctrl+C to stop the router.
"%PYTHON%" -m local_model_router serve
