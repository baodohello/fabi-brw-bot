@echo off

setlocal EnableExtensions

chcp 65001 >nul

set PYTHONUTF8=1



rem ============ Settings ============

set "PROJECT_DIR=C:\Users\ADMIN\Documents\fabi-brw-bot"

rem The converter script lives in the utils folder; point SCRIPT somewhere else if you move it

set "SCRIPT=%PROJECT_DIR%\utils\json_invoice_to_excel.py"

rem Optional switches, for example:  --recalc-vat   or   --include-invoiced

set "EXTRA_ARGS="



rem ============ 1. Check the project ============

if not exist "%PROJECT_DIR%\venv\Scripts\python.exe" (

    echo Python not found at %PROJECT_DIR%\venv\Scripts\python.exe

    pause

    exit /b 1

)

if not exist "%SCRIPT%" (

    echo Script not found at %SCRIPT%

    pause

    exit /b 1

)



rem ============ 2. Convert the files dropped on this .bat / given as arguments ============

:args

if "%~1"=="" goto :ask

call :convert "%~1"

shift

goto :args



rem ============ 3. Then keep asking for the next file. Just press Enter to quit ============

:ask

echo.

set "IN="

set /p "IN=Drag the next POS JSON file here (or type its path). Press Enter alone to quit: "

if not defined IN goto :done

set "IN=%IN:"=%"

call :convert "%IN%"

goto :ask



:done

endlocal

exit /b 0



rem ---- subroutine: convert one JSON file ----

:convert

set "FILE=%~f1"

if not exist "%FILE%" goto :missing

pushd "%PROJECT_DIR%"

echo.

echo Converting %FILE%

echo.

rem Runs with python.exe so the terminal stays open and shows the summary

".\venv\Scripts\python.exe" "%SCRIPT%" "%FILE%" %EXTRA_ARGS%

set "RC=%errorlevel%"

popd

echo.

echo Finished with exit code %RC%. The Excel file is next to the JSON file as ..._invoices.xlsx

exit /b %RC%



:missing

echo File not found: %FILE%

exit /b 1