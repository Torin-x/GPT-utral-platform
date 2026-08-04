@echo off
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"

set "APP_URL=http://localhost:8000"
set "HEALTH_URL=http://localhost:8000/api/health"
set "FRONTEND_STAMP=static\.source-commit"
set "RUNTIME_STAMP=logs\.main-source-commit"

where git >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Git was not found. The remote main branch cannot be verified.
    pause
    exit /b 1
)

for /f "delims=" %%I in ('git branch --show-current') do set "CURRENT_BRANCH=%%I"
if not "%CURRENT_BRANCH%"=="main" (
    echo [ERROR] Current branch is "%CURRENT_BRANCH%", not "main".
    pause
    exit /b 1
)

for /f "delims=" %%I in ('git rev-parse --abbrev-ref --symbolic-full-name "@{u}" 2^>nul') do set "UPSTREAM=%%I"
if not defined UPSTREAM (
    echo [ERROR] The main branch has no configured remote upstream.
    pause
    exit /b 1
)

for /f "tokens=1,* delims=/" %%A in ("%UPSTREAM%") do (
    set "REMOTE_NAME=%%A"
    set "REMOTE_BRANCH=%%B"
)
if not "%REMOTE_BRANCH%"=="main" (
    echo [ERROR] The configured upstream is "%UPSTREAM%", not a remote main branch.
    pause
    exit /b 1
)

set "WORKTREE_DIRTY="
git diff --quiet --ignore-submodules --
if errorlevel 1 set "WORKTREE_DIRTY=1"
git diff --cached --quiet --ignore-submodules --
if errorlevel 1 set "WORKTREE_DIRTY=1"

if defined WORKTREE_DIRTY (
    echo [WARN] Tracked files have local changes. Starting the current main working tree.
    echo [WARN] Automatic fetch and merge from %UPSTREAM% are skipped to preserve those changes.
) else (
    echo Verifying %UPSTREAM%...
    git fetch "%REMOTE_NAME%" "%REMOTE_BRANCH%"
    if errorlevel 1 (
        echo [ERROR] Failed to fetch %UPSTREAM%.
        pause
        exit /b 1
    )
    git merge --ff-only "%UPSTREAM%"
    if errorlevel 1 (
        echo [ERROR] Local main cannot be fast-forwarded to %UPSTREAM%.
        pause
        exit /b 1
    )
)

for /f "delims=" %%I in ('git rev-parse HEAD') do set "SOURCE_COMMIT=%%I"
set "SOURCE_VERSION=%SOURCE_COMMIT%"
if defined WORKTREE_DIRTY (
    for /f "delims=" %%I in ('git diff HEAD --binary --ignore-submodules ^| git hash-object --stdin') do set "WORKTREE_HASH=%%I"
    set "SOURCE_VERSION=!SOURCE_COMMIT!-dirty-!WORKTREE_HASH!"
) else (
    for /f "delims=" %%I in ('git rev-parse "%UPSTREAM%"') do set "REMOTE_COMMIT=%%I"
    if not "!SOURCE_COMMIT!"=="!REMOTE_COMMIT!" (
        echo [ERROR] Local main !SOURCE_COMMIT! does not exactly match %UPSTREAM% !REMOTE_COMMIT!.
        pause
        exit /b 1
    )
)

if exist ".venv\Scripts\python.exe" (
    set "PYTHON_EXE=.venv\Scripts\python.exe"
) else (
    where python >nul 2>nul
    if errorlevel 1 (
        echo [ERROR] Python was not found. Install Python 3.11 or newer first.
        pause
        exit /b 1
    )
    set "PYTHON_EXE=python"
)

"%PYTHON_EXE%" -c "import fastapi, uvicorn, sqlmodel" >nul 2>nul
if errorlevel 1 (
    echo First run: installing backend dependencies...
    "%PYTHON_EXE%" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] Failed to install backend dependencies.
        pause
        exit /b 1
    )
)

set "BUILT_COMMIT="
if exist "%FRONTEND_STAMP%" set /p BUILT_COMMIT=<"%FRONTEND_STAMP%"
if not "%BUILT_COMMIT%"=="%SOURCE_VERSION%" (
    where npm >nul 2>nul
    if errorlevel 1 (
        echo [ERROR] The frontend is not built and Node.js/npm was not found.
        pause
        exit /b 1
    )
    if not exist "frontend\node_modules" (
        echo First run: installing frontend dependencies...
        call npm --prefix frontend install
        if errorlevel 1 (
            echo [ERROR] Failed to install frontend dependencies.
            pause
            exit /b 1
        )
    )
    echo First run: building the frontend...
    call npm --prefix frontend run build
    if errorlevel 1 (
        echo [ERROR] Failed to build the frontend.
        pause
        exit /b 1
    )
    >"%FRONTEND_STAMP%" echo %SOURCE_VERSION%
)

curl.exe --silent --fail --max-time 2 "%HEALTH_URL%" 2>nul | findstr /c:"account-manager-v2" >nul
if not errorlevel 1 (
    set "RUNNING_COMMIT="
    if exist "%RUNTIME_STAMP%" set /p RUNNING_COMMIT=<"%RUNTIME_STAMP%"
    if "!RUNNING_COMMIT!"=="%SOURCE_VERSION%" (
        echo %SOURCE_VERSION% is already running. Opening %APP_URL%
        start "" "%APP_URL%"
        exit /b 0
    )
    echo Stopping an older project instance before starting %SOURCE_VERSION%...
    powershell -NoProfile -Command "$connection = Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1; if ($connection) { Stop-Process -Id $connection.OwningProcess -Force }"
    if errorlevel 1 (
        echo [ERROR] Failed to stop the older project instance.
        pause
        exit /b 1
    )
)

if not exist "logs" mkdir "logs"
>"%RUNTIME_STAMP%" echo %SOURCE_VERSION%
echo Starting %SOURCE_VERSION% at %APP_URL%
start "" /b powershell -NoProfile -WindowStyle Hidden -Command "$url = '%APP_URL%'; $health = '%HEALTH_URL%'; for ($attempt = 0; $attempt -lt 90; $attempt++) { curl.exe --silent --fail --max-time 1 $health 2>$null | Select-String 'account-manager-v2' >$null; if ($LASTEXITCODE -eq 0) { Start-Process $url; exit }; Start-Sleep -Seconds 1 }"
"%PYTHON_EXE%" -m uvicorn main:app --host 0.0.0.0 --port 8000

if errorlevel 1 (
    echo.
    echo [ERROR] The project failed to start. Review the log above.
    pause
)
