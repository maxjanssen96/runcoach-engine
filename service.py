"""Core RunCoach application service orchestrating engine, DB & integrations."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, timedelta
import fcntl
import os
import threading
from typing import Iterator

from config import Settings, get_settings
from db import Database
from engine.external_sport import get_match_minutes_for_date
from engine.joint_run import align_joint_workout_pair
from engine.metrics import compute_activity_loads, compute_fitness_snapshot
from engine.planner import generate_adaptive_plan
from engine.wellness import analyze_wellness
from integrations.calendar_ics import fetch_and_parse_external_calendar
from integrations.garmin import GarminClient
from integrations.watch_providers import WatchSync, garmin_connect_provider, intervals_provider
from integrations.intervals_icu import IntervalsClient
from integrations.strava import StravaClient
from integrations.weather import fetch_weather_forecast
from models import (
    WEEKDAY_CODES,
    Activity,
    Athlete,
    DayOverride,
    FitnessSnapshot,
    Goal,
    PlannedWorkout,
    ReadinessCheckin,
    WeatherDay,
)


class RunCoachService:
    def __init__(self, db: Database | None = None, settings: Settings | None = None):
        self.settings = settings or get_settings()
        self.db = db or Database(self.settings.db_path)
        self.db.seed_default_athletes(
            default_lat=self.settings.default_lat,
            default_lon=self.settings.default_lon,
            default_location=self.settings.default_location_name,
        )
        self.strava = StravaClient(self.db, self.settings)
        self.intervals = IntervalsClient(self.db)
        self.garmin = GarminClient(self.db, self.settings.db_path.parent)
        # Generic watch layer: all reads/pushes go through here (see integrations/watch_providers.py)
        self.watch = WatchSync(self.db, [garmin_connect_provider(self.garmin), intervals_provider(self.intervals)])
        self._athlete_locks: dict[str, threading.RLock] = {}
        self._agy_locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._thread_local = threading.local()

    def _lock_for(self, athlete_id: str) -> threading.RLock:
        with self._locks_guard:
            lock = self._athlete_locks.get(athlete_id)
            if lock is None:
                lock = threading.RLock()
                self._athlete_locks[athlete_id] = lock
            return lock

    def _agy_lock_for(self, athlete_id: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._agy_locks.get(athlete_id)
            if lock is None:
                lock = threading.Lock()
                self._agy_locks[athlete_id] = lock
            return lock

    @contextmanager
    def _process_lock(self, athlete_id: str) -> Iterator[None]:
        """Re-entrant cross-process file lock preventing races between web, bot & systemd timer."""
        held: dict[str, int] = getattr(self._thread_local, "held_flocks", None)
        if held is None:
            held = {}
            self._thread_local.held_flocks = held
        if held.get(athlete_id, 0) > 0:
            held[athlete_id] += 1
            try:
                yield
            finally:
                held[athlete_id] -= 1
            return

        lock_path = self.db.db_path.parent / f".runcoach_{athlete_id}.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            held[athlete_id] = 1
            try:
                yield
            finally:
                held[athlete_id] = 0
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def recalculate_plan(
        self,
        athlete_id: str,
        as_of: date | None = None,
        horizon_days: int | None = None,
        fetch_weather: bool = True,
        sync_external_calendar: bool = True,
        push_to_watch: bool = True,
        preserve_current_week: bool = False,
    ) -> tuple[list[PlannedWorkout], FitnessSnapshot, list[str]]:
        with self._lock_for(athlete_id):
            with self._process_lock(athlete_id):
                return self._recalculate_plan_locked(
                    athlete_id=athlete_id,
                    as_of=as_of,
                    horizon_days=horizon_days,
                    fetch_weather=fetch_weather,
                    sync_external_calendar=sync_external_calendar,
                    push_to_watch=push_to_watch,
                    preserve_current_week=preserve_current_week,
                )

    def _recalculate_plan_locked(
        self,
        athlete_id: str,
        as_of: date | None = None,
        horizon_days: int | None = None,
        fetch_weather: bool = True,
        sync_external_calendar: bool = True,
        push_to_watch: bool = True,
        preserve_current_week: bool = False,
    ) -> tuple[list[PlannedWorkout], FitnessSnapshot, list[str]]:
        athlete = self.db.get_athlete(athlete_id)
        if not athlete:
            raise ValueError(f"Onbekende atleet: {athlete_id}")

        today = as_of or date.today()
        if horizon_days is None:
            # Always plan through the Sunday of the 2nd full week (complete Mon-Sun weeks)
            days_to_this_sunday = 6 - today.weekday()
            horizon_days = days_to_this_sunday + 1 + 14  # rest of current week + 2 full weeks
        end_date = today + timedelta(days=horizon_days - 1)

        if sync_external_calendar and athlete.external_calendar_ics_url:
            cal_overrides = fetch_and_parse_external_calendar(athlete, today, end_date)
            # Only replace cached calendar overrides when fetch succeeded (None = transient network error)
            if cal_overrides is not None:
                self.db.clear_calendar_overrides(athlete_id, today, end_date)
                for ov in cal_overrides:
                    self.db.upsert_day_override(ov)

        weather: dict[date, WeatherDay] = {}
        if fetch_weather:
            weather = fetch_weather_forecast(
                athlete.weather_lat, athlete.weather_lon, days=horizon_days
            )

        # Pull last 200 days of activities (plus up to 540 days for CS/D' envelope fitting)
        activities = self.db.list_activities(athlete_id, since=today - timedelta(days=540))
        completed_run_dates = {
            a.run_date
            for a in activities
            if a.sport_type.lower() in ("run", "trailrun", "virtualrun", "treadmill")
        }
        # Auto-reconcile any past still-'planned' workouts as 'completed' or 'missed'
        self.db.reconcile_past_workouts(athlete_id, today, completed_run_dates)
        overrides = self.db.list_day_overrides(athlete_id, today, end_date)
        latest_readiness = self.db.get_latest_readiness(athlete_id, today)
        wellness_days = self.db.list_wellness(athlete_id, since=today - timedelta(days=90), until=today)

        # Pass joint-run awareness to optimizer so faster partner prefers Easy on joint days
        all_joint_days = self.db.list_joint_run_days(today, end_date)
        my_joint_dates: set[date] = set()
        joint_is_faster = False
        for jd, (pa, pb) in all_joint_days.items():
            if athlete_id in (pa, pb):
                my_joint_dates.add(jd)
                partner_id = pb if athlete_id == pa else pa
                partner_obj = self.db.get_athlete(partner_id)
                if partner_obj and athlete.vdot > partner_obj.vdot + 0.5:
                    joint_is_faster = True

        workouts, snap, cal_notes = generate_adaptive_plan(
            athlete=athlete,
            activities=activities,
            as_of=today,
            horizon_days=horizon_days,
            overrides=overrides,
            weather_by_date=weather,
            latest_readiness=latest_readiness,
            wellness_days=wellness_days,
            joint_run_dates=my_joint_dates,
            joint_is_faster=joint_is_faster,
        )

        # Persist updated calibration (VDOT, HR max, baseline efficiency)
        self.db.upsert_athlete(athlete)

        # Week-lock policy: during automatic background syncs (preserve_current_week=True),
        # keep the running Mon-Sun week frozen once planned (only manual recalc, day overrides,
        # or Sunday-evening weekly-plan may alter the active week).
        cur_week_sun = today + timedelta(days=(6 - today.weekday()))
        next_monday = cur_week_sun + timedelta(days=1)
        frozen_cur_week = False
        if preserve_current_week:
            existing_cur_week = [
                w
                for w in self.db.list_planned_workouts(athlete_id, start_date=today, end_date=cur_week_sun)
                if w.status == "planned"
            ]
            # Also freeze if any workout already existed in the current Mon-Sun week (planned or completed)
            cur_week_mon = today - timedelta(days=today.weekday())
            any_in_cur_week = self.db.list_planned_workouts(athlete_id, start_date=cur_week_mon, end_date=cur_week_sun)
            if any_in_cur_week:
                future_only = [w for w in workouts if w.scheduled_date >= next_monday]
                if next_monday <= end_date:
                    self.db.replace_future_plan(athlete_id, next_monday, end_date, future_only)
                workouts = sorted(existing_cur_week + future_only, key=lambda w: w.scheduled_date)
                frozen_cur_week = True

        if not frozen_cur_week:
            self.db.replace_future_plan(athlete_id, today, end_date, workouts)

        # Synchronize any Joint Run days ("Samenloopdagen") in [today, end_date] with partner
        joint_start = next_monday if frozen_cur_week else today
        joint_days = self.db.list_joint_run_days(joint_start, end_date) if joint_start <= end_date else {}
        if joint_days:
            w_by_date = {w.scheduled_date: w for w in workouts}
            updated_list = False
            for j_date, (pa, pb) in joint_days.items():
                if athlete_id not in (pa, pb):
                    continue
                partner_id = pb if athlete_id == pa else pa
                own_w = w_by_date.get(j_date)
                partner = self.db.get_athlete(partner_id)
                partner_w = self.db.get_workout_for_date(partner_id, j_date) if partner else None
                # Keep joint alignment even if partner already finished & synced their workout earlier today!
                if own_w and own_w.status == "planned" and partner and partner_w and partner_w.status in ("planned", "completed"):
                    own_ov = overrides.get(j_date)
                    partner_ov = self.db.list_day_overrides(partner_id, j_date, j_date).get(j_date)
                    wd_j = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"][j_date.weekday()]
                    own_cap = (
                        own_ov.max_minutes
                        if (own_ov and own_ov.max_minutes is not None)
                        else athlete.preferences.max_minutes_by_day.get(wd_j)
                    )
                    partner_cap = (
                        partner_ov.max_minutes
                        if (partner_ov and partner_ov.max_minutes is not None)
                        else partner.preferences.max_minutes_by_day.get(wd_j)
                    )
                    aligned_own, aligned_partner = align_joint_workout_pair(
                        athlete,
                        own_w,
                        partner,
                        partner_w,
                        max_minutes_a=own_cap,
                        max_minutes_b=partner_cap,
                    )
                    self.db.upsert_planned_workout(aligned_own)
                    if partner_w.status == "planned":
                        self.db.upsert_planned_workout(aligned_partner)
                    w_by_date[j_date] = aligned_own
                    updated_list = True
                    if partner_w.status == "planned" and push_to_watch and not partner.shadow_mode and self.watch.push_provider(partner):
                        try:
                            p_all = self.db.list_planned_workouts(partner_id, start_date=today, end_date=end_date)
                            self.watch.push(partner, p_all)
                        except Exception as exc:
                            self.db.log_sync("watch_push", "error", f"Joint partner push: {exc}", partner_id)
            if updated_list:
                workouts = [w_by_date[d] for d in sorted(w_by_date.keys())]

        # Push structured workouts to the athlete's watch via its single push connection
        # (Garmin Connect direct, or Intervals.icu -> Garmin / Apple Watch); see integrations/watch_providers.py
        if push_to_watch:
            self.watch.push(athlete, workouts)

        return workouts, snap, cal_notes

    def set_joint_run_day(
        self,
        athlete_id: str,
        partner_id: str,
        target_date: date,
        enabled: bool,
        as_of: date | None = None,
        fetch_weather: bool = False,
        push_to_watch: bool | None = None,
    ) -> tuple[PlannedWorkout | None, PlannedWorkout | None]:
        """Enable or disable a Joint Run ("Samenloopdag") on target_date and synchronize both athletes."""
        today = as_of or date.today()
        a_obj = self.db.get_athlete(athlete_id)
        p_obj = self.db.get_athlete(partner_id)
        if not a_obj or not p_obj:
            raise ValueError("Onbekende atleet of samenloop-partner")

        d_iso = target_date.isoformat()
        if enabled:
            self.db.set_joint_run_day(target_date, athlete_id, partner_id)
            for ath, other in ((a_obj, p_obj), (p_obj, a_obj)):
                # If this date had a recurring football match, clear match override so joint run is scheduled
                if ath.preferences.external_sport.enabled and get_match_minutes_for_date(ath.preferences, target_date) > 0:
                    ath.preferences.external_sport.date_overrides[d_iso] = 0
                    self.db.upsert_athlete(ath)
                existing_ov = self.db.list_day_overrides(ath.athlete_id, target_date, target_date).get(target_date)
                self.db.upsert_day_override(
                    DayOverride(
                        override_date=target_date,
                        athlete_id=ath.athlete_id,
                        blocked=False,
                        preferred=True,
                        max_minutes=existing_ov.max_minutes if existing_ov else None,
                        requested_workout_type=(
                            existing_ov.requested_workout_type
                            if (existing_ov and existing_ov.requested_workout_type)
                            else None
                        ),
                        reason=f"Samenlopen met {other.name}",
                        source="joint",
                    )
                )
        else:
            self.db.delete_joint_run_day(target_date)
            for ath_id in (athlete_id, partner_id):
                existing_ov = self.db.list_day_overrides(ath_id, target_date, target_date).get(target_date)
                if existing_ov and existing_ov.source == "joint":
                    self.db.delete_day_override(ath_id, target_date)

        # Recalculate partner first (so partner's fresh plan exists in DB), then athlete (which aligns both!)
        self.recalculate_plan(
            partner_id,
            as_of=today,
            fetch_weather=fetch_weather,
            sync_external_calendar=False,
            push_to_watch=False,
        )
        self.recalculate_plan(
            athlete_id,
            as_of=today,
            fetch_weather=fetch_weather,
            sync_external_calendar=False,
            push_to_watch=push_to_watch,
        )
        return (
            self.db.get_workout_for_date(athlete_id, target_date),
            self.db.get_workout_for_date(partner_id, target_date),
        )

    def sync_athlete(
        self, athlete_id: str, as_of: date | None = None
    ) -> dict:
        """Full sync cycle: Strava + Wellness + Calendar + Weather + Plan + Watch Push."""
        with self._lock_for(athlete_id):
            with self._process_lock(athlete_id):
                return self._sync_athlete_locked(athlete_id, as_of=as_of)

    def _sync_athlete_locked(
        self, athlete_id: str, as_of: date | None = None
    ) -> dict:
        athlete = self.db.get_athlete(athlete_id)
        if not athlete:
            raise ValueError(f"Onbekende atleet: {athlete_id}")

        new_activities: list[Activity] = []
        if self.strava.configured:
            try:
                existing_acts = self.db.list_activities(athlete_id)
                days = 180 if len(existing_acts) < 5 else 45
                new_activities = self.strava.sync_activities(athlete, days_back=days)
            except Exception as exc:
                self.db.log_sync("strava", "error", str(exc), athlete_id)

        # Activities + wellness from every linked watch connection (Garmin Connect, Intervals.icu, ...)
        watch_acts, wellness_count = self.watch.pull(athlete)
        new_activities.extend(watch_acts)

        # Mark planned workouts on completed running activity dates as completed
        for act in new_activities:
            if act.sport_type.lower() in ("run", "trailrun", "virtualrun", "treadmill"):
                self.db.update_workout_status(athlete_id, act.run_date, "completed")

        workouts, snap, cal_notes = self.recalculate_plan(
            athlete_id,
            as_of=as_of,
            fetch_weather=True,
            sync_external_calendar=True,
            preserve_current_week=True,
        )
        return {
            "athlete_id": athlete_id,
            "new_activities": new_activities,
            "wellness_synced": wellness_count,
            "workouts": workouts,
            "snapshot": snap,
            "calibration_notes": cal_notes,
        }

    # --- Interactive coaching mutations (used by Telegram bot & Web UI) ---

    def move_workout(
        self, athlete_id: str, from_date: date, to_date: date, reason: str = "Verplaatst"
    ) -> list[PlannedWorkout]:
        self.db.upsert_day_override(
            DayOverride(
                override_date=from_date,
                athlete_id=athlete_id,
                blocked=True,
                reason=reason,
                source="user",
            )
        )
        self.db.upsert_day_override(
            DayOverride(
                override_date=to_date,
                athlete_id=athlete_id,
                blocked=False,
                preferred=True,
                reason=reason,
                source="user",
            )
        )
        workouts, _, _ = self.recalculate_plan(
            athlete_id, as_of=min(date.today(), from_date), fetch_weather=False, sync_external_calendar=False
        )
        return workouts

    def block_day(
        self, athlete_id: str, target_date: date, reason: str = "Geblokkeerd door gebruiker"
    ) -> list[PlannedWorkout]:
        self.db.upsert_day_override(
            DayOverride(
                override_date=target_date,
                athlete_id=athlete_id,
                blocked=True,
                reason=reason,
                source="user",
            )
        )
        workouts, _, _ = self.recalculate_plan(
            athlete_id, as_of=min(date.today(), target_date), fetch_weather=False, sync_external_calendar=False
        )
        return workouts

    def set_day_max_minutes(
        self, athlete_id: str, target_date: date, max_minutes: int, reason: str = "Tijdslimiet"
    ) -> list[PlannedWorkout]:
        self.db.upsert_day_override(
            DayOverride(
                override_date=target_date,
                athlete_id=athlete_id,
                blocked=False,
                preferred=True,
                max_minutes=max(15, min(180, max_minutes)),
                reason=reason,
                source="user",
            )
        )
        workouts, _, _ = self.recalculate_plan(
            athlete_id, as_of=min(date.today(), target_date), fetch_weather=False, sync_external_calendar=False
        )
        return workouts

    def make_day_easier(
        self, athlete_id: str, target_date: date, reason: str = "Lichter op verzoek"
    ) -> list[PlannedWorkout]:
        athlete = self.db.get_athlete(athlete_id)
        existing_ov = self.db.list_day_overrides(athlete_id, target_date, target_date).get(target_date)
        wd_cap = athlete.preferences.max_minutes_by_day.get(WEEKDAY_CODES[target_date.weekday()]) if athlete else None
        existing_cap = existing_ov.max_minutes if (existing_ov and existing_ov.max_minutes is not None) else wd_cap
        eff_max = min(30, existing_cap) if existing_cap is not None else 30
        self.db.upsert_day_override(
            DayOverride(
                override_date=target_date,
                athlete_id=athlete_id,
                blocked=False,
                preferred=True,
                max_minutes=eff_max,
                requested_workout_type="RECOVERY_RUN",
                reason=reason,
                source="user",
            )
        )
        workouts, _, _ = self.recalculate_plan(
            athlete_id, as_of=min(date.today(), target_date), fetch_weather=False, sync_external_calendar=False
        )
        return workouts

    def set_preferred_weekdays(
        self,
        athlete_id: str,
        weekdays: list[str],
        permanent: bool = True,
        as_of: date | None = None,
    ) -> list[PlannedWorkout]:
        athlete = self.db.get_athlete(athlete_id)
        if not athlete:
            raise ValueError(f"Onbekende atleet: {athlete_id}")
        valid = [w for w in weekdays if w in WEEKDAY_CODES]
        if not valid:
            raise ValueError("Geen geldige weekdagen opgegeven.")

        today = as_of or date.today()
        if permanent:
            athlete.preferences.preferred_days = valid
            athlete.preferences.runs_per_week = len(valid)
            athlete.preferences.max_runs_per_week = max(
                athlete.preferences.max_runs_per_week, len(valid)
            )
            if athlete.preferences.long_run_day and athlete.preferences.long_run_day not in valid:
                # Only update if user explicitly had a fixed long-run day that is no longer valid
                athlete.preferences.long_run_day = ""
            self.db.upsert_athlete(athlete)
        else:
            # Override only for the next 7 days
            for i in range(7):
                d = today + timedelta(days=i)
                wd = WEEKDAY_CODES[d.weekday()]
                self.db.upsert_day_override(
                    DayOverride(
                        override_date=d,
                        athlete_id=athlete_id,
                        blocked=(wd not in valid),
                        preferred=(wd in valid),
                        reason="Weekvoorkeur aangepast",
                        source="user",
                    )
                )

        workouts, _, _ = self.recalculate_plan(
            athlete_id, as_of=today, fetch_weather=False, sync_external_calendar=False
        )
        return workouts

    def log_readiness(
        self,
        athlete_id: str,
        energy: int = 4,
        soreness: int = 0,
        sleep_quality: int = 4,
        sick: bool = False,
        note: str = "",
        checkin_date: date | None = None,
    ) -> tuple[list[PlannedWorkout], FitnessSnapshot]:
        d = checkin_date or date.today()
        self.db.upsert_readiness(
            ReadinessCheckin(
                checkin_date=d,
                athlete_id=athlete_id,
                energy=max(1, min(5, energy)),
                soreness=max(0, min(3, soreness)),
                sleep_quality=max(1, min(5, sleep_quality)),
                sick=sick,
                note=note,
            )
        )
        workouts, snap, _ = self.recalculate_plan(
            athlete_id, as_of=d, fetch_weather=False, sync_external_calendar=False
        )
        return workouts, snap

    def set_goal(
        self,
        athlete_id: str,
        goal_type: str,
        race_date: date | None = None,
        target_time_sec: int | None = None,
        race_name: str = "",
        as_of: date | None = None,
    ) -> list[PlannedWorkout]:
        athlete = self.db.get_athlete(athlete_id)
        if not athlete:
            raise ValueError(f"Onbekende atleet: {athlete_id}")
        athlete.preferences.goal = Goal(
            goal_type=goal_type,
            race_date=race_date,
            target_time_sec=target_time_sec,
            race_name=race_name,
        )
        self.db.upsert_athlete(athlete)
        workouts, _, _ = self.recalculate_plan(
            athlete_id, as_of=as_of, fetch_weather=False, sync_external_calendar=False
        )
        return workouts

    def get_snapshot(self, athlete_id: str, as_of: date | None = None) -> FitnessSnapshot:
        athlete = self.db.get_athlete(athlete_id)
        if not athlete:
            raise ValueError(f"Onbekende atleet: {athlete_id}")
        today = as_of or date.today()
        # Pull last 200 days of activities (plus up to 540 days for CS/D' envelope fitting)
        activities = self.db.list_activities(athlete_id, since=today - timedelta(days=540))
        readiness = self.db.get_latest_readiness(athlete_id, today)
        wellness_days = self.db.list_wellness(athlete_id, since=today - timedelta(days=90), until=today)
        wellness = analyze_wellness(wellness_days, today)
        return compute_fitness_snapshot(athlete, activities, today, readiness, wellness_summary=wellness)

    def log_activity_rpe(
        self, athlete_id: str, activity_id: str, rpe: int
    ) -> list[PlannedWorkout]:
        """Record athlete's perceived exertion (1-10) on a completed run and adapt Digital Twin."""
        self.db.update_activity_rpe(athlete_id, activity_id, rpe)
        workouts, _, _ = self.recalculate_plan(
            athlete_id, fetch_weather=False, sync_external_calendar=False
        )
        return workouts

    def log_football_match_checkin(
        self,
        athlete_id: str,
        match_date: date,
        minutes: int,
        intensity_scale: float = 1.0,
    ) -> list[PlannedWorkout]:
        """Record actual played minutes & perceived match heaviness (0.75-1.25) for external sport."""
        athlete = self.db.get_athlete(athlete_id)
        if not athlete:
            raise ValueError(f"Onbekende atleet: {athlete_id}")
        d_iso = match_date.isoformat()
        athlete.preferences.external_sport.date_overrides[d_iso] = max(0, min(150, int(minutes)))
        if minutes > 0:
            athlete.preferences.external_sport.intensity_overrides[d_iso] = round(
                max(0.65, min(1.35, float(intensity_scale))), 2
            )
        else:
            athlete.preferences.external_sport.intensity_overrides.pop(d_iso, None)
        self.db.upsert_athlete(athlete)
        workouts, _, _ = self.recalculate_plan(
            athlete_id, fetch_weather=False, sync_external_calendar=False
        )
        return workouts

    def add_manual_activity(self, act: Activity) -> Activity:
        athlete = self.db.get_athlete(act.athlete_id)
        if not athlete:
            raise ValueError(f"Onbekende atleet: {act.athlete_id}")
        compute_activity_loads(act, athlete)
        self.db.upsert_activity(act)
        self.db.update_workout_status(act.athlete_id, act.run_date, "completed")
        return act
