"""Planned workouts, day overrides and joint run days repository."""

from __future__ import annotations

import json
import sqlite3
from datetime import date

from models import DayOverride, PlannedWorkout, WorkoutStep


class WorkoutsMixin:
    def _row_to_workout(self, r: sqlite3.Row) -> PlannedWorkout:
        steps = [WorkoutStep.from_dict(s) for s in json.loads(r["steps_json"])]
        keys = r.keys()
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
            physiological_purpose=r["physiological_purpose"] if "physiological_purpose" in keys else "",
            rpe_target=r["rpe_target"] if "rpe_target" in keys else "",
            estimated_mech_load=float(r["estimated_mech_load"]) if "estimated_mech_load" in keys else 0.0,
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

    def update_workout_status(self, athlete_id: str, target_date: date, status: str) -> None:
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

    def set_workout_external_sync_id(self, workout_id: str, external_sync_id: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE planned_workouts SET external_sync_id = ? WHERE workout_id = ?",
                (external_sync_id, workout_id),
            )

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

    def clear_user_overrides(self, athlete_id: str, start_date: date, end_date: date) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                DELETE FROM day_overrides
                WHERE athlete_id = ? AND source != 'calendar_ics'
                  AND override_date BETWEEN ? AND ?
                """,
                (athlete_id, start_date.isoformat(), end_date.isoformat()),
            )

    def clear_calendar_overrides(self, athlete_id: str, start_date: date, end_date: date) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                DELETE FROM day_overrides
                WHERE athlete_id = ? AND source = 'calendar_ics'
                  AND override_date BETWEEN ? AND ?
                """,
                (athlete_id, start_date.isoformat(), end_date.isoformat()),
            )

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

    def list_joint_run_days(self, start_date: date, end_date: date) -> dict[date, tuple[str, str]]:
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
