@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
title Сборка Production Release и Инсталлятора ContextAI (Rust)

set "APP_NAME=ContextAI"
set "SCRIPT_DIR=%~dp0"
cd /d "%SCRIPT_DIR%"

set "DIST_DIR=dist\%APP_NAME%"
set "DIST_EXE=%DIST_DIR%\%APP_NAME%.exe"
set "INSTALLER_OUTPUT=dist_installer"
set "ISS_SCRIPT=installer.iss"

if exist "%USERPROFILE%\.cargo\bin\cargo.exe" (
    set "PATH=%USERPROFILE%\.cargo\bin;%PATH%"
)

echo.
echo =====================================================================
echo      ContextAI (Rust): Production Release ^& Installer Build
echo =====================================================================
echo.

where.exe cargo.exe >nul 2>&1
if errorlevel 1 (
    echo [ОШИБКА] Компилятор Rust ^(cargo.exe^) не найден!
    pause
    exit /b 1
)

echo [1/4] Очистка устаревших файлов релиза...
if exist "%SCRIPT_DIR%%DIST_DIR%" rd /s /q "%SCRIPT_DIR%%DIST_DIR%" 2>nul
if exist "%SCRIPT_DIR%%INSTALLER_OUTPUT%" rd /s /q "%SCRIPT_DIR%%INSTALLER_OUTPUT%" 2>nul

echo [2/4] Компиляция нативного бинарника Rust ^(cargo build --release^)...
cargo build --release
if errorlevel 1 (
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

echo [3/4] Формирование релизного каталога %DIST_DIR%...
mkdir "%SCRIPT_DIR%%DIST_DIR%" 2>nul
copy /Y "%SCRIPT_DIR%target\release\%APP_NAME%.exe" "%SCRIPT_DIR%%DIST_EXE%" >nul
xcopy /E /I /Q /Y "%SCRIPT_DIR%ui" "%SCRIPT_DIR%%DIST_DIR%\ui" >nul
xcopy /E /I /Q /Y "%SCRIPT_DIR%skills" "%SCRIPT_DIR%%DIST_DIR%\skills" >nul
xcopy /E /I /Q /Y "%SCRIPT_DIR%win11_menu" "%SCRIPT_DIR%%DIST_DIR%\win11_menu" >nul

echo [4/4] Проверка Inno Setup Compiler ^(ISCC^)...
set "ISCC_EXE="
for /f "delims=" %%I in ('where.exe iscc.exe 2^>nul') do if exist "%%I" set "ISCC_EXE=%%I"
if not defined ISCC_EXE if exist "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" set "ISCC_EXE=C:\Program Files (x86)\Inno Setup 6\ISCC.exe"
if not defined ISCC_EXE if exist "C:\Program Files\Inno Setup 6\ISCC.exe" set "ISCC_EXE=C:\Program Files\Inno Setup 6\ISCC.exe"
if not defined ISCC_EXE if exist "%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe" set "ISCC_EXE=%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"

if defined ISCC_EXE (
    "!ISCC_EXE!" /Q "%SCRIPT_DIR%%ISS_SCRIPT%"
    echo.
    echo [УСПЕХ] Релиз и инсталлятор собраны в %DIST_DIR% и %INSTALLER_OUTPUT%!
) else (
    echo.
    echo [УСПЕХ] Нативный релиз собран в %DIST_DIR% ^(Inno Setup не установлен^).
)
pause
