"""SQLite persistence layer for RunCoach (JSON documents per row, indexed by athlete/date)."""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from models import (
    Activity,
    Athlete,
    DayOverride,
    PlannedWorkout,
    Preferences,
    ReadinessCheckin,
    RUN_SPORTS,
    WellnessDay,
    WorkoutStep,
)

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS users (
    username TEXT PRIMARY KEY,
    password_hash TEXT NOT NULL,
    athlete_id TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS athletes (
    athlete_id TEXT PRIMARY KEY,
    active INTEGER NOT NULL DEFAULT 1,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS activities (
    activity_id TEXT PRIMARY KEY,
    athlete_id TEXT NOT NULL,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    start_time TEXT NOT NULL,
    run_date TEXT NOT NULL,
    sport_type TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_act_ath_date ON activities(athlete_id, run_date);
CREATE UNIQUE INDEX IF NOT EXISTS ux_act_src ON activities(athlete_id, source, external_id);
CREATE TABLE IF NOT EXISTS planned_workouts (
    workout_id TEXT PRIMARY KEY,
    athlete_id TEXT NOT NULL,
    scheduled_date TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_pw_ath_date ON planned_workouts(athlete_id, scheduled_date);
CREATE TABLE IF NOT EXISTS day_overrides (
    athlete_id TEXT NOT NULL,
    override_date TEXT NOT NULL,
    data TEXT NOT NULL,
    PRIMARY KEY (athlete_id, override_date)
);
CREATE TABLE IF NOT EXISTS wellness (
    athlete_id TEXT NOT NULL,
    wellness_date TEXT NOT NULL,
    data TEXT NOT NULL,
    PRIMARY KEY (athlete_id, wellness_date)
);
CREATE TABLE IF NOT EXISTS readiness (
    athlete_id TEXT NOT NULL,
    checkin_date TEXT NOT NULL,
    data TEXT NOT NULL,
    PRIMARY KEY (athlete_id, checkin_date)
);
CREATE TABLE IF NOT EXISTS joint_run_days (
    run_date TEXT PRIMARY KEY,
    athlete_a TEXT NOT NULL,
    athlete_b TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    athlete_id TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'info',
    title TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    is_read INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS coach_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    athlete_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS push_subscriptions (
    endpoint TEXT PRIMARY KEY,
    athlete_id TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_tokens (
    athlete_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    data TEXT NOT NULL,
    PRIMARY KEY (athlete_id, provider)
);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _json_default(o: Any) -> Any:
    if isinstance(o, (date, datetime)):
        return o.isoformat()
    if dataclasses.is_dataclass(o):
        return dataclasses.asdict(o)
    raise TypeError(f"Not JSON serializable: {type(o)}")


def _dumps(d: Any) -> str:
    return json.dumps(d, default=_json_default, ensure_ascii=False)


def _known(cls: type, data: dict[str, Any]) -> dict[str, Any]:
    names = {f.name for f in dataclasses.fields(cls)}
    return {k: v for k, v in data.items() if k in names}


def _d(v: Any) -> date | None:
    if v is None or v == "":
        return None
    if isinstance(v, date):
        return v
    return date.fromisoformat(str(v)[:10])


# ---------- (de)serialization ----------


def athlete_to_dict(a: Athlete) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for f in dataclasses.fields(Athlete):
        v = getattr(a, f.name)
        out[f.name] = v.to_dict() if f.name == "preferences" else v
    return out


def athlete_from_dict(d: dict[str, Any]) -> Athlete:
    data = _known(Athlete, d)
    data["preferences"] = Preferences.from_dict(d.get("preferences"))
    return Athlete(**data)


def activity_to_dict(a: Activity) -> dict[str, Any]:
    return {f.name: getattr(a, f.name) for f in dataclasses.fields(Activity)}


def activity_from_dict(d: dict[str, Any]) -> Activity:
    data = _known(Activity, d)
    st = data["start_time"]
    data["start_time"] = st if isinstance(st, datetime) else datetime.fromisoformat(st)
    return Activity(**data)


def workout_from_dict(d: dict[str, Any]) -> PlannedWorkout:
    data = _known(PlannedWorkout, d)
    data["scheduled_date"] = _d(d["scheduled_date"])
    data["steps"] = [WorkoutStep.from_dict(s) for s in d.get("steps") or []]
    return PlannedWorkout(**data)


def _dc_from(cls: type, d: dict[str, Any], date_fields: tuple[str, ...]) -> Any:
    data = _known(cls, d)
    for k in date_fields:
        data[k] = _d(data.get(k))
    return cls(**data)


# ---------- password hashing (stdlib scrypt) ----------


def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${dk.hex()}"


def verify_password(pw: str, stored: str) -> bool:
    try:
        _, salt_hex, dk_hex = stored.split("$")
        dk = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt_hex), n=2**14, r=8, p=1, dklen=32)
        return hmac.compare_digest(dk.hex(), dk_hex)
    except Exception:
        return False


class Database:
    """Thread-safe-ish SQLite wrapper (one connection per thread, WAL mode)."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        with self._conn() as c:
            c.executescript(SCHEMA)
            c.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),)
            )

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            self._local.conn = conn
        return conn

    def _q(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        return self._conn().execute(sql, params).fetchall()

    def _x(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        return self._conn().execute(sql, params)

    # ---------- kv ----------
    def get_kv(self, key: str, default: str = "") -> str:
        rows = self._q("SELECT value FROM kv WHERE key=?", (key,))
        return rows[0]["value"] if rows else default

    def set_kv(self, key: str, value: str) -> None:
        self._x("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    # ---------- users ----------
    def create_user(self, username: str, password: str, athlete_id: str, is_admin: bool = False) -> None:
        self._x(
            "INSERT INTO users(username,password_hash,athlete_id,is_admin) VALUES(?,?,?,?)",
            (username.strip().lower(), hash_password(password), athlete_id, int(is_admin)),
        )

    def count_users(self) -> int:
        return int(self._q("SELECT COUNT(*) n FROM users")[0]["n"])

    def get_user(self, username: str) -> dict[str, Any] | None:
        rows = self._q("SELECT * FROM users WHERE username=?", (username.strip().lower(),))
        return dict(rows[0]) if rows else None

    def get_user_by_athlete(self, athlete_id: str) -> dict[str, Any] | None:
        rows = self._q("SELECT * FROM users WHERE athlete_id=?", (athlete_id,))
        return dict(rows[0]) if rows else None

    def authenticate(self, username: str, password: str) -> dict[str, Any] | None:
        u = self.get_user(username)
        if u and verify_password(password, u["password_hash"]):
            return u
        return None

    def set_password(self, username: str, password: str) -> None:
        self._x("UPDATE users SET password_hash=? WHERE username=?", (hash_password(password), username.strip().lower()))

    # ---------- athletes ----------
    def upsert_athlete(self, a: Athlete) -> None:
        self._x(
            "INSERT INTO athletes(athlete_id,active,data) VALUES(?,?,?) "
            "ON CONFLICT(athlete_id) DO UPDATE SET active=excluded.active, data=excluded.data",
            (a.athlete_id, int(a.active), _dumps(athlete_to_dict(a))),
        )

    def get_athlete(self, athlete_id: str) -> Athlete | None:
        rows = self._q("SELECT data FROM athletes WHERE athlete_id=?", (athlete_id,))
        return athlete_from_dict(json.loads(rows[0]["data"])) if rows else None

    def list_athletes(self, active_only: bool = False) -> list[Athlete]:
        sql = "SELECT data FROM athletes" + (" WHERE active=1" if active_only else "") + " ORDER BY athlete_id"
        return [athlete_from_dict(json.loads(r["data"])) for r in self._q(sql)]

    # ---------- activities ----------
    def upsert_activity(self, a: Activity) -> None:
        self._x(
            "INSERT INTO activities(activity_id,athlete_id,source,external_id,start_time,run_date,sport_type,data) "
            "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(activity_id) DO UPDATE SET "
            "start_time=excluded.start_time, run_date=excluded.run_date, sport_type=excluded.sport_type, data=excluded.data",
            (
                a.activity_id, a.athlete_id, a.source, str(a.external_id), a.start_time.isoformat(),
                a.run_date.isoformat(), a.sport_type, _dumps(activity_to_dict(a)),
            ),
        )

    def get_activity(self, activity_id: str) -> Activity | None:
        rows = self._q("SELECT data FROM activities WHERE activity_id=?", (activity_id,))
        return activity_from_dict(json.loads(rows[0]["data"])) if rows else None

    def has_activity(self, athlete_id: str, source: str, external_id: str) -> bool:
        return bool(self._q(
            "SELECT 1 FROM activities WHERE athlete_id=? AND source=? AND external_id=?",
            (athlete_id, source, str(external_id)),
        ))

    def list_activities(
        self,
        athlete_id: str,
        since: date | None = None,
        until: date | None = None,
        running_only: bool = False,
    ) -> list[Activity]:
        sql = "SELECT data, sport_type FROM activities WHERE athlete_id=?"
        params: list[Any] = [athlete_id]
        if since:
            sql += " AND run_date>=?"
            params.append(since.isoformat())
        if until:
            sql += " AND run_date<=?"
            params.append(until.isoformat())
        sql += " ORDER BY start_time ASC"
        out = []
        for r in self._q(sql, tuple(params)):
            if running_only and r["sport_type"].lower() not in RUN_SPORTS:
                continue
            out.append(activity_from_dict(json.loads(r["data"])))
        return out

    def get_earliest_activity_date(self, athlete_id: str) -> date | None:
        rows = self._q("SELECT MIN(run_date) d FROM activities WHERE athlete_id=?", (athlete_id,))
        return _d(rows[0]["d"]) if rows and rows[0]["d"] else None

    # ---------- planned workouts ----------
    def upsert_planned_workout(self, w: PlannedWorkout) -> None:
        self._x(
            "INSERT INTO planned_workouts(workout_id,athlete_id,scheduled_date,data) VALUES(?,?,?,?) "
            "ON CONFLICT(workout_id) DO UPDATE SET scheduled_date=excluded.scheduled_date, data=excluded.data",
            (w.workout_id, w.athlete_id, w.scheduled_date.isoformat(), _dumps(w.to_dict())),
        )

    def list_planned_workouts(
        self, athlete_id: str, start_date: date | None = None, end_date: date | None = None
    ) -> list[PlannedWorkout]:
        sql = "SELECT data FROM planned_workouts WHERE athlete_id=?"
        params: list[Any] = [athlete_id]
        if start_date:
            sql += " AND scheduled_date>=?"
            params.append(start_date.isoformat())
        if end_date:
            sql += " AND scheduled_date<=?"
            params.append(end_date.isoformat())
        sql += " ORDER BY scheduled_date ASC"
        return [workout_from_dict(json.loads(r["data"])) for r in self._q(sql, tuple(params))]

    def get_planned_workout_on(self, athlete_id: str, d: date) -> PlannedWorkout | None:
        ws = self.list_planned_workouts(athlete_id, d, d)
        return ws[0] if ws else None

    def delete_future_planned(self, athlete_id: str, from_date: date, keep_locked: bool = True) -> None:
        for w in self.list_planned_workouts(athlete_id, start_date=from_date):
            if keep_locked and w.locked_by_user:
                continue
            self._x("DELETE FROM planned_workouts WHERE workout_id=?", (w.workout_id,))

    # ---------- overrides ----------
    def upsert_day_override(self, ov: DayOverride) -> None:
        self._x(
            "INSERT INTO day_overrides(athlete_id,override_date,data) VALUES(?,?,?) "
            "ON CONFLICT(athlete_id,override_date) DO UPDATE SET data=excluded.data",
            (ov.athlete_id, ov.override_date.isoformat(), _dumps(dataclasses.asdict(ov))),
        )

    def delete_day_override(self, athlete_id: str, d: date) -> None:
        self._x("DELETE FROM day_overrides WHERE athlete_id=? AND override_date=?", (athlete_id, d.isoformat()))

    def clear_day_overrides(self, athlete_id: str, from_date: date | None = None) -> None:
        if from_date:
            self._x("DELETE FROM day_overrides WHERE athlete_id=? AND override_date>=?", (athlete_id, from_date.isoformat()))
        else:
            self._x("DELETE FROM day_overrides WHERE athlete_id=?", (athlete_id,))

    def list_day_overrides(
        self, athlete_id: str, start: date | None = None, end: date | None = None
    ) -> dict[date, DayOverride]:
        sql = "SELECT data FROM day_overrides WHERE athlete_id=?"
        params: list[Any] = [athlete_id]
        if start:
            sql += " AND override_date>=?"
            params.append(start.isoformat())
        if end:
            sql += " AND override_date<=?"
            params.append(end.isoformat())
        out: dict[date, DayOverride] = {}
        for r in self._q(sql, tuple(params)):
            ov = _dc_from(DayOverride, json.loads(r["data"]), ("override_date",))
            out[ov.override_date] = ov
        return out

    # ---------- wellness / readiness ----------
    def upsert_wellness(self, w: WellnessDay) -> None:
        self._x(
            "INSERT INTO wellness(athlete_id,wellness_date,data) VALUES(?,?,?) "
            "ON CONFLICT(athlete_id,wellness_date) DO UPDATE SET data=excluded.data",
            (w.athlete_id, w.wellness_date.isoformat(), _dumps(dataclasses.asdict(w))),
        )

    def list_wellness(self, athlete_id: str, since: date | None = None, until: date | None = None) -> list[WellnessDay]:
        sql = "SELECT data FROM wellness WHERE athlete_id=?"
        params: list[Any] = [athlete_id]
        if since:
            sql += " AND wellness_date>=?"
            params.append(since.isoformat())
        if until:
            sql += " AND wellness_date<=?"
            params.append(until.isoformat())
        sql += " ORDER BY wellness_date"
        return [_dc_from(WellnessDay, json.loads(r["data"]), ("wellness_date",)) for r in self._q(sql, tuple(params))]

    def upsert_readiness(self, r: ReadinessCheckin) -> None:
        self._x(
            "INSERT INTO readiness(athlete_id,checkin_date,data) VALUES(?,?,?) "
            "ON CONFLICT(athlete_id,checkin_date) DO UPDATE SET data=excluded.data",
            (r.athlete_id, r.checkin_date.isoformat(), _dumps(dataclasses.asdict(r))),
        )

    def get_latest_readiness(self, athlete_id: str, as_of: date, max_age_days: int = 1) -> ReadinessCheckin | None:
        rows = self._q(
            "SELECT data FROM readiness WHERE athlete_id=? AND checkin_date<=? ORDER BY checkin_date DESC LIMIT 1",
            (athlete_id, as_of.isoformat()),
        )
        if not rows:
            return None
        r = _dc_from(ReadinessCheckin, json.loads(rows[0]["data"]), ("checkin_date",))
        return r if (as_of - r.checkin_date).days <= max_age_days else None

    # ---------- joint runs ----------
    def set_joint_run_day(self, d: date, athlete_a: str, athlete_b: str) -> None:
        self._x(
            "INSERT INTO joint_run_days(run_date,athlete_a,athlete_b) VALUES(?,?,?) "
            "ON CONFLICT(run_date) DO UPDATE SET athlete_a=excluded.athlete_a, athlete_b=excluded.athlete_b",
            (d.isoformat(), athlete_a, athlete_b),
        )

    def delete_joint_run_day(self, d: date) -> None:
        self._x("DELETE FROM joint_run_days WHERE run_date=?", (d.isoformat(),))

    def list_joint_run_days(self, start: date, end: date) -> dict[date, tuple[str, str]]:
        rows = self._q(
            "SELECT * FROM joint_run_days WHERE run_date>=? AND run_date<=?", (start.isoformat(), end.isoformat())
        )
        return {_d(r["run_date"]): (r["athlete_a"], r["athlete_b"]) for r in rows}

    # ---------- notifications ----------
    def add_notification(self, athlete_id: str, title: str, body: str, kind: str = "info") -> None:
        self._x(
            "INSERT INTO notifications(athlete_id,kind,title,body,created_at) VALUES(?,?,?,?,?)",
            (athlete_id, kind, title, body, _now_iso()),
        )

    def list_notifications(self, athlete_id: str, limit: int = 25) -> list[dict[str, Any]]:
        rows = self._q(
            "SELECT * FROM notifications WHERE athlete_id=? ORDER BY id DESC LIMIT ?", (athlete_id, limit)
        )
        return [dict(r) for r in rows]

    def count_unread_notifications(self, athlete_id: str) -> int:
        return int(self._q("SELECT COUNT(*) n FROM notifications WHERE athlete_id=? AND is_read=0", (athlete_id,))[0]["n"])

    def mark_notifications_read(self, athlete_id: str) -> None:
        self._x("UPDATE notifications SET is_read=1 WHERE athlete_id=?", (athlete_id,))

    # ---------- coach chat ----------
    def add_coach_message(self, athlete_id: str, role: str, content: str) -> None:
        self._x(
            "INSERT INTO coach_messages(athlete_id,role,content,created_at) VALUES(?,?,?,?)",
            (athlete_id, role, content, _now_iso()),
        )

    def list_coach_messages(self, athlete_id: str, limit: int = 40) -> list[dict[str, Any]]:
        rows = self._q(
            "SELECT * FROM (SELECT * FROM coach_messages WHERE athlete_id=? ORDER BY id DESC LIMIT ?) ORDER BY id ASC",
            (athlete_id, limit),
        )
        return [dict(r) for r in rows]

    def clear_coach_messages(self, athlete_id: str) -> None:
        self._x("DELETE FROM coach_messages WHERE athlete_id=?", (athlete_id,))

    # ---------- web push ----------
    def add_push_subscription(self, athlete_id: str, sub: dict[str, Any]) -> None:
        self._x(
            "INSERT INTO push_subscriptions(endpoint,athlete_id,data,created_at) VALUES(?,?,?,?) "
            "ON CONFLICT(endpoint) DO UPDATE SET athlete_id=excluded.athlete_id, data=excluded.data",
            (sub["endpoint"], athlete_id, _dumps(sub), _now_iso()),
        )

    def delete_push_subscription(self, endpoint: str) -> None:
        self._x("DELETE FROM push_subscriptions WHERE endpoint=?", (endpoint,))

    def list_push_subscriptions(self, athlete_id: str) -> list[dict[str, Any]]:
        rows = self._q("SELECT data FROM push_subscriptions WHERE athlete_id=?", (athlete_id,))
        return [json.loads(r["data"]) for r in rows]

    # ---------- oauth tokens ----------
    def get_token(self, athlete_id: str, provider: str) -> dict[str, Any] | None:
        rows = self._q("SELECT data FROM oauth_tokens WHERE athlete_id=? AND provider=?", (athlete_id, provider))
        return json.loads(rows[0]["data"]) if rows else None

    def set_token(self, athlete_id: str, provider: str, data: dict[str, Any]) -> None:
        self._x(
            "INSERT INTO oauth_tokens(athlete_id,provider,data) VALUES(?,?,?) "
            "ON CONFLICT(athlete_id,provider) DO UPDATE SET data=excluded.data",
            (athlete_id, provider, _dumps(data)),
        )


def new_id(prefix: str = "") -> str:
    return prefix + secrets.token_hex(6)


def ensure_dir_perms(p: Path) -> None:
    try:
        os.chmod(p, 0o700)
    except OSError:
        pass
