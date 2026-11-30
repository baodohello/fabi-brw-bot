@echo off
setlocal

set "CHROME_EXE=C:\Program Files\Google\Chrome\Application\chrome.exe"
if not exist "%CHROME_EXE%" set "CHROME_EXE=%LocalAppData%\Google\Chrome\Application\chrome.exe"

set "PROFILE_DIR=C:\chrome_cdp_profile"

if not exist "%CHROME_EXE%" (
    echo Chrome executable not found. Check your installation path.
    pause
    exit /b 1
)

if not exist "%PROFILE_DIR%" mkdir "%PROFILE_DIR%"

echo Launching Chrome with remote debugging on port 9222...
start "" "%CHROME_EXE%" --remote-debugging-port=9222 --user-data-dir="%PROFILE_DIR%"

endlocal