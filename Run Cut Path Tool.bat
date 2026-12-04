@echo off
setlocal

set "VENV_DIR=%~dp0.venv"
set "VENV_PY=%VENV_DIR%\Scripts\python.exe"
set "VENV_PYW=%VENV_DIR%\Scripts\pythonw.exe"
set "NEED_SETUP=0"

if not exist "%VENV_PYW%" (
    set "NEED_SETUP=1"
) else (
    "%VENV_PY%" -c "import pikepdf, PySide6.QtWidgets" >nul 2>&1
    if errorlevel 1 set "NEED_SETUP=1"
)

if "%NEED_SETUP%"=="1" (
    echo Setting up local Python environment ^(.venv^)...
    if exist "%VENV_DIR%" (
        echo Removing incompatible/incomplete .venv...
        rmdir /s /q "%VENV_DIR%"
    )
    python -m venv "%VENV_DIR%"
    if errorlevel 1 (
        echo.
        echo ERROR: Failed to create virtual environment. Make sure Python 3 is installed.
        pause
        exit /b 1
    )
    echo Installing required packages into local .venv...
    "%VENV_PY%" -m pip install -r "%~dp0requirements.txt"
    if errorlevel 1 (
        echo.
        echo ERROR: Failed to install dependencies from requirements.txt.
        pause
        exit /b 1
    )
)

if "%~1"=="" (
    start "" "%VENV_PYW%" "%~dp0prepress_gui.py"
) else (
    start "" "%VENV_PYW%" "%~dp0prepress_gui.py" "%~1"
)
