"""SQLite schema definition and versioned migrations for RunCoach."""

from __future__ import annotations

import sqlite3

SCHEMA_VERSION = 1

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS athletes (
    athlete_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    sex TEXT NOT NULL DEFAULT 'female',
    watch_platform TEXT NOT NULL DEFAULT 'garmin',
    watch_model TEXT NOT NULL DEFAULT 'Garmin Forerunner 165',
    active INTEGER NOT NULL DEFAULT 1,
    shadow_mode INTEGER NOT NULL DEFAULT 0,
    hr_max INTEGER NOT NULL DEFAULT 190,
    hr_rest INTEGER NOT NULL DEFAULT 55,
    lthr INTEGER,
    vdot REAL NOT NULL DEFAULT 38.0,
    vdot_updated_at TEXT,
    last_6min_assessment TEXT,
    last_economy_assessment TEXT,
    baseline_efficiency REAL,
    telegram_chat_id TEXT,
    telegram_conversation_id TEXT,
    ics_token TEXT NOT NULL,
    external_calendar_ics_url TEXT NOT NULL DEFAULT '',
    intervals_athlete_id TEXT NOT NULL DEFAULT '',
    intervals_api_key TEXT NOT NULL DEFAULT '',
    garmin_api_key TEXT NOT NULL DEFAULT '',
    weather_lat REAL NOT NULL DEFAULT 52.0907,
    weather_lon REAL NOT NULL DEFAULT 5.1214,
    weather_location TEXT NOT NULL DEFAULT '',
    preferences_json TEXT NOT NULL DEFAULT '{}',
    twin_profile_json TEXT NOT NULL DEFAULT '{}',
    last_optimization_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS oauth_tokens (
    athlete_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    access_token TEXT NOT NULL,
    refresh_token TEXT NOT NULL DEFAULT '',
    expires_at INTEGER NOT NULL DEFAULT 0,
    external_athlete_id TEXT NOT NULL DEFAULT '',
    scope TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (athlete_id, provider),
    FOREIGN KEY (athlete_id) REFERENCES athletes(athlete_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS activities (
    activity_id TEXT PRIMARY KEY,
    athlete_id TEXT NOT NULL,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    start_time TEXT NOT NULL,
    sport_type TEXT NOT NULL,
    distance_m REAL NOT NULL,
    moving_time_sec INTEGER NOT NULL,
    elapsed_time_sec INTEGER NOT NULL,
    avg_hr REAL,
    max_hr REAL,
    elevation_gain_m REAL NOT NULL DEFAULT 0,
    avg_cadence REAL,
    perceived_effort INTEGER,
    trimp REAL NOT NULL DEFAULT 0,
    rtss REAL NOT NULL DEFAULT 0,
    training_load REAL NOT NULL DEFAULT 0,
    mech_load REAL NOT NULL DEFAULT 0,
    efficiency_factor REAL,
    name TEXT NOT NULL DEFAULT '',
    raw_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (athlete_id, source, external_id),
    FOREIGN KEY (athlete_id) REFERENCES athletes(athlete_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_activities_athlete_time
    ON activities(athlete_id, start_time);

CREATE TABLE IF NOT EXISTS planned_workouts (
    workout_id TEXT PRIMARY KEY,
    athlete_id TEXT NOT NULL,
    scheduled_date TEXT NOT NULL,
    workout_type TEXT NOT NULL,
    title TEXT NOT NULL,
    phase TEXT NOT NULL,
    intensity_bucket TEXT NOT NULL,
    total_duration_sec INTEGER NOT NULL,
    estimated_distance_m INTEGER NOT NULL,
    estimated_load REAL NOT NULL,
    steps_json TEXT NOT NULL,
    reasoning TEXT NOT NULL,
    weather_note TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'planned',
    external_sync_id TEXT,
    locked_by_user INTEGER NOT NULL DEFAULT 0,
    physiological_purpose TEXT NOT NULL DEFAULT '',
    rpe_target TEXT NOT NULL DEFAULT '',
    estimated_mech_load REAL NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (athlete_id, scheduled_date),
    FOREIGN KEY (athlete_id) REFERENCES athletes(athlete_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_planned_athlete_date
    ON planned_workouts(athlete_id, scheduled_date);

CREATE TABLE IF NOT EXISTS wellness_daily (
    athlete_id TEXT NOT NULL,
    wellness_date TEXT NOT NULL,
    resting_hr REAL,
    hrv_ms REAL,
    hrv_type TEXT NOT NULL DEFAULT '',
    sleep_secs INTEGER,
    respiration_rpm REAL,
    spo2_pct REAL,
    steps INTEGER,
    weight_kg REAL,
    vo2max REAL,
    source TEXT NOT NULL DEFAULT 'intervals',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (athlete_id, wellness_date),
    FOREIGN KEY (athlete_id) REFERENCES athletes(athlete_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_wellness_athlete_date
    ON wellness_daily(athlete_id, wellness_date);

CREATE TABLE IF NOT EXISTS readiness_checkins (
    athlete_id TEXT NOT NULL,
    checkin_date TEXT NOT NULL,
    energy INTEGER NOT NULL DEFAULT 4,
    soreness INTEGER NOT NULL DEFAULT 0,
    sleep_quality INTEGER NOT NULL DEFAULT 4,
    sick INTEGER NOT NULL DEFAULT 0,
    resting_hr INTEGER,
    hrv_ms REAL,
    note TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (athlete_id, checkin_date),
    FOREIGN KEY (athlete_id) REFERENCES athletes(athlete_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS day_overrides (
    athlete_id TEXT NOT NULL,
    override_date TEXT NOT NULL,
    blocked INTEGER NOT NULL DEFAULT 0,
    preferred INTEGER NOT NULL DEFAULT 0,
    max_minutes INTEGER,
    requested_workout_type TEXT,
    reason TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'user',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (athlete_id, override_date),
    FOREIGN KEY (athlete_id) REFERENCES athletes(athlete_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS garmin_pushes (
    athlete_id TEXT NOT NULL,
    scheduled_date TEXT NOT NULL,
    workout_id TEXT NOT NULL,
    digest TEXT NOT NULL,
    schedule_id TEXT NOT NULL DEFAULT '',
    pushed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (athlete_id, scheduled_date)
);

CREATE TABLE IF NOT EXISTS sync_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    athlete_id TEXT,
    component TEXT NOT NULL,
    status TEXT NOT NULL,
    message TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS users (
    username TEXT PRIMARY KEY,
    athlete_id TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (athlete_id) REFERENCES athletes(athlete_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS sessions (
    session_token TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (username) REFERENCES users(username) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS joint_run_days (
    run_date TEXT PRIMARY KEY,
    partner_a TEXT NOT NULL,
    partner_b TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS push_subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    athlete_id TEXT NOT NULL,
    endpoint TEXT NOT NULL UNIQUE,
    p256dh TEXT NOT NULL DEFAULT '',
    auth TEXT NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (athlete_id) REFERENCES athletes(athlete_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS coach_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    athlete_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (athlete_id) REFERENCES athletes(athlete_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS app_notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    athlete_id TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'info',
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    url TEXT NOT NULL DEFAULT '/?tab=notifications',
    is_read INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (athlete_id) REFERENCES athletes(athlete_id) ON DELETE CASCADE
);
"""

_COLUMN_MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    ("athletes", "telegram_conversation_id", "TEXT"),
    ("athletes", "twin_profile_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("athletes", "last_optimization_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("athletes", "weather_location", "TEXT NOT NULL DEFAULT ''"),
    ("athletes", "garmin_api_key", "TEXT NOT NULL DEFAULT ''"),
    ("garmin_pushes", "schedule_id", "TEXT NOT NULL DEFAULT ''"),
    ("activities", "mech_load", "REAL NOT NULL DEFAULT 0"),
    ("planned_workouts", "physiological_purpose", "TEXT NOT NULL DEFAULT ''"),
    ("planned_workouts", "rpe_target", "TEXT NOT NULL DEFAULT ''"),
    ("planned_workouts", "estimated_mech_load", "REAL NOT NULL DEFAULT 0"),
)


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def apply_migrations(conn: sqlite3.Connection) -> None:
    """Create schema if absent and apply idempotent versioned migrations."""
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.executescript(SCHEMA_SQL)

    current_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if current_version < SCHEMA_VERSION:
        col_cache: dict[str, set[str]] = {}
        for table, column, col_def in _COLUMN_MIGRATIONS:
            if table not in col_cache:
                col_cache[table] = _table_columns(conn, table)
            if col_cache[table] and column not in col_cache[table]:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_def}")
                col_cache[table].add(column)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
