@echo off
chcp 65001 >nul
title Установка контекстного меню ContextAI (ПКМ)

set "SCRIPT_DIR=%~dp0"
cd /d "%SCRIPT_DIR%"

echo.
echo ======================================================
echo   ContextAI — Установка контекстного меню Проводника
echo ======================================================
echo.

set "PYTHON_EXE="
for /f "delims=" %%I in ('where python.exe 2^>nul') do (
    if not defined PYTHON_EXE set "PYTHON_EXE=%%I"
)

if not defined PYTHON_EXE (
    echo [ОШИБКА] Python не найден в системе!
    echo Убедитесь, что Python установлен и добавлен в PATH.
    echo.
    pause
    exit /b 1
)

"%PYTHON_EXE%" "%SCRIPT_DIR%context_menu.py" --install

if errorlevel 1 goto :on_error

echo.
echo [OK] Пункт «Спросить ContextAI» успешно добавлен:
echo   - для любых файлов
echo   - для любых папок
echo   - для фона проводника и рабочего стола
echo.
goto :finish

:on_error
echo.
echo [ОШИБКА] Произошел сбой при регистрации в реестре.
echo.

:finish
pause
