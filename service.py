"""RunCoachService — orchestration glue between DB, integrations and the pure engine."""

from __future__ import annotations

import csv
import io
import logging
import threading
import zipfile
from datetime import date, datetime, timedelta
from typing import Any

import httpx

from config import Settings, get_settings
from db import Database, new_id
from engine.joint_run import align_joint_workout_pair
from engine.metrics import compute_activity_loads, compute_fitness_snapshot
from engine.planner import generate_adaptive_plan
from engine.stream_analysis import analyze_run_streams
from engine.wellness import analyze_wellness
from integrations.intervals import IntervalsClient
from integrations.strava import StravaClient
from models import (
    Activity,
    Athlete,
    FitnessSnapshot,
    PlannedWorkout,
    RUN_SPORTS,
    WeatherDay,
)

log = logging.getLogger("runcoach.service")

STREAM_DAYS = 150  # fetch 1 Hz streams for runs within this window (API-friendly)
FIRST_SYNC_DAYS = 365


def _heat_pace_factor(temp_max: float, humidity: float) -> float:
    """Rough heat/humidity pace slowdown (~0.35%/°C above 15°C, extra when humid). Capped at +12%."""
    if temp_max <= 15:
        return 1.0
    excess = temp_max - 15.0
    f = 1.0 + 0.0035 * excess
    if humidity > 60:
        f += 0.00005 * (humidity - 60) * excess
    return round(min(1.12, f), 3)


