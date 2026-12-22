"""Domain models for RunCoach."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any


WEEKDAY_CODES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
RUN_SPORTS = frozenset({"run", "trailrun", "virtualrun", "treadmill"})
WEEKDAY_NL = {
    "mon": "maandag",
    "tue": "dinsdag",
    "wed": "woensdag",
    "thu": "donderdag",
    "fri": "vrijdag",
    "sat": "zaterdag",
    "sun": "zondag",
}
WEEKDAY_SHORT_NL = {
    "mon": "ma",
    "tue": "di",
    "wed": "wo",
    "thu": "do",
    "fri": "vr",
    "sat": "za",
    "sun": "zo",
}


@dataclass
class HeartRateZones:
    """5-zone physiological heart-rate model (bpm boundaries)."""

    z1_max: int  # Recovery ceiling
    z2_max: int  # Aerobic / Easy ceiling
    z3_max: int  # Steady / Marathon / Aerobic Tempo ceiling
    z4_max: int  # Lactate Threshold ceiling
    z5_max: int  # Max HR

    def bounds(self, zone: int) -> tuple[int, int]:
        if zone == 1:
            return (max(90, self.z1_max - 20), self.z1_max)
        if zone == 2:
            return (self.z1_max + 1, self.z2_max)
        if zone == 3:
            return (self.z2_max + 1, self.z3_max)
        if zone == 4:
            return (self.z3_max + 1, self.z4_max)
        return (self.z4_max + 1, self.z5_max)

    def to_dict(self) -> dict[str, Any]:
        return {
            "z1": list(self.bounds(1)),
            "z2": list(self.bounds(2)),
            "z3": list(self.bounds(3)),
            "z4": list(self.bounds(4)),
            "z5": list(self.bounds(5)),
        }


@dataclass
class PaceZones:
    """Training pace bands in seconds per kilometer."""

    easy_slow_sec: int
    easy_fast_sec: int
    steady_slow_sec: int
    steady_fast_sec: int
    threshold_slow_sec: int
    threshold_fast_sec: int
    interval_slow_sec: int
    interval_fast_sec: int
    repetition_sec: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "easy": [self.easy_fast_sec, self.easy_slow_sec],
            "steady": [self.steady_fast_sec, self.steady_slow_sec],
            "threshold": [self.threshold_fast_sec, self.threshold_slow_sec],
            "interval": [self.interval_fast_sec, self.interval_slow_sec],
            "repetition": self.repetition_sec,
        }


@dataclass
class Goal:
    goal_type: str = "general_fitness"  # general_fitness, 5k, 10k, half_marathon, marathon
    race_date: date | None = None
    target_time_sec: int | None = None
    race_name: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "goal_type": self.goal_type,
            "race_date": self.race_date.isoformat() if self.race_date else None,
            "target_time_sec": self.target_time_sec,
            "race_name": self.race_name,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> Goal:
        if not data:
            return cls()
        rd = data.get("race_date")
        return cls(
            goal_type=data.get("goal_type", "general_fitness"),
            race_date=date.fromisoformat(rd) if rd else None,
            target_time_sec=data.get("target_time_sec"),
            race_name=data.get("race_name", ""),
        )


@dataclass
class SportBreak:
    """Dated season break where recurring external matches pause (e.g. Winterstop, Zomerstop)."""

    name: str
    start_date: date
    end_date: date

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "start_date": self.start_date.isoformat(),
            "end_date": self.end_date.isoformat(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SportBreak | None:
        try:
            s = date.fromisoformat(str(data["start_date"]))
            e = date.fromisoformat(str(data["end_date"]))
            if e < s:
                s, e = e, s
            return cls(name=str(data.get("name") or "Pauze").strip(), start_date=s, end_date=e)
        except Exception:
            return None


@dataclass
class ExternalSportConfig:
    """Untracked recurring external sport (e.g. Sunday amateur football matches)."""

    enabled: bool = False
    sport_name: str = "Voetbal"
    match_weekday: str = "sun"  # mon..sun
    default_minutes: int = 90  # 45 or 90
    intensity_level: str = "low_amateur"  # low_amateur, mid_amateur, competitive
    breaks: list[SportBreak] = field(default_factory=list)
    date_overrides: dict[str, int] = field(default_factory=dict)  # ISO date -> 0, 45, 90
    intensity_overrides: dict[str, float] = field(default_factory=dict)  # ISO date -> 0.75..1.25 scale

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "sport_name": self.sport_name,
            "match_weekday": self.match_weekday,
            "default_minutes": self.default_minutes,
            "intensity_level": self.intensity_level,
            "breaks": [b.to_dict() for b in self.breaks],
            "date_overrides": {str(k): int(v) for k, v in self.date_overrides.items()},
            "intensity_overrides": {str(k): round(float(v), 2) for k, v in self.intensity_overrides.items()},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> ExternalSportConfig:
        if not data:
            return cls()
        breaks = []
        for raw_b in data.get("breaks") or []:
            sb = SportBreak.from_dict(raw_b) if isinstance(raw_b, dict) else None
            if sb:
                breaks.append(sb)
        raw_ov = data.get("date_overrides") or {}
        clean_ov: dict[str, int] = {}
        for k, v in raw_ov.items():
            try:
                date.fromisoformat(str(k))
                clean_ov[str(k)] = max(0, min(150, int(v)))
            except Exception:
                continue
        raw_iov = data.get("intensity_overrides") or {}
        clean_iov: dict[str, float] = {}
        for k, v in raw_iov.items():
            try:
                date.fromisoformat(str(k))
                clean_iov[str(k)] = round(max(0.65, min(1.35, float(v))), 2)
            except Exception:
                continue
        wd = str(data.get("match_weekday", "sun")).lower()
        if wd not in WEEKDAY_CODES:
            wd = "sun"
        lvl = str(data.get("intensity_level", "low_amateur")).lower()
        if lvl not in ("low_amateur", "mid_amateur", "competitive"):
            lvl = "low_amateur"
        return cls(
            enabled=bool(data.get("enabled", False)),
            sport_name=str(data.get("sport_name") or "Voetbal").strip() or "Voetbal",
            match_weekday=wd,
            default_minutes=max(15, min(120, int(data.get("default_minutes", 90)))),
            intensity_level=lvl,
            breaks=breaks,
            date_overrides=clean_ov,
            intensity_overrides=clean_iov,
        )


@dataclass
class Preferences:
    """Per-athlete scheduling & coaching preferences (TAO-inspired)."""

    runs_per_week: int = 2
    min_runs_per_week: int = 1
    max_runs_per_week: int = 5
    preferred_days: list[str] = field(default_factory=lambda: ["wed", "sun"])
    unavailable_weekdays: list[str] = field(default_factory=list)
    long_run_day: str = ""  # Empty = no preference (algorithm chooses optimal day)
    max_minutes_by_day: dict[str, int] = field(default_factory=dict)  # Optional per-weekday cap (empty = algorithm decides)
    min_run_minutes: int = 20
    allow_economy_micro_runs: bool = True  # TAO-style short 15-25 min economy sessions
    allow_intervals: bool = True  # Allow interval / threshold / progression workouts
    allow_long_runs: bool = True  # Allow dedicated weekly long runs
    injury_sensitivity: str = "conservative"  # conservative, balanced, ambitious
    intensity_mode: str = "pace"  # pace (watch=pace, engine still uses HR), hybrid, heart_rate
    preferred_workout_hour: int = 18  # Default calendar event start hour on weekdays
    weekend_workout_hour: int = 9
    enable_assessments: bool = True
    goal: Goal = field(default_factory=Goal)
    external_sport: ExternalSportConfig = field(default_factory=ExternalSportConfig)

    def to_dict(self) -> dict[str, Any]:
        return {
            "runs_per_week": self.runs_per_week,
            "min_runs_per_week": self.min_runs_per_week,
            "max_runs_per_week": self.max_runs_per_week,
            "preferred_days": list(self.preferred_days),
            "unavailable_weekdays": list(self.unavailable_weekdays),
            "long_run_day": self.long_run_day,
            "max_minutes_by_day": dict(self.max_minutes_by_day),
            "min_run_minutes": self.min_run_minutes,
            "allow_economy_micro_runs": self.allow_economy_micro_runs,
            "allow_intervals": self.allow_intervals,
            "allow_long_runs": self.allow_long_runs,
            "injury_sensitivity": self.injury_sensitivity,
            "intensity_mode": self.intensity_mode,
            "preferred_workout_hour": self.preferred_workout_hour,
            "weekend_workout_hour": self.weekend_workout_hour,
            "enable_assessments": self.enable_assessments,
            "goal": self.goal.to_dict(),
            "external_sport": self.external_sport.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> Preferences:
        if not data:
            return cls()
        defaults = cls()
        raw_caps = data.get("max_minutes_by_day") or {}
        max_mins = {
            k: int(v) for k, v in raw_caps.items() if k in WEEKDAY_CODES and v is not None and str(v).strip() != ""
        }
        raw_lr = str(data.get("long_run_day", defaults.long_run_day) or "").strip().lower()
        clean_lr = raw_lr if raw_lr in WEEKDAY_CODES else ""
        return cls(
            runs_per_week=int(data.get("runs_per_week", defaults.runs_per_week)),
            min_runs_per_week=int(data.get("min_runs_per_week", defaults.min_runs_per_week)),
            max_runs_per_week=int(data.get("max_runs_per_week", defaults.max_runs_per_week)),
            preferred_days=list(data.get("preferred_days", defaults.preferred_days)),
            unavailable_weekdays=list(data.get("unavailable_weekdays", [])),
            long_run_day=clean_lr,
            max_minutes_by_day=max_mins,
            min_run_minutes=int(data.get("min_run_minutes", defaults.min_run_minutes)),
            allow_economy_micro_runs=bool(
                data.get("allow_economy_micro_runs", defaults.allow_economy_micro_runs)
            ),
            allow_intervals=bool(data.get("allow_intervals", True)),
            allow_long_runs=bool(data.get("allow_long_runs", True)),
            injury_sensitivity=data.get("injury_sensitivity", defaults.injury_sensitivity),
            intensity_mode=data.get("intensity_mode", defaults.intensity_mode),
            preferred_workout_hour=int(
                data.get("preferred_workout_hour", defaults.preferred_workout_hour)
            ),
            weekend_workout_hour=int(
                data.get("weekend_workout_hour", defaults.weekend_workout_hour)
            ),
            enable_assessments=bool(data.get("enable_assessments", True)),
            goal=Goal.from_dict(data.get("goal")),
            external_sport=ExternalSportConfig.from_dict(data.get("external_sport")),
        )


@dataclass
class Athlete:
    athlete_id: str
    name: str
    sex: str  # "female" or "male" (used for Banister TRIMP coefficient)
    watch_platform: str  # "garmin" or "apple_watch"
    watch_model: str
    active: bool = True
    shadow_mode: bool = False  # If True, computes plan but doesn't push to watch
    hr_max: int = 190
    hr_rest: int = 55
    lthr: int | None = None
    vdot: float = 38.0
    vdot_updated_at: str | None = None
    last_6min_assessment: str | None = None
    last_economy_assessment: str | None = None
    baseline_efficiency: float | None = None  # speed (m/s) / HRR ratio
    telegram_chat_id: str | None = None
    telegram_conversation_id: str | None = None
    ics_token: str = ""
    external_calendar_ics_url: str = ""
    intervals_athlete_id: str = ""
    intervals_api_key: str = ""
    garmin_api_key: str = ""  # Garmin Connect Personal API key (read-only, official)
    weather_lat: float = 52.0907
    weather_lon: float = 5.1214
    weather_location: str = ""  # Human-readable place name for the weather coordinates (e.g. "Breda, Noord-Brabant")
    preferences: Preferences = field(default_factory=Preferences)
    twin_profile: dict[str, Any] = field(default_factory=dict)
    last_optimization: dict[str, Any] = field(default_factory=dict)


@dataclass
class Activity:
    activity_id: str
    athlete_id: str
    source: str  # strava, intervals, garmin, manual, sim
    external_id: str
    start_time: datetime
    sport_type: str  # Run, TrailRun, VirtualRun, Walk, Ride, etc.
    distance_m: float
    moving_time_sec: int
    elapsed_time_sec: int
    avg_hr: float | None = None
    max_hr: float | None = None
    elevation_gain_m: float = 0.0
    avg_cadence: float | None = None
    perceived_effort: int | None = None  # 1-10 RPE
    trimp: float = 0.0
    rtss: float = 0.0
    training_load: float = 0.0
    mech_load: float = 0.0  # Orthopedic / musculoskeletal impact load
    efficiency_factor: float | None = None  # m/min per avg_hr
    name: str = ""
    raw_json: dict[str, Any] = field(default_factory=dict)

    @property
    def run_date(self) -> date:
        return self.start_time.date()

    @property
    def avg_pace_sec_per_km(self) -> float | None:
        if self.distance_m <= 100 or self.moving_time_sec <= 0:
            return None
        return self.moving_time_sec / (self.distance_m / 1000.0)


@dataclass
class WellnessDay:
    """Daily non-workout physiological biometrics synced from Intervals.icu (Apple Watch / Garmin)."""

    wellness_date: date
    athlete_id: str
    resting_hr: float | None = None
    hrv_ms: float | None = None
    hrv_type: str = ""  # "rMSSD" (Garmin) or "SDNN" (Apple Watch)
    sleep_secs: int | None = None
    respiration_rpm: float | None = None
    spo2_pct: float | None = None
    steps: int | None = None
    weight_kg: float | None = None
    vo2max: float | None = None
    source: str = "intervals"


@dataclass
class ReadinessCheckin:
    checkin_date: date
    athlete_id: str
    energy: int = 4  # 1 (exhausted) - 5 (fresh)
    soreness: int = 0  # 0 (none) - 3 (sharp pain / injury)
    sleep_quality: int = 4  # 1 - 5
    sick: bool = False
    resting_hr: int | None = None
    hrv_ms: float | None = None
    note: str = ""


@dataclass
class DayOverride:
    override_date: date
    athlete_id: str
    blocked: bool = False
    preferred: bool = False
    max_minutes: int | None = None
    requested_workout_type: str | None = None
    reason: str = ""
    source: str = "user"  # user, telegram, calendar_ics


@dataclass
class WeatherDay:
    forecast_date: date
    temp_max_c: float
    temp_mean_c: float
    humidity_pct: float
    wind_kmh: float
    precip_mm: float
    weather_code: int = 0
    heat_pace_factor: float = 1.0  # > 1.0 means slower pace target (e.g. 1.03 = +3%)
    advisory: str = ""


@dataclass
class FitnessSnapshot:
    snapshot_date: date
    ctl: float  # Cardiovascular Fitness (42d EWMA)
    atl: float  # Cardiovascular Fatigue (7d EWMA)
    tsb: float  # Form (CTL - ATL)
    acwr: float  # Dominant Uncoupled EWMA ACWR = max(cv_acwr, mech_acwr)
    weekly_minutes_7d: float
    weekly_km_7d: float
    prev_weekly_minutes_7d: float
    monotony: float
    strain: float
    hard_days_last_7d: int
    days_since_last_hard: int
    days_since_last_run: int
    efficiency_trend_pct: float  # negative = fatigue / cardiac drift
    injury_risk: float  # 0.0 (safe) to 1.0 (very high)
    risk_band: str  # green, yellow, orange, red
    readiness_score: float  # 0.0 - 1.0
    vdot: float
    recent_runs_count_28d: int
    # Engine v2 dual-load & durability metrics
    cv_acwr: float = 0.0
    mech_ctl: float = 0.0  # Musculoskeletal / tendon chronic capacity (56d EWMA)
    mech_atl: float = 0.0  # Musculoskeletal acute impact (7d EWMA)
    mech_acwr: float = 0.0
    recent_longest_min_21d: float = 0.0
    recent_longest_min_30d: float = 0.0
    recent_longest_km_30d: float = 0.0
    chronic_weekly_min_28d: float = 0.0
    recent_strength_24h: bool = False  # WeightTraining within <=24h (neuromuscular context, Doma & Deakin 2017)
    pred_5k_sec: int = 0
    pred_10k_sec: int = 0
    pred_hm_sec: int = 0
    hr_pace_r2: float = 0.0
    hr_pace_samples: int = 0
    # Autonomic wellness & biometrics (HRV / RHR / Sleep / Respiration)
    wellness_score: float | None = None  # 0..100
    wellness_band: str = ""  # green, yellow, red, or "" if no data
    wellness_summary: dict[str, Any] = field(default_factory=dict)


@dataclass
class WorkoutStep:
    label: str
    step_type: str  # warmup, active, recovery, cooldown, stride
    duration_sec: int
    target_type: str  # hr_zone, pace, open, rpe
    hr_low: int | None = None
    hr_high: int | None = None
    pace_fast_sec: int | None = None
    pace_slow_sec: int | None = None
    repeat: int = 1
    substeps: list[WorkoutStep] = field(default_factory=list)
    notes: str = ""

    def total_duration_sec(self) -> int:
        if self.substeps:
            return self.repeat * sum(s.total_duration_sec() for s in self.substeps)
        return self.repeat * self.duration_sec

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "step_type": self.step_type,
            "duration_sec": self.duration_sec,
            "target_type": self.target_type,
            "hr_low": self.hr_low,
            "hr_high": self.hr_high,
            "pace_fast_sec": self.pace_fast_sec,
            "pace_slow_sec": self.pace_slow_sec,
            "repeat": self.repeat,
            "substeps": [s.to_dict() for s in self.substeps],
            "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WorkoutStep:
        return cls(
            label=data["label"],
            step_type=data["step_type"],
            duration_sec=int(data.get("duration_sec", 0)),
            target_type=data.get("target_type", "open"),
            hr_low=data.get("hr_low"),
            hr_high=data.get("hr_high"),
            pace_fast_sec=data.get("pace_fast_sec"),
            pace_slow_sec=data.get("pace_slow_sec"),
            repeat=int(data.get("repeat", 1)),
            substeps=[cls.from_dict(s) for s in data.get("substeps", [])],
            notes=data.get("notes", ""),
        )


@dataclass
class PlannedWorkout:
    workout_id: str
    athlete_id: str
    scheduled_date: date
    workout_type: str
    title: str
    phase: str  # base, build, peak, taper, race, recovery, deload
    intensity_bucket: str  # easy, moderate, hard, assessment
    total_duration_sec: int
    estimated_distance_m: int
    estimated_load: float
    steps: list[WorkoutStep]
    reasoning: str
    weather_note: str = ""
    status: str = "planned"  # planned, completed, skipped, moved
    external_sync_id: str | None = None
    locked_by_user: bool = False
    physiological_purpose: str = ""
    rpe_target: str = ""
    estimated_mech_load: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "workout_id": self.workout_id,
            "athlete_id": self.athlete_id,
            "scheduled_date": self.scheduled_date.isoformat(),
            "workout_type": self.workout_type,
            "title": self.title,
            "phase": self.phase,
            "intensity_bucket": self.intensity_bucket,
            "total_duration_sec": self.total_duration_sec,
            "estimated_distance_m": self.estimated_distance_m,
            "estimated_load": round(self.estimated_load, 1),
            "estimated_mech_load": round(self.estimated_mech_load, 1),
            "physiological_purpose": self.physiological_purpose,
            "rpe_target": self.rpe_target,
            "steps": [s.to_dict() for s in self.steps],
            "reasoning": self.reasoning,
            "weather_note": self.weather_note,
            "status": self.status,
            "external_sync_id": self.external_sync_id,
            "locked_by_user": self.locked_by_user,
        }


def format_pace(sec_per_km: float | int | None) -> str:
    if not sec_per_km or sec_per_km <= 0:
        return "-"
    total = int(round(sec_per_km))
    mins, secs = divmod(total, 60)
    return f"{mins}:{secs:02d}/km"


def format_duration(seconds: int) -> str:
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}u{mins:02d}m"
    if mins > 0 and secs > 0:
        return f"{mins}m{secs:02d}s"
    if mins > 0:
        return f"{mins} min"
    return f"{secs}s"
