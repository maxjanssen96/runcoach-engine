"""SQLite persistence layer for RunCoach."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterator

from models import (
    Activity,
    Athlete,
    DayOverride,
    Goal,
    PlannedWorkout,
    Preferences,
    ReadinessCheckin,
    WellnessDay,
    WorkoutStep,
)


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


def hash_password(password: str, salt: str | None = None, iterations: int = 200_000) -> str:
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), iterations)
    return f"pbkdf2_sha256${iterations}${salt}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        algo, iters_s, salt, hex_digest = stored_hash.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        candidate = hash_password(password, salt=salt, iterations=int(iters_s))
        return hmac.compare_digest(candidate, stored_hash)
    except Exception:
        return False


class Database:
    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.executescript(SCHEMA_SQL)
            # Lightweight migrations for existing databases
            cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(athletes)").fetchall()
            }
            if "telegram_conversation_id" not in cols:
                conn.execute("ALTER TABLE athletes ADD COLUMN telegram_conversation_id TEXT")
            if "twin_profile_json" not in cols:
                conn.execute("ALTER TABLE athletes ADD COLUMN twin_profile_json TEXT NOT NULL DEFAULT '{}'")
            if "last_optimization_json" not in cols:
                conn.execute("ALTER TABLE athletes ADD COLUMN last_optimization_json TEXT NOT NULL DEFAULT '{}'")
            if "weather_location" not in cols:
                conn.execute("ALTER TABLE athletes ADD COLUMN weather_location TEXT NOT NULL DEFAULT ''")
            if "garmin_api_key" not in cols:
                conn.execute("ALTER TABLE athletes ADD COLUMN garmin_api_key TEXT NOT NULL DEFAULT ''")
            gp_cols = {r[1] for r in conn.execute("PRAGMA table_info(garmin_pushes)").fetchall()}
            if gp_cols and "schedule_id" not in gp_cols:
                conn.execute("ALTER TABLE garmin_pushes ADD COLUMN schedule_id TEXT NOT NULL DEFAULT ''")
            act_cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(activities)").fetchall()
            }
            if "mech_load" not in act_cols:
                conn.execute("ALTER TABLE activities ADD COLUMN mech_load REAL NOT NULL DEFAULT 0")
            pw_cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(planned_workouts)").fetchall()
            }
            if "physiological_purpose" not in pw_cols:
                conn.execute("ALTER TABLE planned_workouts ADD COLUMN physiological_purpose TEXT NOT NULL DEFAULT ''")
            if "rpe_target" not in pw_cols:
                conn.execute("ALTER TABLE planned_workouts ADD COLUMN rpe_target TEXT NOT NULL DEFAULT ''")
            if "estimated_mech_load" not in pw_cols:
                conn.execute("ALTER TABLE planned_workouts ADD COLUMN estimated_mech_load REAL NOT NULL DEFAULT 0")

    def seed_default_athletes(
        self,
        default_lat: float | None = None,
        default_lon: float | None = None,
        default_location: str = "",
    ) -> None:
        """Create Runner B (Garmin demo athlete) and Runner A (Apple Watch admin demo athlete) if absent.

        New athletes get the configured default weather location (RUNCOACH_WEATHER_LAT/LON/LOCATION).
        """

        def _with_default_location(a: Athlete) -> Athlete:
            if default_lat is not None and default_lon is not None:
                a.weather_lat, a.weather_lon = float(default_lat), float(default_lon)
            a.weather_location = default_location or a.weather_location
            return a

        if not self.get_athlete("runner_b"):
            runner_b = Athlete(
                athlete_id="runner_b",
                name="Runner B",
                sex="female",
                watch_platform="garmin",
                watch_model="Garmin Forerunner 165",
                active=True,
                shadow_mode=False,
                hr_max=192,
                hr_rest=56,
                lthr=171,
                vdot=38.0,
                ics_token=secrets.token_urlsafe(18),
                preferences=Preferences(
                    runs_per_week=2,
                    min_runs_per_week=1,
                    max_runs_per_week=5,
                    preferred_days=["wed", "sun"],
                    long_run_day="",
                    max_minutes_by_day={},
                    min_run_minutes=20,
                    injury_sensitivity="conservative",
                    intensity_mode="pace",
                    goal=Goal(goal_type="general_fitness"),
                ),
            )
            self.upsert_athlete(_with_default_location(runner_b))

        if not self.get_athlete("runner_a"):
            runner_a = Athlete(
                athlete_id="runner_a",
                name="Runner A",
                sex="male",
                watch_platform="apple_watch",
                watch_model="Apple Watch",
                active=True,
                shadow_mode=False,
                hr_max=190,
                hr_rest=52,
                lthr=170,
                vdot=44.0,
                ics_token=secrets.token_urlsafe(18),
                preferences=Preferences(
                    runs_per_week=2,
                    min_runs_per_week=1,
                    max_runs_per_week=5,
                    preferred_days=["wed", "sun"],
                    long_run_day="",
                    injury_sensitivity="balanced",
                    intensity_mode="pace",
                    goal=Goal(goal_type="general_fitness"),
                ),
            )
            self.upsert_athlete(_with_default_location(runner_a))

        self.seed_default_users()

    def seed_default_users(self) -> dict[str, str]:
        """Ensure web login accounts exist for runner_a and runner_b. Returns any newly created passwords."""
        created: dict[str, str] = {}
        defaults = [
            ("runner_b", "runner_b", False, os.environ.get("RUNCOACH_RUNNER_B_PASSWORD", "").strip()),
            ("runner_a", "runner_a", True, os.environ.get("RUNCOACH_RUNNER_A_PASSWORD", "").strip()),
        ]
        for username, athlete_id, is_admin, env_pw in defaults:
            if not self.get_user(username):
                pw = env_pw or secrets.token_urlsafe(10)
                self.upsert_user(username, athlete_id, pw, is_admin=is_admin)
                created[username] = pw
        if created:
            cred_path = self.db_path.parent / "initial_credentials.txt"
            lines = [f"{u}: {p}" for u, p in created.items()]
            fd = os.open(str(cred_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
            os.chmod(cred_path, 0o600)
        return created

    # --- Athletes ---

    def _row_to_athlete(self, row: sqlite3.Row) -> Athlete:
        prefs_data = json.loads(row["preferences_json"] or "{}")
        return Athlete(
            athlete_id=row["athlete_id"],
            name=row["name"],
            sex=row["sex"],
            watch_platform=row["watch_platform"],
            watch_model=row["watch_model"],
            active=bool(row["active"]),
            shadow_mode=bool(row["shadow_mode"]),
            hr_max=int(row["hr_max"]),
            hr_rest=int(row["hr_rest"]),
            lthr=int(row["lthr"]) if row["lthr"] is not None else None,
            vdot=float(row["vdot"]),
            vdot_updated_at=row["vdot_updated_at"],
            last_6min_assessment=row["last_6min_assessment"],
            last_economy_assessment=row["last_economy_assessment"],
            baseline_efficiency=(
                float(row["baseline_efficiency"])
                if row["baseline_efficiency"] is not None
                else None
            ),
            telegram_chat_id=row["telegram_chat_id"],
            telegram_conversation_id=row["telegram_conversation_id"],
            ics_token=row["ics_token"],
            external_calendar_ics_url=row["external_calendar_ics_url"] or "",
            intervals_athlete_id=row["intervals_athlete_id"] or "",
            intervals_api_key=row["intervals_api_key"] or "",
            garmin_api_key=(row["garmin_api_key"] or "") if "garmin_api_key" in row.keys() else "",
            weather_lat=float(row["weather_lat"]),
            weather_lon=float(row["weather_lon"]),
            weather_location=(row["weather_location"] or "") if "weather_location" in row.keys() else "",
            preferences=Preferences.from_dict(prefs_data),
            twin_profile=json.loads(row["twin_profile_json"] or "{}") if "twin_profile_json" in row.keys() else {},
            last_optimization=json.loads(row["last_optimization_json"] or "{}") if "last_optimization_json" in row.keys() else {},
        )

    def upsert_athlete(self, athlete: Athlete) -> None:
        if not athlete.ics_token:
            athlete.ics_token = secrets.token_urlsafe(18)
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO athletes (
                    athlete_id, name, sex, watch_platform, watch_model, active,
                    shadow_mode, hr_max, hr_rest, lthr, vdot, vdot_updated_at,
                    last_6min_assessment, last_economy_assessment, baseline_efficiency,
                    telegram_chat_id, telegram_conversation_id, ics_token,
                    external_calendar_ics_url, intervals_athlete_id, intervals_api_key, garmin_api_key,
                    weather_lat, weather_lon, weather_location, preferences_json, twin_profile_json,
                    last_optimization_json, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
                ON CONFLICT(athlete_id) DO UPDATE SET
                    name=excluded.name,
                    sex=excluded.sex,
                    watch_platform=excluded.watch_platform,
                    watch_model=excluded.watch_model,
                    active=excluded.active,
                    shadow_mode=excluded.shadow_mode,
                    hr_max=excluded.hr_max,
                    hr_rest=excluded.hr_rest,
                    lthr=excluded.lthr,
                    vdot=excluded.vdot,
                    vdot_updated_at=excluded.vdot_updated_at,
                    last_6min_assessment=excluded.last_6min_assessment,
                    last_economy_assessment=excluded.last_economy_assessment,
                    baseline_efficiency=excluded.baseline_efficiency,
                    telegram_chat_id=excluded.telegram_chat_id,
                    telegram_conversation_id=excluded.telegram_conversation_id,
                    ics_token=excluded.ics_token,
                    external_calendar_ics_url=excluded.external_calendar_ics_url,
                    intervals_athlete_id=excluded.intervals_athlete_id,
                    intervals_api_key=excluded.intervals_api_key,
                    garmin_api_key=excluded.garmin_api_key,
                    weather_lat=excluded.weather_lat,
                    weather_lon=excluded.weather_lon,
                    weather_location=excluded.weather_location,
                    preferences_json=excluded.preferences_json,
                    twin_profile_json=excluded.twin_profile_json,
                    last_optimization_json=excluded.last_optimization_json,
                    updated_at=CURRENT_TIMESTAMP
                """,
                (
                    athlete.athlete_id,
                    athlete.name,
                    athlete.sex,
                    athlete.watch_platform,
                    athlete.watch_model,
                    int(athlete.active),
                    int(athlete.shadow_mode),
                    athlete.hr_max,
                    athlete.hr_rest,
                    athlete.lthr,
                    athlete.vdot,
                    athlete.vdot_updated_at,
                    athlete.last_6min_assessment,
                    athlete.last_economy_assessment,
                    athlete.baseline_efficiency,
                    athlete.telegram_chat_id,
                    athlete.telegram_conversation_id,
                    athlete.ics_token,
                    athlete.external_calendar_ics_url,
                    athlete.intervals_athlete_id,
                    athlete.intervals_api_key,
                    athlete.garmin_api_key,
                    athlete.weather_lat,
                    athlete.weather_lon,
                    athlete.weather_location,
                    json.dumps(athlete.preferences.to_dict()),
                    json.dumps(athlete.twin_profile),
                    json.dumps(athlete.last_optimization),
                ),
            )

    def get_athlete(self, athlete_id: str) -> Athlete | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM athletes WHERE athlete_id = ?", (athlete_id,)
            ).fetchone()
        return self._row_to_athlete(row) if row else None

    def get_athlete_by_chat_id(self, chat_id: str) -> Athlete | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM athletes WHERE telegram_chat_id = ?", (str(chat_id),)
            ).fetchone()
        return self._row_to_athlete(row) if row else None

    def list_athletes(self, active_only: bool = False) -> list[Athlete]:
        query = "SELECT * FROM athletes"
        if active_only:
            query += " WHERE active = 1"
        query += " ORDER BY athlete_id"
        with self.connect() as conn:
            rows = conn.execute(query).fetchall()
        return [self._row_to_athlete(r) for r in rows]

    # --- OAuth tokens ---

    def save_oauth_token(
        self,
        athlete_id: str,
        provider: str,
        access_token: str,
        refresh_token: str,
        expires_at: int,
        external_athlete_id: str = "",
        scope: str = "",
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO oauth_tokens (
                    athlete_id, provider, access_token, refresh_token,
                    expires_at, external_athlete_id, scope, updated_at
                ) VALUES (?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
                ON CONFLICT(athlete_id, provider) DO UPDATE SET
                    access_token=excluded.access_token,
                    refresh_token=excluded.refresh_token,
                    expires_at=excluded.expires_at,
                    external_athlete_id=excluded.external_athlete_id,
                    scope=excluded.scope,
                    updated_at=CURRENT_TIMESTAMP
                """,
                (
                    athlete_id,
                    provider,
                    access_token,
                    refresh_token,
                    int(expires_at),
                    str(external_athlete_id),
                    scope,
                ),
            )

    def get_oauth_token(self, athlete_id: str, provider: str) -> dict | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM oauth_tokens WHERE athlete_id = ? AND provider = ?",
                (athlete_id, provider),
            ).fetchone()
        return dict(row) if row else None

    # --- Activities ---

    def upsert_activity(self, act: Activity) -> bool:
        """Insert or update activity. Returns True if newly inserted.

        Also deduplicates cross-source matches (e.g. Strava CSV archive in UTC vs
        Intervals.icu in local CET/CEST time) by preferring the richer live `intervals` record.
        """
        with self.connect() as conn:
            existing = conn.execute(
                """
                SELECT activity_id FROM activities
                WHERE athlete_id = ? AND source = ? AND external_id = ?
                """,
                (act.athlete_id, act.source, act.external_id),
            ).fetchone()
            if existing is None:
                # Check for cross-source duplicate on same date (within +-3h timezone offset, ~2% dist & +-20s dur)
                day_lo = (act.start_time - timedelta(hours=3)).isoformat()
                day_hi = (act.start_time + timedelta(hours=3)).isoformat()
                cand_rows = conn.execute(
                    """
                    SELECT activity_id, source, distance_m, moving_time_sec
                    FROM activities
                    WHERE athlete_id = ? AND source != ?
                      AND start_time BETWEEN ? AND ?
                    """,
                    (act.athlete_id, act.source, day_lo, day_hi),
                ).fetchall()
                for cr in cand_rows:
                    d_diff = abs(float(cr["distance_m"]) - float(act.distance_m))
                    d_tol = max(35.0, max(float(cr["distance_m"]), float(act.distance_m)) * 0.03)
                    t_diff = abs(int(cr["moving_time_sec"]) - int(act.moving_time_sec))
                    if d_diff <= d_tol and t_diff <= 20:
                        if act.source in ("intervals", "garmin") and cr["source"] == "strava_archive":
                            # Prefer richer Intervals.icu record over older Strava CSV row
                            conn.execute(
                                "DELETE FROM activities WHERE activity_id = ?",
                                (cr["activity_id"],),
                            )
                            break
                        else:
                            # Already present from a richer/existing source -> skip duplicate insert
                            return False
            conn.execute(
                """
                INSERT INTO activities (
                    activity_id, athlete_id, source, external_id, start_time,
                    sport_type, distance_m, moving_time_sec, elapsed_time_sec,
                    avg_hr, max_hr, elevation_gain_m, avg_cadence,
                    perceived_effort, trimp, rtss, training_load, mech_load,
                    efficiency_factor, name, raw_json
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(athlete_id, source, external_id) DO UPDATE SET
                    start_time=excluded.start_time,
                    sport_type=excluded.sport_type,
                    distance_m=excluded.distance_m,
                    moving_time_sec=excluded.moving_time_sec,
                    elapsed_time_sec=excluded.elapsed_time_sec,
                    avg_hr=excluded.avg_hr,
                    max_hr=excluded.max_hr,
                    elevation_gain_m=excluded.elevation_gain_m,
                    avg_cadence=excluded.avg_cadence,
                    perceived_effort=excluded.perceived_effort,
                    trimp=excluded.trimp,
                    rtss=excluded.rtss,
                    training_load=excluded.training_load,
                    mech_load=excluded.mech_load,
                    efficiency_factor=excluded.efficiency_factor,
                    name=excluded.name,
                    raw_json=excluded.raw_json
                """,
                (
                    act.activity_id,
                    act.athlete_id,
                    act.source,
                    act.external_id,
                    act.start_time.isoformat(),
                    act.sport_type,
                    act.distance_m,
                    act.moving_time_sec,
                    act.elapsed_time_sec,
                    act.avg_hr,
                    act.max_hr,
                    act.elevation_gain_m,
                    act.avg_cadence,
                    act.perceived_effort,
                    act.trimp,
                    act.rtss,
                    act.training_load,
                    act.mech_load,
                    act.efficiency_factor,
                    act.name,
                    json.dumps(act.raw_json),
                ),
            )
        return existing is None

    def update_activity_rpe(self, athlete_id: str, activity_id: str, rpe: int) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE activities SET perceived_effort = ? WHERE athlete_id = ? AND activity_id = ?",
                (max(1, min(10, int(rpe))), athlete_id, activity_id),
            )

    def get_earliest_activity_date(self, athlete_id: str) -> date | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT MIN(start_time) AS earliest FROM activities WHERE athlete_id = ?",
                (athlete_id,),
            ).fetchone()
        if not row or not row["earliest"]:
            return None
        try:
            return datetime.fromisoformat(row["earliest"]).date()
        except Exception:
            return None

    def list_activities(
        self,
        athlete_id: str,
        since: date | None = None,
        until: date | None = None,
        running_only: bool = False,
    ) -> list[Activity]:
        clauses = ["athlete_id = ?"]
        params: list[object] = [athlete_id]
        if since:
            clauses.append("start_time >= ?")
            params.append(datetime.combine(since, datetime.min.time()).isoformat())
        if until:
            clauses.append("start_time <= ?")
            params.append(datetime.combine(until, datetime.max.time()).isoformat())
        if running_only:
            clauses.append("LOWER(sport_type) IN ('run', 'trailrun', 'virtualrun', 'treadmill')")
        sql = f"SELECT * FROM activities WHERE {' AND '.join(clauses)} ORDER BY start_time ASC"
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        result: list[Activity] = []
        for r in rows:
            result.append(
                Activity(
                    activity_id=r["activity_id"],
                    athlete_id=r["athlete_id"],
                    source=r["source"],
                    external_id=r["external_id"],
                    start_time=datetime.fromisoformat(r["start_time"]),
                    sport_type=r["sport_type"],
                    distance_m=float(r["distance_m"]),
                    moving_time_sec=int(r["moving_time_sec"]),
                    elapsed_time_sec=int(r["elapsed_time_sec"]),
                    avg_hr=float(r["avg_hr"]) if r["avg_hr"] is not None else None,
                    max_hr=float(r["max_hr"]) if r["max_hr"] is not None else None,
                    elevation_gain_m=float(r["elevation_gain_m"]),
                    avg_cadence=(
                        float(r["avg_cadence"]) if r["avg_cadence"] is not None else None
                    ),
                    perceived_effort=r["perceived_effort"],
                    trimp=float(r["trimp"]),
                    rtss=float(r["rtss"]),
                    training_load=float(r["training_load"]),
                    mech_load=float(r["mech_load"]) if "mech_load" in r.keys() else 0.0,
                    efficiency_factor=(
                        float(r["efficiency_factor"])
                        if r["efficiency_factor"] is not None
                        else None
                    ),
                    name=r["name"],
                    raw_json=json.loads(r["raw_json"] or "{}"),
                )
            )
        return result

    # --- Planned Workouts ---

    def _row_to_workout(self, r: sqlite3.Row) -> PlannedWorkout:
        steps = [WorkoutStep.from_dict(s) for s in json.loads(r["steps_json"])]
        return PlannedWorkout(
            workout_id=r["workout_id"],
            athlete_id=r["athlete_id"],
            scheduled_date=date.fromisoformat(r["scheduled_date"]),
            workout_type=r["workout_type"],
            title=r["title"],
            phase=r["phase"],
            intensity_bucket=r["intensity_bucket"],
            total_duration_sec=int(r["total_duration_sec"]),
            estimated_distance_m=int(r["estimated_distance_m"]),
            estimated_load=float(r["estimated_load"]),
            steps=steps,
            reasoning=r["reasoning"],
            weather_note=r["weather_note"] or "",
            status=r["status"],
            external_sync_id=r["external_sync_id"],
            locked_by_user=bool(r["locked_by_user"]),
            physiological_purpose=r["physiological_purpose"] if "physiological_purpose" in r.keys() else "",
            rpe_target=r["rpe_target"] if "rpe_target" in r.keys() else "",
            estimated_mech_load=float(r["estimated_mech_load"]) if "estimated_mech_load" in r.keys() else 0.0,
        )

    def replace_future_plan(
        self,
        athlete_id: str,
        start_date: date,
        end_date: date,
        workouts: list[PlannedWorkout],
    ) -> None:
        """Replace non-completed, unlocked planned workouts in [start_date, end_date]."""
        with self.connect() as conn:
            conn.execute(
                """
                DELETE FROM planned_workouts
                WHERE athlete_id = ?
                  AND scheduled_date >= ?
                  AND scheduled_date <= ?
                  AND status = 'planned'
                  AND locked_by_user = 0
                """,
                (athlete_id, start_date.isoformat(), end_date.isoformat()),
            )
            for w in workouts:
                conn.execute(
                    """
                    INSERT INTO planned_workouts (
                        workout_id, athlete_id, scheduled_date, workout_type, title,
                        phase, intensity_bucket, total_duration_sec,
                        estimated_distance_m, estimated_load, steps_json, reasoning,
                        weather_note, status, external_sync_id, locked_by_user,
                        physiological_purpose, rpe_target, estimated_mech_load, updated_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
                    ON CONFLICT(athlete_id, scheduled_date) DO UPDATE SET
                        workout_id=excluded.workout_id,
                        workout_type=excluded.workout_type,
                        title=excluded.title,
                        phase=excluded.phase,
                        intensity_bucket=excluded.intensity_bucket,
                        total_duration_sec=excluded.total_duration_sec,
                        estimated_distance_m=excluded.estimated_distance_m,
                        estimated_load=excluded.estimated_load,
                        steps_json=excluded.steps_json,
                        reasoning=excluded.reasoning,
                        weather_note=excluded.weather_note,
                        status=excluded.status,
                        external_sync_id=COALESCE(planned_workouts.external_sync_id, excluded.external_sync_id),
                        physiological_purpose=excluded.physiological_purpose,
                        rpe_target=excluded.rpe_target,
                        estimated_mech_load=excluded.estimated_mech_load,
                        updated_at=CURRENT_TIMESTAMP
                    WHERE planned_workouts.status = 'planned' AND planned_workouts.locked_by_user = 0
                    """,
                    (
                        w.workout_id,
                        w.athlete_id,
                        w.scheduled_date.isoformat(),
                        w.workout_type,
                        w.title,
                        w.phase,
                        w.intensity_bucket,
                        w.total_duration_sec,
                        w.estimated_distance_m,
                        w.estimated_load,
                        json.dumps([s.to_dict() for s in w.steps]),
                        w.reasoning,
                        w.weather_note,
                        w.status,
                        w.external_sync_id,
                        int(w.locked_by_user),
                        w.physiological_purpose,
                        w.rpe_target,
                        w.estimated_mech_load,
                    ),
                )

    def upsert_planned_workout(self, w: PlannedWorkout) -> None:
        """Update or insert a single planned workout (used for Joint Run alignment)."""
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO planned_workouts (
                    workout_id, athlete_id, scheduled_date, workout_type, title, phase,
                    intensity_bucket, total_duration_sec, estimated_distance_m,
                    estimated_load, steps_json, reasoning, weather_note, status,
                    external_sync_id, locked_by_user, physiological_purpose, rpe_target,
                    estimated_mech_load, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
                ON CONFLICT(athlete_id, scheduled_date) DO UPDATE SET
                    workout_type=excluded.workout_type,
                    title=excluded.title,
                    phase=excluded.phase,
                    intensity_bucket=excluded.intensity_bucket,
                    total_duration_sec=excluded.total_duration_sec,
                    estimated_distance_m=excluded.estimated_distance_m,
                    estimated_load=excluded.estimated_load,
                    steps_json=excluded.steps_json,
                    reasoning=excluded.reasoning,
                    weather_note=COALESCE(NULLIF(excluded.weather_note, ''), planned_workouts.weather_note),
                    physiological_purpose=excluded.physiological_purpose,
                    rpe_target=excluded.rpe_target,
                    estimated_mech_load=excluded.estimated_mech_load,
                    updated_at=CURRENT_TIMESTAMP
                WHERE planned_workouts.status = 'planned'
                """,
                (
                    w.workout_id,
                    w.athlete_id,
                    w.scheduled_date.isoformat(),
                    w.workout_type,
                    w.title,
                    w.phase,
                    w.intensity_bucket,
                    w.total_duration_sec,
                    w.estimated_distance_m,
                    w.estimated_load,
                    json.dumps([s.to_dict() for s in w.steps]),
                    w.reasoning,
                    w.weather_note,
                    w.status,
                    w.external_sync_id,
                    int(w.locked_by_user),
                    w.physiological_purpose,
                    w.rpe_target,
                    w.estimated_mech_load,
                ),
            )

    def list_planned_workouts(
        self,
        athlete_id: str,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> list[PlannedWorkout]:
        clauses = ["athlete_id = ?"]
        params: list[object] = [athlete_id]
        if start_date:
            clauses.append("scheduled_date >= ?")
            params.append(start_date.isoformat())
        if end_date:
            clauses.append("scheduled_date <= ?")
            params.append(end_date.isoformat())
        sql = f"SELECT * FROM planned_workouts WHERE {' AND '.join(clauses)} ORDER BY scheduled_date ASC"
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_workout(r) for r in rows]

    def get_workout_for_date(self, athlete_id: str, target_date: date) -> PlannedWorkout | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM planned_workouts WHERE athlete_id = ? AND scheduled_date = ?",
                (athlete_id, target_date.isoformat()),
            ).fetchone()
        return self._row_to_workout(row) if row else None

    def update_workout_status(
        self, athlete_id: str, target_date: date, status: str
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE planned_workouts
                SET status = ?, updated_at = CURRENT_TIMESTAMP
                WHERE athlete_id = ? AND scheduled_date = ?
                """,
                (status, athlete_id, target_date.isoformat()),
            )

    def reconcile_past_workouts(
        self, athlete_id: str, before_date: date, completed_dates: set[date]
    ) -> int:
        """Mark past still-'planned' workouts as 'completed' (if run exists) or 'missed'."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT workout_id, scheduled_date FROM planned_workouts
                WHERE athlete_id = ? AND scheduled_date < ? AND status = 'planned'
                """,
                (athlete_id, before_date.isoformat()),
            ).fetchall()
            changed = 0
            for r in rows:
                d = date.fromisoformat(r["scheduled_date"])
                new_st = "completed" if d in completed_dates else "missed"
                conn.execute(
                    "UPDATE planned_workouts SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE workout_id = ?",
                    (new_st, r["workout_id"]),
                )
                changed += 1
            return changed

    def set_workout_external_sync_id(
        self, workout_id: str, external_sync_id: str
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE planned_workouts SET external_sync_id = ? WHERE workout_id = ?",
                (external_sync_id, workout_id),
            )

    # --- Readiness check-ins ---

    def upsert_readiness(self, checkin: ReadinessCheckin) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO readiness_checkins (
                    athlete_id, checkin_date, energy, soreness, sleep_quality,
                    sick, resting_hr, hrv_ms, note, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
                ON CONFLICT(athlete_id, checkin_date) DO UPDATE SET
                    energy=excluded.energy,
                    soreness=excluded.soreness,
                    sleep_quality=excluded.sleep_quality,
                    sick=excluded.sick,
                    resting_hr=excluded.resting_hr,
                    hrv_ms=excluded.hrv_ms,
                    note=excluded.note,
                    updated_at=CURRENT_TIMESTAMP
                """,
                (
                    checkin.athlete_id,
                    checkin.checkin_date.isoformat(),
                    checkin.energy,
                    checkin.soreness,
                    checkin.sleep_quality,
                    int(checkin.sick),
                    checkin.resting_hr,
                    checkin.hrv_ms,
                    checkin.note,
                ),
            )

    def get_latest_readiness(
        self, athlete_id: str, as_of: date, max_age_days: int = 3
    ) -> ReadinessCheckin | None:
        since = as_of - timedelta(days=max_age_days)
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM readiness_checkins
                WHERE athlete_id = ? AND checkin_date BETWEEN ? AND ?
                ORDER BY checkin_date DESC LIMIT 1
                """,
                (athlete_id, since.isoformat(), as_of.isoformat()),
            ).fetchone()
        if not row:
            return None
        return ReadinessCheckin(
            checkin_date=date.fromisoformat(row["checkin_date"]),
            athlete_id=row["athlete_id"],
            energy=int(row["energy"]),
            soreness=int(row["soreness"]),
            sleep_quality=int(row["sleep_quality"]),
            sick=bool(row["sick"]),
            resting_hr=row["resting_hr"],
            hrv_ms=row["hrv_ms"],
            note=row["note"] or "",
        )

    # --- Day overrides (availability, custom max minutes, moves, calendar blocks) ---

    def upsert_day_override(self, ov: DayOverride) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO day_overrides (
                    athlete_id, override_date, blocked, preferred, max_minutes,
                    requested_workout_type, reason, source, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
                ON CONFLICT(athlete_id, override_date) DO UPDATE SET
                    blocked=excluded.blocked,
                    preferred=excluded.preferred,
                    max_minutes=excluded.max_minutes,
                    requested_workout_type=excluded.requested_workout_type,
                    reason=excluded.reason,
                    source=excluded.source,
                    updated_at=CURRENT_TIMESTAMP
                """,
                (
                    ov.athlete_id,
                    ov.override_date.isoformat(),
                    int(ov.blocked),
                    int(ov.preferred),
                    ov.max_minutes,
                    ov.requested_workout_type,
                    ov.reason,
                    ov.source,
                ),
            )

    def list_day_overrides(
        self, athlete_id: str, start_date: date, end_date: date
    ) -> dict[date, DayOverride]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM day_overrides
                WHERE athlete_id = ? AND override_date BETWEEN ? AND ?
                """,
                (athlete_id, start_date.isoformat(), end_date.isoformat()),
            ).fetchall()
        out: dict[date, DayOverride] = {}
        for r in rows:
            d = date.fromisoformat(r["override_date"])
            out[d] = DayOverride(
                override_date=d,
                athlete_id=r["athlete_id"],
                blocked=bool(r["blocked"]),
                preferred=bool(r["preferred"]),
                max_minutes=r["max_minutes"],
                requested_workout_type=r["requested_workout_type"],
                reason=r["reason"] or "",
                source=r["source"] or "user",
            )
        return out

    def delete_day_override(self, athlete_id: str, override_date: date) -> None:
        with self.connect() as conn:
            conn.execute(
                "DELETE FROM day_overrides WHERE athlete_id = ? AND override_date = ?",
                (athlete_id, override_date.isoformat()),
            )

    def clear_user_overrides(
        self, athlete_id: str, start_date: date, end_date: date
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                DELETE FROM day_overrides
                WHERE athlete_id = ? AND source != 'calendar_ics'
                  AND override_date BETWEEN ? AND ?
                """,
                (athlete_id, start_date.isoformat(), end_date.isoformat()),
            )

    def clear_calendar_overrides(
        self, athlete_id: str, start_date: date, end_date: date
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                DELETE FROM day_overrides
                WHERE athlete_id = ? AND source = 'calendar_ics'
                  AND override_date BETWEEN ? AND ?
                """,
                (athlete_id, start_date.isoformat(), end_date.isoformat()),
            )

    # --- Joint Run Days (Samenloopdagen between two athletes, e.g. Runner A & Runner B) ---

    def set_joint_run_day(self, run_date: date, partner_a: str, partner_b: str) -> None:
        a_id, b_id = sorted([partner_a, partner_b])
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO joint_run_days (run_date, partner_a, partner_b, created_at)
                VALUES (?,?,?,CURRENT_TIMESTAMP)
                ON CONFLICT(run_date) DO UPDATE SET
                    partner_a=excluded.partner_a,
                    partner_b=excluded.partner_b
                """,
                (run_date.isoformat(), a_id, b_id),
            )

    def delete_joint_run_day(self, run_date: date) -> None:
        with self.connect() as conn:
            conn.execute(
                "DELETE FROM joint_run_days WHERE run_date = ?",
                (run_date.isoformat(),),
            )

    def list_joint_run_days(
        self, start_date: date, end_date: date
    ) -> dict[date, tuple[str, str]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT run_date, partner_a, partner_b FROM joint_run_days
                WHERE run_date BETWEEN ? AND ?
                ORDER BY run_date ASC
                """,
                (start_date.isoformat(), end_date.isoformat()),
            ).fetchall()
        return {
            date.fromisoformat(r["run_date"]): (r["partner_a"], r["partner_b"])
            for r in rows
        }

    def get_joint_partner_for_date(self, athlete_id: str, run_date: date) -> str | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT partner_a, partner_b FROM joint_run_days WHERE run_date = ?",
                (run_date.isoformat(),),
            ).fetchone()
        if not row:
            return None
        if row["partner_a"] == athlete_id:
            return row["partner_b"]
        if row["partner_b"] == athlete_id:
            return row["partner_a"]
        return None

    # --- Sync logs ---

    def log_sync(
        self, component: str, status: str, message: str, athlete_id: str | None = None
    ) -> None:
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO sync_logs (athlete_id, component, status, message)
                VALUES (?,?,?,?)
                """,
                (athlete_id, component, status, message[:1000]),
            )
            # Periodically prune old sync_logs (every 50th insert) so SQLite stays compact
            if cur.lastrowid and (int(cur.lastrowid) % 50 == 0):
                conn.execute(
                    """
                    DELETE FROM sync_logs
                    WHERE id NOT IN (SELECT id FROM sync_logs ORDER BY id DESC LIMIT 2000)
                       OR created_at < datetime('now', '-30 days')
                    """
                )

    # --- Garmin Connect workout push bookkeeping (date -> uploaded workout) ---
    def get_garmin_pushes(self, athlete_id: str) -> dict[str, dict]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT scheduled_date, workout_id, digest, schedule_id FROM garmin_pushes WHERE athlete_id = ?",
                (athlete_id,),
            ).fetchall()
        return {
            r["scheduled_date"]: {"workout_id": r["workout_id"], "digest": r["digest"], "schedule_id": r["schedule_id"]}
            for r in rows
        }

    def set_garmin_push(
        self, athlete_id: str, scheduled_date: str, workout_id: str, digest: str, schedule_id: str = ""
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO garmin_pushes (athlete_id, scheduled_date, workout_id, digest, schedule_id)
                VALUES (?,?,?,?,?)
                ON CONFLICT(athlete_id, scheduled_date) DO UPDATE SET
                    workout_id=excluded.workout_id, digest=excluded.digest,
                    schedule_id=excluded.schedule_id, pushed_at=CURRENT_TIMESTAMP
                """,
                (athlete_id, scheduled_date, workout_id, digest, schedule_id),
            )

    def delete_garmin_push(self, athlete_id: str, scheduled_date: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "DELETE FROM garmin_pushes WHERE athlete_id = ? AND scheduled_date = ?",
                (athlete_id, scheduled_date),
            )

    def last_sync_log(self, athlete_id: str, component: str) -> dict | None:
        """Most recent sync_logs row for one athlete + component (e.g. 'watch_push'), or None."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM sync_logs WHERE athlete_id = ? AND component = ? ORDER BY id DESC LIMIT 1",
                (athlete_id, component),
            ).fetchone()
        return dict(row) if row else None

    def prune_sync_logs(self, keep_last: int = 2000, max_age_days: int = 30) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                """
                DELETE FROM sync_logs
                WHERE id NOT IN (SELECT id FROM sync_logs ORDER BY id DESC LIMIT ?)
                   OR created_at < datetime('now', ?)
                """,
                (max(100, int(keep_last)), f"-{max(1, int(max_age_days))} days"),
            )
            return int(cur.rowcount or 0)

    def recent_sync_logs(self, limit: int = 20) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM sync_logs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    # --- Users & Sessions (Web Login) ---

    def upsert_user(
        self, username: str, athlete_id: str, password: str, is_admin: bool = False
    ) -> None:
        uname = username.strip().lower()
        pw_hash = hash_password(password)
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO users (username, athlete_id, password_hash, is_admin, updated_at)
                VALUES (?,?,?,?,CURRENT_TIMESTAMP)
                ON CONFLICT(username) DO UPDATE SET
                    athlete_id=excluded.athlete_id,
                    password_hash=excluded.password_hash,
                    is_admin=excluded.is_admin,
                    updated_at=CURRENT_TIMESTAMP
                """,
                (uname, athlete_id, pw_hash, int(is_admin)),
            )

    def get_user(self, username: str) -> dict | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE username = ?", (username.strip().lower(),)
            ).fetchone()
        return dict(row) if row else None

    def authenticate_user(self, username: str, password: str) -> dict | None:
        user = self.get_user(username)
        if not user:
            return None
        if verify_password(password, user["password_hash"]):
            return user
        return None

    def create_session(self, username: str, ttl_days: int = 30) -> str:
        token = secrets.token_urlsafe(32)
        exp = int(time.time()) + ttl_days * 86400
        with self.connect() as conn:
            conn.execute(
                "DELETE FROM sessions WHERE expires_at < ?", (int(time.time()),)
            )
            conn.execute(
                "INSERT INTO sessions (session_token, username, expires_at) VALUES (?,?,?)",
                (token, username.strip().lower(), exp),
            )
        return token

    def get_session_user(self, session_token: str) -> dict | None:
        if not session_token:
            return None
        now = int(time.time())
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT u.username, u.athlete_id, u.is_admin
                FROM sessions s
                JOIN users u ON u.username = s.username
                WHERE s.session_token = ? AND s.expires_at > ?
                """,
                (session_token, now),
            ).fetchone()
        if not row:
            return None
        return {
            "username": row["username"],
            "athlete_id": row["athlete_id"],
            "is_admin": bool(row["is_admin"]),
        }

    def delete_session(self, session_token: str) -> None:
        if not session_token:
            return
        with self.connect() as conn:
            conn.execute(
                "DELETE FROM sessions WHERE session_token = ?", (session_token,)
            )

    def delete_user_sessions(self, username: str, except_token: str = "") -> None:
        """Invalidate all sessions for a user (e.g. after password change)."""
        uname = username.strip().lower()
        with self.connect() as conn:
            if except_token:
                conn.execute(
                    "DELETE FROM sessions WHERE username = ? AND session_token != ?",
                    (uname, except_token),
                )
            else:
                conn.execute("DELETE FROM sessions WHERE username = ?", (uname,))

    # --- Daily Biometrics / Wellness (HRV, RHR, Sleep, Respiration, SpO2, Steps) ---

    def upsert_wellness_day(self, w: WellnessDay) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO wellness_daily (
                    athlete_id, wellness_date, resting_hr, hrv_ms, hrv_type,
                    sleep_secs, respiration_rpm, spo2_pct, steps, weight_kg, vo2max, source, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
                ON CONFLICT(athlete_id, wellness_date) DO UPDATE SET
                    resting_hr = COALESCE(excluded.resting_hr, wellness_daily.resting_hr),
                    hrv_ms = COALESCE(excluded.hrv_ms, wellness_daily.hrv_ms),
                    hrv_type = CASE WHEN excluded.hrv_type != '' THEN excluded.hrv_type ELSE wellness_daily.hrv_type END,
                    sleep_secs = COALESCE(excluded.sleep_secs, wellness_daily.sleep_secs),
                    respiration_rpm = COALESCE(excluded.respiration_rpm, wellness_daily.respiration_rpm),
                    spo2_pct = COALESCE(excluded.spo2_pct, wellness_daily.spo2_pct),
                    steps = COALESCE(excluded.steps, wellness_daily.steps),
                    weight_kg = COALESCE(excluded.weight_kg, wellness_daily.weight_kg),
                    vo2max = COALESCE(excluded.vo2max, wellness_daily.vo2max),
                    source = excluded.source,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    w.athlete_id,
                    w.wellness_date.isoformat(),
                    w.resting_hr,
                    w.hrv_ms,
                    w.hrv_type,
                    w.sleep_secs,
                    w.respiration_rpm,
                    w.spo2_pct,
                    w.steps,
                    w.weight_kg,
                    w.vo2max,
                    w.source,
                ),
            )

    def list_wellness(
        self,
        athlete_id: str,
        since: date | None = None,
        until: date | None = None,
    ) -> list[WellnessDay]:
        q = "SELECT * FROM wellness_daily WHERE athlete_id = ?"
        params: list = [athlete_id]
        if since:
            q += " AND wellness_date >= ?"
            params.append(since.isoformat())
        if until:
            q += " AND wellness_date <= ?"
            params.append(until.isoformat())
        q += " ORDER BY wellness_date ASC"
        with self.connect() as conn:
            rows = conn.execute(q, params).fetchall()
        out: list[WellnessDay] = []
        for r in rows:
            out.append(
                WellnessDay(
                    wellness_date=date.fromisoformat(r["wellness_date"]),
                    athlete_id=r["athlete_id"],
                    resting_hr=float(r["resting_hr"]) if r["resting_hr"] is not None else None,
                    hrv_ms=float(r["hrv_ms"]) if r["hrv_ms"] is not None else None,
                    hrv_type=str(r["hrv_type"] or ""),
                    sleep_secs=int(r["sleep_secs"]) if r["sleep_secs"] is not None else None,
                    respiration_rpm=float(r["respiration_rpm"]) if r["respiration_rpm"] is not None else None,
                    spo2_pct=float(r["spo2_pct"]) if r["spo2_pct"] is not None else None,
                    steps=int(r["steps"]) if r["steps"] is not None else None,
                    weight_kg=float(r["weight_kg"]) if r["weight_kg"] is not None else None,
                    vo2max=float(r["vo2max"]) if r["vo2max"] is not None else None,
                    source=str(r["source"] or "intervals"),
                )
            )
        return out

    def count_wellness(self, athlete_id: str) -> int:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM wellness_daily WHERE athlete_id = ?", (athlete_id,)
            ).fetchone()
        return int(row["c"]) if row else 0

    # --- Web Push Subscriptions, In-App Notifications & Coach Chat ---

    def upsert_push_subscription(
        self, athlete_id: str, endpoint: str, p256dh: str = "", auth: str = "", user_agent: str = ""
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO push_subscriptions (athlete_id, endpoint, p256dh, auth, user_agent)
                VALUES (?,?,?,?,?)
                ON CONFLICT(endpoint) DO UPDATE SET
                    athlete_id = excluded.athlete_id,
                    p256dh = excluded.p256dh,
                    auth = excluded.auth,
                    user_agent = excluded.user_agent
                """,
                (athlete_id, endpoint, p256dh, auth, user_agent[:200]),
            )

    def delete_push_subscription(self, endpoint: str) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,))

    def list_push_subscriptions(self, athlete_id: str) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, athlete_id, endpoint, p256dh, auth, user_agent, created_at "
                "FROM push_subscriptions WHERE athlete_id = ? ORDER BY id DESC",
                (athlete_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def add_coach_message(self, athlete_id: str, role: str, content: str) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO coach_messages (athlete_id, role, content) VALUES (?,?,?)",
                (athlete_id, role, content),
            )
            return int(cur.lastrowid or 0)

    def list_coach_messages(self, athlete_id: str, limit: int = 40) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, role, content, created_at FROM coach_messages "
                "WHERE athlete_id = ? ORDER BY id DESC LIMIT ?",
                (athlete_id, limit),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def clear_coach_messages(self, athlete_id: str) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM coach_messages WHERE athlete_id = ?", (athlete_id,))

    def add_notification(
        self,
        athlete_id: str,
        title: str,
        body: str,
        kind: str = "info",
        url: str = "/?tab=notifications",
    ) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO app_notifications (athlete_id, kind, title, body, url) VALUES (?,?,?,?,?)",
                (athlete_id, kind, title, body, url),
            )
            return int(cur.lastrowid or 0)

    def list_notifications(self, athlete_id: str, limit: int = 25) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, kind, title, body, url, is_read, created_at FROM app_notifications "
                "WHERE athlete_id = ? ORDER BY id DESC LIMIT ?",
                (athlete_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def mark_notifications_read(self, athlete_id: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE app_notifications SET is_read = 1 WHERE athlete_id = ? AND is_read = 0",
                (athlete_id,),
            )

    def count_unread_notifications(self, athlete_id: str) -> int:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM app_notifications WHERE athlete_id = ? AND is_read = 0",
                (athlete_id,),
            ).fetchone()
        return int(row["c"]) if row else 0


