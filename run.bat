@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
title ContextAI

set "SCRIPT_DIR=%~dp0"
cd /d "%SCRIPT_DIR%"

REM 1. Проверяем режим запуска
set "CLI_MODE=0"
set "DOCTOR_MODE=0"
for %%A in (%*) do (
    if /I "%%~A"=="--debug" set "CLI_MODE=1"
    if /I "%%~A"=="--doctor" (
        set "CLI_MODE=1"
        set "DOCTOR_MODE=1"
    )
    if /I "%%~A"=="--selftest" set "CLI_MODE=1"
    if /I "%%~A"=="--hardware" set "CLI_MODE=1"
    if /I "%%~A"=="--no-ui" set "CLI_MODE=1"
    if /I "%%~A"=="--setup-only" set "CLI_MODE=1"
    if /I "%%~A"=="--help" set "CLI_MODE=1"
    if /I "%%~A"=="-h" set "CLI_MODE=1"
)

REM По умолчанию запускаем исходники: сборка в dist\ может устареть и тогда
REM разойдётся с меню Проводника. Готовую сборку — явно: set CONTEXTAI_USE_BUILD=1.
if exist "%SCRIPT_DIR%dist\ContextAI\ContextAI.exe" if "!CLI_MODE!"=="0" if /I "!CONTEXTAI_USE_BUILD!"=="1" (
    start "" "%SCRIPT_DIR%dist\ContextAI\ContextAI.exe" %*
    exit /b 0
)

REM 3. Поиск подходящего Python с установленными зависимостями
set "WORKING_PYTHON="
set "ANY_PYTHON="

REM Приоритет 1: Переменная CONTEXTAI_PYTHON
if defined CONTEXTAI_PYTHON (
    if exist "%CONTEXTAI_PYTHON%" (
        set "ANY_PYTHON=%CONTEXTAI_PYTHON%"
        "%CONTEXTAI_PYTHON%" "%SCRIPT_DIR%env_check.py" --check >nul 2>&1
        if not errorlevel 1 (
            set "WORKING_PYTHON=%CONTEXTAI_PYTHON%"
            goto :python_found
        )
    )
)

REM Приоритет 2: Локальное виртуальное окружение .venv или venv
if exist "%SCRIPT_DIR%.venv\Scripts\python.exe" (
    set "ANY_PYTHON=%SCRIPT_DIR%.venv\Scripts\python.exe"
    "%SCRIPT_DIR%.venv\Scripts\python.exe" "%SCRIPT_DIR%env_check.py" --check >nul 2>&1
    if not errorlevel 1 (
        set "WORKING_PYTHON=%SCRIPT_DIR%.venv\Scripts\python.exe"
        goto :python_found
    )
)

if exist "%SCRIPT_DIR%venv\Scripts\python.exe" (
    set "ANY_PYTHON=%SCRIPT_DIR%venv\Scripts\python.exe"
    "%SCRIPT_DIR%venv\Scripts\python.exe" "%SCRIPT_DIR%env_check.py" --check >nul 2>&1
    if not errorlevel 1 (
        set "WORKING_PYTHON=%SCRIPT_DIR%venv\Scripts\python.exe"
        goto :python_found
    )
)

REM Приоритет 3: py launcher с версиями 3.14, 3.13, 3.12, 3.11
for %%V in (3.14 3.13 3.12 3.11) do (
    for /f "delims=" %%I in ('py -%%V -c "import sys; print(sys.executable)" 2^>nul') do (
        if exist "%%I" (
            if not defined ANY_PYTHON set "ANY_PYTHON=%%I"
            "%%I" "%SCRIPT_DIR%env_check.py" --check >nul 2>&1
            if not errorlevel 1 (
                set "WORKING_PYTHON=%%I"
                goto :python_found
            )
        )
    )
)

REM Приоритет 4: поиск через where.exe python.exe в PATH
for /f "delims=" %%I in ('where.exe python.exe 2^>nul') do (
    if not defined ANY_PYTHON set "ANY_PYTHON=%%I"
    "%%I" "%SCRIPT_DIR%env_check.py" --check >nul 2>&1
    if not errorlevel 1 (
        set "WORKING_PYTHON=%%I"
        goto :python_found
    )
)

:python_found

REM 4. Если рабочий Python не найден — сообщаем понятную ошибку
if not defined WORKING_PYTHON (
    echo.
    echo ======================================================
    echo   [ОШИБКА] Не удалось запустить ContextAI Utility
    echo ======================================================
    echo.
    if defined ANY_PYTHON (
        echo Найден Python: "!ANY_PYTHON!"
        echo Однако в нём отсутствуют необходимые зависимости.
        echo Запуск диагностики...
        echo.
        "!ANY_PYTHON!" "%SCRIPT_DIR%env_check.py"
    ) else (
        echo В системе не найден Python 3.11+.
        echo Установите Python 3.11+ с https://www.python.org/downloads/
        echo и добавьте его в переменную среды PATH.
    )
    echo.
    echo Решение проблемы:
    echo   1. Убедитесь, что зависимости установлены:
    echo      pip install -r requirements.txt
    echo   2. Или укажите путь к нужному Python через переменную:
    echo      set CONTEXTAI_PYTHON=C:\Path\To\Python\python.exe
    echo.
    pause
    exit /b 1
)

REM 5. Определяем pythonw.exe из ТОГО ЖЕ окружения для тихого запуска
for %%I in ("!WORKING_PYTHON!") do set "PY_DIR=%%~dpI"
set "WORKING_PYTHONW=!PY_DIR!pythonw.exe"
if not exist "!WORKING_PYTHONW!" set "WORKING_PYTHONW=!WORKING_PYTHON!"

REM 6. Запуск диагностики (--doctor)
if "!DOCTOR_MODE!"=="1" (
    "!WORKING_PYTHON!" "%SCRIPT_DIR%env_check.py"
    exit /b !ERRORLEVEL!
)

REM 7. Запуск приложения
if "!CLI_MODE!"=="1" (
    "!WORKING_PYTHON!" "%SCRIPT_DIR%app.py" %*
    exit /b !ERRORLEVEL!
) else (
    start "" "!WORKING_PYTHONW!" "%SCRIPT_DIR%app.py" %*
    exit /b 0
)