def _norm_cadence(c: list[float] | None) -> list[float] | None:
    if not c:
        return None
    vals = sorted(x for x in c if x)
    if vals and vals[len(vals) // 2] < 120:  # strides/min (one foot) -> steps/min
        return [x * 2 if x else x for x in c]
    return c


class RunCoachService:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()
        self.db = Database(self.settings.db_path)
        # Strava app credentials can be saved from the UI -> persisted in kv
        self.settings.strava_client_id = self.db.get_kv("strava_client_id", self.settings.strava_client_id)
        self.settings.strava_client_secret = self.db.get_kv("strava_client_secret", self.settings.strava_client_secret)
        self.intervals = IntervalsClient()
        self.strava = StravaClient(self.settings, self.db)
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    def _lock(self, athlete_id: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(athlete_id, threading.Lock())

    # ------------------------------------------------------------------ users
    def create_athlete_user(
        self,
        username: str,
        password: str,
        name: str,
        sex: str = "male",
        is_admin: bool = False,
        watch_platform: str = "garmin",
        watch_model: str = "",
        hr_max: int = 190,
        hr_rest: int = 55,
    ) -> Athlete:
        aid = username.strip().lower()
        if self.db.get_athlete(aid):
            raise ValueError(f"athlete {aid} exists")
        a = Athlete(
            athlete_id=aid,
            name=name,
            sex=sex,
            watch_platform=watch_platform,
            watch_model=watch_model,
            hr_max=hr_max,
            hr_rest=hr_rest,
            ics_token=new_id(),
        )
        self.db.upsert_athlete(a)
        self.db.create_user(username, password, aid, is_admin=is_admin)
        return a

    def ensure_bootstrap_admin(self) -> None:
        s = self.settings
        if self.db.count_users() == 0 and s.admin_password:
            self.create_athlete_user(s.admin_username, s.admin_password, s.admin_name, is_admin=True)
            log.info("bootstrap admin %s created", s.admin_username)

    # ------------------------------------------------------------------ partner
    def partner_of(self, athlete_id: str) -> Athlete | None:
        return next((a for a in self.db.list_athletes(active_only=True) if a.athlete_id != athlete_id), None)

    # ------------------------------------------------------------------ weather
    def fetch_weather(self, athlete: Athlete, start: date, end: date) -> dict[date, WeatherDay]:
        try:
            r = httpx.get(
                "https://api.open-meteo.com/v1/forecast",
                params={
                    "latitude": athlete.weather_lat,
                    "longitude": athlete.weather_lon,
                    "daily": "temperature_2m_max,temperature_2m_mean,relative_humidity_2m_mean,"
                    "wind_speed_10m_max,precipitation_sum,weather_code",
                    "timezone": "Europe/Amsterdam",
                    "start_date": start.isoformat(),
                    "end_date": min(end, date.today() + timedelta(days=15)).isoformat(),
                },
                timeout=8,
            )
            r.raise_for_status()
            d = r.json()["daily"]
        except Exception as e:
            log.info("weather unavailable: %s", e)
            return {}
        out: dict[date, WeatherDay] = {}
        for i, ds in enumerate(d.get("time", [])):
            try:
                tmax = float(d["temperature_2m_max"][i])
                hum = float(d["relative_humidity_2m_mean"][i] or 0)
                f = _heat_pace_factor(tmax, hum)
                out[date.fromisoformat(ds)] = WeatherDay(
                    forecast_date=date.fromisoformat(ds),
                    temp_max_c=tmax,
                    temp_mean_c=float(d["temperature_2m_mean"][i]),
                    humidity_pct=hum,
                    wind_kmh=float(d["wind_speed_10m_max"][i] or 0),
                    precip_mm=float(d["precipitation_sum"][i] or 0),
                    weather_code=int(d["weather_code"][i] or 0),
                    heat_pace_factor=f,
                    advisory=f"{tmax:.0f}°C max, {hum:.0f}% RV" if f > 1.0 else "",
                )
            except (TypeError, ValueError, KeyError):
                continue
        return out

    # ------------------------------------------------------------------ snapshot
    def get_snapshot(self, athlete_id: str, as_of: date | None = None) -> FitnessSnapshot:
        as_of = as_of or date.today()
        athlete = self.db.get_athlete(athlete_id)
        acts = self.db.list_activities(athlete_id, since=as_of - timedelta(days=400), until=as_of)
        wellness = analyze_wellness(self.db.list_wellness(athlete_id, since=as_of - timedelta(days=90), until=as_of), as_of)
        readiness = self.db.get_latest_readiness(athlete_id, as_of)
        return compute_fitness_snapshot(athlete, acts, as_of, readiness, wellness_summary=wellness)

    # ------------------------------------------------------------------ planning
    def _settle_past_workouts(self, athlete_id: str, as_of: date) -> None:
        run_dates = {
            a.run_date
            for a in self.db.list_activities(athlete_id, since=as_of - timedelta(days=60), until=as_of, running_only=True)
        }
        for w in self.db.list_planned_workouts(athlete_id, start_date=as_of - timedelta(days=60), end_date=as_of - timedelta(days=1)):
            if w.status == "planned":
                w.status = "completed" if w.scheduled_date in run_dates else "missed"
                self.db.upsert_planned_workout(w)

    def recalculate_plan(
        self,
        athlete_id: str,
        as_of: date | None = None,
        fetch_weather: bool = True,
        sync_external_calendar: bool = False,
        push_to_watch: bool = False,
        _align_partner: bool = True,
    ) -> tuple[list[PlannedWorkout], FitnessSnapshot, list[str]]:
        as_of = as_of or date.today()
        with self._lock(athlete_id):
            athlete = self.db.get_athlete(athlete_id)
            if athlete is None:
                raise KeyError(athlete_id)
            week_start = as_of - timedelta(days=as_of.weekday())
            horizon = max(14, (week_start + timedelta(days=20) - as_of).days + 1)
            end = as_of + timedelta(days=horizon - 1)

            self._settle_past_workouts(athlete_id, as_of)
            activities = self.db.list_activities(athlete_id, since=as_of - timedelta(days=400), until=as_of)
            overrides = self.db.list_day_overrides(athlete_id, as_of, end)
            wellness = self.db.list_wellness(athlete_id, since=as_of - timedelta(days=90), until=as_of)
            readiness = self.db.get_latest_readiness(athlete_id, as_of)
            weather = self.fetch_weather(athlete, as_of, end) if fetch_weather else {}

            partner = self.partner_of(athlete_id)
            joint = self.db.list_joint_run_days(as_of, end)
            joint_dates = {d for d, pair in joint.items() if athlete_id in pair}
            joint_is_faster = bool(partner and athlete.vdot > partner.vdot)

            # Keep workouts the athlete already ran today / locked ones
            locked = {w.scheduled_date for w in self.db.list_planned_workouts(athlete_id, as_of, end) if w.locked_by_user}

            planned, snap, notes = generate_adaptive_plan(
                athlete,
                activities,
                as_of,
                horizon_days=horizon,
                overrides=overrides,
                weather_by_date=weather,
                latest_readiness=readiness,
                wellness_days=wellness,
                joint_run_dates=joint_dates or None,
                joint_is_faster=joint_is_faster,
            )
            self.db.delete_future_planned(athlete_id, as_of, keep_locked=True)
            planned = [w for w in planned if w.scheduled_date not in locked]
            for w in planned:
                self.db.upsert_planned_workout(w)
            self.db.upsert_athlete(athlete)  # persist calibration, twin profile, last_optimization

        if _align_partner and partner and joint_dates:
            self._align_joint_days(athlete_id, partner.athlete_id, joint_dates)

        workouts = self.db.list_planned_workouts(athlete_id, as_of, end)
        return workouts, snap, notes

    def _align_joint_days(self, aid: str, pid: str, dates: set[date]) -> None:
        a, b = self.db.get_athlete(aid), self.db.get_athlete(pid)
        if not a or not b:
            return
        for d in sorted(dates):
            wa, wb = self.db.get_planned_workout_on(aid, d), self.db.get_planned_workout_on(pid, d)
            if not wa or not wb:
                continue
            try:
                na, nb = align_joint_workout_pair(a, wa, b, wb)
                self.db.upsert_planned_workout(na)
                self.db.upsert_planned_workout(nb)
            except Exception as e:  # never break planning on the post-processor
                log.warning("joint align %s failed: %s", d, e)

    # ------------------------------------------------------------------ sync
    def _enrich_with_streams(self, athlete: Athlete, act: Activity, streams: dict[str, list]) -> None:
        times, vel, hr = streams.get("time"), streams.get("velocity_smooth"), streams.get("heartrate")
        if not times or not vel:
            return
        hr = hr or [0.0] * len(times)
        planned = self.db.get_planned_workout_on(athlete.athlete_id, act.run_date)
        try:
            extra = analyze_run_streams(
                times=[float(t) for t in times],
                velocities=[float(v or 0) for v in vel],
                heartrates=[float(h or 0) for h in hr],
                cadences=_norm_cadence(streams.get("cadence")),
                athlete=athlete,
                planned_workout=planned,
                distances=streams.get("distance"),
                watch_intervals=act.raw_json.get("icu_intervals"),
                altitudes=streams.get("altitude"),
            )
            act.raw_json.update(extra)
        except Exception as e:
            log.warning("stream analysis failed for %s: %s", act.activity_id, e)

    def _store_activity(self, athlete: Athlete, act: Activity, streams_fn) -> None:
        if act.sport_type.lower() in RUN_SPORTS and (date.today() - act.run_date).days <= STREAM_DAYS:
            try:
                self._enrich_with_streams(athlete, act, streams_fn())
            except Exception as e:
                log.warning("streams fetch failed for %s: %s", act.activity_id, e)
        act.raw_json.pop("icu_intervals", None)
        act = compute_activity_loads(act, athlete)
        self.db.upsert_activity(act)

    def sync_athlete(self, athlete_id: str, full: bool = False) -> dict[str, int]:
        athlete = self.db.get_athlete(athlete_id)
        if not athlete:
            raise KeyError(athlete_id)
        stats = {"activities": 0, "wellness": 0}
        today = date.today()
        latest = self.db.list_activities(athlete_id, since=today - timedelta(days=FIRST_SYNC_DAYS))
        since = today - timedelta(days=FIRST_SYNC_DAYS) if (full or not latest) else latest[-1].run_date - timedelta(days=3)

        if self.intervals.is_configured(athlete):
            for raw in self.intervals.fetch_activities(athlete, since, today):
                act = self.intervals.to_activity(athlete, raw)
                if not act or (self.db.has_activity(athlete_id, "intervals", act.external_id) and not full):
                    continue
                self._store_activity(athlete, act, lambda a=act: self.intervals.fetch_streams(athlete, a.external_id))
                stats["activities"] += 1
            w_since = today - timedelta(days=FIRST_SYNC_DAYS if full else 90)
            for raw in self.intervals.fetch_wellness(athlete, w_since, today):
                w = self.intervals.to_wellness(athlete, raw)
                if w:
                    self.db.upsert_wellness(w)
                    stats["wellness"] += 1

        if self.strava.configured and self.strava.is_linked(athlete_id):
            for raw in self.strava.fetch_activities(athlete_id, since):
                ext = str(raw["id"])
                if self.db.has_activity(athlete_id, "strava", ext) and not full:
                    continue
                act = self.strava.to_activity(athlete, raw)
                if self._is_duplicate(act):
                    continue
                self._store_activity(athlete, act, lambda e=ext: self.strava.fetch_streams(athlete_id, e))
                stats["activities"] += 1

        self.db.set_kv(f"last_sync:{athlete_id}", datetime.now().isoformat(timespec="seconds"))
        return stats

    def _is_duplicate(self, act: Activity) -> bool:
        """Same run from a different source (e.g. Strava + Intervals): start within 3 min, similar duration."""
        for o in self.db.list_activities(act.athlete_id, since=act.run_date, until=act.run_date):
            if o.source != act.source and abs((o.start_time - act.start_time).total_seconds()) < 180 \
                    and abs(o.moving_time_sec - act.moving_time_sec) < 120:
                return True
        return False

    def sync_all(self) -> None:
        for a in self.db.list_athletes(active_only=True):
            try:
                st = self.sync_athlete(a.athlete_id)
                if st["activities"]:
                    self.db.add_notification(a.athlete_id, "Nieuwe activiteiten gesynchroniseerd", f"{st['activities']} nieuw.", kind="run")
                self.recalculate_plan(a.athlete_id)
            except Exception as e:
                log.warning("periodic sync for %s failed: %s", a.athlete_id, e)

    # ------------------------------------------------------------------ Strava archive import
    def import_strava_archive(self, athlete_id: str, data: bytes) -> int:
        """Import activities.csv from a Strava bulk export (.zip) or a bare activities.csv."""
        athlete = self.db.get_athlete(athlete_id)
        if data[:2] == b"PK":
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                name = next((n for n in z.namelist() if n.endswith("activities.csv")), None)
                if not name:
                    raise ValueError("activities.csv niet gevonden in archief")
                text = z.read(name).decode("utf-8-sig")
        else:
            text = data.decode("utf-8-sig")
        rows = list(csv.reader(io.StringIO(text)))
        hdr = rows[0]
        idx = {}
        for i, h in enumerate(hdr):
            idx.setdefault(h.strip(), i)  # first occurrence (Strava duplicates some columns)

        def g(r, k):
            i = idx.get(k)
            return r[i].strip() if i is not None and i < len(r) else ""

        n = 0
        for r in rows[1:]:
            try:
                ext = g(r, "Activity ID")
                if not ext or self.db.has_activity(athlete_id, "strava", ext):
                    continue
                st = datetime.strptime(g(r, "Activity Date"), "%b %d, %Y, %I:%M:%S %p")
                dist_km = float(g(r, "Distance") or 0)
                act = Activity(
                    activity_id=f"{athlete_id}-strava-{ext}",
                    athlete_id=athlete_id,
                    source="strava",
                    external_id=ext,
                    start_time=st,
                    sport_type=(g(r, "Activity Type") or "Other").replace(" ", ""),
                    distance_m=dist_km * 1000.0 if dist_km < 1000 else dist_km,
                    moving_time_sec=int(float(g(r, "Moving Time") or g(r, "Elapsed Time") or 0)),
                    elapsed_time_sec=int(float(g(r, "Elapsed Time") or 0)),
                    avg_hr=float(g(r, "Average Heart Rate")) if g(r, "Average Heart Rate") else None,
                    max_hr=float(g(r, "Max Heart Rate")) if g(r, "Max Heart Rate") else None,
                    elevation_gain_m=float(g(r, "Elevation Gain") or 0),
                    name=g(r, "Activity Name"),
                )
                if self._is_duplicate(act):
                    continue
                self.db.upsert_activity(compute_activity_loads(act, athlete))
                n += 1
            except (ValueError, TypeError):
                continue
        return n

    # ------------------------------------------------------------------ coach chat (optional LLM)
    @staticmethod
    def llm_config() -> dict[str, str]:
        """Coach-chat LLM settings from env. provider: 'anthropic' (native Claude API) or 'openai' (any
        OpenAI-compatible /chat/completions endpoint, e.g. Ollama, vLLM, LiteLLM, OpenRouter)."""
        import os

        provider = os.environ.get("RUNCOACH_LLM_PROVIDER", "").strip().lower()
        url = os.environ.get("RUNCOACH_LLM_URL", "").strip().rstrip("/")
        key = os.environ.get("RUNCOACH_LLM_KEY", "").strip()
        if not provider:
            provider = "anthropic" if ("anthropic.com" in url or key.startswith("sk-ant-")) else ("openai" if url else "")
        if provider == "anthropic" and not url:
            url = "https://api.anthropic.com"
        return {
            "provider": provider,
            "url": url,
            "key": key,
            "model": os.environ.get("RUNCOACH_LLM_MODEL", "").strip()
            or ("claude-sonnet-5-5" if provider == "anthropic" else ""),
            "max_tokens": os.environ.get("RUNCOACH_LLM_MAX_TOKENS", "1024"),
        }

    def _coach_context(self, athlete_id: str) -> str:
        athlete = self.db.get_athlete(athlete_id)
        snap = self.get_snapshot(athlete_id)
        upcoming = self.db.list_planned_workouts(athlete_id, date.today(), date.today() + timedelta(days=7))
        return (
            f"Atleet {athlete.name}, VDOT {athlete.vdot:.1f}, CTL {snap.ctl:.0f}, ATL {snap.atl:.0f}, "
            f"ACWR {snap.acwr:.2f} ({snap.risk_band}). Komende week: "
            + "; ".join(f"{w.scheduled_date:%a %d-%m} {w.title} {w.total_duration_sec // 60}min" for w in upcoming)
        )

    def coach_reply(self, athlete_id: str, message: str) -> str:
        cfg = self.llm_config()
        if not cfg["provider"] or (cfg["provider"] == "anthropic" and not cfg["key"]):
            return ("De coach-chat is nog niet gekoppeld aan een taalmodel op deze server. "
                    "Zie docs/BACKEND.md \u2192 'Coach chat (LLM)' voor de instellingen.")
        system = ("Je bent een nuchtere Nederlandse hardloopcoach. Antwoord kort en concreet. "
                  "Context: " + self._coach_context(athlete_id))
        turns: list[dict[str, str]] = []
        for m in self.db.list_coach_messages(athlete_id, limit=12):
            role = "assistant" if m["role"] == "assistant" else "user"
            if turns and turns[-1]["role"] == role:  # Claude requires strictly alternating turns
                turns[-1]["content"] += "\n\n" + m["content"]
            else:
                turns.append({"role": role, "content": m["content"]})
        while turns and turns[0]["role"] != "user":
            turns.pop(0)
        if turns and turns[-1]["role"] == "user":
            turns[-1]["content"] += "\n\n" + message
        else:
            turns.append({"role": "user", "content": message})
        max_tokens = int(cfg["max_tokens"] or 1024)

        if cfg["provider"] == "anthropic":
            r = httpx.post(
                f"{cfg['url']}/v1/messages",
                headers={"x-api-key": cfg["key"], "anthropic-version": "2023-06-01", "content-type": "application/json"},
                json={"model": cfg["model"], "max_tokens": max_tokens, "system": system, "messages": turns},
                timeout=90,
            )
            if r.status_code >= 400:
                raise RuntimeError(f"Claude API {r.status_code}: {r.text[:300]}")
            return "".join(b.get("text", "") for b in r.json().get("content", []) if b.get("type") == "text").strip()

        headers = {"Authorization": f"Bearer {cfg['key']}"} if cfg["key"] else {}
        r = httpx.post(
            f"{cfg['url']}/chat/completions",
            json={"model": cfg["model"], "max_tokens": max_tokens,
                  "messages": [{"role": "system", "content": system}] + turns},
            headers=headers,
            timeout=90,
        )
        if r.status_code >= 400:
            raise RuntimeError(f"LLM API {r.status_code}: {r.text[:300]}")
        return r.json()["choices"][0]["message"]["content"]


def as_dict(obj: Any) -> Any:
    import dataclasses

    return dataclasses.asdict(obj) if dataclasses.is_dataclass(obj) else obj
