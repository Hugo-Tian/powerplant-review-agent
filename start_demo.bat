@echo off
setlocal
cd /d "%~dp0"
rem Full paths: with NoDefaultCurrentDirectoryInExePath set, cmd does not run files from the current directory.
if exist "%~dp0llm.env.bat" call "%~dp0llm.env.bat"
rem Optional: start_demo.bat showcase  uses the prepared showcase database (scripts\make_showcase_db.py).
if /i "%~1"=="showcase" (
  if not exist "%~dp0data\demo_showcase.sqlite3" (
    echo Showcase database not found. Build it with: .jiuwen-venv\Scripts\python.exe scripts\make_showcase_db.py --env-file llm.env.bat
    pause
    exit /b 1
  )
  set "DEMO_DB_PATH=%~dp0data\demo_showcase.sqlite3"
  echo Database: showcase
)
if defined LLM_PROVIDER (echo LLM: %LLM_PROVIDER% %LLM_MODEL%) else (echo LLM: disabled, using rule + TF-IDF only)
if not exist "frontend-vue\dist\index.html" (
  echo Vue build not found. Run npm ci and npm run build in frontend-vue first.
  pause
  exit /b 1
)
set "PY="
rem Prefer the openJiuwen environment (setup_openjiuwen.bat); fall back to .demo-venv.
if exist "%~dp0.jiuwen-venv\Scripts\python.exe" (
  set "PY=%~dp0.jiuwen-venv\Scripts\python.exe"
  echo Review agent engine: openJiuwen ReActAgent
) else if exist "%~dp0.demo-venv\Scripts\python.exe" (
  set "PY=%~dp0.demo-venv\Scripts\python.exe"
  echo Review agent engine: built-in ^(run setup_openjiuwen.bat to use openJiuwen^)
)
if defined PY (
  set "PYTHONPATH="
  echo Open http://127.0.0.1:8000 after startup. Press Ctrl+C to stop.
  "%PY%" -W ignore -m uvicorn demo_api:app --host 127.0.0.1 --port 8000
) else (
  if exist ".local-deps" set "PYTHONPATH=%~dp0.local-deps"
  echo Open http://127.0.0.1:8000 after startup. Press Ctrl+C to stop.
  python -m uvicorn demo_api:app --host 127.0.0.1 --port 8000
)
if errorlevel 1 (
  echo Startup failed. See README.md for dependency setup and port configuration.
  pause
)
endlocal
