"""Intervals.icu sync: activities (+ 1 Hz streams) and daily wellness (HRV / RHR / sleep)."""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any

import httpx

from models import Activity, Athlete, RUN_SPORTS, WellnessDay

log = logging.getLogger("runcoach.intervals")
API = "https://intervals.icu/api/v1"
STREAM_TYPES = "time,heartrate,velocity_smooth,distance,altitude,cadence"


def _sport(t: str) -> str:
    t = (t or "").strip()
    mapping = {"Run": "Run", "TrailRun": "TrailRun", "VirtualRun": "VirtualRun", "Treadmill": "Treadmill"}
    return mapping.get(t, t or "Other")


class IntervalsClient:
    def __init__(self, timeout: float = 30.0):
        self.timeout = timeout

    @staticmethod
    def is_configured(athlete: Athlete | None) -> bool:
        return bool(athlete and athlete.intervals_athlete_id and athlete.intervals_api_key)

    def _client(self, athlete: Athlete) -> httpx.Client:
        return httpx.Client(auth=("API_KEY", athlete.intervals_api_key), timeout=self.timeout)

    def fetch_activities(self, athlete: Athlete, oldest: date, newest: date) -> list[dict[str, Any]]:
        with self._client(athlete) as c:
            r = c.get(
                f"{API}/athlete/{athlete.intervals_athlete_id}/activities",
                params={"oldest": oldest.isoformat(), "newest": newest.isoformat()},
            )
            r.raise_for_status()
            return r.json()

    def fetch_streams(self, athlete: Athlete, activity_id: str) -> dict[str, list]:
        with self._client(athlete) as c:
            r = c.get(f"{API}/activity/{activity_id}/streams.json", params={"types": STREAM_TYPES})
            if r.status_code != 200:
                return {}
            out: dict[str, list] = {}
            for s in r.json() or []:
                if isinstance(s, dict) and s.get("type") and isinstance(s.get("data"), list):
                    out[s["type"]] = s["data"]
            return out

    def fetch_wellness(self, athlete: Athlete, oldest: date, newest: date) -> list[dict[str, Any]]:
        with self._client(athlete) as c:
            r = c.get(
                f"{API}/athlete/{athlete.intervals_athlete_id}/wellness",
                params={"oldest": oldest.isoformat(), "newest": newest.isoformat()},
            )
            r.raise_for_status()
            return r.json()

    @staticmethod
    def to_activity(athlete: Athlete, a: dict[str, Any]) -> Activity | None:
        if a.get("_note") or not a.get("start_date_local"):
            # Strava-sourced activities are stubs in the Intervals.icu API (Strava ToS)
            return None
        ext_id = str(a["id"])
        rpe = a.get("icu_rpe") or a.get("perceived_exertion")
        raw = {
            k: a.get(k)
            for k in ("icu_variability_index", "average_weather_temp", "icu_training_load", "type", "icu_intervals")
            if a.get(k) is not None
        }
        return Activity(
            activity_id=f"{athlete.athlete_id}-icu-{ext_id}",
            athlete_id=athlete.athlete_id,
            source="intervals",
            external_id=ext_id,
            start_time=datetime.fromisoformat(a["start_date_local"]),
            sport_type=_sport(a.get("type", "")),
            distance_m=float(a.get("distance") or 0.0),
            moving_time_sec=int(a.get("moving_time") or a.get("elapsed_time") or 0),
            elapsed_time_sec=int(a.get("elapsed_time") or a.get("moving_time") or 0),
            avg_hr=a.get("average_heartrate"),
            max_hr=a.get("max_heartrate"),
            elevation_gain_m=float(a.get("total_elevation_gain") or 0.0),
            avg_cadence=(float(a["average_cadence"]) * (2 if float(a["average_cadence"]) < 120 else 1))
            if a.get("average_cadence")
            else None,
            perceived_effort=int(round(float(rpe))) if rpe else None,
            name=a.get("name") or "",
            raw_json=raw,
        )

    @staticmethod
    def to_wellness(athlete: Athlete, w: dict[str, Any]) -> WellnessDay | None:
        try:
            d = date.fromisoformat(str(w["id"])[:10])
        except Exception:
            return None
        hrv, hrv_type = w.get("hrv"), "rMSSD"
        if not hrv and w.get("hrvSDNN"):
            hrv, hrv_type = w.get("hrvSDNN"), "SDNN"
        return WellnessDay(
            wellness_date=d,
            athlete_id=athlete.athlete_id,
            resting_hr=w.get("restingHR"),
            hrv_ms=hrv,
            hrv_type=hrv_type if hrv else "",
            sleep_secs=w.get("sleepSecs"),
            respiration_rpm=w.get("respiration"),
            spo2_pct=w.get("spO2"),
            steps=w.get("steps"),
            weight_kg=w.get("weight"),
            vo2max=w.get("vo2max"),
            source="intervals",
        )


def is_run(a: Activity) -> bool:
    return a.sport_type.lower() in RUN_SPORTS


def default_window(days: int = 180) -> tuple[date, date]:
    today = date.today()
    return today - timedelta(days=days), today
