"""Intervals.icu integration for official Garmin Connect & Apple Watch workout sync.

Intervals.icu acts as a rock-solid free workout bridge:
- Garmin Forerunner 165: official 2-way sync with Garmin Connect (structured steps on watch)
- Apple Watch: syncs via HealthFit / Intervals Companion / Watchletic (Apple WorkoutKit)
- Wellness: pulls resting HR, HRV and sleep duration back into RunCoach readiness.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from db import Database
from engine.metrics import compute_activity_loads
from models import Activity, Athlete, PlannedWorkout, ReadinessCheckin, WellnessDay, WorkoutStep, format_pace


logger = logging.getLogger(__name__)

INTERVALS_API_BASE = "https://intervals.icu/api/v1"

_CACHED_STREAM_KEYS = (
    "stream_metrics",
    "steady_state",
    "steady_mps",
    "steady_hr",
    "steady_cv_v",
    "steady_dur_sec",
    "steady5_mps",
    "steady5_hr",
    "steady5_cv_v",
    "steady5_dur_sec",
    "peak_6min_mps",
    "decoupling_pct",
    "cadence_lock_pct",
    "cadence_locked",
    "cadence_lock_algo_v",
    "cadence_lock_events",
    "clean_avg_hr",
    "average_weather_temp",
    "average_weather_dewpoint",
    "norm_speed_mps",
    "gap_applied",
    "minetti_gap_mult",
    "eccentric_downhill_mult",
    "gct_drift_pct",
    "vr_drift_pct",
    "hrr60_bpm",
    "stream_trimp",
    "hr_zone_pct",
    "step_execution",
    "step_adherence_pct",
    "_streams_checked",
)


def _step_duration_token(sec: int) -> str:
    if sec % 60 == 0:
        return f"{sec // 60}m"
    mins, rem = divmod(sec, 60)
    if mins > 0:
        return f"{mins}m{rem}s"
    return f"{sec}s"


def _format_intervals_step(step: WorkoutStep) -> str:
    dur = _step_duration_token(step.duration_sec)
    target = ""
    if step.target_type == "hr_zone" and step.hr_low and step.hr_high:
        target = f" {step.hr_low}-{step.hr_high} bpm HR"
    elif step.target_type == "pace" and step.pace_fast_sec and step.pace_slow_sec:
        p_fast = format_pace(step.pace_fast_sec).replace("/km", "")
        p_slow = format_pace(step.pace_slow_sec).replace("/km", "")
        target = f" {p_slow}-{p_fast}/km Pace"
    elif step.hr_low and step.hr_high:
        target = f" {step.hr_low}-{step.hr_high} bpm HR"
    return f"- {step.label} {dur}{target}"


def workout_to_intervals_description(workout: PlannedWorkout) -> str:
    """Convert PlannedWorkout to Intervals.icu structured workout syntax.

    Intervals.icu parses this text into structured Garmin/WorkoutKit steps.
    """
    lines: list[str] = []
    for step in workout.steps:
        if step.substeps:
            lines.append("")
            lines.append(f"{step.label} {step.repeat}x")
            for sub in step.substeps:
                lines.append(_format_intervals_step(sub))
            lines.append("")
        else:
            if step.step_type == "warmup":
                lines.append("Warmup")
            elif step.step_type == "cooldown":
                lines.append("Cooldown")
            lines.append(_format_intervals_step(step))

    lines.append("")
    lines.append(f"Coach: {workout.reasoning}")
    if workout.weather_note:
        lines.append(f"Weer: {workout.weather_note}")
    return "\n".join(lines).strip()


def _find_best_steady_block(
    times: list[float],
    velocities: list[float],
    heartrates: list[float],
    win_sec: float,
    max_v_cv: float = 0.11,
    max_hr_cv: float = 0.055,
    skip_start_sec: float = 240.0,
    skip_end_sec: float = 90.0,
) -> tuple[float, float, float, float] | None:
    """Find the cleanest steady-state running block of length `win_sec` via O(N) sliding window.

    Excludes warm-up HR lag (`skip_start_sec`), cooldown (`skip_end_sec`), walk/stop pauses,
    and high-variability interval transitions (`cv_v > max_v_cv` or `cv_hr > max_hr_cv`).
    Returns (mean_mps, mean_hr, cv_v, actual_span_sec) for the highest-EF steady block, or None.
    """
    m = min(len(times), len(velocities), len(heartrates))
    if m < 60:
        return None
    t0 = times[0] + skip_start_sec
    t_end = times[m - 1] - skip_end_sec
    if (t_end - t0) < win_sec * 0.92:
        return None

    # Slice to active core region [t0, t_end]
    core_t: list[float] = []
    core_v: list[float] = []
    core_hr: list[float] = []
    for i in range(m):
        t = float(times[i])
        if t < t0 or t > t_end:
            continue
        core_t.append(t)
        core_v.append(float(velocities[i] or 0.0))
        core_hr.append(float(heartrates[i] or 0.0))

    k = len(core_t)
    if k < 60:
        return None

    left = 0
    sum_v = 0.0
    sum_v2 = 0.0
    sum_hr = 0.0
    sum_hr2 = 0.0
    valid_cnt = 0
    best: tuple[float, float, float, float, float] | None = None  # (stability_score, mean_v, mean_hr, cv_v, span)

    for right in range(k):
        v = core_v[right]
        hr = core_hr[right]
        if 1.5 <= v <= 7.0 and 95.0 <= hr <= 220.0:
            sum_v += v
            sum_v2 += v * v
            sum_hr += hr
            sum_hr2 += hr * hr
            valid_cnt += 1

        while left < right and (core_t[right] - core_t[left]) > win_sec + 10.0:
            vl = core_v[left]
            hrl = core_hr[left]
            if 1.5 <= vl <= 7.0 and 95.0 <= hrl <= 220.0:
                sum_v -= vl
                sum_v2 -= vl * vl
                sum_hr -= hrl
                sum_hr2 -= hrl * hrl
                valid_cnt -= 1
            left += 1

        span = core_t[right] - core_t[left]
        total_pts = right - left + 1
        if (win_sec - 15.0) <= span <= (win_sec + 15.0) and total_pts >= 60 and valid_cnt >= int(total_pts * 0.88):
            mean_v = sum_v / valid_cnt
            mean_hr = sum_hr / valid_cnt
            if mean_v < 1.65 or mean_hr < 105.0:
                continue
            var_v = max(0.0, (sum_v2 / valid_cnt) - (mean_v * mean_v))
            var_hr = max(0.0, (sum_hr2 / valid_cnt) - (mean_hr * mean_hr))
            cv_v = (var_v ** 0.5) / mean_v
            cv_hr = (var_hr ** 0.5) / mean_hr
            if cv_v <= max_v_cv and cv_hr <= max_hr_cv:
                # Minimize pace & HR instability instead of maximizing EF (eliminates HR-lag selection bias
                # on progressive/short runs where speed rises faster than cardiac kinetics).
                rel_pos = (core_t[left] - t0) / max(1.0, t_end - t0)
                stability_score = -(cv_v + 1.6 * cv_hr) + 0.004 * rel_pos
                if best is None or stability_score > best[0]:
                    best = (stability_score, mean_v, mean_hr, cv_v, span)

    if best is None:
        return None
    return (best[1], best[2], best[3], best[4])


def analyze_run_streams(
    times: list[float],
    velocities: list[float],
    heartrates: list[float],
    cadences: list[float] | None = None,
    athlete: Athlete | None = None,
    planned_workout: PlannedWorkout | None = None,
    distances: list[float] | None = None,
    watch_intervals: list[dict[str, Any]] | None = None,
    altitudes: list[float] | None = None,
    stance_times: list[float] | None = None,
    vertical_oscillations: list[float] | None = None,
    step_lengths: list[float] | None = None,
) -> dict[str, Any]:
    """Compute true intra-run Aerobic Decoupling (Pa:Hr %), peak 6-min speed (m/s),
    cadence-lock detection/filtering, clean steady-state speed/HR blocks, Minetti GAP,
    and speed-controlled biomechanical fatigue drift (GCT / Vertical Ratio).
    """
    out: dict[str, Any] = {}
    n = min(len(times), len(velocities))
    if n < 60:
        return out

    # Use zero-lag 9s centered velocity derived from raw 1 Hz watch distance when available
    # (eliminates Intervals.icu velocity_smooth 10-15s lag while suppressing 1s GPS jitter)
    from engine.stream_metrics import (
        _centered_velocity_stream,
        _derive_raw_velocities,
        compute_biomech_and_grade,
        compute_stream_physiology,
        compute_submax_hrr60,
        detect_cadence_lock_stream,
        evaluate_workout_step_execution,
        minetti_cost_ratio,
    )
    raw_v, has_dist = _derive_raw_velocities(times[:n], velocities[:n], distances)
    eff_v: list[float] = (
        _centered_velocity_stream(times[:n], raw_v, distances, half_window_sec=4.5)
        if has_dist
        else velocities[:n]
    )

    # 0. Multi-evidence Optical PPG Cadence-Lock Detection & Filtering (v2)
    # Uses zero-lag velocity, bi-directional lock-in/unlock transitions, Daniels/intra-run
    # expected-HR residuals, gradual cardiac-drift guard, inter-lock bridging & +-10s dilation.
    m = min(n, len(heartrates))
    filtered_hrs: list[float] = list(heartrates[:m])
    lock_pct = 0.0
    if cadences and m >= 60:
        mc = min(m, len(cadences))
        cl = detect_cadence_lock_stream(
            times[:mc], eff_v[:mc], heartrates[:mc], cadences[:mc], athlete=athlete
        )
        active_cnt = sum(1 for f in cl["active_flags"] if f)
        if active_cnt >= 60:
            lock_pct = float(cl["cadence_lock_pct"])
            out["cadence_lock_pct"] = lock_pct
            out["cadence_lock_algo_v"] = 2
            if cl["lock_events"]:
                out["cadence_lock_events"] = cl["lock_events"]
            if lock_pct >= 5.0:
                # Mask verified cadence-locked & cold-start artifact seconds out of HR stream
                locked_mask = cl["locked_mask"]
                for i in range(mc):
                    if locked_mask[i]:
                        filtered_hrs[i] = 0.0
            if cl["cadence_locked"]:
                out["cadence_locked"] = 1.0
            if cl["clean_avg_hr"] is not None:
                out["clean_avg_hr"] = cl["clean_avg_hr"]

    # 1. Sliding-window peak 6-minute (360s) average velocity (m/s)
    best_6m = 0.0
    left = 0
    vel_sum = 0.0
    count = 0
    for right in range(n):
        v = float(eff_v[right] or 0.0)
        if 0.5 <= v <= 7.5:
            vel_sum += v
            count += 1
        while left < right and (times[right] - times[left]) > 360.0:
            vl = float(eff_v[left] or 0.0)
            if 0.5 <= vl <= 7.5:
                vel_sum -= vl
                count -= 1
            left += 1
        span = times[right] - times[left]
        if 345.0 <= span <= 375.0 and count >= 120:
            avg_v = vel_sum / count
            if avg_v > best_6m:
                best_6m = avg_v
    if 1.8 <= best_6m <= 6.5:
        out["peak_6min_mps"] = round(best_6m, 3)

    # 2. Intra-run Pa:Hr Aerobic Decoupling (runs >= 25 min, steady pace |Δv|<=8%, Minetti GAP when available)
    total_dur = (times[m - 1] - times[0]) if m >= 2 else 0.0
    if m >= 300 and total_dur >= 1500.0:
        # Build GAP-adjusted velocity for decoupling when altitude + distance are available
        dec_v = list(eff_v[:m])
        if has_dist and distances is not None and altitudes is not None and len(altitudes) >= m:
            lo_g = 0
            for i in range(1, m):
                di = float(distances[i] or 0.0)
                while lo_g < i and (di - float(distances[lo_g] or 0.0)) > 30.0:
                    lo_g += 1
                dd = di - float(distances[lo_g] or 0.0)
                if dd >= 25.0 and altitudes[i] is not None and altitudes[lo_g] is not None:
                    gr = (float(altitudes[i]) - float(altitudes[lo_g])) / dd
                    if -0.35 <= gr <= 0.35 and abs(gr) >= 0.02:
                        dec_v[i] = eff_v[i] * minetti_cost_ratio(gr)
        t_start = times[0] + 600.0  # exclude 10m warmup
        t_mid = t_start + (times[m - 1] - t_start) / 2.0
        v1, hr1, v2, hr2 = [], [], [], []
        for i in range(m):
            t = times[i]
            if t < t_start:
                continue
            v = float(dec_v[i] or 0.0)
            hr = float(filtered_hrs[i] or 0.0)
            if 1.2 <= v <= 7.0 and 90.0 <= hr <= 220.0:
                if t <= t_mid:
                    v1.append(v)
                    hr1.append(hr)
                else:
                    v2.append(v)
                    hr2.append(hr)
        if len(v1) >= 60 and len(v2) >= 60:
            mv1 = sum(v1) / len(v1)
            mv2 = sum(v2) / len(v2)
            # Only report aerobic decoupling on reasonably steady runs (reject major pace shifts > 11%)
            if mv1 > 0.5 and abs(mv2 - mv1) / mv1 <= 0.11:
                ef1 = mv1 / (sum(hr1) / len(hr1))
                ef2 = mv2 / (sum(hr2) / len(hr2))
                if ef1 > 0:
                    decoupling = ((ef1 - ef2) / ef1) * 100.0
                    if -15.0 <= decoupling <= 30.0:
                        out["decoupling_pct"] = round(decoupling, 2)

    # 3. Clean intra-run steady-state block for submaximal VDOT calibration (WU/CD/rest/cadence-lock-free!)
    if m >= 180 and total_dur >= 900.0 and not (out.get("cadence_locked") and lock_pct >= 55.0):
        steady = None
        if total_dur >= 1440.0:
            steady = _find_best_steady_block(
                times, eff_v, filtered_hrs, win_sec=720.0, max_v_cv=0.11, max_hr_cv=0.055,
                skip_start_sec=240.0, skip_end_sec=90.0,
            )
        if steady is None:
            steady = _find_best_steady_block(
                times, eff_v, filtered_hrs, win_sec=480.0, max_v_cv=0.10, max_hr_cv=0.050,
                skip_start_sec=180.0 if total_dur < 1440.0 else 240.0, skip_end_sec=60.0,
            )
        if steady is not None:
            out["steady_mps"] = round(steady[0], 3)
            out["steady_hr"] = round(steady[1], 1)
            out["steady_cv_v"] = round(steady[2], 3)
            out["steady_dur_sec"] = round(steady[3], 0)
        else:
            # Interval/threshold workout fallback: extract cleanest 5-min constant work block
            steady5 = _find_best_steady_block(
                times, eff_v, filtered_hrs, win_sec=300.0, max_v_cv=0.09, max_hr_cv=0.045,
                skip_start_sec=240.0, skip_end_sec=60.0,
            )
            if steady5 is not None:
                out["steady5_mps"] = round(steady5[0], 3)
                out["steady5_hr"] = round(steady5[1], 1)
                out["steady5_cv_v"] = round(steady5[2], 3)
                out["steady5_dur_sec"] = round(steady5[3], 0)

    # 4. Second-by-second TRIMP, 30s Normalized GAP Speed & 5-zone HR Time-in-Zone
    if athlete is not None:
        out.update(
            compute_stream_physiology(
                times,
                velocities,
                filtered_hrs,
                athlete,
                distances=distances,
                altitudes=altitudes,
                cadence_locked=bool(out.get("cadence_locked")),
            )
        )

    # 4b. Minetti grade/eccentric downhill metrics & speed-controlled GCT/VR fatigue drift
    out.update(
        compute_biomech_and_grade(
            times,
            velocities,
            distances=distances,
            altitudes=altitudes,
            stance_times=stance_times,
            vertical_oscillations=vertical_oscillations,
            step_lengths=step_lengths,
        )
    )

    # 4c. Passive Lamberts HRR60 logging after verified work->recovery intervals (>=60s + speed drop)
    out.update(
        compute_submax_hrr60(times, filtered_hrs, watch_intervals=watch_intervals, velocities=eff_v)
    )

    # 5. Step-by-step PlannedWorkout execution alignment (sub-paces, time-in-target & per-block HR)
    if planned_workout is not None and planned_workout.steps:
        out.update(
            evaluate_workout_step_execution(
                planned_workout,
                times,
                velocities,
                filtered_hrs,
                distances=distances,
                watch_intervals=watch_intervals,
            )
        )

    return out


class IntervalsClient:
    def __init__(self, db: Database):
        self.db = db
        self.session = requests.Session()
        retry = Retry(
            total=3,
            backoff_factor=0.6,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset({"GET", "POST", "PUT", "DELETE"}),
            respect_retry_after_header=True,
        )
        adapter = HTTPAdapter(max_retries=retry)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)

    def is_configured(self, athlete: Athlete) -> bool:
        return bool(athlete.intervals_athlete_id and athlete.intervals_api_key)

    def _auth(self, athlete: Athlete) -> tuple[str, str]:
        return ("API_KEY", athlete.intervals_api_key)

    def _cleanup_stale_events(
        self,
        athlete: Athlete,
        oldest: date,
        newest: date,
        desired_external_ids: set[str],
    ) -> int:
        """Delete outdated future runcoach-* events in Intervals.icu that are no longer planned."""
        prefix = f"runcoach-{athlete.athlete_id}-"
        deleted = 0
        try:
            list_url = f"{INTERVALS_API_BASE}/athlete/{athlete.intervals_athlete_id}/events"
            resp = self.session.get(
                list_url,
                auth=self._auth(athlete),
                params={
                    "oldest": oldest.isoformat(),
                    "newest": newest.isoformat(),
                    "category": "WORKOUT",
                },
                timeout=15,
            )
            resp.raise_for_status()
            existing_events = resp.json() or []
            for ev in existing_events:
                if not isinstance(ev, dict):
                    continue
                ext_id = str(ev.get("external_id") or "")
                ev_id = ev.get("id")
                if ev_id and ext_id.startswith(prefix) and ext_id not in desired_external_ids:
                    try:
                        del_url = f"{INTERVALS_API_BASE}/athlete/{athlete.intervals_athlete_id}/events/{ev_id}"
                        del_resp = self.session.delete(del_url, auth=self._auth(athlete), timeout=12)
                        if del_resp.status_code in (200, 204, 404):
                            deleted += 1
                    except Exception as del_exc:
                        logger.warning("Intervals.icu delete event %s failed: %s", ev_id, del_exc)
        except Exception as exc:
            logger.warning("Intervals.icu stale event cleanup failed for %s: %s", athlete.athlete_id, exc)
        return deleted

    def push_planned_workouts(
        self, athlete: Athlete, workouts: list[PlannedWorkout]
    ) -> int:
        """Upsert structured workouts to Intervals.icu calendar (auto-syncs to Garmin/Watch)."""
        if not self.is_configured(athlete):
            return 0
        if athlete.shadow_mode:
            self.db.log_sync(
                "watch_push",
                "skipped",
                "Shadow-modus actief: workouts niet naar horloge gepusht.",
                athlete.athlete_id,
            )
            return 0

        planned_workouts: list[PlannedWorkout] = []
        payload = []
        desired_external_ids: set[str] = set()
        for w in workouts:
            if w.status != "planned":
                continue
            planned_workouts.append(w)
            is_weekend = w.scheduled_date.weekday() >= 5
            start_hour = (
                athlete.preferences.weekend_workout_hour
                if is_weekend
                else athlete.preferences.preferred_workout_hour
            )
            ext_id = f"runcoach-{athlete.athlete_id}-{w.scheduled_date.isoformat()}"
            desired_external_ids.add(ext_id)
            payload.append(
                {
                    "category": "WORKOUT",
                    "type": "Run",
                    "target": "HR" if athlete.preferences.intensity_mode == "hr_zone" else "PACE",
                    "start_date_local": f"{w.scheduled_date.isoformat()}T{int(start_hour):02d}:00:00",
                    "name": f"RunCoach: {w.title}",
                    "description": workout_to_intervals_description(w),
                    "external_id": ext_id,
                    "moving_time": w.total_duration_sec,
                    "distance": w.estimated_distance_m,
                }
            )

        today = date.today()
        if planned_workouts:
            window_start = min(today, min(w.scheduled_date for w in planned_workouts))
            window_end = max(max(w.scheduled_date for w in planned_workouts), today + timedelta(days=14))
        else:
            window_start = today
            window_end = today + timedelta(days=14)

        self._cleanup_stale_events(athlete, window_start, window_end, desired_external_ids)

        if not payload:
            return 0

        url = f"{INTERVALS_API_BASE}/athlete/{athlete.intervals_athlete_id}/events/bulk"
        resp = self.session.post(
            url,
            auth=self._auth(athlete),
            params={"upsert": "true"},
            json=payload,
            timeout=20,
        )
        resp.raise_for_status()
        created = resp.json() if resp.content else []
        for idx, item in enumerate(created):
            if idx < len(planned_workouts) and isinstance(item, dict) and item.get("id"):
                self.db.set_workout_external_sync_id(
                    planned_workouts[idx].workout_id, str(item["id"])
                )

        self.db.log_sync(
            "watch_push",
            "ok",
            f"{len(payload)} workouts gesynct naar Intervals.icu (Garmin/Watch).",
            athlete.athlete_id,
        )
        return len(payload)

    def pull_activities(self, athlete: Athlete, days_back: int = 180) -> list[Activity]:
        """Pull completed activities directly from Intervals.icu (Apple Health / Garmin / etc.).

        Works in shadow_mode too (read-only) so athletes can test with full Apple Watch data
        via Intervals Companion without pushing workouts to his watch.
        """
        if not self.is_configured(athlete):
            return []

        oldest_date = date.today() - timedelta(days=days_back)
        oldest = oldest_date.isoformat()
        newest = date.today().isoformat()
        url = f"{INTERVALS_API_BASE}/athlete/{athlete.intervals_athlete_id}/activities"
        resp = self.session.get(
            url,
            auth=self._auth(athlete),
            params={"oldest": oldest, "newest": newest},
            timeout=25,
        )
        resp.raise_for_status()
        rows = resp.json() or []

        # Build local stream-metrics cache so we don't re-fetch /streams.json for already-analyzed runs
        # Auto-refresh runs that were previously analyzed by the legacy v1 cadence-lock detector.
        cached_streams_by_ext: dict[str, dict] = {}
        for ex in self.db.list_activities(athlete.athlete_id, since=oldest_date - timedelta(days=2)):
            if ex.source == "intervals" and ex.external_id and isinstance(ex.raw_json, dict):
                if any(k in ex.raw_json for k in _CACHED_STREAM_KEYS):
                    if "cadence_lock_pct" not in ex.raw_json or ex.raw_json.get("cadence_lock_algo_v") == 2:
                        cached_streams_by_ext[ex.external_id] = ex.raw_json

        newly_added: list[Activity] = []
        for raw in rows:
            if not isinstance(raw, dict):
                continue
            # Skip Strava-scrubbed stub rows that lack distance & duration
            dist = float(raw.get("distance") or 0.0)
            moving = int(raw.get("moving_time") or raw.get("elapsed_time") or 0)
            if moving <= 0:
                continue

            ext_id = str(raw.get("id") or "")
            start_str = raw.get("start_date_local") or raw.get("start_date")
            if not ext_id or not start_str:
                continue
            try:
                start_dt = datetime.fromisoformat(start_str.replace("Z", "+00:00")).replace(tzinfo=None)
            except ValueError:
                continue

            raw_type = str(raw.get("type") or "Run")
            sport_map = {
                "Run": "Run",
                "VirtualRun": "VirtualRun",
                "TrailRun": "TrailRun",
                "Walk": "Walk",
                "Hike": "Walk",
                "Ride": "Ride",
                "VirtualRide": "VirtualRide",
                "Swim": "Swim",
            }
            sport = sport_map.get(raw_type, raw_type)
            # Sanity guard: a "Run" >= 15 min slower than 12:00/km (<1.39 m/s) is a walk mislogged as Run
            if sport.lower() in ("run", "trailrun", "virtualrun") and moving >= 900 and dist > 0 and (dist / moving) < 1.39:
                sport = "Walk"

            avg_hr = raw.get("average_heartrate")
            max_hr = raw.get("max_heartrate")
            elev = raw.get("total_elevation_gain") or 0.0
            cadence = raw.get("average_cadence")
            rpe = raw.get("icu_rpe") or raw.get("perceived_exertion")

            raw_payload = dict(raw)
            if raw.get("average_weather_temp") is not None:
                try:
                    raw_payload["average_weather_temp"] = float(raw["average_weather_temp"])
                except (TypeError, ValueError):
                    pass

            act = Activity(
                activity_id=f"intervals-{athlete.athlete_id}-{ext_id}",
                athlete_id=athlete.athlete_id,
                source="intervals",
                external_id=ext_id,
                start_time=start_dt,
                sport_type=sport,
                distance_m=dist,
                moving_time_sec=moving,
                elapsed_time_sec=int(raw.get("elapsed_time") or moving),
                avg_hr=float(avg_hr) if avg_hr else None,
                max_hr=float(max_hr) if max_hr else None,
                elevation_gain_m=float(elev),
                avg_cadence=float(cadence) * 2.0 if (cadence and float(cadence) < 120 and "run" in sport.lower()) else (float(cadence) if cadence else None),
                perceived_effort=int(rpe) if rpe else None,
                name=str(raw.get("name") or sport),
                raw_json=raw_payload,
            )
            # Enrich recent runs with second-by-second streams (decoupling, steady-state, TRIMP, NGP, step adherence)
            if sport.lower() in ("run", "trailrun", "virtualrun") and moving >= 900:
                cached = cached_streams_by_ext.get(ext_id)
                if cached is not None:
                    for k in _CACHED_STREAM_KEYS:
                        if k in cached:
                            act.raw_json[k] = cached[k]
                else:
                    planned_w = self.db.get_workout_for_date(athlete.athlete_id, act.run_date)
                    stream_metrics = self.pull_activity_streams(athlete, ext_id, planned_workout=planned_w)
                    if stream_metrics:
                        act.raw_json.update(stream_metrics)
                    act.raw_json["_streams_checked"] = True
                # Enrich missing weather (e.g. Apple Watch / Intervals Companion) via Open-Meteo Archive
                if (
                    act.raw_json.get("average_weather_temp") is None
                    and athlete.weather_lat
                    and athlete.weather_lon
                    and (date.today() - act.run_date).days <= 365
                ):
                    from integrations.weather import fetch_historical_weather

                    hist_t, hist_dew = fetch_historical_weather(
                        athlete.weather_lat, athlete.weather_lon, act.start_time
                    )
                    if hist_t is not None:
                        act.raw_json["average_weather_temp"] = hist_t
                    if hist_dew is not None:
                        act.raw_json["average_weather_dewpoint"] = hist_dew
            compute_activity_loads(act, athlete)
            if self.db.upsert_activity(act):
                newly_added.append(act)

        self.db.log_sync(
            "intervals",
            "ok",
            f"Intervals.icu activiteiten-sync: {len(newly_added)} nieuwe activiteiten.",
            athlete.athlete_id,
        )
        return newly_added

    def pull_activity_streams(
        self,
        athlete: Athlete,
        external_activity_id: str,
        planned_workout: PlannedWorkout | None = None,
    ) -> dict[str, Any]:
        """Fetch raw distance/time/velocity/heartrate/cadence streams & FIT laps from Intervals.icu."""
        if not self.is_configured(athlete) or not external_activity_id:
            return {}
        url = f"{INTERVALS_API_BASE}/activity/{external_activity_id}/streams.json"
        try:
            resp = self.session.get(
                url,
                auth=self._auth(athlete),
                params={
                    "types": "time,distance,fixed_altitude,velocity_smooth,heartrate,cadence,stance_time,vertical_oscillation,step_length"
                },
                timeout=12,
            )
            if resp.status_code != 200:
                return {}
            data = resp.json()
        except Exception:
            return {}

        streams: dict[str, list[float]] = {}
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and item.get("type") and item.get("data"):
                    streams[item["type"]] = item["data"]
        elif isinstance(data, dict):
            streams = data

        times = streams.get("time") or []
        vels = streams.get("velocity_smooth") or []
        dists = streams.get("distance") or None
        alts = streams.get("fixed_altitude") or None
        hrs = streams.get("heartrate") or []
        cads = streams.get("cadence") or None
        gcts = streams.get("stance_time") or None
        vos = streams.get("vertical_oscillation") or None
        sls = streams.get("step_length") or None
        if not times or (not vels and not dists):
            return {}
        if not vels:
            vels = [0.0] * len(times)

        watch_ivs: list[dict[str, Any]] | None = None
        if planned_workout is not None and planned_workout.steps:
            try:
                iv_url = f"{INTERVALS_API_BASE}/activity/{external_activity_id}/intervals"
                iv_resp = self.session.get(iv_url, auth=self._auth(athlete), timeout=8)
                if iv_resp.status_code == 200:
                    iv_json = iv_resp.json() or {}
                    raw_ivs = iv_json.get("icu_intervals")
                    if isinstance(raw_ivs, list) and raw_ivs:
                        watch_ivs = raw_ivs
            except Exception:
                watch_ivs = None

        return analyze_run_streams(
            times,
            vels,
            hrs,
            cadences=cads,
            athlete=athlete,
            planned_workout=planned_workout,
            distances=dists,
            watch_intervals=watch_ivs,
            altitudes=alts,
            stance_times=gcts,
            vertical_oscillations=vos,
            step_lengths=sls,
        )

    def pull_wellness(self, athlete: Athlete, days: int | None = None) -> int:
        """Pull resting HR, HRV (rMSSD + Apple Watch SDNN), sleep, respiration, SpO2, steps & weight."""
        if not self.is_configured(athlete):
            return 0
        if days is None:
            # Pull full 180-day history on initial sync, then 14-day rolling window
            days = 180 if self.db.count_wellness(athlete.athlete_id) < 30 else 14
        oldest = (date.today() - timedelta(days=days)).isoformat()
        newest = date.today().isoformat()
        url = f"{INTERVALS_API_BASE}/athlete/{athlete.intervals_athlete_id}/wellness"
        resp = self.session.get(
            url,
            auth=self._auth(athlete),
            params={"oldest": oldest, "newest": newest},
            timeout=25,
        )
        resp.raise_for_status()
        rows = resp.json() or []
        updated = 0
        recent_cutoff = date.today() - timedelta(days=7)

        for row in rows:
            if not isinstance(row, dict):
                continue
            d_str = row.get("id")
            if not d_str:
                continue
            try:
                w_date = date.fromisoformat(d_str)
            except ValueError:
                continue

            rhr = row.get("restingHR")
            raw_hrv = row.get("hrv")
            raw_sdnn = row.get("hrvSDNN")
            hrv_val: float | None = None
            hrv_type = ""
            if raw_hrv is not None and float(raw_hrv) > 0:
                hrv_val = float(raw_hrv)
                hrv_type = "rMSSD"
            elif raw_sdnn is not None and float(raw_sdnn) > 0:
                hrv_val = float(raw_sdnn)
                hrv_type = "SDNN"

            sleep_sec = row.get("sleepSecs")
            resp_rpm = row.get("respiration")
            spo2 = row.get("spO2")
            steps = row.get("steps")
            weight = row.get("weight")
            vo2 = row.get("vo2max")

            if all(v is None for v in (rhr, hrv_val, sleep_sec, resp_rpm, spo2, steps, weight, vo2)):
                continue

            w_day = WellnessDay(
                wellness_date=w_date,
                athlete_id=athlete.athlete_id,
                resting_hr=float(rhr) if (rhr is not None and float(rhr) > 25) else None,
                hrv_ms=hrv_val,
                hrv_type=hrv_type,
                sleep_secs=int(sleep_sec) if (sleep_sec is not None and int(sleep_sec) > 0) else None,
                respiration_rpm=float(resp_rpm) if (resp_rpm is not None and float(resp_rpm) > 4) else None,
                spo2_pct=float(spo2) if (spo2 is not None and float(spo2) > 70) else None,
                steps=int(steps) if (steps is not None and int(steps) > 0) else None,
                weight_kg=float(weight) if (weight is not None and float(weight) > 25) else None,
                vo2max=float(vo2) if (vo2 is not None and float(vo2) > 15) else None,
                source="intervals",
            )
            self.db.upsert_wellness_day(w_day)
            updated += 1

            # Also keep recent ReadinessCheckin enriched without overwriting manual check-ins
            if w_date >= recent_cutoff and (w_day.resting_hr or w_day.hrv_ms or w_day.sleep_secs):
                existing = self.db.get_latest_readiness(athlete.athlete_id, w_date, max_age_days=0)
                if existing and "Auto wellness sync" not in (existing.note or ""):
                    continue
                sleep_q = 4
                if w_day.sleep_secs:
                    hrs = w_day.sleep_secs / 3600.0
                    sleep_q = 5 if hrs >= 7.5 else (4 if hrs >= 6.5 else (3 if hrs >= 5.5 else 2))
                checkin = ReadinessCheckin(
                    checkin_date=w_date,
                    athlete_id=athlete.athlete_id,
                    energy=existing.energy if existing else 4,
                    soreness=existing.soreness if existing else 0,
                    sleep_quality=sleep_q,
                    sick=existing.sick if existing else False,
                    resting_hr=int(round(w_day.resting_hr)) if w_day.resting_hr else None,
                    hrv_ms=w_day.hrv_ms,
                    note="Auto wellness sync (Intervals.icu)",
                )
                self.db.upsert_readiness(checkin)

        self.db.log_sync(
            "intervals",
            "ok",
            f"Intervals.icu wellness-sync: {updated} dagen (HRV/RHR/slaap/stappen).",
            athlete.athlete_id,
        )
        return updated
