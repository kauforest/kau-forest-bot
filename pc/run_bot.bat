@echo off
title Forest bot (KAUForestBot)
cd /d "%~dp0"
call bot_env.bat
:loop
python forest_bot.py
echo Bot stopped - restarting in 15 seconds...
timeout /t 15 /nobreak >nul
goto loop
