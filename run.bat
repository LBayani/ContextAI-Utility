@echo off
chcp 65001 >nul
title ContextAI

set "SCRIPT_DIR=%~dp0"
cd /d "%SCRIPT_DIR%"

REM 1. Проверяем наличие скомпилированного exe
if exist "%SCRIPT_DIR%dist\ContextAI\ContextAI.exe" (
    start "" "%SCRIPT_DIR%dist\ContextAI\ContextAI.exe" %*
    exit /b 0
)

REM 2. Проверяем нужен ли консольный режим
set "CLI_MODE=0"
for %%A in (%*) do (
    if "%%A"=="--debug" set "CLI_MODE=1"
    if "%%A"=="--selftest" set "CLI_MODE=1"
    if "%%A"=="--hardware" set "CLI_MODE=1"
    if "%%A"=="--no-ui" set "CLI_MODE=1"
    if "%%A"=="--setup-only" set "CLI_MODE=1"
    if "%%A"=="--help" set "CLI_MODE=1"
    if "%%A"=="-h" set "CLI_MODE=1"
)

REM 3. Выбираем pythonw.exe для тихого запуска или python.exe для консоли
set "PYTHON_EXE="
if "%CLI_MODE%"=="0" (
    for /f "delims=" %%I in ('where pythonw.exe 2^>nul') do (
        if not defined PYTHON_EXE set "PYTHON_EXE=%%I"
    )
)

if not defined PYTHON_EXE (
    for /f "delims=" %%I in ('where python.exe 2^>nul') do (
        if not defined PYTHON_EXE set "PYTHON_EXE=%%I"
    )
)

if not defined PYTHON_EXE (
    echo [ОШИБКА] Python не найден в системе!
    echo Установите Python 3.11+ и добавьте его в переменную PATH.
    pause
    exit /b 1
)

REM 4. Запуск приложения
if "%CLI_MODE%"=="1" (
    "%PYTHON_EXE%" "%SCRIPT_DIR%app.py" %*
) else (
    start "" "%PYTHON_EXE%" "%SCRIPT_DIR%app.py" %*
)

exit /b 0
