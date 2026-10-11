@echo off
REM build.bat — сборка ContextAI через PyInstaller (--onedir)

set APP_NAME=ContextAI
set MAIN=app.py
set DIST=dist\%APP_NAME%

echo ── Сборка %APP_NAME% ──────────────────────────────────────

python -m PyInstaller ^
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
  --collect-all=webview ^
  %MAIN%

if %ERRORLEVEL% NEQ 0 (
  echo ОШИБКА: сборка завершилась с кодом %ERRORLEVEL%
  exit /b %ERRORLEVEL%
)

echo.
echo ── Готово: %DIST% ──
echo Запустите: %DIST%\%APP_NAME%.exe
