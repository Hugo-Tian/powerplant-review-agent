@echo off
setlocal DisableDelayedExpansion
cd /d "%~dp0" || exit /b 1
set "PYTHONPATH="
set "PYTHONUTF8=1"
set "PY=.jiuwen-venv\Scripts\python.exe"
if exist "%PY%" goto prepare
echo Creating .jiuwen-venv ...
for %%V in (3.13 3.12 3.11) do (
  py -%%V --version >nul 2>&1 && (
    py -%%V -m venv .jiuwen-venv
    if errorlevel 1 goto fail
    goto prepare
  )
)
python -c "import sys;sys.exit(not (3,11) <= sys.version_info[:2] <= (3,13))" >nul 2>&1
if errorlevel 1 (
  echo Install Python 3.11, 3.12 or 3.13 with the Python launcher.
  goto fail
)
python -m venv .jiuwen-venv
if errorlevel 1 goto fail
:prepare
"%PY%" scripts\launch_demo.py --prepare %*
if errorlevel 1 goto fail
if /i "%~1"=="--backend-only" goto run
if exist "%~dp0llm.env.bat" call "%~dp0llm.env.bat"
:run
"%PY%" -W ignore scripts\launch_demo.py %*
if errorlevel 1 goto fail
exit /b 0
:fail
echo Launch failed. See README.md for setup and recovery.
if "%~1"=="" pause
exit /b 1
