"""Athlete profiles, OAuth tokens and initial demo seeding repository."""

from __future__ import annotations

import json
import os
import secrets
import sqlite3

from models import Athlete, Goal, Preferences


class AthletesMixin:
    def seed_default_athletes(
        self,
        default_lat: float | None = None,
        default_lon: float | None = None,
        default_location: str = "",
    ) -> None:
        """Seed two demo athletes (runner_b & runner_a) ONLY when the database has no athletes yet.

        Existing live databases are left untouched. New athletes inherit the configured
        default weather location (RUNCOACH_WEATHER_LAT/LON/LOCATION).
        """
        if self.list_athletes(active_only=False):
            self.seed_default_users()
            return

        def _with_default_location(a: Athlete) -> Athlete:
            if default_lat is not None and default_lon is not None:
                a.weather_lat, a.weather_lon = float(default_lat), float(default_lon)
            a.weather_location = default_location or a.weather_location
            return a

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
        """Seed web login accounts for seeded demo athletes ONLY when the users table is empty."""
        with self.connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()
            if row and int(row["c"]) > 0:
                return {}

        created: dict[str, str] = {}
        defaults = [
            ("runner_b", "runner_b", False, os.environ.get("RUNCOACH_RUNNER_B_PASSWORD", "").strip()),
            ("runner_a", "runner_a", True, os.environ.get("RUNCOACH_RUNNER_A_PASSWORD", "").strip()),
        ]
        for username, athlete_id, is_admin, env_pw in defaults:
            if self.get_athlete(athlete_id) and not self.get_user(username):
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

    def _row_to_athlete(self, row: sqlite3.Row) -> Athlete:
        prefs_data = json.loads(row["preferences_json"] or "{}")
        keys = row.keys()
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
            garmin_api_key=(row["garmin_api_key"] or "") if "garmin_api_key" in keys else "",
            weather_lat=float(row["weather_lat"]),
            weather_lon=float(row["weather_lon"]),
            weather_location=(row["weather_location"] or "") if "weather_location" in keys else "",
            preferences=Preferences.from_dict(prefs_data),
            twin_profile=json.loads(row["twin_profile_json"] or "{}") if "twin_profile_json" in keys else {},
            last_optimization=json.loads(row["last_optimization_json"] or "{}") if "last_optimization_json" in keys else {},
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
