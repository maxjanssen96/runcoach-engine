"""Core RunCoach application service orchestrating engine, DB & integrations."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from datetime import date, timedelta
import fcntl
import logging
import os
import re
import threading
from typing import IO, Iterator

from accounts import MAX_NAME_LENGTH, AccountsMixin, clean_name  # noqa: F401  (MAX_NAME_LENGTH: for the web forms)
from config import Settings, get_settings
from db.auth import name_key
from db import Database
from deletion import DeletionMixin
from engine.external_sport import get_match_minutes_for_date
from engine.joint_run import align_joint_workout_pair
from engine.jump import SERIOUS, jump_warning, planned_references, rest_days, rest_reason, rest_warning
from engine.metrics import compute_activity_loads, compute_fitness_snapshot
from engine.planner import generate_adaptive_plan
from engine.spacing import chosen, conflicts
from engine.wellness import analyze_wellness
from integrations import status
from integrations.calendar_ics import fetch_and_parse_external_calendar
from integrations import garmin_archive
from integrations.garmin import GarminClient
from integrations.watch_providers import WatchSync, garmin_connect_provider, intervals_provider
from integrations.intervals_icu import IntervalsClient
from integrations.strava import StravaClient
from integrations.watch_hr import refresh_watch_hr
from integrations.weather import fetch_weather_forecast
from joint_notice import JointNoticeMixin
from routing import RouteService
from models import (
    RUN_SPORTS,
    WEEKDAY_CODES,
    WEEKDAY_NL,
    Activity,
    Athlete,
    DayOverride,
    FitnessSnapshot,
    Goal,
    PlannedWorkout,
    ReadinessCheckin,
    WeatherDay,
    WellnessDay,
    WorkoutStep,
    long_run_days,
)

logger = logging.getLogger(__name__)


# Why a day without a run is a rest day: shown in the day sheet and told to the AI coach
REST_BLOCKED = "Je hebt deze dag eenmalig als niet beschikbaar ingesteld."
REST_AFTER_MATCH = "24 uur na je voetbalwedstrijd. Rust geeft je hamstrings en pezen ruimte om te herstellen."
REST_BEFORE_MATCH = "Morgen speel je een wedstrijd — vandaag rust houdt je benen fris en voorkomt hamstring-vermoeidheid."
REST_WEEKDAY = "{weekday} staat in je vaste weekrooster op Vrij."


def _day_nl(day: date) -> str:
    return f"{WEEKDAY_NL[WEEKDAY_CODES[day.weekday()]]} {day.strftime('%d-%m')}"


def _replace_name(item: PlannedWorkout | WorkoutStep, old: str, new: str) -> None:
    """Put the partner's new name in the texts of a planned joint run."""
    for field in ("title", "reasoning", "physiological_purpose", "label", "notes"):
        text = getattr(item, field, "")
        if text:
            setattr(item, field, re.sub(rf"(?<!\w){re.escape(old)}(?!\w)", lambda _: new, text))
    for step in getattr(item, "steps", None) or getattr(item, "substeps", None) or ():
        _replace_name(step, old, new)


