@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
title Удаление контекстного меню ContextAI (ПКМ)

set "SCRIPT_DIR=%~dp0"
cd /d "%SCRIPT_DIR%"

set "EXE_PATH="
REM Сначала target\release: он использует настройки из папки data проекта.
if exist "%SCRIPT_DIR%target\release\ContextAI.exe" set "EXE_PATH=%SCRIPT_DIR%target\release\ContextAI.exe"
if not defined EXE_PATH if exist "%SCRIPT_DIR%dist\ContextAI\ContextAI.exe" set "EXE_PATH=%SCRIPT_DIR%dist\ContextAI\ContextAI.exe"

if defined EXE_PATH (
    "!EXE_PATH!" --uninstall-menu
    echo [OK] Контекстное меню ContextAI удалено.
    pause
    exit /b 0
)

echo [ОШИБКА] Исполняемый файл ContextAI.exe не найден.
pause
exit /b 1
