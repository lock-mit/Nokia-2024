@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Nokia 4G ROM Customizer

if exist "%~dp0Nokia_4G_Customizer.exe" (
    start "" "%~dp0Nokia_4G_Customizer.exe" %*
    exit /b 0
)

where python >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python was not found in PATH and Nokia_4G_Customizer.exe is missing.
    echo Please install Python 3.10+ from https://www.python.org/downloads/
    pause
    exit /b 1
)

python -c "import tkinter" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python tkinter module is missing.
    echo Reinstall Python and make sure "tcl/tk and IDLE" is selected.
    pause
    exit /b 1
)

python "%~dp0main.py" %*
if errorlevel 1 (
    echo.
    echo [ERROR] Application exited with error code %errorlevel%.
    pause
    exit /b %errorlevel%
)
exit /b 0
