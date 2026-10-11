@echo off
chcp 65001 >nul
title Удаление контекстного меню ContextAI (ПКМ)

set "SCRIPT_DIR=%~dp0"
cd /d "%SCRIPT_DIR%"

echo.
echo ======================================================
echo   ContextAI — Удаление контекстного меню Проводника
echo ======================================================
echo.

set "PYTHON_EXE="
for /f "delims=" %%I in ('where python.exe 2^>nul') do (
    if not defined PYTHON_EXE set "PYTHON_EXE=%%I"
)

if not defined PYTHON_EXE (
    echo [ОШИБКА] Python не найден в системе!
    echo.
    pause
    exit /b 1
)

"%PYTHON_EXE%" "%SCRIPT_DIR%context_menu.py" --uninstall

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
