"""Strava OAuth + activity sync (optional; Intervals.icu is the primary data source)."""

from __future__ import annotations

import time
from datetime import date, datetime, timezone
from typing import Any
from urllib.parse import urlencode

import httpx

from models import Activity, Athlete

AUTH_URL = "https://www.strava.com/oauth/authorize"
TOKEN_URL = "https://www.strava.com/oauth/token"
API = "https://www.strava.com/api/v3"
STREAM_KEYS = "time,heartrate,velocity_smooth,distance,altitude,cadence"


class StravaClient:
    def __init__(self, settings, db):
        self.settings = settings
        self.db = db

    @property
    def configured(self) -> bool:
        return bool(self.settings.strava_client_id and self.settings.strava_client_secret)

    def authorize_url(self, athlete_id: str, state: str) -> str:
        q = {
            "client_id": self.settings.strava_client_id,
            "redirect_uri": f"{self.settings.public_base_url}/auth/strava/callback",
            "response_type": "code",
            "approval_prompt": "auto",
            "scope": "read,activity:read_all",
            "state": state,
        }
        return f"{AUTH_URL}?{urlencode(q)}"

    def exchange_code(self, athlete_id: str, code: str) -> None:
        r = httpx.post(
            TOKEN_URL,
            data={
                "client_id": self.settings.strava_client_id,
                "client_secret": self.settings.strava_client_secret,
                "code": code,
                "grant_type": "authorization_code",
            },
            timeout=20,
        )
        r.raise_for_status()
        tok = r.json()
        self.db.set_token(athlete_id, "strava", {k: tok.get(k) for k in ("access_token", "refresh_token", "expires_at")})

    def is_linked(self, athlete_id: str) -> bool:
        return self.db.get_token(athlete_id, "strava") is not None

    def _access_token(self, athlete_id: str) -> str | None:
        tok = self.db.get_token(athlete_id, "strava")
        if not tok:
            return None
        if int(tok.get("expires_at") or 0) - 120 < time.time():
            r = httpx.post(
                TOKEN_URL,
                data={
                    "client_id": self.settings.strava_client_id,
                    "client_secret": self.settings.strava_client_secret,
                    "refresh_token": tok["refresh_token"],
                    "grant_type": "refresh_token",
                },
                timeout=20,
            )
            r.raise_for_status()
            new = r.json()
            tok = {k: new.get(k) for k in ("access_token", "refresh_token", "expires_at")}
            self.db.set_token(athlete_id, "strava", tok)
        return tok["access_token"]

    def fetch_activities(self, athlete_id: str, after: date) -> list[dict[str, Any]]:
        token = self._access_token(athlete_id)
        if not token:
            return []
        after_ts = int(datetime(after.year, after.month, after.day, tzinfo=timezone.utc).timestamp())
        out: list[dict[str, Any]] = []
        with httpx.Client(headers={"Authorization": f"Bearer {token}"}, timeout=30) as c:
            page = 1
            while page <= 10:
                r = c.get(f"{API}/athlete/activities", params={"after": after_ts, "per_page": 100, "page": page})
                r.raise_for_status()
                batch = r.json()
                if not batch:
                    break
                out.extend(batch)
                page += 1
        return out

    def fetch_streams(self, athlete_id: str, activity_id: str) -> dict[str, list]:
        token = self._access_token(athlete_id)
        if not token:
            return {}
        r = httpx.get(
            f"{API}/activities/{activity_id}/streams",
            params={"keys": STREAM_KEYS, "key_by_type": "true"},
            headers={"Authorization": f"Bearer {token}"},
            timeout=30,
        )
        if r.status_code != 200:
            return {}
        return {k: v.get("data", []) for k, v in (r.json() or {}).items() if isinstance(v, dict)}

    @staticmethod
    def to_activity(athlete: Athlete, a: dict[str, Any]) -> Activity:
        ext_id = str(a["id"])
        cad = a.get("average_cadence")
        return Activity(
            activity_id=f"{athlete.athlete_id}-strava-{ext_id}",
            athlete_id=athlete.athlete_id,
            source="strava",
            external_id=ext_id,
            start_time=datetime.fromisoformat(a["start_date_local"].replace("Z", "")),
            sport_type=a.get("sport_type") or a.get("type") or "Other",
            distance_m=float(a.get("distance") or 0.0),
            moving_time_sec=int(a.get("moving_time") or 0),
            elapsed_time_sec=int(a.get("elapsed_time") or 0),
            avg_hr=a.get("average_heartrate"),
            max_hr=a.get("max_heartrate"),
            elevation_gain_m=float(a.get("total_elevation_gain") or 0.0),
            avg_cadence=float(cad) * 2 if cad and float(cad) < 120 else cad,
            perceived_effort=a.get("perceived_exertion"),
            name=a.get("name") or "",
            raw_json={},
        )
