@echo off
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"

set "APP_URL=http://localhost:8000"
set "HEALTH_URL=http://localhost:8000/api/health"

echo ===================================================
echo   GPT Super Integrated Platform / Account Manager
echo ===================================================

:: 1. Check Python environment
if exist ".venv\Scripts\python.exe" (
    set "PYTHON_EXE=.venv\Scripts\python.exe"
) else (
    where python >nul 2>nul
    if errorlevel 1 (
        echo [ERROR] Python was not found. Please install Python 3.11+ first.
        pause
        exit /b 1
    )
    set "PYTHON_EXE=python"
)

:: 2. Check Backend Dependencies
"%PYTHON_EXE%" -c "import fastapi, uvicorn, sqlmodel, qrcode" >nul 2>nul
if errorlevel 1 (
    echo [INFO] First run: installing backend dependencies...
    "%PYTHON_EXE%" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] Failed to install backend dependencies.
        pause
        exit /b 1
    )
)

:: 3. Check Frontend Build
if not exist "static\index.html" (
    where npm >nul 2>nul
    if errorlevel 1 (
        echo [ERROR] Frontend is not built and Node.js/npm was not found.
        pause
        exit /b 1
    )
    if not exist "frontend\node_modules" (
        echo [INFO] First run: installing frontend dependencies...
        call npm --prefix frontend install
        if errorlevel 1 (
            echo [ERROR] Failed to install frontend dependencies.
            pause
            exit /b 1
        )
    )
    echo [INFO] First run: building the frontend...
    call npm --prefix frontend run build
    if errorlevel 1 (
        echo [ERROR] Failed to build the frontend.
        pause
        exit /b 1
    )
)

:: 4. Check if already running
curl.exe --silent --fail --max-time 2 "%HEALTH_URL%" 2>nul | findstr /c:"account-manager-v2" >nul
if not errorlevel 1 (
    echo [INFO] Project is already running at %APP_URL%. Opening browser...
    start "" "%APP_URL%"
    exit /b 0
)

if not exist "logs" mkdir "logs"
echo [INFO] Starting backend server at %APP_URL%...
start "" /b powershell -NoProfile -WindowStyle Hidden -Command "$url = '%APP_URL%'; $health = '%HEALTH_URL%'; for ($attempt = 0; $attempt -lt 90; $attempt++) { curl.exe --silent --fail --max-time 1 $health 2>$null | Select-String 'account-manager-v2' >$null; if ($LASTEXITCODE -eq 0) { Start-Process $url; exit }; Start-Sleep -Seconds 1 }"

"%PYTHON_EXE%" -m uvicorn main:app --host 0.0.0.0 --port 8000

if errorlevel 1 (
    echo.
    echo [ERROR] The project failed to start. Review the log above.
    pause
)
