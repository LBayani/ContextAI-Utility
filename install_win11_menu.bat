@echo off
chcp 65001 >nul
setlocal
title Главное меню Windows 11: установка ContextAI
set "SCRIPT_DIR=%~dp0"

set "EXE_PATH="
REM Сначала target\release: он использует настройки из папки data проекта.
if exist "%SCRIPT_DIR%target\release\ContextAI.exe" set "EXE_PATH=%SCRIPT_DIR%target\release\ContextAI.exe"
if not defined EXE_PATH if exist "%SCRIPT_DIR%dist\ContextAI\ContextAI.exe" set "EXE_PATH=%SCRIPT_DIR%dist\ContextAI\ContextAI.exe"
if not defined EXE_PATH (
    echo [ОШИБКА] Сначала соберите проект через build.bat.
    pause
    exit /b 1
)

echo Windows попросит разрешение администратора, чтобы доверять сертификату ContextAI.
echo.
set "PSModulePath="
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "%SCRIPT_DIR%win11_menu\win11_menu.ps1" -Action Install -Exe "%EXE_PATH%"
set "CODE=%ERRORLEVEL%"
echo.
pause
exit /b %CODE%
