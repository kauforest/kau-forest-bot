"""
Forest Study Group Bot — Cross-Batch Edition
---------------------------------------------
Tracks focus sessions across medical batches (Med22-Med27). Logging is
screenshot-only by design: forwarding a Forest completion screenshot gets
OCR'd for minutes + a lightweight date check, and each image's hash is
recorded so the same screenshot can never be logged twice. First-time
senders are auto-registered (batch chosen via button, no /register
needed). Managers can still `/log` on someone's behalf as a manual
correction by replying to their message.

Posts daily/weekly/monthly stats, per-batch leaderboards (both raw totals
and a fairer per-capita average), a permanent Hall of Fame, founder
badges, milestone shoutouts, and a daily "which tree did you plant" poll.
Two nominated "managers" post the day's flexible study window with
/setschedule, and can toggle a gentler /exammode during exam weeks.

Setup:
    1. pip install -r requirements.txt
    2. Set the BOT_TOKEN and GROUP_CHAT_ID environment variables
       (see README.md for how to get these)
    3. Run: python forest_bot.py

Requires tesseract-ocr to be installed on the host system for screenshot
reading (see README.md) — without it, logging is unavailable, since
screenshots are now the only way to log a session.
"""

import asyncio
import hmac
import os
import re
import sqlite3
import base64
import json
import logging
import secrets
from datetime import datetime, date, timedelta, time as dtime
from io import BytesIO

try:
    import requests

    REQUESTS_AVAILABLE = True
except ImportError:
    REQUESTS_AVAILABLE = False

try:
    import websockets

    WEBSOCKETS_AVAILABLE = True
except ImportError:
    WEBSOCKETS_AVAILABLE = False

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

# Optional OCR support
try:
    from PIL import Image
    import pytesseract

    # On Windows (bot running on Husain's PC since 2026-12) Tesseract isn't on
    # PATH by default: use TESSERACT_CMD, else the installer's default folder.
    _tess = os.environ.get("TESSERACT_CMD") or (
        r"C:\Program Files\Tesseract-OCR\tesseract.exe" if os.name == "nt" else ""
    )
    if _tess and os.path.exists(_tess):
        pytesseract.pytesseract.tesseract_cmd = _tess

    OCR_AVAILABLE = True
except ImportError:
    OCR_AVAILABLE = False

# Optional stat-card image support (/mycard) — kept independently optional
# like OCR above, so a missing dependency disables just this one command
# instead of crashing the whole bot on startup.
#
# Arabic shaping note: an earlier version of this manually pre-shaped
# Arabic text with arabic_reshaper + python-bidi before drawing it (the
# standard workaround for renderers with no complex-text-layout support).
# That approach was dropped after testing showed it rendering a visible
# missing-glyph box for "ال" (the definite article — about as common as
# Arabic text gets): arabic_reshaper converts letters to legacy
# presentation-form codepoints, and neither Tajawal nor Lalezar maps the
# isolated-alef presentation form in their cmap (most modern Arabic fonts
# don't bother — a font's default glyph for alef already IS its isolated
# form, so there's nothing for that legacy codepoint to add). The actual
# fix: Pillow ships with `raqm` (HarfBuzz-based real OpenType shaping),
# which reshapes the ORIGINAL text via the font's GSUB table directly,
# instead of legacy codepoints — see _card_font()/_card_direction() below. Gated
# on PIL.features.check("raqm") so a Pillow build without it (unlikely for
# the official PyPI wheel this project's requirements.txt pins, but not
# guaranteed) disables the command instead of drawing tofu in production.
try:
    from PIL import ImageDraw, ImageFont, ImageFilter
    import PIL.features

    CARD_IMAGE_AVAILABLE = PIL.features.check("raqm")
except ImportError:
    CARD_IMAGE_AVAILABLE = False

# Bundled Tajawal TTFs (same family as the website).
FONT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "fonts")

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
GROUP_CHAT_ID = os.environ.get("GROUP_CHAT_ID", "")  # e.g. -1001234567890

# Telegram Topics (forum-mode threads) — optional. Leave unset and
# everything posts to the group's default "General" topic as normal.
# Once Topics are enabled on the group, get each topic's numeric ID by
# opening it -> copy link -> the number at the end of the link.
TOPIC_ACHIEVEMENTS_ID = os.environ.get("TOPIC_ACHIEVEMENTS_ID", "")
TOPIC_SESSIONS_ID = os.environ.get("TOPIC_SESSIONS_ID", "")
TOPIC_CHAT_ID = os.environ.get("TOPIC_CHAT_ID", "")  # 💬 الدردشة العامة — used by the daily poll
TOPIC_SUGGESTIONS_ID = os.environ.get("TOPIC_SUGGESTIONS_ID", "")  # 💡 أفكار واقتراحات — has its own cooldown
SUGGESTION_COOLDOWN_SECONDS = int(os.environ.get("SUGGESTION_COOLDOWN_SECONDS", "120"))
TOPIC_ANNOUNCEMENTS_ID = os.environ.get("TOPIC_ANNOUNCEMENTS_ID", "")


def _topic_kwargs(topic_id: str) -> dict:
    """Returns {} when a topic isn't configured (message posts to General,
    nothing breaks), or {'message_thread_id': ...} when it is."""
    return {"message_thread_id": int(topic_id)} if topic_id else {}
DB_PATH = os.environ.get("DB_PATH", "forest.db")

# Telegram user IDs of the people allowed to set the daily study schedule.
# Comma-separated, e.g. "111111111,222222222". Get a user's ID by having
# them message @userinfobot.
MANAGER_IDS = {
    int(x) for x in os.environ.get("MANAGER_IDS", "").split(",") if x.strip().isdigit()
}

VALID_BATCHES = ["Med22", "Med23", "Med24", "Med25", "Med26", "Med27"]

# Optional: push a data.json snapshot to a GitHub repo so a static
# GitHub Pages site can display the leaderboard publicly. Leave any of
# these unset to disable website syncing entirely (the bot still works).
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
# Public website address — used to build each member's private «تحليلاتي» link.
SITE_URL = os.environ.get("SITE_URL", "https://kauforest.github.io/kau-forest-bot/")
# Shared secret for the Forest auto-host helper running on Husain's PC
# (forest_host/host_agent.py). Unset = the auto-host feature is off.
HOST_AGENT_SECRET = os.environ.get("HOST_AGENT_SECRET", "")
AUTO_HOST_PREP_MIN = 10  # the PC starts preparing the room this many minutes before a block…
AUTO_HOST_LEAD_MIN = 8   # …and the link is posted exactly this many minutes before (Husain's choice)
AUTO_HOST_CREATE_GIVEUP_MIN = 3  # keep retrying room creation until this many minutes before the block
AUTO_HOST_RETRY_SEC = 60  # if <2 people at start time, try once more after 1 minute, then give up
GITHUB_REPO = os.environ.get("GITHUB_REPO", "")  # e.g. "yourname/study-leaderboard" — this is PUBLIC, used for the website
BACKUP_GITHUB_REPO = os.environ.get("BACKUP_GITHUB_REPO", "")  # MUST be a separate PRIVATE repo — real user data goes here
GITHUB_BRANCH = os.environ.get("GITHUB_BRANCH", "main")
GITHUB_DATA_PATH = os.environ.get("GITHUB_DATA_PATH", "data.json")
# Off by default — the WebSocket live-update system already handles the
# site staying fresh, so this static-JSON sync is redundant and its
# commits were triggering a full Railway redeploy on every single log
# (since it shares GITHUB_TOKEN/GITHUB_REPO with the unrelated DB backup
# feature). Set to "true" only if you specifically want the static
# fallback file kept fresh too, independent of DB backups.
ENABLE_GITHUB_DATA_SYNC = os.environ.get("ENABLE_GITHUB_DATA_SYNC", "").lower() == "true"

# Official launch date (YYYY-MM-DD). Before this date, logging is blocked
# entirely — registration still works (early joiners still get founder
# badges), but no minutes can be claimed. This exists specifically so no
# one can screenshot old Forest history from before the competition
# existed and backdate it in. Leave unset to disable the gate (logging
# always allowed) — useful while testing before you've picked a date.
LAUNCH_DATE = os.environ.get("LAUNCH_DATE", "")  # e.g. "2026-10-05"


def is_before_launch() -> bool:
    if not LAUNCH_DATE:
        return False
    try:
        return local_today() < date.fromisoformat(LAUNCH_DATE)
    except ValueError:
        return False

# Timezone offset from UTC in hours, for scheduling posts at local time.
# Saudi Arabia is UTC+3. Change this if your group is elsewhere.
TZ_OFFSET_HOURS = int(os.environ.get("TZ_OFFSET_HOURS", "3"))

MILESTONES_MINUTES = [600, 1500, 3000, 6000]  # 10h, 25h, 50h, 100h
STREAK_MILESTONES = [3, 7, 14, 30, 60]
STREAK_LABELS = {
    3: "🔥 3 أيام متتالية — بداية موفقة!",
    7: "🔥🔥 أسبوع كامل بدون انقطاع!",
    14: "🔥🔥 أسبوعين متتاليين — التزام حقيقي!",
    30: "🔥🔥🔥 شهر كامل من الاستمرارية — أسطوري!",
    60: "🔥🔥🔥 شهرين متتاليين — ما في وصف لهذا!",
}
MILESTONE_LABELS = {
    600: "🌱 10 ساعات تركيز — أول علامة فارقة!",
    1500: "🌿 25 ساعة تركيز — استمرار رائع!",
    3000: "🌳 50 ساعة تركيز — إنجاز كبير!",
    6000: "🌲 100 ساعة تركيز — أسطورة الغابة!",
}

# Level system — grows with the square root of all-time hours (fast early
# wins, naturally slower later, same shape as most XP curves). Titles are
# our own forest-growth naming, deliberately NOT a "Med Student / Clerk /
# Resident" copy of any other app's leaderboard wording — this one's ours.
LEVEL_TITLES = [
    (1, "🥉 برونزي"),
    (4, "🥈 فضي"),
    (8, "🥇 ذهبي"),
    (13, "💎 ماسي"),
    (19, "👑 أسطوري"),
]

# Bonus XP per day of an ongoing streak — rewards consistency, not just
# raw volume in one sitting (same idea as "streak bonuses included" on
# any XP-leaderboard app).
STREAK_XP_PER_DAY = 3


def level_for_total(total_minutes: int) -> int:
    hours = total_minutes / 60
    return 1 + int(hours ** 0.5)


def level_title_for(level: int) -> str:
    title = LEVEL_TITLES[0][1]
    for threshold, name in LEVEL_TITLES:
        if level >= threshold:
            title = name
    return title


def minutes_for_next_level(total_minutes: int) -> int:
    """Minutes still needed to reach the next level, for a 'so close!' nudge."""
    current_level = level_for_total(total_minutes)
    next_hours_needed = current_level ** 2  # inverse of the sqrt curve
    next_minutes_needed = next_hours_needed * 60
    return max(0, next_minutes_needed - total_minutes)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)
# httpx logs every request at INFO, and Telegram request URLs contain the bot
# token — keep those lines out of the Railway logs.
logging.getLogger("httpx").setLevel(logging.WARNING)

# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = db()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            username TEXT,
            minutes INTEGER NOT NULL,
            tag TEXT,
            logged_at TEXT NOT NULL,   -- ISO datetime (UTC)
            session_date TEXT NOT NULL, -- local date, YYYY-MM-DD
            source TEXT NOT NULL DEFAULT 'session' -- 'session' | 'daily_card' | 'manual'
        )
        """
    )
    # Lightweight migration for DBs created before the `source` column existed.
    try:
        conn.execute("ALTER TABLE sessions ADD COLUMN source TEXT NOT NULL DEFAULT 'session'")
    except sqlite3.OperationalError:
        pass
    # Lightweight data fix: normalize any tag stored before _normalize_tag
    # existed, the same way (lowercase + strip) new ones are normalized at
    # write time — otherwise an old "BIO101" row would still never match a
    # new "/findpartner bio101" lookup. Safe to run on every startup:
    # already-normalized rows (and NULLs) fail the WHERE and are skipped.
    conn.execute("UPDATE sessions SET tag = LOWER(TRIM(tag)) WHERE tag IS NOT NULL AND tag != LOWER(TRIM(tag))")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS milestones_hit (
            user_id INTEGER NOT NULL,
            milestone INTEGER NOT NULL,
            PRIMARY KEY (user_id, milestone)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS streak_milestones_hit (
            user_id INTEGER NOT NULL,
            milestone INTEGER NOT NULL,
            PRIMARY KEY (user_id, milestone)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS levels_hit (
            user_id INTEGER NOT NULL,
            level INTEGER NOT NULL,
            PRIMARY KEY (user_id, level)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            display_name TEXT NOT NULL,
            batch TEXT NOT NULL,
            founder INTEGER DEFAULT 0,
            registered_at TEXT NOT NULL
        )
        """
    )
    try:
        conn.execute("ALTER TABLE users ADD COLUMN forest_username TEXT")
    except sqlite3.OperationalError:
        pass  # already added by a previous startup — ALTER TABLE has no IF NOT EXISTS in SQLite
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS hall_of_fame (
            week_start TEXT PRIMARY KEY,
            user_id INTEGER,
            name TEXT,
            batch TEXT,
            minutes INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS monthly_titles (
            month_start TEXT PRIMARY KEY,
            star_user_id INTEGER,
            star_name TEXT,
            star_batch TEXT,
            star_minutes INTEGER,
            pioneer_batch TEXT,
            pioneer_minutes INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS screenshots (
            hash TEXT PRIMARY KEY,
            user_id INTEGER,
            used_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS college_hours (
            weekday INTEGER PRIMARY KEY,
            start_time TEXT,
            end_time TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS strikes (
            user_id INTEGER PRIMARY KEY,
            count INTEGER DEFAULT 0,
            last_strike_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS suggestion_cooldowns (
            user_id INTEGER PRIMARY KEY,
            last_posted_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS session_time_windows (
            user_id INTEGER NOT NULL,
            time_window TEXT NOT NULL,
            logged_date TEXT NOT NULL,
            PRIMARY KEY (user_id, time_window, logged_date)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS analytics_tokens (
            user_id INTEGER PRIMARY KEY,
            token TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS streak_nudges_sent (
            user_id INTEGER NOT NULL,
            nudge_date TEXT NOT NULL,
            PRIMARY KEY (user_id, nudge_date)
        )
        """
    )
    conn.commit()
    conn.close()


WEEKDAY_NAMES = {
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
    "friday": 4, "saturday": 5, "sunday": 6,
}
WEEKDAY_NAMES_AR = ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"]


def get_college_hours(weekday: int):
    """Recurring weekly college-hours window for this weekday, or None if
    not set. Weekly (not daily) because university timetables repeat by
    weekday, not change every single day — set once, applies every week."""
    conn = db()
    row = conn.execute(
        "SELECT start_time, end_time FROM college_hours WHERE weekday=?", (weekday,)
    ).fetchone()
    conn.close()
    return (row["start_time"], row["end_time"]) if row else None


def set_college_hours(weekday: int, start_time: str | None, end_time: str | None):
    conn = db()
    if start_time is None:
        conn.execute("DELETE FROM college_hours WHERE weekday=?", (weekday,))
    else:
        conn.execute(
            "INSERT INTO college_hours (weekday, start_time, end_time) VALUES (?, ?, ?) "
            "ON CONFLICT(weekday) DO UPDATE SET start_time=excluded.start_time, end_time=excluded.end_time",
            (weekday, start_time, end_time),
        )
    conn.commit()
    conn.close()


def is_screenshot_used(hash_hex: str) -> bool:
    conn = db()
    row = conn.execute("SELECT 1 FROM screenshots WHERE hash=?", (hash_hex,)).fetchone()
    conn.close()
    return row is not None


def mark_screenshot_used(hash_hex: str, user_id: int):
    conn = db()
    conn.execute(
        "INSERT OR IGNORE INTO screenshots (hash, user_id, used_at) VALUES (?, ?, ?)",
        (hash_hex, user_id, datetime.utcnow().isoformat()),
    )
    conn.commit()
    conn.close()


def was_streak_nudge_sent(user_id: int, day: date) -> bool:
    conn = db()
    row = conn.execute(
        "SELECT 1 FROM streak_nudges_sent WHERE user_id=? AND nudge_date=?",
        (user_id, day.isoformat()),
    ).fetchone()
    conn.close()
    return row is not None


def mark_streak_nudge_sent(user_id: int, day: date):
    conn = db()
    conn.execute(
        "INSERT OR IGNORE INTO streak_nudges_sent (user_id, nudge_date) VALUES (?, ?)",
        (user_id, day.isoformat()),
    )
    conn.commit()
    conn.close()


FOUNDER_SLOTS_PER_BATCH = 15


def batch_member_count(batch: str) -> int:
    conn = db()
    row = conn.execute("SELECT COUNT(*) AS c FROM users WHERE batch=?", (batch,)).fetchone()
    conn.close()
    return row["c"]


def get_setting(key: str, default=None):
    conn = db()
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    conn.close()
    return row["value"] if row else default


def set_setting(key: str, value: str):
    conn = db()
    conn.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
    conn.commit()
    conn.close()


def record_hall_of_fame(week_start: date, user_id: int, name: str, batch: str, minutes: int):
    conn = db()
    conn.execute(
        "INSERT INTO hall_of_fame (week_start, user_id, name, batch, minutes) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(week_start) DO UPDATE SET user_id=excluded.user_id, name=excluded.name, "
        "batch=excluded.batch, minutes=excluded.minutes",
        (week_start.isoformat(), user_id, name, batch, minutes),
    )
    conn.commit()
    conn.close()


def get_hall_of_fame(limit: int = 12):
    conn = db()
    rows = conn.execute(
        "SELECT * FROM hall_of_fame ORDER BY week_start DESC LIMIT ?", (limit,)
    ).fetchall()
    conn.close()
    return rows


def record_monthly_titles(
    month_start: date,
    star_user_id: int,
    star_name: str,
    star_batch: str,
    star_minutes: int,
    pioneer_batch: str,
    pioneer_minutes: int,
):
    """Persists نجم الشهر (top individual) + رواد الشهر (top batch) for one
    month — queryable later (website, /me, ...) even though displaying it
    there isn't part of this change. Same upsert-by-period-key shape as
    record_hall_of_fame above, so re-running job_monthly_titles for a month
    it already awarded (e.g. a restart right after it fired) just overwrites
    with the same recomputed values instead of erroring or duplicating."""
    conn = db()
    conn.execute(
        "INSERT INTO monthly_titles "
        "(month_start, star_user_id, star_name, star_batch, star_minutes, pioneer_batch, pioneer_minutes) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(month_start) DO UPDATE SET "
        "star_user_id=excluded.star_user_id, star_name=excluded.star_name, "
        "star_batch=excluded.star_batch, star_minutes=excluded.star_minutes, "
        "pioneer_batch=excluded.pioneer_batch, pioneer_minutes=excluded.pioneer_minutes",
        (
            month_start.isoformat(),
            star_user_id,
            star_name,
            star_batch,
            star_minutes,
            pioneer_batch,
            pioneer_minutes,
        ),
    )
    conn.commit()
    conn.close()


def get_monthly_titles(limit: int = 12):
    conn = db()
    rows = conn.execute(
        "SELECT * FROM monthly_titles ORDER BY month_start DESC LIMIT ?", (limit,)
    ).fetchall()
    conn.close()
    return rows


def get_user(user_id: int):
    conn = db()
    row = conn.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()
    conn.close()
    return row


def register_user(user_id: int, display_name: str, batch: str) -> bool:
    """Returns True if this registration earned a founder badge (first
    FOUNDER_SLOTS_PER_BATCH people to register in that batch)."""
    is_founder = batch_member_count(batch) < FOUNDER_SLOTS_PER_BATCH
    conn = db()
    conn.execute(
        "INSERT INTO users (user_id, display_name, batch, founder, registered_at) "
        "VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET batch=excluded.batch",
        (user_id, display_name, batch, int(is_founder), datetime.utcnow().isoformat()),
    )
    conn.commit()
    conn.close()
    return is_founder


def set_display_name(user_id: int, display_name: str):
    conn = db()
    conn.execute("UPDATE users SET display_name=? WHERE user_id=?", (display_name, user_id))
    conn.commit()
    conn.close()


def local_today() -> date:
    return (datetime.utcnow() + timedelta(hours=TZ_OFFSET_HOURS)).date()


def local_now() -> datetime:
    return datetime.utcnow() + timedelta(hours=TZ_OFFSET_HOURS)


def week_start_for(d: date) -> date:
    """Most recent Sunday on/before d — matches the Saudi week (weekend
    Fri/Sat, work week Sun-Thu) and the weekly leaderboard's actual
    Saturday-night reset. Python's own weekday() is Monday-start (ISO),
    which does NOT match this — using it directly silently resets 'this
    week' a day early (Monday) instead of Sunday, which is exactly what
    made real, already-logged data vanish from the weekly view."""
    return d - timedelta(days=(d.weekday() + 1) % 7)


def _normalize_tag(tag: str | None) -> str | None:
    """Subject tags are free text and /findpartner's matching key — without
    this, 'bio101' and 'BIO101' (or trailing/leading whitespace) are
    treated as different subjects and silently never match. Lowercase +
    strip, applied both when a tag is stored (here, in log_session) and
    when one is looked up (cmd_findpartner's query side)."""
    if tag is None:
        return None
    normalized = tag.strip().lower()
    return normalized or None


def log_session(user_id: int, username: str, minutes: int, tag: str | None):
    """A single Forest-session entry (Timeline screenshot). Multiple of
    these on the same day ADD UP — unless a daily_card entry exists for
    that day, in which case the card's total wins (see _effective_cte)."""
    conn = db()
    conn.execute(
        "INSERT INTO sessions (user_id, username, minutes, tag, logged_at, session_date, source) "
        "VALUES (?, ?, ?, ?, ?, ?, 'session')",
        (
            user_id,
            username,
            minutes,
            _normalize_tag(tag),
            datetime.utcnow().isoformat(),
            local_today().isoformat(),
        ),
    )
    conn.commit()
    conn.close()


def log_daily_card(user_id: int, username: str, minutes: int, session_date: date | None = None):
    """A Forest 'Focus Statistics' daily-total screenshot. Replaces (never
    adds to) any earlier daily_card for the SAME user+day, since it's
    already a cumulative total for that day, not one more session.

    session_date defaults to today, but can be any past date — this is
    what makes catch-up logging possible: someone can grind all day, then
    send yesterday's (or any earlier day's) card at the end. Re-sending
    the same day's card later just revises that day; it never adds twice."""
    day_str = (session_date or local_today()).isoformat()
    conn = db()
    conn.execute(
        "DELETE FROM sessions WHERE user_id=? AND session_date=? AND source='daily_card'",
        (user_id, day_str),
    )
    conn.execute(
        "INSERT INTO sessions (user_id, username, minutes, tag, logged_at, session_date, source) "
        "VALUES (?, ?, ?, NULL, ?, ?, 'daily_card')",
        (user_id, username, minutes, datetime.utcnow().isoformat(), day_str),
    )
    conn.commit()
    conn.close()


# Reconciliation: for any user+day where a daily_card screenshot exists,
# that number is the truth for the day and per-session rows for that same
# day are ignored (they'd otherwise double-count what the card already
# totals). Days with no daily_card just sum their session rows as before.
_EFFECTIVE_CTE = """
    WITH daily_effective AS (
        SELECT user_id, session_date,
            COALESCE(
                MAX(CASE WHEN source='daily_card' THEN minutes END),
                SUM(CASE WHEN source!='daily_card' THEN minutes ELSE 0 END)
            ) AS minutes
        FROM sessions
        WHERE session_date >= :since
        GROUP BY user_id, session_date
    )
"""


def ar_hours(n: int) -> str:
    if n == 1:
        return "ساعة"
    if n == 2:
        return "ساعتين"
    return f"{n} ساعات" if 3 <= n <= 10 else f"{n} ساعة"


def ar_minutes(n: int) -> str:
    if n == 1:
        return "دقيقة"
    if n == 2:
        return "دقيقتين"
    return f"{n} دقايق" if 3 <= n <= 10 else f"{n} دقيقة"


def ar_time(dt) -> str:
    """21:00 -> «9:00 م», 06:30 -> «6:30 ص»."""
    return f"{dt.strftime('%I:%M').lstrip('0')} {'ص' if dt.hour < 12 else 'م'}"


def human_duration(minutes: int) -> str:
    """310 -> «5 ساعات و10 دقايق», 45 -> «45 دقيقة», 120 -> «ساعتين»."""
    minutes = int(minutes or 0)
    h, m = divmod(minutes, 60)
    if h == 0:
        return ar_minutes(m)
    if m == 0:
        return ar_hours(h)
    return f"{ar_hours(h)} و{ar_minutes(m)}"


def group_recently_active(days: int = 3) -> bool:
    """Anyone logged study time in the last `days` days (today included)?
    Used to keep the bot quiet while the group is resting (e.g. holidays), so
    it doesn't post polls nobody answers."""
    since = (local_today() - timedelta(days=days - 1)).isoformat()
    conn = db()
    row = conn.execute(
        "SELECT 1 FROM sessions WHERE session_date >= ? AND minutes > 0 LIMIT 1", (since,)
    ).fetchone()
    conn.close()
    return row is not None


def daily_top_achievers(for_date: date, limit: int = 3):
    """Top performers for ONE specific day (not a running total since a
    date, like leaderboard() does) — for the 'top achiever(s) of the day'
    callout in the daily summary."""
    conn = db()
    query = (
        _EFFECTIVE_CTE
        + """
        SELECT de.user_id,
               COALESCE(u.display_name, de.user_id) AS name,
               COALESCE(u.batch, '') AS batch,
               de.minutes AS total
        FROM daily_effective de
        LEFT JOIN users u ON u.user_id = de.user_id
        WHERE de.session_date = :since
        ORDER BY de.minutes DESC
        LIMIT :limit
        """
    )
    rows = conn.execute(query, {"since": for_date.isoformat(), "limit": limit}).fetchall()
    conn.close()
    return rows


def total_minutes(user_id: int) -> int:
    conn = db()
    row = conn.execute(
        _EFFECTIVE_CTE
        + "SELECT COALESCE(SUM(minutes),0) AS m FROM daily_effective WHERE user_id=:uid",
        {"since": "2000-01-01", "uid": user_id},
    ).fetchone()
    conn.close()
    return row["m"]


def leaderboard(since_date: date, limit: int = 10, batch: str | None = None, until_date: date | None = None):
    """until_date open-ended (None, the default) means 'through today', same
    as every other caller already relies on. Pass it for a bounded, COMPLETED
    period instead — e.g. job_monthly_titles below, which must not let an
    in-progress month's partial data get credited as a finished month's
    award."""
    conn = db()
    query = (
        _EFFECTIVE_CTE
        + """
        SELECT de.user_id,
               COALESCE(u.display_name, de.user_id) AS name,
               COALESCE(u.batch, '') AS batch,
               SUM(de.minutes) AS total
        FROM daily_effective de
        LEFT JOIN users u ON u.user_id = de.user_id
        """
    )
    params = {"since": since_date.isoformat()}
    conditions = []
    if batch:
        conditions.append("u.batch = :batch")
        params["batch"] = batch
    if until_date:
        conditions.append("de.session_date < :until")
        params["until"] = until_date.isoformat()
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += " GROUP BY de.user_id ORDER BY total DESC LIMIT :limit"
    params["limit"] = limit
    rows = conn.execute(query, params).fetchall()
    conn.close()
    return rows


def batches_with_activity(since_date: date):
    conn = db()
    rows = conn.execute(
        """
        SELECT DISTINCT u.batch FROM sessions s
        JOIN users u ON u.user_id = s.user_id
        WHERE s.session_date >= ? AND u.batch IS NOT NULL
        """,
        (since_date.isoformat(),),
    ).fetchall()
    conn.close()
    return [r["batch"] for r in rows]


def most_improved(this_week_start: date, last_week_start: date):
    """Return the user with the largest increase vs the prior week."""
    conn = db()
    this_week = {
        r["user_id"]: r["total"]
        for r in conn.execute(
            _EFFECTIVE_CTE
            + "SELECT user_id, SUM(minutes) AS total FROM daily_effective GROUP BY user_id",
            {"since": this_week_start.isoformat()},
        ).fetchall()
    }
    last_week_query = """
        WITH daily_effective AS (
            SELECT user_id, session_date,
                COALESCE(
                    MAX(CASE WHEN source='daily_card' THEN minutes END),
                    SUM(CASE WHEN source!='daily_card' THEN minutes ELSE 0 END)
                ) AS minutes
            FROM sessions
            WHERE session_date >= :since AND session_date < :until
            GROUP BY user_id, session_date
        )
        SELECT user_id, SUM(minutes) AS total FROM daily_effective GROUP BY user_id
    """
    last_week = {
        r["user_id"]: r["total"]
        for r in conn.execute(
            last_week_query,
            {"since": last_week_start.isoformat(), "until": this_week_start.isoformat()},
        ).fetchall()
    }
    names = {
        r["user_id"]: r["name"]
        for r in conn.execute(
            "SELECT s.user_id AS user_id, COALESCE(u.display_name, s.username) AS name "
            "FROM sessions s LEFT JOIN users u ON u.user_id = s.user_id "
            "WHERE s.session_date >= ? GROUP BY s.user_id",
            (last_week_start.isoformat(),),
        ).fetchall()
    }
    conn.close()
    best_user, best_delta = None, 0
    for uid, total in this_week.items():
        delta = total - last_week.get(uid, 0)
        if delta > best_delta:
            best_delta, best_user = delta, names.get(uid, str(uid))
    return best_user, best_delta


# ---------------------------------------------------------------------------
# Personal analytics (website "تحليلاتي" page + weekly recap DM insight)
# ---------------------------------------------------------------------------


# --- Private «تحليلاتي» links -------------------------------------------
# Each member gets a secret token (from /mylink, in a private chat). The
# website only shows analytics to someone holding that token — typing a
# username no longer works, so nobody can look up someone else's pattern.
# The token sits in the URL #fragment, which browsers never send to GitHub
# Pages, and is stored in the settings-style table so it survives restarts.

_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")


def get_or_create_analytics_token(user_id: int) -> str:
    conn = db()
    row = conn.execute("SELECT token FROM analytics_tokens WHERE user_id=?", (user_id,)).fetchone()
    if row:
        conn.close()
        return row["token"]
    token = secrets.token_urlsafe(16)
    conn.execute(
        "INSERT INTO analytics_tokens (user_id, token, created_at) VALUES (?, ?, ?)",
        (user_id, token, datetime.utcnow().isoformat()),
    )
    conn.commit()
    conn.close()
    return token


def regenerate_analytics_token(user_id: int) -> str:
    """Kills the old link (e.g. if someone shared it by mistake)."""
    token = secrets.token_urlsafe(16)
    conn = db()
    conn.execute(
        "INSERT INTO analytics_tokens (user_id, token, created_at) VALUES (?, ?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET token=excluded.token, created_at=excluded.created_at",
        (user_id, token, datetime.utcnow().isoformat()),
    )
    conn.commit()
    conn.close()
    return token


def user_id_for_analytics_token(token: str) -> int | None:
    if not isinstance(token, str) or not _TOKEN_RE.match(token):
        return None
    conn = db()
    row = conn.execute("SELECT user_id FROM analytics_tokens WHERE token=?", (token,)).fetchone()
    conn.close()
    return row["user_id"] if row else None


def analytics_link_for(user_id: int) -> str:
    return f"{SITE_URL}#me={get_or_create_analytics_token(user_id)}"


def find_user_by_telegram_handle(handle: str) -> int | None:
    """Resolve a Telegram @username typed into the website's 'تحليلاتي'
    lookup to exactly one registered user_id. Exact match only — unlike
    find_users_by_name's LIKE search (used by admin-facing bot commands
    like /compare), a public unauthenticated lookup box shouldn't have to
    disambiguate between several partial matches. Checks the registered
    display_name first (set to @username by default_display_name at
    registration), then falls back to the most recent Telegram username
    actually seen on a logged session, since display_name can later be
    overridden by /setname while the person's real Telegram handle stays
    the same."""
    handle_clean = handle.strip().lstrip("@").lower()
    if not handle_clean:
        return None
    conn = db()
    row = conn.execute(
        "SELECT user_id FROM users WHERE LOWER(display_name) = ?", (f"@{handle_clean}",)
    ).fetchone()
    if not row:
        row = conn.execute(
            "SELECT user_id FROM sessions WHERE LOWER(username) = ? ORDER BY logged_at DESC LIMIT 1",
            (handle_clean,),
        ).fetchone()
    conn.close()
    return row["user_id"] if row else None


def daily_minutes_series(user_id: int, days: int = 30, since: date | None = None) -> list[dict]:
    """Effective daily minutes for a run of days, INCLUDING days with zero
    activity (needed for a continuous chart/heatmap) — unlike the
    leaderboard helpers above, which only ever return rows that exist.
    Uses _EFFECTIVE_CTE so a day with a daily_card screenshot isn't
    double-counted against that day's session rows, same as everywhere
    else this CTE is used.

    Normally called with just `days` (the last N days through today). Pass
    `since` instead when the caller needs a specific, aligned start date —
    e.g. heatmap_series() below, which needs the range to start on a
    Sunday so the grid's weeks line up — and the length is however many
    days that implies."""
    today = local_today()
    start = since or (today - timedelta(days=days - 1))
    span = (today - start).days + 1
    conn = db()
    rows = conn.execute(
        _EFFECTIVE_CTE
        + "SELECT session_date, minutes FROM daily_effective WHERE user_id=:uid",
        {"since": start.isoformat(), "uid": user_id},
    ).fetchall()
    conn.close()
    by_date = {r["session_date"]: r["minutes"] for r in rows}
    series = []
    for i in range(span):
        d = start + timedelta(days=i)
        series.append({"date": d.isoformat(), "minutes": by_date.get(d.isoformat(), 0)})
    return series


HEATMAP_WEEKS = 18  # ~4 months — dense enough to be interesting, not so long it's a wall of squares on mobile


def heatmap_series(user_id: int) -> list[dict]:
    """Daily minutes for the last HEATMAP_WEEKS weeks, Sunday-aligned (same
    week boundary as week_start_for everywhere else in this file) so the
    website can lay it out as whole weeks-as-columns, GitHub-contributions
    style."""
    start = week_start_for(local_today()) - timedelta(weeks=HEATMAP_WEEKS - 1)
    return daily_minutes_series(user_id, since=start)


def minutes_between(user_id: int, since_date: date, until_date: date | None = None) -> int:
    """Effective total minutes for one user in [since_date, until_date) —
    until_date open-ended means 'through today'. Same _EFFECTIVE_CTE-backed
    reconciliation as total_minutes()/leaderboard(), just bounded on both
    ends instead of only a lower bound, so it can express "last week" too."""
    conn = db()
    query = _EFFECTIVE_CTE + "SELECT COALESCE(SUM(minutes),0) AS m FROM daily_effective WHERE user_id=:uid"
    params = {"since": since_date.isoformat(), "uid": user_id}
    if until_date:
        query += " AND session_date < :until"
        params["until"] = until_date.isoformat()
    row = conn.execute(query, params).fetchone()
    conn.close()
    return row["m"]


def _weekday_ar(d: date) -> str:
    return WEEKDAY_NAMES_AR[d.weekday()]


def best_worst_days(series: list[dict]) -> tuple[dict | None, dict | None]:
    """Best/worst out of the days that actually had logged activity — a
    silent day at 0 minutes isn't meaningfully someone's 'worst day', it's
    just a day off, so it's excluded rather than always winning 'worst'."""
    active = [d for d in series if d["minutes"] > 0]
    if not active:
        return None, None
    best = max(active, key=lambda d: d["minutes"])
    worst = min(active, key=lambda d: d["minutes"])
    return best, worst


DAYPART_LABELS_AR = {
    "morning": "الصباح",
    "afternoon": "بعد الظهر",
    "evening": "المساء",
    "night": "الليل",
}

MIN_SESSIONS_FOR_TIME_PATTERN = 5


def _daypart_for_local_hour(hour: int) -> str:
    if 5 <= hour <= 11:
        return "morning"
    if 12 <= hour <= 16:
        return "afternoon"
    if 17 <= hour <= 20:
        return "evening"
    return "night"  # 21-23 and 0-4


def personal_time_of_day(user_id: int, days: int = 90) -> dict | None:
    """Buckets this user's individual Timeline-session logs into 4 local
    day-parts, to surface when they tend to actually study. Deliberately
    only looks at source='session' rows, NOT daily_card rows: a daily card
    is a single end-of-day cumulative-total screenshot, usually sent
    whenever the person remembers to (often at night regardless of when
    the studying happened), so including it would skew every user toward
    'night' independent of their real pattern. Returns None below a
    minimum sample size — not enough data to say anything meaningful."""
    since = local_today() - timedelta(days=days)
    conn = db()
    rows = conn.execute(
        "SELECT logged_at FROM sessions WHERE user_id=? AND source='session' AND session_date >= ?",
        (user_id, since.isoformat()),
    ).fetchall()
    conn.close()
    if len(rows) < MIN_SESSIONS_FOR_TIME_PATTERN:
        return None
    buckets = {"morning": 0, "afternoon": 0, "evening": 0, "night": 0}
    for r in rows:
        try:
            utc_dt = datetime.fromisoformat(r["logged_at"])
        except ValueError:
            continue
        local_hour = (utc_dt + timedelta(hours=TZ_OFFSET_HOURS)).hour
        buckets[_daypart_for_local_hour(local_hour)] += 1
    total = sum(buckets.values())
    if total < MIN_SESSIONS_FOR_TIME_PATTERN:
        return None
    top_key = max(buckets, key=buckets.get)
    return {
        "buckets": {DAYPART_LABELS_AR[k]: v for k, v in buckets.items()},
        "top": DAYPART_LABELS_AR[top_key],
        "top_pct": round(buckets[top_key] / total * 100),
        "sample_size": total,
    }


def build_personal_analytics(user_id: int) -> dict | None:
    """Everything the website's 'تحليلاتي' page needs for one user, in a
    single payload answered privately over the WebSocket (see ws_handler) —
    never broadcast to every connected client and never written into the
    public data.json snapshot, since unlike the leaderboard this carries
    one person's day-of-week/time-of-day behavior, not just a totals
    ranking that's already shown publicly."""
    registered = get_user(user_id)
    if not registered:
        return None
    today = local_today()
    series = daily_minutes_series(user_id, days=30)
    best_day, worst_day = best_worst_days(series)
    week_start = week_start_for(today)
    this_week = minutes_between(user_id, week_start)
    last_week = minutes_between(user_id, week_start - timedelta(days=7), week_start)
    week_over_week_pct = (
        round((this_week - last_week) / last_week * 100) if last_week > 0 else None
    )
    return {
        "name": registered["display_name"],
        "batch": registered["batch"],
        "daily_series": series,
        "best_day": (
            {"date": best_day["date"], "weekday": _weekday_ar(date.fromisoformat(best_day["date"])), "minutes": best_day["minutes"]}
            if best_day else None
        ),
        "worst_day": (
            {"date": worst_day["date"], "weekday": _weekday_ar(date.fromisoformat(worst_day["date"])), "minutes": worst_day["minutes"]}
            if worst_day else None
        ),
        "this_week_minutes": this_week,
        "last_week_minutes": last_week,
        "week_over_week_pct": week_over_week_pct,
        "time_of_day": personal_time_of_day(user_id),
        "heatmap": heatmap_series(user_id),
        "generated_at": datetime.utcnow().isoformat(),
    }


MIN_PAST_DAYS_FOR_RECAP_INSIGHT = 10


def personal_week_insight(user_id: int, this_week_total: int, this_week_start: date) -> str | None:
    """A one-line, data-derived comparison sentence for the weekly recap DM
    — this week's daily average against the distribution of the user's own
    past active days (everything strictly before this_week_start, so the
    week being measured never compares against itself). Needs a minimum
    amount of history or the comparison is just noise from 1-2 data
    points; returns None in that case so the caller can skip the line."""
    conn = db()
    rows = conn.execute(
        _EFFECTIVE_CTE
        + "SELECT minutes FROM daily_effective WHERE user_id=:uid AND session_date < :until",
        {"since": "2000-01-01", "uid": user_id, "until": this_week_start.isoformat()},
    ).fetchall()
    conn.close()
    past_days = [r["minutes"] for r in rows if r["minutes"] > 0]
    if len(past_days) < MIN_PAST_DAYS_FOR_RECAP_INSIGHT:
        return None
    this_week_avg = this_week_total / 7
    better_than = sum(1 for m in past_days if this_week_avg > m)
    pct = round(better_than / len(past_days) * 100)
    if pct >= 50:
        return f"📊 ذاكرت هالأسبوع أكثر من {pct}٪ من أيامك السابقة"
    return f"📊 معدلك هالأسبوع كان أقل من {100 - pct}٪ من أيامك السابقة — رجعتها الأسبوع الجاي 💪"


def current_streak(user_id: int, as_of: date | None = None) -> int:
    """Consecutive logged days ending at as_of (defaults to today).
    Passing a past date computes what the streak was/would have been as
    of that day — used by the streak-break detector below, which needs
    to look at 'as of yesterday' and 'as of the day before' separately."""
    conn = db()
    rows = conn.execute(
        "SELECT DISTINCT session_date FROM sessions WHERE user_id=? ORDER BY session_date DESC",
        (user_id,),
    ).fetchall()
    conn.close()
    dates = {date.fromisoformat(r["session_date"]) for r in rows}
    streak = 0
    cursor = as_of or local_today()
    while cursor in dates:
        streak += 1
        cursor -= timedelta(days=1)
    return streak


def display_streak(user_id: int) -> int:
    """The streak a person should actually SEE right now — doesn't drop
    to 0 just because they haven't logged YET today, since the day isn't
    over. A streak only genuinely breaks once a full day passes with zero
    activity (checked by the separate break-detector job), not the
    instant a new day begins before someone's had a chance to log. This
    is what public-facing displays (the website, /stats) should use —
    current_streak() itself stays strict/today-anchored, since internal
    logic (milestone announcements right after logging, the break
    detector) genuinely needs that exact behavior."""
    today = local_today()
    streak = current_streak(user_id, as_of=today)
    if streak > 0:
        return streak
    return current_streak(user_id, as_of=today - timedelta(days=1))


def get_top_streaks(limit: int = 8):
    """Top current streaks across all registered users. O(n) over the
    user list — fine at this scale, revisit if it ever gets huge."""
    conn = db()
    users = conn.execute("SELECT user_id, display_name, batch FROM users").fetchall()
    conn.close()
    results = []
    for u in users:
        s = display_streak(u["user_id"])
        if s > 0:
            results.append({"name": u["display_name"], "batch": u["batch"], "streak": s})
    results.sort(key=lambda r: r["streak"], reverse=True)
    return results[:limit]


async def check_and_announce_streak_milestones(update, context, user):
    streak = current_streak(user.id)
    conn = db()
    for m in STREAK_MILESTONES:
        if streak >= m:
            already = conn.execute(
                "SELECT 1 FROM streak_milestones_hit WHERE user_id=? AND milestone=?",
                (user.id, m),
            ).fetchone()
            if not already:
                conn.execute(
                    "INSERT INTO streak_milestones_hit (user_id, milestone) VALUES (?, ?)",
                    (user.id, m),
                )
                conn.commit()
                if GROUP_CHAT_ID:
                    registered = get_user(user.id)
                    public_name = registered["display_name"] if registered else user.first_name
                    await context.bot.send_message(
                        chat_id=GROUP_CHAT_ID,
                        text=f"{STREAK_LABELS[m]}\n\u200e{public_name} مستمر بدون انقطاع!",
                        **_topic_kwargs(TOPIC_ACHIEVEMENTS_ID),
                    )
    conn.close()


async def check_and_announce_level_up(update, context, user):
    total = total_minutes(user.id)
    level = level_for_total(total)
    if level <= 1:
        return
    conn = db()
    already = conn.execute(
        "SELECT 1 FROM levels_hit WHERE user_id=? AND level=?", (user.id, level)
    ).fetchone()
    if not already:
        conn.execute("INSERT INTO levels_hit (user_id, level) VALUES (?, ?)", (user.id, level))
        conn.commit()
        title = level_title_for(level)
        if GROUP_CHAT_ID:
            registered = get_user(user.id)
            public_name = registered["display_name"] if registered else user.first_name
            await context.bot.send_message(
                chat_id=GROUP_CHAT_ID,
                text=f"⭐ ترقية! \u200e{public_name} صار بالمستوى {level} — {title}",
                **_topic_kwargs(TOPIC_ACHIEVEMENTS_ID),
            )
    conn.close()


def _rows_to_list(rows):
    out = []
    for r in rows:
        conn = db()
        founder_row = conn.execute(
            "SELECT founder FROM users WHERE user_id=?", (r["user_id"],)
        ).fetchone()
        conn.close()
        all_time = total_minutes(r["user_id"])  # level reflects career-to-date, not just this period
        level = level_for_total(all_time)
        streak_bonus = current_streak(r["user_id"]) * STREAK_XP_PER_DAY
        out.append({
            "name": r["name"],
            "batch": r["batch"] or None,
            "minutes": r["total"],
            "founder": bool(founder_row and founder_row["founder"]),
            "level": level,
            "level_title": level_title_for(level),
            "xp": r["total"] + streak_bonus,
        })
    return out


def batch_totals(since_date: date, until_date: date | None = None) -> dict:
    """Raw sum per batch — deliberately kept alongside the per-capita average:
    a batch can climb this one just by recruiting more people, which is the
    point (it's the growth/recruitment incentive). until_date open-ended
    (None) means 'through today', same convention as leaderboard() above."""
    conn = db()
    query = (
        _EFFECTIVE_CTE
        + """
        SELECT u.batch, SUM(de.minutes) AS total
        FROM daily_effective de JOIN users u ON u.user_id = de.user_id
        """
    )
    params = {"since": since_date.isoformat()}
    if until_date:
        query += " WHERE de.session_date < :until"
        params["until"] = until_date.isoformat()
    query += " GROUP BY u.batch"
    rows = conn.execute(query, params).fetchall()
    conn.close()
    return {r["batch"]: r["total"] for r in rows}


def batch_averages(since_date: date):
    """Average minutes per registered member, per batch — fairer than a raw
    sum since batches don't all have the same number of people signed up."""
    totals = batch_totals(since_date)
    result = {}
    for batch, total in totals.items():
        count = batch_member_count(batch)
        if count:
            result[batch] = round(total / count, 1)
    return result


def build_export_data() -> dict:
    today = local_today()
    week_start = week_start_for(today)
    month_start = today.replace(day=1)
    epoch = date(2000, 1, 1)

    weekly_by_batch = {}
    for batch in VALID_BATCHES:
        rows = leaderboard(week_start, limit=50, batch=batch)
        if rows:
            weekly_by_batch[batch] = _rows_to_list(rows)

    last_week_start = week_start - timedelta(days=7)
    improved_name, improved_delta = most_improved(week_start, last_week_start)

    hof_rows = get_hall_of_fame(limit=12)
    hall_of_fame = [
        {"week_start": r["week_start"], "name": r["name"], "batch": r["batch"], "minutes": r["minutes"]}
        for r in hof_rows
    ]

    return {
        "generated_at": datetime.utcnow().isoformat(),
        "exam_mode": get_setting("exam_mode", "off") == "on",
        "daily": _rows_to_list(leaderboard(today, limit=50)),
        "weekly": _rows_to_list(leaderboard(week_start, limit=50)),
        "monthly": _rows_to_list(leaderboard(month_start, limit=50)),
        "all_time": _rows_to_list(leaderboard(epoch, limit=50)),
        "weekly_by_batch": weekly_by_batch,
        "all_batches": VALID_BATCHES,  # always the full list — so a quiet batch's filter chip never disappears
        "weekly_batch_averages": batch_averages(week_start),
        "weekly_batch_totals": batch_totals(week_start),
        "hall_of_fame": hall_of_fame,
        "most_improved": {"name": improved_name, "delta": improved_delta} if improved_name else None,
        "top_streaks": get_top_streaks(limit=8),
    }


CONNECTED_CLIENTS: set = set()


async def broadcast_update():
    """Pushes the current leaderboard to every browser tab with the site
    open, over the WebSocket server started in main(). This is what makes
    the site update live instead of only on page refresh. Safe to call
    even if no server is running / no clients are connected."""
    if not CONNECTED_CLIENTS:
        return
    try:
        payload = json.dumps(build_export_data(), ensure_ascii=False)
    except Exception:
        logger.exception("Failed to build export data for broadcast")
        return
    dead = set()
    for ws in CONNECTED_CLIENTS:
        try:
            await ws.send(payload)
        except Exception:
            dead.add(ws)
    CONNECTED_CLIENTS.difference_update(dead)


async def _handle_ws_request(websocket, raw_message):
    """The one inbound message type the site actually sends: a 'تحليلاتي'
    (My Analytics) lookup from docs/index.html, keyed by the member's
    private /mylink token. Answered directly to the
    requesting socket ONLY — never via broadcast_update() / CONNECTED_CLIENTS
    — since the response can carry another member's personal daily/time-of-day
    pattern that nobody else asked for and that must never end up folded into
    the shared leaderboard payload (which is also what the public data.json
    snapshot is built from)."""
    try:
        request = json.loads(raw_message)
    except (ValueError, TypeError):
        return
    if not isinstance(request, dict):
        return
    if request.get("type") in ("agent_hello", "cmd_result", "agent_event"):
        await _handle_agent_message(websocket, request)
        return
    if request.get("type") != "personal_analytics":
        return
    # Only a private /mylink token opens someone's analytics. Old-style
    # username lookups are refused on purpose (privacy), with a reason the
    # site can turn into "send /mylink to the bot".
    user_id = user_id_for_analytics_token(request.get("token"))
    if user_id is None or not get_user(user_id):
        reason = "use_link" if request.get("username") and not request.get("token") else "invalid"
        response = {"type": "personal_analytics", "found": False, "reason": reason}
    else:
        response = {"type": "personal_analytics", "found": True, "data": build_personal_analytics(user_id)}
    try:
        await websocket.send(json.dumps(response, ensure_ascii=False))
    except Exception:
        pass


async def ws_handler(websocket):
    """One entry per connected browser tab. Sends the current leaderboard
    immediately on connect, then keeps the socket open — leaderboard
    updates come from broadcast_update() being called elsewhere whenever
    someone logs a session; personal-analytics lookups are answered
    per-request by _handle_ws_request above."""
    CONNECTED_CLIENTS.add(websocket)
    try:
        payload = json.dumps(build_export_data(), ensure_ascii=False)
        await websocket.send(payload)
        async for message in websocket:
            await _handle_ws_request(websocket, message)
    except Exception:
        pass
    finally:
        CONNECTED_CLIENTS.discard(websocket)
        _agent_disconnected(websocket)


# ---------------------------------------------------------------------------
# Forest auto-host: the helper program on Husain's PC (forest_host/host_agent.py)
# drives the Forest app inside BlueStacks. It connects OUT to this same
# WebSocket server, proves itself with HOST_AGENT_SECRET, and then takes
# simple commands: create_room / start_room / close_room / status.
# The bot stays in charge of WHEN (it knows the schedule); the PC only does HOW.
# ---------------------------------------------------------------------------

AGENT = {"ws": None, "since": None, "pending": {}, "seq": 0, "info": {}}


def agent_connected() -> bool:
    return AGENT["ws"] is not None


async def _handle_agent_message(websocket, msg: dict):
    if msg.get("type") == "agent_hello":
        secret = str(msg.get("secret") or "")
        if not HOST_AGENT_SECRET or not hmac.compare_digest(secret, HOST_AGENT_SECRET):
            logger.warning("Auto-host: rejected an agent with a wrong/missing secret")
            try:
                await websocket.send(json.dumps({"type": "agent_denied"}))
                await websocket.close()
            except Exception:
                pass
            return
        old = AGENT["ws"]
        AGENT.update(ws=websocket, since=local_now(), info={"version": msg.get("version")})
        CONNECTED_CLIENTS.discard(websocket)  # the agent doesn't need leaderboard broadcasts
        if old is not None and old is not websocket:
            try:
                await old.close()
            except Exception:
                pass
        logger.info("Auto-host: agent connected (version %s)", msg.get("version"))
        await websocket.send(json.dumps({"type": "agent_ok"}))
        return
    if websocket is not AGENT["ws"]:
        return  # results/events only count from the authenticated agent
    if msg.get("type") == "cmd_result":
        fut = AGENT["pending"].pop(str(msg.get("id")), None)
        if fut and not fut.done():
            fut.set_result(msg)
    elif msg.get("type") == "agent_event":
        logger.info("Auto-host event: %s", msg)


def _agent_disconnected(websocket):
    if websocket is AGENT["ws"]:
        AGENT["ws"] = None
        for fut in AGENT["pending"].values():
            if not fut.done():
                fut.set_result({"ok": False, "error": "agent disconnected"})
        AGENT["pending"].clear()
        logger.warning("Auto-host: agent disconnected")


async def agent_call(action: str, timeout: float = 150, **params) -> dict:
    """Sends one command to the PC helper and waits for its answer.
    Never raises: on any problem returns {"ok": False, "error": ...}."""
    ws = AGENT["ws"]
    if ws is None:
        return {"ok": False, "error": "agent not connected"}
    AGENT["seq"] += 1
    cmd_id = str(AGENT["seq"])
    fut = asyncio.get_running_loop().create_future()
    AGENT["pending"][cmd_id] = fut
    try:
        await ws.send(json.dumps({"type": "cmd", "id": cmd_id, "action": action, **params}))
        return await asyncio.wait_for(fut, timeout)
    except asyncio.TimeoutError:
        return {"ok": False, "error": f"no answer within {int(timeout)}s"}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        AGENT["pending"].pop(cmd_id, None)


def forest_join_link(code: str) -> str:
    return f"https://forestapp.cc/join-room?token={code}"


async def start_ws_server(app):
    """Runs the live-update WebSocket server on Railway's assigned $PORT,
    alongside the bot's own polling loop, for as long as the app runs."""
    if not WEBSOCKETS_AVAILABLE:
        logger.warning("websockets package not installed — live updates disabled")
        return
    port = int(os.environ.get("PORT", 8765))
    server = await websockets.serve(ws_handler, "0.0.0.0", port)
    app.bot_data["ws_server"] = server
    logger.info(f"Live-update WebSocket server listening on 0.0.0.0:{port}")


_LAST_GITHUB_ERROR = ""  # human-readable reason for the last failed push (shown by /backupnow)


def _push_file_to_github(repo_path: str, content_bytes: bytes, commit_message: str, repo: str | None = None) -> bool:
    """Shared GitHub Contents API push (used by both the leaderboard sync
    and the DB backup below). Silently no-ops if the GitHub env vars
    aren't set, or if `requests` is missing — caller just gets False back.
    `repo` overrides which repo to push to (the DB backup uses this to
    target a private repo instead of the public GITHUB_REPO)."""
    global _LAST_GITHUB_ERROR
    _LAST_GITHUB_ERROR = ""
    target_repo = repo or GITHUB_REPO
    if not (REQUESTS_AVAILABLE and GITHUB_TOKEN and target_repo):
        _LAST_GITHUB_ERROR = "GITHUB_TOKEN or the repo name is not set in Railway"
        return False

    content_b64 = base64.b64encode(content_bytes).decode("utf-8")
    api_url = f"https://api.github.com/repos/{target_repo}/contents/{repo_path}"
    headers = {
        "Authorization": f"token {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
    }

    sha = None
    try:
        resp = requests.get(api_url, headers=headers, params={"ref": GITHUB_BRANCH}, timeout=10)
        if resp.status_code == 200:
            sha = resp.json().get("sha")
    except Exception:
        logger.exception(f"Could not fetch existing sha for {repo_path} from GitHub")

    payload = {"message": commit_message, "content": content_b64, "branch": GITHUB_BRANCH}
    if sha:
        payload["sha"] = sha

    try:
        put_resp = requests.put(api_url, headers=headers, json=payload, timeout=20)
        if put_resp.status_code in (404, 409, 422) and not sha:
            # Brand-new empty repo: the branch doesn't exist yet. Let GitHub
            # create the first commit on its default branch instead.
            payload.pop("branch", None)
            put_resp = requests.put(api_url, headers=headers, json=payload, timeout=20)
        if put_resp.status_code not in (200, 201):
            logger.warning("GitHub push to %s failed (%s): %s", repo_path, put_resp.status_code, put_resp.text)
            hint = {
                401: "token is wrong or expired",
                403: "token doesn't have write access (Contents: Read and write) to this repo",
                404: "repo not found, or the token can't see it",
            }.get(put_resp.status_code, put_resp.text[:150])
            _LAST_GITHUB_ERROR = f"GitHub said {put_resp.status_code}: {hint}"
            return False
        return True
    except Exception as e:
        logger.exception(f"Failed to push {repo_path} to GitHub")
        _LAST_GITHUB_ERROR = f"network error: {e}"
        return False


def push_leaderboard_to_github():
    """Best-effort push of the current leaderboard to a GitHub repo file,
    so a static GitHub Pages site can read it. Off unless explicitly
    enabled — see ENABLE_GITHUB_DATA_SYNC above."""
    if not ENABLE_GITHUB_DATA_SYNC:
        return
    data = build_export_data()
    content_str = json.dumps(data, ensure_ascii=False, indent=2)
    _push_file_to_github(GITHUB_DATA_PATH, content_str.encode("utf-8"), "Update leaderboard data")


def backup_database_to_github():
    """Pushes the real SQLite database file itself (not just the
    leaderboard JSON) once a day — the actual data, including every
    user's Telegram ID, display name, batch, minutes, and self-declared
    Forest username, which otherwise lives ONLY on Railway's disk with no
    redundancy. Deliberately requires its OWN destination
    (BACKUP_GITHUB_REPO), separate from GITHUB_REPO — that repo is
    PUBLIC (needed for the website), so backing up real user data there
    would make it publicly downloadable. Off entirely until a private
    repo is explicitly configured, rather than silently falling back to
    the public one."""
    global _LAST_GITHUB_ERROR
    if not BACKUP_GITHUB_REPO:
        _LAST_GITHUB_ERROR = "BACKUP_GITHUB_REPO is not set in Railway"
        return False
    if not os.path.exists(DB_PATH):
        _LAST_GITHUB_ERROR = f"database file not found at {DB_PATH}"
        return False
    if not _repo_is_private(BACKUP_GITHUB_REPO):
        return False  # reason already set — never upload member data to a public repo
    db_bytes = _snapshot_database_bytes()
    ok = _push_file_to_github(
        "backups/forest-latest.db",
        db_bytes,
        f"Automated DB backup {local_today().isoformat()}",
        repo=BACKUP_GITHUB_REPO,
    )
    if ok:
        logger.info("Database backup pushed to GitHub")
    return ok


def _repo_is_private(repo: str) -> bool:
    """Asks GitHub whether the backup repo is really private before every
    upload. If it can't confirm, it refuses — the October leak happened
    because a backup went to a public repo."""
    global _LAST_GITHUB_ERROR
    if repo.strip().lower() == (GITHUB_REPO or "").strip().lower():
        _LAST_GITHUB_ERROR = "BACKUP_GITHUB_REPO is the same as the PUBLIC website repo — refused"
        return False
    if not (REQUESTS_AVAILABLE and GITHUB_TOKEN):
        _LAST_GITHUB_ERROR = "GITHUB_TOKEN is not set in Railway"
        return False
    try:
        resp = requests.get(
            f"https://api.github.com/repos/{repo}",
            headers={"Authorization": f"token {GITHUB_TOKEN}", "Accept": "application/vnd.github+json"},
            timeout=10,
        )
    except Exception as e:
        _LAST_GITHUB_ERROR = f"couldn't check the repo: {e}"
        return False
    if resp.status_code != 200:
        _LAST_GITHUB_ERROR = {
            401: "GitHub said 401: token is wrong or expired",
            404: f"GitHub said 404: repo {repo} not found, or the token can't see it",
        }.get(resp.status_code, f"GitHub said {resp.status_code} when checking the repo")
        return False
    if resp.json().get("private") is not True:
        _LAST_GITHUB_ERROR = f"{repo} is PUBLIC — refused to upload member data there. Make it private first."
        return False
    return True


def _snapshot_database_bytes() -> bytes:
    """A consistent copy of the live DB via SQLite's own backup API, instead
    of reading the file bytes while the bot might be mid-write (which can
    produce a half-written, unusable backup)."""
    import tempfile

    fd, tmp_path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        src = sqlite3.connect(DB_PATH)
        dst = sqlite3.connect(tmp_path)
        with dst:
            src.backup(dst)
        dst.close()
        src.close()
        with open(tmp_path, "rb") as f:
            return f.read()
    finally:
        os.remove(tmp_path)


def _longest_run(days: list[date]) -> int:
    best = run = 0
    prev = None
    for d in sorted(set(days)):
        run = run + 1 if prev and (d - prev).days == 1 else 1
        best = max(best, run)
        prev = d
    return best


def impact_stats() -> dict:
    """Whole-community numbers for /impact (Husain's CV / reports).
    Aggregates only — no names leave this function."""
    today = local_today()
    conn = db()
    p = {"since": "2000-01-01"}
    users = conn.execute("SELECT batch, COUNT(*) AS n FROM users GROUP BY batch ORDER BY batch").fetchall()
    per_user = conn.execute(
        _EFFECTIVE_CTE + "SELECT user_id, SUM(minutes) AS m, COUNT(*) AS days FROM daily_effective GROUP BY user_id", p
    ).fetchall()
    per_day = conn.execute(
        _EFFECTIVE_CTE + "SELECT session_date, SUM(minutes) AS m FROM daily_effective GROUP BY session_date", p
    ).fetchall()
    user_days = conn.execute(
        _EFFECTIVE_CTE + "SELECT user_id, session_date FROM daily_effective WHERE minutes > 0", p
    ).fetchall()
    entries = conn.execute("SELECT COUNT(*) AS n FROM sessions").fetchone()["n"]
    shots = conn.execute("SELECT COUNT(*) AS n FROM screenshots").fetchone()["n"]

    def active_since(days):
        return conn.execute(
            "SELECT COUNT(DISTINCT user_id) AS n FROM sessions WHERE session_date >= ?",
            ((today - timedelta(days=days - 1)).isoformat(),),
        ).fetchone()["n"]

    active7, active30 = active_since(7), active_since(30)
    weeks_of_fame = conn.execute("SELECT COUNT(*) AS n FROM hall_of_fame").fetchone()["n"]
    conn.close()

    total_min = sum(r["m"] or 0 for r in per_user)
    weeks: dict[date, int] = {}
    months: dict[str, int] = {}
    best_day = None
    for r in per_day:
        d = date.fromisoformat(r["session_date"])
        m = r["m"] or 0
        weeks[week_start_for(d)] = weeks.get(week_start_for(d), 0) + m
        months[r["session_date"][:7]] = months.get(r["session_date"][:7], 0) + m
        if best_day is None or m > best_day[1]:
            best_day = (d, m)
    best_week = max(weeks.items(), key=lambda kv: kv[1]) if weeks else None
    best_month = max(months.items(), key=lambda kv: kv[1]) if months else None

    by_user: dict[int, list[date]] = {}
    for r in user_days:
        by_user.setdefault(r["user_id"], []).append(date.fromisoformat(r["session_date"]))
    longest_streak = max((_longest_run(ds) for ds in by_user.values()), default=0)

    levels: dict[str, int] = {}
    for r in per_user:
        title = level_title_for(level_for_total(r["m"] or 0))
        levels[title] = levels.get(title, 0) + 1

    try:
        host = json.loads(get_setting("autohost_stats") or "{}")
    except ValueError:
        host = {}
    first_day = min((date.fromisoformat(r["session_date"]) for r in per_day), default=None)
    return {
        "registered": sum(r["n"] for r in users),
        "per_batch": [(r["batch"], r["n"]) for r in users],
        "loggers": sum(1 for r in per_user if (r["m"] or 0) > 0),
        "total_minutes": total_min,
        "entries": entries,
        "screenshots": shots,
        "active7": active7,
        "active30": active30,
        "best_day": best_day,
        "best_week": best_week,
        "best_month": best_month,
        "longest_streak": longest_streak,
        "levels": levels,
        "weeks_of_fame": weeks_of_fame,
        "first_day": first_day,
        "launch": LAUNCH_DATE or (first_day.isoformat() if first_day else ""),
        "host": host,
    }


def _hrs(minutes: int) -> str:
    return f"{minutes / 60:,.0f}" if minutes >= 600 else f"{minutes / 60:,.1f}"


def impact_text(st: dict) -> str:
    lines = ["📈 <b>أثر غابة الطب</b>", ""]
    lines.append(f"👥 المسجلين: <b>{st['registered']}</b>  (سجّلوا مذاكرة: {st['loggers']})")
    if st["per_batch"]:
        lines.append("   " + " · ".join(f"{b}: {n}" for b, n in st["per_batch"]))
    lines.append(f"⏱️ مجموع ساعات المذاكرة: <b>{_hrs(st['total_minutes'])}</b> ساعة")
    lines.append(f"🧾 تسجيلات: {st['entries']}  (منها صور مقروءة: {st['screenshots']})")
    lines.append(f"🔥 نشطين آخر ٧ أيام: {st['active7']} · آخر ٣٠ يوم: {st['active30']}")
    if st["best_day"]:
        d, m = st["best_day"]
        lines.append(f"🏆 أعلى يوم: {d.isoformat()} — {_hrs(m)} ساعة")
    if st["best_week"]:
        w, m = st["best_week"]
        lines.append(f"🏆 أعلى أسبوع: يبدأ {w.isoformat()} — {_hrs(m)} ساعة")
    if st["best_month"]:
        mo, m = st["best_month"]
        lines.append(f"🏆 أعلى شهر: {mo} — {_hrs(m)} ساعة")
    lines.append(f"📅 أطول سلسلة أيام متتالية: {st['longest_streak']} يوم")
    if st["levels"]:
        order = [t for _, t in LEVEL_TITLES]
        lines.append("🎖️ المستويات: " + " · ".join(f"{t} {st['levels'][t]}" for t in order if t in st["levels"]))
    lines.append(f"🏅 أسابيع في لوحة الشرف: {st['weeks_of_fame']}")
    h = st["host"]
    if h:
        lines.append("")
        lines.append(f"🤝 الغرف التلقائية (منذ {h.get('since', '?')}):")
        lines.append(
            f"   غرف نزلت: {h.get('rooms_posted', 0)} · جلسات بدأت: {h.get('sessions_started', 0)}"
            f" · مشاركين: {h.get('participants', 0)} · ساعات المشاركين: {_hrs(int(h.get('participant_minutes', 0)))}"
        )
    lines.append("")
    lines.append("📝 <b>CV line</b> (English):")
    since = st["launch"] or "launch"
    lines.append(
        f"<code>Founded and built a study-tracking platform used by {st['registered']} KAU medical students "
        f"across {len(st['per_batch'])} batches, logging {_hrs(st['total_minutes'])} study hours since {since}.</code>"
    )
    return "\n".join(lines)


async def cmd_impact(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/impact — manager-only, private chat. Whole-community totals for
    reports / Husain's CV. Aggregates only, no names."""
    user = update.effective_user
    if MANAGER_IDS and user.id not in MANAGER_IDS:
        await update.message.reply_text("هذا الأمر مخصص للمنظّمين فقط.")
        return
    if update.effective_chat.type != "private":
        await update.message.reply_text("أرسل /impact للبوت بالخاص.")
        return
    st = await asyncio.to_thread(impact_stats)
    await update.message.reply_text(impact_text(st), parse_mode="HTML")


async def cmd_backupnow(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/backupnow — manager-only, private chat. Runs the daily backup right
    away and says whether it worked (and why not), so the private-repo
    setup can be checked without waiting for 04:00."""
    user = update.effective_user
    if MANAGER_IDS and user.id not in MANAGER_IDS:
        await update.message.reply_text("هذا الأمر مخصص للمنظّمين فقط.")
        return
    if update.effective_chat.type != "private":
        await update.message.reply_text("أرسل /backupnow للبوت بالخاص.")
        return
    await update.message.reply_text("⏳ جاري أخذ نسخة احتياطية...")
    ok = await asyncio.to_thread(backup_database_to_github)
    if ok:
        await update.message.reply_text(
            f"✅ تمت النسخة الاحتياطية بنجاح إلى {BACKUP_GITHUB_REPO}\n"
            "والنسخة التلقائية تشتغل كل يوم الساعة ٤ الفجر."
        )
    else:
        await update.message.reply_text(f"❌ ما نجحت النسخة الاحتياطية.\nالسبب: {_LAST_GITHUB_ERROR or 'unknown'}")


async def job_backup_database(context: ContextTypes.DEFAULT_TYPE):
    # In a thread so the slow GitHub upload doesn't freeze the bot.
    await asyncio.to_thread(backup_database_to_github)


def daily_total_all() -> int:
    today_str = local_today().isoformat()
    conn = db()
    row = conn.execute(
        _EFFECTIVE_CTE + "SELECT COALESCE(SUM(minutes),0) AS m FROM daily_effective",
        {"since": today_str},
    ).fetchone()
    conn.close()
    return row["m"]


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------


def default_display_name(user) -> str:
    """Leaderboards show Telegram @usernames, not real names — a deliberate
    privacy/tone choice, not a fallback. Only when someone has no public
    Telegram username do we fall back to their Telegram first name, and
    even then /setname lets them pick a handle-style name instead."""
    if user.username:
        return f"@{user.username}"
    return user.first_name


async def cmd_register(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/register Med25"""
    args = context.args
    user = update.effective_user
    if not args or args[0] not in VALID_BATCHES:
        await update.message.reply_text(
            "استخدم: /register Med25\n"
            f"الدفعات المتاحة: {', '.join(VALID_BATCHES)}"
        )
        return
    batch = args[0]
    is_founder = register_user(user.id, default_display_name(user), batch)
    founder_line = (
        f"\n🏅 أنت من أوائل روّاد {batch} — راح يظهر وسمك دايمًا!"
        if is_founder
        else ""
    )
    # Each on its own line, with an LRM before the @handle, so Telegram's
    # Arabic (RTL) rendering doesn't flip the @ to the wrong side of the
    # username — putting an LTR token mid-sentence in RTL text does that.
    await update.message.reply_text(
        f"✅ تم تسجيلك يا {user.first_name} ضمن دفعة {batch}!{founder_line}\n\n"
        f"📛 بالمتصدرين بيظهر اسمك كذا: \u200e{default_display_name(user)}\n"
        "تبي تغيّره لأي اسم ثاني؟ أرسل: /setname الاسم_الي_تبيه"
    )


async def cmd_setname(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Overrides the leaderboard name — mainly for people with no Telegram
    @username, or who want a different handle shown than their real one."""
    args = context.args
    user = update.effective_user
    if not get_user(user.id):
        await update.message.reply_text("سجّل نفسك أولًا بالأمر: /register Med25")
        return
    if not args:
        await update.message.reply_text("استخدم: /setname اليوزرنيم أو اللقب الي تبيه يظهر بالمتصدرين")
        return
    name = " ".join(args)
    set_display_name(user.id, name)
    await update.message.reply_text(f"✅ تم تحديث اسمك بالمتصدرين إلى: {name}")


async def cmd_setcollegehours(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/setcollegehours Sunday 08:00 14:00 — manager-only. Sets a
    recurring weekly window to exclude from that weekday's study
    schedule, since class timetables repeat by weekday rather than
    changing daily. /setcollegehours Sunday off clears a day."""
    user = update.effective_user
    if MANAGER_IDS and user.id not in MANAGER_IDS:
        await update.message.reply_text("هذا الأمر مخصص للمنظّمين فقط.")
        return
    args = context.args
    if len(args) < 2:
        await update.message.reply_text(
            "استخدم: /setcollegehours Sunday 08:00 14:00\n"
            "أو: /setcollegehours Sunday off  (لإلغاء يوم معيّن)\n"
            "الأيام: Sunday Monday Tuesday Wednesday Thursday Friday Saturday"
        )
        return
    day_name = args[0].lower()
    if day_name not in WEEKDAY_NAMES:
        await update.message.reply_text("اسم اليوم غلط. استخدم: Sunday, Monday, ... Saturday")
        return
    weekday = WEEKDAY_NAMES[day_name]
    day_ar = WEEKDAY_NAMES_AR[weekday]

    if args[1].lower() == "off":
        set_college_hours(weekday, None, None)
        await update.message.reply_text(f"✅ شيلنا استثناء الكلية ليوم {day_ar}.")
        return

    if len(args) != 3:
        await update.message.reply_text("استخدم: /setcollegehours Sunday 08:00 14:00")
        return
    start, end = args[1], args[2]
    try:
        sh, sm = map(int, start.split(":"))
        eh, em = map(int, end.split(":"))
        assert 0 <= sh < 24 and 0 <= sm < 60 and 0 <= eh < 24 and 0 <= em < 60
    except Exception:
        await update.message.reply_text("صيغة الوقت غلط. استخدم HH:MM مثل 08:00")
        return

    set_college_hours(weekday, start, end)
    await update.message.reply_text(
        f"✅ من الحين، جدول يوم {day_ar} بيتجنّب فترة الكلية من {start} إلى {end} تلقائيًا كل أسبوع."
    )


DONE_KEYWORDS = {"تم", "تمت", "خلص", "خلصت", "done", "Done", "DONE"}


def _save_schedule_state(sched: dict):
    """Persists the schedule state to the database — bot_data alone is
    in-memory only and gets wiped on every redeploy. Given how often this
    bot has redeployed, relying on memory for this silently breaks 'تم',
    link-detection, and /nextsession after any restart without any error
    showing anywhere — this is what actually makes those survive one."""
    try:
        serializable = {
            "date": sched["date"],
            "blocks": [[s.isoformat(), e.isoformat()] for s, e in sched["blocks"]],
            "gap_labels": {str(k): v for k, v in sched.get("gap_labels", {}).items()},
            "pinged": list(sched.get("pinged", set())),
            "done": list(sched.get("done", set())),
            "link_sent": list(sched.get("link_sent", set())),
            "rooms": sched.get("rooms", {}),
        }
        set_setting("today_schedule_state", json.dumps(serializable, ensure_ascii=False))
    except Exception:
        logger.exception("Failed to persist today's schedule state")


def _load_schedule_state() -> dict | None:
    raw = get_setting("today_schedule_state")
    if not raw:
        return None
    try:
        data = json.loads(raw)
        blocks = [(datetime.fromisoformat(s), datetime.fromisoformat(e)) for s, e in data["blocks"]]
        return {
            "date": data["date"],
            "blocks": blocks,
            "gap_labels": {int(k): v for k, v in data.get("gap_labels", {}).items()},
            "pinged": set(data.get("pinged", [])),
            "done": set(data.get("done", [])),
            "link_sent": set(data.get("link_sent", [])),
            "rooms": data.get("rooms", {}),
        }
    except Exception:
        logger.exception("Failed to load persisted schedule state")
        return None


def _get_today_schedule(context) -> dict | None:
    """Prefers the fast in-memory cache, but transparently falls back to
    the database if the process restarted since the schedule was last
    touched — the whole point of this being persisted at all."""
    sched = context.application.bot_data.get("today_schedule")
    if sched and sched.get("date") == local_today().isoformat():
        return sched
    loaded = _load_schedule_state()
    if loaded and loaded["date"] == local_today().isoformat():
        context.application.bot_data["today_schedule"] = loaded
        return loaded
    return None


def _get_pinned_schedule_message_id(context):
    msg_id = context.application.bot_data.get("pinned_schedule_message_id")
    if msg_id:
        return msg_id
    stored = get_setting("pinned_schedule_message_id")
    if stored:
        msg_id = int(stored)
        context.application.bot_data["pinned_schedule_message_id"] = msg_id
        return msg_id
    return None


def _set_pinned_schedule_message_id(context, msg_id: int):
    context.application.bot_data["pinned_schedule_message_id"] = msg_id
    set_setting("pinned_schedule_message_id", str(msg_id))


async def _refresh_pinned_schedule(context):
    """Re-renders and re-saves the pinned schedule message in place —
    shared by the manual 'تم' handler and the automatic link-based
    completion job below, so both stay in sync the same way."""
    sched = _get_today_schedule(context)
    msg_id = _get_pinned_schedule_message_id(context)
    if not sched or not msg_id or not GROUP_CHAT_ID:
        return
    try:
        await context.bot.edit_message_text(
            chat_id=GROUP_CHAT_ID,
            message_id=msg_id,
            text=render_schedule_message(sched),
            parse_mode="HTML",
        )
    except Exception:
        logger.exception("Failed to edit the pinned schedule message")


async def handle_session_done(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """A manager typing 'تم' (or a few variants) in the sessions topic
    manually marks the most recently started, not-yet-completed study
    block as done. Manager-only, sessions topic only. This is the manual
    path — see job_auto_complete_sessions below for the automatic one."""
    user = update.effective_user
    if not update.message or not update.message.text:
        return
    if MANAGER_IDS and user.id not in MANAGER_IDS:
        return
    # Tolerant of trailing punctuation/emoji ("Done!", "تم ✅") — still
    # requires the keyword to be the whole message, not buried in a
    # sentence, so it can't misfire on unrelated chat.
    cleaned = update.message.text.strip().rstrip("!.؟? \t").strip("✅👍🔥🌲 ")
    if cleaned not in DONE_KEYWORDS:
        return
    if TOPIC_SESSIONS_ID and str(getattr(update.message, "message_thread_id", "")) != str(TOPIC_SESSIONS_ID):
        return

    sched = _get_today_schedule(context)
    if not sched:
        return

    now = local_now()
    done_set = sched.setdefault("done", set())
    candidates = [
        (start, end) for start, end in sched["blocks"]
        if start <= now and start.isoformat() not in done_set
    ]
    if not candidates:
        return
    start, end = max(candidates, key=lambda b: b[0])
    done_set.add(start.isoformat())
    _save_schedule_state(sched)
    await _refresh_pinned_schedule(context)


async def handle_suggestion_cooldown(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Enforces a per-user cooldown in the suggestions topic specifically
    — Telegram's own Slow Mode only applies group-wide (confirmed: this
    is an open feature request on Telegram's own tracker, not something
    that exists yet), so this is the bot doing it manually for just this
    one topic. A rapid-fire second message within the cooldown window
    gets deleted (requires the bot to have 'Delete Messages' admin
    rights) rather than just warned about, so the topic actually stays
    readable instead of filling with spam."""
    if not TOPIC_SUGGESTIONS_ID or not update.message:
        return
    if str(getattr(update.message, "message_thread_id", "")) != str(TOPIC_SUGGESTIONS_ID):
        return

    user = update.effective_user
    conn = db()
    row = conn.execute(
        "SELECT last_posted_at FROM suggestion_cooldowns WHERE user_id=?", (user.id,)
    ).fetchone()
    now = datetime.utcnow()
    if row:
        elapsed = (now - datetime.fromisoformat(row["last_posted_at"])).total_seconds()
        if elapsed < SUGGESTION_COOLDOWN_SECONDS:
            try:
                await update.message.delete()
                wait = int(SUGGESTION_COOLDOWN_SECONDS - elapsed)
                warning = await context.bot.send_message(
                    chat_id=update.effective_chat.id,
                    text=f"⏳ تمهّل شوي — تقدر ترسل اقتراح ثاني بعد {wait} ثانية.",
                    message_thread_id=update.message.message_thread_id,
                )
                # Auto-cleanup: delete the warning itself shortly after,
                # so the topic doesn't fill up with bot nag messages.
                context.job_queue.run_once(
                    lambda ctx: ctx.bot.delete_message(chat_id=warning.chat_id, message_id=warning.message_id),
                    when=8,
                )
            except Exception:
                logger.info("Could not enforce suggestion cooldown (check bot delete permission)")
            conn.close()
            return

    conn.execute(
        "INSERT INTO suggestion_cooldowns (user_id, last_posted_at) VALUES (?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET last_posted_at=excluded.last_posted_at",
        (user.id, now.isoformat()),
    )
    conn.commit()
    conn.close()


_URL_PATTERN = re.compile(r"https?://\S+")


async def handle_session_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """A manager posting any link in the sessions topic, during a
    currently-active block's time window, marks that block as
    'link_sent' — the signal job_auto_complete_sessions uses below to
    auto-checkmark it once the block's time ends, without anyone having
    to type 'تم' manually. If a link went out, someone almost certainly
    joined; no need to make an admin confirm that by hand too."""
    user = update.effective_user
    if not update.message or not update.message.text:
        return
    if MANAGER_IDS and user.id not in MANAGER_IDS:
        return
    if not _URL_PATTERN.search(update.message.text):
        return
    if TOPIC_SESSIONS_ID and str(getattr(update.message, "message_thread_id", "")) != str(TOPIC_SESSIONS_ID):
        return

    sched = _get_today_schedule(context)
    if not sched:
        return

    now = local_now()
    active = next((b for b in sched["blocks"] if b[0] <= now < b[1]), None)
    if not active:
        return
    sched.setdefault("link_sent", set()).add(active[0].isoformat())
    _save_schedule_state(sched)


async def job_auto_complete_sessions(context: ContextTypes.DEFAULT_TYPE):
    """Runs every 5 minutes alongside the ping job: any block whose time
    just ended, that had a link sent during it, and isn't already marked
    done, gets auto-checkmarked — no manual 'تم' needed for the common
    case where a link genuinely went out."""
    sched = _get_today_schedule(context)
    if not sched:
        return
    now = local_now()
    link_sent = sched.get("link_sent", set())
    done_set = sched.setdefault("done", set())
    changed = False
    for start, end in sched["blocks"]:
        key = start.isoformat()
        if end <= now < end + timedelta(minutes=5) and key in link_sent and key not in done_set:
            done_set.add(key)
            changed = True
    if changed:
        _save_schedule_state(sched)
        await _refresh_pinned_schedule(context)


async def cmd_checkschedule(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/checkschedule — identical to /testschedule, under a different name.
    Exists purely as a deployment diagnostic: if this shows the new
    labeled/spaced format while /testschedule still doesn't, that proves
    the new code IS live and something specific to the old command/old
    cached message is the problem — not a stuck deployment."""
    await cmd_testschedule(update, context)


async def cmd_postscheduletoday(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/postscheduletoday — manager-only. Triggers today's REAL schedule
    post right now, instead of waiting for tomorrow's automatic 00:05
    run. Respects the same enabled/paused toggle as the automatic post —
    if posting is still paused, this safely goes to managers privately
    instead of the group, same as always."""
    user = update.effective_user
    if MANAGER_IDS and user.id not in MANAGER_IDS:
        await update.message.reply_text("هذا الأمر مخصص للمنظّمين فقط.")
        return
    await job_post_daily_schedule(context)
    if get_setting("schedule_posting_enabled", "false") == "true":
        await update.message.reply_text("✅ تم نشر جدول اليوم بالقروب فعليًا.")
    else:
        await update.message.reply_text(
            "📩 النشر بالقروب موقوف حاليًا، فبعثت الجدول لكم خاص بدالها. "
            "فعّل النشر بـ /enablescheduleposts إذا تبيه ينزل بالقروب."
        )


async def cmd_enablescheduleposts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/enablescheduleposts — manager-only. Turns ON real group posting
    for the daily schedule (both the morning post and the per-block
    pings). Off by default — see job_post_daily_schedule."""
    user = update.effective_user
    if MANAGER_IDS and user.id not in MANAGER_IDS:
        await update.message.reply_text("هذا الأمر مخصص للمنظّمين فقط.")
        return
    set_setting("schedule_posting_enabled", "true")
    await update.message.reply_text(
        "✅ تفعّل نشر الجدول بالقروب. من أول جدول جاي (يدوي أو تلقائي)، بينشر بالقروب مباشرة."
    )


async def cmd_pausescheduleposts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/pausescheduleposts — manager-only. Puts group posting back to
    private-only mode, in case something needs re-testing later."""
    user = update.effective_user
    if MANAGER_IDS and user.id not in MANAGER_IDS:
        await update.message.reply_text("هذا الأمر مخصص للمنظّمين فقط.")
        return
    set_setting("schedule_posting_enabled", "false")
    await update.message.reply_text("⏸️ تم إيقاف نشر الجدول بالقروب مؤقتًا — بيرجع يوصلكم خاص بس.")


async def cmd_testschedule(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/testschedule [tomorrow|YYYY-MM-DD] — manager-only PRIVATE preview
    of a day's schedule, defaulting to today. Deliberately does NOT post
    to the group or touch the pinned message — with 100+ real members
    now, a test command that posts publicly is a real risk, not just a
    formatting inconvenience. This only replies to whoever ran the
    command, in whatever chat they ran it in."""
    user = update.effective_user
    if MANAGER_IDS and user.id not in MANAGER_IDS:
        await update.message.reply_text("هذا الأمر مخصص للمنظّمين فقط.")
        return

    target = local_today()
    arg_label = "اليوم"
    if context.args:
        arg = context.args[0].strip().lower()
        if arg in ("tomorrow", "غدا", "غدًا", "بكرة", "بكره"):
            target = target + timedelta(days=1)
            arg_label = "بكرة"
        else:
            try:
                target = date.fromisoformat(arg)
                arg_label = target.isoformat()
            except ValueError:
                await update.message.reply_text(
                    "استخدم: /testschedule أو /testschedule tomorrow أو /testschedule 2026-10-05"
                )
                return

    blocks, gap_labels = build_study_schedule(target)
    if not blocks:
        await update.message.reply_text(f"ما طلع جدول ليوم {arg_label} (تحقق من API أوقات الصلاة أو السجل).")
        return
    preview_sched = {"date": target.isoformat(), "blocks": blocks, "gap_labels": gap_labels, "done": set()}
    await update.message.reply_text(
        f"👁️ معاينة خاصة ليوم {arg_label} — ما انبعث بالقروب:\n\n" + render_schedule_message(preview_sched),
        parse_mode="HTML",
    )


async def cmd_setschedule(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/setschedule 13:00 22:00 — restricted to managers"""
    user = update.effective_user
    if MANAGER_IDS and user.id not in MANAGER_IDS:
        await update.message.reply_text("هذا الأمر مخصص لمنظّمي الجدول فقط.")
        return
    args = context.args
    if len(args) != 2:
        await update.message.reply_text("استخدم: /setschedule 13:00 22:00")
        return
    start, end = args
    text = f"📅 جدول اليوم:\n⏰ من {start} إلى {end}\nيلا بينا نزرع! 🌱"
    if GROUP_CHAT_ID:
        msg = await context.bot.send_message(chat_id=GROUP_CHAT_ID, text=text, **_topic_kwargs(TOPIC_SESSIONS_ID))
        try:
            await context.bot.pin_chat_message(chat_id=GROUP_CHAT_ID, message_id=msg.message_id)
        except Exception:
            pass
    else:
        await update.message.reply_text(text)


async def cmd_exammode(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/exammode on|off — managers only. Softens the vibe during exam weeks:
    the website shows a banner and milestone posts pause their noise."""
    user = update.effective_user
    if MANAGER_IDS and user.id not in MANAGER_IDS:
        await update.message.reply_text("هذا الأمر مخصص لمنظّمي الجدول فقط.")
        return
    args = context.args
    if not args or args[0] not in ("on", "off"):
        await update.message.reply_text("استخدم: /exammode on أو /exammode off")
        return
    set_setting("exam_mode", args[0])
    if args[0] == "on":
        await update.message.reply_text(
            "📚 وضع الاختبارات مفعّل. خذوا وقتكم، والمذاكرة أهم من الترتيب هالفترة. بالتوفيق!"
        )
    else:
        await update.message.reply_text("✅ رجعنا للوضع العادي — يلا نكمل المنافسة!")


async def cmd_me(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/me — a shareable personal stat card, formatted to look good as a
    screenshot someone would actually want to post. Private-use friendly
    too, but the format is designed for sharing."""
    user = update.effective_user
    registered = get_user(user.id)
    if not registered:
        await update.message.reply_text("سجّل نفسك أولًا: /register Med25")
        return
    total = total_minutes(user.id)
    streak = display_streak(user.id)
    level = level_for_total(total)
    title = level_title_for(level)
    xp = total + streak * STREAK_XP_PER_DAY
    founder_line = " 🏅 رائد الغابة" if registered["founder"] else ""

    card = (
        f"🌲 بطاقة \u200e{registered['display_name']}{founder_line}\n\n"
        f"🏷️ {registered['batch']}\n"
        f"⭐ Lv{level} · {title}\n"
        f"⏱️ {total} دقيقة ({total // 60} ساعة)\n"
        f"🔥 ستريك: {streak} يوم\n"
        f"📊 XP: {xp}\n\n"
        "#غابة_الطب"
    )
    await update.message.reply_text(card)


# ---------------------------------------------------------------------------
# Shareable stat-card image (/mycard)
# ---------------------------------------------------------------------------


def _card_direction(text: str) -> str:
    """Which way a line should be laid out. Picked from the text's own
    content rather than assumed, since registered['display_name'] can be
    either an '@handle' (LTR, the default) or a free-form name someone
    picked via /setname (could be Arabic). Every OTHER string drawn on
    the card is written by us and is unambiguously one or the other."""
    return "rtl" if any("؀" <= ch <= "ۿ" for ch in text) else "ltr"


_CARD_FONT_CACHE: dict = {}


def _card_font(weight: str, size: int):
    key = (weight, size)
    if key not in _CARD_FONT_CACHE:
        filename = "Tajawal-Bold.ttf" if weight == "bold" else "Tajawal-Regular.ttf"
        # layout_engine=RAQM: real OpenType shaping (HarfBuzz) from the
        # font's GSUB table — see the CARD_IMAGE_AVAILABLE comment above
        # for why this replaced a manual arabic_reshaper/bidi pre-pass.
        _CARD_FONT_CACHE[key] = ImageFont.truetype(
            os.path.join(FONT_DIR, filename), size, layout_engine=ImageFont.Layout.RAQM
        )
    return _CARD_FONT_CACHE[key]


def _card_text(draw, xy, text: str, font, fill):
    draw.text(xy, text, font=font, fill=fill, anchor="mm", direction=_card_direction(text))


def _card_background(size: int = 1080):
    """Navy base + a few soft blurred color blobs, approximating the
    website's CSS radial-gradient glow (--accent/--accent-2/--accent-3)
    since PIL has no CSS gradients — same color stops, different tool."""
    bg = Image.new("RGB", (size, size), (20, 53, 80))  # --bg
    glow = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow)
    radius = int(size * 0.42)
    blobs = [
        (int(size * 0.15), int(size * 0.08), (255, 198, 92, 110)),  # --accent (amber)
        (int(size * 0.90), int(size * 0.12), (108, 192, 255, 110)),  # --accent-3 (blue)
        (int(size * 0.50), int(size * 0.98), (62, 238, 184, 90)),  # --accent-2 (teal)
    ]
    for cx, cy, color in blobs:
        gdraw.ellipse((cx - radius, cy - radius, cx + radius, cy + radius), fill=color)
    glow = glow.filter(ImageFilter.GaussianBlur(radius=size // 6))
    return Image.alpha_composite(bg.convert("RGBA"), glow).convert("RGB")


def _draw_tree(draw, cx: int, baseline: int, scale: float = 1.0):
    """A small stand-in for the 🌲 emoji used everywhere else in the bot's
    text messages — Tajawal (and every other font tried) has no emoji
    glyphs, so drawing the real emoji as PIL text renders a blank tofu
    box. Same three-canopy-blob motif as the website's forest SVG."""
    trunk_w, trunk_h = int(10 * scale), int(34 * scale)
    draw.rectangle(
        (cx - trunk_w // 2, baseline - trunk_h, cx + trunk_w // 2, baseline),
        fill=(92, 70, 50),
    )
    r = int(46 * scale)
    canopy_cy = baseline - trunk_h - int(r * 0.6)
    for (ox, oy), color in zip(
        [(0, 0), (-int(r * 0.55), int(r * 0.25)), (int(r * 0.55), int(r * 0.25))],
        [(227, 168, 59), (163, 201, 168), (127, 182, 140)],
    ):
        draw.ellipse(
            (cx + ox - r, canopy_cy + oy - r, cx + ox + r, canopy_cy + oy + r),
            fill=color,
        )


def _draw_mini_bars(draw, series: list[dict], x0: float, y0: float, width: float, height: float):
    """A small last-N-days bar chart, pure vector (no text/font risk)."""
    n = len(series)
    if n == 0:
        return
    gap = 6
    bar_w = (width - gap * (n - 1)) / n
    max_m = max((p["minutes"] for p in series), default=0) or 1
    for i, p in enumerate(series):
        bh = max(4, height * (p["minutes"] / max_m)) if p["minutes"] else 4
        x = x0 + i * (bar_w + gap)
        color = (62, 238, 184) if p["minutes"] else (50, 82, 108)
        draw.rounded_rectangle(
            (x, y0 + height - bh, x + bar_w, y0 + height),
            radius=min(4, bar_w / 2),
            fill=color,
        )


def generate_stat_card_image(user_id: int):
    """Renders /mycard's shareable PNG — the same stats /me already sends
    as text, but as an actual image sized for a Telegram/WhatsApp status
    or story, which a text message can't be. Reuses every existing stat
    helper (total_minutes, current_streak, level_for_total/level_title_for,
    daily_minutes_series) instead of recomputing anything. Returns None if
    the user isn't registered."""
    registered = get_user(user_id)
    if not registered:
        return None

    size = 1080
    cx = size // 2
    img = _card_background(size)
    draw = ImageDraw.Draw(img)

    _draw_tree(draw, cx, 190)
    _card_text(draw, (cx, 255), "غابة الطب", _card_font("bold", 56), (255, 198, 92))
    _card_text(draw, (cx, 310), "بطاقة إنجاز", _card_font("regular", 28), (195, 221, 240))

    _card_text(draw, (cx, 410), registered["display_name"], _card_font("bold", 46), (255, 250, 240))
    if registered["batch"]:
        _card_text(draw, (cx, 460), registered["batch"], _card_font("regular", 28), (195, 221, 240))
    if registered["founder"]:
        _card_text(draw, (cx, 500), "رائد الغابة", _card_font("regular", 26), (62, 238, 184))

    total = total_minutes(user_id)
    streak = display_streak(user_id)
    level = level_for_total(total)
    # level_title_for() returns an emoji-prefixed string ("💎 ماسي") meant
    # for Telegram text messages — Tajawal has no emoji glyphs (same issue
    # as the 🌲 tree above), so only the Arabic name part is drawn here.
    title = level_title_for(level).split(" ", 1)[-1]

    _card_text(draw, (cx, 610), str(total // 60), _card_font("bold", 140), (255, 198, 92))
    _card_text(draw, (cx, 700), "ساعة تركيز إجمالية", _card_font("regular", 32), (195, 221, 240))

    _card_text(draw, (cx, 770), f"Lv{level} · {title}", _card_font("bold", 36), (108, 192, 255))
    _card_text(draw, (cx, 815), f"ستريك {streak} يوم", _card_font("regular", 32), (255, 250, 240))

    series = daily_minutes_series(user_id, days=14)
    _draw_mini_bars(draw, series, x0=size * 0.12, y0=890, width=size * 0.76, height=100)
    _card_text(draw, (cx, 1010), "آخر 14 يوم", _card_font("regular", 24), (195, 221, 240))

    _card_text(draw, (cx, 1055), "#غابة_الطب", _card_font("regular", 24), (255, 198, 92))

    buf = BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf


async def cmd_mylink(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/mylink — sends the member their PRIVATE «تحليلاتي» link. Only works
    in a private chat, so a link is never posted where others can tap it.
    `/mylink جديد` (or `new`) replaces the link if it was shared by mistake."""
    user = update.effective_user
    if update.effective_chat.type != "private":
        await update.message.reply_text("🔒 رابط تحليلاتك خاص — أرسل /mylink للبوت بالخاص.")
        return
    if not get_user(user.id):
        await update.message.reply_text("سجّل نفسك أولًا: /register Med25")
        return
    renew = bool(context.args) and context.args[0].strip().lower() in ("جديد", "new")
    if renew:
        regenerate_analytics_token(user.id)
    link = analytics_link_for(user.id)
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("📊 افتح تحليلاتي", url=link)]])
    text = (
        ("🔄 سوّيت لك رابط جديد، والقديم ما عاد يشتغل.\n\n" if renew else "")
        + "📊 هذا رابط تحليلاتك الخاص — افتحه من الزر تحت.\n"
        "الموقع بيتذكرك على نفس الجهاز بعدها.\n\n"
        "🔒 لا تشاركه: اللي معه الرابط يشوف تحليلاتك.\n"
        "لو شاركته بالغلط أرسل: /mylink جديد"
    )
    await update.message.reply_text(text, reply_markup=keyboard)


async def cmd_mycard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/mycard — a shareable PNG version of /me, sized for posting to a
    status/story. A SEPARATE command rather than changing /me's existing
    (already-tested, already-shipped) text output — nothing about /me
    changes."""
    user = update.effective_user
    if not CARD_IMAGE_AVAILABLE:
        await update.message.reply_text("ميزة البطاقة غير متوفرة حاليًا على السيرفر.")
        return
    if not get_user(user.id):
        await update.message.reply_text("سجّل نفسك أولًا: /register Med25")
        return
    buf = generate_stat_card_image(user.id)
    await update.message.reply_photo(
        photo=buf,
        caption="🌲 بطاقتك جاهزة للمشاركة! شاركها بالستوري وتحدى أصحابك 💪\n#غابة_الطب",
    )


COMPARE_VERDICTS_AHEAD = [
    "شد حيلك، لسا فيه وقت تلحقه 💪",
    "لا تستسلم، الفجوة تقدر تردمها 🌱",
    "عندك شغل — يلا نشوفك تطلع فوق 🔥",
]
COMPARE_VERDICTS_BEHIND = [
    "انت قدامه حاليًا — خله يشوف غبارك 🌲",
    "واضح انك جاد — كمّل كذا 🚀",
    "الصدارة تناديك، لا توقف 🏆",
]
COMPARE_VERDICTS_TIE = [
    "متعادلين بالضبط — أي دقيقة زيادة تحسم 😏",
]


async def cmd_compare(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/compare <name> — friendly head-to-head stat comparison, meant to
    spark some light rivalry/banter rather than being a serious tool."""
    import random

    user = update.effective_user
    registered = get_user(user.id)
    if not registered:
        await update.message.reply_text("سجّل نفسك أولًا: /register Med25")
        return
    if not context.args:
        await update.message.reply_text("استخدم: /compare اسم_الشخص")
        return

    query = " ".join(context.args)
    matches = find_users_by_name(query)
    if not matches:
        await update.message.reply_text(f"ما لقيت أحد مسجّل باسم قريب من «{query}».")
        return
    if len(matches) > 1:
        names = "\n".join(f"- {m['display_name']}" for m in matches)
        await update.message.reply_text(f"لقيت أكثر من واحد يطابق:\n{names}\nحدد الاسم بالضبط.")
        return

    opponent_id = matches[0]["user_id"]
    opponent_name = matches[0]["display_name"]
    if opponent_id == user.id:
        await update.message.reply_text("ما تقدر تقارن نفسك بنفسك 😄")
        return

    my_total = total_minutes(user.id)
    their_total = total_minutes(opponent_id)
    diff = my_total - their_total

    if diff > 0:
        verdict = random.choice(COMPARE_VERDICTS_BEHIND)  # "behind" from THEIR perspective = I'm ahead
    elif diff < 0:
        verdict = random.choice(COMPARE_VERDICTS_AHEAD)
    else:
        verdict = random.choice(COMPARE_VERDICTS_TIE)

    await update.message.reply_text(
        f"⚔️ \u200e{registered['display_name']} VS \u200e{opponent_name}\n\n"
        f"أنت: {my_total} دقيقة\n"
        f"هو: {their_total} دقيقة\n"
        f"الفرق: {abs(diff)} دقيقة\n\n"
        f"{verdict}"
    )


MOTIVATE_LINES = [
    "الدماغ متعب؟ عادي، خذ ٥ دقايق واكمل — الاستمرارية أهم من الكمال 🌱",
    "كل دقيقة تسجّلها هنا شجرة إضافية بغابتك. ابنيها 🌲",
    "ما حد يتذكر الساعات اللي ذاكرتها السنة الجاية — بس النتيجة تتذكرها 📈",
    "لو تحس إنك متأخر عن غيرك، تذكر: أنت بس تنافس نسختك بالأمس 🔥",
    "استراحة قصيرة أحسن من استمرار مفروض عليك — ارجع لما تحس جاهز 🍃",
    "الفرق بين اللي يوصل واللي يتوقف؟ يوم زيادة واحد بس 💪",
]


async def cmd_motivate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/motivate — a quick, random motivational line. Low-effort,
    light-touch way to give people a reason to poke at the bot."""
    import random

    await update.message.reply_text(random.choice(MOTIVATE_LINES))


TREE_STAGES = [
    (1, "🌱", "بذرة لسا تبي تنبت"),
    (4, "🌿", "نبتة صغيرة بديت تكبر"),
    (8, "🌳", "شجرة متوسطة، واضح جهدك"),
    (13, "🌳🌿", "شجرة راسخة بفروع إضافية"),
    (19, "🌲🌳🌲", "غابة صغيرة بذاتها — مستوى أسطوري"),
]


async def cmd_mytree(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/mytree — a visual flourish tied directly to the forest branding;
    shows a growth-stage emoji based on level, nothing more serious than
    that, purely for fun/shareability."""
    user = update.effective_user
    registered = get_user(user.id)
    if not registered:
        await update.message.reply_text("سجّل نفسك أولًا: /register Med25")
        return
    total = total_minutes(user.id)
    level = level_for_total(total)
    stage_emoji, stage_desc = TREE_STAGES[0][1], TREE_STAGES[0][2]
    for threshold, emoji, desc in TREE_STAGES:
        if level >= threshold:
            stage_emoji, stage_desc = emoji, desc
    await update.message.reply_text(
        f"{stage_emoji}\n\n\u200e{registered['display_name']}\nLv{level} — {stage_desc}"
    )


async def cmd_coffee(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/coffee <name> — sends someone a small public encouragement,
    meant to build warmth between people rather than being about stats
    at all."""
    user = update.effective_user
    sender = get_user(user.id)
    if not sender:
        await update.message.reply_text("سجّل نفسك أولًا: /register Med25")
        return
    if not context.args:
        await update.message.reply_text("استخدم: /coffee اسم_الشخص")
        return
    query = " ".join(context.args)
    matches = find_users_by_name(query)
    if not matches:
        await update.message.reply_text(f"ما لقيت أحد مسجّل باسم قريب من «{query}».")
        return
    if len(matches) > 1:
        names = "\n".join(f"- {m['display_name']}" for m in matches)
        await update.message.reply_text(f"لقيت أكثر من واحد يطابق:\n{names}\nحدد الاسم بالضبط.")
        return
    target_name = matches[0]["display_name"]
    await update.message.reply_text(
        f"☕ \u200e{sender['display_name']} بعث قهوة معنوية لـ \u200e{target_name}!\n"
        "استمر، أنت أقرب من ما تتخيل 🌱"
    )


async def cmd_findpartner(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/findpartner رياضيات — finds someone else who logged the same tag
    recently. Prefers a same-batch match (same curriculum, most useful),
    but falls back to any batch rather than failing outright if nobody
    in-batch is currently active on that subject."""
    user = update.effective_user
    caller = get_user(user.id)
    if not caller:
        await update.message.reply_text("سجّل نفسك أولًا: /register Med25")
        return
    if not context.args:
        await update.message.reply_text("استخدم: /findpartner اسم المادة")
        return
    raw_tag = " ".join(context.args)
    # Match on the NORMALIZED tag (same lowercase+strip as log_session
    # applies at write time — see _normalize_tag) so "bio101" and "BIO101"
    # are treated as the same subject instead of silently never matching.
    # raw_tag (the user's original typing) is kept separately for display —
    # only the query side needs normalizing.
    tag = _normalize_tag(raw_tag)
    cutoff = (local_today() - timedelta(days=7)).isoformat()
    conn = db()

    row = conn.execute(
        """
        SELECT DISTINCT s.user_id, COALESCE(u.display_name, s.username) AS name, u.batch
        FROM sessions s
        LEFT JOIN users u ON u.user_id = s.user_id
        WHERE s.tag = ? AND s.session_date >= ? AND s.user_id != ? AND u.batch = ?
        LIMIT 1
        """,
        (tag, cutoff, user.id, caller["batch"]),
    ).fetchone()
    same_batch = row is not None

    if not row:
        row = conn.execute(
            """
            SELECT DISTINCT s.user_id, COALESCE(u.display_name, s.username) AS name, u.batch
            FROM sessions s
            LEFT JOIN users u ON u.user_id = s.user_id
            WHERE s.tag = ? AND s.session_date >= ? AND s.user_id != ?
            LIMIT 1
            """,
            (tag, cutoff, user.id),
        ).fetchone()
    conn.close()

    if not row:
        await update.message.reply_text(
            f"ما لقيت أحد يذاكر «{raw_tag}» هالأسبوع. جرب لاحقًا أو غيّر المادة."
        )
        return

    batch_note = "" if same_batch else f" (من {row['batch']}، مو نفس دفعتك)"
    await update.message.reply_text(
        f"🤝 لقيت لك رفيق مذاكرة لمادة «{raw_tag}»: \u200e{row['name']}{batch_note}\n"
        "راسله وابدأوا جلسة Plant Together!"
    )


async def cmd_log(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Manager-only manual correction: reply to the student's message with
    /log 90 to add/fix an entry. Regular logging is screenshot-only — see
    handle_photo below."""
    user = update.effective_user
    if not MANAGER_IDS or user.id not in MANAGER_IDS:
        await update.message.reply_text(
            "تسجيل الجلسات صار بالصورة فقط — صوّر شاشة اكتمال الجلسة في Forest وابعثها هنا 📸"
        )
        return
    if not update.message.reply_to_message:
        await update.message.reply_text("رد على رسالة الطالب بهذا الأمر: /log 90")
        return
    args = context.args
    if not args or not args[0].isdigit():
        await update.message.reply_text("استخدم: /log 90 (وأنت رادّ على رسالة الطالب)")
        return

    target = update.message.reply_to_message.from_user
    minutes = int(args[0])
    target_registered = get_user(target.id)
    if not target_registered:
        await update.message.reply_text("هذا الشخص ما سجّل نفسه بعد.")
        return

    log_session(target.id, target.username or target.full_name, minutes, "manager-correction")
    push_leaderboard_to_github()
    await broadcast_update()
    await update.message.reply_text(
        f"✅ تم تسجيل {minutes} دقيقة يدويًا لـ {target_registered['display_name']} (تصحيح من المنظم)."
    )


STRIKE_MESSAGES = {
    1: "⚠️ تنبيه لـ {name}: يرجى الانتباه خلال جلسات Plant Together — خروجك من الجلسة يفشّل الشجرة للجميع.",
    2: "⚠️⚠️ تنبيه ثانٍ لـ {name}: نفس الموضوع تكرر. يرجى الحرص أكثر بجلسات المذاكرة الجماعية.",
    3: "🚨 تنبيه أخير لـ {name}: هذا التنبيه الثالث. تكرار الموضوع راح يأثر على مشاركتك بالجلسات الجماعية.",
}


def find_users_by_name(name: str):
    """Case-insensitive partial match against EITHER registered
    display_name (Telegram) OR self-declared forest_username. The
    Forest-username match is honor-system only — nothing verifies it
    against Forest's actual data, since Forest has no public API at all.
    It's still useful: once someone self-declares it via /setforestname,
    an admin identifying them by their Forest name (e.g. from a
    screenshot) can resolve straight to their real Telegram account."""
    conn = db()
    name_clean = name.strip().lstrip("@").lower()
    rows = conn.execute(
        "SELECT user_id, display_name, forest_username FROM users "
        "WHERE LOWER(display_name) LIKE ? OR LOWER(COALESCE(forest_username, '')) LIKE ?",
        (f"%{name_clean}%", f"%{name_clean}%"),
    ).fetchall()
    conn.close()
    return rows


def set_forest_username(user_id: int, forest_username: str):
    conn = db()
    conn.execute("UPDATE users SET forest_username=? WHERE user_id=?", (forest_username, user_id))
    conn.commit()
    conn.close()


async def cmd_setforestname(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/setforestname <username> — self-service, any registered user can
    declare their own Forest app username. Purely self-reported — the
    bot has no way to verify this against Forest's actual data (no
    public API exists). Still useful: lets admins resolve a Forest
    username spotted in a screenshot back to the right Telegram account
    for things like /strike."""
    user = update.effective_user
    if not get_user(user.id):
        await update.message.reply_text("سجّل نفسك أولًا: /register Med25")
        return
    if not context.args:
        await update.message.reply_text("استخدم: /setforestname اسمك_بتطبيق_Forest")
        return
    forest_name = " ".join(context.args)
    set_forest_username(user.id, forest_name)
    await update.message.reply_text(
        f"✅ تم ربط يوزرنيم Forest «{forest_name}» بحسابك. "
        "ملاحظة: هذا بناءً على كلامك فقط — ما فيه طريقة نتأكد منه تقنيًا، بس يفيد لو احتجنا نربط اسمك بأي شي."
    )


def get_strike_count(user_id: int) -> int:
    conn = db()
    row = conn.execute("SELECT count FROM strikes WHERE user_id=?", (user_id,)).fetchone()
    conn.close()
    return row["count"] if row else 0


def add_strike(user_id: int) -> int:
    conn = db()
    conn.execute(
        "INSERT INTO strikes (user_id, count, last_strike_at) VALUES (?, 1, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET count = count + 1, last_strike_at = excluded.last_strike_at",
        (user_id, datetime.utcnow().isoformat()),
    )
    conn.commit()
    row = conn.execute("SELECT count FROM strikes WHERE user_id=?", (user_id,)).fetchone()
    conn.close()
    return row["count"]


async def cmd_strike(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/strike — manager-only. Two ways to target someone: reply to
    their message, OR type /strike <name> to look them up by their
    registered display_name (the bot has no connection to Forest's
    identities — this only works if the name you know happens to match
    what they registered under on Telegram). Strikes 1-3 post an
    escalating public warning in the sessions topic. Strike 4+
    deliberately does NOT auto-punish anyone — it alerts managers
    privately instead, so a human decides what happens next rather than
    the bot silently restricting someone based on one admin's account of
    what happened."""
    user = update.effective_user
    if not MANAGER_IDS or user.id not in MANAGER_IDS:
        await update.message.reply_text("هذا الأمر مخصص للمنظّمين فقط.")
        return

    target_id = None
    name = None

    if update.message.reply_to_message:
        t = update.message.reply_to_message.from_user
        target_id, name = t.id, t.first_name
    elif context.args:
        query = " ".join(context.args)
        matches = find_users_by_name(query)
        if not matches:
            await update.message.reply_text(
                f"ما لقيت أحد مسجّل باسم قريب من «{query}».\n"
                "البوت ما يعرف أسماء Forest — بس الاسم المسجّل بالبوت (يوزرنيم تيليجرام عادةً). "
                "تأكد إن الشخص مسجّل أصلًا (/register)، أو جرّب اسم ثاني، أو رد على رسالة له لو متوفرة."
            )
            return
        if len(matches) > 1:
            names = "\n".join(f"- {m['display_name']}" for m in matches)
            await update.message.reply_text(f"لقيت أكثر من واحد يطابق:\n{names}\nحدد الاسم بالضبط.")
            return
        target_id, name = matches[0]["user_id"], matches[0]["display_name"]
    else:
        await update.message.reply_text(
            "استخدم: رد على رسالة الشخص بـ /strike، أو اكتب /strike اسمه (لازم يكون مسجّل بالبوت)."
        )
        return

    count = add_strike(target_id)

    if count in STRIKE_MESSAGES:
        text = STRIKE_MESSAGES[count].format(name=name)
        if GROUP_CHAT_ID:
            await context.bot.send_message(chat_id=GROUP_CHAT_ID, text=text, **_topic_kwargs(TOPIC_SESSIONS_ID))
    elif count >= 4:
        for mid in MANAGER_IDS:
            try:
                await context.bot.send_message(
                    chat_id=mid,
                    text=(
                        f"🚨 {name} وصل {count} تنبيهات بجلسات Plant Together.\n"
                        "القرار يرجع لكم — البوت ما يقدر يقيّد أحد تلقائيًا."
                    ),
                )
            except Exception:
                logger.info(f"Could not DM strike alert to manager {mid}")

    await update.message.reply_text(f"✅ تم تسجيل تنبيه رقم {count} لـ {name}.")


async def cmd_blockmember(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/blockmember — manager-only, explicit real moderation action.
    Reply to someone's message, or type /blockmember <name> to resolve
    via display_name or self-declared forest_username. Mutes them group-
    wide using Telegram's own restriction API (can still read, can't
    send) — Telegram's Bot API doesn't support muting in just one topic,
    only the whole group. This is DELIBERATELY never automatic, even at
    high strike counts — always a conscious command a manager types."""
    user = update.effective_user
    if not MANAGER_IDS or user.id not in MANAGER_IDS:
        await update.message.reply_text("هذا الأمر مخصص للمنظّمين فقط.")
        return
    if not GROUP_CHAT_ID:
        await update.message.reply_text("ما فيه GROUP_CHAT_ID معرّف.")
        return

    target_id = None
    name = None
    if update.message.reply_to_message:
        t = update.message.reply_to_message.from_user
        target_id, name = t.id, t.first_name
    elif context.args:
        query = " ".join(context.args)
        matches = find_users_by_name(query)
        if not matches:
            await update.message.reply_text(f"ما لقيت أحد مسجّل باسم قريب من «{query}».")
            return
        if len(matches) > 1:
            names = "\n".join(f"- {m['display_name']}" for m in matches)
            await update.message.reply_text(f"لقيت أكثر من واحد يطابق:\n{names}\nحدد الاسم بالضبط.")
            return
        target_id, name = matches[0]["user_id"], matches[0]["display_name"]
    else:
        await update.message.reply_text("استخدم: رد على رسالة الشخص بـ /blockmember، أو اكتب /blockmember اسمه.")
        return

    try:
        from telegram import ChatPermissions
        await context.bot.restrict_chat_member(
            chat_id=GROUP_CHAT_ID,
            user_id=target_id,
            permissions=ChatPermissions(can_send_messages=False),
        )
        await update.message.reply_text(
            f"🔇 تم كتم {name} بالقروب كامل (ملاحظة: تيليجرام ما يدعم الكتم بروم واحد بس، يكتم بالقروب كله). "
            "يُرفع الكتم بالأمر /unblockmember."
        )
    except Exception:
        logger.exception("Failed to restrict chat member")
        await update.message.reply_text(
            "⚠️ ما قدرت أكتمه — تأكد إن البوت أدمن بالقروب وله صلاحية تقييد الأعضاء."
        )


async def cmd_unblockmember(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/unblockmember — manager-only. Reverses /blockmember."""
    user = update.effective_user
    if not MANAGER_IDS or user.id not in MANAGER_IDS:
        await update.message.reply_text("هذا الأمر مخصص للمنظّمين فقط.")
        return
    if not GROUP_CHAT_ID:
        await update.message.reply_text("ما فيه GROUP_CHAT_ID معرّف.")
        return

    target_id = None
    name = None
    if update.message.reply_to_message:
        t = update.message.reply_to_message.from_user
        target_id, name = t.id, t.first_name
    elif context.args:
        query = " ".join(context.args)
        matches = find_users_by_name(query)
        if not matches:
            await update.message.reply_text(f"ما لقيت أحد مسجّل باسم قريب من «{query}».")
            return
        if len(matches) > 1:
            names = "\n".join(f"- {m['display_name']}" for m in matches)
            await update.message.reply_text(f"لقيت أكثر من واحد يطابق:\n{names}\nحدد الاسم بالضبط.")
            return
        target_id, name = matches[0]["user_id"], matches[0]["display_name"]
    else:
        await update.message.reply_text("استخدم: رد على رسالة الشخص بـ /unblockmember، أو اكتب /unblockmember اسمه.")
        return

    try:
        from telegram import ChatPermissions
        await context.bot.restrict_chat_member(
            chat_id=GROUP_CHAT_ID,
            user_id=target_id,
            permissions=ChatPermissions(
                can_send_messages=True,
                can_send_audios=True,
                can_send_documents=True,
                can_send_photos=True,
                can_send_videos=True,
                can_send_video_notes=True,
                can_send_voice_notes=True,
                can_send_polls=True,
                can_send_other_messages=True,
                can_add_web_page_previews=True,
            ),
        )
        await update.message.reply_text(f"🔊 تم رفع الكتم عن {name}.")
    except Exception:
        logger.exception("Failed to unrestrict chat member")
        await update.message.reply_text("⚠️ ما قدرت أرفع الكتم.")


async def cmd_strikes(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/strikes — manager-only. Reply to someone's message, or type
    /strikes <name>, to check their current count without adding one."""
    user = update.effective_user
    if not MANAGER_IDS or user.id not in MANAGER_IDS:
        await update.message.reply_text("هذا الأمر مخصص للمنظّمين فقط.")
        return

    if update.message.reply_to_message:
        t = update.message.reply_to_message.from_user
        target_id, name = t.id, t.first_name
    elif context.args:
        query = " ".join(context.args)
        matches = find_users_by_name(query)
        if not matches:
            await update.message.reply_text(f"ما لقيت أحد مسجّل باسم قريب من «{query}».")
            return
        if len(matches) > 1:
            names = "\n".join(f"- {m['display_name']}" for m in matches)
            await update.message.reply_text(f"لقيت أكثر من واحد يطابق:\n{names}\nحدد الاسم بالضبط.")
            return
        target_id, name = matches[0]["user_id"], matches[0]["display_name"]
    else:
        await update.message.reply_text("رد على رسالة الشخص، أو اكتب /strikes اسمه.")
        return

    count = get_strike_count(target_id)
    await update.message.reply_text(f"📋 {name}: {count} تنبيه/تنبيهات مسجّلة.")


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    total = total_minutes(user.id)
    streak = display_streak(user.id)
    level = level_for_total(total)
    title = level_title_for(level)
    remaining = minutes_for_next_level(total)
    xp = total + streak * STREAK_XP_PER_DAY

    # Gap to this week's #1 — a concrete number to chase is usually more
    # motivating than an abstract rank number.
    week_start = week_start_for(local_today())
    week_rows = leaderboard(week_start, limit=1000)
    gap_line = ""
    if week_rows:
        top_total = week_rows[0]["total"]
        my_week_total = next((r["total"] for r in week_rows if r["user_id"] == user.id), 0)
        if my_week_total >= top_total and my_week_total > 0:
            gap_line = "\n👑 أنت الأول هالأسبوع — حافظ عليها!"
        elif top_total > 0:
            gap_line = f"\n🎯 تبعد {top_total - my_week_total} دقيقة عن المركز الأول هالأسبوع"

    # Same idea but for TODAY specifically — only shown when genuinely
    # close (<30 min), so it doesn't nag everyone who's far behind.
    today_rows = daily_top_achievers(local_today(), limit=1000)
    daily_gap_line = ""
    if today_rows:
        today_top = today_rows[0]["total"]
        my_today = next((r["total"] for r in today_rows if r["user_id"] == user.id), 0)
        daily_gap = today_top - my_today
        if 0 < daily_gap <= 30:
            daily_gap_line = f"\n🔥 بس {daily_gap} دقيقة وتكون الأول اليوم!"

    stats_registered = get_user(user.id)
    stats_display_name = stats_registered["display_name"] if stats_registered else user.first_name
    await update.message.reply_text(
        f"📊 إحصائياتك يا {stats_display_name}:\n"
        f"— المستوى {level} · {title}\n"
        f"— الإجمالي: {total} دقيقة ({total // 60} ساعة) — {xp} XP\n"
        f"— التتابع الحالي: {streak} يوم\n"
        f"— باقي {remaining} دقيقة للمستوى {level + 1}!"
        f"{gap_line}"
        f"{daily_gap_line}"
    )


async def cmd_leaderboard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/leaderboard or /leaderboard Med25 for a single batch"""
    week_start = week_start_for(local_today())
    batch_filter = context.args[0] if context.args else None
    rows = leaderboard(week_start, batch=batch_filter)
    if not rows:
        await update.message.reply_text("لا توجد جلسات مسجّلة هذا الأسبوع بعد.")
        return
    medals = ["🥇", "🥈", "🥉"]
    title = f"🏆 ترتيب هذا الأسبوع"
    title += f" — {batch_filter}" if batch_filter else " (كل الدفعات)"
    lines = [title + "\n"]
    for i, r in enumerate(rows):
        prefix = medals[i] if i < 3 else f"{i+1}."
        batch_tag = f" [{r['batch']}]" if not batch_filter and r["batch"] else ""
        lines.append(f"{prefix} {r['name']}{batch_tag} — {r['total']} دقيقة")
    await update.message.reply_text("\n".join(lines))


async def check_and_announce_milestones(update, context, user):
    total = total_minutes(user.id)
    conn = db()
    for m in MILESTONES_MINUTES:
        if total >= m:
            already = conn.execute(
                "SELECT 1 FROM milestones_hit WHERE user_id=? AND milestone=?",
                (user.id, m),
            ).fetchone()
            if not already:
                conn.execute(
                    "INSERT INTO milestones_hit (user_id, milestone) VALUES (?, ?)",
                    (user.id, m),
                )
                conn.commit()
                if GROUP_CHAT_ID:
                    registered = get_user(user.id)
                    public_name = registered["display_name"] if registered else user.first_name
                    await context.bot.send_message(
                        chat_id=GROUP_CHAT_ID,
                        text=f"🎉 مبروك لـ \u200e{public_name}!\n{MILESTONE_LABELS[m]}",
                        **_topic_kwargs(TOPIC_ACHIEVEMENTS_ID),
                    )
    conn.close()


# ---------------------------------------------------------------------------
# Screenshot (OCR) handler
# ---------------------------------------------------------------------------


MONTH_ABBR = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
              "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def extract_time_window(text: str) -> str | None:
    """Pulls the 'HH:MM - HH:MM' clock range a completed Timeline entry
    always shows (e.g. '14:08 - 15:08'). This is what the content-based
    duplicate check keys on — unlike the full image hash, re-screenshotting
    the exact same real session always reproduces this same string,
    because it's part of the actual session content, not the screenshot's
    incidental chrome (status bar clock/battery, which changes every time
    a new screenshot is taken and is what let the raw-hash check get
    bypassed by repeatedly re-screenshotting one real session)."""
    import re

    match = re.search(r"(\d{1,2}:\d{2})\s*[-–—]\s*(\d{1,2}:\d{2})", text)
    if match:
        return f"{match.group(1)}-{match.group(2)}"
    return None


def is_time_window_used(user_id: int, time_window: str, logged_date: date) -> bool:
    conn = db()
    row = conn.execute(
        "SELECT 1 FROM session_time_windows WHERE user_id=? AND time_window=? AND logged_date=?",
        (user_id, time_window, logged_date.isoformat()),
    ).fetchone()
    conn.close()
    return row is not None


def mark_time_window_used(user_id: int, time_window: str, logged_date: date):
    conn = db()
    conn.execute(
        "INSERT OR IGNORE INTO session_time_windows (user_id, time_window, logged_date) VALUES (?, ?, ?)",
        (user_id, time_window, logged_date.isoformat()),
    )
    conn.commit()
    conn.close()


def extract_minutes_from_ocr(text: str) -> int | None:
    """Parses a single Timeline entry's duration. Priority matters here:
    Forest's own phrasing ('75-minute Apple Tree') is unambiguous, so it's
    checked first. The MM:SS pattern is checked last and deliberately NOT
    first, because a completed entry also shows a start-end clock range
    like '07:12 - 08:28' that would otherwise be misread as the duration."""
    import re

    match = re.search(r"(\d{1,3})[\s-]*minutes?\b", text, re.IGNORECASE)
    if match:
        return int(match.group(1))
    # A running/paused timer display, e.g. "90:00"
    match = re.search(r"\b(\d{1,3}):00\b", text)
    if match:
        return int(match.group(1))
    match = re.search(r"\b(\d{2,3})\b", text)
    if match:
        return int(match.group(1))
    return None


def is_daily_card_screenshot(text: str) -> bool:
    """True for Forest's 'Focus Statistics' daily-overview card (the one
    with a Share button and a stamped date like '09.27 2026'), as opposed
    to a single Timeline session entry."""
    import re

    t = text.lower()
    if "focused time" in t or "focus statistics" in t or "focus trend" in t:
        return True
    return bool(re.search(r"\d{2}\.\d{2}\s*20\d{2}", text))


MAX_DAILY_CARD_MINUTES = int(os.environ.get("MAX_DAILY_CARD_MINUTES", "960"))
# 960 = 16 hours. 1440 (the literal 24h max) is technically possible but
# not realistic — nobody genuinely focus-studies for 18-23 real hours in
# one day, so a reading that high is almost certainly a misread. 16 hours
# leaves real headroom for an extreme marathon day while still catching
# clearly-impossible numbers like 1380. Adjust via the env var if needed.


def extract_daily_card_minutes(text: str) -> int | None:
    """Parses totals like '1 hour 25 minutes' or '1.4 hours' off the daily card."""
    import re

    m = re.search(r"(\d+)\s*hours?\s+(\d+)\s*minutes?", text, re.IGNORECASE)
    if m:
        return int(m.group(1)) * 60 + int(m.group(2))
    m = re.search(r"(\d+(?:\.\d+)?)\s*hours?", text, re.IGNORECASE)
    if m:
        return round(float(m.group(1)) * 60)
    m = re.search(r"(\d{1,3})\s*minutes?", text, re.IGNORECASE)
    if m:
        return int(m.group(1))
    return None


_MONTH_NAMES = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


def extract_card_date(text: str) -> date | None:
    """Parses the daily card's stamped date. Unlike the Timeline heuristic
    below, this is precise enough to use as the actual session_date —
    which is what makes retroactive catch-up logging safe: the card names
    its own day, so the bot never has to assume 'today'.

    Forest shows the date in at least two different formats depending on
    the screen/version — '09.27 2026' (dotted numeric) on the Focus
    Statistics card, and 'Oct 2, 2026 (Today)' (month name) on the
    Overview screen — so both are tried."""
    import re

    m = re.search(r"(\d{2})\.(\d{2})\s*(20\d{2})", text)
    if m:
        month, day, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            return date(year, month, day)
        except ValueError:
            pass

    m = re.search(r"([A-Za-z]{3,9})\s+(\d{1,2}),?\s+(20\d{2})", text)
    if m:
        month = _MONTH_NAMES.get(m.group(1)[:3].lower())
        if month:
            try:
                return date(int(m.group(3)), month, int(m.group(2)))
            except ValueError:
                return None

    return None


def check_screenshot_date(text: str, today: date) -> str:
    """Weak heuristic, not proof: looks for today's day-of-month next to
    today's month abbreviation. Returns 'match', 'mismatch' (a different
    month abbreviation was found, suggesting an old/reused screenshot), or
    'unknown' (couldn't find a date at all — Forest's screen may not show
    one, so this never hard-blocks on its own)."""
    import re

    this_month = MONTH_ABBR[today.month - 1]
    day = str(today.day)
    if re.search(rf"{this_month}\D{{0,3}}{day}\b", text) or re.search(
        rf"\b{day}\D{{0,3}}{this_month}", text
    ):
        return "match"
    for abbr in MONTH_ABBR:
        if abbr != this_month and re.search(abbr, text):
            return "mismatch"
    return "unknown"


async def _ocr_and_prepare(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Downloads the photo, runs OCR + anti-cheat checks, and returns
    (minutes, image_hash, source, session_date) on success — source is
    'daily_card' for Forest's Focus Statistics screen (date-stamped, one
    per day, replaces that day's total — can be a PAST day, which is how
    catch-up logging works) or 'session' for a single Timeline entry
    (always logged under today). Sends an error reply and returns None on
    failure."""
    import hashlib

    if is_before_launch():
        await update.message.reply_text(
            f"📚 التسجيل الرسمي يبدأ {LAUNCH_DATE} — سجّل دفعتك الحين لأخذ وسم رائد الغابة 🏅، "
            "وارجع تصوّر جلساتك من يوم الإطلاق."
        )
        return None

    if not OCR_AVAILABLE:
        await update.message.reply_text(
            "قراءة الصور غير مفعّلة على هذا الخادم حاليًا — تواصل مع أحد المنظمين."
        )
        return None

    photo = update.message.photo[-1]
    file = await photo.get_file()
    buf = BytesIO()
    await file.download_to_memory(buf)
    raw = buf.getvalue()
    image_hash = hashlib.sha256(raw).hexdigest()

    if is_screenshot_used(image_hash):
        await update.message.reply_text(
            "⚠️ هذي الصورة مسجّلة من قبل — لازم صورة جديدة لكل تسجيل."
        )
        return None

    buf.seek(0)
    try:
        img = Image.open(buf)
        text = pytesseract.image_to_string(img)
    except Exception:
        # Logged server-side (visible in Railway's Deploy Logs) so a real
        # failure — e.g. the Tesseract engine missing — is distinguishable
        # from an actually blurry photo, instead of both looking identical
        # to the user.
        logger.exception("OCR failed while reading a submitted screenshot")
        await update.message.reply_text("ما قدرت أقرأ الصورة، صوّر شاشة أوضح وجرّب مرة ثانية.")
        return None

    today = local_today()

    if is_daily_card_screenshot(text):
        minutes = extract_daily_card_minutes(text)
        if minutes is None:
            await update.message.reply_text(
                "لقيت بطاقة الإحصائيات اليومية بس ما قدرت أقرأ الوقت الإجمالي بوضوح."
            )
            return None

        card_date = extract_card_date(text)
        if card_date is None:
            await update.message.reply_text(
                "ما قدرت أقرأ تاريخ البطاقة بوضوح. تأكد إن التاريخ أعلى البطاقة ظاهر بالصورة."
            )
            return None
        if card_date > today:
            await update.message.reply_text("⚠️ هذا تاريخ بالمستقبل! تأكد إنك صوّرت اليوم الصحيح.")
            return None
        if LAUNCH_DATE and card_date < date.fromisoformat(LAUNCH_DATE):
            await update.message.reply_text(
                f"⚠️ هذا التاريخ قبل بداية المسابقة الرسمية ({LAUNCH_DATE}) — ما يُحتسب."
            )
            return None
        if minutes > MAX_DAILY_CARD_MINUTES:
            # A day genuinely only has 1440 minutes — anything above that
            # is a misread (OCR grabbed the wrong number from the card),
            # not a real value. Reject rather than silently accepting an
            # impossible number that would show up publicly as a
            # "1,300-minute day," which is exactly what happened here.
            hours_cap = MAX_DAILY_CARD_MINUTES // 60
            await update.message.reply_text(
                f"⚠️ الرقم اللي قريته ({minutes} دقيقة) أكثر من {hours_cap} ساعة — رقم غير واقعي، على الأغلب قراءة غلط. "
                "صوّر البطاقة بوضوح أكثر وجرّب مرة ثانية. (لو فعلًا ذاكرت هالقدر، تواصل مع أحد الأدمنز)."
            )
            return None

        return minutes, image_hash, "daily_card", card_date

    minutes = extract_minutes_from_ocr(text)
    if minutes is None:
        await update.message.reply_text(
            "ما لقيت رقم واضح بالصورة. تأكد إن شاشة اكتمال الجلسة أو بطاقة اليوم كاملة وواضحة."
        )
        return None

    date_status = check_screenshot_date(text, today)
    if date_status == "mismatch":
        await update.message.reply_text(
            "⚠️ يبدو إن تاريخ الصورة مو تاريخ اليوم. جلسات Timeline تُسجَّل لليوم الحالي فقط — "
            "لو تبي تسجّل يوم فات، استخدم بطاقة ذاك اليوم من Overview بدالها."
        )
        return None

    time_window = extract_time_window(text)
    if time_window and is_time_window_used(user.id, time_window, today):
        await update.message.reply_text(
            f"⚠️ هذي الجلسة ({time_window}) مسجّلة عندك من قبل اليوم — ما تُحتسب مرتين، "
            "حتى لو صورتها من جديد."
        )
        return None

    return minutes, image_hash, "session", time_window


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user

    # Logging only happens in DM with the bot — keeps the group feed clean
    # (announcements, polls, milestones) instead of filling up with photo
    # confirmations. Redirect politely rather than silently ignoring it.
    if update.effective_chat.type != "private":
        bot_username = context.bot.username
        await update.message.reply_text(
            f"📩 سجّل من الخاص مع البوت مباشرة (@{bot_username})، مو هنا بالقروب — "
            "أبعث له الصورة هناك وبيردّ عليك."
        )
        return

    result = await _ocr_and_prepare(update, context)
    if result is None:
        return
    minutes, image_hash, source, session_date = result
    kind_label = "📊 بطاقة يوم" if source == "daily_card" else "📸 جلسة واحدة"
    day_note = ""
    if source == "daily_card" and session_date != local_today():
        day_note = f" (ليوم {session_date.isoformat()})"

    if not get_user(user.id):
        # Auto-registration: hold the OCR'd data and ask which batch they're in.
        context.user_data["pending_minutes"] = minutes
        context.user_data["pending_hash"] = image_hash
        context.user_data["pending_source"] = source
        # The 4th field means different things per source: a `date` for
        # daily_card, a time-window string (e.g. "14:08-15:08") for
        # session — kept in separate context keys rather than one
        # overloaded field, since calling .isoformat() on the wrong type
        # would crash.
        if source == "daily_card":
            context.user_data["pending_date"] = session_date.isoformat() if session_date else None
            context.user_data["pending_time_window"] = None
        else:
            context.user_data["pending_date"] = None
            context.user_data["pending_time_window"] = session_date
        keyboard = InlineKeyboardMarkup(
            [[InlineKeyboardButton(b, callback_data=f"regbatch:{b}")] for b in VALID_BATCHES]
        )
        await update.message.reply_text(
            f"{kind_label}{day_note}\n📸 وجدت *{minutes} دقيقة* بالصورة 👍\n\nقبل لا نسجّلها — وش دفعتك؟",
            reply_markup=keyboard,
            parse_mode="Markdown",
        )
        return

    context.user_data["pending_minutes"] = minutes
    context.user_data["pending_hash"] = image_hash
    context.user_data["pending_source"] = source
    if source == "daily_card":
        context.user_data["pending_date"] = session_date.isoformat() if session_date else None
        context.user_data["pending_time_window"] = None
    else:
        context.user_data["pending_date"] = None
        context.user_data["pending_time_window"] = session_date
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ تأكيد", callback_data=f"confirm:{source}:{minutes}"),
                InlineKeyboardButton("✏️ مو صحيح", callback_data="edit"),
            ]
        ]
    )
    note = (
        "\n\nℹ️ بطاقة اليوم تحل محل أي جلسات سجّلتها لنفس اليوم، مو تضاف عليها"
        if source == "daily_card"
        else ""
    )
    await update.message.reply_text(
        f"{kind_label}{day_note}\n📸 وجدت *{minutes} دقيقة* — تأكيد؟{note}",
        reply_markup=keyboard,
        parse_mode="Markdown",
    )


async def _finalize_log(
    update, context, user, minutes: int, image_hash: str | None, source: str,
    session_date: date | None, time_window: str | None = None,
):
    if source == "daily_card":
        log_daily_card(user.id, user.username or user.full_name, minutes, session_date)
    else:
        log_session(user.id, user.username or user.full_name, minutes, None)
        if time_window:
            mark_time_window_used(user.id, time_window, local_today())
    if image_hash:
        mark_screenshot_used(image_hash, user.id)
    await check_and_announce_milestones(update, context, user)
    await check_and_announce_streak_milestones(update, context, user)
    await check_and_announce_level_up(update, context, user)
    push_leaderboard_to_github()
    await broadcast_update()
    total = total_minutes(user.id)
    streak = current_streak(user.id)
    await update.callback_query.edit_message_text(
        "✅ *تم التسجيل بنجاح!*\n\n"
        f"📊 {minutes} دقيقة اليوم\n"
        f"💰 الرصيد الكلي: *{total} دقيقة*\n"
        f"🏅 المستوى: *Lv{level_for_total(total)} · {level_title_for(level_for_total(total))}*\n"
        f"🔥 الستريك: *{streak} يوم متتالي*",
        parse_mode="Markdown",
    )


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user = update.effective_user

    if query.data.startswith("regbatch:"):
        batch = query.data.split(":", 1)[1]
        is_founder = register_user(user.id, default_display_name(user), batch)
        minutes = context.user_data.get("pending_minutes")
        source = context.user_data.get("pending_source", "session")
        founder_line = f"\n🏅 وأنت من أوائل روّاد {batch}!" if is_founder else ""
        setname_hint = "\nℹ️ تقدر تغيّر اسمك بالمتصدرين بالأمر /setname"
        if minutes is None:
            await query.edit_message_text(
                f"✅ تم تسجيلك ضمن *{batch}*!{founder_line}{setname_hint}",
                parse_mode="Markdown",
            )
            return
        await query.edit_message_text(
            f"✅ تم تسجيلك ضمن *{batch}*!{founder_line}\n\n📸 وجدت *{minutes} دقيقة* بالصورة — تأكيد؟{setname_hint}",
            parse_mode="Markdown",
        )
        await context.bot.send_message(
            chat_id=query.message.chat_id,
            text="اضغط للتأكيد:",
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("✅ تأكيد", callback_data=f"confirm:{source}:{minutes}"),
                        InlineKeyboardButton("✏️ مو صحيح", callback_data="edit"),
                    ]
                ]
            ),
        )

    elif query.data.startswith("confirm:"):
        _, source, minutes_str = query.data.split(":", 2)
        minutes = int(minutes_str)
        image_hash = context.user_data.get("pending_hash")
        date_str = context.user_data.get("pending_date")
        session_date = date.fromisoformat(date_str) if date_str else None
        time_window = context.user_data.get("pending_time_window")
        if image_hash and is_screenshot_used(image_hash):
            await query.edit_message_text("⚠️ هذي الصورة اتسجّلت بالفعل.")
            return
        # Re-check here too, not just at upload time — someone could
        # submit two different screenshots of the same real session
        # before either one is confirmed, and the upload-time check alone
        # wouldn't catch that race.
        if source == "session" and time_window and is_time_window_used(user.id, time_window, local_today()):
            await query.edit_message_text(
                f"⚠️ هذي الجلسة ({time_window}) مسجّلة عندك من قبل اليوم — ما تُحتسب مرتين."
            )
            return
        await _finalize_log(update, context, user, minutes, image_hash, source, session_date, time_window)
        context.user_data.pop("pending_minutes", None)
        context.user_data.pop("pending_hash", None)
        context.user_data.pop("pending_source", None)
        context.user_data.pop("pending_date", None)
        context.user_data.pop("pending_time_window", None)

    elif query.data == "edit":
        await query.edit_message_text(
            "تمام، صوّر شاشة أوضح — إما جلسة واحدة أو بطاقة اليوم الكاملة — وجرّب من جديد."
        )
        context.user_data.pop("pending_minutes", None)
        context.user_data.pop("pending_hash", None)
        context.user_data.pop("pending_source", None)
        context.user_data.pop("pending_date", None)
        context.user_data.pop("pending_time_window", None)


# ---------------------------------------------------------------------------
# Scheduled jobs
# ---------------------------------------------------------------------------


async def job_sync_website(context: ContextTypes.DEFAULT_TYPE):
    """Fallback safety-net sync, in case a per-log push ever fails silently."""
    push_leaderboard_to_github()
    await broadcast_update()


DAILY_SIGNOFFS = [
    "يعطيكم العافية، وبكرة نكمل 🌿",
    "تصبحون على خير 🤍",
    "شغل حلو اليوم، الله يوفقكم 🌱",
    "نامو بدري، بكرة يوم جديد 🌙",
]


def daily_summary_text(for_date: date | None = None) -> str | None:
    """Tonight's summary, or None when nobody logged anything (no "0" posts)."""
    day = for_date or local_today()
    total = daily_total_all()
    if total <= 0:
        return None
    top = daily_top_achievers(day, limit=3)
    people = len(daily_top_achievers(day, limit=10000))
    who = "شخص واحد" if people == 1 else ("شخصين" if people == 2 else f"{people} أشخاص")
    lines = [f"🌙 اليوم ذاكرنا {human_duration(total)} ({who})"]
    if top:
        medals = ["🥇", "🥈", "🥉"]
        lines.append("")
        for i, r in enumerate(top):
            lines.append(f"{medals[i]} \u200e{r['name']} — {human_duration(r['total'])}")
    lines.append("")
    lines.append(DAILY_SIGNOFFS[day.toordinal() % len(DAILY_SIGNOFFS)])
    return "\n".join(lines)


async def job_daily_summary(context: ContextTypes.DEFAULT_TYPE):
    if not GROUP_CHAT_ID:
        return
    text = daily_summary_text()
    if not text:
        return  # nobody logged today: say nothing rather than announce a 0

    await context.bot.send_message(
        chat_id=GROUP_CHAT_ID,
        text=text,
        **_topic_kwargs(TOPIC_ACHIEVEMENTS_ID),
    )


PRAYER_CITY = os.environ.get("PRAYER_CITY", "Jeddah")
PRAYER_COUNTRY = os.environ.get("PRAYER_COUNTRY", "SaudiArabia")
PRAYER_METHOD = 4  # Umm al-Qura University, Makkah — correct for Saudi Arabia
PRAYER_BUFFER_BEFORE_MIN = 0  # gap starts exactly at the adhan, no early cutoff
PRAYER_BUFFER_AFTER_MIN = 40  # gap after, enough time to actually pray before the next block
MAGHRIB_BUFFER_AFTER_MIN = 30  # Maghrib specifically gets a shorter gap than the other prayers
JUMUAH_BUFFER_AFTER_MIN = 75  # Friday Dhuhr = Jumu'ah: khutbah + prayer runs much longer than a normal Dhuhr
MIN_SHORT_SESSION_MIN = 10  # leftover time shorter than this isn't worth its own session, just skip it
MERGE_SHORT_SESSION_MIN = 30  # leftover shorter than this gets merged into the previous block instead of standing alone
STUDY_BLOCK_MIN = 60
STUDY_BREAK_MIN = 10
# Saudi weekend (Fri/Sat) — no college, so fewer, longer blocks instead of
# the weekday rhythm. weekday(): Friday=4, Saturday=5.
WEEKEND_STUDY_BLOCK_MIN = 90
WEEKEND_STUDY_BREAK_MIN = 15


def fetch_prayer_times(for_date: date) -> dict | None:
    """Today's Jeddah prayer times from the free Aladhan API (no key
    needed). Returns None on any failure — callers degrade gracefully
    (skip the prayer-aware gaps) rather than crash a scheduled job over
    a flaky network call."""
    if not REQUESTS_AVAILABLE:
        return None
    try:
        resp = requests.get(
            "https://api.aladhan.com/v1/timingsByCity",
            params={
                "city": PRAYER_CITY,
                "country": PRAYER_COUNTRY,
                "method": PRAYER_METHOD,
                "date": for_date.strftime("%d-%m-%Y"),
            },
            timeout=10,
        )
        timings = resp.json()["data"]["timings"]
        result = {}
        for name in ("Fajr", "Dhuhr", "Asr", "Maghrib", "Isha"):
            hour, minute = map(int, timings[name].split(" ")[0].split(":"))
            result[name] = datetime.combine(for_date, dtime(hour=hour, minute=minute))
        return result
    except Exception:
        logger.exception("Failed to fetch prayer times")
        return None


def _ceil_5min(dt: datetime) -> datetime:
    """Rounds UP to the next clean 5-minute mark — safe for a block's
    START time, since it only ever delays it further, never earlier into
    whatever buffer it was placed after."""
    dt = dt.replace(second=0, microsecond=0)
    remainder = dt.minute % 5
    return dt if remainder == 0 else dt + timedelta(minutes=5 - remainder)


def _floor_5min(dt: datetime) -> datetime:
    """Rounds DOWN to the previous clean 5-minute mark — safe for a
    block's END time, since it only ever pulls it earlier, never later
    into whatever gap comes right after it."""
    dt = dt.replace(second=0, microsecond=0)
    return dt - timedelta(minutes=dt.minute % 5)


PRAYER_NAME_AR = {
    "Fajr": "الفجر", "Dhuhr": "الظهر", "Asr": "العصر", "Maghrib": "المغرب", "Isha": "العشاء",
}


def build_study_schedule(for_date: date) -> tuple[list[tuple[datetime, datetime]], dict[int, str]]:
    """Builds the day's study-block schedule (60 min study + 10 min break,
    repeating across the full day), skipping windows around each of the 5
    daily prayers so a block never lands mid-salah, plus any configured
    college hours. If the prayer API is unreachable, falls back to a plain
    back-to-back schedule rather than posting nothing at all.

    Returns (blocks, gap_labels) — gap_labels maps a block's index to the
    reason the block before it was skipped ("صلاة الفجر", "محاضرات", etc.),
    so the posted schedule can show WHY a gap exists instead of just a
    silent jump in times."""
    prayers = fetch_prayer_times(for_date)
    blocked = []
    if prayers:
        is_friday = for_date.weekday() == 4
        for name, t in prayers.items():
            if is_friday and name == "Dhuhr":
                after = JUMUAH_BUFFER_AFTER_MIN
            elif name == "Maghrib":
                after = MAGHRIB_BUFFER_AFTER_MIN
            else:
                after = PRAYER_BUFFER_AFTER_MIN
            label = "صلاة الجمعة" if (is_friday and name == "Dhuhr") else f"صلاة {PRAYER_NAME_AR[name]}"
            blocked.append((
                t - timedelta(minutes=PRAYER_BUFFER_BEFORE_MIN),
                t + timedelta(minutes=after),
                label,
            ))

    college = get_college_hours(for_date.weekday())
    if college:
        start_str, end_str = college
        sh, sm = map(int, start_str.split(":"))
        eh, em = map(int, end_str.split(":"))
        blocked.append((
            datetime.combine(for_date, dtime(hour=sh, minute=sm)),
            datetime.combine(for_date, dtime(hour=eh, minute=em)),
            "محاضرات",
        ))

    blocked.sort(key=lambda b: b[0])

    is_weekend = for_date.weekday() in (4, 5)  # Friday, Saturday
    block_min = WEEKEND_STUDY_BLOCK_MIN if is_weekend else STUDY_BLOCK_MIN
    break_min = WEEKEND_STUDY_BREAK_MIN if is_weekend else STUDY_BREAK_MIN

    day_start = datetime.combine(for_date, dtime(hour=0, minute=0))
    day_end = datetime.combine(for_date, dtime(hour=23, minute=59))

    # cursor is kept exactly 5-minute-aligned at all times — day_start
    # (00:00) already is, block_min/break_min are both multiples of 5, and
    # every place cursor jumps past a blocked window below rounds that
    # jump to a clean mark too. That's what keeps the WHOLE day's grid
    # exact, instead of rounding each block independently after the fact
    # (which drifts: a later block's displayed gap can silently stop
    # matching the real 10/15-min break, with no label explaining why).
    blocks = []
    gap_labels = {}
    pending_label = None
    cursor = day_start
    while cursor < day_end:
        block_end = cursor + timedelta(minutes=block_min)
        overlap = next((b for b in blocked if cursor < b[1] and block_end > b[0]), None)
        if overlap:
            # A full-length block doesn't fit before this blocked window —
            # but don't just lose whatever time IS left before it. If
            # there's enough room for a genuinely useful shorter session,
            # insert one instead of skipping straight to the window's end.
            short_end = _floor_5min(overlap[0])  # never later than the real prayer start
            short_duration = (short_end - cursor).total_seconds() / 60
            if short_duration >= MIN_SHORT_SESSION_MIN:
                if short_duration < MERGE_SHORT_SESSION_MIN and blocks:
                    # Too short to stand alone — absorb into the previous block
                    # instead, extending it right up to prayer time.
                    prev_start, _ = blocks[-1]
                    blocks[-1] = (prev_start, short_end)
                else:
                    if pending_label:
                        gap_labels[len(blocks)] = pending_label
                        pending_label = None
                    blocks.append((cursor, short_end))
            pending_label = overlap[2]
            cursor = _ceil_5min(overlap[1])  # resets the grid cleanly — never earlier than safe
            continue
        if block_end > day_end:
            break
        if pending_label:
            gap_labels[len(blocks)] = pending_label
            pending_label = None
        blocks.append((cursor, block_end))
        cursor = block_end + timedelta(minutes=break_min)
    return blocks, gap_labels


def render_schedule_message(sched: dict) -> str:
    """Builds the schedule post's text from stored state — including
    prayer/college gap labels and any blocks a manager has marked done
    (shown struck through with a checkmark). HTML parse mode, since
    Telegram's legacy Markdown doesn't support strikethrough."""
    lines = [
        "🌲 <b>فترات المذاكرة اليوم</b>",
        "",
        "قبل كل فترة بـ8 دقايق ينزل هنا رابط غرفة Forest، ادخل وذاكر معنا 🤍",
        "",
    ]
    done_set = sched.get("done", set())
    gap_labels = sched.get("gap_labels", {})
    for i, (start, end) in enumerate(sched["blocks"]):
        label = gap_labels.get(i)
        if label:
            icon = "🕌" if "صلاة" in label else "📚"
            lines.append(f"{icon} <i>{label}</i>")
            lines.append("")
        line = f"⏰ {ar_time(start)} – {ar_time(end)}"
        if start.isoformat() in done_set:
            lines.append(f"✅ <s>{line}</s>")
        else:
            lines.append(line)
        lines.append("")  # a blank line after EVERY session, not just around gap labels
    return "\n".join(lines).rstrip()


STREAK_BREAK_THRESHOLD = 7  # only nudge for a streak that was actually meaningful


async def job_streak_save_nudge(context: ContextTypes.DEFAULT_TYPE):
    """Runs once in the evening, BEFORE the day rolls over — the proactive
    counterpart to job_check_streak_breaks below (which only reports a
    break AFTER it already happened, the next morning). Anyone with a
    real (7+ day) streak who hasn't logged anything yet today gets ONE
    gentle private reminder while there's still time to save it. Deduped
    via streak_nudges_sent so a job-queue restart can't double-send the
    same day's nudge."""
    today = local_today()
    yesterday = today - timedelta(days=1)

    conn = db()
    users = conn.execute("SELECT user_id FROM users").fetchall()
    conn.close()

    for u in users:
        streak_at_risk = current_streak(u["user_id"], as_of=yesterday)
        if streak_at_risk < STREAK_BREAK_THRESHOLD:
            continue
        if current_streak(u["user_id"]) > 0:
            continue  # already logged today — streak isn't actually at risk
        if was_streak_nudge_sent(u["user_id"], today):
            continue
        mark_streak_nudge_sent(u["user_id"], today)
        try:
            await context.bot.send_message(
                chat_id=u["user_id"],
                text=(
                    f"🔥 عندك ستريك {streak_at_risk} يوم — لا تخليه ينكسر!\n"
                    "سجّل جلستك اليوم قبل ما يفوت الوقت 🌱"
                ),
            )
        except Exception:
            logger.info(f"Could not DM streak-save nudge to user {u['user_id']}")


async def job_check_streak_breaks(context: ContextTypes.DEFAULT_TYPE):
    """Once a day, just after midnight: finds anyone whose real streak
    (7+ days) broke yesterday, and sends ONE gentle, private nudge —
    never public, since a broken streak is nobody else's business and
    public callouts would undermine the whole feature."""
    today = local_today()
    yesterday = today - timedelta(days=1)
    day_before = yesterday - timedelta(days=1)

    conn = db()
    users = conn.execute("SELECT user_id FROM users").fetchall()
    conn.close()

    for u in users:
        was_active_yesterday = current_streak(u["user_id"], as_of=yesterday) > 0
        if was_active_yesterday:
            continue
        prior_streak = current_streak(u["user_id"], as_of=day_before)
        if prior_streak >= STREAK_BREAK_THRESHOLD:
            try:
                await context.bot.send_message(
                    chat_id=u["user_id"],
                    text=(
                        f"💭 لاحظنا انقطاع ستريكك بعد {prior_streak} يوم متتالي.\n"
                        "يصير، المهم ترجع تبدأ من جديد 🌱"
                    ),
                )
            except Exception:
                logger.info(f"Could not DM streak-break nudge to user {u['user_id']}")


async def job_post_daily_schedule(context: ContextTypes.DEFAULT_TYPE):
    """Posts the full day's study-block schedule once each morning. Each
    block is open hosting, not an assigned shift — whoever happens to be
    studying with Forest at that time just taps Plant Together and shares
    the join link, since they're already there."""
    if not GROUP_CHAT_ID:
        return
    today = local_today()
    blocks, gap_labels = build_study_schedule(today)
    sched = {
        "date": today.isoformat(),
        "blocks": blocks,
        "gap_labels": gap_labels,
        "pinged": set(),
        "done": set(),
    }
    context.application.bot_data["today_schedule"] = sched
    _save_schedule_state(sched)
    if not blocks:
        return

    rendered = render_schedule_message(sched)

    # Kill-switch: while this is "off", even the AUTOMATIC daily post goes
    # privately to managers instead of the real group — group has 100+
    # real members now, so nothing schedule-related touches it publicly
    # until a manager explicitly confirms it's safe via /enablescheduleposts.
    if get_setting("schedule_posting_enabled", "false") != "true":
        for mid in MANAGER_IDS:
            try:
                await context.bot.send_message(
                    chat_id=mid,
                    text="⚠️ نشر الجدول بالقروب موقوف حاليًا (وضع الاختبار). هذا اللي كان بينشر:\n\n" + rendered,
                    parse_mode="HTML",
                )
            except Exception:
                logger.info(f"Could not DM schedule preview to manager {mid}")
        return

    msg = await context.bot.send_message(
        chat_id=GROUP_CHAT_ID,
        text=rendered,
        parse_mode="HTML",
        **_topic_kwargs(TOPIC_SESSIONS_ID),
    )

    # Unpin yesterday's message first — in its OWN try/except, since a
    # stale/invalid old message_id (e.g. from before a group migrated to
    # a supergroup) must never block pinning today's message or updating
    # which message_id is "current" below.
    old_message_id = _get_pinned_schedule_message_id(context)
    if old_message_id:
        try:
            await context.bot.unpin_chat_message(chat_id=GROUP_CHAT_ID, message_id=old_message_id)
        except Exception:
            pass  # most likely just a stale reference — harmless either way

    try:
        await context.bot.pin_chat_message(chat_id=GROUP_CHAT_ID, message_id=msg.message_id, disable_notification=True)
    except Exception:
        # Most likely cause: the bot isn't an admin, or lacks pin permission.
        # Not worth failing the whole job over — the schedule still posted.
        logger.warning("Could not pin the daily schedule message (check bot admin rights)")

    # Always update this, pin succeeded or not — the "تم" done-marking
    # feature needs to know which message is current regardless.
    _set_pinned_schedule_message_id(context, msg.message_id)


async def cmd_nextsession(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/nextsession — shows the next upcoming study block without needing
    to scroll back up to the pinned morning post."""
    sched = _get_today_schedule(context)
    if not sched:
        await update.message.reply_text("ما فيه جدول لليوم بعد — ينشر كل يوم الساعة 12:05 صباحًا.")
        return
    now = local_now()
    upcoming = next((b for b in sched["blocks"] if b[1] > now), None)
    if not upcoming:
        await update.message.reply_text("خلصت فترات اليوم 🌙 ترقب جدول بكرة.")
        return
    start, end = upcoming
    status = "جارية الحين 🟢" if start <= now else "قادمة"
    await update.message.reply_text(
        f"⏰ الفترة القادمة ({status}):\n{start.strftime('%I:%M %p')} – {end.strftime('%I:%M %p')}"
    )


def auto_host_enabled() -> bool:
    return get_setting("auto_host_enabled", "false") == "true"


def _block_minutes(start: datetime, end: datetime) -> int:
    """Forest's timer moves in 5-minute steps, so round the block length to 5."""
    mins = int(round((end - start).total_seconds() / 60 / 5.0)) * 5
    return max(10, min(mins, 180))


def _room_post_text(start: datetime, end: datetime, minutes: int, code: str) -> str:
    return (
        f"🌲 نذاكر سوا الساعة {ar_time(start)} ({human_duration(minutes)})\n\n"
        f"ادخل من هنا 👇\n{forest_join_link(code)}\n"
        f"أو بالكود: \u200e{code}\n\n"
        f"نبدأ {ar_time(start)} بالضبط، ادخل قبلها 🌱"
    )


async def _notify_managers(context, text: str):
    for mid in MANAGER_IDS:
        try:
            await context.bot.send_message(chat_id=mid, text=text)
        except Exception:
            logger.info(f"Could not DM manager {mid}")


async def _delete_room_post(context, room: dict):
    if not room.get("msg_id"):
        return
    try:
        await context.bot.delete_message(chat_id=GROUP_CHAT_ID, message_id=room["msg_id"])
    except Exception:
        # Can't delete (e.g. missing admin right): fall back to a short, calm note.
        await _edit_room_post(context, room, "هالمرة ما اكتملنا، نلتقي الفترة الجاية 🌿")


async def _edit_room_post(context, room: dict, extra: str):
    if not room.get("msg_id"):
        return
    base = _room_post_text(
        datetime.fromisoformat(room["start"]), datetime.fromisoformat(room["end"]),
        room["minutes"], room.get("code", ""),
    )
    try:
        await context.bot.edit_message_text(
            chat_id=GROUP_CHAT_ID, message_id=room["msg_id"], text=f"{base}\n\n{extra}",
            disable_web_page_preview=True,
        )
    except Exception:
        logger.info("Could not edit the room post")


def _persist_room(context, key: str, **changes):
    sched = _get_today_schedule(context)
    if not sched:
        return None
    room = sched.setdefault("rooms", {}).setdefault(key, {})
    room.update(changes)
    _save_schedule_state(sched)
    return room


def _bump_autohost_stats(**inc):
    """All-time auto-host counters for /impact (the per-day room state is
    overwritten every day, so history needs its own settings key)."""
    try:
        stats = json.loads(get_setting("autohost_stats") or "{}")
    except ValueError:
        stats = {}
    stats.setdefault("since", local_today().isoformat())
    for k, v in inc.items():
        stats[k] = int(stats.get(k, 0)) + int(v or 0)
    set_setting("autohost_stats", json.dumps(stats))


async def _auto_host_create(context, key: str, start: datetime, end: datetime, minutes: int):
    res = await agent_call("create_room", timeout=180, minutes=minutes)
    code = str(res.get("code") or "")
    if not res.get("ok") or not re.fullmatch(r"[A-Z0-9]{6,12}", code):
        # Back-to-back blocks: the room for the next block is prepared 10 min
        # before it, which is the same minute the previous session ends — the
        # PC is still finishing that one ("a session is still running"). Keep
        # trying every minute while there's time, before giving up.
        if local_now() < start - timedelta(minutes=AUTO_HOST_CREATE_GIVEUP_MIN):
            _persist_room(context, key, state="create_retry", error=str(res.get("error"))[:200],
                          next_try=(local_now() + timedelta(seconds=30)).isoformat())
            return
        _persist_room(context, key, state="create_failed", error=str(res.get("error"))[:200])
        await _notify_managers(context, f"⚠️ الاستضافة التلقائية: ما قدرت أفتح غرفة لفترة {start.strftime('%I:%M %p')}.\nالسبب: {res.get('error')}")
        return
    _persist_room(context, key, state="ready", code=code)
    if local_now() >= start - timedelta(minutes=AUTO_HOST_LEAD_MIN):
        await _auto_host_post(context, key)


async def _auto_host_post(context, key: str):
    """Posts the prepared room's link — exactly AUTO_HOST_LEAD_MIN before the
    block (the room itself is prepared a couple of minutes earlier)."""
    sched = _get_today_schedule(context)
    room = (sched or {}).get("rooms", {}).get(key)
    if not room or room.get("state") != "ready":
        return
    room["state"] = "posting"
    _save_schedule_state(sched)
    start, end = datetime.fromisoformat(room["start"]), datetime.fromisoformat(room["end"])
    msg = await context.bot.send_message(
        chat_id=GROUP_CHAT_ID,
        text=_room_post_text(start, end, room["minutes"], room["code"]),
        disable_web_page_preview=True,
        **_topic_kwargs(TOPIC_SESSIONS_ID),
    )
    _persist_room(context, key, state="open", msg_id=msg.message_id)
    _bump_autohost_stats(rooms_posted=1)


async def _auto_host_start(context, key: str, attempt: int):
    res = await agent_call("start_room", timeout=90)
    sched = _get_today_schedule(context)
    room = (sched or {}).get("rooms", {}).get(key)
    if room is None:
        return
    if res.get("ok") and res.get("started"):
        _persist_room(context, key, state="started", members=res.get("members"))
        joined = int(res.get("members") or 0)  # people who joined (the host account isn't counted)
        _bump_autohost_stats(sessions_started=1, participants=joined,
                             participant_minutes=joined * int(room.get("minutes") or 0))
        sched = _get_today_schedule(context)
        sched.setdefault("link_sent", set()).add(key)  # lets the block auto-tick ✅ when it ends
        _save_schedule_state(sched)
        who = "واحد معنا" if joined == 1 else (f"{joined} معنا" if joined > 1 else "")
        await _edit_room_post(context, room, "✅ بدأنا" + (f"، {who}" if who else "") + ". الله يوفقكم")
        return
    if attempt == 1:
        # Count the minute from the block's start time, not from when the
        # first attempt finished (~25 s later) — otherwise, with the job
        # ticking once a minute, the retry slipped to ~2 minutes.
        retry_at = (datetime.fromisoformat(room["start"]) + timedelta(seconds=AUTO_HOST_RETRY_SEC)).isoformat()
        _persist_room(context, key, state="waiting_retry", next_try=retry_at, last_error=str(res.get("error") or ""))
        return
    final_state = "not_enough" if res.get("ok") else "failed"
    _persist_room(context, key, state=final_state, last_error=str(res.get("error") or ""))
    # Nobody joined: remove the post instead of leaving a "not enough people"
    # note in the topic — a row of those made the group look empty.
    await _delete_room_post(context, room)
    await agent_call("close_room", timeout=90)
    if final_state == "failed":
        await _notify_managers(context, f"⚠️ الاستضافة التلقائية: تعذّر بدء الغرفة.\nالسبب: {res.get('error')}")


async def _auto_host_tick(context, sched: dict, now: datetime) -> set:
    """One pass of the auto-host state machine for today's blocks. Returns
    the block keys it is handling, so the old 'an admin shares a link'
    ping is skipped for them."""
    handled = set()
    if not (auto_host_enabled() and HOST_AGENT_SECRET):
        return handled
    rooms = sched.setdefault("rooms", {})
    for start, end in sched["blocks"]:
        key = start.isoformat()
        room = rooms.get(key)
        if room is None:
            if agent_connected() and start - timedelta(minutes=AUTO_HOST_PREP_MIN) <= now < start - timedelta(minutes=1):
                rooms[key] = {"state": "creating", "start": key, "end": end.isoformat(), "minutes": _block_minutes(start, end)}
                _save_schedule_state(sched)
                context.application.create_task(
                    _auto_host_create(context, key, start, end, rooms[key]["minutes"])
                )
                handled.add(key)
            continue
        if room.get("state") in ("create_failed",):
            continue  # fall back to the old manual-host ping
        if room.get("state") == "create_retry":
            handled.add(key)
            if now >= start - timedelta(minutes=AUTO_HOST_CREATE_GIVEUP_MIN):
                room["state"] = "create_failed"  # out of time → old ping as backup
                _save_schedule_state(sched)
                handled.discard(key)
            elif agent_connected() and now >= datetime.fromisoformat(room["next_try"]):
                room["state"] = "creating"
                _save_schedule_state(sched)
                context.application.create_task(_auto_host_create(context, key, start, end, room["minutes"]))
            continue
        handled.add(key)
        state = room.get("state")
        # A redeploy mid-step loses the background task — don't stay stuck.
        if state == "creating" and now >= start:
            room["state"] = "create_failed"
            _save_schedule_state(sched)
            continue
        if state == "starting" and now >= start + timedelta(minutes=4):
            room["state"] = "failed"
            _save_schedule_state(sched)
            continue
        if state == "ready" and now >= start - timedelta(minutes=AUTO_HOST_LEAD_MIN):
            context.application.create_task(_auto_host_post(context, key))
            continue
        if state == "posting" and now >= start:
            room["state"] = "open"  # the post went out but a restart lost the bookkeeping
            _save_schedule_state(sched)
        if state == "open" and now >= start:
            room["state"] = "starting"
            _save_schedule_state(sched)
            context.application.create_task(_auto_host_start(context, key, 1))
        elif state == "waiting_retry" and now >= datetime.fromisoformat(room["next_try"]):
            room["state"] = "starting"
            _save_schedule_state(sched)
            context.application.create_task(_auto_host_start(context, key, 2))
    return handled


async def job_check_schedule_pings(context: ContextTypes.DEFAULT_TYPE):
    """Runs every minute. With the auto-host on (and the PC helper online),
    a Forest room is prepared 10 minutes before each block, its link posted
    exactly 8 minutes before,
    and the session started exactly at the block time (one retry after a
    minute if fewer than 2 people joined). Otherwise it falls back to the
    old heads-up 5 minutes before each block asking an admin to host."""
    if not GROUP_CHAT_ID:
        return
    if get_setting("schedule_posting_enabled", "false") != "true":
        return  # same kill-switch as the morning post — stay quiet in the group until enabled
    sched = _get_today_schedule(context)
    if not sched:
        return
    now = local_now()
    await _auto_host_tick(context, sched, now)
    # The old 5-minute "an admin starts Plant Together" ping is gone (2026-12):
    # nobody hosted by hand anymore, so without a room it was just noise. If
    # the PC helper can't make a room, managers get a DM instead.


async def cmd_autohost(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/autohost [on|off] — manager-only, private chat. Switches the Forest
    auto-host on/off and shows whether the PC helper is online. Off by
    default; also needs schedule posting on to post anything in the group."""
    user = update.effective_user
    if MANAGER_IDS and user.id not in MANAGER_IDS:
        await update.message.reply_text("هذا الأمر مخصص للمنظّمين فقط.")
        return
    if update.effective_chat.type != "private":
        await update.message.reply_text("أرسل /autohost للبوت بالخاص.")
        return
    arg = (context.args[0].lower() if context.args else "")
    if arg in ("on", "تشغيل"):
        set_setting("auto_host_enabled", "true")
    elif arg in ("off", "ايقاف", "إيقاف"):
        set_setting("auto_host_enabled", "false")
    online = "🟢 متصل" if agent_connected() else "🔴 غير متصل"
    since = f" (من {AGENT['since'].strftime('%I:%M %p')})" if agent_connected() and AGENT.get("since") else ""
    lines = [
        "🤖 الاستضافة التلقائية لغرف Forest",
        f"الحالة: {'✅ شغّالة' if auto_host_enabled() else '⏸️ موقوفة'}",
        f"برنامج الكمبيوتر: {online}{since}",
        f"نشر الجدول بالقروب: {'✅' if get_setting('schedule_posting_enabled', 'false') == 'true' else '⏸️ موقوف'}",
    ]
    if not HOST_AGENT_SECRET:
        lines.append("⚠️ HOST_AGENT_SECRET غير مضبوط في Railway.")
    lines.append("\nتشغيل: /autohost on — إيقاف: /autohost off — تجربة خاصة: /testroom")
    await update.message.reply_text("\n".join(lines))


async def _test_room_flow(context, chat_id: int, minutes: int, wait_sec: int):
    res = await agent_call("create_room", timeout=180, minutes=minutes)
    if not res.get("ok"):
        await context.bot.send_message(chat_id=chat_id, text=f"❌ ما قدرت أفتح غرفة.\nالسبب: {res.get('error')}")
        return
    code = res.get("code")
    await context.bot.send_message(
        chat_id=chat_id,
        text=(
            f"🧪 غرفة تجربة ({minutes} دقيقة) جاهزة:\n{forest_join_link(code)}\n🔑 \u200e{code}\n\n"
            f"بضغط Start بعد {wait_sec // 60} دقايق. ادخل من جوالك قبلها."
        ),
        disable_web_page_preview=True,
    )
    await asyncio.sleep(wait_sec)
    for attempt in (1, 2):
        res = await agent_call("start_room", timeout=90)
        if res.get("ok") and res.get("started"):
            await context.bot.send_message(chat_id=chat_id, text=f"✅ بدأت الجلسة (attempt {attempt}).")
            return
        if attempt == 1:
            await context.bot.send_message(chat_id=chat_id, text="⏳ ما اكتمل العدد، بحاول مرة ثانية بعد دقيقة.")
            await asyncio.sleep(AUTO_HOST_RETRY_SEC)
    await agent_call("close_room", timeout=90)
    await context.bot.send_message(chat_id=chat_id, text=f"🌿 ما اكتمل العدد، سكّرت الغرفة. ({res.get('error') or 'fewer than 2'})")


async def cmd_testroom(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/testroom [minutes] — manager-only, private. Full private rehearsal:
    opens a room (default 10 min), DMs the link, presses Start 3 minutes
    later with the same 1-minute retry as the real thing. Nothing is posted
    in the group."""
    user = update.effective_user
    if MANAGER_IDS and user.id not in MANAGER_IDS:
        await update.message.reply_text("هذا الأمر مخصص للمنظّمين فقط.")
        return
    if update.effective_chat.type != "private":
        await update.message.reply_text("أرسل /testroom للبوت بالخاص.")
        return
    if not agent_connected():
        await update.message.reply_text("🔴 برنامج الكمبيوتر غير متصل. شغّل host_agent.py على الكمبيوتر أول.")
        return
    minutes = 10
    if context.args and context.args[0].isdigit():
        minutes = max(10, min(int(context.args[0]) // 5 * 5, 180))
    await update.message.reply_text(f"⏳ جاري فتح غرفة {minutes} دقيقة... (تاخذ دقيقة تقريبًا)")
    context.application.create_task(_test_room_flow(context, update.effective_chat.id, minutes, 180))


DAILY_POLL_QUESTION = "كم ذاكرت اليوم لين الحين؟"
DAILY_POLL_OPTIONS = ["لسا ما بديت 😅", "أقل من ساعة", "ساعة لساعتين", "٣ لـ٤ ساعات", "٥ وأكثر 🔥"]


async def job_daily_poll(context: ContextTypes.DEFAULT_TYPE):
    if not GROUP_CHAT_ID:
        return
    if not group_recently_active(days=3):
        return  # nobody has logged for 3 days: a poll with no votes just looks empty
    await context.bot.send_poll(
        chat_id=GROUP_CHAT_ID,
        question=DAILY_POLL_QUESTION,
        options=DAILY_POLL_OPTIONS,
        is_anonymous=True,  # nobody sees who voted what
        **_topic_kwargs(TOPIC_CHAT_ID),
    )


async def cmd_testpoll(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/testpoll — manager-only PRIVATE preview of the daily poll. Sends
    a real, functioning poll to the manager's own DM (polls work fine in
    private chats) instead of the group — same private-testing pattern
    as /testschedule, for the same reason: nothing untested touches the
    group with 100+ real members in it."""
    user = update.effective_user
    if MANAGER_IDS and user.id not in MANAGER_IDS:
        await update.message.reply_text("هذا الأمر مخصص للمنظّمين فقط.")
        return
    await context.bot.send_poll(
        chat_id=user.id,
        question=DAILY_POLL_QUESTION,
        options=DAILY_POLL_OPTIONS,
        is_anonymous=True,  # nobody sees who voted what
    )


async def job_weekly_personal_recap(context: ContextTypes.DEFAULT_TYPE):
    """DMs every registered user their own recap of the week that just
    ended — separate from the public leaderboard post, so people get a
    personal nudge even if they didn't crack the top of the group message.
    Runs Sunday morning, after Saturday night's public leaderboard."""
    today = local_today()
    this_week_start = week_start_for(today)
    last_week_start = this_week_start - timedelta(days=7)

    rows = leaderboard(last_week_start, limit=10000, until_date=this_week_start)
    if not rows:
        return
    totals_by_user = {r["user_id"]: r["total"] for r in rows}
    top_total = rows[0]["total"]

    conn = db()
    users = conn.execute("SELECT user_id, display_name, batch FROM users").fetchall()
    conn.close()

    for u in users:
        minutes = totals_by_user.get(u["user_id"], 0)
        if minutes == 0:
            continue  # no activity last week — skip the nudge, not a guilt trip
        streak = display_streak(u["user_id"])
        if minutes >= top_total:
            gap_line = "👑 كنت الأول بين الكل الأسبوع الماضي!"
        else:
            gap_line = f"🎯 كنت تبعد {top_total - minutes} دقيقة عن المركز الأول"
        insight = personal_week_insight(u["user_id"], minutes, last_week_start)
        insight_line = f"\n{insight}" if insight else ""
        try:
            await context.bot.send_message(
                chat_id=u["user_id"],
                text=(
                    "📬 *ملخصك الأسبوعي*\n\n"
                    f"⏱️ ذاكرت {minutes} دقيقة الأسبوع اللي فات\n"
                    f"🔥 الستريك الحالي: {streak} يوم\n"
                    f"{gap_line}"
                    f"{insight_line}"
                ),
                parse_mode="Markdown",
                # A URL button rather than a link in the text: the token can
                # contain _ or -, which Markdown would mangle.
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("📊 تحليلاتي الكاملة", url=analytics_link_for(u["user_id"]))]]
                ),
            )
        except Exception:
            # Most common cause: the user blocked the bot or never started
            # a DM with it — not worth failing the whole batch over.
            logger.info(f"Could not DM weekly recap to user {u['user_id']}")


def weekly_leaderboard_text(rows, week_start: date, last_week_start: date) -> str | None:
    """Saturday-night wrap-up. Short: top 5, most improved, one line per batch.
    No "last batch, you're losing" line any more — it read like a scold."""
    rows = [r for r in rows if (r["total"] or 0) > 0]
    if not rows:
        return None
    total = sum(r["total"] for r in rows)
    medals = ["🥇", "🥈", "🥉"]
    people = len(rows)
    who = "شخص واحد" if people == 1 else ("شخصين" if people == 2 else f"{people} أشخاص")
    lines = [f"🏆 أسبوعنا: {human_duration(total)} مذاكرة ({who})", ""]
    for i, r in enumerate(rows[:5]):
        prefix = medals[i] if i < 3 else f"{i + 1}."
        batch_tag = f" · {r['batch']}" if r["batch"] else ""
        lines.append(f"{prefix} \u200e{r['name']}{batch_tag} — {human_duration(r['total'])}")

    best_user, delta = most_improved(week_start, last_week_start)
    if best_user and delta > 0:
        lines.append(f"\n📈 أكثر واحد تحسّن: \u200e{best_user} (+{human_duration(delta)} عن الأسبوع اللي قبله)")

    registered_batches = [b for b in VALID_BATCHES if batch_member_count(b) > 0]
    totals = batch_totals(week_start)
    active = [b for b in registered_batches if totals.get(b, 0) > 0]
    if len(active) > 1:
        averages = batch_averages(week_start)
        ranked = sorted(active, key=lambda b: totals.get(b, 0), reverse=True)
        lines.append("\n⚔️ الدفعات:")
        for b in ranked:
            lines.append(f"{b}: {human_duration(totals.get(b, 0))} (متوسط الفرد {human_duration(averages.get(b, 0))})")

    lines.append("\nأسبوع جديد بدأ، الكل يبدأ من الصفر 🌱")
    return "\n".join(lines)


async def job_weekly_leaderboard(context: ContextTypes.DEFAULT_TYPE):
    if not GROUP_CHAT_ID:
        return
    today = local_today()
    week_start = week_start_for(today)
    last_week_start = week_start - timedelta(days=7)

    rows = leaderboard(week_start)
    if rows:
        winner = rows[0]
        record_hall_of_fame(
            week_start, winner["user_id"], winner["name"], winner["batch"], winner["total"]
        )

    text = weekly_leaderboard_text(rows, week_start, last_week_start)
    if not text:
        return  # an empty week: no post, nobody to celebrate
    await context.bot.send_message(
        chat_id=GROUP_CHAT_ID, text=text, **_topic_kwargs(TOPIC_ACHIEVEMENTS_ID)
    )


ARABIC_MONTHS = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو",
                 "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر"]


async def job_monthly_recap(context: ContextTypes.DEFAULT_TYPE):
    """Runs the morning of the 1st and summarizes the month that JUST ENDED.
    (It used to compute month_start from today — which on the 1st is the
    brand-new, empty month — and summed raw sessions, double-counting days
    that had both Timeline sessions and a daily card. Now it uses the same
    _EFFECTIVE_CTE rule as every leaderboard: the card wins for that day.)"""
    if not GROUP_CHAT_ID:
        return
    today = local_today()
    this_month_start = today.replace(day=1)
    last_month_start = (this_month_start - timedelta(days=1)).replace(day=1)
    params = {"since": last_month_start.isoformat(), "until": this_month_start.isoformat()}
    conn = db()
    total = conn.execute(
        _EFFECTIVE_CTE
        + "SELECT COALESCE(SUM(minutes),0) AS m FROM daily_effective WHERE session_date < :until",
        params,
    ).fetchone()["m"]
    best_day = conn.execute(
        _EFFECTIVE_CTE
        + "SELECT session_date, SUM(minutes) AS m FROM daily_effective WHERE session_date < :until "
        "GROUP BY session_date ORDER BY m DESC LIMIT 1",
        params,
    ).fetchone()
    conn.close()
    if not total:
        return  # nothing logged last month — don't post an empty recap

    month_name = ARABIC_MONTHS[last_month_start.month - 1]
    text = f"📅 شهر {month_name} خلص، وذاكرنا فيه {human_duration(total)} 👏\n"
    if best_day:
        bd = date.fromisoformat(best_day["session_date"])
        text += f"أقوى يوم كان {bd.day} {month_name} ({human_duration(best_day['m'])})\n"
    text += "\nشهر جديد، نبدأ من جديد 🌱"
    await context.bot.send_message(chat_id=GROUP_CHAT_ID, text=text, **_topic_kwargs(TOPIC_ACHIEVEMENTS_ID))


async def job_monthly_titles(context: ContextTypes.DEFAULT_TYPE):
    """Runs the morning of the 1st, right after job_monthly_recap above —
    awards the month that JUST ENDED (not the new one starting today):
    'نجم الشهر' to the individual with the most minutes, and 'رواد الشهر'
    to the batch with the highest collective total. The monthly
    counterpart to job_weekly_leaderboard's Hall-of-Fame winner, same
    _EFFECTIVE_CTE-backed leaderboard()/batch_totals() helpers, same
    TOPIC_ACHIEVEMENTS_ID routing.

    NOTE: unlike this job, the EXISTING job_monthly_recap right above
    computes month_start as today.replace(day=1) while today IS the 1st —
    so its 'month' is the brand-new month that just started, not the one
    that ended. That looks like a pre-existing bug, but it's untouched
    here (out of scope for this change) — this job computes its own month
    boundary correctly rather than reusing that pattern.

    Persisted to monthly_titles via record_monthly_titles (not bot_data),
    so the award survives a restart — see CLAUDE.md gotcha #3 — and can
    later be queried for display (website, /me, ...) without needing to
    recompute it."""
    if not GROUP_CHAT_ID:
        return
    today = local_today()
    this_month_start = today.replace(day=1)
    last_month_start = (this_month_start - timedelta(days=1)).replace(day=1)

    star_rows = leaderboard(last_month_start, limit=1, until_date=this_month_start)
    if not star_rows:
        return  # nobody logged anything last month — nothing to award
    star = star_rows[0]

    totals = batch_totals(last_month_start, until_date=this_month_start)
    if not totals:
        return
    pioneer_batch = max(totals, key=totals.get)
    pioneer_minutes = totals[pioneer_batch]

    record_monthly_titles(
        last_month_start,
        star["user_id"],
        star["name"],
        star["batch"],
        star["total"],
        pioneer_batch,
        pioneer_minutes,
    )

    batch_tag = f" [{star['batch']}]" if star["batch"] else ""
    text = (
        "🏆 ألقاب الشهر الماضي:\n\n"
        f"⭐ نجم الشهر: \u200e{star['name']}{batch_tag} — {star['total']} دقيقة\n"
        f"🌲 رواد الشهر: {pioneer_batch} — {pioneer_minutes} دقيقة إجمالية"
    )
    await context.bot.send_message(chat_id=GROUP_CHAT_ID, text=text, **_topic_kwargs(TOPIC_ACHIEVEMENTS_ID))


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main():
    if not BOT_TOKEN:
        raise SystemExit("Set the BOT_TOKEN environment variable first.")

    init_db()

    async def post_init(app: Application):
        await start_ws_server(app)

    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    app.add_handler(CommandHandler("register", cmd_register))
    app.add_handler(CommandHandler("setname", cmd_setname))
    app.add_handler(CommandHandler("setschedule", cmd_setschedule))
    app.add_handler(CommandHandler("testschedule", cmd_testschedule))
    app.add_handler(CommandHandler("checkschedule", cmd_checkschedule))
    app.add_handler(CommandHandler("postscheduletoday", cmd_postscheduletoday))
    app.add_handler(CommandHandler("testpoll", cmd_testpoll))
    app.add_handler(CommandHandler("enablescheduleposts", cmd_enablescheduleposts))
    app.add_handler(CommandHandler("pausescheduleposts", cmd_pausescheduleposts))
    app.add_handler(CommandHandler("setcollegehours", cmd_setcollegehours))
    app.add_handler(CommandHandler("exammode", cmd_exammode))
    app.add_handler(CommandHandler("findpartner", cmd_findpartner))
    app.add_handler(CommandHandler("me", cmd_me))
    app.add_handler(CommandHandler("mycard", cmd_mycard))
    app.add_handler(CommandHandler("mylink", cmd_mylink))
    app.add_handler(CommandHandler("backupnow", cmd_backupnow))
    app.add_handler(CommandHandler("impact", cmd_impact))
    app.add_handler(CommandHandler("autohost", cmd_autohost))
    app.add_handler(CommandHandler("testroom", cmd_testroom))
    app.add_handler(CommandHandler("compare", cmd_compare))
    app.add_handler(CommandHandler("motivate", cmd_motivate))
    app.add_handler(CommandHandler("mytree", cmd_mytree))
    app.add_handler(CommandHandler("coffee", cmd_coffee))
    app.add_handler(CommandHandler("log", cmd_log))
    app.add_handler(CommandHandler("strike", cmd_strike))
    app.add_handler(CommandHandler("strikes", cmd_strikes))
    app.add_handler(CommandHandler("setforestname", cmd_setforestname))
    app.add_handler(CommandHandler("blockmember", cmd_blockmember))
    app.add_handler(CommandHandler("unblockmember", cmd_unblockmember))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("nextsession", cmd_nextsession))
    app.add_handler(CommandHandler("leaderboard", cmd_leaderboard))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_session_done))
    # group=1: both this and the "تم" handler above match the same TEXT
    # filter, and a single group only runs the first match by default —
    # a different group makes BOTH actually process every text message.
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_session_link), group=1)
    # group=2: catches ANY message type (text, photos, etc.) in the
    # suggestions topic specifically — separate group so it runs
    # independently of the other two text handlers above.
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, handle_suggestion_cooldown), group=2)
    app.add_handler(CallbackQueryHandler(handle_callback))

    # Schedule automated posts (times are local per TZ_OFFSET_HOURS, expressed as UTC here)
    jq = app.job_queue
    # Daily summary at 23:00 local
    jq.run_daily(job_daily_summary, time=dtime(hour=(23 - TZ_OFFSET_HOURS) % 24))
    # Daily "which tree" poll at 17:00 local
    jq.run_daily(job_daily_poll, time=dtime(hour=(17 - TZ_OFFSET_HOURS) % 24))
    # Weekly leaderboard every Saturday at 23:30 local. NOTE: python-telegram-bot
    # 20+ numbers days 0=Sunday … 6=Saturday (NOT Python's Monday=0), and the
    # time below is in UTC — 20:30 UTC is still the same weekday as 23:30 local.
    # This used to say days=(5,), which is FRIDAY, so the "weekly" result was
    # posted a day early and missed every Saturday's study time.
    jq.run_daily(
        job_weekly_leaderboard,
        time=dtime(hour=(23 - TZ_OFFSET_HOURS) % 24, minute=30),
        days=(6,),
    )
    # Monthly recap on the 1st at 09:00 local
    jq.run_monthly(job_monthly_recap, when=dtime(hour=(9 - TZ_OFFSET_HOURS) % 24), day=1)
    # Monthly titles (نجم الشهر / رواد الشهر) for the month that just ended, right after the recap above
    jq.run_monthly(job_monthly_titles, when=dtime(hour=(9 - TZ_OFFSET_HOURS) % 24, minute=15), day=1)
    # Personal weekly recap, DM'd individually, Sunday 10:00 local (PTB: 0 = Sunday)
    jq.run_daily(
        job_weekly_personal_recap,
        time=dtime(hour=(10 - TZ_OFFSET_HOURS) % 24),
        days=(0,),
    )
    # Safety-net website sync every 30 minutes, in case a per-log push fails
    jq.run_repeating(job_sync_website, interval=1800, first=60)
    # Full database backup to GitHub once a day at 04:00 local (quiet hour)
    jq.run_daily(job_backup_database, time=dtime(hour=(4 - TZ_OFFSET_HOURS) % 24))
    # Post the day's prayer-aware study-block schedule once, early each morning
    jq.run_daily(job_post_daily_schedule, time=dtime(hour=(0 - TZ_OFFSET_HOURS) % 24, minute=5))
    # Proactive nudge at 21:00 local, while there's still time tonight to
    # save a 7+ day streak that hasn't been logged yet today
    jq.run_daily(job_streak_save_nudge, time=dtime(hour=(21 - TZ_OFFSET_HOURS) % 24))
    # Gentle private nudge for anyone whose 7+ day streak just broke
    jq.run_daily(job_check_streak_breaks, time=dtime(hour=(0 - TZ_OFFSET_HOURS) % 24, minute=15))
    # Check every minute whether a scheduled block is about to start — a 5-min
    # interval caused the ping to arrive just 1 min before (not 5) because the
    # job tick landed at the tail end of the 5-min window every time.
    jq.run_repeating(job_check_schedule_pings, interval=60, first=30)
    jq.run_repeating(job_auto_complete_sessions, interval=300, first=45)

    logger.info("Bot starting...")
    app.run_polling()


if __name__ == "__main__":
    main()
