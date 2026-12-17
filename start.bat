@echo off
cd /d "%~dp0"

set "PY_EXE="
if exist ".venv\Scripts\python.exe" set "PY_EXE=.venv\Scripts\python.exe"
if not defined PY_EXE if exist "venv\Scripts\python.exe" set "PY_EXE=venv\Scripts\python.exe"

if not defined PY_EXE (
    where python >nul 2>&1
    if errorlevel 1 (
        echo [ERRO] Python nao encontrado no PATH. Instala Python 3.11+ e tenta novamente.
        pause
        exit /b 1
    )
    echo A criar ambiente virtual em venv...
    python -m venv venv
    if errorlevel 1 (
        echo [ERRO] Falha ao criar o ambiente virtual.
        pause
        exit /b 1
    )
    set "PY_EXE=venv\Scripts\python.exe"
    echo A instalar dependencias...
    "%PY_EXE%" -m pip install --upgrade pip
    "%PY_EXE%" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERRO] Falha ao instalar dependencias.
        pause
        exit /b 1
    )
)

echo A iniciar PortfolioManager em http://localhost:5000
"%PY_EXE%" app.py
