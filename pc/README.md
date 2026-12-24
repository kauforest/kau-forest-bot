# Running the bot on Husain's PC (since 2026-12)

Railway cost $5/month for a bot that uses ~$0.50 of compute, and the PC is on 24/7 anyway for the
Forest room helper, so the bot now runs there too.

Layout on the PC:
```
C:\Users\pc\forest_host\            host_agent.py (room helper), start_forest.bat
C:\Users\pc\forest_host\bot\        forest_bot.py, assets\fonts, run_bot.bat,
                                    bot.env (Railway variables, secrets: NOT in git), run_bot.py, forest.db
```
- `bot.env` is Railway's Variables → Raw Editor pasted as-is; `run_bot.py` loads it, drops `RAILWAY_*`, and points `DB_PATH` at `bot\forest.db` and `PORT` at 18765 (8765 is taken on the PC).
  It is created by Husain on the PC and must never be committed.
- `start_forest.bat` (also copied into the Windows Startup folder as `forest_host_helper.bat`) starts the bot
  window, waits, then starts the helper with `FOREST_BOT_WS=ws://127.0.0.1:18765` (local, no internet hop).
- `run_bot.bat` restarts the bot 15 s after any crash.
- OCR needs Tesseract for Windows (UB Mannheim build) at `C:\Program Files\Tesseract-OCR\tesseract.exe`.
- Website: the page's WebSocket pointed at Railway, so live updates stop; the page falls back to `docs/data.json`.
- Only ONE copy of the bot may run at a time (two would fight over Telegram updates): the Railway service is
  scaled down / removed before the PC copy starts.
