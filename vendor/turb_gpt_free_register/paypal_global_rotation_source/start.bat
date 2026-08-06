@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  echo [1/3] Creating local Python environment...
  py -3 -m venv .venv 2>nul || python -m venv .venv
  if errorlevel 1 goto :fail
)

echo [2/3] Checking dependencies...
".venv\Scripts\python.exe" -c "import flask,requests,curl_cffi" >nul 2>&1
if errorlevel 1 (
  ".venv\Scripts\python.exe" -m pip install --upgrade pip
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt
  if errorlevel 1 goto :fail
)

echo [3/3] Starting PayPal Global Rotation...
".venv\Scripts\python.exe" launcher.py
goto :eof

:fail
echo Startup failed. Install Python 3.10+ and retry.
pause
exit /b 1
