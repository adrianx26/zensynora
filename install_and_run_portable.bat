@echo off
setlocal
:: ZenSynora Portable Launcher for Windows
:: This script handles initial setup and subsequent runs.
:: It creates a self-contained environment on the portable drive.

:: --- Path Setup ---
:: Get the directory where this script is located.
set "BASE_PATH=%~dp0"
:: Code in .\app (portable layout) or next to this script (git checkout).
set "APP_PATH=%BASE_PATH%app"
if not exist "%APP_PATH%\pyproject.toml" set "APP_PATH=%BASE_PATH:~0,-1%"
set "VENV_PATH=%BASE_PATH%venv"
set "DATA_PATH=%BASE_PATH%data"
set "PYTHON_EXEC=%VENV_PATH%\Scripts\python.exe"
set "PYTHON_CMD="
set "PYTHON_ARGS="

echo --- ZenSynora Portable Launcher ---
echo Base Path: %BASE_PATH%
echo ---------------------------------

:: --- Python and Virtual Environment Setup ---
if exist "%VENV_PATH%" (
    if not exist "%PYTHON_EXEC%" (
        goto repair_venv
    )
    "%PYTHON_EXEC%" -c "import sys; raise SystemExit(0 if sys.prefix != sys.base_prefix and sys.version_info >= (3, 11, 5) else 1)" >nul 2>&1
    if errorlevel 1 goto repair_venv
)

if not exist "%PYTHON_EXEC%" goto create_venv
goto venv_ready

:repair_venv
echo The existing virtual environment is incomplete or invalid: %VENV_PATH%
choice /c YN /m "Recreate it? This removes only the portable venv directory"
if not errorlevel 1 goto repair_declined
if errorlevel 2 goto repair_declined
call :find_python
if errorlevel 1 goto no_python
rmdir /s /q "%VENV_PATH%"
if exist "%VENV_PATH%" (
    echo ERROR: Could not remove the stale virtual environment. Close programs using it and retry.
    pause
    exit /b 1
)
goto make_venv

:repair_declined
    echo ERROR: Repair the virtual environment or choose to recreate it before continuing.
    pause
    exit /b 1

:create_venv
echo Python virtual environment not found. Creating one...
call :find_python
if errorlevel 1 goto no_python

:make_venv
"%PYTHON_CMD%" %PYTHON_ARGS% -m venv "%VENV_PATH%"
if errorlevel 1 (
    echo ERROR: Could not create the virtual environment. Reinstall Python with venv support and retry.
    pause
    exit /b 1
)
goto venv_ready

:no_python
echo ERROR: Python 3.11.5 or newer is required.
pause
exit /b 1

:find_python
where py >nul 2>&1
if errorlevel 1 goto find_path_python
py -3.11 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11, 5) else 1)" >nul 2>&1
if not errorlevel 1 (
    set "PYTHON_CMD=py"
    set "PYTHON_ARGS=-3.11"
    exit /b 0
)
py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11, 5) else 1)" >nul 2>&1
if not errorlevel 1 (
    set "PYTHON_CMD=py"
    set "PYTHON_ARGS=-3"
    exit /b 0
)
:find_path_python
where python >nul 2>&1
if errorlevel 1 exit /b 1
python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11, 5) else 1)" >nul 2>&1
if errorlevel 1 exit /b 1
set "PYTHON_CMD=python"
exit /b 0

:venv_ready

:: Activate the virtual environment
call "%VENV_PATH%\Scripts\activate.bat"

:: Ensure pip is available before installing or updating dependencies
"%PYTHON_EXEC%" -m pip --version >nul 2>&1
if errorlevel 1 (
    echo pip is missing from the virtual environment. Bootstrapping with ensurepip...
    "%PYTHON_EXEC%" -m ensurepip --upgrade
    if errorlevel 1 (
        echo ERROR: pip is missing and could not be bootstrapped with ensurepip.
        pause
        exit /b 1
    )
)
"%PYTHON_EXEC%" -m pip --version >nul 2>&1
if errorlevel 1 (
    echo ERROR: pip is unavailable in the virtual environment.
    pause
    exit /b 1
)

:: --- Install/Update Dependencies ---
echo Checking and installing/updating dependencies...
"%PYTHON_EXEC%" -m pip install --upgrade --quiet pip
if errorlevel 1 (
    echo ERROR: Failed to upgrade pip in the portable environment.
    pause
    exit /b 1
)
set "LOCK_PATH=%APP_PATH%\requirements-lock.txt"
if not exist "%LOCK_PATH%" set "LOCK_PATH=%BASE_PATH%requirements-lock.txt"
if not exist "%LOCK_PATH%" (
    echo ERROR: Portable dependency lock not found in the app or portable root.
    pause
    exit /b 1
)
"%PYTHON_EXEC%" -m pip install --require-hashes --quiet -r "%LOCK_PATH%"
if %errorlevel% neq 0 (
    echo ERROR: Failed to install hashed dependencies from requirements-lock.txt.
    pause
    exit /b 1
)
"%PYTHON_EXEC%" -m pip install --quiet --no-deps -e "%APP_PATH%"
if errorlevel 1 (
    echo ERROR: Failed to install the ZenSynora package.
    pause
    exit /b 1
)
echo Dependencies are up to date.

:: --- Keep all data on the portable drive ---
:: Fixed 2026-10-13 (v0.7.0): the old MYCLAW_*_DIR variables were never read,
:: so data went to %USERPROFILE%\.myclaw on the host computer. ZenSynora keeps
:: everything in the home folder's .myclaw, so the home is pointed at the drive.
if not exist "%DATA_PATH%" mkdir "%DATA_PATH%"
set "USERPROFILE=%DATA_PATH%"
set "HOME=%DATA_PATH%"
set "MYCLAW_HOME=%DATA_PATH%\.myclaw"

:: --- Launch ZenSynora ---
echo.
echo Starting ZenSynora...
echo All application data will be stored in: %DATA_PATH%\.myclaw
echo Press Ctrl+C to exit.
echo.

:: Execute zensynora, passing all script arguments to it.
:: If no arguments are provided, default to 'gateway' to start the messaging bot.
:: We call the module directly to avoid potential issues with the .exe wrapper on portable drives.
if "%~1"=="" (
    goto launch_default
)
:launch_args
"%PYTHON_EXEC%" -m myclaw %*
set "APP_EXIT=%ERRORLEVEL%"
goto launched
:launch_default
"%PYTHON_EXEC%" -m myclaw gateway
set "APP_EXIT=%ERRORLEVEL%"
:launched

echo.
echo ZenSynora has exited.
if not "%APP_EXIT%"=="0" echo Exit status: %APP_EXIT%
pause
endlocal & exit /b %APP_EXIT%