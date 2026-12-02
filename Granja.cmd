@echo off
setlocal
rem One click: starts the farm's hub (its own process: it keeps the tunnel up, tidies the disk and sends alerts)
rem and opens the control screen. Close this window whenever you like: the hub keeps going on its own.
cd /d "%~dp0"
set "PYTHONPATH=%CD%"
set "PY=%CD%\.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
set PYTHONUTF8=1
echo Starting the farm hub...
"%PY%" -c "from app import farm_hub; print('started' if farm_hub.start_detached() else 'already running')"
echo Opening the screen...
call webui.bat
