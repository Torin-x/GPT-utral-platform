$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

if (-not (Test-Path '.venv\Scripts\python.exe')) {
    Write-Host '[1/3] Creating local Python environment...'
    try { py -3 -m venv .venv } catch { python -m venv .venv }
}

Write-Host '[2/3] Checking dependencies...'
& '.venv\Scripts\python.exe' -c 'import flask,requests,curl_cffi' 2>$null
if ($LASTEXITCODE -ne 0) {
    & '.venv\Scripts\python.exe' -m pip install --upgrade pip
    & '.venv\Scripts\python.exe' -m pip install -r requirements.txt
}

Write-Host '[3/3] Starting PayPal Global Rotation...'
& '.venv\Scripts\python.exe' launcher.py
