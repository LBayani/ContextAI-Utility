@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
title Установка контекстного меню ContextAI (ПКМ)

set "SCRIPT_DIR=%~dp0"
cd /d "%SCRIPT_DIR%"

echo.
echo ======================================================
echo   ContextAI — Установка контекстного меню Проводника
echo ======================================================
echo.

REM 1. Поиск подходящего Python
set "WORKING_PYTHON="
set "ANY_PYTHON="

if defined CONTEXTAI_PYTHON (
    set "ANY_PYTHON=%CONTEXTAI_PYTHON%"
    call :try_candidate "%CONTEXTAI_PYTHON%"
    if defined WORKING_PYTHON goto :python_found
)

if not defined WORKING_PYTHON (
    if exist "%SCRIPT_DIR%.venv\Scripts\python.exe" (
        if not defined ANY_PYTHON set "ANY_PYTHON=%SCRIPT_DIR%.venv\Scripts\python.exe"
        call :try_candidate "%SCRIPT_DIR%.venv\Scripts\python.exe"
        if defined WORKING_PYTHON goto :python_found
    )
)

if not defined WORKING_PYTHON (
    if exist "%SCRIPT_DIR%venv\Scripts\python.exe" (
        if not defined ANY_PYTHON set "ANY_PYTHON=%SCRIPT_DIR%venv\Scripts\python.exe"
        call :try_candidate "%SCRIPT_DIR%venv\Scripts\python.exe"
        if defined WORKING_PYTHON goto :python_found
    )
)

if not defined WORKING_PYTHON (
    for %%V in (3.14 3.13 3.12 3.11) do (
        for /f "delims=" %%I in ('py -%%V -c "import sys; print(sys.executable)" 2^>nul') do (
            if exist "%%I" (
                if not defined ANY_PYTHON set "ANY_PYTHON=%%I"
                call :try_candidate "%%I"
                if defined WORKING_PYTHON goto :python_found
            )
        )
    )
)

if not defined WORKING_PYTHON (
    for /f "delims=" %%I in ('where.exe python.exe 2^>nul') do (
        if not defined ANY_PYTHON set "ANY_PYTHON=%%I"
        call :try_candidate "%%I"
        if defined WORKING_PYTHON goto :python_found
    )
)

:python_found
if not defined WORKING_PYTHON (
    echo [ОШИБКА] Не найден совместимый Python с установленными зависимостями!
    if defined ANY_PYTHON (
        echo Проверка найденного Python:
        "!ANY_PYTHON!" "%SCRIPT_DIR%env_check.py"
    ) else (
        echo Python не найден. Установите Python 3.11+ и повторите запуск.
    )
    echo Выполните в нужном окружении: pip install -r requirements.txt
    echo.
    pause
    exit /b 1
)

echo Использование Python: "!WORKING_PYTHON!"
echo.

"!WORKING_PYTHON!" "%SCRIPT_DIR%context_menu.py" --install

if errorlevel 1 goto :on_error

echo.
echo [OK] Подменю «ContextAI» добавлено (Аннотация к файлам, Кратко опиши, Открыть в ContextAI…):
echo   - для любых файлов (*)
echo   - для любых папок (Directory)
echo   - для фона окна Проводника (Directory\Background)
echo.
goto :finish

:on_error
echo.
echo [ОШИБКА] Произошел сбой при регистрации в реестре.
echo.

:finish
pause
exit /b 0

:try_candidate
if not exist "%~1" exit /b 0
"%~1" "%SCRIPT_DIR%env_check.py" --check >nul 2>&1
if errorlevel 1 exit /b 0
set "WORKING_PYTHON=%~1"
exit /b 0
