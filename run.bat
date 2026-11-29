@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
title ContextAI

set "SCRIPT_DIR=%~dp0"
cd /d "%SCRIPT_DIR%"

if exist "%USERPROFILE%\.cargo\bin\cargo.exe" (
    set "PATH=%USERPROFILE%\.cargo\bin;%PATH%"
)

set "CLI_MODE=0"
for %%A in (%*) do (
    if /I "%%~A"=="--debug" set "CLI_MODE=1"
    if /I "%%~A"=="--doctor" set "CLI_MODE=1"
    if /I "%%~A"=="--selftest" set "CLI_MODE=1"
    if /I "%%~A"=="--hardware" set "CLI_MODE=1"
    if /I "%%~A"=="--no-ui" set "CLI_MODE=1"
    if /I "%%~A"=="--setup-only" set "CLI_MODE=1"
    if /I "%%~A"=="--help" set "CLI_MODE=1"
    if /I "%%~A"=="-h" set "CLI_MODE=1"
)

set "EXE_PATH="
REM Сначала target\release: он использует настройки из папки data проекта.
if exist "%SCRIPT_DIR%target\release\ContextAI.exe" set "EXE_PATH=%SCRIPT_DIR%target\release\ContextAI.exe"
if not defined EXE_PATH if exist "%SCRIPT_DIR%dist\ContextAI\ContextAI.exe" set "EXE_PATH=%SCRIPT_DIR%dist\ContextAI\ContextAI.exe"

if not defined EXE_PATH (
    echo Сборка ContextAI ^(Rust^)...
    cargo build --release
    if errorlevel 1 exit /b 1
    set "EXE_PATH=%SCRIPT_DIR%target\release\ContextAI.exe"
)

if "!CLI_MODE!"=="1" (
    "!EXE_PATH!" %*
    exit /b !ERRORLEVEL!
) else (
    start "" "!EXE_PATH!" %*
    exit /b 0
)
