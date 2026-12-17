"""Direct Garmin Connect integration (no Intervals.icu needed).

Two independent halves, each optional per athlete:

1. **Read (official)** — Garmin Connect *Personal API* (developer.garmin.com/gc-developer-program/personal).
   The athlete creates a personal API key in Garmin Connect (Settings -> Personal API key). The key is
   exchanged for a 24 h bearer token. Read-only: activities (+ original FIT file for 1 Hz streams and
   watch laps), daily summaries (resting HR, steps, SpO2, respiration), HRV and sleep.

2. **Workout push (unofficial)** — structured workouts are uploaded to the Garmin Connect workout
   library and scheduled on the calendar, so they appear on the watch (Workouts / Training calendar)
   after the next sync. Garmin offers no personal write API, so this uses the community library
   ``garminconnect`` (optional dependency, requirements-garmin.txt). The athlete logs in once
   (email/password + optional MFA) from the Settings page; only the resulting OAuth tokens are stored
   (``<data dir>/garmin/<athlete_id>/tokens.json``, mode 600). The password is never stored.

Sync-log components: ``garmin`` (reads) and ``watch_push`` (workout pushes, shared with Intervals.icu).
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import requests

from db import Database
from engine.metrics import compute_activity_loads
from integrations.garmin_export import workout_to_garmin_json
from models import Activity, Athlete, PlannedWorkout, WellnessDay

logger = logging.getLogger(__name__)

PERSONAL_API_BASE = os.environ.get("GARMIN_PERSONAL_API_BASE_URL", "https://personal.connectapi.garmin.com").rstrip("/")
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
PUSH_HORIZON_DAYS = 7  # Garmin calendar window we keep in sync (matches Garmin's own "upcoming workouts")
WORKOUT_NAME_PREFIX = "RunCoach"

_RUN_TYPES = {"running", "trail_running", "treadmill_running", "track_running", "street_running",
              "indoor_running", "virtual_run", "ultra_run", "obstacle_run"}
_SPORT_MAP = {
    "trail_running": "TrailRun",
    "treadmill_running": "VirtualRun",
    "indoor_running": "VirtualRun",
    "virtual_run": "VirtualRun",
    "walking": "Walk",
    "hiking": "Walk",
    "casual_walking": "Walk",
    "speed_walking": "Walk",
    "cycling": "Ride",
    "road_biking": "Ride",
    "mountain_biking": "Ride",
    "gravel_cycling": "Ride",
    "indoor_cycling": "VirtualRide",
    "virtual_ride": "VirtualRide",
    "lap_swimming": "Swim",
    "open_water_swimming": "Swim",
    "strength_training": "WeightTraining",
}


class GarminError(RuntimeError):
    pass


def _jwt_exp(token: str) -> float:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return float(json.loads(base64.urlsafe_b64decode(payload))["exp"])
    except Exception:
        return time.time() + 3600.0


def _f(v: Any) -> float | None:
    try:
        return None if v is None or v == "" else float(v)
    except (TypeError, ValueError):
        return None


def _rows(payload: Any, *keys: str) -> list[dict[str, Any]]:
    """Garmin endpoints return either a bare list or an object wrapping one; unwrap defensively."""
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    if isinstance(payload, dict):
        for k in keys + ("data", "items", "results"):
            v = payload.get(k)
            if isinstance(v, list):
                return [r for r in v if isinstance(r, dict)]
    return []


def _first(d: dict[str, Any], *keys: str) -> Any:
    for k in keys:
        cur: Any = d
        for part in k.split("."):
            cur = cur.get(part) if isinstance(cur, dict) else None
        if cur not in (None, ""):
            return cur
    return None


class GarminClient:
    def __init__(self, db: Database, data_dir: Path):
        self.db = db
        self.token_root = Path(data_dir) / "garmin"
        self.session = requests.Session()
        self._bearer: dict[str, tuple[str, float, str]] = {}  # athlete_id -> (token, exp, key fingerprint)
        self._pending_mfa: dict[str, tuple[Any, float]] = {}  # athlete_id -> ((client, login state), started)
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ status
    def read_configured(self, athlete: Athlete) -> bool:
        return bool(athlete.garmin_api_key)

    def push_configured(self, athlete: Athlete) -> bool:
        return self._token_file(athlete.athlete_id).is_file()

    def is_configured(self, athlete: Athlete) -> bool:
        return self.read_configured(athlete) or self.push_configured(athlete)

    @staticmethod
    def push_library_available() -> bool:
        try:
            import garminconnect  # noqa: F401
        except Exception:
            return False
        return True

    # ------------------------------------------------------------------ read: Personal API
    def _token(self, athlete: Athlete) -> str:
        fp = hashlib.sha256(athlete.garmin_api_key.encode()).hexdigest()[:16]
        cached = self._bearer.get(athlete.athlete_id)
        if cached and cached[2] == fp and cached[1] - time.time() > 600:
            return cached[0]
        resp = self.session.post(
            PERSONAL_API_BASE + TOKEN_PATH,
            headers={"Accept": "*/*", "Authorization": f"ApiKey {athlete.garmin_api_key}"},
            timeout=20,
        )
        if resp.status_code in (401, 403):
            raise GarminError("Garmin API-key geweigerd (verlopen of ingetrokken). Maak een nieuwe aan in Garmin Connect.")
        resp.raise_for_status()
        token = resp.text.strip()
        self._bearer[athlete.athlete_id] = (token, _jwt_exp(token), fp)
        return token

    def _get(self, athlete: Athlete, path: str, params: dict[str, Any] | None = None, accept: str = "application/json") -> requests.Response:
        for attempt in range(2):
            resp = self.session.get(
                PERSONAL_API_BASE + path,
                headers={"Authorization": f"Bearer {self._token(athlete)}", "Accept": accept},
                params=params,
                timeout=30,
            )
            if resp.status_code == 401 and attempt == 0:
                self._bearer.pop(athlete.athlete_id, None)
                continue
            if resp.status_code == 429:
                raise GarminError("Garmin rate limit bereikt; volgende sync probeert opnieuw.")
            resp.raise_for_status()
            return resp
        raise GarminError("Garmin authenticatie mislukt.")

    def _get_json(self, athlete: Athlete, path: str, params: dict[str, Any] | None = None) -> Any:
        resp = self._get(athlete, path, params)
        return resp.json() if resp.content else None

    def test_read(self, athlete: Athlete) -> str:
        """Validate the key; returns a short human description of the latest activity."""
        acts = _rows(self._get_json(athlete, "/activitylist-service/activities/search/activities", {"start": 0, "limit": 1}))
        if not acts:
            return "verbonden (nog geen activiteiten)"
        a = acts[0]
        return f"verbonden · laatste activiteit: {a.get('activityName') or '?'} ({str(a.get('startTimeLocal') or '')[:10]})"

    def pull_activities(self, athlete: Athlete, days_back: int = 45) -> list[Activity]:
        if not self.read_configured(athlete):
            return []
        start = (date.today() - timedelta(days=days_back)).isoformat()
        end = date.today().isoformat()
        raws: list[dict[str, Any]] = []
        for page in range(20):
            batch = _rows(
                self._get_json(
                    athlete,
                    "/activitylist-service/activities/search/activities",
                    {"start": page * 100, "limit": 100, "startDate": start, "endDate": end},
                ),
                "activityList",
            )
            raws.extend(batch)
            if len(batch) < 100:
                break

        existing = {
            a.external_id: a
            for a in self.db.list_activities(athlete.athlete_id)
            if a.source == "garmin"
        }
        new: list[Activity] = []
        for raw in raws:
            act = self._activity_from_summary(athlete, raw)
            if act is None:
                continue
            prev = existing.get(act.external_id)
            if prev is not None and prev.raw_json.get("_streams_checked"):
                # Keep previously computed stream metrics; summaries don't change after upload
                for k, v in prev.raw_json.items():
                    act.raw_json.setdefault(k, v)
            elif act.sport_type.lower() in ("run", "trailrun", "virtualrun") and act.moving_time_sec >= 900:
                try:
                    act.raw_json.update(self._stream_metrics(athlete, act))
                except Exception as exc:  # stream enrichment is best-effort
                    logger.warning("Garmin FIT analysis failed for %s: %s", act.external_id, exc)
                act.raw_json["_streams_checked"] = True
            compute_activity_loads(act, athlete)
            if self.db.upsert_activity(act):
                new.append(act)
        self.db.log_sync("garmin", "ok", f"Garmin activiteiten-sync: {len(new)} nieuw ({len(raws)} bekeken).", athlete.athlete_id)
        return new

    def _activity_from_summary(self, athlete: Athlete, raw: dict[str, Any]) -> Activity | None:
        ext_id = str(raw.get("activityId") or "")
        start_str = str(raw.get("startTimeLocal") or "")
        if not ext_id or not start_str:
            return None
        try:
            start_dt = datetime.fromisoformat(start_str.replace("Z", "").replace(" ", "T")[:19])
        except ValueError:
            return None
        type_key = str(_first(raw, "activityType.typeKey") or "running")
        sport = "Run" if type_key in _RUN_TYPES else _SPORT_MAP.get(type_key, type_key.replace("_", " ").title().replace(" ", ""))
        if type_key in ("treadmill_running", "indoor_running", "virtual_run"):
            sport = "VirtualRun"
        elif type_key == "trail_running":
            sport = "TrailRun"
        dist = _f(raw.get("distance")) or 0.0
        moving = int(_f(raw.get("movingDuration")) or _f(raw.get("duration")) or 0)
        if moving <= 0:
            return None
        if sport in ("Run", "TrailRun", "VirtualRun") and moving >= 900 and dist > 0 and dist / moving < 1.39:
            sport = "Walk"  # same sanity guard as the Intervals.icu import
        cad = _f(raw.get("averageRunningCadenceInStepsPerMinute"))
        rpe = _f(raw.get("directWorkoutRpe"))
        return Activity(
            activity_id=f"garmin-{athlete.athlete_id}-{ext_id}",
            athlete_id=athlete.athlete_id,
            source="garmin",
            external_id=ext_id,
            start_time=start_dt,
            sport_type=sport,
            distance_m=dist,
            moving_time_sec=moving,
            elapsed_time_sec=int(_f(raw.get("elapsedDuration")) or _f(raw.get("duration")) or moving),
            avg_hr=_f(raw.get("averageHR")),
            max_hr=_f(raw.get("maxHR")),
            elevation_gain_m=_f(raw.get("elevationGain")) or 0.0,
            avg_cadence=cad,
            # Garmin stores RPE as 10..100
            perceived_effort=int(round(rpe / 10)) if rpe and rpe > 10 else (int(rpe) if rpe else None),
            name=str(raw.get("activityName") or sport),
            raw_json={k: raw.get(k) for k in (
                "activityId", "activityName", "startTimeLocal", "startTimeGMT", "distance", "duration",
                "movingDuration", "elapsedDuration", "averageHR", "maxHR", "averageSpeed", "elevationGain",
                "averageRunningCadenceInStepsPerMinute", "vO2MaxValue", "aerobicTrainingEffect",
                "anaerobicTrainingEffect", "activityTrainingLoad", "minTemperature", "maxTemperature",
                "workoutId",
            ) if raw.get(k) is not None} | {"activity_type": type_key},
        )

    def _stream_metrics(self, athlete: Athlete, act: Activity) -> dict[str, Any]:
        from integrations.intervals_icu import analyze_run_streams  # local import avoids a cycle
        from integrations.fit_streams import parse_fit_streams

        resp = self._get(
            athlete,
            f"/download-service/files/activity/{int(act.external_id)}",
            accept="application/zip, application/x-zip-compressed, application/octet-stream",
        )
        streams = parse_fit_streams(resp.content)
        if not streams:
            return {}
        planned = self.db.get_workout_for_date(athlete.athlete_id, act.run_date)
        return analyze_run_streams(
            streams["time"],
            streams["velocity_smooth"],
            streams.get("heartrate") or [],
            cadences=streams.get("cadence"),
            athlete=athlete,
            planned_workout=planned if planned and planned.steps else None,
            distances=streams.get("distance"),
            watch_intervals=streams.get("laps") or None,
            altitudes=streams.get("fixed_altitude"),
            stance_times=streams.get("stance_time"),
            vertical_oscillations=streams.get("vertical_oscillation"),
            step_lengths=streams.get("step_length"),
        )

    def pull_wellness(self, athlete: Athlete, days: int | None = None) -> int:
        """Resting HR, steps, SpO2, respiration (daily summaries) + HRV (rMSSD) + sleep duration."""
        if not self.read_configured(athlete):
            return 0
        if days is None:
            # Full 180-day backfill until Garmin wellness is complete (also self-heals after a parser fix),
            # then a rolling 14-day window
            with self.db.connect() as conn:
                complete = conn.execute(
                    "SELECT COUNT(*) FROM wellness_daily WHERE athlete_id = ? AND source = 'garmin' "
                    "AND resting_hr IS NOT NULL AND hrv_ms IS NOT NULL",
                    (athlete.athlete_id,),
                ).fetchone()[0]
            days = 180 if complete < 30 else 14
        end = date.today()
        start = end - timedelta(days=days)
        by_day: dict[date, WellnessDay] = {}

        def day(d_raw: Any) -> WellnessDay | None:
            try:
                d = date.fromisoformat(str(d_raw)[:10])
            except ValueError:
                return None
            if d not in by_day:
                by_day[d] = WellnessDay(wellness_date=d, athlete_id=athlete.athlete_id, source="garmin")
            return by_day[d]

        errors: list[str] = []
        # Garmin caps most ranges; query in 28-day chunks
        chunk_start = start
        while chunk_start <= end:
            chunk_end = min(end, chunk_start + timedelta(days=27))
            s, e = chunk_start.isoformat(), chunk_end.isoformat()
            try:
                for r in _rows(self._get_json(athlete, "/usersummary-service/v2/dailysummaries", {"startDate": s, "endDate": e}), "dailySummaries"):
                    w = day(_first(r, "calendarDate", "summaryDate", "date"))
                    if not w:
                        continue
                    # v2 shape (verified live): heartRate.restingValue, movement.steps.value,
                    # respiration.avgValue, pulseOx.avgValue; flat v1 names kept as fallback
                    rhr = _f(_first(r, "heartRate.restingValue", "restingHeartRate", "restingHeartRateValue"))
                    w.resting_hr = rhr if rhr and rhr > 0 else w.resting_hr
                    steps = _f(_first(r, "movement.steps.value", "totalSteps", "steps"))
                    w.steps = int(steps) if steps is not None else w.steps
                    w.spo2_pct = _f(_first(r, "pulseOx.avgValue", "averageSpo2", "avgSpo2")) or w.spo2_pct
                    w.respiration_rpm = _f(_first(r, "respiration.avgValue", "avgWakingRespirationValue", "averageRespirationValue")) or w.respiration_rpm
            except Exception as exc:
                errors.append(f"daily summaries: {exc}")
            try:
                payload = self._get_json(athlete, f"/hrv-service/hrv/daily/{s}/{e}")
                for r in _rows(payload, "hrvSummaries"):
                    w = day(_first(r, "calendarDate"))
                    hrv = _f(_first(r, "lastNightAvg"))
                    if w and hrv:
                        w.hrv_ms, w.hrv_type = hrv, "rMSSD"
            except Exception as exc:
                errors.append(f"HRV: {exc}")
            try:
                payload = self._get_json(athlete, "/sleep-service/sleep/dailySleepSummariesByDate", {"startDate": s, "endDate": e})
                for r in _rows(payload, "dailySleepDTOList", "sleepSummaries", "dailySleepSummaries"):
                    inner = r.get("dailySleepDTO")
                    if isinstance(inner, dict):
                        r = inner
                    w = day(_first(r, "calendarDate", "sleepDate"))
                    secs = _f(_first(r, "sleepTimeSeconds", "totalSleepSeconds", "sleepTimeInSeconds"))
                    if w and secs and secs > 0:
                        w.sleep_secs = int(secs)
            except Exception as exc:
                errors.append(f"sleep: {exc}")
            chunk_start = chunk_end + timedelta(days=1)

        updated = 0
        for w in by_day.values():
            if any(v is not None for v in (w.resting_hr, w.hrv_ms, w.sleep_secs, w.steps)):
                self.db.upsert_wellness_day(w)
                updated += 1
        if errors and not updated:
            self.db.log_sync("garmin", "error", "Wellness: " + "; ".join(errors)[:400], athlete.athlete_id)
        else:
            msg = f"Garmin wellness-sync: {updated} dagen."
            if errors:
                msg += " Deels mislukt: " + "; ".join(errors)[:300]
            self.db.log_sync("garmin", "ok", msg, athlete.athlete_id)
        return updated

    # ------------------------------------------------------------------ push: Garmin Connect (unofficial)
    def _token_file(self, athlete_id: str) -> Path:
        return self.token_root / athlete_id / "tokens.json"

    def _save_tokens(self, athlete_id: str, api: Any) -> None:
        path = self._token_file(athlete_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(api.client.dumps())
        os.replace(tmp, path)

    def connect_push(self, athlete: Athlete, email: str, password: str) -> str:
        """Log in to Garmin Connect. Returns 'ok' or 'needs_mfa' (then call finish_mfa)."""
        from garminconnect import Garmin

        api = Garmin(email=email, password=password, return_on_mfa=True, retry_attempts=1)
        status, state = api.login()
        if status == "needs_mfa":
            with self._lock:
                self._pending_mfa[athlete.athlete_id] = ((api, state), time.time())
            return "needs_mfa"
        self._save_tokens(athlete.athlete_id, api)
        self.db.log_sync("garmin", "ok", "Garmin Connect gekoppeld voor workout-push.", athlete.athlete_id)
        return "ok"

    def mfa_pending(self, athlete_id: str) -> bool:
        with self._lock:
            item = self._pending_mfa.get(athlete_id)
            if item and time.time() - item[1] > 600:
                self._pending_mfa.pop(athlete_id, None)
                return False
            return item is not None

    def finish_mfa(self, athlete: Athlete, code: str) -> None:
        with self._lock:
            item = self._pending_mfa.pop(athlete.athlete_id, None)
        if not item or time.time() - item[1] > 600:
            raise GarminError("MFA-sessie verlopen. Log opnieuw in.")
        api, state = item[0]
        api.resume_login(state, code.strip())
        self._save_tokens(athlete.athlete_id, api)
        self.db.log_sync("garmin", "ok", "Garmin Connect gekoppeld voor workout-push (MFA).", athlete.athlete_id)

    def disconnect_push(self, athlete_id: str) -> None:
        path = self._token_file(athlete_id)
        if path.exists():
            path.unlink()

    def _push_api(self, athlete: Athlete) -> Any:
        from garminconnect import Garmin

        path = self._token_file(athlete.athlete_id)
        api = Garmin(retry_attempts=1)
        api.login(tokenstore=str(path))
        return api

    def push_planned_workouts(self, athlete: Athlete, workouts: list[PlannedWorkout]) -> int:
        """Mirror the next PUSH_HORIZON_DAYS of planned runs into the Garmin Connect calendar.

        Idempotent: each pushed workout is tracked by (date, content hash) in ``garmin_pushes``. Unchanged
        workouts are skipped, changed ones are updated in place (same id, calendar entry stays), and
        workouts that left the plan are unscheduled and deleted.
        """
        if not self.push_configured(athlete):
            return 0
        if athlete.shadow_mode:
            self.db.log_sync("watch_push", "skipped", "Shadow-modus actief: workouts niet naar Garmin gepusht.", athlete.athlete_id)
            return 0
        today = date.today()
        horizon = today + timedelta(days=PUSH_HORIZON_DAYS)
        desired: dict[str, tuple[PlannedWorkout, dict[str, Any], str]] = {}
        for w in workouts:
            if w.status != "planned" or not w.steps or not (today <= w.scheduled_date < horizon):
                continue
            payload = workout_to_garmin_json(w)
            digest = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()[:20]
            desired[w.scheduled_date.isoformat()] = (w, payload, digest)

        state = self.db.get_garmin_pushes(athlete.athlete_id)
        api = None
        pushed = removed = 0
        try:
            # 1. Workouts that are no longer planned on that date: take them off the calendar + library
            for d_iso, entry in list(state.items()):
                if d_iso in desired:
                    continue
                if d_iso < today.isoformat():
                    self.db.delete_garmin_push(athlete.athlete_id, d_iso)  # history: leave Garmin as-is
                    continue
                api = api or self._push_api(athlete)
                if entry.get("schedule_id"):
                    try:
                        api.unschedule_workout(entry["schedule_id"])
                    except Exception as exc:
                        logger.info("Garmin unschedule %s failed (already gone?): %s", entry["schedule_id"], exc)
                try:
                    api.delete_workout(entry["workout_id"])
                except Exception as exc:
                    logger.info("Garmin delete %s failed (already gone?): %s", entry["workout_id"], exc)
                self.db.delete_garmin_push(athlete.athlete_id, d_iso)
                removed += 1
            # 2. New or changed workouts
            for d_iso, (_w, payload, digest) in sorted(desired.items()):
                prev = state.get(d_iso)
                if prev and prev["digest"] == digest:
                    continue
                api = api or self._push_api(athlete)
                if prev:
                    # Changed: replace in place (PUT keeps the id, so the calendar entry stays valid)
                    try:
                        api.update_workout(prev["workout_id"], payload)
                        self.db.set_garmin_push(athlete.athlete_id, d_iso, prev["workout_id"], digest, prev.get("schedule_id", ""))
                        pushed += 1
                        continue
                    except Exception as exc:  # deleted in Garmin by the user: fall through and re-create
                        logger.info("Garmin update %s failed, re-creating: %s", prev["workout_id"], exc)
                created = api.upload_workout(payload)
                wid = created.get("workoutId") if isinstance(created, dict) else None
                if not wid:
                    raise GarminError(f"Upload gaf geen workoutId terug: {str(created)[:200]}")
                sched = api.schedule_workout(wid, d_iso)
                sid = ""
                if isinstance(sched, dict):
                    sid = str(sched.get("workoutScheduleId") or sched.get("scheduledWorkoutId") or sched.get("id") or "")
                self.db.set_garmin_push(athlete.athlete_id, d_iso, str(wid), digest, sid)
                pushed += 1
            if api is not None:
                if pushed or removed:
                    try:  # nudge Garmin to sync the calendar to the watch now (best effort)
                        api.send_scheduled_workouts_to_devices()
                    except Exception as exc:
                        logger.info("Garmin send-to-devices failed: %s", exc)
                self._save_tokens(athlete.athlete_id, api)  # persist refreshed tokens
        except Exception as exc:
            self.db.log_sync("watch_push", "error", f"Garmin push: {exc}"[:500], athlete.athlete_id)
            raise
        self.db.log_sync(
            "watch_push",
            "ok",
            f"Garmin Connect: {pushed} workout(s) gepusht of bijgewerkt, {removed} verwijderd, {len(desired)} in de komende {PUSH_HORIZON_DAYS} dagen.",
            athlete.athlete_id,
        )
        return pushed
