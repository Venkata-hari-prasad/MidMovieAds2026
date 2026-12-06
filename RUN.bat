@echo off
setlocal
cd /d "%~dp0"

python source\tools\run_schedule.py
set "APP_EXIT=%ERRORLEVEL%"
echo.
pause
exit /b %APP_EXIT%
