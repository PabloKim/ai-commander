@echo off
setlocal EnableExtensions
rem AI-Mem single launcher.
rem   AI-Mem.bat              Runner + dashboard window; closing that window ends everything
rem   AI-Mem.bat server       Runner + dashboard, no browser (Task Scheduler at logon)
rem   AI-Mem.bat gemini-only  Runner in Gemini-only mode + dashboard
rem   AI-Mem.bat test         Run all tests; result saved to logs\ in this folder
rem   AI-Mem.bat dashboard    Dashboard only (free port chosen automatically)
rem   AI-Mem.bat install      Register current-user logon + watchdog auto-recovery
rem   AI-Mem.bat uninstall    Remove that logon start
rem   AI-Mem.bat check        Check Python/Git/AI sign-in/workspace; shows what to fix (no AI call)
rem   AI-Mem.bat backup       Back up settings (.ai-commander\backups); restore: AI-Mem.bat restore NAME
rem Never waits on "pause": errors are shown, then it waits and retries.
cd /d "%~dp0"
if not exist "tools\ai-collab\runner.py" (
  echo [ERROR] AI-Mem Runner was not found.
  timeout /t 60 /nobreak >nul
  exit /b 1
)
where py >nul 2>&1
if not errorlevel 1 (
  set "PY=py -3"
) else (
  where python >nul 2>&1
  if errorlevel 1 (
    echo [ERROR] Python 3 is required.
    timeout /t 60 /nobreak >nul
    exit /b 1
  )
  set "PY=python"
)
set "PYTHONDONTWRITEBYTECODE=1"
set "CMD=%~1"
if "%CMD%"=="" set "CMD=run"
if /I "%CMD%"=="test" goto test
if /I "%CMD%"=="dashboard" goto dashboard
if /I "%CMD%"=="install" goto install
if /I "%CMD%"=="uninstall" goto uninstall
if /I "%CMD%"=="check" goto setup
if /I "%CMD%"=="backup" goto setup
if /I "%CMD%"=="backups" goto setup
if /I "%CMD%"=="restore" goto setup
set "RUNNER_MODE="
set "BROWSER=1"
if /I "%CMD%"=="run" goto checkgit
if /I "%CMD%"=="server" (set "BROWSER=" & goto checkgit)
if /I "%CMD%"=="gemini-only" (set "RUNNER_MODE=--gemini-only" & goto checkgit)
echo [ERROR] Unknown option "%CMD%". Use: run, server, gemini-only, test, dashboard, check, backup
timeout /t 60 /nobreak >nul
exit /b 2

:checkgit
where git >nul 2>&1
if errorlevel 1 (
  echo [ERROR] Git is required.
  timeout /t 60 /nobreak >nul
  exit /b 2
)
rem Dashboard in its own minimized window (read-only, 127.0.0.1 only).
rem Picks a free port by itself; reuses a dashboard that is already running.
set "OPEN="
set "STOPWITH="
rem With a browser, closing the dashboard window also ends the Runner and this window.
if defined BROWSER set "OPEN=--open"
if defined BROWSER set "STOPWITH=--stop-with-dashboard"
rem Optional private-network server mode: set AI_COMMANDER_PORT and
rem AI_COMMANDER_TAILNET_ORIGIN (e.g. https://my-pc.your-tailnet.ts.net) to keep a fixed port.
rem Without them the dashboard keeps its default behavior.
set "DASH_ARGS="
if /I "%CMD%"=="server" if defined AI_COMMANDER_PORT if defined AI_COMMANDER_TAILNET_ORIGIN (
  set "DASH_ARGS=--port %AI_COMMANDER_PORT% --allow-tailnet-origin %AI_COMMANDER_TAILNET_ORIGIN%"
)
if /I "%CMD%"=="server" (
  %PY% tools\ai-collab\supervisor.py serve %DASH_ARGS%
  exit /b
)
start "AI-Mem Dashboard" /min %PY% tools\ai-collab\dashboard.py %DASH_ARGS% %OPEN%

:loop
rem Settings backup before each update (unchanged settings are not copied again; never blocks).
%PY% tools\ai-collab\install.py backup --label update --quiet >nul 2>&1
rem Update before Python imports Runner code, so restarts run the latest version.
git pull --ff-only --quiet
if errorlevel 1 (
  echo [WAIT] %date% %time% Cannot fast-forward AI-Mem; local files preserved. Retry in 5 min.
  timeout /t 300 /nobreak >nul
  goto loop
)
echo AI-Mem Runner started %date% %time%. Stop with Ctrl+C or close this window.
%PY% tools\ai-collab\runner.py watch --interval 120 %RUNNER_MODE% %STOPWITH%
set "RC=%ERRORLEVEL%"
if "%RC%"=="0" exit /b 0
if "%RC%"=="130" exit /b 130
if "%RC%"=="3" (
  echo [UPDATE] %date% %time% New Runner code on main. Restarting now.
  goto loop
)
echo [RESTART] %date% %time% Runner exited with code %RC%. Restart in 5 min.
timeout /t 300 /nobreak >nul
goto loop

:install
%PY% tools\ai-collab\supervisor.py install
if not errorlevel 1 exit /b 0
echo [WARN] Scheduled watchdog registration failed; using existing logon-start fallback only.
rem No admin rights needed: a small launcher in the user's Startup folder
rem (schtasks /SC ONLOGON needs administrator rights and was refused on the Lenovo).
set "STARTUP=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"
> "%STARTUP%\AI-Mem Runner.cmd" (
  echo @echo off
  echo start "AI-Mem Runner" /min "%~f0" server
)
if errorlevel 1 (echo [ERROR] Could not write to the Startup folder.& exit /b 1)
echo [OK] AI-Mem Runner will start at every Windows logon.
echo      File: %STARTUP%\AI-Mem Runner.cmd   Dashboard: AI-Mem.bat dashboard
exit /b 0

:uninstall
%PY% tools\ai-collab\supervisor.py uninstall
if errorlevel 1 exit /b 2
del "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\AI-Mem Runner.cmd" 2>nul
schtasks /Delete /TN "AI-Mem Runner" /F >nul 2>&1
echo [OK] Logon start removed.
exit /b 0

:setup
set "PYTHONIOENCODING=utf-8"
%PY% tools\ai-collab\install.py %*
exit /b %ERRORLEVEL%

:dashboard
%PY% tools\ai-collab\dashboard.py --open
exit /b %ERRORLEVEL%

:test
set "LOGDIR=%~dp0logs"
if not exist "%LOGDIR%" mkdir "%LOGDIR%"
for /f %%t in ('powershell -NoProfile -Command "Get-Date -Format yyyyMMdd_HHmmss"') do set "TS=%%t"
set "LOG=%LOGDIR%\tests_%COMPUTERNAME%_%TS%.txt"
set "PYTHONIOENCODING=utf-8"
for /f %%h in ('git rev-parse --short HEAD') do set "HEAD=%%h"
> "%LOG%" echo AI-Mem ai-collab tests ^| PC %COMPUTERNAME% ^| commit %HEAD% ^| %date% %time%
%PY% --version >> "%LOG%" 2>&1
%PY% -m unittest discover -s tools/ai-collab/tests -p "test_*.py" >> "%LOG%" 2>&1
set "RC=%ERRORLEVEL%"
echo.
powershell -NoProfile -Command "Get-Content -Encoding UTF8 -Tail 4 '%LOG%'"
echo.
if "%RC%"=="0" (echo [PASS] Saved: %LOG%) else (echo [FAIL] Saved: %LOG%)
exit /b %RC%
