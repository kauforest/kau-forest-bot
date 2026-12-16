@echo off
title Forest bot (KAUForestBot)
cd /d "%~dp0"
:loop
python run_bot.py
echo Bot stopped - restarting in 15 seconds...
timeout /t 15 /nobreak >nul
goto loop
