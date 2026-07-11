@echo off
setlocal enabledelayedexpansion
set PYTHONUTF8=1
chcp 65001 > nul

set "AGENT_DIR=%~dp0"
set "USERS_DIR=%AGENT_DIR%users"

echo ================================================
echo   JOB AGENT — Starting all users
echo ================================================
echo.

REM Loop over every subfolder in users\
for /d %%U in ("%USERS_DIR%\*") do (
    set "USER_NAME=%%~nxU"
    set "USER_DIR=%%U"

    REM Skip if no profile yet
    if not exist "%%U\user_profile.json" (
        echo [!USER_NAME!] Skipping — no user_profile.json found. Run setup first.
        echo.
    ) else (

        REM Read CHROME_SESSION_DIR and CHROME_DEBUG_PORT from this user's .env
        set "CHROME_SESSION_DIR=C:\chrome_!USER_NAME!_session"
        set "CHROME_PORT=9222"
        if exist "%%U\.env" (
            for /f "usebackq tokens=1,2 delims==" %%A in ("%%U\.env") do (
                if "%%A"=="CHROME_SESSION_DIR" set "CHROME_SESSION_DIR=%%B"
                if "%%A"=="CHROME_DEBUG_PORT" set "CHROME_PORT=%%B"
            )
        )

        echo [!USER_NAME!] Starting Chrome on port !CHROME_PORT! with session !CHROME_SESSION_DIR!...
        start "" "C:\Program Files\Google\Chrome\Application\chrome.exe" ^
            --remote-debugging-port=!CHROME_PORT! ^
            --user-data-dir="!CHROME_SESSION_DIR!"

        REM Wait for Chrome to start
        ping -n 6 127.0.0.1 > nul

        echo [!USER_NAME!] Starting agent...
        start "!USER_NAME! — Job Agent" cmd /k "cd /d "%AGENT_DIR%" && set PYTHONUTF8=1 && python main.py --user "%%U""
        echo.
    )
)

echo All users started. Each agent runs in its own window.
pause