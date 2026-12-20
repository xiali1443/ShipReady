@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  py -3.12 -m venv .venv
  if errorlevel 1 goto error
)
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.lock
if errorlevel 1 goto error
if not defined SHIPREADY_CHROMIUM_EXECUTABLE (
  ".venv\Scripts\python.exe" -m playwright install chromium
  if errorlevel 1 goto error
)
call npm --prefix frontend ci --no-audit
if errorlevel 1 goto error
call npm --prefix frontend run build
if errorlevel 1 goto error
set "SHIPREADY_ENV_ARG="
if exist ".env" set "SHIPREADY_ENV_ARG=--env-file .env"
echo.
echo ShipReady: http://127.0.0.1:7860
echo Keep this window open. Press Ctrl+C to stop.
".venv\Scripts\python.exe" -m uvicorn shipready.api:app --host 127.0.0.1 --port 7860 %SHIPREADY_ENV_ARG%
exit /b %errorlevel%
:error
echo.
echo Startup stopped. Check the error above and confirm Python 3.12 and Node.js 22.12+ are installed.
pause
exit /b 1
