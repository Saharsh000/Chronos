"""Central configuration, loaded from environment variables (.env).

Nothing timing-related in this bot is hard-coded as a "tick rate" that
needs to keep running to stay accurate - the intervals below only
control how *often* the background tasks poll the database and compare
stored unix-epoch timestamps. The actual elapsed time is always
`current_time - start_time`, computed fresh every time it's needed.
"""
from __future__ import annotations

import datetime as _dt
import os

from dotenv import load_dotenv

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN", "")
PREFIX = os.getenv("COMMAND_PREFIX", ".")
DB_PATH = os.getenv("DB_PATH", "chronos.sqlite3")

# --- Timezone -----------------------------------------------------------------
# Every "day" boundary in this bot (streaks, `.daily`, weekday stats,
# early-bird/night-owl achievements, today/week/month leaderboards) is
# anchored to IST (India Standard Time, UTC+5:30) rather than the
# server's local time or plain UTC. IST has no DST, so a fixed offset
# is correct year-round - no timezone database needed.
IST_OFFSET_MINUTES = 330
IST = _dt.timezone(_dt.timedelta(minutes=IST_OFFSET_MINUTES))
# Same offset, as a SQLite datetime-modifier string, for strftime()/date()
# calls in database.py (SQLite has no timezone database of its own).
IST_SQL_MODIFIER = f"+{IST_OFFSET_MINUTES} minutes"

# The bot's hardcoded developer/owner. This user can run dev-only
# commands (e.g. .addtime, .addxp) in ANY server the bot is in,
# regardless of their roles/permissions there - it's a fixed user id,
# not a Discord permission.
DEV_USER_ID = int(os.getenv("DEV_USER_ID", "798537896201420811"))

# --- Study / XP tuning ------------------------------------------------------
# XP is randomized per completed minute of activity, not a flat rate -
# each full minute rolls a random amount in this range.
XP_MIN_PER_MINUTE = int(os.getenv("XP_MIN_PER_MINUTE", "6"))
XP_MAX_PER_MINUTE = int(os.getenv("XP_MAX_PER_MINUTE", "14"))

# Coins are earned the same way XP is - a random per-minute roll,
# credited incrementally alongside XP (see database.py). Spend them in
# the `.shop` (see utils/economy.py for the catalog).
COINS_MIN_PER_MINUTE = int(os.getenv("COINS_MIN_PER_MINUTE", "60"))
COINS_MAX_PER_MINUTE = int(os.getenv("COINS_MAX_PER_MINUTE", "120"))

# --- Pets --------------------------------------------------------------------
# Study level (utils/xp.py, NOT pet level) required before `.buypet` works.
PET_UNLOCK_LEVEL = int(os.getenv("PET_UNLOCK_LEVEL", "10"))

# Pet XP is earned the same incremental way user XP/coins are (see
# credit_progress in database.py) - a random per-minute roll, credited
# to whichever pet the user currently has `.equip`ped. Separate range
# from XP_MIN/MAX_PER_MINUTE since pets level on their own (much
# cheaper) curve - see utils/pets.py's xp_required_for_level.
PET_XP_MIN_PER_MINUTE = int(os.getenv("PET_XP_MIN_PER_MINUTE", "1"))
PET_XP_MAX_PER_MINUTE = int(os.getenv("PET_XP_MAX_PER_MINUTE", "3"))

# `.sellfood` refunds this fraction of a food's shop price.
FOOD_SELL_RATE = float(os.getenv("FOOD_SELL_RATE", "0.5"))

