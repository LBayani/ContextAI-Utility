@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
title Установка контекстного меню ContextAI (ПКМ)

set "SCRIPT_DIR=%~dp0"
cd /d "%SCRIPT_DIR%"

set "EXE_PATH="
REM Сначала target\release: он использует настройки из папки data проекта.
if exist "%SCRIPT_DIR%target\release\ContextAI.exe" set "EXE_PATH=%SCRIPT_DIR%target\release\ContextAI.exe"
if not defined EXE_PATH if exist "%SCRIPT_DIR%dist\ContextAI\ContextAI.exe" set "EXE_PATH=%SCRIPT_DIR%dist\ContextAI\ContextAI.exe"

if defined EXE_PATH (
    "!EXE_PATH!" --install-menu
    if not errorlevel 1 (
        echo [OK] Подменю «ContextAI» зарегистрировано для "!EXE_PATH!".
        pause
        exit /b 0
    )
)

echo [ОШИБКА] Сначала соберите проект через build.bat.
pause
exit /b 1
