@echo off
REM #220: canonical checkout-local stop entry; no secrets or confirmation.
setlocal
set "CONFIG=%LOCALAPPDATA%\task-runner\lenovo-worker.json"
if not "%~1" == "" set "CONFIG=%~1"
echo [Stop-Worker] Stopping Lenovo worker queues...
python "%~dp0worker_operator.py" stop --config "%CONFIG%"
set "RC=%ERRORLEVEL%"
if "%RC%"=="0" (
  timeout /t 5 /nobreak >nul
) else (
  pause
)
endlocal & exit /b %RC%
