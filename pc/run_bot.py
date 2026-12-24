"""Starts forest_bot.py on Husain's PC with the settings copied from Railway.

bot.env (next to this file, never committed) is Railway's Variables -> Raw Editor
pasted as-is: KEY="value" lines. Railway-only names are dropped and the
database/port are pointed at this PC.
"""
import os
import runpy
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
# Either name works: bot.env, or the text file Husain pastes Railway's raw
# variables into (easier to open in Notepad by double-clicking).
ENV_CANDIDATES = [os.path.join(HERE, n) for n in ("bot.env", "PASTE_RAILWAY_VARIABLES_HERE.txt")]


def load_env(path: str) -> dict:
    env = {}
    with open(path, encoding="utf-8-sig") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key, val = key.strip(), val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                val = val[1:-1]
            env[key] = val
    return env


class _Tee:
    """Writes everything the bot prints to bot.log as well as the window,
    so it can be checked remotely."""

    def __init__(self, stream, path):
        self.stream = stream
        self.file = open(path, "a", encoding="utf-8", buffering=1)

    def write(self, data):
        try:
            self.stream.write(data)
        except Exception:
            pass
        self.file.write(data)

    def flush(self):
        try:
            self.stream.flush()
        except Exception:
            pass
        self.file.flush()


def main():
    log_path = os.path.join(HERE, "bot.log")
    sys.stdout = _Tee(sys.stdout, log_path)
    sys.stderr = _Tee(sys.stderr, log_path)
    print("=== run_bot.py starting ===", flush=True)
    env_file = next((p for p in ENV_CANDIDATES if os.path.exists(p) and os.path.getsize(p) > 20), None)
    if not env_file:
        sys.exit("Missing bot.env — paste Railway's Variables (Raw Editor) into PASTE_RAILWAY_VARIABLES_HERE.txt first.")
    env = load_env(env_file)
    for k in list(env):
        if k.startswith("RAILWAY_"):
            del env[k]
    env["DB_PATH"] = os.path.join(HERE, "forest.db")
    # 8765 is taken on the PC by another program (it answers plain HTTP 200),
    # so the bot and the helper meet on 18765 instead.
    env["PORT"] = "18765"
    missing = [k for k in ("BOT_TOKEN", "GROUP_CHAT_ID") if not env.get(k)]
    if missing:
        sys.exit(f"bot.env is missing: {', '.join(missing)}")
    if not os.path.exists(env["DB_PATH"]):
        sys.exit(f"Missing database {env['DB_PATH']} — it must be copied here before the first start.")
    os.environ.update(env)
    os.chdir(HERE)
    sys.argv = [os.path.join(HERE, "forest_bot.py")]
    # Python 3.14 no longer creates an event loop on demand, and
    # python-telegram-bot 21.6's run_polling() still asks for one.
    import asyncio
    asyncio.set_event_loop(asyncio.new_event_loop())
    runpy.run_path(sys.argv[0], run_name="__main__")


if __name__ == "__main__":
    main()
