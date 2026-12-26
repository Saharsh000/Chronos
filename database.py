"""Async SQLite persistence layer.

DESIGN NOTE (important):
Every duration this bot reports is computed as `current_time - start_time`
(or `- last_checkin`, `- phase_start`, `- credited_seconds`, etc.) using
integer unix-epoch timestamps that are written to disk the moment
they're known. Nothing here relies on an in-memory counter that
increments while the process runs. That means:

  * A crash or restart loses nothing - `start_time` is already on disk.
  * A missed tick in a polling loop doesn't cause drift - the next tick
    just re-reads `now` and `start_time` and computes the same correct
    answer it always would have.
  * On boot, `cogs/sessions.py` simply reports whichever sessions are
    still marked active in the database and lets them keep running -
    since sessions are only ever started/stopped by the `.start`/`.stop`
    commands or an AFK timeout (never by voice presence), there is
    nothing to reconcile against live voice state anymore.

INCREMENTAL XP/TIME CREDITING:
XP is randomized per completed minute of activity (config.XP_MIN_PER_MINUTE
/ XP_MAX_PER_MINUTE), and it is rolled into a user's permanent stats
*while the session is still running* - every polling tick, any whole
minutes that have newly elapsed get credited immediately via
`credit_progress()`. This is still just `current_time - start_time`
math (compared against how much has already been credited), so it's
just as restart-safe as everything else - it's what makes `.stats`
update within roughly a minute of studying instead of only once a
session ends.

Coins ride along the exact same incremental path as XP (see
`_random_minute_coins` / `_apply_time_and_xp`), and confirmed study
time also rolls into the daily streak (`_record_study_activity`),
which is why streaks/coins/XP all update live together instead of
only when a session ends.

MIGRATIONS: this module is an *update* to an existing schema, and per
the project owner it needs to keep working against a database file
that already exists from the previous version. `SCHEMA` below only
ever adds new tables (`CREATE TABLE IF NOT EXISTS`), and `_migrate()`
adds any new columns to pre-existing tables with `ALTER TABLE ... ADD
COLUMN` guarded by a `PRAGMA table_info` check - nothing here ever
drops or rewrites a column, so old data is preserved untouched.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import random
import time
from typing import Any, Optional

import aiosqlite

import config
from utils import economy, streaks, work_tasks
from utils import food as food_catalog
from utils import halloween as halloween_catalog
from utils import lab as lab_catalog
from utils import pets as pet_catalog
from utils.achievements import Achievement
from utils.achievements import evaluate as evaluate_achievements
from utils.xp import TIERS, level_from_xp

log = logging.getLogger("database")

SCHEMA = """
CREATE TABLE IF NOT EXISTS guild_config (
    guild_id            INTEGER PRIMARY KEY,
    checkin_channel_id  INTEGER,
    pomodoro_channel_id INTEGER,
    physics_channel_id  INTEGER,
    chemistry_channel_id INTEGER,
    maths_channel_id    INTEGER
);

CREATE TABLE IF NOT EXISTS user_stats (
    user_id          INTEGER NOT NULL,
    guild_id         INTEGER NOT NULL,
    total_seconds    INTEGER NOT NULL DEFAULT 0,
    xp               INTEGER NOT NULL DEFAULT 0,
    level            INTEGER NOT NULL DEFAULT 0,
    sessions_count   INTEGER NOT NULL DEFAULT 0,
    last_session_end INTEGER,
    PRIMARY KEY (user_id, guild_id)
);

CREATE TABLE IF NOT EXISTS subject_stats (
    user_id        INTEGER NOT NULL,
    guild_id       INTEGER NOT NULL,
    subject        TEXT NOT NULL,
    total_seconds  INTEGER NOT NULL DEFAULT 0,
    sessions_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, guild_id, subject)
);

CREATE TABLE IF NOT EXISTS sessions (
    session_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id           INTEGER NOT NULL,
    guild_id          INTEGER NOT NULL,
    channel_id        INTEGER,            -- nullable: sessions no longer require voice
    subject           TEXT,               -- 'physics' | 'chemistry' | 'maths' | NULL
    start_time        INTEGER NOT NULL,   -- unix epoch seconds; source of truth
    last_checkin      INTEGER NOT NULL,   -- unix epoch seconds of last confirmed activity
    prompt_sent_at    INTEGER,            -- unix epoch seconds an AFK prompt was sent (NULL = none pending)
    prompt_message_id INTEGER,
    prompt_channel_id INTEGER,
    credited_seconds  INTEGER NOT NULL DEFAULT 0,  -- how much of this session is already in user_stats
    credited_xp       INTEGER NOT NULL DEFAULT 0,  -- total XP already rolled in for this session
    status            TEXT NOT NULL DEFAULT 'active',  -- active | ended
    end_time          INTEGER,
    elapsed_seconds   INTEGER,
    end_reason        TEXT
);

CREATE INDEX IF NOT EXISTS idx_sessions_active
    ON sessions (user_id, guild_id, status);

CREATE TABLE IF NOT EXISTS session_log (
    log_id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id          INTEGER NOT NULL,
    guild_id         INTEGER NOT NULL,
    channel_id       INTEGER,
    subject          TEXT,
    start_time       INTEGER NOT NULL,
    end_time         INTEGER NOT NULL,
    duration_seconds INTEGER NOT NULL,
    xp_earned        INTEGER NOT NULL,
    end_reason       TEXT
);

CREATE INDEX IF NOT EXISTS idx_session_log_lookup
    ON session_log (guild_id, user_id, start_time);

CREATE INDEX IF NOT EXISTS idx_session_log_subject
    ON session_log (guild_id, subject, start_time);

CREATE TABLE IF NOT EXISTS pomodoro_sessions (
    channel_id          INTEGER PRIMARY KEY,
    guild_id            INTEGER NOT NULL,
    announce_channel_id INTEGER,
    phase               TEXT NOT NULL DEFAULT 'focus',  -- focus | break | long_break
    phase_start         INTEGER NOT NULL,               -- unix epoch seconds; source of truth
    phase_duration      INTEGER NOT NULL,
    cycle_count         INTEGER NOT NULL DEFAULT 0,
    active              INTEGER NOT NULL DEFAULT 1
);

-- Coin balances. Coins are earned the same incremental way XP is (see
-- _random_minute_coins / credit_progress). lifetime_earned only ever
-- goes up (spending doesn't reduce it) - it's what economy-themed
-- achievements and the Hall of Fame "Richest" record check against.
CREATE TABLE IF NOT EXISTS user_currency (
    user_id           INTEGER NOT NULL,
    guild_id          INTEGER NOT NULL,
    coins             INTEGER NOT NULL DEFAULT 0,
    lifetime_earned   INTEGER NOT NULL DEFAULT 0,
    boxes_opened      INTEGER NOT NULL DEFAULT 0,
    items_purchased   INTEGER NOT NULL DEFAULT 0,
    candy             INTEGER NOT NULL DEFAULT 0,
    mbox_open_date    TEXT,
    mbox_opened_today INTEGER NOT NULL DEFAULT 0,
    mbox_buy_date     TEXT,
    mbox_bought_today INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, guild_id)
);

CREATE INDEX IF NOT EXISTS idx_currency_guild ON user_currency (guild_id, lifetime_earned);

-- Shop purchases. `quantity` doubles as "owned" for one-time unlocks
-- (titles) and as stacked charges for consumables/boosts.
CREATE TABLE IF NOT EXISTS user_inventory (
    user_id    INTEGER NOT NULL,
    guild_id   INTEGER NOT NULL,
    item_id    TEXT NOT NULL,
    quantity   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, guild_id, item_id)
);

-- Timed effects from activated boosts (see utils/economy.py SHOP_ITEMS
-- "boost" entries). `credit_progress` checks this table on every tick
-- and multiplies that tick's XP/coin roll while an effect is active.
CREATE TABLE IF NOT EXISTS user_effects (
    user_id    INTEGER NOT NULL,
    guild_id   INTEGER NOT NULL,
    effect_id  TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    multiplier INTEGER NOT NULL DEFAULT 2,
    PRIMARY KEY (user_id, guild_id, effect_id)
);

-- `.daily` claim tracking. Deliberately separate from the study
-- streak in user_stats - this one tracks consecutive daily *claims*,
-- not days actually spent studying.
CREATE TABLE IF NOT EXISTS user_daily (
    user_id         INTEGER NOT NULL,
    guild_id        INTEGER NOT NULL,
    last_claim_date TEXT,
    daily_streak    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, guild_id)
);

CREATE TABLE IF NOT EXISTS achievements_unlocked (
    user_id        INTEGER NOT NULL,
    guild_id       INTEGER NOT NULL,
    achievement_id TEXT NOT NULL,
    unlocked_at    INTEGER NOT NULL,
    PRIMARY KEY (user_id, guild_id, achievement_id)
);

CREATE INDEX IF NOT EXISTS idx_achievements_guild ON achievements_unlocked (guild_id, user_id);

-- Manually-logged study progress: chapter/subtopic completions
-- (validated against utils/syllabus.py), book completions, PYQ
-- (previous-year-questions) years, and revision passes. Users log
-- these themselves (see cogs/progress.py) - unlike time/XP/coins,
-- there's no way to infer them automatically.
CREATE TABLE IF NOT EXISTS user_milestones (
    milestone_id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      INTEGER NOT NULL,
    guild_id     INTEGER NOT NULL,
    type         TEXT NOT NULL,   -- 'chapter' | 'subtopic' | 'book' | 'pyq' | 'revision'
    subject      TEXT,            -- free text; not restricted to physics/chemistry/maths
    chapter      TEXT,            -- parent chapter name (used by 'subtopic' logs)
    label        TEXT NOT NULL,   -- chapter/subtopic/book name, PYQ year, or revision number
    logged_at    INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_milestones_user ON user_milestones (user_id, guild_id, type);

-- Dev-configurable branding, per server: rename tiers (utils/xp.py's
-- TIERS is still the global default/fallback) and add extra
-- purchasable profile tags/titles on top of utils/economy.py's
-- built-in SHOP_ITEMS. See cogs/customization.py (dev-only).
CREATE TABLE IF NOT EXISTS guild_tier_overrides (
    guild_id INTEGER NOT NULL,
    level    INTEGER NOT NULL,
    name     TEXT NOT NULL,
    PRIMARY KEY (guild_id, level)
);

CREATE TABLE IF NOT EXISTS guild_custom_tags (
    guild_id   INTEGER NOT NULL,
    item_id    TEXT NOT NULL,
    title_text TEXT NOT NULL,
    price      INTEGER NOT NULL,
    PRIMARY KEY (guild_id, item_id)
);

-- Active / tracked work shift challenges & streaks for `.work` / `.grind`
CREATE TABLE IF NOT EXISTS user_work (
    user_id            INTEGER NOT NULL,
    guild_id           INTEGER NOT NULL,
    work_streak        INTEGER NOT NULL DEFAULT 0,
    total_shifts       INTEGER NOT NULL DEFAULT 0,
    shifts_passed      INTEGER NOT NULL DEFAULT 0,
    pending_task_json  TEXT,
    pending_started_at INTEGER,
    pending_expires_at INTEGER,
    PRIMARY KEY (user_id, guild_id)
);

-- Owned pets - see utils/pets.py for the species catalog. One row per
-- (user, guild, species): a species is a one-time unlock (like a
-- shop title), so there's never more than one copy of the same
-- species per user. `equipped` is exclusive per (user, guild) and is
-- enforced in application code (equip_pet() clears any other row
-- before setting the new one), not by the schema.
CREATE TABLE IF NOT EXISTS user_pets (
    user_id          INTEGER NOT NULL,
    guild_id         INTEGER NOT NULL,
    species_id       TEXT NOT NULL,
    nickname         TEXT NOT NULL,
    level            INTEGER NOT NULL DEFAULT 1,
    xp               INTEGER NOT NULL DEFAULT 0,
    equipped         INTEGER NOT NULL DEFAULT 0,
    acquired_at      INTEGER NOT NULL,
    mega_form        TEXT,
    mega_prompt_sent INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, guild_id, species_id)
);

CREATE INDEX IF NOT EXISTS idx_user_pets_equipped ON user_pets (user_id, guild_id, equipped);

-- Per-pet Mega Evolution quest state (unlocked at pet level 75).
CREATE TABLE IF NOT EXISTS pet_mega_quests (
    user_id            INTEGER NOT NULL,
    guild_id           INTEGER NOT NULL,
    species_id         TEXT NOT NULL,
    choice             TEXT,
    target_form        TEXT,
    quest_type         TEXT,
    progress           INTEGER NOT NULL DEFAULT 0,
    target             INTEGER NOT NULL DEFAULT 0,
    secondary_type     TEXT,
    secondary_progress INTEGER NOT NULL DEFAULT 0,
    secondary_target   INTEGER NOT NULL DEFAULT 0,
    status             TEXT NOT NULL DEFAULT 'pending_choice', -- 'pending_choice' | 'active' | 'completed'
    created_at         INTEGER NOT NULL,
    updated_at         INTEGER NOT NULL,
    PRIMARY KEY (user_id, guild_id, species_id)
);

-- Generic per-(user, guild, cooldown) timestamp store for the extra
-- coin-earning commands (`.work` / `.weekly` - see cogs/economy.py).
-- Kept generic so a future cooldown-based command doesn't need its
-- own table.
CREATE TABLE IF NOT EXISTS user_cooldowns (
    user_id     INTEGER NOT NULL,
    guild_id    INTEGER NOT NULL,
    cooldown_id TEXT NOT NULL,
    last_used   INTEGER NOT NULL,
    PRIMARY KEY (user_id, guild_id, cooldown_id)
);

-- Incubator slots for hatching eggs via study progress.
-- Up to 2 slots per user per server. credited_seconds increases with active study time.
CREATE TABLE IF NOT EXISTS user_incubator (
    user_id           INTEGER NOT NULL,
    guild_id          INTEGER NOT NULL,
    slot              INTEGER NOT NULL,
    egg_id            TEXT NOT NULL,
    started_at        INTEGER NOT NULL,
    required_seconds  INTEGER NOT NULL,
    credited_seconds  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, guild_id, slot)
);

-- Halloween Seasonal Event: Jack-o'-Lantern Season Pass
CREATE TABLE IF NOT EXISTS halloween_pass (
    user_id           INTEGER NOT NULL,
    guild_id          INTEGER NOT NULL,
    study_seconds     INTEGER NOT NULL DEFAULT 0,
    claimed_level     INTEGER NOT NULL DEFAULT 0,
    created_at        INTEGER NOT NULL,
    updated_at        INTEGER NOT NULL,
    PRIMARY KEY (user_id, guild_id)
);

-- JEE Trivia Statistics & Leaderboard
CREATE TABLE IF NOT EXISTS user_trivia_stats (
    user_id              INTEGER NOT NULL,
    guild_id             INTEGER NOT NULL,
    questions_attempted  INTEGER NOT NULL DEFAULT 0,
    questions_correct    INTEGER NOT NULL DEFAULT 0,
    total_marks          INTEGER NOT NULL DEFAULT 0,
    total_coins_won      INTEGER NOT NULL DEFAULT 0,
    current_streak       INTEGER NOT NULL DEFAULT 0,
    best_streak          INTEGER NOT NULL DEFAULT 0,
    last_played_at       INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, guild_id)
);

CREATE INDEX IF NOT EXISTS idx_trivia_guild_marks ON user_trivia_stats (guild_id, total_marks DESC);

-- Top 3 Leaderboard Daily Dawn Perks
CREATE TABLE IF NOT EXISTS top3_daily_claims (
    user_id     INTEGER NOT NULL,
    guild_id    INTEGER NOT NULL,
    rank        INTEGER NOT NULL,
    claim_date  TEXT NOT NULL,
    claimed_at  INTEGER NOT NULL,
    PRIMARY KEY (user_id, guild_id, claim_date)
);