# --- Extra coin-earning commands (scaled for 50k+ player economy) ------------
WORK_COOLDOWN_SECONDS = int(os.getenv("WORK_COOLDOWN_SECONDS", str(60 * 60)))
WORK_COINS_MIN = int(os.getenv("WORK_COINS_MIN", "1800"))
WORK_COINS_MAX = int(os.getenv("WORK_COINS_MAX", "3200"))
WORK_XP_MIN = int(os.getenv("WORK_XP_MIN", "30"))
WORK_XP_MAX = int(os.getenv("WORK_XP_MAX", "65"))
WORK_STUDY_THRESHOLD_SECONDS = int(os.getenv("WORK_STUDY_THRESHOLD_SECONDS", str(20 * 60)))
WORK_STUDY_BONUS_PCT = int(os.getenv("WORK_STUDY_BONUS_PCT", "50"))
WORK_SPEED_BONUS_SECONDS = int(os.getenv("WORK_SPEED_BONUS_SECONDS", "12"))
WORK_SPEED_BONUS_PCT = int(os.getenv("WORK_SPEED_BONUS_PCT", "25"))
WORK_STREAK_STEP_PCT = int(os.getenv("WORK_STREAK_STEP_PCT", "5"))
WORK_STREAK_MAX_PCT = int(os.getenv("WORK_STREAK_MAX_PCT", "30"))
WORK_PENDING_TTL_SECONDS = int(os.getenv("WORK_PENDING_TTL_SECONDS", str(10 * 60)))
WORK_ABANDON_COOLDOWN_SECONDS = int(os.getenv("WORK_ABANDON_COOLDOWN_SECONDS", str(5 * 60)))

# `.beg` - a much shorter cooldown than `.work`, smaller (and sometimes
# zero) payout, purely for flavor/frequent small top-ups.
BEG_COOLDOWN_SECONDS = int(os.getenv("BEG_COOLDOWN_SECONDS", str(10 * 60)))
BEG_COINS_MIN = int(os.getenv("BEG_COINS_MIN", "400"))
BEG_COINS_MAX = int(os.getenv("BEG_COINS_MAX", "1200"))
BEG_FAIL_CHANCE = float(os.getenv("BEG_FAIL_CHANCE", "0.25"))

# --- Streak break penalty ----------------------------------------------------
# When a study streak resets (missed more than 1 day without a Streak
# Freeze), the user loses coins proportional to the streak they just
# lost. The formula is: min(old_streak * STREAK_BREAK_COINS_PER_DAY, STREAK_BREAK_COINS_CAP)
# Set STREAK_BREAK_COINS_PER_DAY to 0 to disable the penalty entirely.
STREAK_BREAK_COINS_PER_DAY = int(os.getenv("STREAK_BREAK_COINS_PER_DAY", "150"))
STREAK_BREAK_COINS_CAP = int(os.getenv("STREAK_BREAK_COINS_CAP", "15000"))

WEEKLY_COOLDOWN_SECONDS = int(os.getenv("WEEKLY_COOLDOWN_SECONDS", str(7 * 24 * 60 * 60)))
WEEKLY_COINS_MIN = int(os.getenv("WEEKLY_COINS_MIN", "40000"))
WEEKLY_COINS_MAX = int(os.getenv("WEEKLY_COINS_MAX", "80000"))

# --- AFK check-in system -----------------------------------------------------
# Every CHECKIN_INTERVAL_MINUTES of inactivity, the bot asks "are you
# still here?". If there's no response within AFK_GRACE_MINUTES, the
# session is ended automatically.
CHECKIN_INTERVAL_MINUTES = int(os.getenv("CHECKIN_INTERVAL_MINUTES", "25"))
AFK_GRACE_MINUTES = int(os.getenv("AFK_GRACE_MINUTES", "25"))
CHECKIN_EMOJI = "\u2705"  # ✅

# How often (seconds) the session monitor wakes up. Each tick it does
# two things, both purely by comparing stored timestamps read fresh
# from the database - it never accumulates anything itself:
#   1. Rolls any newly-completed whole minutes of an active session's
#      time/XP into the user's permanent stats (see credit_progress
#      in database.py) - this is what makes `.stats` update in near
#      real time instead of only once a session ends.
#   2. Checks `now - last_checkin` / `now - prompt_sent_at` against
#      the AFK thresholds above.
SESSION_MONITOR_INTERVAL_SECONDS = int(os.getenv("SESSION_MONITOR_INTERVAL_SECONDS", "30"))

# --- Pomodoro -----------------------------------------------------------------
POMODORO_FOCUS_MINUTES = int(os.getenv("POMODORO_FOCUS_MINUTES", "25"))
POMODORO_BREAK_MINUTES = int(os.getenv("POMODORO_BREAK_MINUTES", "5"))
POMODORO_LONG_BREAK_MINUTES = int(os.getenv("POMODORO_LONG_BREAK_MINUTES", "15"))
POMODORO_CYCLES_BEFORE_LONG_BREAK = int(os.getenv("POMODORO_CYCLES_BEFORE_LONG_BREAK", "4"))
POMODORO_MONITOR_INTERVAL_SECONDS = int(os.getenv("POMODORO_MONITOR_INTERVAL_SECONDS", "15"))

