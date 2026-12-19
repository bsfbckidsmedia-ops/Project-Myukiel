@echo off
title Angel Vision
cd /d "%~dp0"

REM --- one-time setup ---
if not exist venv (
    echo Setting up Python environment...
    python -m venv venv
    venv\Scripts\pip install -r requirements.txt
)

:menu
echo.
echo  ============================================
echo   ANGEL VISION - choose what to run
echo  ============================================
echo    1) Discord bot      - slash commands, bans,
echo                          blacklists, AI chat
echo    2) VRChat tracker   - roster sync + local
echo                          dashboard (no Discord)
echo    3) Full mode        - Discord bot + tracker
echo                          + dashboard
echo    4) Exit
echo  ============================================
set /p choice="Select mode [1-4]: "

if "%choice%"=="1" goto discord
if "%choice%"=="2" goto vrc
if "%choice%"=="3" goto all
if "%choice%"=="4" exit /b 0
goto menu

:discord
echo Starting Discord bot mode...
venv\Scripts\python -u main.py discord
goto menu

:vrc
echo Starting VRChat tracker mode - dashboard at http://localhost:8377
venv\Scripts\python -u main.py vrc
goto menu

:all
echo Starting full mode - dashboard at http://localhost:8377
venv\Scripts\python -u main.py all
goto menu