class RunCoachService(AccountsMixin, DeletionMixin, JointNoticeMixin):
    def __init__(self, db: Database | None = None, settings: Settings | None = None):
        self.settings = settings or get_settings()
        self.db = db or Database(self.settings.db_path)
        status.configure(self.db)
        self.db.seed_default_athletes(
            default_lat=self.settings.default_lat,
            default_lon=self.settings.default_lon,
            default_location=self.settings.default_location_name,
        )
        self.strava = StravaClient(self.db, self.settings)
        self.intervals = IntervalsClient(self.db)
        self.garmin = GarminClient(self.db, self.settings.db_path.parent)
        self.routing = RouteService(self.db, self.settings, garmin_client=self.garmin)
        # Generic watch layer: all reads/pushes go through here (see integrations/watch_providers.py)
        self.watch = WatchSync(self.db, [garmin_connect_provider(self.garmin), intervals_provider(self.intervals)])
        self._athlete_locks: dict[str, threading.RLock] = {}
        self._agy_locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._thread_local = threading.local()
        self._history_imports: set[str] = set()
        self._archive_imports: dict[str, tuple[threading.Thread, str]] = {}  # athlete_id -> (thread, status)

    # --- GPS history for the local route planner (opt-in) ---

    def start_history_import(self, athlete_id: str) -> bool:
        """Import the athlete's complete Garmin GPS history in the background. False when already running."""
        with self._locks_guard:
            if athlete_id in self._history_imports:
                return False
            self._history_imports.add(athlete_id)
        threading.Thread(target=self._import_history, args=(athlete_id,), daemon=True).start()
        return True

    def history_import_running(self, athlete_id: str) -> bool:
        return athlete_id in self._history_imports

    @status.timed()
    def _import_history(self, athlete_id: str, limit: int | None = None) -> None:
        try:
            athlete = self.db.get_athlete(athlete_id)
            if not athlete or not athlete.preferences.route_history:
                return
            has_garmin = self.garmin.read_configured(athlete)
            has_intervals = self.intervals.is_configured(athlete)
            if not has_garmin and not has_intervals:
                return
            last = self.db.last_sync_log(athlete_id, "route_history") or {}
            complete = limit is not None and last.get("status") == "ok"
            if has_garmin:
                added, left = self.garmin.import_run_tracks(athlete, days_back=45 if complete else None, limit=limit)
            else:
                added, left = self.intervals.import_run_tracks(athlete, days_back=45 if complete else None, limit=limit)
            fresh = self.db.get_athlete(athlete_id)
            if not fresh or not fresh.preferences.route_history:  # switched off while the import was running
                self.db.delete_run_tracks(athlete_id)
            elif added or not complete:
                status = "partial" if left else "ok"
                self.db.log_sync("route_history", status, f"{added} runs met GPS opgehaald, {left} te gaan.", athlete_id)
        except Exception as exc:
            self.db.log_sync("route_history", "error", f"Loopgeschiedenis ophalen: {exc}"[:500], athlete_id)
        finally:
            with self._locks_guard:
                self._history_imports.discard(athlete_id)

    # --- Garmin archive ("Export Your Data"), see integrations/garmin_archive.py ---

    def start_garmin_archive_import(self, athlete_id: str, files: list[IO[bytes]]) -> bool:
        """Import the uploaded files in the background and close them. False when an import is already running."""
        with self._locks_guard:
            if athlete_id in self._archive_imports:
                return False
            thread = threading.Thread(target=self._import_garmin_archive, args=(athlete_id, files), daemon=True)
            self._archive_imports[athlete_id] = (thread, "Activiteiten lezen.")
        self.db.log_sync("garmin_archive", "busy", "Import gestart.", athlete_id)
        thread.start()
        return True

    def garmin_archive_status(self, athlete_id: str, wait: float = 0.0) -> tuple[bool, str]:
        """(still running, status or last result as text). ``wait``: seconds to give a small import to finish."""
        job = self._archive_imports.get(athlete_id)
        if job and wait:
            job[0].join(wait)
            job = self._archive_imports.get(athlete_id)
        if job:
            return True, job[1]
        last = self.db.last_sync_log(athlete_id, "garmin_archive") or {}
        if last.get("status") == "busy":
            return False, "De vorige import is onderbroken. Kies het bestand opnieuw."
        return False, str(last.get("message") or "")

    @status.timed()
    def _import_garmin_archive(self, athlete_id: str, files: list[IO[bytes]]) -> None:
        def progress(text: str) -> None:
            with self._locks_guard:
                self._archive_imports[athlete_id] = (threading.current_thread(), text)

        status, text = "error", "Het bestand kon niet worden gelezen."
        try:
            athlete = self.db.get_athlete(athlete_id)
            if not athlete:
                raise ValueError(f"Onbekende atleet: {athlete_id}")
            content = garmin_archive.read_archive(self.garmin, athlete, files)
            progress("Activiteiten opslaan en je schema bijwerken.")
            with self._lock_for(athlete_id), self._process_lock(athlete_id):
                text, runs = garmin_archive.store_activities(self.db, content)
                status = "ok"
                try:
                    today = date.today()
                    sunday = today + timedelta(days=6 - today.weekday())
                    # Old runs never change a week in which the athlete chose a day himself
                    chosen = any(not ov.blocked for ov in self.db.list_day_overrides(athlete_id, today, sunday).values())
                    if chosen and any(act.run_date == today for _utc, act, _id in runs):
                        self.db.update_workout_status(athlete_id, today, "completed")
                    self.recalculate_plan(
                        athlete_id, fetch_weather=True, sync_external_calendar=False, push_to_watch=False, preserve_current_week=chosen
                    )
                except Exception:
                    logger.exception("Plan not updated after the Garmin archive import")
                    status, text = "error", f"{text} Je schema bijwerken lukte niet; dat gebeurt bij de volgende sync."
            if athlete.preferences.route_history:
                progress(f"{text} Nu de GPS-sporen.")
                text += garmin_archive.store_tracks(
                    self.db, athlete, files, content, runs, lambda step, done=text: progress(f"{done} {step}")
                )
                fresh = self.db.get_athlete(athlete_id)
                if not fresh or not fresh.preferences.route_history:  # switched off during the import
                    self.db.delete_run_tracks(athlete_id)
        except garmin_archive.ArchiveError as exc:
            text = str(exc)
        except Exception:
            logger.exception("Garmin archive import failed")
            if status == "ok":
                text += " De GPS-sporen konden niet worden gelezen."
        finally:
            for fh in files:
                fh.close()
            try:
                self.db.log_sync("garmin_archive", status, text, athlete_id)
            finally:
                with self._locks_guard:
                    self._archive_imports.pop(athlete_id, None)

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
                # During a sync the sync itself is the action in the log
                syncing = getattr(self._thread_local, "syncing", False)
                with nullcontext([""]) if syncing else status.action(self.db, "plan", athlete_id, "Schema opnieuw berekend."):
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
                saved = self.db.list_day_overrides(athlete_id, today, end_date)
                for ov in cal_overrides:
                    if ov.override_date not in saved:  # what the athlete set for a day goes before the calendar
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
        my_joint = self.db.list_joint_run_days(today, end_date, athlete_id)
        my_joint_dates = set(my_joint)
        joint_is_faster = any(
            partner_obj and athlete.vdot > partner_obj.vdot + 0.5
            for partner_obj in map(self.db.get_athlete, my_joint.values())
        )

        cur_week_sun = today + timedelta(days=(6 - today.weekday()))
        next_monday = cur_week_sun + timedelta(days=1)
        # Never two days in a row: which stored runs of this week may stay beside another one
        spaced = athlete.preferences.no_consecutive_days
        beside_ok = my_joint_dates | {d for d, ov in overrides.items() if chosen(ov)}
        beside_ok |= {r.race_date for r in athlete.preferences.all_races()} | {athlete.preferences.goal.race_date}
        no_run_days: set[date] = set()
        if preserve_current_week and spaced:
            stored = self.db.list_planned_workouts(athlete_id, start_date=today, end_date=cur_week_sun)
            kept = [w.scheduled_date for w in stored if w.status == "planned"]
            if cur_week_sun in set(kept) - conflicts(kept, completed_run_dates, beside_ok):
                no_run_days = {next_monday}  # Sunday stays, so next week starts with a rest day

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
            no_run_days=no_run_days,
        )

        # Persist updated calibration (VDOT, HR max, baseline efficiency)
        self.db.upsert_athlete(athlete)

        # Week-lock policy: during automatic background syncs (preserve_current_week=True),
        # keep the running Mon-Sun week frozen once planned (only manual recalc, day overrides, a corrected night,
        # or Sunday-evening weekly-plan may alter the active week).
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
                # A saved minimum duration also counts in a frozen week: add that run when it is missing or too short
                current = {w.scheduled_date: w for w in any_in_cur_week}
                for w in workouts:
                    ov, old = overrides.get(w.scheduled_date), current.get(w.scheduled_date)
                    if w.scheduled_date > cur_week_sun or not ov or not ov.min_minutes:
                        continue
                    if old is None or (old.status == "planned" and old.total_duration_sec < ov.min_minutes * 60):
                        self.db.replace_future_plan(athlete_id, w.scheduled_date, w.scheduled_date, [w])
                        existing_cur_week = [x for x in existing_cur_week if x.scheduled_date != w.scheduled_date] + [w]
                # The day after a much longer run than usual follows the new plan too: rest, or what the athlete chose
                for d in rest_days(
                    self._run_minutes(activities), self._run_minutes(existing_cur_week, races=True), since=today - timedelta(days=1)
                ):
                    if d in my_joint_dates:  # aligned with the partner, who keeps it; run_warnings tells the athlete
                        continue
                    old = next((x for x in existing_cur_week if x.scheduled_date == d), None)
                    new = [w for w in workouts if w.scheduled_date == d]
                    if old and (not new or new[0].workout_type != old.workout_type):
                        self.db.replace_future_plan(athlete_id, d, d, new)
                        existing_cur_week = [x for x in existing_cur_week if x.scheduled_date != d] + new
                if spaced:
                    existing_cur_week = self._space_out(athlete_id, existing_cur_week, workouts, completed_run_dates, beside_ok)
                future_only = [w for w in workouts if w.scheduled_date >= next_monday]
                if next_monday <= end_date:
                    self.db.replace_future_plan(athlete_id, next_monday, end_date, future_only)
                workouts = sorted(existing_cur_week + future_only, key=lambda w: w.scheduled_date)
                frozen_cur_week = True

        if not frozen_cur_week:
            self.db.replace_future_plan(athlete_id, today, end_date, workouts)

        # Synchronize any Joint Run days ("Samenloopdagen") in [today, end_date] with partner
        joint_start = next_monday if frozen_cur_week else today
        joint_days = self.db.list_joint_run_days(joint_start, end_date, athlete_id)
        if joint_days:
            w_by_date = {w.scheduled_date: w for w in workouts}
            updated_list = False
            for j_date, partner_id in joint_days.items():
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

        if athlete.preferences.route_auto_regen:
            self.routing.refresh_stale_routes(
                athlete_id, [w.scheduled_date for w in workouts if w.status == "planned"]
            )

        return workouts, snap, cal_notes

    def _space_out(
        self, athlete_id: str, stored: list[PlannedWorkout], new: list[PlannedWorkout], done: set[date], keep: set[date]
    ) -> list[PlannedWorkout]:
        """A stored week with two days in a row: drop only those runs, and move them where the new plan has room."""
        keep = keep | {w.scheduled_date for w in stored if w.locked_by_user}
        dropped = conflicts([w.scheduled_date for w in stored], done, keep)
        if not dropped:
            return stored
        kept = [w for w in stored if w.scheduled_date not in dropped]
        room = len(dropped)
        last = max(w.scheduled_date for w in stored)
        sunday = last + timedelta(days=6 - last.weekday())
        for w in new:
            days = [x.scheduled_date for x in kept]
            if room and w.scheduled_date <= sunday and w.scheduled_date not in days and w.scheduled_date not in done:
                if not conflicts([*days, w.scheduled_date], done, keep | set(days)):
                    kept.append(w)
                    room -= 1
        for d in dropped - {w.scheduled_date for w in kept}:
            self.db.replace_future_plan(athlete_id, d, d, [])
        for w in kept:
            if w not in stored:
                self.db.replace_future_plan(athlete_id, w.scheduled_date, w.scheduled_date, [w])
        return sorted(kept, key=lambda w: w.scheduled_date)

    def rest_cause(self, athlete_id: str, target_date: date) -> str:
        """Why the planner wants rest on this day (today and tomorrow only); empty when it doesn't."""
        today = date.today()
        if not today <= target_date <= today + timedelta(days=1):
            return ""
        readiness = self.db.get_latest_readiness(athlete_id, today)
        if readiness and readiness.sick:
            return "je hebt je ziek gemeld"
        if readiness and readiness.soreness >= 3:
            return "je hebt veel spierpijn of pijn gemeld"
        if (self.get_snapshot(athlete_id).wellness_summary or {}).get("illness_warning"):
            return "je lichaam laat tekenen zien van onvoldoende herstel (ademhaling en hartslag)"
        return ""

    def longest_training_run(self, athlete: Athlete) -> float:
        """Longest run in minutes of the last 30 days, races left out."""
        races = {r.race_date for r in athlete.preferences.all_races()}
        runs = self._run_minutes(self.db.list_activities(athlete.athlete_id, since=date.today() - timedelta(days=30)))
        return max((m for d, m in runs if d not in races), default=0.0)

    @staticmethod
    def _run_minutes(items: list[Activity] | list[PlannedWorkout], races: bool = False) -> list[tuple[date, float]]:
        """(date, minutes) of finished runs or planned training runs (and races), for the rules in engine/jump.py."""
        return [
            (x.run_date, x.moving_time_sec / 60.0) if isinstance(x, Activity) else (x.scheduled_date, float(x.total_duration_sec // 60))
            for x in items
            if (x.sport_type.lower() in RUN_SPORTS if isinstance(x, Activity) else x.status == "planned" and (races or x.workout_type != "RACE"))
        ]

    def _rest_days(self, athlete_id: str) -> dict[date, tuple[float, float]]:
        today = date.today()
        return rest_days(
            self._run_minutes(self.db.list_activities(athlete_id, since=today - timedelta(days=31))),
            self._run_minutes(self.db.list_planned_workouts(athlete_id, start_date=today), races=True),
            since=today - timedelta(days=1),
        )

    def rest_reasons(self, athlete_id: str) -> dict[date, str]:
        """Why there is no run on the day after a much longer run than usual."""
        today = date.today()
        taken = {w.scheduled_date for w in self.db.list_planned_workouts(athlete_id, start_date=today)}
        taken |= {d for d, _ in self._run_minutes(self.db.list_activities(athlete_id, since=today))}
        return {d: rest_reason(*run) for d, run in self._rest_days(athlete_id).items() if d not in taken}

    def run_warnings(self, athlete_id: str) -> dict[date, list[str]]:
        """What the athlete should know about each planned run, most serious first: poor recovery, then a jump in duration."""
        today = date.today()
        planned = self._run_minutes(self.db.list_planned_workouts(athlete_id, start_date=today))
        done = self._run_minutes(self.db.list_activities(athlete_id, since=today - timedelta(days=30)))
        chosen = self.db.list_day_overrides(athlete_id, today, today + timedelta(days=1))
        longest = planned_references(done, planned)
        # A joint run the day after a much longer run is not eased automatically (the partner has it too), so say so
        after_long = self._rest_days(athlete_id)
        joint_hard = {
            w.scheduled_date
            for w in self.db.list_planned_workouts(athlete_id, start_date=today)
            if w.scheduled_date in after_long
            and w.status == "planned"
            and w.workout_type not in ("RECOVERY_RUN", "RACE")
            and self.db.get_joint_partner_for_date(athlete_id, w.scheduled_date)
        }
        athlete = self.db.get_athlete(athlete_id)
        spaced = bool(athlete and athlete.preferences.no_consecutive_days)
        run_days = {d for d, _ in planned + done}
        found: dict[date, list[str]] = {}
        for d, minutes in planned:
            in_a_row = (
                "Let op: de dag ervoor loop je ook, en je wilt nooit 2 dagen achter elkaar rennen. "
                "Deze training blijft staan. Loop rustig, of verzet hem."
                if spaced and d - timedelta(days=1) in run_days
                else ""
            )
            cause = self.rest_cause(athlete_id, d) if d in chosen else ""
            recovery = f"{SERIOUS}{cause}. Inkorten of overslaan is verstandig." if cause else ""
            jump = jump_warning(int(minutes), longest[d])
            after = (
                f"{SERIOUS}dit is de dag na een heel lange run. Rust of loop alleen heel rustig; "
                "de training om samen te lopen is niet vanzelf lichter gemaakt."
                if d in joint_hard
                else rest_warning(after_long[d][0])
                if d in after_long
                else ""
            )
            if recovery or jump or after or in_a_row:
                found[d] = [x for x in (recovery, after, jump, in_a_row) if x]
        return found

    def unplanned_reason(self, athlete_id: str, target_date: date) -> str:
        """Why a day saved as 'Wel lopen' has no (or a too short) workout; empty when it is planned as asked."""
        ov = self.db.list_day_overrides(athlete_id, target_date, target_date).get(target_date)
        if not ov or ov.blocked or not (ov.preferred or ov.min_minutes):
            return ""
        w = self.db.get_workout_for_date(athlete_id, target_date)
        if w and w.status == "planned":
            if w.total_duration_sec >= (ov.min_minutes or 0) * 60 or w.workout_type == "RACE":
                return ""
            return f"de training duurt {w.total_duration_sec // 60} min, korter dan je minimum van {ov.min_minutes} min"
        today = date.today()
        if target_date < today:
            return "deze dag is al voorbij"
        if target_date > today + timedelta(days=20 - today.weekday()):
            return "het schema loopt nog niet zo ver vooruit"
        if (w and w.status == "completed") or any(
            a.run_date == target_date and a.sport_type.lower() in ("run", "trailrun", "virtualrun", "treadmill")
            for a in self.db.list_activities(athlete_id, since=target_date)
        ):
            return "je hebt op deze dag al gelopen"
        athlete = self.db.get_athlete(athlete_id)
        if athlete and not ov.preferred and get_match_minutes_for_date(athlete.preferences, target_date) > 0:
            return "er staat op deze dag een wedstrijd"
        return self.rest_cause(athlete_id, target_date) or (
            "er staan deze week al genoeg trainingen. Wil je toch lopen, vul dan een minimale duur in"
        )

    def unplanned_note(self, athlete_id: str) -> str:
        """Days saved as 'Wel lopen' that got no workout, with the reason; goes behind every success message."""
        today = date.today()
        note = ""
        for d in sorted(self.db.list_day_overrides(athlete_id, today, today + timedelta(days=20 - today.weekday()))):
            problem = self.unplanned_reason(athlete_id, d)
            if problem:
                note += f" Niet gepland op {d.strftime('%d-%m')}: {problem}."
        return note

    def has_watch(self, athlete: Athlete) -> bool:
        """True when sleep and recovery come from a linked watch, so the athlete doesn't fill them in."""
        return bool(self.watch.readers(athlete))

    def assumed_score(self, athlete_id: str, value: int) -> int | None:
        """An energy or sleep score the athlete did not give himself: empty when a watch measures it."""
        athlete = self.db.get_athlete(athlete_id)
        return None if athlete and self.has_watch(athlete) else value

    def joint_partners(self, athlete_id: str) -> list[Athlete]:
        """Everybody `athlete_id` can run together with: the other users that are switched on."""
        return [a for a in self.db.list_athletes(active_only=True) if a.athlete_id != athlete_id]

    def joint_refusal(self, athlete_id: str, partner_id: str, day: date) -> str:
        """Why these two cannot run together on `day`; empty when they can."""
        partner = self.db.get_athlete(partner_id)
        if not partner or not partner.active or partner_id == athlete_id:
            return "Kies met wie je wilt samenlopen."
        other = self.db.get_joint_partner_for_date(partner_id, day)
        if other and other != athlete_id:
            return f"{partner.name} loopt op {_day_nl(day)} al samen met iemand anders."
        return ""

    def pick_joint_partner(
        self, athlete_id: str, day: date, text: str = "", enabled: bool = True
    ) -> tuple[Athlete | None, str]:
        """The partner a chat message or command means; otherwise (None, question or answer for the user).

        Cancelling is only ever about the partner of that day, and not when somebody else is named.
        """
        partners = self.joint_partners(athlete_id)
        if not partners and enabled:
            return None, "Geen samenloop-partner gevonden in RunCoach."
        said = name_key(text)
        named = [p for p in partners if re.search(rf"(?<!\w){re.escape(name_key(p.name))}(?!\w)", said)]
        current = self.db.get_joint_partner_for_date(athlete_id, day)
        if not enabled:
            partner = self.db.get_athlete(current) if current else None
            if not partner:
                return None, f"Op {_day_nl(day)} staat geen samenloop. Er is niets geannuleerd."
            if named and current not in [p.athlete_id for p in named]:
                return None, (
                    f"Op {_day_nl(day)} loop je samen met {partner.name}, niet met {named[0].name}. Er is niets geannuleerd."
                )
            return partner, ""
        for found in (named, [p for p in partners if p.athlete_id == current], partners):
            if len(found) == 1:
                return found[0], ""
        return None, "Met wie? Noem de naam: " + ", ".join(p.name for p in partners) + "."

    def rename_athlete(self, athlete_id: str, raw_name: str) -> str:
        """Give a runner another name; texts of planned joint runs that mention it are renewed.

        Raises ValueError with a Dutch message when the name is not usable.
        """
        name = clean_name(raw_name)
        with self._lock_for("_names"), self._process_lock("_names"), self._lock_for(athlete_id), self._process_lock(athlete_id):
            athlete = self.db.get_athlete(athlete_id)
            if not athlete:
                raise ValueError("Deze loper bestaat niet.")
            if athlete.name == name:
                return name
            self.check_name_free(name, athlete_id)
            old_name, athlete.name = athlete.name, name
            self.db.upsert_athlete(athlete)

        # Only the texts change: a recalculation could move or drop runs of a week that is already set
        today = date.today()
        for day, partner_id in self.db.list_joint_run_days(today, today + timedelta(days=60), athlete_id).items():
            ov = self.db.list_day_overrides(partner_id, day, day).get(day)
            if ov and ov.source == "joint":
                ov.reason = f"Samenlopen met {name}"
                self.db.upsert_day_override(ov)
            for route in self.db.list_workout_routes(partner_id, day):
                joint = route["metrics"].get("joint") or {}
                if joint.get("partner_id") == athlete_id:
                    joint["partner_name"] = name
                    self.db.update_workout_route_metrics(route["route_id"], route["metrics"])
            with self._lock_for(partner_id), self._process_lock(partner_id):
                w = self.db.get_workout_for_date(partner_id, day)
                if w and w.status == "planned":
                    _replace_name(w, old_name, name)
                    self.db.upsert_planned_workout(w)
        return name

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
        with self.joint_notice(target_date, athlete_id):
            return self._set_joint_run_day(athlete_id, partner_id, target_date, enabled, as_of, fetch_weather, push_to_watch)

    def _set_joint_run_day(
        self,
        athlete_id: str,
        partner_id: str,
        target_date: date,
        enabled: bool,
        as_of: date | None,
        fetch_weather: bool,
        push_to_watch: bool | None,
    ) -> tuple[PlannedWorkout | None, PlannedWorkout | None]:
        today = as_of or date.today()
        a_obj = self.db.get_athlete(athlete_id)
        p_obj = self.db.get_athlete(partner_id)
        if not a_obj or not p_obj:
            raise ValueError("Onbekende atleet of samenloop-partner")

        d_iso = target_date.isoformat()
        current = self.db.get_joint_partner_for_date(athlete_id, target_date)
        previous = None  # a partner who is swapped for this one
        if enabled:
            if refusal := self.joint_refusal(athlete_id, partner_id, target_date):
                raise ValueError(refusal)
            if current != partner_id:
                if current:  # another partner before: cancel for that one, this runner keeps what is remembered
                    previous = current
                    self._end_joint(target_date, (current,))
                self.db.delete_joint_priors(target_date, (partner_id,) if current else (athlete_id, partner_id))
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
                        min_minutes=existing_ov.min_minutes if existing_ov else None,
                        requested_workout_type=(
                            existing_ov.requested_workout_type
                            if (existing_ov and existing_ov.requested_workout_type)
                            else None
                        ),
                        reason=f"Samenlopen met {other.name}",
                        source="joint",
                    )
                )
        elif current == partner_id:  # never touch a joint run with somebody else
            self._end_joint(target_date, (athlete_id, partner_id))

        # Recalculate partner first (so partner's fresh plan exists in DB), then athlete (which aligns both!)
        # When disabling, push partner directly too since athlete recalc won't see target_date as a joint day anymore.
        self.recalculate_plan(
            partner_id,
            as_of=today,
            fetch_weather=fetch_weather,
            sync_external_calendar=False,
            push_to_watch=(False if enabled else push_to_watch),
        )
        self.recalculate_plan(
            athlete_id,
            as_of=today,
            fetch_weather=fetch_weather,
            sync_external_calendar=False,
            push_to_watch=push_to_watch,
        )
        # Invalidate stale non-favorite routes on target_date so solo vs. joint routes never mix
        for ath_id in (athlete_id, partner_id):
            try:
                self.routing.clear_routes_for_date(ath_id, target_date)
            except Exception:
                pass
        if previous:  # last: when this fails, the new pair is already complete
            self.recalculate_plan(
                previous, as_of=today, fetch_weather=False, sync_external_calendar=False, push_to_watch=push_to_watch
            )
            self.routing.clear_routes_for_date(previous, target_date)
        return (
            self.db.get_workout_for_date(athlete_id, target_date),
            self.db.get_workout_for_date(partner_id, target_date),
        )

    def sync_athlete(
        self, athlete_id: str, as_of: date | None = None
    ) -> dict:
        """Full sync cycle: Strava + Wellness + Calendar + Weather + Plan + Watch Push."""
        with self._lock_for(athlete_id):
            with self._process_lock(athlete_id), status.action(self.db, "sync", athlete_id) as message:
                self._thread_local.syncing = True
                try:
                    result = self._sync_athlete_locked(athlete_id, as_of=as_of)
                finally:
                    self._thread_local.syncing = False
                message[0] = f"Nieuwe runs: {len(result['new_activities'])}."
                return result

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

        # Max and threshold heart rate first, so new activities are scored with them
        hr_changed = refresh_watch_hr(self.db, self.garmin, self.intervals, athlete)

        # Activities + wellness from every linked watch connection (Garmin Connect, Intervals.icu, ...)
        today = as_of or date.today()
        wellness_before = self.db.list_wellness(athlete_id, since=today - timedelta(days=90), until=today)
        watch_acts, wellness_count = self.watch.pull(athlete)
        new_activities.extend(watch_acts)

        if athlete.preferences.route_history and not self.history_import_running(athlete_id):
            self._import_history(athlete_id, limit=25)  # new runs, or the rest of an interrupted import

        # Mark planned workouts on completed running activity dates as completed
        for act in new_activities:
            if act.sport_type.lower() in ("run", "trailrun", "virtualrun", "treadmill"):
                self.db.update_workout_status(athlete_id, act.run_date, "completed")

        workouts, snap, cal_notes = self.recalculate_plan(
            athlete_id,
            as_of=as_of,
            fetch_weather=True,
            sync_external_calendar=True,
            # New heart rates change the zones of this week too
            preserve_current_week=not (
                hr_changed or self._sleep_correction_changes_advice(athlete_id, wellness_before, today)
            ),
        )
        return {
            "athlete_id": athlete_id,
            "new_activities": new_activities,
            "wellness_synced": wellness_count,
            "workouts": workouts,
            "snapshot": snap,
            "calibration_notes": cal_notes,
        }

    def _sleep_correction_changes_advice(self, athlete_id: str, before: list[WellnessDay], today: date) -> bool:
        """True if an already stored night was changed at the source and training advice changes with it.

        Lifts the week lock for this one sync; a night that arrives for the first time doesn't.
        """
        after = self.db.list_wellness(athlete_id, since=today - timedelta(days=90), until=today)
        nights = {w.wellness_date: w.sleep_secs for w in after}
        if all(w.sleep_secs is None or nights.get(w.wellness_date) == w.sleep_secs for w in before):
            return False

        def advice(days: list[WellnessDay]) -> tuple:
            s = analyze_wellness(days, today)
            return s.status_band, s.acute_today_only, s.caution_horizon_days, s.volume_multiplier

        return advice(before) != advice(after)

    # --- Interactive coaching mutations (used by Telegram bot & Web UI) ---

    def _clear_joint_if_broken(self, athlete_id: str, target_date: date) -> str | None:
        """If `target_date` was a Joint Run day and `athlete_id` cancels/moves it, detach cleanly."""
        partner_id = self.db.get_joint_partner_for_date(athlete_id, target_date)
        if not partner_id:
            return None
        self._end_joint(target_date, (athlete_id, partner_id))
        for aid in (athlete_id, partner_id):
            try:
                self.routing.clear_routes_for_date(aid, target_date)
            except Exception:
                pass
        return partner_id

    def move_workout(
        self, athlete_id: str, from_date: date, to_date: date, reason: str = "Verplaatst"
    ) -> list[PlannedWorkout]:
        with self.joint_notice(from_date, athlete_id), self.joint_notice(to_date, athlete_id):
            return self._move_workout(athlete_id, from_date, to_date, reason)

    def _move_workout(
        self, athlete_id: str, from_date: date, to_date: date, reason: str = "Verplaatst"
    ) -> list[PlannedWorkout]:
        broken_partner = self._clear_joint_if_broken(athlete_id, from_date)
        # What the athlete set for the target day (minimum, maximum, kind of run) belongs to that day and stays
        target = self.db.list_day_overrides(athlete_id, to_date, to_date).get(to_date)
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
                max_minutes=target.max_minutes if target else None,
                min_minutes=target.min_minutes if target else None,
                requested_workout_type=target.requested_workout_type if target else None,
                reason=reason,
                source="user",
            )
        )
        try:
            self.routing.clear_routes_for_date(athlete_id, from_date)
        except Exception:
            pass
        workouts, _, _ = self.recalculate_plan(
            athlete_id, as_of=min(date.today(), from_date), fetch_weather=False, sync_external_calendar=False
        )
        if broken_partner:
            self.recalculate_plan(
                broken_partner, as_of=min(date.today(), from_date), fetch_weather=False, sync_external_calendar=False
            )
        return workouts

    def block_day(
        self, athlete_id: str, target_date: date, reason: str = "Geblokkeerd door gebruiker"
    ) -> list[PlannedWorkout]:
        with self.joint_notice(target_date, athlete_id):
            return self._block_day(athlete_id, target_date, reason)

    def _block_day(
        self, athlete_id: str, target_date: date, reason: str = "Geblokkeerd door gebruiker"
    ) -> list[PlannedWorkout]:
        broken_partner = self._clear_joint_if_broken(athlete_id, target_date)
        self.db.upsert_day_override(
            DayOverride(
                override_date=target_date,
                athlete_id=athlete_id,
                blocked=True,
                reason=reason,
                source="user",
            )
        )
        try:
            self.routing.clear_routes_for_date(athlete_id, target_date)
        except Exception:
            pass
        workouts, _, _ = self.recalculate_plan(
            athlete_id, as_of=min(date.today(), target_date), fetch_weather=False, sync_external_calendar=False
        )
        if broken_partner:
            self.recalculate_plan(
                broken_partner, as_of=min(date.today(), target_date), fetch_weather=False, sync_external_calendar=False
            )
        return workouts

    def set_day_max_minutes(
        self, athlete_id: str, target_date: date, max_minutes: int, reason: str = "Tijdslimiet"
    ) -> list[PlannedWorkout]:
        with self.joint_notice(target_date, athlete_id):
            return self._set_day_max_minutes(athlete_id, target_date, max_minutes, reason)

    def _set_day_max_minutes(
        self, athlete_id: str, target_date: date, max_minutes: int, reason: str = "Tijdslimiet"
    ) -> list[PlannedWorkout]:
        cap = max(15, min(180, max_minutes))
        old = self.db.list_day_overrides(athlete_id, target_date, target_date).get(target_date)
        self.db.upsert_day_override(
            DayOverride(
                override_date=target_date,
                athlete_id=athlete_id,
                blocked=False,
                preferred=True,
                max_minutes=cap,
                min_minutes=old.min_minutes if old and (old.min_minutes or 0) <= cap else None,
                requested_workout_type=old.requested_workout_type if old else None,
                reason=reason,
                source="user",
            )
        )
        # The old route stays until a new one is made: it holds the start place the athlete chose
        workouts, _, _ = self.recalculate_plan(
            athlete_id, as_of=min(date.today(), target_date), fetch_weather=False, sync_external_calendar=False
        )
        return workouts

    def make_day_easier(
        self, athlete_id: str, target_date: date, reason: str = "Lichter op verzoek"
    ) -> list[PlannedWorkout]:
        with self.joint_notice(target_date, athlete_id):
            return self._make_day_easier(athlete_id, target_date, reason)

    def _make_day_easier(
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
                # A longer minimum gives way to this newer request
                min_minutes=existing_ov.min_minutes if existing_ov and (existing_ov.min_minutes or 0) <= eff_max else None,
                requested_workout_type="RECOVERY_RUN",
                reason=reason,
                source="user",
            )
        )
        # The old route stays until a new one is made: it holds the start place the athlete chose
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
            if athlete.preferences.long_run_day and not set(long_run_days(athlete.preferences.long_run_day)) & set(valid):
                # Only update if user explicitly had a fixed long-run day that is no longer valid
                athlete.preferences.long_run_day = ""
            self.db.upsert_athlete(athlete)
        else:
            # Override only for the next 7 days
            existing = self.db.list_day_overrides(athlete_id, today, today + timedelta(days=6))
            for i in range(7):
                d = today + timedelta(days=i)
                wd = WEEKDAY_CODES[d.weekday()]
                old = existing.get(d) if wd in valid else None  # a day that stays a running day keeps its settings
                self.db.upsert_day_override(
                    DayOverride(
                        override_date=d,
                        athlete_id=athlete_id,
                        blocked=(wd not in valid),
                        preferred=(wd in valid),
                        max_minutes=old.max_minutes if old else None,
                        min_minutes=old.min_minutes if old else None,
                        requested_workout_type=old.requested_workout_type if old else None,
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
        energy: int | None = 4,
        soreness: int = 0,
        sleep_quality: int | None = 4,
        sick: bool = False,
        note: str = "",
        checkin_date: date | None = None,
        keep_complaints: bool = False,
    ) -> tuple[list[PlannedWorkout], FitnessSnapshot]:
        """Energy or sleep None = not given. ``keep_complaints``: a remark about something else never cancels an earlier sick or pain report."""
        d = checkin_date or date.today()
        earlier = self.db.get_latest_readiness(athlete_id, d) if keep_complaints else None
        if earlier and not earlier.is_automatic:
            soreness, sick = max(soreness, earlier.soreness), sick or earlier.sick
        self.db.upsert_readiness(
            ReadinessCheckin(
                checkin_date=d,
                athlete_id=athlete_id,
                energy=None if energy is None else max(1, min(5, energy)),
                soreness=max(0, min(3, soreness)),
                sleep_quality=None if sleep_quality is None else max(1, min(5, sleep_quality)),
                sick=sick,
                note=note,
            )
        )
        workouts, snap, _ = self.recalculate_plan(
            athlete_id, as_of=d, fetch_weather=False, sync_external_calendar=False
        )
        return workouts, snap

    def log_complaints(self, athlete_id: str, soreness: int | None = None, sick: bool | None = None) -> None:
        """Switch soreness or illness on or off; what isn't passed stays as it is now.

        Energy and sleep are left empty, so the watch data (also when corrected later) keeps deciding those.
        """
        today = date.today()
        now = self.db.get_latest_readiness(athlete_id, today)
        if now is None or now.is_automatic:
            now = ReadinessCheckin(today, athlete_id, energy=None, sleep_quality=None)
        elif now.checkin_date != today:  # an earlier report that still counts: carry on the complaint only
            now = ReadinessCheckin(today, athlete_id, energy=None, sleep_quality=None, soreness=now.soreness, sick=now.sick)
        if soreness is not None:
            now.soreness = max(0, min(3, soreness))
        if sick is not None:
            now.sick = sick
        if not now.soreness and not now.sick:  # all clear also replaces an earlier report and its scores
            now = ReadinessCheckin(today, athlete_id, energy=None, sleep_quality=None)
        self.db.upsert_readiness(now)
        self.recalculate_plan(athlete_id, as_of=today, fetch_weather=False, sync_external_calendar=False)

    def set_goal(
        self,
        athlete_id: str,
        goal_type: str,
        race_date: date | None = None,
        target_time_sec: int | None = None,
        race_name: str = "",
        as_of: date | None = None,
        extra: bool = False,
        distance_km: float | None = None,
    ) -> list[PlannedWorkout]:
        """Set the goal. With several races, or with `extra`, this adds or changes the race on that date and keeps the others."""
        athlete = self.db.get_athlete(athlete_id)
        if not athlete:
            raise ValueError(f"Onbekende atleet: {athlete_id}")
        prefs = athlete.preferences
        goal = Goal(goal_type=goal_type, race_date=race_date, target_time_sec=target_time_sec, race_name=race_name)
        others = [r for r in prefs.all_races() if r.race_date != race_date]
        before = next((r for r in prefs.all_races() if r.race_date == race_date), None) if race_date else None
        if distance_km is not None:
            goal.set_distance(float(distance_km))
        elif before and before.goal_type == goal_type:
            goal.distance_km = before.distance_km
        if goal.custom and not race_date:
            raise ValueError("bij een eigen afstand is de wedstrijddatum nodig.")
        if race_date and (prefs.races or (extra and others)):  # add or change this race, keep the others
            old = next((r for r in prefs.all_races() if r.race_date == race_date), None)
            if old:
                goal.race_name = race_name or old.race_name
                goal.priority = old.priority
                if old.goal_type == goal.goal_type and old.km == goal.km:
                    goal.target_time_sec = target_time_sec or old.target_time_sec
            prefs.set_races([*others, goal], as_of or date.today())
        elif prefs.races:
            raise ValueError("je hebt meerdere wedstrijden ingesteld; noem de datum erbij, of pas ze aan bij Instellingen > Training.")
        else:
            prefs.goal = goal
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
