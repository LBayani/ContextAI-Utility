@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
title Сборка ContextAI (Rust)

set "APP_NAME=ContextAI"
set "SCRIPT_DIR=%~dp0"
cd /d "%SCRIPT_DIR%"

set "DIST_DIR=dist\%APP_NAME%"
set "DIST_EXE=%DIST_DIR%\%APP_NAME%.exe"

if exist "%USERPROFILE%\.cargo\bin\cargo.exe" (
    set "PATH=%USERPROFILE%\.cargo\bin;%PATH%"
)

echo.
echo ======================================================
echo           Сборка %APP_NAME% (Cargo / Rust)
echo ======================================================
echo.

where.exe cargo.exe >nul 2>&1
if errorlevel 1 (
    echo [ОШИБКА] Компилятор Rust ^(cargo.exe^) не найден!
    echo Установите Rust с https://rustup.rs/
    pause
    exit /b 1
)

cargo build --release
if errorlevel 1 (
    echo.
    echo [ОШИБКА] Сборка Rust завершилась с ошибкой!
    pause
    exit /b 1
)

cargo build --release --locked --lib --bins --manifest-path "%SCRIPT_DIR%shell_ext\Cargo.toml" --target-dir "%SCRIPT_DIR%target\shell_ext"
if errorlevel 1 (
    echo [ОШИБКА] Сборка меню Windows 11 завершилась с ошибкой!
    pause
    exit /b 1
)
copy /Y "%SCRIPT_DIR%target\shell_ext\release\contextai_shell.dll" "%SCRIPT_DIR%win11_menu\" >nul
copy /Y "%SCRIPT_DIR%target\shell_ext\release\contextai_menu_host.exe" "%SCRIPT_DIR%win11_menu\" >nul

if not exist "%SCRIPT_DIR%%DIST_DIR%" mkdir "%SCRIPT_DIR%%DIST_DIR%"
copy /Y "%SCRIPT_DIR%target\release\%APP_NAME%.exe" "%SCRIPT_DIR%%DIST_EXE%" >nul
xcopy /E /I /Q /Y "%SCRIPT_DIR%ui" "%SCRIPT_DIR%%DIST_DIR%\ui" >nul
xcopy /E /I /Q /Y "%SCRIPT_DIR%skills" "%SCRIPT_DIR%%DIST_DIR%\skills" >nul
xcopy /E /I /Q /Y "%SCRIPT_DIR%win11_menu" "%SCRIPT_DIR%%DIST_DIR%\win11_menu" >nul

echo.
echo ======================================================
echo            Сборка успешно завершена!
echo ======================================================
echo.
echo Исполняемый файл готов:
echo   %DIST_EXE%
echo.
pause