-- Chronotes: User Notes Suite
CREATE TABLE IF NOT EXISTS user_notes (
    note_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    guild_id    INTEGER NOT NULL,
    title       TEXT NOT NULL,
    subject     TEXT NOT NULL DEFAULT 'General',
    content     TEXT NOT NULL,
    image_url   TEXT,
    is_pinned   INTEGER NOT NULL DEFAULT 0,
    color_hex   TEXT NOT NULL DEFAULT '#38BDF8',
    created_at  INTEGER NOT NULL,
    updated_at  INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_user_notes_lookup ON user_notes (user_id, guild_id, subject);
CREATE INDEX IF NOT EXISTS idx_user_notes_pinned ON user_notes (user_id, guild_id, is_pinned DESC, updated_at DESC);

-- JEE Trivia Pre-Generator Question Cache
CREATE TABLE IF NOT EXISTS trivia_question_cache (
    id            TEXT PRIMARY KEY,
    subject_id    TEXT NOT NULL,
    chapter_id    TEXT NOT NULL,
    topic_id      TEXT NOT NULL,
    question_data TEXT NOT NULL,
    created_at    INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_trivia_cache_subject ON trivia_question_cache (subject_id);
CREATE INDEX IF NOT EXISTS idx_trivia_cache_chapter ON trivia_question_cache (chapter_id);
CREATE INDEX IF NOT EXISTS idx_trivia_cache_topic ON trivia_question_cache (topic_id);
CREATE INDEX IF NOT EXISTS idx_trivia_cache_lookup ON trivia_question_cache (subject_id, chapter_id, topic_id);

CREATE TABLE IF NOT EXISTS bot_kv_store (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Lab: unlock tracking (one row per user per guild once they pay 60,000 and have >=30h chemistry)
CREATE TABLE IF NOT EXISTS lab_unlocks (
    user_id     INTEGER NOT NULL,
    guild_id    INTEGER NOT NULL,
    unlocked_at INTEGER NOT NULL,
    PRIMARY KEY (user_id, guild_id)
);

-- Lab: element inventory (capped at 500 per element)
CREATE TABLE IF NOT EXISTS lab_elements (
    user_id  INTEGER NOT NULL,
    guild_id INTEGER NOT NULL,
    element  TEXT NOT NULL,
    quantity INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, guild_id, element)
);

-- Lab: synthesized compound collection (counts, not consumed)
CREATE TABLE IF NOT EXISTS lab_compounds (
    user_id          INTEGER NOT NULL,
    guild_id         INTEGER NOT NULL,
    compound_id      TEXT NOT NULL,
    times_crafted    INTEGER NOT NULL DEFAULT 0,
    first_crafted_at INTEGER,
    PRIMARY KEY (user_id, guild_id, compound_id)
);

-- Lab: per-IST-day caps/state (repeat coin cap, OC minutes for rate cap)
CREATE TABLE IF NOT EXISTS lab_daily (
    user_id      INTEGER NOT NULL,
    guild_id     INTEGER NOT NULL,
    date_ist     TEXT NOT NULL,         -- YYYY-MM-DD in IST
    repeat_coins INTEGER NOT NULL DEFAULT 0,
    oc_minutes   INTEGER NOT NULL DEFAULT 0,  -- credited OC minutes today (for 6h/day cap)
    PRIMARY KEY (user_id, guild_id, date_ist)
);

-- Lab: server-wide first discoverer per compound
CREATE TABLE IF NOT EXISTS lab_discoveries (
    guild_id      INTEGER NOT NULL,
    compound_id   TEXT NOT NULL,
    user_id       INTEGER NOT NULL,
    discovered_at INTEGER NOT NULL,
    PRIMARY KEY (guild_id, compound_id)
);
"""

# Columns added to `user_stats` after its original release. Applied by
# _migrate() via ALTER TABLE so an existing database file (from before
# this update) gains them without losing any existing data.
USER_STATS_MIGRATIONS: dict[str, str] = {
    "current_streak": "ALTER TABLE user_stats ADD COLUMN current_streak INTEGER NOT NULL DEFAULT 0",
    "longest_streak": "ALTER TABLE user_stats ADD COLUMN longest_streak INTEGER NOT NULL DEFAULT 0",
    "last_active_date": "ALTER TABLE user_stats ADD COLUMN last_active_date TEXT",
    "equipped_title": "ALTER TABLE user_stats ADD COLUMN equipped_title TEXT",
}

# Same idea for `sessions` - tracks live-credited coins the same way
# `credited_xp` already tracked live-credited XP, so `.stop` can show
# total coins earned for the session that just ended.
SESSIONS_MIGRATIONS: dict[str, str] = {
    "credited_coins": "ALTER TABLE sessions ADD COLUMN credited_coins INTEGER NOT NULL DEFAULT 0",
    "track": "ALTER TABLE sessions ADD COLUMN track TEXT",
    "credited_elements": "ALTER TABLE sessions ADD COLUMN credited_elements TEXT",
}

# Halloween Event: Seasonal currency (Candy) & Mystery Box daily limits
USER_CURRENCY_MIGRATIONS: dict[str, str] = {
    "candy": "ALTER TABLE user_currency ADD COLUMN candy INTEGER NOT NULL DEFAULT 0",
    "mbox_open_date": "ALTER TABLE user_currency ADD COLUMN mbox_open_date TEXT",
    "mbox_opened_today": "ALTER TABLE user_currency ADD COLUMN mbox_opened_today INTEGER NOT NULL DEFAULT 0",
    "mbox_buy_date": "ALTER TABLE user_currency ADD COLUMN mbox_buy_date TEXT",
    "mbox_bought_today": "ALTER TABLE user_currency ADD COLUMN mbox_bought_today INTEGER NOT NULL DEFAULT 0",
}

USER_PETS_MIGRATIONS: dict[str, str] = {
    "mega_form": "ALTER TABLE user_pets ADD COLUMN mega_form TEXT",
    "mega_prompt_sent": "ALTER TABLE user_pets ADD COLUMN mega_prompt_sent INTEGER NOT NULL DEFAULT 0",
}

PET_MEGA_QUESTS_MIGRATIONS: dict[str, str] = {
    "secondary_type": "ALTER TABLE pet_mega_quests ADD COLUMN secondary_type TEXT",
    "secondary_progress": "ALTER TABLE pet_mega_quests ADD COLUMN secondary_progress INTEGER NOT NULL DEFAULT 0",
    "secondary_target": "ALTER TABLE pet_mega_quests ADD COLUMN secondary_target INTEGER NOT NULL DEFAULT 0",
}


def _random_minute_xp(minutes: int) -> int:
    """Randomized XP for `minutes` worth of activity - one independent
    roll per minute, summed. Returns 0 for minutes <= 0."""
    if minutes <= 0:
        return 0
    return sum(
        random.randint(config.XP_MIN_PER_MINUTE, config.XP_MAX_PER_MINUTE)
        for _ in range(minutes)
    )


def _random_minute_coins(minutes: int) -> int:
    """Randomized coins for `minutes` worth of activity - mirrors
    _random_minute_xp above, on its own config range."""
    if minutes <= 0:
        return 0
    return sum(
        random.randint(config.COINS_MIN_PER_MINUTE, config.COINS_MAX_PER_MINUTE)
        for _ in range(minutes)
    )


def _random_minute_pet_xp(minutes: int) -> int:
    """Randomized pet XP for `minutes` worth of activity - mirrors
    _random_minute_xp/_random_minute_coins above. This is what makes
    studying feed your equipped pet passively, on top of `.feed`."""
    if minutes <= 0:
        return 0
    return sum(
        random.randint(config.PET_XP_MIN_PER_MINUTE, config.PET_XP_MAX_PER_MINUTE)
        for _ in range(minutes)
    )


class Database:
    def __init__(self, path: str):
        self.path = path
        self._conn: Optional[aiosqlite.Connection] = None

    async def connect(self) -> None:
        self._conn = await aiosqlite.connect(self.path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA busy_timeout=5000;")
        await self._conn.executescript(SCHEMA)
        await self._conn.commit()
        await self._migrate()
        await self._auto_seed()
        await self._normalize_pets_and_seed_mega_quests()
        log.info(f"Connected to SQLite database at '{self.path}' (WAL mode).")

    async def _auto_seed(self) -> None:
        """Seed previous progress if database is empty/fresh or missing currency/stats."""
        seed_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seed_data.sql")
        if not os.path.exists(seed_path):
            return

        cur_curr = await self._conn.execute("SELECT COUNT(*) as count FROM user_currency")
        curr_row = await cur_curr.fetchone()
        curr_count = curr_row["count"] if curr_row else 0

        cur_sess = await self._conn.execute("SELECT COUNT(*) as count FROM sessions")
        sess_row = await cur_sess.fetchone()
        sess_count = sess_row["count"] if sess_row else 0

        cur_stats = await self._conn.execute("SELECT COUNT(*) as count FROM user_stats")
        stats_row = await cur_stats.fetchone()
        stats_count = stats_row["count"] if stats_row else 0

        # Auto-seed if any core data table is empty or missing
        if curr_count == 0 or sess_count == 0 or stats_count == 0:
            log.info("Missing or fresh data detected. Auto-seeding previous progress from seed_data.sql...")
            with open(seed_path, "r", encoding="utf-8") as f:
                seed_sql = f.read()
            await self._conn.executescript(seed_sql)
            await self._conn.commit()
            log.info("Auto-seeding complete! Restored all user progress, streaks, coins, and sessions.")

    async def force_seed(self, target_guild_id: Optional[int] = None) -> dict[str, Any]:
        """Manually execute seed_data.sql, and optionally sync data to target_guild_id."""
        seed_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seed_data.sql")
        if not os.path.exists(seed_path):
            return {"success": False, "reason": "seed_file_missing"}

        with open(seed_path, "r", encoding="utf-8") as f:
            seed_sql = f.read()
        await self.conn.executescript(seed_sql)
        await self.conn.commit()
        await self._normalize_pets_and_seed_mega_quests()

        synced_rows = 0
        if target_guild_id and target_guild_id != 1483039226693030083:
            synced_rows = await self.sync_guild_data(1483039226693030083, target_guild_id)

        stats_cur = await self.conn.execute("SELECT COUNT(*) as count FROM user_stats")
        stats_cnt = (await stats_cur.fetchone())["count"]
        curr_cur = await self.conn.execute("SELECT COUNT(*) as count FROM user_currency")
        curr_cnt = (await curr_cur.fetchone())["count"]
        sess_cur = await self.conn.execute("SELECT COUNT(*) as count FROM sessions")
        sess_cnt = (await sess_cur.fetchone())["count"]
        pet_cur = await self.conn.execute("SELECT COUNT(*) as count FROM user_pets")
        pet_cnt = (await pet_cur.fetchone())["count"]

        return {
            "success": True,
            "user_stats_count": stats_cnt,
            "user_currency_count": curr_cnt,
            "sessions_count": sess_cnt,
            "user_pets_count": pet_cnt,
            "synced_rows_to_target": synced_rows,
        }

    async def sync_guild_data(self, source_guild_id: int, target_guild_id: int) -> int:
        """Copy all user data (stats, currency, inventory, achievements, pets) from one guild to another."""
        tables = [
            "user_stats", "subject_stats", "user_currency", "user_inventory",
            "achievements_unlocked", "user_pets", "pet_mega_quests", "user_daily", "user_cooldowns",
            "halloween_pass", "user_trivia_stats", "user_work", "lab_unlocks", "lab_elements",
            "lab_compounds", "lab_daily", "lab_discoveries",
        ]
        total_synced = 0
        for table in tables:
            cur = await self.conn.execute(f"PRAGMA table_info({table})")
            cols = [row["name"] for row in await cur.fetchall()]
            if "guild_id" not in cols:
                continue
            cols_str = ", ".join(cols)
            cur = await self.conn.execute(f"SELECT {cols_str} FROM {table} WHERE guild_id = ?", (source_guild_id,))
            rows = await cur.fetchall()
            for r in rows:
                r_dict = dict(r)
                r_dict["guild_id"] = target_guild_id
                placeholders = ", ".join(["?"] * len(cols))
                vals = [r_dict[c] for c in cols]
                await self.conn.execute(f"INSERT OR REPLACE INTO {table} ({cols_str}) VALUES ({placeholders})", vals)
                total_synced += 1
        await self.conn.commit()
        return total_synced

    async def _migrate(self) -> None:
        """Add any columns introduced after the initial release to
        existing tables. Safe to run on every startup - each column is
        only added if it isn't already there."""
        await self._migrate_table("user_stats", USER_STATS_MIGRATIONS)
        await self._migrate_table("sessions", SESSIONS_MIGRATIONS)
        await self._migrate_table("user_currency", USER_CURRENCY_MIGRATIONS)
        await self._migrate_table("user_pets", USER_PETS_MIGRATIONS)
        await self._migrate_table("pet_mega_quests", PET_MEGA_QUESTS_MIGRATIONS)
        await self._conn.execute("""
        CREATE TABLE IF NOT EXISTS user_incubator (
            user_id           INTEGER NOT NULL,
            guild_id          INTEGER NOT NULL,
            slot              INTEGER NOT NULL,
            egg_id            TEXT NOT NULL,
            started_at        INTEGER NOT NULL,
            required_seconds  INTEGER NOT NULL,
            credited_seconds  INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (user_id, guild_id, slot)
        );
        """)
        await self._conn.execute("""
        CREATE TABLE IF NOT EXISTS halloween_pass (
            user_id           INTEGER NOT NULL,
            guild_id          INTEGER NOT NULL,
            study_seconds     INTEGER NOT NULL DEFAULT 0,
            claimed_level     INTEGER NOT NULL DEFAULT 0,
            created_at        INTEGER NOT NULL,
            updated_at        INTEGER NOT NULL,
            PRIMARY KEY (user_id, guild_id)
        );
        """)
        await self._conn.execute("""
        CREATE TABLE IF NOT EXISTS user_work (
            user_id            INTEGER NOT NULL,
            guild_id           INTEGER NOT NULL,
            work_streak        INTEGER NOT NULL DEFAULT 0,
            total_shifts       INTEGER NOT NULL DEFAULT 0,
            shifts_passed      INTEGER NOT NULL DEFAULT 0,
            pending_task_json  TEXT,
            pending_started_at INTEGER,
            pending_expires_at INTEGER,
            PRIMARY KEY (user_id, guild_id)
        );
        """)
        await self._conn.execute("""
        CREATE TABLE IF NOT EXISTS user_trivia_stats (
            user_id              INTEGER NOT NULL,
            guild_id             INTEGER NOT NULL,
            questions_attempted  INTEGER NOT NULL DEFAULT 0,
            questions_correct    INTEGER NOT NULL DEFAULT 0,
            total_marks          INTEGER NOT NULL DEFAULT 0,
            total_coins_won      INTEGER NOT NULL DEFAULT 0,
            current_streak       INTEGER NOT NULL DEFAULT 0,
            best_streak          INTEGER NOT NULL DEFAULT 0,
            last_played_at       INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (user_id, guild_id)
        );
        """)
        await self._conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_trivia_guild_marks ON user_trivia_stats (guild_id, total_marks DESC);
        """)
        await self._conn.execute("""
        CREATE TABLE IF NOT EXISTS top3_daily_claims (
            user_id     INTEGER NOT NULL,
            guild_id    INTEGER NOT NULL,
            rank        INTEGER NOT NULL,
            claim_date  TEXT NOT NULL,
            claimed_at  INTEGER NOT NULL,
            PRIMARY KEY (user_id, guild_id, claim_date)
        );
        """)
        await self._conn.execute("""
        CREATE TABLE IF NOT EXISTS user_notes (
            note_id     INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     INTEGER NOT NULL,
            guild_id    INTEGER NOT NULL,
            title       TEXT NOT NULL,
            subject     TEXT NOT NULL DEFAULT 'General',
            content     TEXT NOT NULL,
            image_url   TEXT,
            is_pinned   INTEGER NOT NULL DEFAULT 0,
            color_hex   TEXT NOT NULL DEFAULT '#38BDF8',
            created_at  INTEGER NOT NULL,
            updated_at  INTEGER NOT NULL
        );
        """)
        await self._conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_user_notes_lookup ON user_notes (user_id, guild_id, subject);
        """)
        await self._conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_user_notes_pinned ON user_notes (user_id, guild_id, is_pinned DESC, updated_at DESC);
        """)
        await self._conn.execute("""
        CREATE TABLE IF NOT EXISTS trivia_question_cache (
            id            TEXT PRIMARY KEY,
            subject_id    TEXT NOT NULL,
            chapter_id    TEXT NOT NULL,
            topic_id      TEXT NOT NULL,
            question_data TEXT NOT NULL,
            created_at    INTEGER NOT NULL
        );
        """)
        await self._conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_trivia_cache_subject ON trivia_question_cache (subject_id);
        """)
        await self._conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_trivia_cache_chapter ON trivia_question_cache (chapter_id);
        """)
        await self._conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_trivia_cache_topic ON trivia_question_cache (topic_id);
        """)
        await self._conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_trivia_cache_lookup ON trivia_question_cache (subject_id, chapter_id, topic_id);
        """)
        await self._conn.execute("""
        CREATE TABLE IF NOT EXISTS bot_kv_store (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """)

    async def _migrate_table(self, table: str, migrations: dict[str, str]) -> None:
        cur = await self._conn.execute(f"PRAGMA table_info({table})")
        existing_cols = {row["name"] for row in await cur.fetchall()}
        added = []
        for column, ddl in migrations.items():
            if column not in existing_cols:
                await self._conn.execute(ddl)
                added.append(column)
        if added:
            await self._conn.commit()
            log.info(f"Migrated {table}: added column(s) {', '.join(added)}.")

    async def _normalize_pets_and_seed_mega_quests(self) -> None:
        """Ensure all existing pets use their real species name (no
        nicknames) and seed pending Mega Quests for any Level 75+
        Mega-capable pets that haven't completed a Mega Quest yet."""
        cur = await self._conn.execute(
            "SELECT user_id, guild_id, species_id, nickname, level, mega_form FROM user_pets"
        )
        rows = await cur.fetchall()
        now = int(time.time())
        renamed = 0
        seeded = 0
        for row in rows:
            sid = row["species_id"]
            if sid not in pet_catalog.PETS:
                continue
            real_name = pet_catalog.PETS[sid]["name"]
            if row["nickname"] != real_name:
                await self.conn.execute(
                    "UPDATE user_pets SET nickname = ? WHERE user_id = ? AND guild_id = ? AND species_id = ?",
                    (real_name, row["user_id"], row["guild_id"], sid),
                )
                renamed += 1
            if (
                row["level"] >= pet_catalog.MEGA_LEVEL
                and pet_catalog.has_mega(sid)
                and not row["mega_form"]
            ):
                existed = await self.get_mega_quest(row["user_id"], row["guild_id"], sid)
                await self.ensure_mega_quest(row["user_id"], row["guild_id"], sid, now=now)
                if not existed:
                    seeded += 1
        if renamed or seeded:
            await self.conn.commit()
            log.info(f"Pet migration: normalized {renamed} name(s), seeded {seeded} pending Mega quest(s).")
        # Convert any single-Mega rows that previously had X/Y or pending_choice into the single trial
        cur_mq = await self.conn.execute("SELECT user_id, guild_id, species_id, status, choice FROM pet_mega_quests WHERE status != 'completed'")
        sq = pet_catalog.SINGLE_MEGA_QUEST
        for mq in await cur_mq.fetchall():
            msid = mq["species_id"]
            if msid in pet_catalog.PETS and pet_catalog.has_mega(msid) and not pet_catalog.has_dual_mega(msid):
                target_form = pet_catalog.mega_stages(msid)[0]["name"]
                await self.conn.execute(
                    """
                    UPDATE pet_mega_quests
                    SET choice = 'single', target_form = ?, quest_type = ?,
                        target = ?, secondary_type = NULL, secondary_progress = 0,
                        secondary_target = 0, status = 'active', updated_at = ?
                    WHERE user_id = ? AND guild_id = ? AND species_id = ? AND (choice IS NULL OR choice != 'single')
                    """,
                    (target_form, sq["quest_type"], sq["target"], now, mq["user_id"], mq["guild_id"], msid),
                )
        await self.conn.execute(
            "UPDATE pet_mega_quests SET quest_type = 'trivia_correct', target = ?, progress = 0, updated_at = ? "
            "WHERE status = 'active' AND choice = 'y' AND quest_type = 'milestones'",
            (pet_catalog.MEGA_QUESTS["y"]["target"], now),
        )
        await self.conn.execute(
            "UPDATE pet_mega_quests SET quest_type = 'deep_focus', target = ?, progress = 0, "
            "secondary_type = ?, secondary_progress = 0, secondary_target = ?, updated_at = ? "
            "WHERE status = 'active' AND choice = 'x' AND (secondary_type IS NULL OR secondary_target != ?)",
            (
                pet_catalog.MEGA_QUESTS["x"]["target"],
                pet_catalog.MEGA_QUESTS["x"]["secondary_type"],
                pet_catalog.MEGA_QUESTS["x"]["secondary_target"],
                now,
                pet_catalog.MEGA_QUESTS["x"]["secondary_target"],
            ),
        )
        await self.conn.commit()

    async def close(self) -> None:
        if self._conn:
            await self._conn.close()
            log.info("Database connection closed.")

    @property
    def conn(self) -> aiosqlite.Connection:
        assert self._conn is not None, "Database.connect() must be awaited before use"
        return self._conn

    # ------------------------------------------------------------------ #
    # Guild configuration
    # ------------------------------------------------------------------ #
    async def get_guild_config(self, guild_id: int) -> dict[str, Any]:
        cur = await self.conn.execute(
            "SELECT * FROM guild_config WHERE guild_id = ?", (guild_id,)
        )
        row = await cur.fetchone()
        if row:
            return dict(row)
        return {
            "guild_id": guild_id,
            "checkin_channel_id": None,
            "pomodoro_channel_id": None,
            "physics_channel_id": None,
            "chemistry_channel_id": None,
            "maths_channel_id": None,
        }

    async def set_checkin_channel(self, guild_id: int, channel_id: Optional[int]) -> None:
        await self.conn.execute(
            """
            INSERT INTO guild_config (guild_id, checkin_channel_id)
            VALUES (?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET checkin_channel_id = excluded.checkin_channel_id
            """,
            (guild_id, channel_id),
        )
        await self.conn.commit()

    async def set_subject_channels(
        self,
        guild_id: int,
        physics_id: Optional[int],
        chemistry_id: Optional[int],
        maths_id: Optional[int],
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO guild_config (guild_id, physics_channel_id, chemistry_channel_id, maths_channel_id)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                physics_channel_id = excluded.physics_channel_id,
                chemistry_channel_id = excluded.chemistry_channel_id,
                maths_channel_id = excluded.maths_channel_id
            """,
            (guild_id, physics_id, chemistry_id, maths_id),
        )
        await self.conn.commit()

    # ------------------------------------------------------------------ #
    # User stats
    # ------------------------------------------------------------------ #
    async def get_or_create_user_stats(self, user_id: int, guild_id: int) -> dict[str, Any]:
        cur = await self.conn.execute(
            "SELECT * FROM user_stats WHERE user_id = ? AND guild_id = ?",
            (user_id, guild_id),
        )
        row = await cur.fetchone()
        if row and (row["total_seconds"] > 0 or row["xp"] > 0):
            return dict(row)

        # Check if user has stats in any other guild (e.g. primary server) to avoid data loss
        cur_any = await self.conn.execute(
            "SELECT * FROM user_stats WHERE user_id = ? AND (total_seconds > 0 OR xp > 0) ORDER BY xp DESC LIMIT 1",
            (user_id,),
        )
        donor = await cur_any.fetchone()
        if donor:
            donor_dict = dict(donor)
            donor_dict["guild_id"] = guild_id
            cols = list(donor_dict.keys())
            placeholders = ", ".join(["?"] * len(cols))
            cols_str = ", ".join(cols)
            vals = [donor_dict[c] for c in cols]
            await self.conn.execute(
                f"INSERT OR REPLACE INTO user_stats ({cols_str}) VALUES ({placeholders})", vals
            )
            await self.conn.commit()
            return donor_dict

        if not row:
            await self.conn.execute(
                "INSERT OR IGNORE INTO user_stats (user_id, guild_id) VALUES (?, ?)",
                (user_id, guild_id),
            )
            await self.conn.commit()
            cur = await self.conn.execute(
                "SELECT * FROM user_stats WHERE user_id = ? AND guild_id = ?",
                (user_id, guild_id),
            )
            row = await cur.fetchone()
        return dict(row)

    async def get_alltime_totals(self, guild_id: int) -> dict[int, int]:
        """{user_id: total_seconds}, kept near-real-time by credit_progress()."""
        cur = await self.conn.execute(
            "SELECT user_id, total_seconds FROM user_stats WHERE guild_id = ?", (guild_id,)
        )
        rows = await cur.fetchall()
        return {r["user_id"]: r["total_seconds"] for r in rows}

    async def get_subject_stats(self, user_id: int, guild_id: int) -> dict[str, int]:
        cur = await self.conn.execute(
            "SELECT subject, total_seconds FROM subject_stats WHERE user_id = ? AND guild_id = ?",
            (user_id, guild_id),
        )
        rows = await cur.fetchall()
        result = {"physics": 0, "chemistry": 0, "maths": 0}
        for r in rows:
            result[r["subject"]] = r["total_seconds"]
        return result

    async def get_subject_totals(self, guild_id: int, subject: str) -> dict[int, int]:
        """{user_id: total_seconds} for one subject, kept near-real-time."""
        cur = await self.conn.execute(
            "SELECT user_id, total_seconds FROM subject_stats WHERE guild_id = ? AND subject = ?",
            (guild_id, subject),
        )
        rows = await cur.fetchall()
        return {r["user_id"]: r["total_seconds"] for r in rows}

    async def _apply_time_and_xp(
        self,
        user_id: int,
        guild_id: int,
        subject: Optional[str],
        delta_seconds: int,
        delta_xp: int,
        delta_coins: int = 0,
        increment_session_count: bool = False,
        now: Optional[int] = None,
    ) -> tuple[int, int, Optional[streaks.StreakResult]]:
        """Roll additional seconds/XP/coins into user_stats (and
        subject_stats, if `subject` is set). If any actual study time
        was credited (`delta_seconds > 0`), also rolls that day into
        the user's daily study streak. Returns (old_level, new_level, streak_result)."""
        now = now if now is not None else int(time.time())
        stats = await self.get_or_create_user_stats(user_id, guild_id)
        old_level = stats["level"]
        new_total_seconds = max(0, stats["total_seconds"] + delta_seconds)
        new_xp = max(0, stats["xp"] + delta_xp)
        new_level = level_from_xp(new_xp)
        count_delta = 1 if increment_session_count else 0

        await self.conn.execute(
            """
            UPDATE user_stats
            SET total_seconds = ?, xp = ?, level = ?, sessions_count = sessions_count + ?
            WHERE user_id = ? AND guild_id = ?
            """,
            (new_total_seconds, new_xp, new_level, count_delta, user_id, guild_id),
        )

        if subject:
            await self.conn.execute(
                """
                INSERT INTO subject_stats (user_id, guild_id, subject, total_seconds, sessions_count)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(user_id, guild_id, subject) DO UPDATE SET
                    total_seconds = total_seconds + excluded.total_seconds,
                    sessions_count = sessions_count + excluded.sessions_count
                """,
                (user_id, guild_id, subject, delta_seconds, count_delta),
            )

        if delta_coins:
            await self._add_coins_raw(user_id, guild_id, delta_coins)

        await self.conn.commit()

        streak_res = None
        if delta_seconds > 0:
            streak_res = await self._record_study_activity(user_id, guild_id, now)

        return old_level, new_level, streak_res

    async def _add_coins_raw(self, user_id: int, guild_id: int, amount: int) -> None:
        """INSERT/UPDATE user_currency without committing - callers
        that batch this with other writes commit once at the end."""
        await self.conn.execute(
            "INSERT OR IGNORE INTO user_currency (user_id, guild_id) VALUES (?, ?)",
            (user_id, guild_id),
        )
        lifetime_delta = amount if amount > 0 else 0
        await self.conn.execute(
            """
            UPDATE user_currency
            SET coins = coins + ?, lifetime_earned = lifetime_earned + ?
            WHERE user_id = ? AND guild_id = ?
            """,
            (amount, lifetime_delta, user_id, guild_id),
        )

    async def _record_study_activity(self, user_id: int, guild_id: int, now: int) -> Optional[streaks.StreakResult]:
        """Roll one day of confirmed study time into the user's streak
        (see utils/streaks.py). Automatically spends a Streak Freeze
        from inventory if one is needed and available to bridge a
        single missed day."""
        stats = await self.get_or_create_user_stats(user_id, guild_id)
        freeze_qty = await self.get_item_qty(user_id, guild_id, "streak_freeze")
        today = streaks.date_str(now)
        result = streaks.apply_activity(
            stats["current_streak"], stats["longest_streak"], stats["last_active_date"],
            today, freeze_available=freeze_qty > 0,
        )
        if not result.changed:
            return None

        if result.freeze_consumed:
            await self.conn.execute(
                "UPDATE user_inventory SET quantity = quantity - 1 "
                "WHERE user_id = ? AND guild_id = ? AND item_id = 'streak_freeze' AND quantity > 0",
                (user_id, guild_id),
            )

        await self.conn.execute(
            """
            UPDATE user_stats
            SET current_streak = ?, longest_streak = ?, last_active_date = ?
            WHERE user_id = ? AND guild_id = ?
            """,
            (result.current_streak, result.longest_streak, result.last_active_date, user_id, guild_id),
        )
        await self.conn.commit()

        # Losing streak penalty: deduct coins proportional to the
        # streak that was just lost.
        if result.streak_broken_from > 0 and config.STREAK_BREAK_COINS_PER_DAY > 0:
            penalty = min(
                result.streak_broken_from * config.STREAK_BREAK_COINS_PER_DAY,
                config.STREAK_BREAK_COINS_CAP,
            )
            currency = await self.get_or_create_currency(user_id, guild_id)
            actual_penalty = min(penalty, currency["coins"])  # never go negative
            if actual_penalty > 0:
                await self.conn.execute(
                    "UPDATE user_currency SET coins = coins - ? WHERE user_id = ? AND guild_id = ?",
                    (actual_penalty, user_id, guild_id),
                )
                await self.conn.commit()
                log.info(
                    f"STREAK BREAK  | user={user_id} guild={guild_id} lost {result.streak_broken_from}-day streak, "
                    f"penalty={actual_penalty} coins"
                )

        return result

    # ------------------------------------------------------------------ #
    # Sessions
    # ------------------------------------------------------------------ #
    async def get_active_session(self, user_id: int, guild_id: int) -> Optional[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT * FROM sessions WHERE user_id = ? AND guild_id = ? AND status = 'active'",
            (user_id, guild_id),
        )
        row = await cur.fetchone()
        return dict(row) if row else None

    async def get_all_active_sessions(self) -> list[dict[str, Any]]:
        cur = await self.conn.execute("SELECT * FROM sessions WHERE status = 'active'")
        rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def get_active_sessions_for_guild(self, guild_id: int) -> list[dict[str, Any]]:
        """All currently-active sessions in one server - used by `.active`."""
        cur = await self.conn.execute(
            "SELECT * FROM sessions WHERE guild_id = ? AND status = 'active' ORDER BY start_time ASC",
            (guild_id,),
        )
        rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def start_session(
        self,
        user_id: int,
        guild_id: int,
        channel_id: Optional[int],
        subject: Optional[str] = None,
        now: Optional[int] = None,
        track: Optional[str] = None,
    ) -> int:
        now = now if now is not None else int(time.time())
        cur = await self.conn.execute(
            """
            INSERT INTO sessions (user_id, guild_id, channel_id, subject, start_time, last_checkin, status, track)
            VALUES (?, ?, ?, ?, ?, ?, 'active', ?)
            """,
            (user_id, guild_id, channel_id, subject, now, now, track),
        )
        await self.conn.commit()
        return cur.lastrowid

    async def update_checkin(self, session_id: int, now: Optional[int] = None) -> None:
        """Refresh a session's 'still active' timestamp and clear any pending AFK prompt."""
        now = now if now is not None else int(time.time())
        await self.conn.execute(
            """
            UPDATE sessions
            SET last_checkin = ?, prompt_sent_at = NULL, prompt_message_id = NULL, prompt_channel_id = NULL
            WHERE session_id = ?
            """,
            (now, session_id),
        )
        await self.conn.commit()

    async def set_prompt_sent(
        self, session_id: int, message_id: int, channel_id: int, now: Optional[int] = None
    ) -> None:
        now = now if now is not None else int(time.time())
        await self.conn.execute(
            """
            UPDATE sessions
            SET prompt_sent_at = ?, prompt_message_id = ?, prompt_channel_id = ?
            WHERE session_id = ?
            """,
            (now, message_id, channel_id, session_id),
        )
        await self.conn.commit()

    async def get_session_by_prompt_message(self, message_id: int) -> Optional[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT * FROM sessions WHERE prompt_message_id = ? AND status = 'active'",
            (message_id,),
        )
        row = await cur.fetchone()
        return dict(row) if row else None

    async def credit_progress(self, session_id: int, now: int) -> Optional[dict[str, Any]]:
        """Roll any newly-completed whole minutes of an *active* session
        into user_stats/subject_stats immediately, without waiting for
        the session to end. This is what makes XP show up while you're
        still studying instead of only once you `.stop`.

        Returns a summary of the credited delta, or None if the session
        isn't active or no full minute has elapsed since the last credit.
        """
        cur = await self.conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,))
        row = await cur.fetchone()
        if not row or row["status"] != "active":
            return None
        session = dict(row)

        elapsed = max(0, now - session["start_time"])
        uncredited_seconds = elapsed - session["credited_seconds"]
        new_minutes = uncredited_seconds // 60
        if new_minutes <= 0:
            return None

        delta_seconds = new_minutes * 60
        delta_xp = _random_minute_xp(new_minutes)
        delta_coins = _random_minute_coins(new_minutes)
        delta_pet_xp = _random_minute_pet_xp(new_minutes)

        # Active boosts (see utils/economy.py "boost" items + `.use`)
        # multiply the live per-minute roll while they're in effect.
        xp_boost = await self.get_active_effect(session["user_id"], session["guild_id"], "xp_boost", now)
        if xp_boost:
            delta_xp *= xp_boost["multiplier"]
        coin_boost = await self.get_active_effect(session["user_id"], session["guild_id"], "coin_boost", now)
        if coin_boost:
            delta_coins *= coin_boost["multiplier"]

        await self.conn.execute(
            "UPDATE sessions SET credited_seconds = credited_seconds + ?, credited_xp = credited_xp + ?, "
            "credited_coins = credited_coins + ? WHERE session_id = ?",
            (delta_seconds, delta_xp, delta_coins, session_id),
        )
        await self.conn.commit()

        old_level, new_level, streak_res = await self._apply_time_and_xp(
            session["user_id"], session["guild_id"], session["subject"], delta_seconds, delta_xp,
            delta_coins=delta_coins, now=now,
        )

        # Feeds whichever pet is currently `.equip`ped, if any - a no-op
        # (returns None) if the user has no pet equipped in this guild.
        pet_result = await self.grant_pet_xp(session["user_id"], session["guild_id"], delta_pet_xp)
        mega_quest_result = None
        if session.get("subject"):
            mega_quest_result = await self.advance_mega_quest(
                session["user_id"], session["guild_id"], "deep_focus", delta_seconds, now=now
            )

        # The Lab: Element drops for Organic Chemistry (OC) mode sessions
        element_drops: dict[str, int] = {}
        capped_elements: list[str] = []
        if session.get("track") == "oc":
            element_drops, capped_elements = await self.credit_lab_elements(
                session_id, session["user_id"], session["guild_id"], new_minutes, now=now
            )

        # Jack-o'-Lantern Season Pass & study drops — COMPLETELY COMMENTED OUT (event ended)
        pass_res: dict = {}
        hallo_box_dropped: str | None = None
        candy_earned: int = 0
        # if config.HALLOWEEN_EVENT:
        #     # Credit active study seconds to the season pass
        #     pass_res = await self.credit_halloween_study(session["user_id"], session["guild_id"], delta_seconds)
        #     # Roll for a surprise Hallo-Box drop while studying (~1 box every 15-20 min)!
        #     hallo_box_dropped = halloween_catalog.roll_study_hallo_box(new_minutes)
        #     if hallo_box_dropped:
        #         await self.add_item(session["user_id"], session["guild_id"], hallo_box_dropped, 1)
        #     # Roll for direct Candy drops earned while studying!
        #     candy_earned = halloween_catalog.roll_study_candy(new_minutes)
        #     if candy_earned > 0:
        #         await self._add_candy_raw(session["user_id"], session["guild_id"], candy_earned)

        return {
            "user_id": session["user_id"],
            "guild_id": session["guild_id"],
            "subject": session["subject"],
            "track": session.get("track"),
            "element_drops": element_drops,
            "capped_elements": capped_elements,
            "delta_seconds": delta_seconds,
            "delta_xp": delta_xp,
            "delta_coins": delta_coins,
            "old_level": old_level,
            "new_level": new_level,
            "leveled_up": new_level > old_level,
            "delta_pet_xp": delta_pet_xp,
            "pet_result": pet_result,
            "mega_quest_result": mega_quest_result,
            "streak_broken_from": streak_res.streak_broken_from if streak_res else 0,
            "hallo_box_drop": hallo_box_dropped,
            "candy_earned": candy_earned,
            "pass_level_up": pass_res.get("new_level_unlocked"),
        }

    async def end_session(
        self, session_id: int, end_time: int, reason: str
    ) -> Optional[dict[str, Any]]:
        """Finalize a session: flush any last full minutes via
        credit_progress(), roll the sub-minute remainder in (time only,
        no XP for an incomplete minute), mark it ended, and write a
        session_log row for leaderboard history.

        Returns a summary dict, or None if the session was already
        closed (e.g. by a concurrent event) or doesn't exist.
        """
        final_credit = await self.credit_progress(session_id, end_time)

        cur = await self.conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,))
        row = await cur.fetchone()
        if not row or row["status"] != "active":
            return None
        session = dict(row)

        start_time = session["start_time"]
        duration = max(0, end_time - start_time)
        leftover_seconds = max(0, duration - session["credited_seconds"])

        await self.conn.execute(
            """
            UPDATE sessions
            SET status = 'ended', end_time = ?, elapsed_seconds = ?, end_reason = ?
            WHERE session_id = ?
            """,
            (end_time, duration, reason, session_id),
        )
        await self.conn.commit()

        old_level, new_level, streak_res = await self._apply_time_and_xp(
            session["user_id"], session["guild_id"], session["subject"],
            leftover_seconds, 0, increment_session_count=True, now=end_time,
        )

        total_xp_earned = session["credited_xp"]
        total_coins_earned = session["credited_coins"]

        await self.conn.execute(
            """
            INSERT INTO session_log
                (user_id, guild_id, channel_id, subject, start_time, end_time, duration_seconds, xp_earned, end_reason)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session["user_id"], session["guild_id"], session["channel_id"], session["subject"],
                start_time, end_time, duration, total_xp_earned, reason,
            ),
        )
        await self.conn.commit()

        stats = await self.get_or_create_user_stats(session["user_id"], session["guild_id"])

        # Ending a session before completing a Path X unbroken-run quest resets its streak to 0.
        mega_quest_reset = await self.reset_incomplete_deep_focus(
            session["user_id"], session["guild_id"], now=end_time
        )

        return {
            "user_id": session["user_id"],
            "guild_id": session["guild_id"],
            "channel_id": session["channel_id"],
            "subject": session["subject"],
            "track": session.get("track"),
            "credited_elements": json.loads(session.get("credited_elements") or "{}"),
            "duration": duration,
            "xp_earned": total_xp_earned,
            "coins_earned": total_coins_earned,
            "total_seconds": stats["total_seconds"],
            "old_level": old_level,
            "new_level": new_level,
            "leveled_up": new_level > old_level,
            "reason": reason,
            "streak_broken_from": streak_res.streak_broken_from if streak_res else 0,
            "final_credit": final_credit,
            "mega_quest_reset": mega_quest_reset,
        }

    # ------------------------------------------------------------------ #
    # Dev-only grants (config.DEV_USER_ID) - see cogs/dev.py
    # ------------------------------------------------------------------ #
    async def grant_time(
        self, user_id: int, guild_id: int, seconds: int, subject: Optional[str] = None,
        now: Optional[int] = None,
    ) -> dict[str, Any]:
        """Directly add study time (+ proportional randomized XP) to a
        user's stats, and log it as a completed session ending now so it
        counts correctly in every leaderboard period. Does not touch the
        `sessions` table - this isn't a live session."""
        now = now if now is not None else int(time.time())
        minutes = seconds // 60
        xp_earned = _random_minute_xp(minutes)
        coins_earned = _random_minute_coins(minutes)

        old_level, new_level, _ = await self._apply_time_and_xp(
            user_id, guild_id, subject, seconds, xp_earned, delta_coins=coins_earned, now=now,
        )

        start_time = now - seconds
        await self.conn.execute(
            """
            INSERT INTO session_log
                (user_id, guild_id, channel_id, subject, start_time, end_time, duration_seconds, xp_earned, end_reason)
            VALUES (?, ?, NULL, ?, ?, ?, ?, ?, 'dev_grant')
            """,
            (user_id, guild_id, subject, start_time, now, seconds, xp_earned),
        )
        await self.conn.commit()

        mega_quest_result = None
        if subject and seconds >= pet_catalog.MEGA_QUESTS["x"]["target"]:
            mega_quest_result = await self.advance_mega_quest(
                user_id, guild_id, "deep_focus", seconds, now=now
            )

        return {
            "seconds": seconds,
            "xp_earned": xp_earned,
            "coins_earned": coins_earned,
            "old_level": old_level,
            "new_level": new_level,
            "leveled_up": new_level > old_level,
            "mega_quest_result": mega_quest_result,
        }

    async def remove_time(
        self, user_id: int, guild_id: int, seconds: int, subject: Optional[str] = None,
    ) -> dict[str, Any]:
        """[Dev only, see cogs/dev.py] Subtract study time from a user's
        stats, along with proportional XP/coins at the *average*
        configured rate (deterministic, unlike the random roll used for
        real studying) - meant for correcting a mistake, not gameplay.
        Everything floors at 0; never goes negative. Does not touch
        `session_log` (nothing to "un-log" cleanly), so leaderboard
        history for the period the time was originally earned in is
        left as-is; only the running totals are corrected.
        """
        stats = await self.get_or_create_user_stats(user_id, guild_id)
        old_level = stats["level"]

        minutes = seconds // 60
        avg_xp_rate = (config.XP_MIN_PER_MINUTE + config.XP_MAX_PER_MINUTE) / 2
        avg_coin_rate = (config.COINS_MIN_PER_MINUTE + config.COINS_MAX_PER_MINUTE) / 2
        xp_to_remove = round(minutes * avg_xp_rate)
        coins_to_remove = round(minutes * avg_coin_rate)

        actual_seconds_removed = min(seconds, stats["total_seconds"])
        actual_xp_removed = min(xp_to_remove, stats["xp"])
        new_total_seconds = stats["total_seconds"] - actual_seconds_removed
        new_xp = stats["xp"] - actual_xp_removed
        new_level = level_from_xp(new_xp)

        await self.conn.execute(
            "UPDATE user_stats SET total_seconds = ?, xp = ?, level = ? WHERE user_id = ? AND guild_id = ?",
            (new_total_seconds, new_xp, new_level, user_id, guild_id),
        )
        if subject:
            await self.conn.execute(
                "UPDATE subject_stats SET total_seconds = MAX(0, total_seconds - ?) "
                "WHERE user_id = ? AND guild_id = ? AND subject = ?",
                (seconds, user_id, guild_id, subject),
            )
        await self.conn.commit()

        currency = await self.get_or_create_currency(user_id, guild_id)
        actual_coins_removed = min(coins_to_remove, currency["coins"])
        new_coins = currency["coins"] - actual_coins_removed
        new_lifetime = max(0, currency["lifetime_earned"] - coins_to_remove)
        await self.conn.execute(
            "UPDATE user_currency SET coins = ?, lifetime_earned = ? WHERE user_id = ? AND guild_id = ?",
            (new_coins, new_lifetime, user_id, guild_id),
        )
        await self.conn.commit()

        return {
            "seconds_removed": actual_seconds_removed,
            "xp_removed": actual_xp_removed,
            "coins_removed": actual_coins_removed,
            "old_level": old_level,
            "new_level": new_level,
            "leveled_down": new_level < old_level,
        }

    async def grant_xp(self, user_id: int, guild_id: int, amount: int) -> dict[str, Any]:
        """Directly add raw XP (no time change) to a user's stats.
        Floors at 0 - a negative amount can remove at most the XP the
        user currently has."""
        old_level, new_level, _ = await self._apply_time_and_xp(user_id, guild_id, None, 0, amount)
        return {"old_level": old_level, "new_level": new_level, "leveled_up": new_level > old_level}

    async def grant_coins(self, user_id: int, guild_id: int, amount: int) -> int:
        """[Dev only, see cogs/dev.py] Directly add raw coins. Returns new balance."""
        return await self.add_coins(user_id, guild_id, amount)

    async def remove_coins(self, user_id: int, guild_id: int, amount: int) -> int:
        """[Dev only, see cogs/dev.py] Subtract coins, floored at 0
        (never goes negative). Doesn't touch lifetime_earned. Returns
        the new balance."""
        currency = await self.get_or_create_currency(user_id, guild_id)
        new_balance = max(0, currency["coins"] - amount)
        await self.conn.execute(
            "UPDATE user_currency SET coins = ? WHERE user_id = ? AND guild_id = ?",
            (new_balance, user_id, guild_id),
        )
        await self.conn.commit()
        return new_balance

    # ------------------------------------------------------------------ #
    # Coins
    # ------------------------------------------------------------------ #
    async def get_or_create_currency(self, user_id: int, guild_id: int) -> dict[str, Any]:
        cur = await self.conn.execute(
            "SELECT * FROM user_currency WHERE user_id = ? AND guild_id = ?", (user_id, guild_id)
        )
        row = await cur.fetchone()
        if row and (row["coins"] > 0 or row["lifetime_earned"] > 0):
            return dict(row)

        # Check if user has currency in any other guild (e.g. primary server) to avoid data loss
        cur_any = await self.conn.execute(
            "SELECT * FROM user_currency WHERE user_id = ? AND (coins > 0 OR lifetime_earned > 0) ORDER BY coins DESC LIMIT 1",
            (user_id,),
        )
        donor = await cur_any.fetchone()
        if donor:
            donor_dict = dict(donor)
            donor_dict["guild_id"] = guild_id
            candy_val = donor_dict.get("candy", 0)
            await self.conn.execute(
                """
                INSERT OR REPLACE INTO user_currency (user_id, guild_id, coins, lifetime_earned, boxes_opened, items_purchased, candy)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (user_id, guild_id, donor_dict["coins"], donor_dict["lifetime_earned"], donor_dict["boxes_opened"], donor_dict["items_purchased"], candy_val),
            )
            await self.conn.commit()
            donor_dict.setdefault("candy", candy_val)
            return donor_dict

        if not row:
            await self.conn.execute(
                "INSERT OR IGNORE INTO user_currency (user_id, guild_id) VALUES (?, ?)",
                (user_id, guild_id),
            )
            await self.conn.commit()
            cur = await self.conn.execute(
                "SELECT * FROM user_currency WHERE user_id = ? AND guild_id = ?", (user_id, guild_id)
            )
            row = await cur.fetchone()
        res = dict(row) if row else {"user_id": user_id, "guild_id": guild_id, "coins": 0, "lifetime_earned": 0, "boxes_opened": 0, "items_purchased": 0, "candy": 0}
        res.setdefault("candy", 0)
        return res

    async def add_coins(self, user_id: int, guild_id: int, amount: int) -> int:
        """Add (or, with a negative amount, remove) coins outside of the
        studying flow - daily rewards, mystery boxes, dev grants.
        Returns the new balance."""
        await self._add_coins_raw(user_id, guild_id, amount)
        await self.conn.commit()
        currency = await self.get_or_create_currency(user_id, guild_id)
        return currency["coins"]

    async def spend_coins(self, user_id: int, guild_id: int, amount: int) -> bool:
        """Attempt to deduct `amount` coins atomically. Returns False (no
        change made) if the balance is insufficient or amount is invalid."""
        if amount < 0:
            return False
        if amount == 0:
            return True
        await self.get_or_create_currency(user_id, guild_id)
        cur = await self.conn.execute(
            "UPDATE user_currency SET coins = coins - ? WHERE user_id = ? AND guild_id = ? AND coins >= ?",
            (amount, user_id, guild_id, amount),
        )
        await self.conn.commit()
        return cur.rowcount > 0

    # ------------------------------------------------------------------ #
    # Candy (Seasonal Event Currency)
    # ------------------------------------------------------------------ #
    async def _add_candy_raw(self, user_id: int, guild_id: int, amount: int) -> None:
        """INSERT/UPDATE user_currency candy without committing - callers batch this with other writes."""
        await self.conn.execute(
            "INSERT OR IGNORE INTO user_currency (user_id, guild_id) VALUES (?, ?)",
            (user_id, guild_id),
        )
        await self.conn.execute(
            "UPDATE user_currency SET candy = MAX(0, candy + ?) WHERE user_id = ? AND guild_id = ?",
            (amount, user_id, guild_id),
        )

    async def add_candy(self, user_id: int, guild_id: int, amount: int) -> int:
        """Add (or remove) Candy. Returns the new Candy balance."""
        await self._add_candy_raw(user_id, guild_id, amount)
        await self.conn.commit()
        curr = await self.get_or_create_currency(user_id, guild_id)
        return curr.get("candy", 0)

    async def spend_candy(self, user_id: int, guild_id: int, amount: int) -> bool:
        """Deduct candy if user has at least `amount`. Returns False if balance is insufficient."""
        if amount <= 0:
            return True
        curr = await self.get_or_create_currency(user_id, guild_id)
        if curr.get("candy", 0) < amount:
            return False
        await self.conn.execute(
            "UPDATE user_currency SET candy = candy - ? WHERE user_id = ? AND guild_id = ? AND candy >= ?",
            (amount, user_id, guild_id, amount),
        )
        await self.conn.commit()
        return True

    # ------------------------------------------------------------------ #
    # Inventory
    # ------------------------------------------------------------------ #
    async def get_inventory(self, user_id: int, guild_id: int) -> dict[str, int]:
        cur = await self.conn.execute(
            "SELECT item_id, quantity FROM user_inventory WHERE user_id = ? AND guild_id = ? AND quantity > 0",
            (user_id, guild_id),
        )
        rows = await cur.fetchall()
        if not rows:
            cur_any = await self.conn.execute(
                "SELECT item_id, quantity FROM user_inventory WHERE user_id = ? AND quantity > 0",
                (user_id,),
            )
            donor_items = await cur_any.fetchall()
            if donor_items:
                for item in donor_items:
                    await self.conn.execute(
                        "INSERT OR IGNORE INTO user_inventory (user_id, guild_id, item_id, quantity) VALUES (?, ?, ?, ?)",
                        (user_id, guild_id, item["item_id"], item["quantity"]),
                    )
                await self.conn.commit()
                cur = await self.conn.execute(
                    "SELECT item_id, quantity FROM user_inventory WHERE user_id = ? AND guild_id = ? AND quantity > 0",
                    (user_id, guild_id),
                )
                rows = await cur.fetchall()
        return {r["item_id"]: r["quantity"] for r in rows}

    async def get_item_qty(self, user_id: int, guild_id: int, item_id: str) -> int:
        cur = await self.conn.execute(
            "SELECT quantity FROM user_inventory WHERE user_id = ? AND guild_id = ? AND item_id = ?",
            (user_id, guild_id, item_id),
        )
        row = await cur.fetchone()
        return row["quantity"] if row else 0

    async def add_item(self, user_id: int, guild_id: int, item_id: str, qty: int = 1) -> None:
        await self.conn.execute(
            """
            INSERT INTO user_inventory (user_id, guild_id, item_id, quantity)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id, guild_id, item_id) DO UPDATE SET quantity = quantity + excluded.quantity
            """,
            (user_id, guild_id, item_id, qty),
        )
        await self.conn.commit()

    async def remove_item(self, user_id: int, guild_id: int, item_id: str, qty: int = 1) -> bool:
        """Atomically deduct `qty` items. Returns False if fewer than `qty` are owned."""
        if qty <= 0:
            return False
        cur = await self.conn.execute(
            "UPDATE user_inventory SET quantity = quantity - ? WHERE user_id = ? AND guild_id = ? AND item_id = ? AND quantity >= ?",
            (qty, user_id, guild_id, item_id, qty),
        )
        await self.conn.commit()
        return cur.rowcount > 0

    # ------------------------------------------------------------------ #
    # Timed boost effects (xp_boost / coin_boost)
    # ------------------------------------------------------------------ #
    async def activate_effect(
        self, user_id: int, guild_id: int, effect_id: str, duration_seconds: int,
        multiplier: int = 2, now: Optional[int] = None,
    ) -> int:
        """Activate a timed effect, extending it if one of the same
        type is already running. Returns the new expiry epoch."""
        now = now if now is not None else int(time.time())
        current = await self.get_active_effect(user_id, guild_id, effect_id, now)
        base = current["expires_at"] if current else now
        expires_at = max(now, base) + duration_seconds
        await self.conn.execute(
            """
            INSERT INTO user_effects (user_id, guild_id, effect_id, expires_at, multiplier)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id, guild_id, effect_id) DO UPDATE SET
                expires_at = excluded.expires_at, multiplier = excluded.multiplier
            """,
            (user_id, guild_id, effect_id, expires_at, multiplier),
        )
        await self.conn.commit()
        return expires_at

    async def get_active_effect(
        self, user_id: int, guild_id: int, effect_id: str, now: Optional[int] = None
    ) -> Optional[dict[str, Any]]:
        """Returns the effect row if still active, lazily deleting (and
        returning None for) one that has expired."""
        now = now if now is not None else int(time.time())
        cur = await self.conn.execute(
            "SELECT * FROM user_effects WHERE user_id = ? AND guild_id = ? AND effect_id = ?",
            (user_id, guild_id, effect_id),
        )
        row = await cur.fetchone()
        if not row:
            return None
        if row["expires_at"] <= now:
            await self.conn.execute(
                "DELETE FROM user_effects WHERE user_id = ? AND guild_id = ? AND effect_id = ?",
                (user_id, guild_id, effect_id),
            )
            await self.conn.commit()
            return None
        return dict(row)

    # ------------------------------------------------------------------ #
    # Titles (cosmetic, unlocked via the shop)
    # ------------------------------------------------------------------ #
    async def set_equipped_title(self, user_id: int, guild_id: int, title_text: Optional[str]) -> None:
        await self.get_or_create_user_stats(user_id, guild_id)
        await self.conn.execute(
            "UPDATE user_stats SET equipped_title = ? WHERE user_id = ? AND guild_id = ?",
            (title_text, user_id, guild_id),
        )
        await self.conn.commit()

    # ------------------------------------------------------------------ #
    # Shop: buying, activating boosts, opening mystery boxes
    # ------------------------------------------------------------------ #
    async def get_mystery_box_daily_status(
        self, user_id: int, guild_id: int, now: Optional[int] = None
    ) -> dict[str, Any]:
        """Return today's Mystery Box open/buy counts across guilds for this user and remaining quotas."""
        now = now if now is not None else int(time.time())
        today = streaks.date_str(now)
        cur = await self.conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN mbox_open_date = ? THEN mbox_opened_today ELSE 0 END), 0) AS opened_today,
                COALESCE(SUM(CASE WHEN mbox_buy_date  = ? THEN mbox_bought_today ELSE 0 END), 0) AS bought_today
            FROM user_currency
            WHERE user_id = ?
            """,
            (today, today, user_id),
        )
        row = await cur.fetchone()
        opened_today = int(row["opened_today"]) if row else 0
        bought_today = int(row["bought_today"]) if row else 0
        owned = await self.get_item_qty(user_id, guild_id, "mystery_box")
        return {
            "date": today,
            "opened_today": opened_today,
            "open_limit": economy.MYSTERY_BOX_DAILY_OPEN_LIMIT,
            "opens_remaining": max(0, economy.MYSTERY_BOX_DAILY_OPEN_LIMIT - opened_today),
            "bought_today": bought_today,
            "buy_limit": economy.MYSTERY_BOX_DAILY_BUY_LIMIT,
            "buys_remaining": max(0, economy.MYSTERY_BOX_DAILY_BUY_LIMIT - bought_today),
            "owned": owned,
            "max_inventory": economy.MYSTERY_BOX_MAX_INVENTORY,
        }

    async def buy_item(
        self, user_id: int, guild_id: int, item_id: str, quantity: int = 1, now: Optional[int] = None
    ) -> dict[str, Any]:
        """Purchase a shop item - either a built-in one (see
        utils/economy.py SHOP_ITEMS) or a custom tag this server's dev
        added (see cogs/customization.py). `quantity` stacks for
        consumables/boosts; titles are always exactly 1 (one-time
        unlock). Returns {'success': True, 'item': {...}, 'quantity':
        int, 'total_price': int} or {'success': False, 'reason':
        'not_found' | 'already_owned' | 'title_quantity' |
        'insufficient_funds' | 'invalid_quantity' | 'max_buy_limit' |
        'daily_buy_limit' | 'inventory_full'}.
        """
        if not isinstance(quantity, int) or isinstance(quantity, bool) or quantity < 1:
            return {"success": False, "reason": "invalid_quantity"}
        if quantity > economy.MAX_SHOP_BUY_QUANTITY:
            return {"success": False, "reason": "max_buy_limit", "limit": economy.MAX_SHOP_BUY_QUANTITY}

        item = economy.SHOP_ITEMS.get(item_id)
        if item is None:
            custom = await self.get_custom_tags(guild_id)
            item = custom.get(item_id)
        if item is None:
            return {"success": False, "reason": "not_found"}
        if item.get("price", 0) <= 0 or item_id in ("sugar_rush", "title_inorganic", "title_shift1", "title_great_pumpkin"):
            return {"success": False, "reason": "event_item"}

        if item["type"] == "title":
            if quantity != 1:
                return {"success": False, "reason": "title_quantity"}
            owned = await self.get_item_qty(user_id, guild_id, item_id)
            if owned > 0:
                return {"success": False, "reason": "already_owned"}

        now = now if now is not None else int(time.time())
        today = streaks.date_str(now)
        if item_id == "mystery_box":
            status = await self.get_mystery_box_daily_status(user_id, guild_id, now=now)
            if status["bought_today"] + quantity > economy.MYSTERY_BOX_DAILY_BUY_LIMIT:
                return {
                    "success": False,
                    "reason": "daily_buy_limit",
                    "limit": economy.MYSTERY_BOX_DAILY_BUY_LIMIT,
                    "bought_today": status["bought_today"],
                    "remaining": status["buys_remaining"],
                }
            if status["owned"] + quantity > economy.MYSTERY_BOX_MAX_INVENTORY:
                return {
                    "success": False,
                    "reason": "inventory_full",
                    "max_owned": economy.MYSTERY_BOX_MAX_INVENTORY,
                    "owned": status["owned"],
                }

        total_price = item["price"] * quantity
        spent = await self.spend_coins(user_id, guild_id, total_price)
        if not spent:
            return {"success": False, "reason": "insufficient_funds"}

        await self.add_item(user_id, guild_id, item_id, quantity)
        await self.get_or_create_currency(user_id, guild_id)
        if item_id == "mystery_box":
            await self.conn.execute(
                """
                UPDATE user_currency
                SET items_purchased = items_purchased + ?,
                    mbox_bought_today = CASE WHEN mbox_buy_date = ? THEN mbox_bought_today + ? ELSE ? END,
                    mbox_buy_date = ?
                WHERE user_id = ? AND guild_id = ?
                """,
                (quantity, today, quantity, quantity, today, user_id, guild_id),
            )
        else:
            await self.conn.execute(
                "UPDATE user_currency SET items_purchased = items_purchased + ? WHERE user_id = ? AND guild_id = ?",
                (quantity, user_id, guild_id),
            )
        await self.conn.commit()
        return {"success": True, "item": item, "quantity": quantity, "total_price": total_price}

    async def use_boost_item(
        self, user_id: int, guild_id: int, item_id: str, now: Optional[int] = None
    ) -> dict[str, Any]:
        """Consume one charge of an owned boost item to activate its effect."""
        item = economy.SHOP_ITEMS.get(item_id)
        if item is None or item["type"] != "boost":
            return {"success": False, "reason": "not_a_boost"}

        removed = await self.remove_item(user_id, guild_id, item_id, 1)
        if not removed:
            return {"success": False, "reason": "not_owned"}

        duration_seconds = item["duration_minutes"] * 60
        expires_at = await self.activate_effect(
            user_id, guild_id, item["effect_id"], duration_seconds, item["multiplier"], now,
        )
        return {"success": True, "item": item, "expires_at": expires_at}

    async def open_mystery_box(self, user_id: int, guild_id: int, now: Optional[int] = None) -> dict[str, Any]:
        """Consume one owned Mystery Box (max 5/day per user) and roll its reward."""
        now = now if now is not None else int(time.time())
        today = streaks.date_str(now)
        await self.get_or_create_currency(user_id, guild_id)

        status = await self.get_mystery_box_daily_status(user_id, guild_id, now=now)
        if status["opened_today"] >= economy.MYSTERY_BOX_DAILY_OPEN_LIMIT:
            return {
                "success": False,
                "reason": "daily_open_limit",
                "limit": economy.MYSTERY_BOX_DAILY_OPEN_LIMIT,
                "opened_today": status["opened_today"],
                "remaining": 0,
            }

        removed = await self.remove_item(user_id, guild_id, "mystery_box", 1)
        if not removed:
            return {"success": False, "reason": "not_owned"}

        reward = economy.roll_mystery_box()
        if reward["kind"] == "item" and economy.SHOP_ITEMS.get(reward["item_id"], {}).get("type") == "title":
            if await self.get_item_qty(user_id, guild_id, reward["item_id"]) > 0:
                reward = {
                    "kind": "xp",
                    "amount": economy.MYSTERY_BOX_DUPLICATE_TITLE_XP,
                    "duplicate_of": reward["item_id"],
                }

        old_level = new_level = None
        if reward["kind"] == "coins":
            # Credit wallet directly without inflating lifetime_earned leaderboard/achievements.
            await self.conn.execute(
                "UPDATE user_currency SET coins = coins + ? WHERE user_id = ? AND guild_id = ?",
                (reward["amount"], user_id, guild_id),
            )
        elif reward["kind"] == "xp":
            result = await self.grant_xp(user_id, guild_id, reward["amount"])
            old_level, new_level = result["old_level"], result["new_level"]
        elif reward["kind"] == "item":
            await self.add_item(user_id, guild_id, reward["item_id"], reward["qty"])

        await self.conn.execute(
            """
            UPDATE user_currency
            SET boxes_opened = boxes_opened + 1,
                mbox_opened_today = CASE WHEN mbox_open_date = ? THEN mbox_opened_today + 1 ELSE 1 END,
                mbox_open_date = ?
            WHERE user_id = ? AND guild_id = ?
            """,
            (today, today, user_id, guild_id),
        )
        await self.conn.commit()

        opened_after = status["opened_today"] + 1
        return {
            "success": True,
            "reward": reward,
            "old_level": old_level,
            "new_level": new_level,
            "leveled_up": bool(new_level is not None and old_level is not None and new_level > old_level),
            "opened_today": opened_after,
            "daily_limit": economy.MYSTERY_BOX_DAILY_OPEN_LIMIT,
            "remaining_today": max(0, economy.MYSTERY_BOX_DAILY_OPEN_LIMIT - opened_after),
        }

    # ------------------------------------------------------------------ #
    # Pets: buying, equipping, nicknames, feeding (see utils/pets.py for
    # the species catalog, utils/food.py for the food catalog, and
    # cogs/pets.py for the `.petshop`/`.buypet`/`.pets`/`.pet`/`.equip`/
    # `.nickname`/`.foodshop`/`.buyfood`/`.feed`/`.sellfood` commands).
    # ------------------------------------------------------------------ #
    async def get_owned_pets(self, user_id: int, guild_id: int) -> list[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT * FROM user_pets WHERE user_id = ? AND guild_id = ? ORDER BY acquired_at ASC",
            (user_id, guild_id),
        )
        rows = await cur.fetchall()
        if not rows:
            cur_any = await self.conn.execute(
                "SELECT * FROM user_pets WHERE user_id = ? ORDER BY acquired_at ASC",
                (user_id,),
            )
            donor_pets = await cur_any.fetchall()
            if donor_pets:
                for p in donor_pets:
                    p_dict = dict(p)
                    real_name = pet_catalog.PETS.get(p_dict["species_id"], {}).get("name", p_dict["nickname"])
                    await self.conn.execute(
                        """
                        INSERT OR IGNORE INTO user_pets (
                            user_id, guild_id, species_id, nickname, level, xp, equipped,
                            acquired_at, mega_form, mega_prompt_sent
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            user_id, guild_id, p_dict["species_id"], real_name,
                            p_dict["level"], p_dict["xp"], p_dict["equipped"],
                            p_dict["acquired_at"], p_dict.get("mega_form"),
                            p_dict.get("mega_prompt_sent", 0),
                        ),
                    )
                await self.conn.commit()
                cur = await self.conn.execute(
                    "SELECT * FROM user_pets WHERE user_id = ? AND guild_id = ? ORDER BY acquired_at ASC",
                    (user_id, guild_id),
                )
                rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def get_pet(self, user_id: int, guild_id: int, species_id: str) -> Optional[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT * FROM user_pets WHERE user_id = ? AND guild_id = ? AND species_id = ?",
            (user_id, guild_id, species_id),
        )
        row = await cur.fetchone()
        return dict(row) if row else None

    async def get_equipped_pet(self, user_id: int, guild_id: int) -> Optional[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT * FROM user_pets WHERE user_id = ? AND guild_id = ? AND equipped = 1",
            (user_id, guild_id),
        )
        row = await cur.fetchone()
        return dict(row) if row else None

    async def buy_pet(self, user_id: int, guild_id: int, species_id: str) -> dict[str, Any]:
        """Unlock a species from `.petshop`. Auto-equips it if this is
        the user's first pet in this server (nothing to conflict with
        yet). Returns {'success': True, 'price': int, 'auto_equipped':
        bool} or {'success': False, 'reason': 'not_found' |
        'already_owned' | 'level_too_low' | 'insufficient_funds'}.
        """
        if species_id not in pet_catalog.PETS:
            return {"success": False, "reason": "not_found"}
        if pet_catalog.PETS[species_id].get("exclusive") or pet_catalog.PETS[species_id]["tier"] == "event":
            return {"success": False, "reason": "event_exclusive"}
        if await self.get_pet(user_id, guild_id, species_id):
            return {"success": False, "reason": "already_owned"}

        stats = await self.get_or_create_user_stats(user_id, guild_id)
        if stats["level"] < config.PET_UNLOCK_LEVEL:
            return {"success": False, "reason": "level_too_low"}

        price = pet_catalog.pet_cost(species_id)
        spent = await self.spend_coins(user_id, guild_id, price)
        if not spent:
            return {"success": False, "reason": "insufficient_funds"}

        now = int(time.time())
        already_has_pets = bool(await self.get_owned_pets(user_id, guild_id))
        auto_equip = not already_has_pets
        if auto_equip:
            await self.conn.execute(
                "UPDATE user_pets SET equipped = 0 WHERE user_id = ? AND guild_id = ?", (user_id, guild_id)
            )
        await self.conn.execute(
            """
            INSERT INTO user_pets (user_id, guild_id, species_id, nickname, level, xp, equipped, acquired_at)
            VALUES (?, ?, ?, ?, 1, 0, ?, ?)
            """,
            (user_id, guild_id, species_id, pet_catalog.PETS[species_id]["name"], int(auto_equip), now),
        )
        await self.get_or_create_currency(user_id, guild_id)
        await self.conn.execute(
            "UPDATE user_currency SET items_purchased = items_purchased + 1 WHERE user_id = ? AND guild_id = ?",
            (user_id, guild_id),
        )
        await self.conn.commit()
        return {"success": True, "price": price, "auto_equipped": auto_equip}

    async def equip_pet(self, user_id: int, guild_id: int, species_id: str) -> bool:
        """Returns False if the user doesn't own that species."""
        if not await self.get_pet(user_id, guild_id, species_id):
            return False
        await self.conn.execute(
            "UPDATE user_pets SET equipped = 0 WHERE user_id = ? AND guild_id = ?", (user_id, guild_id)
        )
        await self.conn.execute(
            "UPDATE user_pets SET equipped = 1 WHERE user_id = ? AND guild_id = ? AND species_id = ?",
            (user_id, guild_id, species_id),
        )
        await self.conn.commit()
        return True

    async def grant_pet_xp(self, user_id: int, guild_id: int, amount: int) -> Optional[dict[str, Any]]:
        """Add XP to whichever pet is currently `.equip`ped. Returns a
        summary dict, or None if nothing is equipped (or amount <= 0)."""
        if amount <= 0:
            return None
        pet = await self.get_equipped_pet(user_id, guild_id)
        if not pet:
            return None

        species_id = pet["species_id"]
        mega_form = pet.get("mega_form")
        real_name = pet_catalog.PETS.get(species_id, {}).get("name", pet["nickname"])
        old_level = pet["level"]
        old_stage = pet_catalog.stage_for_level(species_id, old_level, mega_form=mega_form)
        new_xp = pet["xp"] + amount
        new_level = pet_catalog.level_from_xp(new_xp)
        new_stage = pet_catalog.stage_for_level(species_id, new_level, mega_form=mega_form)

        await self.conn.execute(
            "UPDATE user_pets SET xp = ?, level = ? WHERE user_id = ? AND guild_id = ? AND species_id = ?",
            (new_xp, new_level, user_id, guild_id, species_id),
        )
        await self.conn.commit()

        mega_prompt_needed = False
        if (
            new_level >= pet_catalog.MEGA_LEVEL
            and pet_catalog.has_mega(species_id)
            and not mega_form
        ):
            await self.ensure_mega_quest(user_id, guild_id, species_id)
            mega_prompt_needed = not bool(pet.get("mega_prompt_sent"))

        return {
            "species_id": species_id,
            "nickname": real_name,
            "xp_gained": amount,
            "old_level": old_level,
            "new_level": new_level,
            "leveled_up": new_level > old_level,
            "old_stage": old_stage,
            "new_stage": new_stage,
            "evolved": old_stage["name"] != new_stage["name"],
            "mega_form": mega_form,
            "mega_prompt_needed": mega_prompt_needed,
        }

    # ------------------------------------------------------------------ #
    # Mega Evolution Quests (Level 75+ unlock mechanic)
    # ------------------------------------------------------------------ #
    async def ensure_mega_quest(
        self, user_id: int, guild_id: int, species_id: str, now: Optional[int] = None
    ) -> dict[str, Any]:
        now = now if now is not None else int(time.time())
        if not pet_catalog.has_dual_mega(species_id) and pet_catalog.has_mega(species_id):
            sq = pet_catalog.SINGLE_MEGA_QUEST
            target_form = pet_catalog.mega_stages(species_id)[0]["name"]
            await self.conn.execute(
                """
                INSERT OR IGNORE INTO pet_mega_quests
                    (user_id, guild_id, species_id, choice, target_form, quest_type,
                     progress, target, secondary_type, secondary_progress, secondary_target,
                     status, created_at, updated_at)
                VALUES (?, ?, ?, 'single', ?, ?, 0, ?, NULL, 0, 0, 'active', ?, ?)
                """,
                (user_id, guild_id, species_id, target_form, sq["quest_type"], sq["target"], now, now),
            )
        else:
            await self.conn.execute(
                """
                INSERT OR IGNORE INTO pet_mega_quests
                    (user_id, guild_id, species_id, status, created_at, updated_at)
                VALUES (?, ?, ?, 'pending_choice', ?, ?)
                """,
                (user_id, guild_id, species_id, now, now),
            )
        await self.conn.commit()
        quest = await self.get_mega_quest(user_id, guild_id, species_id)
        assert quest is not None
        return quest

    async def get_mega_quest(
        self, user_id: int, guild_id: int, species_id: str
    ) -> Optional[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT * FROM pet_mega_quests WHERE user_id = ? AND guild_id = ? AND species_id = ?",
            (user_id, guild_id, species_id),
        )
        row = await cur.fetchone()
        return dict(row) if row else None

    async def get_user_mega_quests(self, user_id: int, guild_id: int) -> list[dict[str, Any]]:
        cur = await self.conn.execute(
            """
            SELECT p.user_id, p.guild_id, p.species_id, p.level, p.equipped,
                   p.mega_form, p.mega_prompt_sent,
                   q.choice, q.target_form, q.quest_type, q.progress, q.target,
                   q.secondary_type, q.secondary_progress, q.secondary_target,
                   COALESCE(q.status, 'pending_choice') AS status
            FROM user_pets p
            LEFT JOIN pet_mega_quests q
              ON q.user_id = p.user_id AND q.guild_id = p.guild_id AND q.species_id = p.species_id
            WHERE p.user_id = ? AND p.guild_id = ? AND p.level >= ? AND p.mega_form IS NULL
            ORDER BY p.equipped DESC, p.acquired_at ASC
            """,
            (user_id, guild_id, pet_catalog.MEGA_LEVEL),
        )
        rows = [dict(r) for r in await cur.fetchall()]
        return [r for r in rows if pet_catalog.has_mega(r["species_id"])]

    async def get_unprompted_mega_pets(self) -> list[dict[str, Any]]:
        """All Level 75+ Mega-capable pets whose Mega Quest prompt hasn't
        been sent yet (including pre-update Mega pets turned back by migration)."""
        cur = await self.conn.execute(
            """
            SELECT * FROM user_pets
            WHERE level >= ? AND mega_form IS NULL AND mega_prompt_sent = 0
            ORDER BY acquired_at ASC
            """,
            (pet_catalog.MEGA_LEVEL,),
        )
        rows = [dict(r) for r in await cur.fetchall()]
        return [r for r in rows if pet_catalog.has_mega(r["species_id"])]

    async def mark_mega_prompt_sent(self, user_id: int, guild_id: int, species_id: str) -> None:
        await self.conn.execute(
            "UPDATE user_pets SET mega_prompt_sent = 1 WHERE user_id = ? AND guild_id = ? AND species_id = ?",
            (user_id, guild_id, species_id),
        )
        await self.conn.commit()

    async def choose_mega_quest(
        self, user_id: int, guild_id: int, species_id: str, choice: str, now: Optional[int] = None
    ) -> dict[str, Any]:
        """Select Quest 'x' or 'y' for a Level 75+ Mega-capable pet."""
        choice = choice.strip().lower()
        if choice not in pet_catalog.MEGA_QUESTS:
            return {"success": False, "reason": "invalid_choice"}
        pet = await self.get_pet(user_id, guild_id, species_id)
        if not pet:
            return {"success": False, "reason": "not_owned"}
        if not pet_catalog.has_mega(species_id):
            return {"success": False, "reason": "no_mega"}
        if pet["level"] < pet_catalog.MEGA_LEVEL:
            return {"success": False, "reason": "level_too_low"}
        if pet.get("mega_form"):
            return {"success": False, "reason": "already_mega", "mega_form": pet["mega_form"]}
        if not pet_catalog.has_dual_mega(species_id):
            quest = await self.ensure_mega_quest(user_id, guild_id, species_id, now=now)
            return {"success": False, "reason": "single_mega_only", "quest": quest}

        target_stage = pet_catalog.mega_target_for_choice(species_id, choice)
        assert target_stage is not None
        quest_def = pet_catalog.MEGA_QUESTS[choice]
        now = now if now is not None else int(time.time())

        existing = await self.get_mega_quest(user_id, guild_id, species_id)
        if existing and existing["status"] == "active" and existing["choice"] == choice:
            return {"success": True, "already_active": True, "switched": False, "quest": existing}

        switched = bool(existing and existing["status"] == "active" and existing["choice"] != choice)
        sec_type = quest_def.get("secondary_type")
        sec_target = int(quest_def.get("secondary_target") or 0)
        await self.conn.execute(
            """
            INSERT INTO pet_mega_quests
                (user_id, guild_id, species_id, choice, target_form, quest_type,
                 progress, target, secondary_type, secondary_progress, secondary_target,
                 status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, 0, ?, 'active', ?, ?)
            ON CONFLICT(user_id, guild_id, species_id) DO UPDATE SET
                choice = excluded.choice,
                target_form = excluded.target_form,
                quest_type = excluded.quest_type,
                progress = 0,
                target = excluded.target,
                secondary_type = excluded.secondary_type,
                secondary_progress = 0,
                secondary_target = excluded.secondary_target,
                status = 'active',
                updated_at = excluded.updated_at
            """,
            (
                user_id, guild_id, species_id, choice,
                target_stage["name"], quest_def["quest_type"], quest_def["target"],
                sec_type, sec_target, now, now,
            ),
        )
        await self.conn.execute(
            "UPDATE user_pets SET mega_prompt_sent = 1 WHERE user_id = ? AND guild_id = ? AND species_id = ?",
            (user_id, guild_id, species_id),
        )
        await self.conn.commit()
        quest = await self.get_mega_quest(user_id, guild_id, species_id)
        return {"success": True, "already_active": False, "switched": switched, "quest": quest}

    async def advance_mega_quest(
        self, user_id: int, guild_id: int, quest_type: str, amount: int, now: Optional[int] = None
    ) -> Optional[dict[str, Any]]:
        """Advance the highest-priority active Mega Quest with an incomplete
        primary or secondary objective matching `quest_type` (equipped pet first,
        then most recently selected). Returns progress info (and `completed: True`
        if both primary and secondary objectives are now complete), or None."""
        if amount <= 0:
            return None
        cur = await self.conn.execute(
            """
            SELECT q.*, p.level, p.equipped, p.mega_form
            FROM pet_mega_quests q
            JOIN user_pets p
              ON p.user_id = q.user_id AND p.guild_id = q.guild_id AND p.species_id = q.species_id
            WHERE q.user_id = ? AND q.guild_id = ? AND q.status = 'active'
              AND p.mega_form IS NULL AND p.level >= ?
              AND (
                  (q.quest_type = ? AND q.progress < q.target)
                  OR (q.secondary_type = ? AND q.secondary_progress < q.secondary_target)
              )
            ORDER BY p.equipped DESC, q.updated_at DESC
            LIMIT 1
            """,
            (user_id, guild_id, pet_catalog.MEGA_LEVEL, quest_type, quest_type),
        )
        row = await cur.fetchone()
        if not row:
            return None

        quest = dict(row)
        now = now if now is not None else int(time.time())
        new_progress = quest["progress"]
        new_sec_progress = quest.get("secondary_progress") or 0
        sec_target = quest.get("secondary_target") or 0

        if quest["quest_type"] == quest_type and new_progress < quest["target"]:
            new_progress = min(quest["target"], new_progress + amount)
        if quest.get("secondary_type") == quest_type and new_sec_progress < sec_target:
            new_sec_progress = min(sec_target, new_sec_progress + amount)

        completed = (new_progress >= quest["target"]) and (new_sec_progress >= sec_target)
        species_id = quest["species_id"]
        old_stage = pet_catalog.stage_for_level(species_id, quest["level"], mega_form=None)

        if completed:
            target_form = quest["target_form"]
            await self.conn.execute(
                "UPDATE pet_mega_quests SET progress = ?, secondary_progress = ?, status = 'completed', updated_at = ? "
                "WHERE user_id = ? AND guild_id = ? AND species_id = ?",
                (new_progress, new_sec_progress, now, user_id, guild_id, species_id),
            )
            await self.conn.execute(
                "UPDATE user_pets SET mega_form = ? WHERE user_id = ? AND guild_id = ? AND species_id = ?",
                (target_form, user_id, guild_id, species_id),
            )
            await self.conn.commit()
            new_stage = pet_catalog.stage_for_level(species_id, quest["level"], mega_form=target_form)
            return {
                "progressed": True,
                "completed": True,
                "species_id": species_id,
                "choice": quest["choice"],
                "quest_type": quest["quest_type"],
                "target_form": target_form,
                "progress": new_progress,
                "target": quest["target"],
                "secondary_type": quest.get("secondary_type"),
                "secondary_progress": new_sec_progress,
                "secondary_target": sec_target,
                "old_stage": old_stage,
                "new_stage": new_stage,
            }

        await self.conn.execute(
            "UPDATE pet_mega_quests SET progress = ?, secondary_progress = ?, updated_at = ? "
            "WHERE user_id = ? AND guild_id = ? AND species_id = ?",
            (new_progress, new_sec_progress, now, user_id, guild_id, species_id),
        )
        await self.conn.commit()
        return {
            "progressed": True,
            "completed": False,
            "species_id": species_id,
            "choice": quest["choice"],
            "quest_type": quest["quest_type"],
            "target_form": quest["target_form"],
            "progress": new_progress,
            "target": quest["target"],
            "secondary_type": quest.get("secondary_type"),
            "secondary_progress": new_sec_progress,
            "secondary_target": sec_target,
            "old_stage": old_stage,
        }

    async def reset_incomplete_deep_focus(
        self, user_id: int, guild_id: int, now: Optional[int] = None
    ) -> Optional[dict[str, Any]]:
        """Reset an active `deep_focus` timer if a session ended before hitting
        the 2-hour unbroken target (preserves any completed 2h timer or trivia progress)."""
        cur = await self.conn.execute(
            """
            SELECT species_id, target_form, progress, target
            FROM pet_mega_quests
            WHERE user_id = ? AND guild_id = ? AND status = 'active'
              AND quest_type = 'deep_focus' AND progress > 0 AND progress < target
            LIMIT 1
            """,
            (user_id, guild_id),
        )
        row = await cur.fetchone()
        if not row:
            return None
        info = dict(row)
        now = now if now is not None else int(time.time())
        await self.conn.execute(
            """
            UPDATE pet_mega_quests
            SET progress = 0, updated_at = ?
            WHERE user_id = ? AND guild_id = ? AND status = 'active'
              AND quest_type = 'deep_focus' AND progress > 0 AND progress < target
            """,
            (now, user_id, guild_id),
        )
        await self.conn.commit()
        return info

    async def get_food_inventory(self, user_id: int, guild_id: int) -> dict[str, int]:
        inventory = await self.get_inventory(user_id, guild_id)
        return {item_id: qty for item_id, qty in inventory.items() if item_id in food_catalog.FOODS}

    async def buy_food(self, user_id: int, guild_id: int, food_id: str, qty: int = 1) -> dict[str, Any]:
        """Returns {'success': True, 'total_price': int, 'qty': int} or
        {'success': False, 'reason': 'not_found' | 'insufficient_funds'}."""
        if food_id not in food_catalog.FOODS:
            return {"success": False, "reason": "not_found"}

        total_price = food_catalog.FOODS[food_id]["cost"] * qty
        spent = await self.spend_coins(user_id, guild_id, total_price)
        if not spent:
            return {"success": False, "reason": "insufficient_funds"}

        await self.add_item(user_id, guild_id, food_id, qty)
        await self.get_or_create_currency(user_id, guild_id)
        await self.conn.execute(
            "UPDATE user_currency SET items_purchased = items_purchased + ? WHERE user_id = ? AND guild_id = ?",
            (qty, user_id, guild_id),
        )
        await self.conn.commit()
        return {"success": True, "total_price": total_price, "qty": qty}

    async def feed_pet(self, user_id: int, guild_id: int, food_id: str, qty: int = 1) -> dict[str, Any]:
        """Consume `qty` of an owned food item, feeding all of its XP to
        the equipped pet. Returns {'success': False, 'reason':
        'not_found' | 'no_pet_equipped' | 'not_owned'} or a merged
        {'success': True, 'xp_gained', 'qty', **grant_pet_xp() result}."""
        if food_id not in food_catalog.FOODS:
            return {"success": False, "reason": "not_found"}
        if not await self.get_equipped_pet(user_id, guild_id):
            return {"success": False, "reason": "no_pet_equipped"}

        removed = await self.remove_item(user_id, guild_id, food_id, qty)
        if not removed:
            return {"success": False, "reason": "not_owned"}

        total_xp = food_catalog.FOODS[food_id]["xp"] * qty
        result = await self.grant_pet_xp(user_id, guild_id, total_xp)
        return {"success": True, "qty": qty, **result}

    async def sell_food(self, user_id: int, guild_id: int, food_id: str, qty: int = 1) -> dict[str, Any]:
        """Sell owned food back for FOOD_SELL_RATE of its shop price.
        Returns {'success': False, 'reason': 'not_found' | 'not_owned'}
        or {'success': True, 'refund': int, 'qty': int, 'new_balance': int}."""
        if food_id not in food_catalog.FOODS:
            return {"success": False, "reason": "not_found"}
        removed = await self.remove_item(user_id, guild_id, food_id, qty)
        if not removed:
            return {"success": False, "reason": "not_owned"}

        refund = round(food_catalog.FOODS[food_id]["cost"] * config.FOOD_SELL_RATE) * qty
        new_balance = await self.add_coins(user_id, guild_id, refund)
        return {"success": True, "refund": refund, "qty": qty, "new_balance": new_balance}

    # ------------------------------------------------------------------ #
    # Generic per-command cooldowns (`.work` / `.weekly` - see
    # cogs/economy.py). Kept separate from `user_daily`, which is
    # specifically calendar-day-based (IST) rather than a rolling window.
    # ------------------------------------------------------------------ #
    async def get_cooldown(self, user_id: int, guild_id: int, cooldown_id: str) -> Optional[int]:
        cur = await self.conn.execute(
            "SELECT last_used FROM user_cooldowns WHERE user_id = ? AND guild_id = ? AND cooldown_id = ?",
            (user_id, guild_id, cooldown_id),
        )
        row = await cur.fetchone()
        return row["last_used"] if row else None

    async def _set_cooldown(self, user_id: int, guild_id: int, cooldown_id: str, now: int) -> None:
        await self.conn.execute(
            """
            INSERT INTO user_cooldowns (user_id, guild_id, cooldown_id, last_used)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id, guild_id, cooldown_id) DO UPDATE SET last_used = excluded.last_used
            """,
            (user_id, guild_id, cooldown_id, now),
        )

    async def _has_study_focus_today(self, user_id: int, guild_id: int, now: int) -> tuple[bool, int, bool]:
        """Return (bonus_active, today_seconds, active_session_running) for `.work` Focus Bonus."""
        cur = await self.conn.execute(
            """
            SELECT COALESCE(SUM(duration_seconds), 0) AS today_seconds
            FROM session_log
            WHERE user_id = ? AND guild_id = ?
              AND date(start_time, 'unixepoch', ?) = date(?, 'unixepoch', ?)
            """,
            (user_id, guild_id, config.IST_SQL_MODIFIER, now, config.IST_SQL_MODIFIER),
        )
        row = await cur.fetchone()
        today_seconds = int(row["today_seconds"] or 0) if row else 0
        active = await self.get_active_session(user_id, guild_id)
        active_running = bool(active)
        if active_running:
            today_seconds = max(today_seconds, max(0, now - int(active["start_time"])))
        bonus_active = active_running or today_seconds >= config.WORK_STUDY_THRESHOLD_SECONDS
        return bonus_active, today_seconds, active_running

    async def _get_or_create_work_row(self, user_id: int, guild_id: int) -> dict[str, Any]:
        await self.conn.execute(
            "INSERT OR IGNORE INTO user_work (user_id, guild_id) VALUES (?, ?)",
            (user_id, guild_id),
        )
        cur = await self.conn.execute(
            "SELECT * FROM user_work WHERE user_id = ? AND guild_id = ?",
            (user_id, guild_id),
        )
        row = await cur.fetchone()
        return dict(row) if row else {
            "user_id": user_id,
            "guild_id": guild_id,
            "work_streak": 0,
            "total_shifts": 0,
            "shifts_passed": 0,
            "pending_task_json": None,
            "pending_started_at": None,
            "pending_expires_at": None,
        }

    async def _expire_stale_work_shift(self, user_id: int, guild_id: int, work_row: dict[str, Any], now: int) -> dict[str, Any]:
        """Clear an expired pending shift, reset streak, and enforce abandon micro-cooldown."""
        exp = work_row.get("pending_expires_at")
        if work_row.get("pending_task_json") and exp is not None and now > int(exp):
            await self.conn.execute(
                """
                UPDATE user_work
                SET pending_task_json = NULL,
                    pending_started_at = NULL,
                    pending_expires_at = NULL,
                    work_streak = 0
                WHERE user_id = ? AND guild_id = ?
                """,
                (user_id, guild_id),
            )
            last_cd = await self.get_cooldown(user_id, guild_id, "work")
            abandon_stamp = now - max(0, config.WORK_COOLDOWN_SECONDS - config.WORK_ABANDON_COOLDOWN_SECONDS)
            if last_cd is None or abandon_stamp > last_cd:
                await self._set_cooldown(user_id, guild_id, "work", abandon_stamp)
            await self.conn.commit()
            work_row["pending_task_json"] = None
            work_row["pending_started_at"] = None
            work_row["pending_expires_at"] = None
            work_row["work_streak"] = 0
        return work_row

    async def get_work_status(self, user_id: int, guild_id: int, now: Optional[int] = None) -> dict[str, Any]:
        """Inspect `.work` cooldown, shift streak, focus bonus state, and any active pending task."""
        now = now if now is not None else int(time.time())
        work_row = await self._get_or_create_work_row(user_id, guild_id)
        work_row = await self._expire_stale_work_shift(user_id, guild_id, work_row, now)
        last = await self.get_cooldown(user_id, guild_id, "work")
        ready_at = (last + config.WORK_COOLDOWN_SECONDS) if last is not None else now
        study_active, today_seconds, active_running = await self._has_study_focus_today(user_id, guild_id, now)

        pending_public = None
        if work_row.get("pending_task_json"):
            task = json.loads(work_row["pending_task_json"])
            pending_public = {
                "id": task["id"],
                "role": task["role"],
                "emoji": task["emoji"],
                "subject": task["subject"],
                "prompt": task["prompt"],
                "options": task["options"],
                "started_at": work_row["pending_started_at"],
                "expires_at": work_row["pending_expires_at"],
            }

        return {
            "available": ready_at <= now,
            "ready_at": ready_at,
            "retry_after": max(0, ready_at - now),
            "work_streak": work_row["work_streak"],
            "total_shifts": work_row["total_shifts"],
            "shifts_passed": work_row["shifts_passed"],
            "study_bonus_active": study_active,
            "today_seconds": today_seconds,
            "active_session": active_running,
            "pending": pending_public,
        }

    async def start_work_shift(self, user_id: int, guild_id: int, now: Optional[int] = None) -> dict[str, Any]:
        """Issue (or resume) a `.work` shift mini-challenge.

        Re-running before solving/failing returns the exact same pending shift
        so players cannot reroll for easier problems.
        """
        now = now if now is not None else int(time.time())
        work_row = await self._get_or_create_work_row(user_id, guild_id)
        work_row = await self._expire_stale_work_shift(user_id, guild_id, work_row, now)

        last = await self.get_cooldown(user_id, guild_id, "work")
        if last is not None and now - last < config.WORK_COOLDOWN_SECONDS:
            return {
                "success": False,
                "reason": "cooldown",
                "retry_after": config.WORK_COOLDOWN_SECONDS - (now - last),
            }

        study_active, today_seconds, active_running = await self._has_study_focus_today(user_id, guild_id, now)

        if work_row.get("pending_task_json"):
            task_dict = json.loads(work_row["pending_task_json"])
            return {
                "success": True,
                "resumed": True,
                "task": {
                    "id": task_dict["id"],
                    "role": task_dict["role"],
                    "emoji": task_dict["emoji"],
                    "subject": task_dict["subject"],
                    "prompt": task_dict["prompt"],
                    "options": task_dict["options"],
                },
                "started_at": work_row["pending_started_at"],
                "expires_at": work_row["pending_expires_at"],
                "work_streak": work_row["work_streak"],
                "study_bonus_active": study_active,
                "today_seconds": today_seconds,
                "active_session": active_running,
            }

        task = work_tasks.generate_work_task(user_id)
        task_dict = task.to_dict(include_answer=True)
        expires_at = now + config.WORK_PENDING_TTL_SECONDS
        await self.conn.execute(
            """
            UPDATE user_work
            SET pending_task_json = ?, pending_started_at = ?, pending_expires_at = ?
            WHERE user_id = ? AND guild_id = ?
            """,
            (json.dumps(task_dict), now, expires_at, user_id, guild_id),
        )
        await self.conn.commit()

        return {
            "success": True,
            "resumed": False,
            "task": task.to_dict(include_answer=False),
            "started_at": now,
            "expires_at": expires_at,
            "work_streak": work_row["work_streak"],
            "study_bonus_active": study_active,
            "today_seconds": today_seconds,
            "active_session": active_running,
        }

    async def submit_work_shift(
        self, user_id: int, guild_id: int, choice_index: int, now: Optional[int] = None
    ) -> dict[str, Any]:
        """Grade the user's active `.work` shift answer, set the cooldown, and pay bonuses on success."""
        now = now if now is not None else int(time.time())
        work_row = await self._get_or_create_work_row(user_id, guild_id)

        if not work_row.get("pending_task_json"):
            last = await self.get_cooldown(user_id, guild_id, "work")
            if last is not None and now - last < config.WORK_COOLDOWN_SECONDS:
                return {
                    "success": False,
                    "reason": "cooldown",
                    "retry_after": config.WORK_COOLDOWN_SECONDS - (now - last),
                }
            return {"success": False, "reason": "no_shift"}

        exp = work_row.get("pending_expires_at")
        if exp is not None and now > int(exp):
            await self._expire_stale_work_shift(user_id, guild_id, work_row, now)
            return {
                "success": False,
                "reason": "expired",
                "retry_after": config.WORK_ABANDON_COOLDOWN_SECONDS,
            }

        task_dict = json.loads(work_row["pending_task_json"])
        if not isinstance(choice_index, int) or isinstance(choice_index, bool) or not (0 <= choice_index < len(task_dict["options"])):
            return {"success": False, "reason": "invalid_choice"}

        started_at = int(work_row.get("pending_started_at") or now)
        elapsed = max(0, now - started_at)
        correct = choice_index == int(task_dict["correct_index"])

        # Clear pending shift and trigger the full cooldown unconditionally
        await self._set_cooldown(user_id, guild_id, "work", now)

        if not correct:
            await self.conn.execute(
                """
                UPDATE user_work
                SET pending_task_json = NULL,
                    pending_started_at = NULL,
                    pending_expires_at = NULL,
                    work_streak = 0,
                    total_shifts = total_shifts + 1
                WHERE user_id = ? AND guild_id = ?
                """,
                (user_id, guild_id),
            )
            await self.conn.commit()
            cur_wallet = await self.get_or_create_currency(user_id, guild_id)
            return {
                "success": True,
                "correct": False,
                "task": {
                    "id": task_dict["id"],
                    "role": task_dict["role"],
                    "emoji": task_dict["emoji"],
                    "subject": task_dict["subject"],
                    "prompt": task_dict["prompt"],
                    "options": task_dict["options"],
                },
                "chosen_index": choice_index,
                "correct_index": task_dict["correct_index"],
                "explanation": task_dict["explanation"],
                "elapsed": elapsed,
                "coins": 0,
                "xp": 0,
                "new_balance": cur_wallet["coins"],
                "work_streak": 0,
                "leveled_up": False,
                "old_level": None,
                "new_level": None,
                "breakdown": {},
            }

        new_streak = int(work_row.get("work_streak", 0)) + 1
        await self.conn.execute(
            """
            UPDATE user_work
            SET pending_task_json = NULL,
                pending_started_at = NULL,
                pending_expires_at = NULL,
                work_streak = ?,
                total_shifts = total_shifts + 1,
                shifts_passed = shifts_passed + 1
            WHERE user_id = ? AND guild_id = ?
            """,
            (new_streak, user_id, guild_id),
        )

        base_coins = random.randint(config.WORK_COINS_MIN, config.WORK_COINS_MAX)
        base_xp = random.randint(config.WORK_XP_MIN, config.WORK_XP_MAX)

        study_active, _, _ = await self._has_study_focus_today(user_id, guild_id, now)
        study_coins = round(base_coins * config.WORK_STUDY_BONUS_PCT / 100) if study_active else 0
        study_xp = round(base_xp * config.WORK_STUDY_BONUS_PCT / 100) if study_active else 0

        speed_active = elapsed <= config.WORK_SPEED_BONUS_SECONDS
        speed_coins = round(base_coins * config.WORK_SPEED_BONUS_PCT / 100) if speed_active else 0

        streak_pct = min(new_streak * config.WORK_STREAK_STEP_PCT, config.WORK_STREAK_MAX_PCT)
        streak_coins = round(base_coins * streak_pct / 100)

        total_coins = base_coins + study_coins + speed_coins + streak_coins
        total_xp = base_xp + study_xp

        await self.conn.commit()
        new_balance = await self.add_coins(user_id, guild_id, total_coins)
        xp_result = await self.grant_xp(user_id, guild_id, total_xp)

        return {
            "success": True,
            "correct": True,
            "task": {
                "id": task_dict["id"],
                "role": task_dict["role"],
                "emoji": task_dict["emoji"],
                "subject": task_dict["subject"],
                "prompt": task_dict["prompt"],
                "options": task_dict["options"],
            },
            "chosen_index": choice_index,
            "correct_index": task_dict["correct_index"],
            "explanation": task_dict["explanation"],
            "elapsed": elapsed,
            "coins": total_coins,
            "xp": total_xp,
            "new_balance": new_balance,
            "work_streak": new_streak,
            "breakdown": {
                "base_coins": base_coins,
                "study_coins": study_coins,
                "study_bonus_pct": config.WORK_STUDY_BONUS_PCT if study_active else 0,
                "speed_coins": speed_coins,
                "speed_bonus_pct": config.WORK_SPEED_BONUS_PCT if speed_active else 0,
                "streak_coins": streak_coins,
                "streak_bonus_pct": streak_pct,
                "base_xp": base_xp,
                "study_xp": study_xp,
            },
            **xp_result,
        }

    async def claim_work(self, user_id: int, guild_id: int, now: Optional[int] = None) -> dict[str, Any]:
        """Legacy helper removed in favor of interactive start_work_shift + submit_work_shift."""
        return await self.start_work_shift(user_id, guild_id, now=now)

    async def claim_beg(self, user_id: int, guild_id: int, now: Optional[int] = None) -> dict[str, Any]:
        """`.beg` - an even-shorter-cooldown coin grant than `.work`,
        with a chance of coming up empty (see config.BEG_FAIL_CHANCE) -
        pure flavor, meant to be spammed between study blocks. Returns
        {'success': False, 'reason': 'cooldown', 'retry_after': int} or
        {'success': True, 'coins': int (0 on a whiff), 'new_balance': int}."""
        now = now if now is not None else int(time.time())
        last = await self.get_cooldown(user_id, guild_id, "beg")
        if last is not None and now - last < config.BEG_COOLDOWN_SECONDS:
            return {"success": False, "reason": "cooldown", "retry_after": config.BEG_COOLDOWN_SECONDS - (now - last)}

        await self._set_cooldown(user_id, guild_id, "beg", now)
        await self.conn.commit()
        if random.random() < config.BEG_FAIL_CHANCE:
            currency = await self.get_or_create_currency(user_id, guild_id)
            return {"success": True, "coins": 0, "new_balance": currency["coins"]}

        coins = random.randint(config.BEG_COINS_MIN, config.BEG_COINS_MAX)
        new_balance = await self.add_coins(user_id, guild_id, coins)
        return {"success": True, "coins": coins, "new_balance": new_balance}

    async def claim_weekly(self, user_id: int, guild_id: int, now: Optional[int] = None) -> dict[str, Any]:
        """`.weekly` - a large, once-a-week coin grant plus a free
        Mystery Box. Returns {'success': False, 'reason': 'cooldown',
        'retry_after': int} or {'success': True, 'coins', 'new_balance'}."""
        now = now if now is not None else int(time.time())
        last = await self.get_cooldown(user_id, guild_id, "weekly")
        if last is not None and now - last < config.WEEKLY_COOLDOWN_SECONDS:
            return {"success": False, "reason": "cooldown", "retry_after": config.WEEKLY_COOLDOWN_SECONDS - (now - last)}

        coins = random.randint(config.WEEKLY_COINS_MIN, config.WEEKLY_COINS_MAX)
        await self._set_cooldown(user_id, guild_id, "weekly", now)
        await self.conn.commit()
        new_balance = await self.add_coins(user_id, guild_id, coins)
        await self.add_item(user_id, guild_id, "mystery_box", 1)
        return {"success": True, "coins": coins, "new_balance": new_balance}

    # ------------------------------------------------------------------ #
    # `.daily`
    # ------------------------------------------------------------------ #
    async def get_daily_status(self, user_id: int, guild_id: int) -> dict[str, Any]:
        await self.conn.execute(
            "INSERT OR IGNORE INTO user_daily (user_id, guild_id) VALUES (?, ?)",
            (user_id, guild_id),
        )
        await self.conn.commit()
        cur = await self.conn.execute(
            "SELECT * FROM user_daily WHERE user_id = ? AND guild_id = ?", (user_id, guild_id)
        )
        row = await cur.fetchone()
        return dict(row)

    async def claim_daily(self, user_id: int, guild_id: int, now: Optional[int] = None) -> dict[str, Any]:
        """Claim the once-per-IST-day `.daily` reward. Returns
        {'success': False, 'reason': 'already_claimed', ...} if already
        claimed today, otherwise the reward breakdown."""
        now = now if now is not None else int(time.time())
        today = streaks.date_str(now)
        status = await self.get_daily_status(user_id, guild_id)

        if status["last_claim_date"] == today:
            return {"success": False, "reason": "already_claimed", "daily_streak": status["daily_streak"]}

        if status["last_claim_date"] is None:
            new_streak = 1
        elif streaks.days_between(status["last_claim_date"], today) == 1:
            new_streak = status["daily_streak"] + 1
        else:
            new_streak = 1  # missed a day (or more) - streak resets

        reward = economy.compute_daily_reward(new_streak)
        await self.conn.execute(
            "UPDATE user_daily SET last_claim_date = ?, daily_streak = ? WHERE user_id = ? AND guild_id = ?",
            (today, new_streak, user_id, guild_id),
        )
        await self.conn.commit()
        new_balance = await self.add_coins(user_id, guild_id, reward["coins"])
        xp_result = await self.grant_xp(user_id, guild_id, reward["xp"])

        if reward["bonus_box"]:
            await self.add_item(user_id, guild_id, "mystery_box", 1)

        milestone_item = None
        milestone = reward["milestone"]
        if milestone and milestone.get("item"):
            milestone_item = milestone["item"]
            await self.add_item(user_id, guild_id, milestone_item, 1)

        return {
            "success": True,
            "coins": reward["coins"],
            "base_coins": reward["base_coins"],
            "streak_bonus": reward["streak_bonus"],
            "xp": reward["xp"],
            "daily_streak": new_streak,
            "bonus_box": reward["bonus_box"],
            "new_balance": new_balance,
            "leveled_up": xp_result["leveled_up"],
            "old_level": xp_result["old_level"],
            "new_level": xp_result["new_level"],
            "milestone": milestone,
            "milestone_item": milestone_item,
        }

    # ------------------------------------------------------------------ #
    # Dev-configurable branding: tier renames & custom shop tags/titles
    # (see cogs/customization.py, dev-only). utils/xp.py's TIERS and
    # utils/economy.py's SHOP_ITEMS remain the global defaults/fallback
    # if a server never customizes anything - editing those files
    # directly still works too, this is just a no-redeploy option.
    # ------------------------------------------------------------------ #
    async def get_tier_overrides(self, guild_id: int) -> dict[int, str]:
        cur = await self.conn.execute(
            "SELECT level, name FROM guild_tier_overrides WHERE guild_id = ?", (guild_id,)
        )
        rows = await cur.fetchall()
        return {r["level"]: r["name"] for r in rows}

    async def get_effective_tiers(self, guild_id: int) -> list[tuple[int, str]]:
        """utils.xp.TIERS with this guild's renames applied - pass the
        result to utils.xp.tier_for_level(level, tiers=...)."""
        overrides = await self.get_tier_overrides(guild_id)
        if not overrides:
            return TIERS
        return [(level, overrides.get(level, name)) for level, name in TIERS]

    async def set_tier_override(self, guild_id: int, level: int, name: str) -> None:
        await self.conn.execute(
            """
            INSERT INTO guild_tier_overrides (guild_id, level, name) VALUES (?, ?, ?)
            ON CONFLICT(guild_id, level) DO UPDATE SET name = excluded.name
            """,
            (guild_id, level, name),
        )
        await self.conn.commit()

    async def reset_tier_override(self, guild_id: int, level: int) -> bool:
        cur = await self.conn.execute(
            "DELETE FROM guild_tier_overrides WHERE guild_id = ? AND level = ?", (guild_id, level)
        )
        await self.conn.commit()
        return cur.rowcount > 0

    async def reset_all_tier_overrides(self, guild_id: int) -> int:
        cur = await self.conn.execute("DELETE FROM guild_tier_overrides WHERE guild_id = ?", (guild_id,))
        await self.conn.commit()
        return cur.rowcount

    async def get_custom_tags(self, guild_id: int) -> dict[str, dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT item_id, title_text, price FROM guild_custom_tags WHERE guild_id = ?", (guild_id,)
        )
        rows = await cur.fetchall()
        return {
            r["item_id"]: {
                "name": f"Title: {r['title_text']}", "emoji": "\U0001F3F7\uFE0F", "price": r["price"],
                "type": "title", "title_text": r["title_text"],
                "description": "A custom title added by this server's admin.",
            }
            for r in rows
        }

    async def add_custom_tag(self, guild_id: int, title_text: str, price: int) -> str:
        """Returns the generated item_id (e.g. 'custom_the_grinder')."""
        item_id = "custom_" + "".join(c.lower() if c.isalnum() else "_" for c in title_text).strip("_")
        await self.conn.execute(
            """
            INSERT INTO guild_custom_tags (guild_id, item_id, title_text, price) VALUES (?, ?, ?, ?)
            ON CONFLICT(guild_id, item_id) DO UPDATE SET title_text = excluded.title_text, price = excluded.price
            """,
            (guild_id, item_id, title_text, price),
        )
        await self.conn.commit()
        return item_id

    async def remove_custom_tag(self, guild_id: int, item_id: str) -> bool:
        cur = await self.conn.execute(
            "DELETE FROM guild_custom_tags WHERE guild_id = ? AND item_id = ?", (guild_id, item_id)
        )
        await self.conn.commit()
        return cur.rowcount > 0

    # ------------------------------------------------------------------ #
    # Manually-logged progress: chapters, books, PYQs, revisions
    # ------------------------------------------------------------------ #
    async def log_milestone(
        self, user_id: int, guild_id: int, type_: str, label: str,
        subject: Optional[str] = None, chapter: Optional[str] = None, now: Optional[int] = None,
    ) -> None:
        now = now if now is not None else int(time.time())
        await self.conn.execute(
            "INSERT INTO user_milestones (user_id, guild_id, type, subject, chapter, label, logged_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (user_id, guild_id, type_, subject, chapter, label, now),
        )
        await self.conn.commit()

    async def get_milestone_counts(self, user_id: int, guild_id: int) -> dict[str, Any]:
        """{'chapters_completed', 'subtopics_completed', 'books_completed',
        'pyq_years_completed', 'max_revision'} for achievement checks
        and `.progress`."""
        cur = await self.conn.execute(
            "SELECT type, COUNT(*) AS n, COUNT(DISTINCT label) AS distinct_n "
            "FROM user_milestones WHERE user_id = ? AND guild_id = ? GROUP BY type",
            (user_id, guild_id),
        )
        rows = {r["type"]: r for r in await cur.fetchall()}

        max_revision = 0
        if "revision" in rows:
            cur = await self.conn.execute(
                "SELECT MAX(CAST(label AS INTEGER)) AS max_n FROM user_milestones "
                "WHERE user_id = ? AND guild_id = ? AND type = 'revision'",
                (user_id, guild_id),
            )
            r = await cur.fetchone()
            max_revision = r["max_n"] or 0

        return {
            "chapters_completed": rows["chapter"]["n"] if "chapter" in rows else 0,
            "subtopics_completed": rows["subtopic"]["n"] if "subtopic" in rows else 0,
            "books_completed": rows["book"]["n"] if "book" in rows else 0,
            "pyq_years_completed": rows["pyq"]["distinct_n"] if "pyq" in rows else 0,
            "pyqs_completed": rows["pyq"]["distinct_n"] if "pyq" in rows else 0,
            "max_revision": max_revision,
        }

    async def get_recent_milestones(
        self, user_id: int, guild_id: int, type_: Optional[str] = None, limit: int = 10
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM user_milestones WHERE user_id = ? AND guild_id = ?"
        params: list[Any] = [user_id, guild_id]
        if type_:
            query += " AND type = ?"
            params.append(type_)
        query += " ORDER BY logged_at DESC LIMIT ?"
        params.append(limit)
        cur = await self.conn.execute(query, params)
        return [dict(r) for r in await cur.fetchall()]

    async def get_completed_milestones(
        self, user_id: int, guild_id: int, type_: Optional[str] = None, subject: Optional[str] = None
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM user_milestones WHERE user_id = ? AND guild_id = ?"
        params: list[Any] = [user_id, guild_id]
        if type_:
            query += " AND type = ?"
            params.append(type_)
        if subject:
            query += " AND LOWER(subject) = ?"
            params.append(subject.lower())
        query += " ORDER BY logged_at DESC"
        cur = await self.conn.execute(query, tuple(params))
        rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def get_completed_chapter_names(
        self, user_id: int, guild_id: int, subject: Optional[str] = None
    ) -> set[str]:
        rows = await self.get_completed_milestones(user_id, guild_id, type_="chapter", subject=subject)
        return {r["label"].strip().lower() for r in rows}

    # ------------------------------------------------------------------ #
    # Achievements
    # ------------------------------------------------------------------ #
    async def get_unlocked_achievement_ids(self, user_id: int, guild_id: int) -> set[str]:
        cur = await self.conn.execute(
            "SELECT achievement_id FROM achievements_unlocked WHERE user_id = ? AND guild_id = ?",
            (user_id, guild_id),
        )
        rows = await cur.fetchall()
        return {r["achievement_id"] for r in rows}

    async def get_unlocked_achievements_detailed(self, user_id: int, guild_id: int) -> list[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT achievement_id, unlocked_at FROM achievements_unlocked "
            "WHERE user_id = ? AND guild_id = ? ORDER BY unlocked_at DESC",
            (user_id, guild_id),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def get_achievement_context(
        self, user_id: int, guild_id: int, now: Optional[int] = None
    ) -> dict[str, Any]:
        """Gather everything utils/achievements.py's predicates need to
        check a user's progress."""
        now = now if now is not None else int(time.time())
        stats = await self.get_or_create_user_stats(user_id, guild_id)
        currency = await self.get_or_create_currency(user_id, guild_id)
        daily = await self.get_daily_status(user_id, guild_id)
        subject_seconds = await self.get_subject_stats(user_id, guild_id)
        unlocked = await self.get_unlocked_achievement_ids(user_id, guild_id)
        milestone_counts = await self.get_milestone_counts(user_id, guild_id)

        week_ago = now - 7 * 86400
        cur = await self.conn.execute(
            """
            SELECT
                SUM(CASE WHEN CAST(strftime('%H', start_time, 'unixepoch', ?) AS INTEGER)
                         BETWEEN 4 AND 6 THEN 1 ELSE 0 END) AS early_bird,
                SUM(CASE WHEN CAST(strftime('%H', start_time, 'unixepoch', ?) AS INTEGER) >= 23
                          OR CAST(strftime('%H', start_time, 'unixepoch', ?) AS INTEGER) <= 2
                         THEN 1 ELSE 0 END) AS night_owl,
                COUNT(DISTINCT CASE WHEN start_time >= ? THEN date(start_time, 'unixepoch', ?) END) AS active_days,
                MAX(duration_seconds) AS max_s,
                COUNT(CASE WHEN date(start_time, 'unixepoch', ?) = date(?, 'unixepoch', ?) THEN 1 END) AS sessions_today,
                COALESCE(SUM(CASE WHEN date(start_time, 'unixepoch', ?) = date(?, 'unixepoch', ?) THEN duration_seconds END), 0) AS today_seconds,
                COUNT(DISTINCT CASE WHEN date(start_time, 'unixepoch', ?) = date(?, 'unixepoch', ?) AND subject IN ('physics', 'chemistry', 'maths') THEN subject END) AS subjects_today,
                COUNT(DISTINCT CASE WHEN start_time >= ? AND strftime('%w', start_time, 'unixepoch', ?) IN ('0', '6') THEN strftime('%w', start_time, 'unixepoch', ?) END) AS weekend_days
            FROM session_log
            WHERE user_id = ? AND guild_id = ?
            """,
            (
                config.IST_SQL_MODIFIER, config.IST_SQL_MODIFIER, config.IST_SQL_MODIFIER,
                week_ago, config.IST_SQL_MODIFIER,
                config.IST_SQL_MODIFIER, now, config.IST_SQL_MODIFIER,
                config.IST_SQL_MODIFIER, now, config.IST_SQL_MODIFIER,
                config.IST_SQL_MODIFIER, now, config.IST_SQL_MODIFIER,
                week_ago, config.IST_SQL_MODIFIER, config.IST_SQL_MODIFIER,
                user_id, guild_id,
            ),
        )
        row = await cur.fetchone()

        cur_pw = await self.conn.execute(
            """
            SELECT COUNT(*) AS pw_count FROM (
                SELECT strftime('%Y-%W', start_time, 'unixepoch', ?) AS wk
                FROM session_log
                WHERE user_id = ? AND guild_id = ?
                GROUP BY wk
                HAVING COUNT(DISTINCT date(start_time, 'unixepoch', ?)) >= 7
            )
            """,
            (config.IST_SQL_MODIFIER, user_id, guild_id, config.IST_SQL_MODIFIER),
        )
        pw_row = await cur_pw.fetchone()
        perfect_week_count = pw_row["pw_count"] if pw_row else 0

        cur_pets = await self.conn.execute(
            "SELECT COUNT(*) AS count FROM user_pets WHERE user_id = ? AND guild_id = ?",
            (user_id, guild_id),
        )
        pet_row = await cur_pets.fetchone()
        pets_owned = pet_row["count"] if pet_row else 0

        cur_pass = await self.conn.execute(
            "SELECT study_seconds FROM halloween_pass WHERE user_id = ? AND guild_id = ?",
            (user_id, guild_id),
        )
        pass_row = await cur_pass.fetchone()
        pass_level = halloween_catalog.get_current_pass_level(pass_row["study_seconds"])["level"] if pass_row else 0

        cur_lab_unlock = await self.conn.execute(
            "SELECT unlocked_at FROM lab_unlocks WHERE user_id = ? AND guild_id = ?",
            (user_id, guild_id),
        )
        lab_unlocked = (await cur_lab_unlock.fetchone()) is not None

        cur_compounds = await self.conn.execute(
            "SELECT COUNT(DISTINCT compound_id) AS unique_c, COALESCE(SUM(times_crafted), 0) AS total_c FROM lab_compounds WHERE user_id = ? AND guild_id = ?",
            (user_id, guild_id),
        )
        comp_row = await cur_compounds.fetchone()
        lab_unique_compounds = comp_row["unique_c"] if comp_row else 0
        lab_compounds_crafted = comp_row["total_c"] if comp_row else 0

        return {
            "total_seconds": stats["total_seconds"],
            "level": stats["level"],
            "xp": stats["xp"],
            "sessions_count": stats["sessions_count"],
            "current_streak": stats["current_streak"],
            "longest_streak": stats["longest_streak"],
            "daily_streak": daily["daily_streak"],
            "coins_lifetime": currency["lifetime_earned"],
            "boxes_opened": currency["boxes_opened"],
            "items_purchased": currency["items_purchased"],
            "candy_earned": currency.get("candy", 0),
            "lab_unlocked": lab_unlocked,
            "lab_unique_compounds": lab_unique_compounds,
            "lab_compounds_crafted": lab_compounds_crafted,
            "subject_seconds": subject_seconds,
            "early_bird_count": row["early_bird"] or 0 if row else 0,
            "night_owl_count": row["night_owl"] or 0 if row else 0,
            "perfect_week": (row["active_days"] or 0) >= 7 if row else False,
            "perfect_week_count": perfect_week_count,
            "weekend_warrior": (row["weekend_days"] or 0) >= 2 if row else False,
            "all_subjects_today": (row["subjects_today"] or 0) >= 3 if row else False,
            "sessions_today": row["sessions_today"] or 0 if row else 0,
            "today_seconds": row["today_seconds"] or 0 if row else 0,
            "longest_session_seconds": row["max_s"] or 0 if row else 0,
            "pets_owned": pets_owned,
            "halloween_pass_level": pass_level,
            "achievements_count": len(unlocked),
            **milestone_counts,
        }

    async def check_achievements(self, user_id: int, guild_id: int, now: Optional[int] = None) -> list[Achievement]:
        """Evaluate every achievement against current stats, persist
        any newly-earned ones (crediting each one's one-time
        `reward_coins` payout - see utils/achievements.py), and return
        them so callers can announce them (see cogs/sessions.py,
        cogs/economy.py)."""
        now = now if now is not None else int(time.time())
        unlocked = await self.get_unlocked_achievement_ids(user_id, guild_id)
        context = await self.get_achievement_context(user_id, guild_id, now)
        newly = evaluate_achievements(context, unlocked)
        if not newly:
            return []
        for achievement in newly:
            await self.conn.execute(
                "INSERT OR IGNORE INTO achievements_unlocked (user_id, guild_id, achievement_id, unlocked_at) "
                "VALUES (?, ?, ?, ?)",
                (user_id, guild_id, achievement.id, now),
            )
            if achievement.reward_coins:
                await self._add_coins_raw(user_id, guild_id, achievement.reward_coins)
        await self.conn.commit()
        return newly

    # ------------------------------------------------------------------ #
    # Hall of Fame (per-guild all-time record holders)
    # ------------------------------------------------------------------ #
    async def get_hall_of_fame(self, guild_id: int) -> dict[str, Optional[dict[str, Any]]]:
        async def _top(query: str, params: tuple) -> Optional[dict[str, Any]]:
            cur = await self.conn.execute(query, params)
            row = await cur.fetchone()
            if not row or row["value"] is None or row["value"] <= 0:
                return None
            return {"user_id": row["user_id"], "value": row["value"]}

        hof: dict[str, Optional[dict[str, Any]]] = {}
        hof["total_time"] = await _top(
            "SELECT user_id, total_seconds AS value FROM user_stats "
            "WHERE guild_id = ? ORDER BY value DESC LIMIT 1", (guild_id,),
        )
        hof["level"] = await _top(
            "SELECT user_id, level AS value FROM user_stats "
            "WHERE guild_id = ? ORDER BY value DESC LIMIT 1", (guild_id,),
        )
        hof["longest_streak"] = await _top(
            "SELECT user_id, longest_streak AS value FROM user_stats "
            "WHERE guild_id = ? ORDER BY value DESC LIMIT 1", (guild_id,),
        )
        hof["sessions"] = await _top(
            "SELECT user_id, sessions_count AS value FROM user_stats "
            "WHERE guild_id = ? ORDER BY value DESC LIMIT 1", (guild_id,),
        )
        hof["longest_session"] = await _top(
            "SELECT user_id, duration_seconds AS value FROM session_log "
            "WHERE guild_id = ? ORDER BY value DESC LIMIT 1", (guild_id,),
        )
        hof["richest"] = await _top(
            "SELECT user_id, lifetime_earned AS value FROM user_currency "
            "WHERE guild_id = ? ORDER BY value DESC LIMIT 1", (guild_id,),
        )
        hof["achievements"] = await _top(
            "SELECT user_id, COUNT(*) AS value FROM achievements_unlocked "
            "WHERE guild_id = ? GROUP BY user_id ORDER BY value DESC LIMIT 1", (guild_id,),
        )
        for subject in ("physics", "chemistry", "maths"):
            hof[f"subject_{subject}"] = await _top(
                "SELECT user_id, total_seconds AS value FROM subject_stats "
                "WHERE guild_id = ? AND subject = ? ORDER BY value DESC LIMIT 1",
                (guild_id, subject),
            )
        return hof

    # ------------------------------------------------------------------ #
    # `.compare`
    # ------------------------------------------------------------------ #
    async def get_compare_context(self, user_id: int, guild_id: int) -> dict[str, Any]:
        stats = await self.get_or_create_user_stats(user_id, guild_id)
        currency = await self.get_or_create_currency(user_id, guild_id)
        subject_seconds = await self.get_subject_stats(user_id, guild_id)
        unlocked = await self.get_unlocked_achievement_ids(user_id, guild_id)

        cur = await self.conn.execute(
            "SELECT AVG(duration_seconds) AS avg_s, MAX(duration_seconds) AS max_s "
            "FROM session_log WHERE user_id = ? AND guild_id = ?",
            (user_id, guild_id),
        )
        row = await cur.fetchone()

        return {
            "total_seconds": stats["total_seconds"],
            "level": stats["level"],
            "xp": stats["xp"],
            "sessions_count": stats["sessions_count"],
            "current_streak": stats["current_streak"],
            "longest_streak": stats["longest_streak"],
            "coins": currency["coins"],
            "lifetime_earned": currency["lifetime_earned"],
            "achievements_count": len(unlocked),
            "avg_session_seconds": int(row["avg_s"] or 0),
            "longest_session_seconds": int(row["max_s"] or 0),
            "physics_seconds": subject_seconds.get("physics", 0),
            "chemistry_seconds": subject_seconds.get("chemistry", 0),
            "maths_seconds": subject_seconds.get("maths", 0),
        }

    # ------------------------------------------------------------------ #
    # Deep stats analytics (see cogs/stats.py `.stats`)
    # ------------------------------------------------------------------ #
    async def get_session_analytics(self, user_id: int, guild_id: int) -> dict[str, Any]:
        """Aggregate, from completed sessions (session_log), the extra
        numbers the revamped `.stats` embed shows: averages, records,
        and a by-weekday breakdown of *when* someone studies."""
        cur = await self.conn.execute(
            "SELECT COUNT(*) AS n, AVG(duration_seconds) AS avg_s, MAX(duration_seconds) AS max_s, "
            "SUM(xp_earned) AS xp_from_log "
            "FROM session_log WHERE user_id = ? AND guild_id = ?",
            (user_id, guild_id),
        )
        overall = await cur.fetchone()

        # SQLite %w: 0=Sunday .. 6=Saturday. Shifted to IST (see config.IST).
        cur = await self.conn.execute(
            """
            SELECT CAST(strftime('%w', start_time, 'unixepoch', ?) AS INTEGER) AS weekday,
                   SUM(duration_seconds) AS total
            FROM session_log
            WHERE user_id = ? AND guild_id = ?
            GROUP BY weekday
            """,
            (config.IST_SQL_MODIFIER, user_id, guild_id),
        )
        weekday_rows = await cur.fetchall()
        weekday_seconds = {r["weekday"]: r["total"] for r in weekday_rows}

        cur = await self.conn.execute(
            "SELECT subject, SUM(duration_seconds) AS total FROM session_log "
            "WHERE user_id = ? AND guild_id = ? AND subject IS NOT NULL "
            "GROUP BY subject ORDER BY total DESC LIMIT 1",
            (user_id, guild_id),
        )
        top_subject_row = await cur.fetchone()

        return {
            "sessions_logged": overall["n"] or 0,
            "avg_session_seconds": int(overall["avg_s"] or 0),
            "longest_session_seconds": int(overall["max_s"] or 0),
            "weekday_seconds": weekday_seconds,  # {0..6: seconds}, 0=Sunday
            "favorite_subject": top_subject_row["subject"] if top_subject_row else None,
        }

    async def get_weekly_daily_breakdown(self, user_id: int, guild_id: int) -> dict[str, Any]:
        """Fetch daily study breakdown for the 7 days of the current calendar week (Monday to Sunday)
        in IST, with totals, averages, and peak day."""
        import datetime as dt
        now = dt.datetime.now(config.IST)
        monday = (now - dt.timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        monday_ts = int(monday.timestamp())

        cur = await self.conn.execute(
            """
            SELECT strftime('%Y-%m-%d', start_time, 'unixepoch', ?) AS day_str,
                   SUM(duration_seconds) AS total_seconds
            FROM session_log
            WHERE user_id = ? AND guild_id = ? AND start_time >= ?
            GROUP BY day_str
            """,
            (config.IST_SQL_MODIFIER, user_id, guild_id, monday_ts),
        )
        rows = await cur.fetchall()
        day_map = {r["day_str"]: r["total_seconds"] for r in rows}

        days = []
        for i in range(7):
            d = monday + dt.timedelta(days=i)
            d_str = d.strftime("%Y-%m-%d")
            sec = day_map.get(d_str, 0)
            is_today = (d.date() == now.date())
            days.append({
                "day_name": d.strftime("%a").upper(),
                "date_str": d_str,
                "seconds": sec,
                "is_today": is_today,
            })

        total_week_sec = sum(d["seconds"] for d in days)
        active_days = sum(1 for d in days if d["seconds"] > 0)
        days_passed = now.weekday() + 1
        daily_avg = total_week_sec // max(1, days_passed)
        peak_day = max(days, key=lambda d: d["seconds"])

        return {
            "days": days,
            "total_week_seconds": total_week_sec,
            "daily_avg_seconds": daily_avg,
            "active_days_count": active_days,
            "peak_day_name": peak_day["day_name"],
            "peak_day_seconds": peak_day["seconds"],
        }

    async def get_detailed_subject_breakdown(self, user_id: int, guild_id: int) -> dict[str, dict[str, Any]]:
        """Fetch total seconds, session count, and average duration for each subject."""
        cur = await self.conn.execute(
            """
            SELECT subject,
                   COUNT(*) AS session_count,
                   AVG(duration_seconds) AS avg_seconds,
                   SUM(duration_seconds) AS total_seconds
            FROM session_log
            WHERE user_id = ? AND guild_id = ? AND subject IS NOT NULL
            GROUP BY subject
            """,
            (user_id, guild_id),
        )
        rows = await cur.fetchall()
        return {
            r["subject"].lower(): {
                "session_count": r["session_count"] or 0,
                "avg_seconds": int(r["avg_seconds"] or 0),
                "total_seconds": int(r["total_seconds"] or 0),
            }
            for r in rows
        }

    # ------------------------------------------------------------------ #
    # Leaderboards (period-filtered; alltime uses get_alltime_totals above)
    # ------------------------------------------------------------------ #
    async def sum_seconds(
        self, guild_id: int, since: Optional[int], subject: Optional[str] = None
    ) -> dict[int, int]:
        """{user_id: seconds} summed from *completed* sessions in the
        guild, optionally restricted to sessions starting on/after
        `since` and/or to one `subject`."""
        query = "SELECT user_id, SUM(duration_seconds) AS total FROM session_log WHERE guild_id = ?"
        params: list[Any] = [guild_id]
        if since is not None:
            query += " AND start_time >= ?"
            params.append(since)
        if subject is not None:
            query += " AND subject = ?"
            params.append(subject)
        query += " GROUP BY user_id"

        cur = await self.conn.execute(query, params)
        rows = await cur.fetchall()
        return {r["user_id"]: r["total"] for r in rows}

    # ------------------------------------------------------------------ #
    # Pomodoro
    # ------------------------------------------------------------------ #
    async def get_pomodoro(self, channel_id: int) -> Optional[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT * FROM pomodoro_sessions WHERE channel_id = ? AND active = 1", (channel_id,)
        )
        row = await cur.fetchone()
        return dict(row) if row else None

    async def get_all_active_pomodoros(self) -> list[dict[str, Any]]:
        cur = await self.conn.execute("SELECT * FROM pomodoro_sessions WHERE active = 1")
        rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def start_pomodoro(
        self,
        channel_id: int,
        guild_id: int,
        announce_channel_id: Optional[int],
        phase_duration: int,
        now: Optional[int] = None,
    ) -> None:
        now = now if now is not None else int(time.time())
        await self.conn.execute(
            """
            INSERT INTO pomodoro_sessions
                (channel_id, guild_id, announce_channel_id, phase, phase_start, phase_duration, cycle_count, active)
            VALUES (?, ?, ?, 'focus', ?, ?, 0, 1)
            ON CONFLICT(channel_id) DO UPDATE SET
                active = 1, phase = 'focus', phase_start = excluded.phase_start,
                phase_duration = excluded.phase_duration, announce_channel_id = excluded.announce_channel_id,
                cycle_count = 0
            """,
            (channel_id, guild_id, announce_channel_id, now, phase_duration),
        )
        await self.conn.commit()

    async def update_pomodoro_phase(
        self, channel_id: int, phase: str, phase_start: int, phase_duration: int, cycle_count: int
    ) -> None:
        await self.conn.execute(
            """
            UPDATE pomodoro_sessions
            SET phase = ?, phase_start = ?, phase_duration = ?, cycle_count = ?
            WHERE channel_id = ?
            """,
            (phase, phase_start, phase_duration, cycle_count, channel_id),
        )
        await self.conn.commit()

    async def stop_pomodoro(self, channel_id: int) -> None:
        await self.conn.execute(
            "UPDATE pomodoro_sessions SET active = 0 WHERE channel_id = ?", (channel_id,)
        )
        await self.conn.commit()

    # ------------------------------------------------------------------ #
    # Pet granting (used by Hallo-Boxes & Candy Shop)
    # ------------------------------------------------------------------ #
    async def grant_hatched_pet(self, user_id: int, guild_id: int, species_id: str) -> dict[str, Any]:
        """Grant a pet from a box/shop. If duplicate, award pet XP and bonus coins."""
        existing = await self.get_pet(user_id, guild_id, species_id)
        if existing:
            bonus_coins = 500
            bonus_pet_xp = 600
            await self.add_coins(user_id, guild_id, bonus_coins)
            await self.grant_pet_xp(user_id, guild_id, bonus_pet_xp)
            return {
                "new_pet": False,
                "species_id": species_id,
                "pet_xp_bonus": bonus_pet_xp,
                "coin_bonus": bonus_coins,
            }

        now = int(time.time())
        owned = bool(await self.get_owned_pets(user_id, guild_id))
        auto_equip = not owned
        if auto_equip:
            await self.conn.execute(
                "UPDATE user_pets SET equipped = 0 WHERE user_id = ? AND guild_id = ?",
                (user_id, guild_id),
            )
        nickname = pet_catalog.PETS.get(species_id, {}).get("name", species_id.capitalize())
        await self.conn.execute(
            """
            INSERT INTO user_pets (user_id, guild_id, species_id, nickname, level, xp, equipped, acquired_at)
            VALUES (?, ?, ?, ?, 1, 0, ?, ?)
            """,
            (user_id, guild_id, species_id, nickname, int(auto_equip), now),
        )
        await self.conn.commit()
        return {
            "new_pet": True,
            "species_id": species_id,
            "nickname": nickname,
            "auto_equipped": auto_equip,
        }

    # ------------------------------------------------------------------ #
    # Halloween Seasonal Event Methods
    # ------------------------------------------------------------------ #
    async def get_or_create_halloween_pass(self, user_id: int, guild_id: int) -> dict[str, Any]:
        """Fetch or initialize the user's 1 personal Jack-o'-Lantern Season Pass."""
        cur = await self.conn.execute(
            "SELECT * FROM halloween_pass WHERE user_id = ? AND guild_id = ?",
            (user_id, guild_id),
        )
        row = await cur.fetchone()
        if row:
            return dict(row)

        now = int(time.time())
        # Cross-guild fallback: check if user has a pass in ANY guild
        cur_any = await self.conn.execute(
            "SELECT * FROM halloween_pass WHERE user_id = ? ORDER BY study_seconds DESC LIMIT 1",
            (user_id,),
        )
        donor = await cur_any.fetchone()
        if donor:
            donor_dict = dict(donor)
            donor_dict["guild_id"] = guild_id
            await self.conn.execute(
                """
                INSERT OR REPLACE INTO halloween_pass (user_id, guild_id, study_seconds, claimed_level, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (user_id, guild_id, donor_dict["study_seconds"], donor_dict["claimed_level"], donor_dict["created_at"], now),
            )
            await self.conn.commit()
            return donor_dict

        await self.conn.execute(
            """
            INSERT OR IGNORE INTO halloween_pass (user_id, guild_id, study_seconds, claimed_level, created_at, updated_at)
            VALUES (?, ?, 0, 0, ?, ?)
            """,
            (user_id, guild_id, now, now),
        )
        await self.conn.commit()
        cur = await self.conn.execute(
            "SELECT * FROM halloween_pass WHERE user_id = ? AND guild_id = ?",
            (user_id, guild_id),
        )
        row = await cur.fetchone()
        return dict(row) if row else {"user_id": user_id, "guild_id": guild_id, "study_seconds": 0, "claimed_level": 0}

    async def credit_halloween_study(self, user_id: int, guild_id: int, delta_seconds: int) -> dict[str, Any]:
        """Credit study seconds to the Jack-o'-Lantern Season Pass across all user profiles."""
        pass_data = await self.get_or_create_halloween_pass(user_id, guild_id)
        if delta_seconds <= 0:
            return {"pass": pass_data, "new_level_unlocked": None}

        old_seconds = pass_data["study_seconds"]
        new_seconds = old_seconds + delta_seconds
        now = int(time.time())

        # Update across all guilds for this user so it's truly 1 personal pass per account!
        await self.conn.execute(
            "UPDATE halloween_pass SET study_seconds = study_seconds + ?, updated_at = ? WHERE user_id = ?",
            (delta_seconds, now, user_id),
        )
        await self.conn.commit()

        old_lvl = halloween_catalog.get_current_pass_level(old_seconds)
        new_lvl = halloween_catalog.get_current_pass_level(new_seconds)
        new_level_unlocked = new_lvl if new_lvl["level"] > old_lvl["level"] else None

        updated_pass = await self.get_or_create_halloween_pass(user_id, guild_id)
        return {"pass": updated_pass, "new_level_unlocked": new_level_unlocked}

    async def claim_all_halloween_rewards(self, user_id: int, guild_id: int) -> dict[str, Any]:
        """Claim all unlocked and unclaimed Jack-o'-Lantern season pass levels."""
        pass_data = await self.get_or_create_halloween_pass(user_id, guild_id)
        study_seconds = pass_data["study_seconds"]
        claimed_level = pass_data["claimed_level"]

        current_level_info = halloween_catalog.get_current_pass_level(study_seconds)
        max_unlocked_level = current_level_info["level"]

        if max_unlocked_level <= claimed_level:
            return {
                "success": False,
                "reason": "already_claimed",
                "claimed_level": claimed_level,
                "current_level": current_level_info,
            }

        total_candy = 0
        total_coins = 0
        total_boxes: dict[str, int] = {}
        total_items: list[tuple[str, int]] = []
        unlocked_titles: list[str] = []
        claimed_levels_list = []

        for lvl_num in range(claimed_level + 1, max_unlocked_level + 1):
            lvl = halloween_catalog.get_pass_level(lvl_num)
            if not lvl:
                continue
            claimed_levels_list.append(lvl)
            total_candy += lvl.get("candy", 0)
            total_coins += lvl.get("coins", 0)
            for box_id, qty in lvl.get("boxes", []):
                total_boxes[box_id] = total_boxes.get(box_id, 0) + qty
            for item_id, qty in lvl.get("items", []):
                total_items.append((item_id, qty))
            if lvl.get("title"):
                unlocked_titles.append(lvl["title"])

        # Grant rewards
        if total_candy > 0:
            await self._add_candy_raw(user_id, guild_id, total_candy)
        if total_coins > 0:
            await self._add_coins_raw(user_id, guild_id, total_coins)
        for box_id, qty in total_boxes.items():
            await self.add_item(user_id, guild_id, box_id, qty)
        for item_id, qty in total_items:
            await self.add_item(user_id, guild_id, item_id, qty)
        for title in unlocked_titles:
            if title == "The Great Pumpkin":
                await self.add_item(user_id, guild_id, "title_great_pumpkin", 1)

        # Update pass claimed_level across all guilds for this user
        now = int(time.time())
        await self.conn.execute(
            "UPDATE halloween_pass SET claimed_level = ?, updated_at = ? WHERE user_id = ?",
            (max_unlocked_level, now, user_id),
        )
        await self.conn.commit()

        return {
            "success": True,
            "claimed_levels": claimed_levels_list,
            "new_claimed_level": max_unlocked_level,
            "candy": total_candy,
            "coins": total_coins,
            "boxes": total_boxes,
            "items": total_items,
            "titles": unlocked_titles,
        }

    async def open_hallo_box(self, user_id: int, guild_id: int, box_id: str, qty: int = 1) -> dict[str, Any]:
        """Instantly open 1 or more Hallo-Boxes from inventory."""
        box = halloween_catalog.get_box(box_id)
        if not box:
            return {"success": False, "reason": "invalid_box"}

        owned = await self.get_item_qty(user_id, guild_id, box_id)
        if owned < qty:
            return {"success": False, "reason": "insufficient_qty", "owned": owned}

        # Deduct boxes
        await self.add_item(user_id, guild_id, box_id, -qty)

        # Track boxes_opened in user_currency
        await self.conn.execute(
            "UPDATE user_currency SET boxes_opened = boxes_opened + ? WHERE user_id = ? AND guild_id = ?",
            (qty, user_id, guild_id),
        )

        total_candy = 0
        total_coins = 0
        pets_granted = []
        food_granted: dict[str, int] = {}
        items_granted: dict[str, int] = {}

        for _ in range(qty):
            loot = halloween_catalog.generate_box_loot(box_id)
            total_candy += loot["candy"]
            total_coins += loot["coins"]

            if loot.get("pet"):
                pet_res = await self.grant_hatched_pet(user_id, guild_id, loot["pet"])
                pets_granted.append(pet_res)

            if loot.get("food") and loot.get("food_qty", 0) > 0:
                fid = loot["food"]
                fqty = loot["food_qty"]
                food_granted[fid] = food_granted.get(fid, 0) + fqty
                await self.add_item(user_id, guild_id, fid, fqty)

            if loot.get("item") and loot.get("item_qty", 0) > 0:
                iid = loot["item"]
                iqty = loot["item_qty"]
                items_granted[iid] = items_granted.get(iid, 0) + iqty
                await self.add_item(user_id, guild_id, iid, iqty)

        # Add total coins and candy
        await self._add_coins_raw(user_id, guild_id, total_coins)
        await self._add_candy_raw(user_id, guild_id, total_candy)
        await self.conn.commit()

        return {
            "success": True,
            "box": box,
            "quantity": qty,
            "candy": total_candy,
            "coins": total_coins,
            "pets": pets_granted,
            "food": food_granted,
            "items": items_granted,
        }

    async def buy_candy_item(self, user_id: int, guild_id: int, item_key: str, qty: int = 1) -> dict[str, Any]:
        """Purchase an item from the Halloween Candy Shop using Candy."""
        item = halloween_catalog.resolve_candy_shop_item(item_key)
        if not item:
            return {"success": False, "reason": "not_found"}

        item_type = item["type"]
        unit_price = item["candy_price"]
        total_price = unit_price * qty

        if item_type in ("pet", "title") and qty > 1:
            return {"success": False, "reason": "single_only"}

        curr = await self.get_or_create_currency(user_id, guild_id)
        if curr.get("candy", 0) < total_price:
            return {
                "success": False,
                "reason": "insufficient_candy",
                "required": total_price,
                "current": curr.get("candy", 0),
            }

        if item_type == "pet":
            species_id = item["species_id"]
            if await self.get_pet(user_id, guild_id, species_id):
                return {"success": False, "reason": "already_owned"}
            spent = await self.spend_candy(user_id, guild_id, total_price)
            if not spent:
                return {"success": False, "reason": "insufficient_candy"}
            pet_res = await self.grant_hatched_pet(user_id, guild_id, species_id)
            return {"success": True, "item": item, "pet_result": pet_res, "price": total_price}

        elif item_type == "title":
            title_id = item["id"]
            owned = await self.get_item_qty(user_id, guild_id, title_id)
            if owned > 0:
                return {"success": False, "reason": "already_owned"}
            spent = await self.spend_candy(user_id, guild_id, total_price)
            if not spent:
                return {"success": False, "reason": "insufficient_candy"}
            await self.add_item(user_id, guild_id, title_id, 1)
            return {"success": True, "item": item, "price": total_price}

        elif item_type == "boost":
            spent = await self.spend_candy(user_id, guild_id, total_price)
            if not spent:
                return {"success": False, "reason": "insufficient_candy"}
            await self.add_item(user_id, guild_id, item["id"], qty)
            return {"success": True, "item": item, "quantity": qty, "price": total_price}

        return {"success": False, "reason": "unknown_type"}

    # ------------------------------------------------------------------ #
    # Trivia Stats & Leaderboard
    # ------------------------------------------------------------------ #
    async def get_or_create_trivia_stats(self, user_id: int, guild_id: int) -> dict[str, Any]:
        """Fetch or initialize trivia record for (user_id, guild_id)."""
        cur = await self.conn.execute(
            "SELECT * FROM user_trivia_stats WHERE user_id = ? AND guild_id = ?",
            (user_id, guild_id),
        )
        row = await cur.fetchone()
        if row:
            return dict(row)

        await self.conn.execute(
            "INSERT OR IGNORE INTO user_trivia_stats "
            "(user_id, guild_id, questions_attempted, questions_correct, total_marks, total_coins_won, current_streak, best_streak, last_played_at) "
            "VALUES (?, ?, 0, 0, 0, 0, 0, 0, 0)",
            (user_id, guild_id),
        )
        await self.conn.commit()
        return {
            "user_id": user_id,
            "guild_id": guild_id,
            "questions_attempted": 0,
            "questions_correct": 0,
            "total_marks": 0,
            "total_coins_won": 0,
            "current_streak": 0,
            "best_streak": 0,
            "last_played_at": 0,
        }

    async def record_trivia_attempt(
        self,
        user_id: int,
        guild_id: int,
        correct: bool,
        marks: int,
        coins_won: int,
        now: Optional[int] = None,
    ) -> dict[str, Any]:
        """Update trivia stats after a question is checked, managing streaks and coins."""
        now = now if now is not None else int(time.time())
        current = await self.get_or_create_trivia_stats(user_id, guild_id)

        new_attempted = current["questions_attempted"] + 1
        new_correct = current["questions_correct"] + (1 if correct else 0)
        new_marks = current["total_marks"] + marks
        new_coins_won = current["total_coins_won"] + coins_won

        if correct:
            new_streak = current["current_streak"] + 1
            new_best_streak = max(current["best_streak"], new_streak)
        else:
            new_streak = 0
            new_best_streak = current["best_streak"]

        await self.conn.execute(
            """
            UPDATE user_trivia_stats
            SET questions_attempted = ?,
                questions_correct = ?,
                total_marks = ?,
                total_coins_won = ?,
                current_streak = ?,
                best_streak = ?,
                last_played_at = ?
            WHERE user_id = ? AND guild_id = ?
            """,
            (
                new_attempted,
                new_correct,
                new_marks,
                new_coins_won,
                new_streak,
                new_best_streak,
                now,
                user_id,
                guild_id,
            ),
        )

        if coins_won > 0:
            await self._add_coins_raw(user_id, guild_id, coins_won)

        await self.conn.commit()

        mega_quest_result = None
        if correct:
            mega_quest_result = await self.advance_mega_quest(
                user_id, guild_id, "trivia_correct", 1, now=now
            )

        return {
            "questions_attempted": new_attempted,
            "questions_correct": new_correct,
            "total_marks": new_marks,
            "total_coins_won": new_coins_won,
            "current_streak": new_streak,
            "best_streak": new_best_streak,
            "coins_won": coins_won,
            "mega_quest_result": mega_quest_result,
        }

    async def get_trivia_leaderboard(self, guild_id: int, limit: int = 10) -> list[dict[str, Any]]:
        """Return the top trivia performers for a guild ordered by total_marks DESC."""
        cur = await self.conn.execute(
            """
            SELECT user_id, questions_attempted, questions_correct, total_marks, total_coins_won, current_streak, best_streak
            FROM user_trivia_stats
            WHERE guild_id = ? AND questions_attempted > 0
            ORDER BY total_marks DESC, questions_correct DESC
            LIMIT ?
            """,
            (guild_id, limit),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def get_user_trivia_rank(self, user_id: int, guild_id: int) -> tuple[int, int]:
        """Return (rank, total_players) for a user in the trivia leaderboard."""
        cur = await self.conn.execute(
            """
            SELECT COUNT(*) + 1
            FROM user_trivia_stats
            WHERE guild_id = ? AND questions_attempted > 0 AND (
                total_marks > (SELECT COALESCE(total_marks, -999999) FROM user_trivia_stats WHERE user_id = ? AND guild_id = ?)
                OR (
                    total_marks = (SELECT COALESCE(total_marks, -999999) FROM user_trivia_stats WHERE user_id = ? AND guild_id = ?)
                    AND questions_correct > (SELECT COALESCE(questions_correct, 0) FROM user_trivia_stats WHERE user_id = ? AND guild_id = ?)
                )
            )
            """,
            (guild_id, user_id, guild_id, user_id, guild_id, user_id, guild_id),
        )
        row = await cur.fetchone()
        rank = row[0] if row else 1

        cur = await self.conn.execute(
            "SELECT COUNT(*) FROM user_trivia_stats WHERE guild_id = ? AND questions_attempted > 0",
            (guild_id,),
        )
        total_players = (await cur.fetchone())[0]
        return rank, max(1, total_players)

    # ------------------------------------------------------------------ #
    # Top 3 Leaderboard Daily Dawn Perks
    # ------------------------------------------------------------------ #
    async def get_top3_members(self, guild_id: int) -> list[tuple[int, int]]:
        """Return list of (user_id, total_seconds) for the top 3 all-time
        study leaders in guild_id with > 0 seconds."""
        totals = await self.get_alltime_totals(guild_id)
        ranking = sorted(totals.items(), key=lambda kv: kv[1], reverse=True)
        return [(uid, secs) for uid, secs in ranking[:3] if secs > 0]

    async def get_top3_daily_claim(
        self, user_id: int, guild_id: int, claim_date: str
    ) -> Optional[dict[str, Any]]:
        """Return claim row if user has claimed their top 3 daily perk on claim_date."""
        cur = await self.conn.execute(
            "SELECT * FROM top3_daily_claims WHERE user_id = ? AND guild_id = ? AND claim_date = ?",
            (user_id, guild_id, claim_date),
        )
        row = await cur.fetchone()
        return dict(row) if row else None

    async def claim_top3_daily_perk(
        self, user_id: int, guild_id: int, rank: int, claim_date: str, now: Optional[int] = None
    ) -> Optional[dict[str, Any]]:
        """Award unique daily dawn perk to a top-3 leaderboard member.
        Returns perk details dictionary, or None if already claimed today."""
        now = now if now is not None else int(time.time())
        existing = await self.get_top3_daily_claim(user_id, guild_id, claim_date)
        if existing:
            return None

        if rank == 1:
            perk_name = "Sovereign's Dawn Blessing"
            badge = "👑 Rank #1 Sovereign"
            coins_award = 120
            item_award = "mystery_box"
            item_name = "Ancient Mystery Chest"
            boost_desc = "+100% XP & Coin Gain (2 Hours)"
            await self.activate_effect(user_id, guild_id, "xp_boost", 7200, multiplier=2, now=now)
            await self.activate_effect(user_id, guild_id, "coin_boost", 7200, multiplier=2, now=now)
        elif rank == 2:
            perk_name = "Ascendant's Dawn Grace"
            badge = "⚔️ Rank #2 Ascendant"
            coins_award = 80
            item_award = "streak_freeze"
            item_name = "Glacial Streak Freeze"
            boost_desc = "+100% XP Boost (1.5 Hours)"
            await self.activate_effect(user_id, guild_id, "xp_boost", 5400, multiplier=2, now=now)
        elif rank == 3:
            perk_name = "Vanguard's Dawn Resolve"
            badge = "🥉 Rank #3 Vanguard"
            coins_award = 50
            item_award = "xp_boost"
            item_name = "Bottle o' XP Elixir"
            boost_desc = "+100% Coin Boost (1 Hour)"
            await self.activate_effect(user_id, guild_id, "coin_boost", 3600, multiplier=2, now=now)
        else:
            return None

        await self.add_coins(user_id, guild_id, coins_award)
        if item_award:
            await self.add_item(user_id, guild_id, item_award, 1)

        await self.conn.execute(
            """
            INSERT INTO top3_daily_claims (user_id, guild_id, rank, claim_date, claimed_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (user_id, guild_id, rank, claim_date, now),
        )
        await self.conn.commit()

        return {
            "rank": rank,
            "perk_name": perk_name,
            "badge": badge,
            "coins": coins_award,
            "item_award": item_award,
            "item_name": item_name,
            "boost_desc": boost_desc,
        }

    # ------------------------------------------------------------------ #
    # Chronotes: User Study Notebook Database Operations
    # ------------------------------------------------------------------ #
    async def create_note(
        self, user_id: int, guild_id: int, title: str, content: str,
        subject: str = "General", image_url: Optional[str] = None,
        is_pinned: bool = False, color_hex: str = "#38BDF8", now: Optional[int] = None,
    ) -> int:
        now = now if now is not None else int(time.time())
        cur = await self.conn.execute(
            """
            INSERT INTO user_notes (user_id, guild_id, title, subject, content, image_url, is_pinned, color_hex, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (user_id, guild_id, title.strip(), subject.strip(), content.strip(), image_url, 1 if is_pinned else 0, color_hex, now, now),
        )
        await self.conn.commit()
        return cur.lastrowid

    async def get_user_notes(
        self, user_id: int, guild_id: int, subject: Optional[str] = None,
        search: Optional[str] = None, pinned_only: bool = False, limit: int = 50,
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM user_notes WHERE user_id = ? AND guild_id = ?"
        params: list[Any] = [user_id, guild_id]

        if subject and subject.lower() not in ("all", "any"):
            query += " AND LOWER(subject) = ?"
            params.append(subject.lower())

        if pinned_only:
            query += " AND is_pinned = 1"

        if search:
            query += " AND (title LIKE ? OR content LIKE ?)"
            s_param = f"%{search.strip()}%"
            params.extend([s_param, s_param])

        query += " ORDER BY is_pinned DESC, updated_at DESC LIMIT ?"
        params.append(limit)

        cur = await self.conn.execute(query, tuple(params))
        rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def get_note_by_id(self, note_id: int, user_id: int) -> Optional[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT * FROM user_notes WHERE note_id = ? AND user_id = ?",
            (note_id, user_id),
        )
        row = await cur.fetchone()
        return dict(row) if row else None

    async def update_note(
        self, note_id: int, user_id: int, title: Optional[str] = None,
        content: Optional[str] = None, subject: Optional[str] = None,
        is_pinned: Optional[int] = None, image_url: Optional[str] = None,
        now: Optional[int] = None,
    ) -> bool:
        note = await self.get_note_by_id(note_id, user_id)
        if not note:
            return False

        now = now if now is not None else int(time.time())
        new_title = title if title is not None else note["title"]
        new_content = content if content is not None else note["content"]
        new_subject = subject if subject is not None else note["subject"]
        new_pinned = is_pinned if is_pinned is not None else note["is_pinned"]
        new_image = image_url if image_url is not None else note["image_url"]

        await self.conn.execute(
            """
            UPDATE user_notes
            SET title = ?, content = ?, subject = ?, is_pinned = ?, image_url = ?, updated_at = ?
            WHERE note_id = ? AND user_id = ?
            """,
            (new_title, new_content, new_subject, new_pinned, new_image, now, note_id, user_id),
        )
        await self.conn.commit()
        return True

    async def delete_note(self, note_id: int, user_id: int) -> bool:
        cur = await self.conn.execute(
            "DELETE FROM user_notes WHERE note_id = ? AND user_id = ?",
            (note_id, user_id),
        )
        await self.conn.commit()
        return cur.rowcount > 0

    async def get_note_stats(self, user_id: int, guild_id: int) -> dict[str, Any]:
        cur = await self.conn.execute(
            "SELECT COUNT(*) AS total, SUM(CASE WHEN is_pinned = 1 THEN 1 ELSE 0 END) AS pinned FROM user_notes WHERE user_id = ? AND guild_id = ?",
            (user_id, guild_id),
        )
        row = await cur.fetchone()
        total = row["total"] if row and row["total"] else 0
        pinned = row["pinned"] if row and row["pinned"] else 0

        cur_sub = await self.conn.execute(
            "SELECT subject, COUNT(*) AS count FROM user_notes WHERE user_id = ? AND guild_id = ? GROUP BY subject",
            (user_id, guild_id),
        )
        sub_rows = await cur_sub.fetchall()
        subject_counts = {r["subject"]: r["count"] for r in sub_rows}

        return {"total": total, "pinned": pinned, "subject_counts": subject_counts}

    # ------------------------------------------------------------------ #
    # Trivia Question Cache (Pre-generator & Instant Serving)
    # ------------------------------------------------------------------ #
    async def cache_question(
        self,
        question_id: str,
        subject_id: str,
        chapter_id: str,
        topic_id: str,
        question_data: dict[str, Any] | str,
        created_at: Optional[int] = None,
    ) -> bool:
        """Store a pre-generated question in the cache."""
        now = created_at if created_at is not None else int(time.time())
        raw_json = json.dumps(question_data) if isinstance(question_data, dict) else str(question_data)
        cur = await self.conn.execute(
            """
            INSERT OR IGNORE INTO trivia_question_cache
                (id, subject_id, chapter_id, topic_id, question_data, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (str(question_id), str(subject_id).lower(), str(chapter_id).lower(), str(topic_id).lower(), raw_json, now),
        )
        await self.conn.commit()
        return cur.rowcount > 0

    async def pop_cached_question(
        self,
        subject: Optional[str] = None,
        chapter: Optional[str] = None,
        topic: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Atomically pop (select and delete) a matching cached question.
        
        Guarantees that a question is served at most once and deleted immediately.
        """
        clauses: list[str] = []
        params: list[Any] = []

        if subject:
            sub = subject.lower().strip()
            if sub in ("math", "maths", "m"):
                sub = "mathematics"
            elif sub in ("phys", "p"):
                sub = "physics"
            elif sub in ("chem", "c"):
                sub = "chemistry"
            clauses.append("subject_id = ?")
            params.append(sub)

        if chapter:
            ch = chapter.lower().strip()
            clauses.append("(chapter_id = ? OR chapter_id = ?)")
            params.extend([ch, ch.replace(" ", "-")])

        if topic:
            top = topic.lower().strip()
            clauses.append("(topic_id = ? OR topic_id = ?)")
            params.extend([top, top.replace(" ", "-")])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        query = f"SELECT id, question_data FROM trivia_question_cache {where_sql} ORDER BY RANDOM() LIMIT 1"

        cur = await self.conn.execute(query, params)
        row = await cur.fetchone()
        if not row:
            return None

        q_id = row["id"]
        data_raw = row["question_data"]

        # Delete immediately so questions are never reused
        await self.conn.execute("DELETE FROM trivia_question_cache WHERE id = ?", (q_id,))
        await self.conn.commit()

        try:
            return json.loads(data_raw)
        except Exception:
            log.exception(f"Failed to decode cached question json for ID {q_id}")
            return None

    async def count_cached_questions(self, topic_id: str) -> int:
        """Count cached questions for a given topic."""
        top = topic_id.lower().strip()
        cur = await self.conn.execute(
            "SELECT COUNT(*) FROM trivia_question_cache WHERE topic_id = ? OR topic_id = ?",
            (top, top.replace(" ", "-")),
        )
        row = await cur.fetchone()
        return row[0] if row else 0

    async def get_cache_stats(self) -> dict[str, Any]:
        """Aggregate statistics about pre-generated questions in cache."""
        cur = await self.conn.execute("SELECT COUNT(*) FROM trivia_question_cache")
        total = (await cur.fetchone())[0]

        cur_sub = await self.conn.execute(
            "SELECT subject_id, COUNT(*) AS count FROM trivia_question_cache GROUP BY subject_id"
        )
        sub_rows = await cur_sub.fetchall()
        by_subject = {r["subject_id"]: r["count"] for r in sub_rows}

        cur_ch = await self.conn.execute(
            "SELECT COUNT(DISTINCT chapter_id) FROM trivia_question_cache"
        )
        ch_count = (await cur_ch.fetchone())[0]

        cur_top = await self.conn.execute(
            "SELECT COUNT(DISTINCT topic_id) FROM trivia_question_cache"
        )
        top_count = (await cur_top.fetchone())[0]

        return {
            "total": total,
            "by_subject": by_subject,
            "distinct_chapters": ch_count,
            "distinct_topics": top_count,
        }

    async def clear_cache(self) -> int:
        """Wipe all cached questions."""
        cur = await self.conn.execute("DELETE FROM trivia_question_cache")
        await self.conn.commit()
        return cur.rowcount

    # ------------------------------------------------------------------ #
    # Key-Value Persistence (e.g. Wave Generator State)
    # ------------------------------------------------------------------ #
    async def get_kv(self, key: str, default: Optional[str] = None) -> Optional[str]:
        cur = await self.conn.execute("SELECT value FROM bot_kv_store WHERE key = ?", (key,))
        row = await cur.fetchone()
        return row[0] if row else default

    async def set_kv(self, key: str, value: str) -> None:
        await self.conn.execute(
            "INSERT INTO bot_kv_store (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )
        await self.conn.commit()

    # ------------------------------------------------------------------ #
    # The Lab DLC & Organic Chemistry Mode
    # ------------------------------------------------------------------ #
    async def get_lab_chemistry_hours(self, user_id: int, guild_id: int) -> float:
        """Total all-time study hours in Chemistry for this user in this guild."""
        cur = await self.conn.execute(
            "SELECT total_seconds FROM subject_stats WHERE user_id = ? AND guild_id = ? AND subject = 'chemistry'",
            (user_id, guild_id),
        )
        row = await cur.fetchone()
        return (row["total_seconds"] / 3600.0) if row else 0.0

    async def get_lab_unlock(self, user_id: int, guild_id: int) -> Optional[dict[str, Any]]:
        """Return unlock record if user has unlocked The Lab in this guild, else None."""
        cur = await self.conn.execute(
            "SELECT * FROM lab_unlocks WHERE user_id = ? AND guild_id = ?",
            (user_id, guild_id),
        )
        row = await cur.fetchone()
        return dict(row) if row else None

    async def set_lab_unlock(
        self, user_id: int, guild_id: int, now: Optional[int] = None
    ) -> dict[str, Any]:
        """Unlock The Lab DLC. Requires >=30h chemistry study and 60,000 coins.
        Deducts 60,000 coins atomically and records the unlock.
        """
        now = now if now is not None else int(time.time())
        existing = await self.get_lab_unlock(user_id, guild_id)
        if existing:
            return {"success": True, "already_unlocked": True, "unlocked_at": existing["unlocked_at"]}

        chem_hours = await self.get_lab_chemistry_hours(user_id, guild_id)
        if chem_hours < lab_catalog.LAB_CHEMISTRY_HOURS_REQUIRED:
            raise ValueError(
                f"Insufficient chemistry hours: {chem_hours:.1f}h / {lab_catalog.LAB_CHEMISTRY_HOURS_REQUIRED:.1f}h"
            )

        curr = await self.get_or_create_currency(user_id, guild_id)
        if curr["coins"] < lab_catalog.LAB_UNLOCK_PRICE:
            raise ValueError(
                f"Insufficient Chronocoins: {curr['coins']:,} / {lab_catalog.LAB_UNLOCK_PRICE:,}"
            )

        # Atomic deduction and unlock insertion
        await self.conn.execute(
            "UPDATE user_currency SET coins = coins - ? WHERE user_id = ? AND guild_id = ?",
            (lab_catalog.LAB_UNLOCK_PRICE, user_id, guild_id),
        )
        await self.conn.execute(
            "INSERT OR IGNORE INTO lab_unlocks (user_id, guild_id, unlocked_at) VALUES (?, ?, ?)",
            (user_id, guild_id, now),
        )
        await self.conn.commit()
        return {"success": True, "already_unlocked": False, "unlocked_at": now}

    async def get_lab_elements(self, user_id: int, guild_id: int) -> dict[str, int]:
        """Fetch current stock for all 8 Lab elements (defaulting to 0 if not present)."""
        cur = await self.conn.execute(
            "SELECT element, quantity FROM lab_elements WHERE user_id = ? AND guild_id = ?",
            (user_id, guild_id),
        )
        rows = await cur.fetchall()
        inv = {e: 0 for e in lab_catalog.ELEMENT_LIST}
        for r in rows:
            if r["element"] in inv:
                inv[r["element"]] = r["quantity"]
        return inv

    async def add_lab_elements(
        self, user_id: int, guild_id: int, deltas: dict[str, int]
    ) -> tuple[dict[str, int], list[str]]:
        """Add (or deduct) elements to a user's inventory.
        Enforces lab_catalog.ELEMENT_INVENTORY_CAP (500) per element.
        Returns:
            (actual_added_dict, list_of_capped_elements)
        """
        current = await self.get_lab_elements(user_id, guild_id)
        actual_added = {e: 0 for e in lab_catalog.ELEMENT_LIST}
        capped = []

        for elem, delta in deltas.items():
            if elem not in current or delta == 0:
                continue
            cur_qty = current[elem]
            if delta > 0:
                if cur_qty >= lab_catalog.ELEMENT_INVENTORY_CAP:
                    capped.append(elem)
                    actual_added[elem] = 0
                    continue
                new_qty = min(lab_catalog.ELEMENT_INVENTORY_CAP, cur_qty + delta)
                if new_qty == lab_catalog.ELEMENT_INVENTORY_CAP and (cur_qty + delta) >= lab_catalog.ELEMENT_INVENTORY_CAP:
                    capped.append(elem)
                actual_added[elem] = new_qty - cur_qty
            else:
                new_qty = max(0, cur_qty + delta)
                actual_added[elem] = new_qty - cur_qty

            await self.conn.execute(
                """
                INSERT INTO lab_elements (user_id, guild_id, element, quantity)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id, guild_id, element) DO UPDATE SET quantity = ?
                """,
                (user_id, guild_id, elem, new_qty, new_qty),
            )

        await self.conn.commit()
        return actual_added, capped

    def _get_ist_date(self) -> str:
        """Current date string (YYYY-MM-DD) in IST."""
        return dt.datetime.now(config.IST).strftime("%Y-%m-%d")

    async def get_lab_daily(
        self, user_id: int, guild_id: int, date_ist: Optional[str] = None
    ) -> dict[str, Any]:
        """Fetch daily Lab stats (repeat coins & OC minutes) for the given or current IST date."""
        date_str = date_ist or self._get_ist_date()
        cur = await self.conn.execute(
            "SELECT * FROM lab_daily WHERE user_id = ? AND guild_id = ? AND date_ist = ?",
            (user_id, guild_id, date_str),
        )
        row = await cur.fetchone()
        if row:
            return dict(row)
        return {"user_id": user_id, "guild_id": guild_id, "date_ist": date_str, "repeat_coins": 0, "oc_minutes": 0}

    async def add_lab_daily_oc_minutes(
        self, user_id: int, guild_id: int, minutes: int, date_ist: Optional[str] = None
    ) -> int:
        """Increment credited OC minutes for today in IST. Returns the new daily total."""
        date_str = date_ist or self._get_ist_date()
        cur = await self.conn.execute(
            """
            INSERT INTO lab_daily (user_id, guild_id, date_ist, repeat_coins, oc_minutes)
            VALUES (?, ?, ?, 0, ?)
            ON CONFLICT(user_id, guild_id, date_ist) DO UPDATE SET oc_minutes = oc_minutes + excluded.oc_minutes
            RETURNING oc_minutes
            """,
            (user_id, guild_id, date_str, minutes),
        )
        row = await cur.fetchone()
        await self.conn.commit()
        return row["oc_minutes"] if row else minutes

    async def add_lab_daily_repeat_coins(
        self, user_id: int, guild_id: int, coins: int, date_ist: Optional[str] = None
    ) -> int:
        """Credit repeat synthesis coins subject to DAILY_REPEAT_COIN_CAP (1000/day).
        Returns actual coins credited (may be less than requested if cap reached).
        """
        if coins <= 0:
            return 0
        date_str = date_ist or self._get_ist_date()
        daily = await self.get_lab_daily(user_id, guild_id, date_str)
        cur_repeat = daily["repeat_coins"]
        allowed = max(0, min(coins, lab_catalog.DAILY_REPEAT_COIN_CAP - cur_repeat))
        if allowed <= 0:
            return 0

        await self.conn.execute(
            """
            INSERT INTO lab_daily (user_id, guild_id, date_ist, repeat_coins, oc_minutes)
            VALUES (?, ?, ?, ?, 0)
            ON CONFLICT(user_id, guild_id, date_ist) DO UPDATE SET repeat_coins = repeat_coins + ?
            """,
            (user_id, guild_id, date_str, allowed, allowed),
        )
        await self.conn.commit()
        return allowed

    async def get_lab_discovery(
        self, guild_id: int, compound_id: str
    ) -> Optional[dict[str, Any]]:
        """Check if a compound has been synthesized in this server, and by whom."""
        cur = await self.conn.execute(
            "SELECT * FROM lab_discoveries WHERE guild_id = ? AND compound_id = ?",
            (guild_id, compound_id),
        )
        row = await cur.fetchone()
        return dict(row) if row else None

    async def get_all_lab_discoveries(
        self, guild_id: int
    ) -> dict[str, dict[str, Any]]:
        """Return all first discoveries in the guild mapped by compound_id."""
        cur = await self.conn.execute(
            "SELECT * FROM lab_discoveries WHERE guild_id = ?",
            (guild_id,),
        )
        rows = await cur.fetchall()
        return {r["compound_id"]: dict(r) for r in rows}

    async def get_lab_compounds(
        self, user_id: int, guild_id: int
    ) -> dict[str, dict[str, Any]]:
        """Return all compounds synthesized by this user in this guild, mapped by compound_id."""
        cur = await self.conn.execute(
            "SELECT * FROM lab_compounds WHERE user_id = ? AND guild_id = ?",
            (user_id, guild_id),
        )
        rows = await cur.fetchall()
        return {r["compound_id"]: dict(r) for r in rows}

    async def get_lab_compound(
        self, user_id: int, guild_id: int, compound_id: str
    ) -> Optional[dict[str, Any]]:
        """Return synthesis record for a specific compound."""
        cur = await self.conn.execute(
            "SELECT * FROM lab_compounds WHERE user_id = ? AND guild_id = ? AND compound_id = ?",
            (user_id, guild_id, compound_id),
        )
        row = await cur.fetchone()
        return dict(row) if row else None

    async def get_lab_collection_count(
        self, user_id: int, guild_id: int
    ) -> int:
        """Total distinct compounds synthesized by this user."""
        cur = await self.conn.execute(
            "SELECT COUNT(DISTINCT compound_id) FROM lab_compounds WHERE user_id = ? AND guild_id = ? AND times_crafted > 0",
            (user_id, guild_id),
        )
        row = await cur.fetchone()
        return row[0] if row else 0

    async def craft_compound(
        self, user_id: int, guild_id: int, compound_id: str, now: Optional[int] = None
    ) -> dict[str, Any]:
        """Synthesize an organic compound in The Lab.
        Consumes exact element counts, awards coins/XP, checks server discovery,
        category completions, collection milestones, and achievements.
        """
        now = now if now is not None else int(time.time())
        unlock = await self.get_lab_unlock(user_id, guild_id)
        if not unlock:
            raise ValueError("lab_locked")

        compound = lab_catalog.COMPOUND_BY_ID.get(compound_id)
        if not compound:
            raise ValueError(f"unknown_compound:{compound_id}")

        inv = await self.get_lab_elements(user_id, guild_id)
        reqs = compound["elements"]
        for elem, needed in reqs.items():
            if needed > 0 and inv.get(elem, 0) < needed:
                raise ValueError(f"insufficient_{elem}:{inv.get(elem, 0)}/{needed}")

        # Deduct elements
        deduct_deltas = {elem: -needed for elem, needed in reqs.items() if needed > 0}
        await self.add_lab_elements(user_id, guild_id, deduct_deltas)

        # Check existing collection state
        existing = await self.get_lab_compound(user_id, guild_id, compound_id)
        first_time = (existing is None or existing["times_crafted"] == 0)

        # Calculate synthesis rewards
        if first_time:
            coins_earned = lab_catalog.reward_coins_first(compound)
            xp_earned = lab_catalog.reward_xp_first(compound)
            repeat_coins_requested = 0
            repeat_coins_credited = 0
        else:
            repeat_coins_requested = lab_catalog.reward_coins_repeat(compound)
            repeat_coins_credited = await self.add_lab_daily_repeat_coins(user_id, guild_id, repeat_coins_requested)
            coins_earned = repeat_coins_credited
            xp_earned = lab_catalog.reward_xp_repeat(compound)

        # Payout coins and XP
        if coins_earned > 0:
            await self.add_coins(user_id, guild_id, coins_earned)
        if xp_earned > 0:
            await self.grant_xp(user_id, guild_id, xp_earned)

        # Update lab_compounds
        await self.conn.execute(
            """
            INSERT INTO lab_compounds (user_id, guild_id, compound_id, times_crafted, first_crafted_at)
            VALUES (?, ?, ?, 1, ?)
            ON CONFLICT(user_id, guild_id, compound_id) DO UPDATE SET times_crafted = times_crafted + 1
            """,
            (user_id, guild_id, compound_id, now),
        )

        # Check server discovery
        cur_disc = await self.conn.execute(
            """
            INSERT OR IGNORE INTO lab_discoveries (guild_id, compound_id, user_id, discovered_at)
            VALUES (?, ?, ?, ?)
            """,
            (guild_id, compound_id, user_id, now),
        )
        is_discoverer = (cur_disc.rowcount > 0)
        await self.conn.commit()

        # Check category completion
        cat = compound["category"]
        cat_compounds = [c for c in lab_catalog.COMPOUNDS if c["category"] == cat]
        user_compounds = await self.get_lab_compounds(user_id, guild_id)
        newly_completed_category = False
        cat_title = None

        if first_time:
            other_cat_ids = [c["id"] for c in cat_compounds if c["id"] != compound_id]
            if all(cid in user_compounds for cid in other_cat_ids):
                newly_completed_category = True
                cat_title = lab_catalog.CATEGORY_TITLES.get(cat)
                # Category completion bonus: 1,000 coins + Title
                await self.add_coins(user_id, guild_id, 1000)
                if cat_title:
                    item_id = f"title_{cat.lower().replace('-', '_')}"
                    await self.add_item(user_id, guild_id, item_id, 1)

        # Check milestones (25, 50, 75, 100)
        milestone_reward = None
        unique_count = len(user_compounds)
        if first_time and unique_count in lab_catalog.MILESTONE_REWARDS:
            ms = lab_catalog.MILESTONE_REWARDS[unique_count]
            milestone_reward = {"count": unique_count, **ms}
            if ms["type"] == "item":
                await self.add_item(user_id, guild_id, ms["item_id"], ms["quantity"])
            elif ms["type"] == "title":
                item_id = f"title_{ms['title'].lower().replace(' ', '_')}"
                await self.add_item(user_id, guild_id, item_id, 1)
            elif ms["type"] == "grandmaster":
                await self.add_coins(user_id, guild_id, ms["coins"])
                await self.add_item(user_id, guild_id, "title_grandmaster_chemist", 1)

        # Check achievements
        new_achievements = await self.check_achievements(user_id, guild_id)

        times_crafted = (existing["times_crafted"] + 1) if existing else 1
        return {
            "compound": compound,
            "first_time": first_time,
            "times_crafted": times_crafted,
            "is_discoverer": is_discoverer,
            "coins_earned": coins_earned,
            "xp_earned": xp_earned,
            "repeat_coins_requested": repeat_coins_requested,
            "repeat_coins_credited": repeat_coins_credited,
            "repeat_cap_reached": (repeat_coins_requested > repeat_coins_credited),
            "newly_completed_category": newly_completed_category,
            "category": cat,
            "category_title": cat_title,
            "unique_compounds_count": unique_count,
            "milestone_reward": milestone_reward,
            "new_achievements": [a.id for a in new_achievements],
        }

    async def credit_lab_elements(
        self,
        session_id: int,
        user_id: int,
        guild_id: int,
        new_minutes: int,
        now: Optional[int] = None,
    ) -> tuple[dict[str, int], list[str]]:
        """Idempotent per-minute element crediting for an active OC session.
        Applies full rates for first 6 hours of OC time in an IST day, 50% rate after.
        Enforces 500 element inventory cap. Updates sessions.credited_elements JSON.
        """
        if new_minutes <= 0:
            return {e: 0 for e in lab_catalog.ELEMENT_LIST}, []

        cur = await self.conn.execute("SELECT credited_elements FROM sessions WHERE session_id = ?", (session_id,))
        row = await cur.fetchone()
        raw_credited = row["credited_elements"] if row else None
        cur_cumulative = json.loads(raw_credited) if raw_credited else {e: 0 for e in lab_catalog.ELEMENT_LIST}

        daily = await self.get_lab_daily(user_id, guild_id)
        start_min = daily["oc_minutes"]

        session_deltas = {e: 0 for e in lab_catalog.ELEMENT_LIST}
        for i in range(new_minutes):
            is_half = (start_min + i) >= lab_catalog.OC_FULL_RATE_MINUTES
            m_roll = lab_catalog.roll_minute_elements(half_rate=is_half)
            for e, val in m_roll.items():
                session_deltas[e] += val

        # Increment daily OC minutes
        await self.add_lab_daily_oc_minutes(user_id, guild_id, new_minutes)

        # Deposit to user inventory (with 500 cap)
        actual_added, capped = await self.add_lab_elements(user_id, guild_id, session_deltas)

        # Update sessions.credited_elements
        new_cumulative = {e: cur_cumulative.get(e, 0) + session_deltas.get(e, 0) for e in lab_catalog.ELEMENT_LIST}
        await self.conn.execute(
            "UPDATE sessions SET credited_elements = ? WHERE session_id = ?",
            (json.dumps(new_cumulative), session_id),
        )
        await self.conn.commit()
        return session_deltas, capped









