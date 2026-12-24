@echo off
rem Starts the bot and the Forest room helper, each in its own window.
rem Copied to the Windows Startup folder so both start after a reboot.
timeout /t 30 /nobreak >nul
start "Forest bot" /min cmd /c "C:\Users\pc\forest_host\bot\run_bot.bat"
timeout /t 20 /nobreak >nul
set FOREST_BOT_WS=ws://127.0.0.1:18765
cd /d C:\Users\pc\forest_host
title Forest auto-host helper
python host_agent.py