# --- CJA (Chronos JEE API) & Trivia -------------------------------------------
CJA_URL = os.getenv("CJA_URL", "").rstrip("/")
CJA_KEY = os.getenv("CJA_KEY", "")
TRIVIA_COOLDOWN_SECONDS = int(os.getenv("TRIVIA_COOLDOWN_SECONDS", "10"))
TRIVIA_MAIN_TIME_LIMIT = int(os.getenv("TRIVIA_MAIN_TIME_LIMIT", "60"))
TRIVIA_ADVANCED_TIME_LIMIT = int(os.getenv("TRIVIA_ADVANCED_TIME_LIMIT", "90"))


def validate() -> None:
    """Fail fast with a clear message if required config is missing/invalid."""
    if not TOKEN:
        raise RuntimeError(
            "DISCORD_TOKEN is not set. Copy .env.example to .env and fill in your bot token."
        )
    if XP_MIN_PER_MINUTE > XP_MAX_PER_MINUTE:
        raise RuntimeError("XP_MIN_PER_MINUTE cannot be greater than XP_MAX_PER_MINUTE.")
    if COINS_MIN_PER_MINUTE > COINS_MAX_PER_MINUTE:
        raise RuntimeError("COINS_MIN_PER_MINUTE cannot be greater than COINS_MAX_PER_MINUTE.")


# --- Chronos Web (browser dashboard that shares this bot's database) ---------
# The web server runs *inside* the bot process (see cogs/web.py + web/), so it
# talks to the very same `bot.db` connection - there is no second database and
# nothing to sync. Sessions started/stopped on the site are mirrored to Discord
# exactly like `.start` / `.stop`, and AFK prompts / level-ups / etc. reach both.
WEB_ENABLED = os.getenv("WEB_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")
WEB_HOST = os.getenv("WEB_HOST", "0.0.0.0")
WEB_PORT = int(os.getenv("WEB_PORT", "8080"))
WEB_BASE_URL = os.getenv("WEB_BASE_URL", "https://chronos.fadehost.app").rstrip("/")
# Signs login cookies. If unset, a stable secret is derived from DISCORD_TOKEN
# (never exposed). Set WEB_SECRET explicitly if you ever rotate the bot token
# and don't want everyone logged out.
WEB_SECRET = os.getenv("WEB_SECRET", "")
# Optional "Login with Discord" (OAuth2, `identify` scope). Without these the
# site still works: users sign in with the `.weblogin` command (one-time link).
DISCORD_CLIENT_ID = os.getenv("DISCORD_CLIENT_ID", "")
DISCORD_CLIENT_SECRET = os.getenv("DISCORD_CLIENT_SECRET", "")
# Chronos is only used in ONE server (the bot sits in a few others). The site only
# lists / serves that server. Match by id (WEB_GUILD_ID) or, by default, by name.
# If the named server can't be found the lock is skipped (and logged) instead of
# locking everybody out.
WEB_GUILD_ID = int(os.getenv("WEB_GUILD_ID", "0") or 0)
WEB_GUILD_NAME = os.getenv("WEB_GUILD_NAME", "bored af").strip()
# Local testing only: enables /auth/dev. NEVER enable on the live host.
WEB_DEV_MODE = os.getenv("WEB_DEV_MODE", "0").strip().lower() in ("1", "true", "yes", "on")

# --- Halloween Event ---------------------------------------------------------
# Set HALLOWEEN_EVENT=0 in .env / hosting env to turn off new drops & pass progress.
# Set HALLOWEEN_COG_ENABLED=0 once the 24h grace period ends to unload the commands.
HALLOWEEN_EVENT = os.getenv("HALLOWEEN_EVENT", "0").strip().lower() in ("1", "true", "yes", "on")
HALLOWEEN_COG_ENABLED = os.getenv("HALLOWEEN_COG_ENABLED", "1").strip().lower() in ("1", "true", "yes", "on")
