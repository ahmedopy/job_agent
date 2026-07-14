@echo off
setlocal enabledelayedexpansion
set PYTHONUTF8=1
chcp 65001 > nul

set "AGENT_DIR=%~dp0"
set "USER_DIR=%AGENT_DIR%users\shanto"

set "CHROME_SESSION_DIR=C:\chrome_shanto_session"
set "CHROME_PORT=9223"
if exist "%USER_DIR%\users\shanto\.env" (
    for /f "usebackq tokens=1,2 delims==" %%A in ("%USER_DIR%\users\shanto\.env") do (
        if "%%A"=="CHROME_SESSION_DIR" set "CHROME_SESSION_DIR=%%B"
        if "%%A"=="CHROME_DEBUG_PORT" set "CHROME_PORT=%%B"
    )
)

echo Starting Chrome for Shanto on port !CHROME_PORT!...
start "" "C:\Program Files\Google\Chrome\Application\chrome.exe" --remote-debugging-port=!CHROME_PORT! --user-data-dir="!CHROME_SESSION_DIR!"
ping -n 6 127.0.0.1 > nul

echo Starting Agent for Shanto...
cd /d "%AGENT_DIR%"
python main.py --user users\shanto
pause