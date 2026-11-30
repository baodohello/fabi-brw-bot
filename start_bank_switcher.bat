@echo off
setlocal EnableExtensions
chcp 65001 >nul
set PYTHONUTF8=1

rem ============ Settings ============
set "PROJECT_DIR=C:\Users\ADMIN\Documents\fabi-brw-bot"
set "PROFILE_DIR=C:\chrome_cdp_profile"
set "CDP_PORT=9222"

rem ============ 1. Find Chrome ============
set "CHROME_EXE=C:\Program Files\Google\Chrome\Application\chrome.exe"
if not exist "%CHROME_EXE%" set "CHROME_EXE=%LocalAppData%\Google\Chrome\Application\chrome.exe"
if not exist "%CHROME_EXE%" set "CHROME_EXE=C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"
if not exist "%CHROME_EXE%" (
    echo Chrome executable not found. Check your installation path.
    pause
    exit /b 1
)

rem ============ 2. Make sure Chrome is running with remote debugging ============
call :check_cdp
if not errorlevel 1 (
    echo Chrome is already listening on port %CDP_PORT%, not launching another one.
    goto :start_bot
)

if not exist "%PROFILE_DIR%" mkdir "%PROFILE_DIR%"
echo Launching Chrome with remote debugging on port %CDP_PORT%...
start "" "%CHROME_EXE%" --remote-debugging-port=%CDP_PORT% --user-data-dir="%PROFILE_DIR%"

echo Waiting for Chrome to be ready, up to 30 seconds...
for /l %%i in (1,1,30) do (
    call :check_cdp && goto :chrome_ready
    ping -n 2 127.0.0.1 >nul
)
echo WARNING: Chrome did not answer on port %CDP_PORT% after 30 seconds.
echo The scheduler will still start, but runs will fail until Chrome is open with remote debugging.
goto :start_bot

:chrome_ready
echo Chrome is ready.

rem ============ 3. Start the scheduler ============
:start_bot
if not exist "%PROJECT_DIR%\venv\Scripts\python.exe" (
    echo Python not found at %PROJECT_DIR%\venv\Scripts\python.exe
    pause
    exit /b 1
)
cd /d "%PROJECT_DIR%"

echo.
echo Starting the scheduler. Close this window to stop it, Chrome stays open.
echo.
rem Runs with python.exe so the terminal stays open and shows the log live
".\venv\Scripts\python.exe" -m tasks.fabi_bank_switcher --schedule
set "RC=%errorlevel%"

echo.
echo Scheduler stopped with exit code %RC%.
pause
endlocal & exit /b %RC%

rem ---- subroutine: exit code 0 if Chrome answers on the debugging port ----
:check_cdp
curl -s -o nul --max-time 2 "http://127.0.0.1:%CDP_PORT%/json/version"
exit /b %errorlevel%