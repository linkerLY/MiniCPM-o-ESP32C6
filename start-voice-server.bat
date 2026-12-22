@echo off
setlocal
chcp 65001 >nul
title Voice Gateway (v2.1.0)

set "MINI_ROOT=%~dp0"
if "%MINI_ROOT:~-1%"=="\" set "MINI_ROOT=%MINI_ROOT:~0,-1%"
set "VENV_PY=%MINI_ROOT%\.venv\Scripts\python.exe"
set "SERVER_DIR=%MINI_ROOT%\server"
set "CACHE_ROOT=%MINI_ROOT%\models\.cache"

if not exist "%VENV_PY%" (
    echo [ERROR] Virtual environment not found: %VENV_PY%
    echo Run scripts\setup-pc-env.ps1 first.
    pause
    exit /b 1
)

set "PYTHONUTF8=1"
set "PYTHONUNBUFFERED=1"
set "HF_HOME=%CACHE_ROOT%\hf"
set "MODELSCOPE_CACHE=%CACHE_ROOT%\modelscope"

REM Clear proxy variables so Open-Meteo and Bing CN connect directly
set "HTTP_PROXY="
set "HTTPS_PROXY="
set "ALL_PROXY="
set "http_proxy="
set "https_proxy="
set "all_proxy="

set "PORT=8765"
set "MODE_LABEL=Voice Gateway [PIPELINE MODE: SenseVoice + DeepSeek + VoxCPM]"
if /I "%~1"=="mock" (
    set "MINICPM_ENGINE=mock"
    set "MODE_LABEL=MiniCPM-o Gateway [MOCK MODE - 0 VRAM]"
    if not "%~2"=="" set "PORT=%~2"
) else if /I "%~1"=="pipeline" (
    set "MINICPM_ENGINE=pipeline"
    set "MODE_LABEL=Voice Gateway [PIPELINE MODE: SenseVoice + DeepSeek + VoxCPM]"
    if not "%~2"=="" set "PORT=%~2"
) else if /I "%~1"=="minicpm_o" (
    set "MINICPM_ENGINE=minicpm_o"
    set "MODE_LABEL=MiniCPM-o 4.5 Voice Gateway"
    if not "%~2"=="" set "PORT=%~2"
) else (
    set "MINICPM_ENGINE="
    if not "%~1"=="" set "PORT=%~1"
)

echo ============================================================
echo   %MODE_LABEL% on port %PORT%
echo   Live chat logs will appear below [UTF-8].
echo   Close this window or press Ctrl+C to stop and free VRAM.
echo ============================================================

netstat -ano | findstr /R /C:":%PORT% .*LISTENING" >nul 2>&1
if not errorlevel 1 (
    echo [ERROR] Port %PORT% is already in use ^(another voice gateway may be running^).
    echo Please close the existing gateway window or stop that process first.
    pause
    exit /b 1
)

pushd "%SERVER_DIR%"
"%VENV_PY%" -m uvicorn app.main:app --host 0.0.0.0 --port %PORT% --no-access-log --log-level info
set "EXIT_CODE=%ERRORLEVEL%"
popd

if not "%EXIT_CODE%"=="0" (
    echo.
    echo [EXIT] Server stopped with code %EXIT_CODE%.
    pause
)
exit /b %EXIT_CODE%
