@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Build Nokia_4G_Customizer.exe

echo ==========================================================
echo   Nokia 4G ROM Customizer - Standalone EXE Build
echo ==========================================================
echo.

where python >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python was not found in PATH.
    pause
    exit /b 1
)

python -c "import tkinter" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python tkinter is not available. Reinstall Python with tcl/tk enabled.
    pause
    exit /b 1
)

if not exist "%~dp0main.py" (
    echo [ERROR] main.py not found in %~dp0
    pause
    exit /b 1
)

if not exist "%~dp0nokia_customizer.spec" (
    echo [ERROR] nokia_customizer.spec not found in %~dp0
    pause
    exit /b 1
)

python -m PyInstaller --version >nul 2>&1
if errorlevel 1 (
    echo [ERROR] PyInstaller is not installed.
    echo Run: python -m pip install pyinstaller -r requirements.txt
    pause
    exit /b 1
)

echo [1/2] Building Nokia_4G_Customizer.exe using nokia_customizer.spec...
python -m PyInstaller --noconfirm --clean "%~dp0nokia_customizer.spec"
if errorlevel 1 (
    echo.
    echo [ERROR] PyInstaller build failed. See output above.
    pause
    exit /b 1
)

echo [2/2] Copying executable to repository root...
if exist "%~dp0dist\Nokia_4G_Customizer.exe" (
    copy /Y "%~dp0dist\Nokia_4G_Customizer.exe" "%~dp0Nokia_4G_Customizer.exe" >nul
    echo.
    echo ==========================================================
    echo   Build complete: Nokia_4G_Customizer.exe
    echo ==========================================================
) else (
    echo [ERROR] Expected output dist\Nokia_4G_Customizer.exe was not generated.
    pause
    exit /b 1
)

echo.
pause
exit /b 0
