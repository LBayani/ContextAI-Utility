@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
title Удаление контекстного меню ContextAI (ПКМ)

set "SCRIPT_DIR=%~dp0"
cd /d "%SCRIPT_DIR%"

echo.
echo ======================================================
echo   ContextAI — Удаление контекстного меню Проводника
echo ======================================================
echo.

set "WORKING_PYTHON="

if defined CONTEXTAI_PYTHON (
    if exist "%CONTEXTAI_PYTHON%" set "WORKING_PYTHON=%CONTEXTAI_PYTHON%"
)

if not defined WORKING_PYTHON (
    if exist "%SCRIPT_DIR%.venv\Scripts\python.exe" set "WORKING_PYTHON=%SCRIPT_DIR%.venv\Scripts\python.exe"
)

if not defined WORKING_PYTHON (
    if exist "%SCRIPT_DIR%venv\Scripts\python.exe" set "WORKING_PYTHON=%SCRIPT_DIR%venv\Scripts\python.exe"
)

if not defined WORKING_PYTHON (
    for %%V in (3.14 3.13 3.12 3.11) do (
        for /f "delims=" %%I in ('py -%%V -c "import sys; print(sys.executable)" 2^>nul') do (
            if exist "%%I" (
                if not defined WORKING_PYTHON set "WORKING_PYTHON=%%I"
            )
        )
    )
)

if not defined WORKING_PYTHON (
    for /f "delims=" %%I in ('where.exe python.exe 2^>nul') do (
        if not defined WORKING_PYTHON set "WORKING_PYTHON=%%I"
    )
)

if not defined WORKING_PYTHON (
    echo [ОШИБКА] Python не найден в системе!
    echo.
    pause
    exit /b 1
)

"!WORKING_PYTHON!" "%SCRIPT_DIR%context_menu.py" --uninstall

if errorlevel 1 goto :on_error

echo.
echo [OK] Пункт «Спросить ContextAI» успешно удалён из контекстного меню.
echo.
goto :finish

:on_error
echo.
echo [ОШИБКА] Произошел сбой при удалении из реестра.
echo.

:finish
pause
