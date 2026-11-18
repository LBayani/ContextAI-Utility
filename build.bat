@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
title Сборка ContextAI

set "APP_NAME=ContextAI"
set "MAIN=app.py"
set "SCRIPT_DIR=%~dp0"
cd /d "%SCRIPT_DIR%"

set "DIST_DIR=dist\%APP_NAME%"
set "DIST_EXE=%DIST_DIR%\%APP_NAME%.exe"

echo.
echo ======================================================
echo           Сборка %APP_NAME% (PyInstaller)
echo ======================================================
echo.

REM 1. Поиск подходящего Python с установленным PyInstaller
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
                "%%I" "%SCRIPT_DIR%env_check.py" --check >nul 2>&1
                if not errorlevel 1 (
                    if not defined WORKING_PYTHON set "WORKING_PYTHON=%%I"
                )
            )
        )
    )
)

if not defined WORKING_PYTHON (
    for /f "delims=" %%I in ('where.exe python.exe 2^>nul') do (
        "%%I" "%SCRIPT_DIR%env_check.py" --check >nul 2>&1
        if not errorlevel 1 (
            if not defined WORKING_PYTHON set "WORKING_PYTHON=%%I"
        )
    )
)

if not defined WORKING_PYTHON (
    echo [ОШИБКА] Не найден совместимый Python с установленными зависимостями!
    echo Выполните: pip install -r requirements.txt pyinstaller
    echo.
    pause
    exit /b 1
)

echo Интерпретатор для сборки: "!WORKING_PYTHON!"
echo.

REM 2. Запуск PyInstaller
"!WORKING_PYTHON!" -m PyInstaller ^
  --clean ^
  --noconfirm ^
  --name %APP_NAME% ^
  --onedir ^
  --noconsole ^
  --icon=ui\icon.ico ^
  --add-data "ui;ui" ^
  --add-data "skills;skills" ^
  --hidden-import=webview ^
  --hidden-import=webview.platforms.winforms ^
  --hidden-import=pystray ^
  --hidden-import=PIL ^
  --hidden-import=win32api ^
  --hidden-import=win32con ^
  --hidden-import=win32clipboard ^
  --hidden-import=wmi ^
  --hidden-import=httpx ^
  --hidden-import=ollama ^
  --hidden-import=pydantic ^
  --hidden-import=send2trash ^
  --hidden-import=mcp ^
  --hidden-import=pymupdf ^
  --hidden-import=fitz ^
  --collect-all=webview ^
  %MAIN%

if errorlevel 1 (
    echo.
    echo [ОШИБКА] Сборка завершилась с ошибкой!
    pause
    exit /b 1
)

REM 3. Удаляем временную папку build, чтобы избежать случайного запуска
REM промежуточного нерабочего exe из папки build
if exist "%SCRIPT_DIR%build" (
    rd /s /q "%SCRIPT_DIR%build" 2>nul
)

echo.
echo ======================================================
echo            Сборка успешно завершена!
echo ======================================================
echo.
echo Исполняемый файл приложения готов:
echo   %DIST_EXE%
echo.
echo Обратите внимание:
echo - Папка "dist\%APP_NAME%" содержит готовое приложение и все библиотеки (_internal).
echo - Временная папка "build" была автоматически удалена во избежание ошибок.
echo.
echo Запуск приложения:
echo   - Двойной клик по: %DIST_EXE%
echo   - Или через скрипт: set CONTEXTAI_USE_BUILD=1 ^&^& run.bat
echo   - Меню Проводника для сборки: запустите ContextAI.exe и включите «Подменю ContextAI» в настройках
echo ======================================================
echo.
pause
