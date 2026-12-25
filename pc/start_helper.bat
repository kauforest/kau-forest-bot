@echo off
rem Restarts only the Forest room helper (use after updating host_agent.py).
title Forest auto-host helper
set FOREST_BOT_WS=ws://127.0.0.1:18765
cd /d C:\Users\pc\forest_host
python host_agent.py
