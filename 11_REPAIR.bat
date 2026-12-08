@echo off
setlocal
cd /d "%~dp0"

python source\tools\repair_media.py
set "APP_EXIT=%ERRORLEVEL%"
echo.
if not "%APP_EXIT%"=="0" (
    echo Repair preflight did not pass. Do not continue to scheduling until fatal errors are resolved.
)
pause
exit /b %APP_EXIT%
