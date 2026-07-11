@echo off
:: add_user.bat — Create a new user directory and run setup wizard
:: Usage: add_user.bat <username>

setlocal

set SCRIPT_DIR=%~dp0
set USERS_DIR=%SCRIPT_DIR%users

if "%~1"=="" (
    echo Usage: add_user.bat ^<username^>
    echo Example: add_user.bat alice
    exit /b 1
)

set USERNAME=%~1
set USER_DIR=%USERS_DIR%\%USERNAME%

if exist "%USER_DIR%" (
    echo ERROR: User '%USERNAME%' already exists at %USER_DIR%
    exit /b 1
)

mkdir "%USER_DIR%"
echo Created %USER_DIR%
echo.
echo Before setup, place this user's credentials.json in:
echo   %USER_DIR%\credentials.json
echo.
pause

python "%SCRIPT_DIR%main.py" --user "%USER_DIR%"
