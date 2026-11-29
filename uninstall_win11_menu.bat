@echo off
chcp 65001 >nul
setlocal
title Главное меню Windows 11: удаление ContextAI
set "SCRIPT_DIR=%~dp0"
set "PSModulePath="
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "%SCRIPT_DIR%win11_menu\win11_menu.ps1" -Action Uninstall
set "CODE=%ERRORLEVEL%"
echo.
pause
exit /b %CODE%
