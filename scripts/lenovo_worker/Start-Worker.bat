@echo off
REM #220: canonical checkout-local start entry; no secrets or confirmation.
setlocal
set "CONFIG=%LOCALAPPDATA%\task-runner\lenovo-worker.json"
if not "%~1" == "" set "CONFIG=%~1"
echo [Start-Worker] Starting Lenovo worker queues...
python "%~dp0worker_operator.py" start --config "%CONFIG%"
set "RC=%ERRORLEVEL%"
if "%RC%"=="0" (
  timeout /t 5 /nobreak >nul
) else (
  pause
)
endlocal & exit /b %RC%
