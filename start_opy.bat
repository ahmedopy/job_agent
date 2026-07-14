@echo off
setlocal enabledelayedexpansion
set PYTHONUTF8=1
chcp 65001 > nul

REM Use the folder this .bat file lives in, instead of a hardcoded path,
REM so it works regardless of which drive/folder the project is cloned to.
set "AGENT_DIR=%~dp0"

REM CHROME_SESSION_DIR used to be dead config -- .env declared it but this
REM script always launched Chrome with a hardcoded C:\chrome_linkedin_session
REM profile dir instead, so setting it in .env did nothing. Now actually
REM read it from .env (falling back to the old default if not set).
set "CHROME_SESSION_DIR=C:\chrome_linkedin_session"
if exist "%AGENT_DIR%users\opy\.env" (
    for /f "usebackq tokens=1,2 delims==" %%A in ("%AGENT_DIR%users\opy\.env") do (
        if "%%A"=="CHROME_SESSION_DIR" set "CHROME_SESSION_DIR=%%B"
    )
)

echo Starting Chrome session...
start "" "C:\Program Files\Google\Chrome\Application\chrome.exe" --remote-debugging-port=9222 --user-data-dir="!CHROME_SESSION_DIR!"
ping -n 6 127.0.0.1 > nul
echo Starting Agent Vaista...
cd /d "%AGENT_DIR%"
python main.py --user users\opy
pause
