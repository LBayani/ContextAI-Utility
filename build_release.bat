@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
title Сборка Production Release и Инсталлятора ContextAI

set "APP_NAME=ContextAI"
set "MAIN=app.py"
set "SCRIPT_DIR=%~dp0"
cd /d "%SCRIPT_DIR%"

set "DIST_DIR=dist\%APP_NAME%"
set "DIST_EXE=%DIST_DIR%\%APP_NAME%.exe"
set "INSTALLER_OUTPUT=dist_installer"
set "ISS_SCRIPT=installer.iss"

echo.
echo =====================================================================
echo           ContextAI: Production Release & Installer Build
echo =====================================================================
echo.

REM 1. Поиск подходящего Python с установленными зависимостями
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

echo [1/5] Проверка окружения сборки...
echo       Интерпретатор: "!WORKING_PYTHON!"

REM Проверяем наличие PyInstaller
"!WORKING_PYTHON!" -c "import PyInstaller" >nul 2>&1
if errorlevel 1 (
    echo [ОШИБКА] PyInstaller не установлен в выбранном окружении!
    echo Установите его командой: "!WORKING_PYTHON!" -m pip install pyinstaller
    echo.
    pause
    exit /b 1
)

REM Проверяем наличие файла манифеста
if not exist "%SCRIPT_DIR%app.manifest" (
    echo [ОШИБКА] Файл app.manifest не найден в "%SCRIPT_DIR%"!
    pause
    exit /b 1
)

REM 2. Глубокая очистка старых артефактов
echo [2/5] Очистка промежуточных и устаревших файлов...
if exist "%SCRIPT_DIR%build" rd /s /q "%SCRIPT_DIR%build" 2>nul
if exist "%SCRIPT_DIR%%DIST_DIR%" rd /s /q "%SCRIPT_DIR%%DIST_DIR%" 2>nul
if exist "%SCRIPT_DIR%%INSTALLER_OUTPUT%" rd /s /q "%SCRIPT_DIR%%INSTALLER_OUTPUT%" 2>nul

REM 3. Компиляция через PyInstaller с внедрением app.manifest
echo [3/5] Компиляция приложения через PyInstaller...
set "PYINSTALLER_ARGS=--clean --noconfirm --name %APP_NAME% --onedir --noconsole --icon=ui\icon.ico --manifest=app.manifest --add-data ui;ui --add-data skills;skills --hidden-import=webview --hidden-import=webview.platforms.winforms --hidden-import=pystray --hidden-import=PIL --hidden-import=win32api --hidden-import=win32con --hidden-import=win32clipboard --hidden-import=httpx --hidden-import=ollama --hidden-import=pydantic --hidden-import=send2trash --hidden-import=mcp --collect-all=webview %MAIN%"

"!WORKING_PYTHON!" -m PyInstaller !PYINSTALLER_ARGS!

if errorlevel 1 (
    echo.
    echo [ОШИБКА] Сборка PyInstaller завершилась с ошибкой!
    pause
    exit /b 1
)

if not exist "%DIST_EXE%" (
    echo.
    echo [ОШИБКА] Исполняемый файл %DIST_EXE% не был создан!
    pause
    exit /b 1
)

REM 4. Санитарная очистка релиза от мусора разработки (.pdb, кэш, .pyc, build)
echo [4/5] Санитарная очистка релизного каталога...
if exist "%SCRIPT_DIR%build" rd /s /q "%SCRIPT_DIR%build" 2>nul
del /s /q "%SCRIPT_DIR%%DIST_DIR%\*.pdb" 2>nul
del /s /q "%SCRIPT_DIR%%DIST_DIR%\*.pyc" 2>nul

REM Удаляем локальные данные разработчика, если они случайно попали в dist
if exist "%SCRIPT_DIR%%DIST_DIR%\data" rd /s /q "%SCRIPT_DIR%%DIST_DIR%\data" 2>nul

if not exist "%SCRIPT_DIR%%DIST_DIR%\ui" xcopy /E /I /Q /Y "%SCRIPT_DIR%ui" "%SCRIPT_DIR%%DIST_DIR%\ui" >nul
if not exist "%SCRIPT_DIR%%DIST_DIR%\skills" xcopy /E /I /Q /Y "%SCRIPT_DIR%skills" "%SCRIPT_DIR%%DIST_DIR%\skills" >nul

echo       Готовый каталог: %DIST_DIR%

REM 5. Поиск компилятора Inno Setup (ISCC.exe) и сборка инсталлятора
echo [5/5] Проверка Inno Setup Compiler (ISCC)...

set "ISCC_EXE="

for /f "delims=" %%I in ('where.exe iscc.exe 2^>nul') do (
    if exist "%%I" set "ISCC_EXE=%%I"
)

if not defined ISCC_EXE if exist "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" set "ISCC_EXE=C:\Program Files (x86)\Inno Setup 6\ISCC.exe"
if not defined ISCC_EXE if exist "C:\Program Files\Inno Setup 6\ISCC.exe" set "ISCC_EXE=C:\Program Files\Inno Setup 6\ISCC.exe"
if not defined ISCC_EXE if exist "%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe" set "ISCC_EXE=%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"
if not defined ISCC_EXE if exist "%ChocolateyInstall%\bin\ISCC.exe" set "ISCC_EXE=%ChocolateyInstall%\bin\ISCC.exe"
if not defined ISCC_EXE if exist "%USERPROFILE%\scoop\apps\inno-setup\current\ISCC.exe" set "ISCC_EXE=%USERPROFILE%\scoop\apps\inno-setup\current\ISCC.exe"

if defined ISCC_EXE (
    echo       Найден Inno Setup: "!ISCC_EXE!"
    echo       Компиляция инсталлятора %ISS_SCRIPT%...
    "!ISCC_EXE!" /Q "%SCRIPT_DIR%%ISS_SCRIPT%"
    if errorlevel 1 (
        echo.
        echo [ОШИБКА] Сборка инсталлятора через Inno Setup завершилась с ошибкой!
        pause
        exit /b 1
    )
    echo.
    echo =====================================================================
    echo                   РЕЛИЗ УСПЕШНО СОБРАН!
    echo =====================================================================
    echo.
    echo 1. Автономный каталог приложения:
    echo    %SCRIPT_DIR%%DIST_DIR%
    echo.
    echo 2. Готовый инсталлятор Windows:
    for %%F in ("%SCRIPT_DIR%%INSTALLER_OUTPUT%\*.exe") do (
        echo    %%~fF
    )
    echo =====================================================================
) else (
    echo.
    echo =====================================================================
    echo      СБОРКА ПРИЛОЖЕНИЯ ЗАВЕРШЕНА (БЕЗ УПАКОВКИ В ИНСТАЛЛЯТОР)
    echo =====================================================================
    echo.
    echo Приложение успешно скомпилировано в:
    echo   %SCRIPT_DIR%%DIST_DIR%
    echo.
    echo Для автоматической сборки установочного .exe требуется Inno Setup 6.
    echo Установите его одной командой в PowerShell / CMD:
    echo.
    echo   winget install JRSoftware.InnoSetup
    echo.
    echo После установки Inno Setup запустите build_release.bat снова,
    echo либо откройте %ISS_SCRIPT% в Inno Setup Compiler и нажмите F9.
    echo =====================================================================
)

echo.
pause
