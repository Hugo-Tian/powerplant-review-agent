@echo off
setlocal
call "%~dp0launch_demo.bat" --backend-only
set "result=%errorlevel%"
if "%result%"=="0" echo Backend ready. Use launch_demo.bat to build the frontend and start the app.
if "%~1"=="" pause
exit /b %result%
