"""Multi-Objective 21-Day Training Trajectory Optimizer (Beam Search + Simulated Annealing).

Replaces heuristic if/else workout selection with genuine mathematical optimization:
- Evaluates ~1,800-2,400 candidate 3-week schedules through a full day-by-day
  Dual-Load Forward Physiology Simulator (Cardiovascular 42d + Tendon/Impact 56d,
  using the athlete's fitted Digital Twin parameters).
- Optimizes a transparent 6-part multi-objective score:
    1. Fitness & Taper Gain (28%)
    2. Dual-Load Injury Safety (26%)
    3. 80/20 Polarized/Pyramidal Discipline (16%)
    4. Goal & Archetype Specificity (12%)
    5. Stimulus Variety & Low Monotony (8%)
    6. Athlete Schedule & Preference Fit (10%)
- Outputs full optimization telemetry (candidates evaluated, runtime, score breakdown,
  projected end CTL/ACWR, and why the winning plan beat the runner-up).
"""

from __future__ import annotations

import hashlib
import math
import random
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from statistics import mean, pstdev
from typing import Any

from engine.calibration import pace_zones_from_vdot
from engine.digital_twin import DigitalTwinProfile
from engine.season import Season, expected_seconds, next_step
from engine.spacing import beside, chosen, spaced_sets
from engine.workouts import estimate_planned_cv_load
from engine.external_sport import (
    build_match_schedule_map,
    estimate_match_loads,
    get_active_break_name,
    get_match_intensity_scale,
)
from models import (
    LONG_RUN_WEEKEND,
    long_run_days,
    WEEKDAY_CODES,
    WEEKDAY_NL,
    Activity,
    Athlete,
    DayOverride,
    FitnessSnapshot,
    PlannedWorkout,
    ReadinessCheckin,
    WeatherDay,
)


LONG_RUN_TYPES = ("LONG_RUN", "LONG_RUN_STEADY")

# Sessions that can stand in for each other, lightest first (TrajectoryOptimizer.vary)
VARIETY_GROUPS: dict[str, tuple[str, ...]] = {
    kind: group
    for group in (("RECOVERY_RUN", "ECONOMY_RUN", "EASY_RUN", "STRIDES_EASY"), ("PROGRESSION_RUN", "SUB_THRESHOLD_CRUISE"))
    for kind in group
}

# Actual physiological easy-time fraction per workout type (Seiler time-in-zone: WU + easy + recovery jogs + CD)
EASY_TIME_FRACTION: dict[str, float] = {
    "RECOVERY_RUN": 1.00,
    "ECONOMY_RUN": 1.00,
    "EASY_RUN": 1.00,
    "STRIDES_EASY": 0.92,          # ~92% easy aerobic + 4-6×20s neuromuscular strides
    "LONG_RUN": 1.00,              # Pure 100% Easy Z1-Z2 Long Run (no silent Steady Finish!)
    "LONG_RUN_STEADY": 0.80,       # Explicit Long Run with 20% Z3 Steady Finish
    "PROGRESSION_RUN": 0.65,       # WU + easy base + progressive finish + CD
    "SUB_THRESHOLD_CRUISE": 0.56,  # WU + recovery jogs + CD (~44% sub-threshold cruise)
    "THRESHOLD_INTERVALS": 0.60,   # WU + recovery jogs + CD (~40% threshold)
    "VO2MAX_INTERVALS": 0.68,      # WU + generous jog recoveries + CD (~32% VO2max)
    "ASSESSMENT_6MIN": 0.77,       # 20m easy/prep + 6m maximal effort
    "ASSESSMENT_ECONOMY": 0.75,
    "RACE": 0.10,
}

# Fast physiological load coefficients per workout type (aligned 1-to-1 with workouts.py & metrics.py v7.0)
# (intensity_factor, speed_ratio_vs_easy_mid, is_quality_hard, is_easy_bucket, min_dur, max_dur)
SHORT_RUN_MIN = 20  # the other runs in a week that is short of minutes

TYPE_SPECS: dict[str, tuple[float, float, bool, bool, int, int]] = {
    "RECOVERY_RUN": (0.64, 0.92, False, True, 15, 32),
    "ECONOMY_RUN": (0.69, 0.96, False, True, 15, 32),
    "EASY_RUN": (0.72, 1.00, False, True, 28, 65),
    "STRIDES_EASY": (0.74, 1.02, False, True, 18, 58),
    "LONG_RUN": (0.72, 1.00, False, True, 33, 130),
    "LONG_RUN_STEADY": (0.77, 1.04, True, False, 55, 130),
    "PROGRESSION_RUN": (0.76, 1.05, True, False, 20, 62),
    "SUB_THRESHOLD_CRUISE": (0.77, 1.07, True, False, 28, 62),
    "THRESHOLD_INTERVALS": (0.79, 1.09, True, False, 32, 64),
    "VO2MAX_INTERVALS": (0.81, 1.11, True, False, 30, 58),
    "ASSESSMENT_6MIN": (0.79, 1.08, True, False, 26, 26),
    "ASSESSMENT_ECONOMY": (0.76, 1.05, True, False, 32, 38),
    "RACE": (0.94, 1.24, True, False, 20, 260),
}


@dataclass
class ScoreBreakdown:
    fitness_gain: float  # 0..100
    injury_safety: float  # 0..100
    intensity_discipline: float  # 0..100
    goal_specificity: float  # 0..100
    variety_stimulus: float  # 0..100
    preference_fit: float  # 0..100
    total: float  # 0..100 weighted total
    projected_end_ctl: float
    projected_end_mech_ctl: float
    projected_end_tsb: float
    peak_cv_acwr: float
    peak_mech_acwr: float
    easy_pct: float
    hard_violations: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "fitness_gain": round(self.fitness_gain, 1),
            "injury_safety": round(self.injury_safety, 1),
            "intensity_discipline": round(self.intensity_discipline, 1),
            "goal_specificity": round(self.goal_specificity, 1),
            "variety_stimulus": round(self.variety_stimulus, 1),
            "preference_fit": round(self.preference_fit, 1),
            "total": round(self.total, 1),
            "projected_end_ctl": round(self.projected_end_ctl, 1),
            "projected_end_mech_ctl": round(self.projected_end_mech_ctl, 1),
            "projected_end_tsb": round(self.projected_end_tsb, 1),
            "peak_cv_acwr": round(self.peak_cv_acwr, 2),
            "peak_mech_acwr": round(self.peak_mech_acwr, 2),
            "easy_pct": round(self.easy_pct, 1),
            "hard_violations": self.hard_violations,
        }


def _load_note(sb: ScoreBreakdown, cv_cap: float, mech_cap: float, has_race: bool) -> str:
    """Plain Dutch: does the heaviest week stay under the app's own limits? Each peak has its own cap."""
    def nl(x: float) -> str:
        return f"{x:.2f}".replace(".", ",")

    over = [
        f"voor {label} {'net boven ' if nl(peak) == nl(cap) else ''}{nl(peak)} keer wat je gewend bent "
        f"(grens van de app: {nl(cap)})"
        for label, peak, cap in (("hart en longen", sb.peak_cv_acwr, cv_cap), ("je benen", sb.peak_mech_acwr, mech_cap))
        if peak > cap
    ]
    race = " De wedstrijdweek telt hierbij niet mee." if has_race else ""
    if over:
        return (
            f"Let op: de zwaarste week in dit schema komt boven de grens die de app zelf aanhoudt: {' en '.join(over)}. "
            f"Doe die week rustig aan en sla bij pijn een training over.{race}"
        )
    return f"Geen week gaat sneller omhoog dan de grens die de app zelf aanhoudt.{race}"


@dataclass
class OptimizationReport:
    candidates_evaluated: int
    runtime_ms: int
    best_score: ScoreBreakdown
    runner_up_score: float
    runner_up_diff_note: str
    winner_explanation: str
    twin_summary: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidates_evaluated": self.candidates_evaluated,
            "runtime_ms": self.runtime_ms,
            "best_score": self.best_score.to_dict(),
            "runner_up_score": round(self.runner_up_score, 1),
            "runner_up_diff_note": self.runner_up_diff_note,
            "winner_explanation": self.winner_explanation,
            "twin_summary": self.twin_summary,
        }


def _wd(d: date) -> str:
    return WEEKDAY_CODES[d.weekday()]


def _fast_loads(
    wtype: str,
    minutes: int,
    easy_speed_m_min: float,
    cv_rates: dict[str, float] | None = None,
) -> tuple[float, float]:
    """Fast deterministic approximation of (cv_load, mech_load) aligned 1-to-1 with metrics.py v7.0."""
    if_val, spd_ratio, _, _, _, _ = TYPE_SPECS[wtype]
    if cv_rates and wtype in cv_rates:
        cv_load = minutes * cv_rates[wtype]
    else:
        cv_load = (minutes / 60.0) * (if_val ** 2) * 100.0
    dist_km = (minutes * easy_speed_m_min * spd_ratio) / 1000.0
    mech_load = dist_km * (spd_ratio ** 1.65) * 5.65
    return (cv_load, mech_load)


def _deterministic_rng(athlete: Athlete, as_of: date, snap: FitnessSnapshot) -> random.Random:
    ext = athlete.preferences.external_sport
    ext_sig = f"{int(ext.enabled)}:{ext.match_weekday}:{ext.default_minutes}:{len(ext.breaks)}:{len(ext.date_overrides)}"
    seed_str = f"{athlete.athlete_id}|{as_of.isoformat()}|{athlete.vdot:.2f}|{snap.ctl:.1f}|{athlete.preferences.runs_per_week}|{ext_sig}"
    digest = hashlib.sha256(seed_str.encode("utf-8")).hexdigest()
    return random.Random(int(digest[:16], 16))


class TrajectoryOptimizer:
    def __init__(
        self,
        athlete: Athlete,
        snap: FitnessSnapshot,
        twin: DigitalTwinProfile,
        as_of: date,
        end_date: date,
        weeks: list[list[date]],
        week_phases: list[tuple[str, float]],
        week_target_mins: list[float],
        week_target_runs: list[int],
        completed_dates: set[date],
        overrides: dict[date, DayOverride],
        weather_by_date: dict[date, WeatherDay],
        latest_readiness: ReadinessCheckin | None,
        assessment_due: str | None,
        wellness_summary: Any = None,
        recent_run_history: list[tuple[date, float]] | None = None,
        prior_6d_loads: list[tuple[float, float]] | None = None,
        joint_run_dates: set[date] | None = None,
        joint_is_faster: bool = False,
        jump_days: set[date] | None = None,
        season: Season | None = None,
        rest_days: set[date] | None = None,
        no_run_days: set[date] | None = None,
        week_cap_mins: list[float] | None = None,
    ):
        self.athlete = athlete
        self.prefs = athlete.preferences
        self.snap = snap
        self.twin = twin
        self.as_of = as_of
        self.end_date = end_date
        self.weeks = weeks
        self.week_phases = week_phases
        self.week_target_mins = list(week_target_mins)
        self.week_cap_mins = list(week_cap_mins or week_target_mins)
        self.week_target_runs = list(week_target_runs)
        self.completed_dates = completed_dates
        self.overrides = overrides
        self.weather_by_date = weather_by_date
        self.latest_readiness = latest_readiness
        self.assessment_due = assessment_due
        self.wellness_summary = wellness_summary
        self.recent_run_history = recent_run_history
        self.prior_6d_loads = prior_6d_loads
        self.joint_run_dates = joint_run_dates or set()
        self.joint_is_faster = joint_is_faster
        self.jump_days = jump_days or set()  # days with a run about twice as long as recent ones (engine/jump.py)
        self.rest_days = rest_days or set()  # the days after a much longer run than usual (engine/jump.py)

        paces = pace_zones_from_vdot(athlete.vdot)
        easy_mid_sec = (paces.easy_fast_sec + paces.easy_slow_sec) / 2.0
        self.easy_speed_m_min = 1000.0 / (easy_mid_sec / 60.0)
        self.cv_rate_per_min: dict[str, float] = {
            wt: estimate_planned_cv_load(3600, spec[0], athlete) / 60.0
            for wt, spec in TYPE_SPECS.items()
        }
        self.all_days = [
            as_of + timedelta(days=i) for i in range((end_date - as_of).days + 1)
        ]
        self.day_to_week: dict[date, int] = {}
        for wi, wdays in enumerate(weeks):
            for d in wdays:
                self.day_to_week[d] = wi

        self.race_date = self.prefs.goal.race_date
        self.season = season  # only with two or more races (engine/season.py)
        self.race_dates = season.dates if season else {self.race_date} - {None}
        bio_illness = bool(
            wellness_summary is not None
            and getattr(wellness_summary, "has_data", False)
            and getattr(wellness_summary, "illness_warning", False)
        )
        reported_ill = bool(latest_readiness and (latest_readiness.sick or latest_readiness.soreness >= 3))
        self.acute_rest_until = as_of + timedelta(days=1) if (reported_ill or bio_illness) else None
        self.returning_from_break = (
            snap.days_since_last_run >= 10 and (snap.recent_runs_count_28d > 0 or snap.ctl >= 4.0)
        )

        # Exact per-day historical 30-day rolling longest run (Nielsen et al. 2025, BJSM)
        fallback_30d = max(
            getattr(snap, "recent_longest_min_30d", 0.0) or 0.0,
            snap.recent_longest_min_21d,
        )
        self.hist_30d_max_on_day: dict[date, float] = {}
        for d in self.all_days:
            if recent_run_history is not None:
                self.hist_30d_max_on_day[d] = max(
                    (dur_m for (rd, dur_m) in recent_run_history if 1 <= (d - rd).days <= 30),
                    default=0.0,
                )
            else:
                self.hist_30d_max_on_day[d] = fallback_30d

        # Personalized Dual-Load ACWR caps adjusted by sensitivity & Bayesian RPE tolerance
        # Hard ceiling (1.40 cardio / 1.36 tendons) prevents high tolerance_factor from allowing unsafe >1.45 spikes
        base_cap = {"conservative": 1.26, "balanced": 1.33, "ambitious": 1.40}.get(
            self.prefs.injury_sensitivity, 1.28
        )
        self.cv_acwr_cap = min(1.40, base_cap * twin.tolerance_factor)
        self.mech_acwr_cap = min(1.36, (base_cap - 0.03) * twin.tolerance_factor)  # Tendons are slightly stricter
        if season and snap.risk_band == "green" and snap.days_since_last_run < 7 and max(season.dates) >= as_of:
            # A little more room, or the long run never reaches its milestone, but never above the hard ceiling.
            self.cv_acwr_cap = min(1.40, self.cv_acwr_cap + 0.15)
            self.mech_acwr_cap = min(1.36, self.mech_acwr_cap + 0.15)

        # Precompute external sport matches (e.g. Sunday amateur football) with lookback & lookahead
        self.match_map: dict[date, int] = build_match_schedule_map(
            self.prefs, as_of - timedelta(days=3), end_date + timedelta(days=2)
        )
        lvl = self.prefs.external_sport.intensity_level
        self.match_loads: dict[date, tuple[float, float]] = {
            d: estimate_match_loads(m, lvl) for d, m in self.match_map.items()
        }
        self.horizon_match_days = sorted(d for d in self.match_map if as_of <= d <= end_date)
        self.week_match_mins: list[int] = [
            sum(self.match_map.get(d, 0) for d in wdays) for wdays in weeks
        ]

        # Precompute allowed days & optional time caps per week (None = no artificial cap; algorithm decides)
        self.open_days_by_week: list[list[date]] = []
        self.day_cap_min: dict[date, int | None] = {}
        self.is_hot_day: dict[date, bool] = {}

        unavail = set(self.prefs.unavailable_weekdays)
        # Never two days in a row: days that hold a run whatever the plan says
        self.spaced = self.prefs.no_consecutive_days
        self.fixed_runs = (
            set(completed_dates) | self.race_dates | self.joint_run_dates | {d for d, ov in overrides.items() if chosen(ov)}
        )
        for wi, wdays in enumerate(weeks):
            open_d: list[date] = []
            for d in wdays:
                if d < as_of or d > end_date or d in completed_dates:
                    continue
                ov = overrides.get(d)
                # Rest because of measurements gives way to a day the athlete chose: easy running plus a warning.
                # A joint day can be the partner's choice; what the athlete reported himself always means rest.
                asked = bool(ov and not ov.blocked and (ov.min_minutes or (ov.preferred and ov.source != "joint")))
                if (
                    self.acute_rest_until
                    and d <= self.acute_rest_until
                    and d not in self.race_dates
                    and (reported_ill or not asked)
                ):
                    continue
                if ov and ov.blocked and d not in self.race_dates:
                    continue
                # Rest on the day after a much longer run than usual, unless a run was chosen for this date
                if self._after_jump(d) and d not in self.race_dates and not (ov and (ov.preferred or ov.min_minutes or self._chosen_type(d))):
                    continue
                # Protect 24h pre-race rest day (Bosquet 2007 taper best practice) unless explicitly requested
                if d + timedelta(days=1) in self.race_dates and not (ov and ov.preferred):
                    continue
                if season and season.rest_day(d) and d not in self.race_dates and not (ov and (ov.preferred or ov.min_minutes or self._chosen_type(d))):
                    continue
                # Do not schedule running workouts on external match days unless explicitly forced
                if d in self.match_map and not (ov and ov.preferred) and d not in self.race_dates:
                    continue
                wd = _wd(d)
                if wd in unavail and not (ov and ov.preferred) and d not in self.race_dates:
                    continue
                cap: int | None
                if ov and ov.max_minutes is not None:
                    cap = ov.max_minutes
                else:
                    cap = self.prefs.max_minutes_by_day.get(wd)
                if cap is not None and cap < min(15, self.prefs.min_run_minutes) and d not in self.race_dates:
                    continue
                self.day_cap_min[d] = max(15, cap) if cap is not None else None
                w_day = weather_by_date.get(d)
                self.is_hot_day[d] = bool(
                    w_day and (w_day.temp_max_c >= 26.0 or w_day.heat_pace_factor >= 1.04)
                )
                if self.spaced and not self._stays(d) and (beside(d, self.fixed_runs) or d in (no_run_days or ())):
                    continue
                open_d.append(d)
            self.open_days_by_week.append(open_d)
            if self.spaced:  # in a week with little room: fewer runs, never two in a row
                kept = [d for d in open_d if self._stays(d)]
                room = len(kept) + len(spaced_sets([d for d in open_d if d not in kept], 7)[0])
                done = sum(1 for d in wdays if d in completed_dates)
                self.week_target_runs[wi] = min(self.week_target_runs[wi], done + room)

        # Constants for forward dual-load EWMA simulation
        self.k_cv_ctl = 1.0 - math.exp(-1.0 / 42.0)
        self.k_mech_ctl = 1.0 - math.exp(-1.0 / 56.0)
        self.k_cv_atl = 1.0 - math.exp(-1.0 / max(4.5, min(11.0, twin.personal_atl_tau)))
        self.k_mech_atl = 1.0 - math.exp(-1.0 / 7.0)

        # Precompute progressive weekly Long-Run targets aligned with goal ceiling & 30d spike guardrail
        goal_lr_cap = {
            "general_fitness": 65,
            "5k": 65,
            "10k": 80,
            "half_marathon": 95 if self.prefs.runs_per_week <= 2 else 108,
            "marathon": 135 if self.prefs.runs_per_week <= 2 else 155,
        }.get(self.prefs.goal.goal_type, 75)

        self.week_target_lr_mins: list[int] = []
        w0_hist_max = max(
            (self.hist_30d_max_on_day.get(d, 0.0) for d in weeks[0] if d in self.hist_30d_max_on_day),
            default=fallback_30d,
        )
        sim_lr_anchor = max(28.0, w0_hist_max)
        if snap.days_since_last_run >= 21:
            sim_lr_anchor = min(sim_lr_anchor, 28.0)
        elif snap.days_since_last_run >= 14:
            sim_lr_anchor = min(sim_lr_anchor, 33.0)

        for wi, wdays in enumerate(weeks):
            ph_w, _ = week_phases[wi]
            done_w = len([d for d in wdays if d in completed_dates])
            exp_rem = min(len(self.open_days_by_week[wi]), max(0, week_target_runs[wi] - done_w))
            if (
                not self.prefs.allow_long_runs
                or ph_w in ("recovery", "taper")
                or snap.risk_band in ("orange", "red")
                or exp_rem <= 0
            ):
                self.week_target_lr_mins.append(0)
                continue
            nielsen_mult = 1.07 if self.prefs.injury_sensitivity == "conservative" else 1.10
            nielsen_abs = 5.5 if self.prefs.injury_sensitivity == "conservative" else 7.5
            max_30d_step = int(math.floor(min(sim_lr_anchor * nielsen_mult, sim_lr_anchor + nielsen_abs)))
            if wi == 0 and exp_rem == 1 and snap.days_since_last_run >= 21:
                max_30d_step = min(max_30d_step, 31)
            elif wi == 0 and exp_rem >= 2 and snap.days_since_last_run >= 21:
                # Session 1 can be 31m -> Session 2 in week 0 can safely reach 34m
                max_30d_step = min(max_30d_step, 34)
            max_share = 0.92 if exp_rem == 1 else (0.62 if exp_rem == 2 else (0.53 if exp_rem == 3 else 0.44))
            eff_wk_tgt = week_target_mins[wi] * (
                (exp_rem / max(1, self.prefs.runs_per_week))
                if (wi == 0 and done_w == 0 and exp_rem < self.prefs.runs_per_week)
                else 1.0
            )
            share_cap = int(round(eff_wk_tgt * max_share))
            if ph_w == "deload":
                lr_tgt = min(share_cap, max_30d_step, int(round(sim_lr_anchor * 0.84)))
                self.week_target_lr_mins.append(lr_tgt if lr_tgt >= 33 else 0)
            else:
                step_mult = 1.09 if self.prefs.goal.goal_type in ("half_marathon", "marathon", "10k") else 1.06
                raw_des = min(float(goal_lr_cap), sim_lr_anchor * step_mult, sim_lr_anchor + 6.5)
                if self.week_match_mins[wi] >= 135:
                    raw_des *= 0.72
                elif self.week_match_mins[wi] >= 75:
                    raw_des = min(82.0, raw_des * 0.93)
                elif self.week_match_mins[wi] >= 40:
                    raw_des *= 0.96
                if snap.risk_band == "yellow":
                    raw_des = min(raw_des, sim_lr_anchor)
                room_after_others = max(31.0, eff_wk_tgt - 28.0 * max(0, exp_rem - 1))
                lr_tgt = int(round(min(float(goal_lr_cap), float(max_30d_step), max(float(share_cap), min(raw_des, room_after_others)))))
                lr_tgt = min(lr_tgt, int(round(room_after_others)), max_30d_step, goal_lr_cap)
                if lr_tgt < 33:
                    self.week_target_lr_mins.append(0)
                    sim_lr_anchor = max(sim_lr_anchor, float(min(31, max_30d_step)))
                else:
                    self.week_target_lr_mins.append(lr_tgt)
                    sim_lr_anchor = max(sim_lr_anchor, float(lr_tgt))

        self.lean_weeks: dict[int, int] = {}  # week laid out by rule -> its longest run; the other runs are short and easy
        self.short_long_runs: dict[int, int] = {}  # week -> minutes the long run would have had with more room
        if season:
            self._season_long_runs(season)
        self.eval_count = 0

    def _days_to_race(self, d: date) -> int:
        """Days to the race of this week, else to the next one. Negative after a race, 7 without one."""
        week = self.weeks[self.day_to_week[d]]
        found = min(self.race_dates & set(week), default=None) or min((r for r in self.race_dates if r > d), default=None)
        found = found or max(self.race_dates, default=None)
        return (found - d).days if found else 7

    def _season_long_runs(self, season: Season) -> None:
        """Replace the long-run targets by the season's milestones, within the +10% rule for a single run."""
        cautious = self.prefs.injury_sensitivity == "conservative"
        runs = [(d, m) for d, m in self.recent_run_history or [] if d not in self.race_dates]
        away = self.snap.days_since_last_run  # the same limits as without a season: build on 28 or 33 minutes after a break
        limit = 28.0 if away >= 21 else 33.0 if away >= 14 else math.inf
        planned: list[tuple[date, float]] = []
        for wi, wdays in enumerate(self.weeks):
            if season.week(wdays[0]) is None:
                continue
            longest = max((m for d, m in runs if (wdays[-1] - d).days <= 34 and d < max(wdays[0], self.as_of)), default=0.0)
            longest = max([min(longest, limit)] + [m for d, m in planned if (wdays[-1] - d).days <= 34])
            step = next_step(longest, cautious)
            if self.snap.risk_band == "yellow":
                step = min(step, longest)
            ran = [m for d, m in runs if d in wdays and d in self.completed_dates]
            left = min(len(self.open_days_by_week[wi]), max(0, self.week_target_runs[wi] - len(ran)))
            target = int(min(season.wanted_long_run(wdays[0], longest), step))
            if (
                target < 33
                or not left
                or not self.prefs.allow_long_runs
                or self.snap.risk_band in ("orange", "red")
                or max(ran, default=0.0) >= 0.85 * target
            ):
                target = 0
                # After a break the step is below a long run: still the set number of runs, short ones
                if limit < math.inf and step < 33 and left >= 2 and not ran and self.prefs.runs_per_week <= 3:
                    if self.snap.risk_band not in ("orange", "red") and season.week(wdays[0]).kind in ("build", "easier"):
                        done = sum(1 for d in wdays if d in self.completed_dates)
                        self._small_week(wi, int(step), left, done, grow=False)
            else:
                wanted = target
                done = sum(1 for d in wdays if d in self.completed_dates)
                kind = season.week(wdays[0]).kind
                room = self.week_target_mins[wi] - 28.0 * (left - 1)
                if left >= 2 and kind in ("build", "easier") and room < target:
                    target = self._small_week(wi, target, left, done, grow=kind == "build")
                else:
                    target = int(min(target, room))
                if target < 33:
                    target = 0
                if target < wanted - 2:
                    self.short_long_runs[wi] = wanted
            self.week_target_lr_mins[wi] = target
            if target or self.lean_weeks.get(wi):
                planned.append((wdays[-1], float(target or self.lean_weeks[wi])))
            elif limit < math.inf:  # the shorter runs after a break still count for the weeks after
                planned.append((wdays[-1], min(31.0, step)))

    def _short_run(self) -> int:
        return max(SHORT_RUN_MIN, self.prefs.min_run_minutes)

    def _small_week(self, wi: int, long_run: int, left: int, done: int, grow: bool) -> int:
        """A week that can't hold long runs next to normal runs. Returns the long run that fits.

        The number of runs stays; the others become short and easy. Only when that many don't fit even short, there are
        fewer (two at least; chosen days and the minimum runs per week stay). The week grows only as far as
        `week_cap_mins` allows.
        """
        short = self._short_run()
        stays = sum(1 for d in self.open_days_by_week[wi] if self._stays(d))
        least = min(left, max(stays, self.prefs.min_runs_per_week - done, 2 - done, 1))
        if grow:
            wish = long_run + short * (left - 1)
            self.week_target_mins[wi] = max(self.week_target_mins[wi], min(self.week_cap_mins[wi], wish))
        budget = self.week_target_mins[wi]
        runs = max(least, min(left, int(budget // short)))
        self.week_target_runs[wi] = done + runs
        room = int(budget - short * (runs - 1))
        self.lean_weeks[wi] = max(short, min(long_run, room))
        return min(long_run, room)

    def _add_held_back_weeks(self, schedule: dict[date, tuple[str, int]]) -> None:
        """Also lay out a season week whose long run the search left well short of its target.

        With up to 3 runs a week: other runs that are longer or harder can fill the load limits, which holds the long run
        back. Only taken when the laid-out week gets a longer one.
        """
        if not self.season or self.prefs.runs_per_week > 3:
            return
        for wi, target in enumerate(self.week_target_lr_mins):
            week = [(d, v) for d, v in schedule.items() if self.day_to_week[d] == wi and v[0] != "RACE"]
            done = any(d in self.completed_dates for d in self.weeks[wi])
            longest = max((m for _, (_, m) in week), default=0)
            kind = self.season.week(self.weeks[wi][0])
            if done or wi in self.lean_weeks or not target or len(week) < 2 or longest >= target - 5:
                continue
            if kind and kind.kind in ("build", "easier") and not any(self._chosen_type(d) for d, _ in week):
                self.lean_weeks[wi] = target
                tried = self._shape_small_weeks(schedule, [wi])
                if max(m for d, (_, m) in tried.items() if self.day_to_week[d] == wi) <= longest:
                    del self.lean_weeks[wi]

    def _shape_small_weeks(
        self, schedule: dict[date, tuple[str, int]], only: list[int] | None = None
    ) -> dict[date, tuple[str, int]]:
        """Lay out the weeks short of minutes by rule: one longest run and short easy runs around it."""
        sched = dict(schedule)
        rng = random.Random(0)
        for wi, longest in sorted(self.lean_weeks.items()):
            if only is not None and wi not in only:
                continue
            before = self.simulate_and_score(sched).hard_violations
            rest = {d: v for d, v in sched.items() if self.day_to_week[d] != wi}
            asked = {d: v for d, v in sched.items() if self.day_to_week[d] == wi and (d in self.race_dates or self._chosen_type(d))}
            days = sorted(set(self._pick_week_days(wi, rng, prior_chosen=set(rest))) | set(asked))
            free = [d for d in days if d not in asked]
            if not free:
                continue
            lead = max(free, key=lambda d: (self._on_long_day(d), *self._fit_for_long_run(d)))
            others = [d for d in free if d != lead]
            floors = {d: max(self._short_run(), self.requested_min(d)) for d in others}
            spare = self.week_target_mins[wi] - sum(m for _, m in asked.values()) - sum(floors.values())

            def lay_out(minutes: int, most: int) -> dict[date, tuple[str, int]]:
                week = dict(asked)
                share = (self.week_target_mins[wi] - sum(m for _, m in asked.values()) - minutes) // max(1, len(others))
                for d in sorted(free):
                    prior = [(x, m) for x, (t, m) in sorted({**rest, **week}.items()) if x < d and t != "RACE"]
                    cap = self._safe_session_cap_for_day(d, prior)
                    long = d == lead and bool(self.week_target_lr_mins[wi]) and minutes >= 33
                    allowed = self._allowed_types_for_day(d, wi, long, 0)
                    usual = "LONG_RUN" if long else "EASY_RUN"
                    kind = usual if usual in allowed else allowed[0]
                    wish = max(minutes, self.requested_min(d)) if d == lead else max(floors[d], min(most, int(share)))
                    week[d] = (kind, self._clamp_dur(kind, wish, d, max_30d_cap=cap))
                return week

            minutes = max(self._short_run(), int(min(longest, spare)))
            most = 30  # the other runs: easy, and shorter still when that makes room under the load limits
            week = lay_out(minutes, most)
            # The load limits go first: shorter other runs, then a shorter longest run, until no extra safety rule breaks
            while self.simulate_and_score({**rest, **week}).hard_violations > before:
                if most > self._short_run():
                    most -= 1
                elif minutes > self._short_run():
                    minutes -= 1
                else:
                    break
                week = lay_out(minutes, most)
            # Still unsafe at the shortest runs: the search's own week stands
            if self.simulate_and_score({**rest, **week}).hard_violations <= before:
                sched = {**rest, **week}
        return sched

    def long_run_note(self, d: date, schedule: dict[date, tuple[str, int]]) -> str:
        """What to tell about the long run on the longest run of a week that is short of minutes."""
        wi = self.day_to_week[d]
        wanted = self.short_long_runs.get(wi, 0)
        if wi not in self.lean_weeks and not wanted:
            return ""
        week = {x: v for x, v in schedule.items() if self.day_to_week[x] == wi and v[0] != "RACE"}
        if not week or d != max(week, key=lambda x: (week[x][0] in LONG_RUN_TYPES, week[x][1])):
            return ""
        kind, mins = week[d]
        if self.season.week(self.weeks[wi][0]).kind == "easier":
            return " Dit is een lichte week: de langste loop is korter, daarna bouwt de app weer op."
        if kind in LONG_RUN_TYPES:
            note = " Deze week zijn de andere runs kort en rustig, zodat de lange duurloop past." if wi in self.lean_weeks else ""
            if mins < wanted - 2:
                note += f" De lange duurloop is wel korter ({mins} in plaats van {wanted} minuten): meer past deze week niet veilig."
            return note
        return " Een lange duurloop past deze week niet in wat je veilig kunt lopen. Daarom is dit een kortere, rustige loop."

    def _safe_session_cap_for_day(
        self, d: date, prior_sim_runs: list[tuple[date, int]]
    ) -> int:
        """Nielsen et al. (2025, BJSM) rolling 30-day single-session spike ceiling (<= +10.0% balanced, <= +7% conservative)."""
        hist_m = self.hist_30d_max_on_day.get(d, 0.0)
        sim_m = max(
            (float(m) for (rd, m) in prior_sim_runs if 1 <= (d - rd).days <= 30),
            default=0.0,
        )
        anchor = max(28.0, hist_m, sim_m)
        nielsen_mult = 1.07 if self.prefs.injury_sensitivity == "conservative" else 1.10
        nielsen_abs = 5.5 if self.prefs.injury_sensitivity == "conservative" else 7.5
        safe_cap = int(math.floor(min(anchor * nielsen_mult, anchor + nielsen_abs)))
        # Nielsen (2025) distance guardrail: also cap by 30-day longest distance (converted via easy pace)
        longest_km_30d = float(getattr(self.snap, "recent_longest_km_30d", 0.0) or 0.0)
        if longest_km_30d >= 4.0 and not prior_sim_runs and self.easy_speed_m_min > 80.0:
            dist_cap_min = int(math.ceil((longest_km_30d * nielsen_mult * 1000.0) / self.easy_speed_m_min)) + 2
            safe_cap = min(safe_cap, max(28, dist_cap_min))
        wi = self.day_to_week[d]
        if wi == 0 and not prior_sim_runs:
            if self.snap.days_since_last_run >= 21:
                safe_cap = min(safe_cap, 31)
            elif self.snap.days_since_last_run >= 14:
                safe_cap = min(safe_cap, 36)
        elif wi == 0 and len(prior_sim_runs) == 1 and self.snap.days_since_last_run >= 21:
            safe_cap = min(safe_cap, 34)
        return max(28, safe_cap)

    def _on_long_day(self, d: date) -> bool:
        return _wd(d) in long_run_days(self.prefs.long_run_day)

    def _fit_for_long_run(self, d: date) -> tuple:
        """Sorts the days of one week: no match around it, most room, a preferred day, then the later one."""
        near = max(self.match_map.get(d - timedelta(days=1), 0), self.match_map.get(d + timedelta(days=1), 0))
        return (near < 40, self.day_cap_min.get(d) or 999, _wd(d) in self.prefs.preferred_days, d)

    def _stays(self, d: date) -> bool:
        """A race, a joint run or a day the athlete chose: planned even next to another run."""
        return d in self.race_dates or d in self.joint_run_dates or chosen(self.overrides.get(d))

    def _after_jump(self, d: date) -> bool:
        return d in self.rest_days

    def _before_jump(self, d: date) -> bool:
        return d + timedelta(days=1) in self.jump_days

    def _back_from_break_for_custom(self) -> bool:
        """With an own distance the long run's usual floor must not lift a runner who is just back from a break."""
        return bool(self.season and self.snap.days_since_last_run >= 14 and any(r.custom for r in self.season.races))

    def _chosen_type(self, d: date) -> bool:
        """True when the athlete asked for this kind of training on this date (a filter for easy running is no such request)."""
        ov = self.overrides.get(d)
        req = (ov.requested_workout_type or "") if ov and not ov.blocked else ""
        return req in TYPE_SPECS or req == "FILTER:INTERVALS"

    def requested_min(self, d: date) -> int:
        """Minimum duration the athlete asked for on this day (0 = none), never above the day cap.

        A minimum for one date always counts. The fixed weekday minimum gives way when the body needs an easy day.
        """
        if d in self.race_dates:
            return 0
        ov = self.overrides.get(d)
        floor = (ov.min_minutes or 0) if ov and not ov.blocked else 0
        if not floor and not (ov and ov.max_minutes is not None):
            easy_day = (
                self.snap.risk_band in ("orange", "red")
                or self.returning_from_break
                or self.match_map.get(d - timedelta(days=1), 0) >= 40
                or self.match_map.get(d + timedelta(days=1), 0) >= 40
                or self.week_phases[self.day_to_week.get(d, 0)][0] in ("recovery", "taper")
                or (ov and ov.requested_workout_type == "RECOVERY_RUN")
                or d in self.rest_days
                or d + timedelta(days=1) in self.jump_days
            )
            floor = 0 if easy_day else self.prefs.min_minutes_by_day.get(_wd(d), 0)
        cap = self.day_cap_min.get(d)
        return min(floor, cap) if cap is not None else floor

    def _allowed_types_for_day(
        self, d: date, wi: int, is_long_slot: bool, run_index_from_start: int
    ) -> list[str]:
        types = self._base_types_for_day(d, wi, is_long_slot, run_index_from_start)
        if d not in self.race_dates and not self._chosen_type(d):
            if wi in self.lean_weeks:
                types = [t for t in types if not TYPE_SPECS[t][2]] or ["EASY_RUN"]
            if self._after_jump(d):
                types = ["RECOVERY_RUN"]
            elif self._before_jump(d):
                types = [t for t in types if t in ("RECOVERY_RUN", "ECONOMY_RUN", "EASY_RUN")] or ["EASY_RUN"]
        floor = self.requested_min(d)
        if not floor:
            return types
        return [t for t in types if TYPE_SPECS[t][5] >= floor] or ["EASY_RUN"]

    def _base_types_for_day(
        self, d: date, wi: int, is_long_slot: bool, run_index_from_start: int
    ) -> list[str]:
        if d in self.race_dates:
            return ["RACE"]
        ov = self.overrides.get(d)
        req = (ov.requested_workout_type or "").strip() if ov else ""
        if self.acute_rest_until and d <= self.acute_rest_until:
            # Chosen by the athlete despite poor recovery: always easy
            return ["LONG_RUN" if req in LONG_RUN_TYPES else "RECOVERY_RUN" if req == "RECOVERY_RUN" else "EASY_RUN"]
        if req and req in TYPE_SPECS:
            return [req]

        phase, _ = self.week_phases[wi]
        cap = self.day_cap_min.get(d)
        eff_cap = cap if cap is not None else 180
        hot = self.is_hot_day.get(d, False)

        # Football / external match proximity guardrails (24h pre-match & 24-48h post-match recovery)
        pre_match = self.match_map.get(d + timedelta(days=1), 0)
        post_24h = self.match_map.get(d - timedelta(days=1), 0)
        post_48h = self.match_map.get(d - timedelta(days=2), 0)

        if post_24h >= 60:
            return ["RECOVERY_RUN"]

        def _apply_filters(pool_in: list[str]) -> list[str]:
            p = list(pool_in)
            interval_types = {
                "LONG_RUN_STEADY",
                "PROGRESSION_RUN",
                "SUB_THRESHOLD_CRUISE",
                "THRESHOLD_INTERVALS",
                "VO2MAX_INTERVALS",
                "ASSESSMENT_6MIN",
            }
            if not self.prefs.allow_intervals:
                p = [t for t in p if t not in interval_types]
            if not self.prefs.allow_long_runs:
                p = [t for t in p if t not in LONG_RUN_TYPES]

            if req == "FILTER:EASY_ONLY":
                p = [t for t in p if t in ("RECOVERY_RUN", "ECONOMY_RUN", "EASY_RUN")]
                if not p:
                    p = ["EASY_RUN", "ECONOMY_RUN", "RECOVERY_RUN"]
            elif req == "FILTER:NO_INTERVALS":
                p = [t for t in p if t not in interval_types and t != "STRIDES_EASY"]
                if not p:
                    p = ["EASY_RUN", "ECONOMY_RUN"]
            elif req == "FILTER:NO_LONG":
                p = [t for t in p if t not in LONG_RUN_TYPES]
                if not p:
                    p = ["EASY_RUN", "STRIDES_EASY", "ECONOMY_RUN"]
            elif req == "FILTER:INTERVALS" and pre_match < 60 and not hot:
                q = [
                    t
                    for t in ("SUB_THRESHOLD_CRUISE", "PROGRESSION_RUN", "THRESHOLD_INTERVALS", "STRIDES_EASY")
                    if (post_48h < 60 or t != "THRESHOLD_INTERVALS")
                ]
                if q:
                    p = q
            # Strictly respect day duration cap: drop any workout whose minimum duration exceeds eff_cap
            if cap is not None:
                fitting = [t for t in p if TYPE_SPECS[t][4] <= eff_cap]
                if fitting:
                    p = fitting
                else:
                    p = ["ECONOMY_RUN", "RECOVERY_RUN"] if eff_cap >= 15 else ["RECOVERY_RUN"]
            return p or ["ECONOMY_RUN"]

        day_offset = (d - self.as_of).days
        bio_hi_ok = True
        bio_red_horizon = 4
        if self.wellness_summary is not None and getattr(self.wellness_summary, "has_data", False):
            caution_h = int(getattr(self.wellness_summary, "caution_horizon_days", 2))
            bio_red_horizon = max(4, caution_h)
            if not getattr(self.wellness_summary, "high_intensity_allowed", True) and 0 <= day_offset <= caution_h:
                # Multi-day autonomic caution (yellow/red): protect across full caution_horizon_days
                bio_hi_ok = False
            elif getattr(self.wellness_summary, "acute_today_only", False) and day_offset == 0:
                # Isolated 1-night short sleep or 1-day RHR spike (Craven 2022 / Walsh 2021): Day 0 only!
                bio_hi_ok = False

        short_cap_econ = ["ECONOMY_RUN"] if (cap is not None and cap <= 28) else []
        tight_wk_budget = (
            self.week_target_mins[wi] / max(1, self.week_target_runs[wi])
        ) < 28.5
        if tight_wk_budget and not short_cap_econ:
            short_cap_econ = ["ECONOMY_RUN"]

        if self.returning_from_break:
            if run_index_from_start == 0 or hot:
                return _apply_filters(["EASY_RUN", "ECONOMY_RUN"])
            if run_index_from_start == 1:
                # Run #2 after a 10+ day break (cool weather): easy aerobic + optional low-fatigue strides
                return _apply_filters(["EASY_RUN", "STRIDES_EASY", "ECONOMY_RUN"])

        if pre_match >= 60:
            return _apply_filters(["EASY_RUN", "RECOVERY_RUN"] + short_cap_econ)
        if post_24h >= 40:
            return _apply_filters(["RECOVERY_RUN", "ECONOMY_RUN", "EASY_RUN"])
        if self.week_match_mins[wi] >= 135:
            return _apply_filters(["RECOVERY_RUN", "ECONOMY_RUN", "EASY_RUN"])

        if wi == 0 and self.latest_readiness and self.latest_readiness.soreness == 2:
            return _apply_filters(["RECOVERY_RUN", "ECONOMY_RUN"])
        if wi == 0 and self.snap.risk_band == "red":
            return _apply_filters(["RECOVERY_RUN", "ECONOMY_RUN"])
        # Plews & Kiviniemi HRV-guided rule: protect across FULL caution_horizon_days (even across Monday boundary!)
        if (
            0 <= day_offset <= bio_red_horizon
            and self.wellness_summary is not None
            and getattr(self.wellness_summary, "has_data", False)
            and not getattr(self.wellness_summary, "intensity_allowed", True)
        ):
            return _apply_filters(["RECOVERY_RUN", "ECONOMY_RUN", "EASY_RUN"])
        if phase == "recovery":
            return _apply_filters(["RECOVERY_RUN", "ECONOMY_RUN", "EASY_RUN"])
        if phase == "taper":
            # Bosquet et al. (2007, MSSE): maintain frequency & short moderate/threshold intensity touch during taper!
            days_to_race = self._days_to_race(d)
            if (
                days_to_race >= 4
                and bio_hi_ok
                and not hot
                and pre_match < 40
                and post_48h < 60
                and self.snap.risk_band in ("green", "yellow")
                and eff_cap >= 28
            ):
                return _apply_filters(["SUB_THRESHOLD_CRUISE", "PROGRESSION_RUN", "STRIDES_EASY", "EASY_RUN"] + short_cap_econ)
            return _apply_filters(["STRIDES_EASY", "EASY_RUN", "ECONOMY_RUN"])
        if phase == "deload":
            if is_long_slot and pre_match < 40:
                return _apply_filters(["LONG_RUN", "EASY_RUN"])
            # Mujika & Padilla (2000): short 20-25m Strides/Economy sessions preserve rhythm while shedding fatigue
            return _apply_filters(["EASY_RUN", "STRIDES_EASY", "ECONOMY_RUN"])

        # Joint-run awareness: faster partner runs Easy on shared day so quality stays on solo day!
        if d in self.joint_run_dates and self.joint_is_faster and not req:
            if is_long_slot and pre_match < 40:
                return _apply_filters(["LONG_RUN", "EASY_RUN"] + short_cap_econ)
            return _apply_filters(["EASY_RUN", "STRIDES_EASY"] + short_cap_econ)

        if is_long_slot and pre_match < 40 and req not in ("FILTER:EASY_ONLY", "FILTER:NO_LONG", "FILTER:INTERVALS"):
            lr_pool = ["LONG_RUN", "EASY_RUN"] + short_cap_econ
            # Allow explicit LONG_RUN_STEADY only in build/peak when healthy, green, >=55m, and no football next day
            if (
                phase in ("build", "peak")
                and self.week_target_lr_mins[wi] >= 55
                and eff_cap >= 55
                and self.snap.risk_band == "green"
                and bio_hi_ok
                and not hot
                and post_48h < 60
            ):
                lr_pool.insert(1, "LONG_RUN_STEADY")
            return _apply_filters(lr_pool)

        if hot:
            return _apply_filters(["EASY_RUN"] + short_cap_econ)

        # Normal base / build / peak non-long run palette
        pool = ["EASY_RUN", "STRIDES_EASY"]
        yellow_caution = self.snap.risk_band == "yellow" or (
            self.wellness_summary is not None
            and getattr(self.wellness_summary, "has_data", False)
            and getattr(self.wellness_summary, "status_band", "") == "yellow"
        )
        if self.prefs.allow_economy_micro_runs and (
            (cap is not None and cap <= 28)
            or yellow_caution
            or self.prefs.runs_per_week >= 4
        ):
            pool.append("ECONOMY_RUN")
        # Time-capped 20-29m days (e.g. Wed max 20m): allow Progression Run (safe gradual build into Z3 steady)
        # alongside Strides Easy & Economy Run when athlete is healthy/green; keep Z4/VO2max >= 28-34m (warm-up safety).
        if eff_cap >= 20 and self.snap.risk_band in ("green", "yellow") and pre_match < 40:
            if eff_cap >= 28 or (self.snap.risk_band == "green" and bio_hi_ok):
                pool.append("PROGRESSION_RUN")
        if eff_cap >= 28 and self.snap.risk_band in ("green", "yellow") and pre_match < 40:
            pool.append("SUB_THRESHOLD_CRUISE")
        if (
            bio_hi_ok
            and eff_cap >= 34
            and phase in ("build", "peak")
            and self.snap.risk_band == "green"
            and pre_match < 40
            and post_48h < 60
        ):
            pool.append("THRESHOLD_INTERVALS")
        if (
            bio_hi_ok
            and eff_cap >= 34
            and phase == "peak"
            and self.prefs.goal.goal_type in ("5k", "10k")
            and self.snap.risk_band == "green"
            and pre_match < 40
            and post_48h < 60
        ):
            pool.append("VO2MAX_INTERVALS")
        if (
            self.assessment_due
            and wi <= 1
            and self.snap.risk_band == "green"
            and pre_match < 40
            and post_48h < 60
            and (not self.race_date or self._days_to_race(d) > 14)
        ):
            pool.append(self.assessment_due)
        return _apply_filters(pool)

    def _clamp_dur(
        self,
        wtype: str,
        minutes: int,
        d: date,
        max_30d_cap: int | None = None,
    ) -> int:
        """Safe duration for this day; an explicit minimum from the athlete goes before the guardrails."""
        return max(self.requested_min(d), self._guarded_dur(wtype, minutes, d, max_30d_cap))

    def _guarded_dur(
        self,
        wtype: str,
        minutes: int,
        d: date,
        max_30d_cap: int | None = None,
    ) -> int:
        if wtype == "RACE":
            g = (self.season.race_on(d) if self.season else None) or self.prefs.goal
            if g.target_time_sec:
                return max(15, int(round(g.target_time_sec / 60.0)))
            if g.custom:  # always a season then
                return max(15, int(round(expected_seconds(g, self.snap) / 60.0)))
            return {"5k": 28, "10k": 55, "half_marathon": 120, "marathon": 250}.get(g.goal_type, 45)
        if wtype == "ASSESSMENT_6MIN":
            return 26
        _, _, _, _, t_min, t_max = TYPE_SPECS[wtype]
        cap = self.day_cap_min.get(d)
        wi_d = self.day_to_week.get(d, 0)
        if wi_d in self.lean_weeks:
            t_min = min(t_min, self._short_run())
        elif self.season and self.prefs.runs_per_week <= 3 and self.week_target_lr_mins[wi_d] and not self._chosen_type(d):
            week = self.season.week(self.weeks[wi_d][0])
            if week and week.kind == "easier":  # a lighter week: no run longer than its shorter longest run
                t_max = min(t_max, max(t_min, self.week_target_lr_mins[wi_d] + 4))
        if self.season and wtype in LONG_RUN_TYPES and self.week_target_lr_mins[wi_d] and not self._chosen_type(d):
            # on yellow the long run is held, and in a small week there are no minutes to stretch it
            slack = 0 if self.snap.risk_band == "yellow" or wi_d in self.lean_weeks else 4
            t_max = max(t_min, self.week_target_lr_mins[wi_d] + slack)  # the milestone, also above 130 min for a marathon
        phase_d, _ = self.week_phases[wi_d]
        # On healthy uncapped open days at <=3x/wk, keep STRIDES_EASY & PROGRESSION_RUN >= 28m (no unrequested micro-runs).
        # Allow shorter 20-25m sessions on open days during deload/taper/recovery, yellow+ caution, post-break, or >=4x/wk.
        short_open_ok = (
            phase_d in ("deload", "taper", "recovery")
            or self.snap.risk_band in ("yellow", "orange", "red")
            or self.returning_from_break
            or self.prefs.runs_per_week >= 4
        )
        if cap is None:
            if wtype == "PROGRESSION_RUN":
                t_min = max(t_min, 28)
            elif wtype == "STRIDES_EASY":
                t_min = max(t_min, 20 if short_open_ok else 28)
            elif wtype in LONG_RUN_TYPES and self.snap.recent_longest_min_30d >= 45.0 and not self._back_from_break_for_custom():
                t_min = max(t_min, 38)
        eff_cap = cap if cap is not None else t_max
        # Apply physiological duration ceilings around football matches
        pre_match = self.match_map.get(d + timedelta(days=1), 0)
        post_24h = self.match_map.get(d - timedelta(days=1), 0)
        if post_24h >= 60:
            eff_cap = min(eff_cap, 28)
        elif post_24h >= 40 or pre_match >= 60:
            eff_cap = min(eff_cap, 35)
        elif pre_match >= 40:
            eff_cap = min(eff_cap, 42)
        # The same ceilings around a big jump in duration
        if not self._chosen_type(d):
            if self._after_jump(d):
                eff_cap = min(eff_cap, 28)
            elif self._before_jump(d):
                eff_cap = min(eff_cap, 35)
        # Bosquet (2007) taper session ceilings: keep taper sessions crisp, never fatigued
        if phase_d == "taper":
            days_to_r = self._days_to_race(d)
            if days_to_r <= 3:
                eff_cap = min(eff_cap, 28)
            elif days_to_r <= 7:
                eff_cap = min(eff_cap, 34)
            else:
                eff_cap = min(eff_cap, 44)
        ov_d = self.overrides.get(d)
        explicit_lr_ov = bool(ov_d and ov_d.requested_workout_type == "LONG_RUN")
        if max_30d_cap is not None and not explicit_lr_ov:
            eff_cap = min(eff_cap, max_30d_cap)
        eff_t_min = t_min
        if phase_d == "taper" and wtype in ("EASY_RUN", "STRIDES_EASY"):
            eff_t_min = 24
        elif wtype == "ECONOMY_RUN" and cap is None and pre_match < 60 and post_24h < 40 and phase_d not in ("recovery", "taper"):
            # On an uncapped open day (constrained transition week), keep Economy Run >= 24 min (never a 15m micro-run!)
            eff_t_min = 24
        lo = max(
            self.prefs.min_run_minutes if wtype not in ("RECOVERY_RUN", "ECONOMY_RUN") else 15,
            min(eff_t_min, eff_cap),
        )
        hi = min(t_max, eff_cap)
        if cap is not None:
            hi = min(hi, cap)
            lo = min(lo, hi)
        if lo > hi:
            return hi
        return max(lo, min(hi, int(round(minutes))))

    def simulate_and_score(self, schedule: dict[date, tuple[str, int]]) -> ScoreBreakdown:
        """Forward-simulate 21 days of Dual-Load physiology and compute multi-objective score."""
        self.eval_count += 1

        # Dual-load state
        cv_ctl = self.snap.ctl
        cv_atl = self.snap.atl
        mech_ctl = self.snap.mech_ctl
        mech_atl = self.snap.mech_atl
        # Pre-populate Week 0 Monday..as_of-1 loads from exact prior_6d_loads so microcycle ACWR is 100% exact
        week_cv_load = [0.0] * len(self.weeks)
        week_mech_load = [0.0] * len(self.weeks)
        week_start_cv_ctl = [cv_ctl] * len(self.weeks)
        week_start_mech_ctl = [mech_ctl] * len(self.weeks)
        if self.prior_6d_loads and len(self.prior_6d_loads) == 6:
            w0_set = set(self.weeks[0])
            for idx_p, k_back in enumerate(range(6, 0, -1)):
                d_prev = self.as_of - timedelta(days=k_back)
                if d_prev in w0_set:
                    week_cv_load[0] += float(self.prior_6d_loads[idx_p][0])
                    week_mech_load[0] += float(self.prior_6d_loads[idx_p][1])

        peak_cv_acwr = 0.0
        peak_mech_acwr = 0.0
        hard_violations = 0
        safety_pen = 0.0
        last_hard_date = self.as_of - timedelta(days=max(1, self.snap.days_since_last_hard))
        last_long_run_date: date | None = None
        if self.recent_run_history:
            # Athlete-relative threshold avoids missing shorter beginner long runs (34-44m)
            # while preventing a faster runner's 46m easy/sub-threshold run from triggering false spacing violations.
            base_longest = self.snap.recent_longest_min_30d or 45.0
            lr_hist_thresh = max(34.0, min(52.0, base_longest * 0.88))
            prev_longs = [rd for (rd, dur_m) in self.recent_run_history if rd < self.as_of and dur_m >= lr_hist_thresh]
            if prev_longs:
                last_long_run_date = max(prev_longs)

        total_min = 0
        train_non_race_min = 0
        easy_min = 0.0
        train_easy_min = 0.0
        quality_min = 0.0
        sub_t_count = 0
        strides_count = 0
        long_count = 0
        vo2_count = 0
        assessment_count = 0

        daily_cv_loads: list[float] = []
        # Rolling daily load buffer seeded with prior 6d loads for cross-week 4-day binge protection
        rolling_cv_buf: list[float] = [float(p[0]) for p in self.prior_6d_loads] if (self.prior_6d_loads and len(self.prior_6d_loads) == 6) else []
        rolling_mech_buf: list[float] = [float(p[1]) for p in self.prior_6d_loads] if (self.prior_6d_loads and len(self.prior_6d_loads) == 6) else []
        week_mins = [0.0] * len(self.weeks)
        week_non_race_mins = [0.0] * len(self.weeks)
        week_max_dur = [0] * len(self.weeks)
        week_lr_dur = [0] * len(self.weeks)
        week_non_lr_max = [0] * len(self.weeks)
        week_runs = [0] * len(self.weeks)
        week_hard = [0] * len(self.weeks)
        week_stimulus = [0] * len(self.weeks)  # Quality OR Strides neuromuscular stimulus per week
        week_types: list[list[str]] = [[] for _ in self.weeks]
        scheduled_order: list[tuple[date, str, int]] = []
        sim_runs_30d: list[tuple[date, int]] = []
        taper_quality_count = 0

        race_tsb: float | None = None

        for d in self.all_days:
            wi = self.day_to_week[d]
            phase, _ = self.week_phases[wi]
            entry = schedule.get(d)
            m_cv, m_mech = self.match_loads.get(d, (0.0, 0.0))
            match_mins_today = self.match_map.get(d, 0)

            if entry is None:
                c_load, m_load = m_cv, m_mech
                if match_mins_today >= 45:
                    last_hard_date = d
            else:
                wtype, mins = entry
                r_cv, r_mech = _fast_loads(wtype, mins, self.easy_speed_m_min, self.cv_rate_per_min)
                c_load, m_load = r_cv + m_cv, r_mech + m_mech
                _, _, is_hard, is_easy, _, _ = TYPE_SPECS[wtype]
                scheduled_order.append((d, wtype, mins))

                total_min += mins
                week_mins[wi] += mins
                if wtype != "RACE":
                    week_non_race_mins[wi] += mins
                    week_max_dur[wi] = max(week_max_dur[wi], mins)
                    if wtype in LONG_RUN_TYPES:
                        week_lr_dur[wi] = max(week_lr_dur[wi], mins)
                    else:
                        week_non_lr_max[wi] = max(week_non_lr_max[wi], mins)
                    train_non_race_min += mins
                week_runs[wi] += 1
                week_types[wi].append(wtype)

                # True Time-in-Zone accounting (Seiler / Festa 2020): count actual easy minutes (WU/CD/recoveries)
                efrac = EASY_TIME_FRACTION.get(wtype, 1.0 if is_easy else 0.58)
                easy_min += mins * efrac
                if wtype != "RACE":
                    train_easy_min += mins * efrac
                quality_min += mins * (1.0 - efrac)
                if not is_easy:
                    week_hard[wi] += 1
                    if phase == "taper" and wtype in ("SUB_THRESHOLD_CRUISE", "PROGRESSION_RUN"):
                        taper_quality_count += 1
                if (not is_easy) or wtype == "STRIDES_EASY":
                    week_stimulus[wi] += 1

                if wtype == "SUB_THRESHOLD_CRUISE":
                    sub_t_count += 1
                elif wtype == "STRIDES_EASY":
                    strides_count += 1
                elif wtype in LONG_RUN_TYPES:
                    long_count += 1
                elif wtype == "VO2MAX_INTERVALS":
                    vo2_count += 1
                elif wtype in ("ASSESSMENT_6MIN", "ASSESSMENT_ECONOMY"):
                    assessment_count += 1

                # Hard spacing constraint by exact calendar-date gap (48h = gap_days >= 2, e.g. Wed -> Fri -> Sun!)
                is_stressful = is_hard or wtype in LONG_RUN_TYPES
                if is_stressful:
                    gap_hard = (d - last_hard_date).days
                    if gap_hard < 2 and wtype != "RACE":
                        hard_violations += 1
                        safety_pen += 28.0
                    elif gap_hard < self.twin.personal_hard_gap_days and wtype != "RACE":
                        safety_pen += 3.5  # Soft preference when personal tau_atl > 8d, without blocking Wed+Fri
                    last_hard_date = d
                elif match_mins_today >= 45:
                    last_hard_date = d

                # Duration-based 5-day long-run spacing across week boundaries (prevents Sat EASY 62m -> Mon LONG 68m!)
                lr_dur_thresh = max(50, int(round(0.85 * max(self.week_target_lr_mins[wi], 50))))
                is_lr_equiv = (wtype in LONG_RUN_TYPES) or (wtype != "RACE" and mins >= lr_dur_thresh)
                if is_lr_equiv:
                    if last_long_run_date is not None and (d - last_long_run_date).days < 5:
                        hard_violations += 1
                        safety_pen += 28.0
                    # Cardiac-drift gating: when stream Pa:Hr decoupling > 6%, consolidate aerobic durability before extending LONG_RUN
                    if (
                        wtype in LONG_RUN_TYPES
                        and self.twin.avg_decoupling_pct is not None
                        and self.twin.avg_decoupling_pct > 6.0
                        and self.snap.recent_longest_min_30d >= 35.0
                        and mins > self.snap.recent_longest_min_30d + 2.0
                    ):
                        safety_pen += (mins - self.snap.recent_longest_min_30d) * 1.2
                    last_long_run_date = d

                # Football match proximity safety rules (MD-1, MD+1, MD+2)
                pre_m = self.match_map.get(d + timedelta(days=1), 0)
                post_24 = self.match_map.get(d - timedelta(days=1), 0)
                post_48 = self.match_map.get(d - timedelta(days=2), 0)
                if post_24 >= 60 and wtype != "RECOVERY_RUN" and wtype != "RACE":
                    hard_violations += 1
                    safety_pen += 32.0
                if pre_m >= 60 and (is_hard or wtype in LONG_RUN_TYPES or mins > 38) and wtype != "RACE":
                    hard_violations += 1
                    safety_pen += 28.0
                if post_48 >= 60 and wtype in ("VO2MAX_INTERVALS", "THRESHOLD_INTERVALS", "ASSESSMENT_6MIN"):
                    hard_violations += 1
                    safety_pen += 26.0
                elif post_48 >= 60 and wtype in ("SUB_THRESHOLD_CRUISE", "PROGRESSION_RUN", "STRIDES_EASY", "LONG_RUN_STEADY"):
                    safety_pen += 6.5  # Prefer MD+3..MD+5 (Wed-Fri) for quality after 90m match

                # Nielsen et al. (2025, BJSM) 30-day rolling single-session spike guardrail across ALL non-race workouts!
                ov_d = self.overrides.get(d)
                explicit_lr_ov = bool(ov_d and ov_d.requested_workout_type in LONG_RUN_TYPES)
                if wtype != "RACE" and not explicit_lr_ov:
                    safe_30d_cap = self._safe_session_cap_for_day(d, sim_runs_30d)
                    if mins > safe_30d_cap:
                        over_m = mins - safe_30d_cap
                        safety_pen += over_m * 5.5
                        if mins > safe_30d_cap + 2:
                            hard_violations += 1
                if wtype != "RACE":
                    sim_runs_30d.append((d, mins))

                # Heat / detraining safety check
                if self.is_hot_day.get(d, False) and is_hard and wtype != "RACE":
                    hard_violations += 1
                    safety_pen += 30.0
                if phase == "deload" and is_hard:
                    safety_pen += 22.0
                if phase == "taper" and wtype in ("THRESHOLD_INTERVALS", "VO2MAX_INTERVALS", "LONG_RUN", "LONG_RUN_STEADY"):
                    safety_pen += 18.0

                # Record race day TSB (before race load)
                if d in self.race_dates:
                    race_tsb = cv_ctl - cv_atl

            if d == self.weeks[wi][0]:
                week_start_cv_ctl[wi] = cv_ctl
                week_start_mech_ctl[wi] = mech_ctl
            week_cv_load[wi] += c_load
            week_mech_load[wi] += m_load

            # Advance Dual-Load EWMA (for CTL & instantaneous TSB)
            cv_ctl = cv_ctl + self.k_cv_ctl * (c_load - cv_ctl)
            cv_atl = cv_atl + self.k_cv_atl * (c_load - cv_atl)
            mech_ctl = mech_ctl + self.k_mech_ctl * (m_load - mech_ctl)
            mech_atl = mech_atl + self.k_mech_atl * (m_load - mech_atl)

            daily_cv_loads.append(c_load)
            rolling_cv_buf.append(c_load)
            rolling_mech_buf.append(m_load)
            # Synchronous cross-week 4-day & 6-day rolling acute binge guards (prevents Sat->Mon double
            # bursts AND Wed->Sat->Mon 6-day triple clustering without aliasing normal 7-day Sat->Sat repeats!)
            if d not in self.race_dates and entry is not None:
                cv_ref_d = max(11.5, cv_ctl)
                mech_ref_d = max(11.5, mech_ctl)
                if len(rolling_cv_buf) >= 4:
                    cv_4d = sum(rolling_cv_buf[-4:])
                    mech_4d = sum(rolling_mech_buf[-4:])
                    cap_4d = min(1.26, self.cv_acwr_cap - 0.08)
                    if cv_4d > cv_ref_d * 7.0 * cap_4d:
                        binge_ex = (cv_4d / (cv_ref_d * 7.0)) - cap_4d
                        safety_pen += binge_ex * 125.0
                        if binge_ex > 0.08:
                            hard_violations += 1
                    if mech_4d > mech_ref_d * 7.0 * cap_4d:
                        binge_m = (mech_4d / (mech_ref_d * 7.0)) - cap_4d
                        safety_pen += binge_m * 130.0
                        if binge_m > 0.08:
                            hard_violations += 1
                if len(rolling_cv_buf) >= 6:
                    cv_6d = sum(rolling_cv_buf[-6:])
                    mech_6d = sum(rolling_mech_buf[-6:])
                    cap_6d = self.cv_acwr_cap + 0.05
                    cap_6d_m = self.mech_acwr_cap + 0.05
                    if cv_6d > cv_ref_d * 7.0 * cap_6d:
                        ex6 = (cv_6d / (cv_ref_d * 7.0)) - cap_6d
                        safety_pen += ex6 * 125.0
                        if ex6 > 0.08:
                            hard_violations += 1
                    if mech_6d > mech_ref_d * 7.0 * cap_6d_m:
                        ex6m = (mech_6d / (mech_ref_d * 7.0)) - cap_6d_m
                        safety_pen += ex6m * 130.0
                        if ex6m > 0.08:
                            hard_violations += 1

        # Evaluate Uncoupled Microcycle Dual-Load ACWR per Mon-Sun training week (Hulin 2016 / Impellizzeri 2020):
        # Eliminates sliding-boxcar weekday-shift aliasing (e.g. Sun Wk1 -> Fri/Sat Wk2 double-counting)
        for wi in range(len(self.weeks)):
            if self.race_dates & set(self.weeks[wi]):
                continue
            cv_ref = max(11.0, week_start_cv_ctl[wi])
            mech_ref = max(11.0, week_start_mech_ctl[wi])
            cv_acwr_w = (week_cv_load[wi] / 7.0) / cv_ref
            mech_acwr_w = (week_mech_load[wi] / 7.0) / mech_ref
            peak_cv_acwr = max(peak_cv_acwr, cv_acwr_w)
            peak_mech_acwr = max(peak_mech_acwr, mech_acwr_w)

            if cv_acwr_w > self.cv_acwr_cap:
                excess = cv_acwr_w - self.cv_acwr_cap
                safety_pen += excess * 115.0
                if excess > 0.08 and week_runs[wi] > 0:
                    hard_violations += 1
            if mech_acwr_w > self.mech_acwr_cap:
                excess = mech_acwr_w - self.mech_acwr_cap
                safety_pen += excess * 130.0
                if excess > 0.08 and week_runs[wi] > 0:
                    hard_violations += 1

        # --- 1. Fitness Gain & Taper Score (0..100, smooth without artificial top plateau) ---
        end_tsb = cv_ctl - cv_atl
        ctl_delta = cv_ctl - self.snap.ctl
        mech_delta = mech_ctl - self.snap.mech_ctl

        vol_err_pen = 0.0
        for wi in range(len(self.weeks)):
            tgt = max(25.0, self.week_target_mins[wi])
            done_w = len([d for d in self.weeks[wi] if d in self.completed_dates])
            exp_rem = min(len(self.open_days_by_week[wi]), max(0, self.week_target_runs[wi] - done_w))
            scale_w0 = (
                (exp_rem / max(1, self.prefs.runs_per_week))
                if (wi == 0 and done_w == 0 and exp_rem < self.prefs.runs_per_week and wi not in self.lean_weeks)
                else 1.0
            )
            eff_tgt = max(20.0, tgt * scale_w0)
            race_in_wk = bool(self.race_dates & set(self.weeks[wi]))
            actual_wk = week_non_race_mins[wi] if race_in_wk else week_mins[wi]
            rel_err = abs(actual_wk - eff_tgt) / max(30.0, eff_tgt)
            err_w = 46.0 if actual_wk < eff_tgt else 38.0
            vol_err_pen += min(36.0, rel_err * err_w)
            if actual_wk > eff_tgt * 1.13:
                vol_err_pen += ((actual_wk - eff_tgt * 1.13) / max(30.0, eff_tgt)) * 34.0

        # Smooth saturating curve (tanh) for CV fitness gain ONLY (never reward mechanical tissue damage as fitness!)
        # Busso (2003, MSSE): apply gentle nonlinear fatigue penalty when end_tsb sinks below -18
        raw_gain = ctl_delta * 1.0
        busso_pen = max(0.0, (-18.0 - end_tsb) * 0.65) if end_tsb < -18.0 else 0.0
        gain_bonus = 24.0 * math.tanh(max(-1.0, raw_gain) / 3.8)
        fitness_score = 72.0 + gain_bonus - busso_pen - (vol_err_pen / max(1, len(self.weeks)))
        if race_tsb is not None:
            optimal_race_tsb = min(14.0, max(4.5, 0.38 * max(10.0, self.snap.ctl)))
            tsb_dist = abs(race_tsb - optimal_race_tsb)
            fitness_score = 0.58 * fitness_score + 0.42 * max(20.0, 100.0 - tsb_dist * 3.5)
        fitness_score = max(0.0, min(99.5, fitness_score))

        # --- 2. Injury Safety Score (0..100, continuous sweet-spot curve — no flat 100 plateau) ---
        for wi in range(len(self.weeks)):
            max_h = 1 if self.prefs.runs_per_week <= 3 else 2
            if week_hard[wi] > max_h:
                safety_pen += (week_hard[wi] - max_h) * 24.0

        # Smooth proximity penalty as peak ACWR approaches cap (sweet spot <= 1.18; edge near cap penalized gently)
        dom_peak = max(peak_cv_acwr, peak_mech_acwr)
        safe_sweet_hi = min(1.18, self.mech_acwr_cap - 0.10)
        if dom_peak > safe_sweet_hi:
            safety_pen += ((dom_peak - safe_sweet_hi) ** 1.4) * 32.0
        # Slight penalty when mechanical load outpaces cardiovascular load (orthopedic mismatch)
        if peak_mech_acwr > peak_cv_acwr + 0.08:
            safety_pen += (peak_mech_acwr - peak_cv_acwr - 0.08) * 18.0
        # Extra caution if jumping straight into a >45m hard workout in week 1 after >=7d off
        if self.snap.days_since_last_run >= 7 and week_hard[0] > 0:
            safety_pen += 7.5
        # Keep safety_score unclamped internally down to -200 so even in unavoidable double-match
        # overload weeks, lighter recovery schedules strictly outrank heavier ones!
        safety_score_raw = min(99.5, 99.0 - safety_pen)
        safety_score = max(0.0, safety_score_raw)

        # --- 3. 80/20 Polarized/Pyramidal Time-in-Zone Discipline (0..100; Seiler / Festa 2020) ---
        # Computed over training workouts (excluding the competition RACE event itself so taper quality isn't starved!)
        easy_pct = (
            (train_easy_min / max(1, train_non_race_min)) * 100.0
            if train_non_race_min > 0
            else (easy_min / max(1, total_min)) * 100.0
        )
        # Phase-specific Pyramidal/Polarized TID targets (Casado 2022; Filipas 2022; Oliveira 2024)
        primary_phase = self.week_phases[0][0] if self.week_phases else "build"
        phase_easy_tgt = {"base": 87.0, "build": 84.0, "peak": 85.0}.get(primary_phase, 85.0)
        ideal_easy = max(83.0, phase_easy_tgt - (1.0 if self.prefs.runs_per_week <= 2 else 0.0))
        # Football matches already supply high-intensity intermittent stimulus -> keep running slightly more aerobic
        if any(self.match_map.get(d, 0) >= 60 for d in self.horizon_match_days):
            ideal_easy = max(ideal_easy, 86.0)
        if self.snap.risk_band in ("orange", "red"):
            ideal_easy = 96.0
        diff_easy = abs(easy_pct - ideal_easy)
        intensity_score = max(0.0, min(99.5, 99.0 - diff_easy * 1.9))
        if easy_pct < 74.0 and total_min > 0:
            intensity_score = max(0.0, intensity_score - (74.0 - easy_pct) * 2.2)

        # --- 4. Goal & Archetype Specificity (0..100, calibrated to avoid ceiling clipping) ---
        spec_score = 54.0
        if self.prefs.allow_long_runs and long_count > 0:
            lr_target = max(1, len(self.weeks) - 1)
            lr_bonus_max = 13.0 if self.prefs.goal.goal_type in ("half_marathon", "marathon") else 10.5
            spec_score += min(lr_bonus_max, (long_count / lr_target) * lr_bonus_max)
        # Progressive Long-Run Duration Specificity: measure actual LONG_RUN duration & ensure LONG_RUN is the week's longest run!
        if self.prefs.allow_long_runs and self.snap.risk_band in ("green", "yellow"):
            lr_pen_rate = 1.45 if self.prefs.goal.goal_type in ("half_marathon", "marathon") else 0.95
            lr_pen_max = 24.0
            if self.season:  # the long run is a milestone counted back from a race date
                lr_pen_rate, lr_pen_max = 2.5, 50.0
            for wi, tgt_lr in enumerate(self.week_target_lr_mins):
                if tgt_lr >= 34 and week_runs[wi] > 0:
                    eff_lr_d = week_lr_dur[wi] if week_lr_dur[wi] > 0 else (week_max_dur[wi] if week_runs[wi] == 1 else 0)
                    shortfall = tgt_lr - eff_lr_d
                    if shortfall > 2:
                        spec_score -= min(lr_pen_max, (shortfall - 2) * lr_pen_rate)
                    elif abs(shortfall) <= 4:
                        spec_score += 5.0
                if week_lr_dur[wi] > 0 and week_non_lr_max[wi] >= week_lr_dur[wi]:
                    # Never call a 36m run 'Lange Duurloop' in the same week as a 55m interval workout!
                    spec_score -= 22.0 + (week_non_lr_max[wi] - week_lr_dur[wi]) * 0.8
        # Bosquet et al. (2007, MSSE): reward maintaining 1-2 controlled intensity tune-ups during taper (even if post-peak yellow!)
        if (
            self.prefs.allow_intervals
            and self.snap.risk_band in ("green", "yellow")
            and any(self.week_phases[wi][0] == "taper" for wi in range(len(self.weeks)))
        ):
            if taper_quality_count >= 1:
                spec_score += 18.0
            else:
                spec_score -= 18.0
        if self.snap.risk_band == "green":
            # Reward structured quality & neuromuscular stimulus in normal build/base weeks (not suppressed in wk 2-3 after break!)
            if sub_t_count >= 1:
                spec_score += 11.0 if self.twin.archetype == "speedster" else 9.0
            if strides_count >= 1:
                spec_score += 8.5 if self.twin.archetype == "aerobic_diesel" else 6.5
            if self.prefs.goal.goal_type in ("5k", "10k") and vo2_count >= 1:
                spec_score += 6.0
            # Low-frequency runners (2-3x/wk) with intervals enabled benefit from 1 quality/strides stimulus
            # in each healthy build/base week (Seiler / Festa 2020 / Barnes), keeping week 1 gentle after >=7d off.
            if self.prefs.allow_intervals:
                for wi in range(len(self.weeks)):
                    ph_w = self.week_phases[wi][0]
                    if ph_w not in ("base", "build", "peak"):
                        continue
                    if wi == 0 and self.snap.days_since_last_run >= 7:
                        # Week 1 return from break: reward zero hard intervals + gentle strides if room
                        if week_hard[0] == 0:
                            spec_score += 3.0
                        if week_stimulus[0] >= 1 and week_hard[0] == 0:
                            spec_score += 3.5
                    elif week_runs[wi] >= 2:
                        if week_hard[wi] == 1:
                            spec_score += 11.5 if self.week_match_mins[wi] < 60 else 7.5
                        elif week_stimulus[wi] >= 1:
                            spec_score += 6.5
                        else:
                            # Full healthy build/base week with ZERO speed/tempo/strides stimulus
                            spec_score -= 12.0 if self.week_match_mins[wi] < 60 else 6.0
                # In a deload week, gentle strides keep neuromuscular economy sharp with near-zero fatigue
                for wi in range(len(self.weeks)):
                    if self.week_phases[wi][0] == "deload" and week_runs[wi] >= 2 and week_hard[wi] == 0 and week_stimulus[wi] >= 1:
                        spec_score += 5.0
        if self.assessment_due and assessment_count == 1 and self.snap.risk_band == "green":
            spec_score += 10.0
        elif assessment_count > 1:
            spec_score -= 30.0
        for wi in range(1, len(self.weeks)):
            if self.week_phases[wi][0] == "deload" and self.week_phases[wi - 1][0] in ("base", "build", "peak"):
                if week_mins[wi] >= week_mins[wi - 1] * 0.90:
                    spec_score -= 18.0
                else:
                    spec_score += 5.0
        if (
            len(self.weeks) >= 2
            and self.week_phases[0][0] in ("base", "build")
            and self.week_phases[1][0] in ("base", "build")
            and week_mins[0] > 0
            and 1.03 <= (week_mins[1] / week_mins[0]) <= 1.15
        ):
            spec_score += 5.0
        spec_score = max(0.0, min(99.5, spec_score))

        # --- 5. Variety & Low Monotony (0..100) ---
        variety_score = 76.0
        non_long_seq = [t for _, t, _ in scheduled_order if t not in LONG_RUN_TYPES]
        for i in range(1, len(non_long_seq)):
            if non_long_seq[i] == non_long_seq[i - 1] and non_long_seq[i] not in ("RECOVERY_RUN",):
                variety_score -= 14.0
        distinct_types = len({t for _, t, _ in scheduled_order})
        variety_score += min(18.0, distinct_types * 4.2)
        if distinct_types <= 1 and len(scheduled_order) >= 3:
            variety_score -= 22.0
        for start_i in range(0, max(1, len(daily_cv_loads) - 6), 7):
            blk = daily_cv_loads[start_i : start_i + 7]
            if len(blk) == 7 and sum(blk) > 30:
                sd = pstdev(blk)
                mono = (mean(blk) / sd) if sd > 1.0 else 2.5
                if mono > 1.6:
                    variety_score -= (mono - 1.6) * 10.0
        variety_score = max(0.0, min(99.5, variety_score))

        # --- 6. Preference & Even Rest-Spacing Fit (0..100) ---
        pref_score = 98.0
        pref_set = set(self.prefs.preferred_days)
        match_dates_set = set(self.match_map.keys())
        occ_dates = sorted(set(schedule.keys()) | self.completed_dates | match_dates_set)
        occ_set = set(occ_dates)
        for wi, wdays in enumerate(self.weeks):
            done_w = len([d for d in wdays if d in self.completed_dates])
            avail_cnt = len(self.open_days_by_week[wi])
            exp_rem = min(avail_cnt, max(0, self.week_target_runs[wi] - done_w))
            if week_runs[wi] != exp_rem:
                pref_score -= abs(week_runs[wi] - exp_rem) * 20.0

        long_run_dates: list[date] = []
        for d, (wtype, _) in schedule.items():
            wd = _wd(d)
            ov = self.overrides.get(d)
            wi_d = self.day_to_week[d]
            if pref_set and wd not in pref_set and not (ov and ov.preferred) and d not in self.race_dates:
                pref_score -= 6.5
            # Strongly prefer open uncapped days over <=22m micro-capped weekdays (e.g. Max's 15m Tue/Thu) unless forced
            cap_cur = self.day_cap_min.get(d)
            if (
                cap_cur is not None
                and cap_cur <= 22
                and wd not in pref_set
                and not (ov and ov.preferred)
                and d not in self.race_dates
            ):
                has_free_full_day = any(
                    x not in schedule
                    and (self.day_cap_min.get(x) is None or self.day_cap_min.get(x) >= 30)
                    and self.match_map.get(x - timedelta(days=1), 0) < 60
                    for x in self.open_days_by_week[wi_d]
                )
                if has_free_full_day:
                    pref_score -= 26.0
            if wtype in LONG_RUN_TYPES:
                long_run_dates.append(d)
                wi = self.day_to_week[d]
                if self.prefs.long_run_day:
                    if not self._on_long_day(d):
                        lr_day_open = any(self._on_long_day(x) for x in self.open_days_by_week[wi])
                        pref_score -= 32.0 if lr_day_open else 4.0
                    elif self.prefs.long_run_day == LONG_RUN_WEEKEND:
                        cap_d = self.day_cap_min.get(d)
                        if cap_d is not None and cap_d < 40 and any(
                            self._on_long_day(x) and (self.day_cap_min.get(x) or 120) >= 45 for x in self.open_days_by_week[wi]
                        ):
                            pref_score -= 16.0
                else:
                    # No fixed long-run day preference: reward physiologically optimal placement
                    cap_d = self.day_cap_min.get(d)
                    if cap_d is not None and cap_d < 40:
                        has_roomier = any(
                            (self.day_cap_min.get(x) or 120) >= 45
                            for x in self.open_days_by_week[wi]
                        )
                        if has_roomier:
                            pref_score -= 16.0
                    # Prefer recovery buffer around long runs (not adjacent to football or hard session)
                    if self.match_map.get(d - timedelta(days=1), 0) >= 45 or self.match_map.get(d + timedelta(days=1), 0) >= 45:
                        pref_score -= 10.0
                    for adj in (d - timedelta(days=1), d + timedelta(days=1)):
                        adj_entry = schedule.get(adj)
                        if adj_entry and adj_entry[0] in ("SUB_THRESHOLD_CRUISE", "THRESHOLD_INTERVALS", "VO2MAX_INTERVALS", "PROGRESSION_RUN", "LONG_RUN_STEADY"):
                            pref_score -= 9.0
            # Joint-run preference fit: reward keeping faster partner's shared day Easy so quality lands on solo day
            if d in self.joint_run_dates and self.joint_is_faster and TYPE_SPECS[wtype][2]:
                pref_score -= 20.0
            if self.prefs.runs_per_week <= 4 and (d - timedelta(days=1)) in occ_set:
                is_forced_pair = bool(
                    (ov and ov.preferred)
                    or d in self.race_dates
                    or len(self.open_days_by_week[wi_d]) <= self.week_target_runs[wi_d]
                )
                pref_score -= 10.0 if is_forced_pair else (30.0 if self.prefs.runs_per_week <= 3 else 14.0)
                if not is_forced_pair and self.prefs.runs_per_week <= 3 and (d - timedelta(days=1)) in schedule:
                    safety_pen_b2b = 9.0
                    safety_score_raw = max(-200.0, safety_score_raw - safety_pen_b2b)
                    safety_score = max(0.0, safety_score_raw)
            # Strong protection against running on MD+1 (24h post-match) or MD-1 (24h pre-match) when normal mid-week days are free!
            if not (ov and ov.preferred) and d not in self.race_dates:
                has_free_non_adj = any(
                    x not in schedule
                    and self.match_map.get(x - timedelta(days=1), 0) < 60
                    and self.match_map.get(x + timedelta(days=1), 0) < 60
                    and (self.day_cap_min.get(x) is None or self.day_cap_min.get(x) >= 25)
                    for x in self.open_days_by_week[wi_d]
                )
                if self.match_map.get(d - timedelta(days=1), 0) >= 60:
                    pref_score -= 42.0 if has_free_non_adj else 14.0
                if self.match_map.get(d + timedelta(days=1), 0) >= 60:
                    pref_score -= 36.0 if has_free_non_adj else 10.0

        # Ensure consecutive long runs stay well-spaced across week boundaries (especially with no fixed day)
        long_run_dates.sort()
        for i in range(1, len(long_run_dates)):
            lr_gap = (long_run_dates[i] - long_run_dates[i - 1]).days
            if lr_gap < 5:
                pref_score -= (5 - lr_gap) * 14.0
            elif lr_gap == 5:
                pref_score -= 3.0

        # Smooth rest-spacing evenness across week boundaries (including lookback to recent runs
        # AND wrap-around lookahead to the first preferred weekday of week N+1!)
        ideal_gap = 7.0 / max(1, self.prefs.runs_per_week)
        recent_anchor = [d for d in self.completed_dates if (self.as_of - d).days <= 6]
        horizon_occ = sorted(set(recent_anchor) | set(schedule.keys()))
        # Lookahead: if week N+1 starts with Monday as a preferred day, include that boundary gap
        next_day_after_end = self.end_date + timedelta(days=1)
        if _wd(next_day_after_end) in pref_set and _wd(next_day_after_end) not in set(self.prefs.unavailable_weekdays):
            if self.end_date in schedule and self.prefs.runs_per_week <= 4:
                pref_score -= 12.0  # Avoid Sun (end of week 3) -> Mon (start of week 4) back-to-back
            horizon_occ.append(next_day_after_end)
        if len(horizon_occ) >= 2:
            gap_devs = [
                abs((horizon_occ[i] - horizon_occ[i - 1]).days - ideal_gap)
                for i in range(1, len(horizon_occ))
            ]
            pref_score -= mean(gap_devs) * 3.8

        for d, ov in self.overrides.items():
            if ov.preferred and not ov.blocked and self.as_of <= d <= self.end_date:
                if d not in schedule:
                    pref_score -= 22.0
        pref_score = max(0.0, min(99.5, pref_score))

        total = (
            0.28 * fitness_score
            + 0.26 * safety_score_raw
            + 0.16 * intensity_score
            + 0.12 * spec_score
            + 0.08 * variety_score
            + 0.10 * pref_score
        )
        if hard_violations > 0:
            total -= hard_violations * 12.0

        return ScoreBreakdown(
            fitness_gain=fitness_score,
            injury_safety=safety_score,
            intensity_discipline=intensity_score,
            goal_specificity=spec_score,
            variety_stimulus=variety_score,
            preference_fit=pref_score,
            total=total,
            projected_end_ctl=cv_ctl,
            projected_end_mech_ctl=mech_ctl,
            projected_end_tsb=end_tsb,
            peak_cv_acwr=peak_cv_acwr,
            peak_mech_acwr=peak_mech_acwr,
            easy_pct=easy_pct,
            hard_violations=hard_violations,
        )

    def _pick_week_days(
        self,
        wi: int,
        rng: random.Random,
        jitter: bool = False,
        prior_chosen: set[date] | None = None,
    ) -> list[date]:
        open_d = list(self.open_days_by_week[wi])
        done_w = len([d for d in self.weeks[wi] if d in self.completed_dates])
        # A run with a requested minimum duration always counts, also when the week target is already met
        agreed = {d for d in open_d if d in self.overrides and self.overrides[d].min_minutes}
        needed = max(0, self.week_target_runs[wi] - done_w, len(agreed))
        if needed == 0 or not open_d:
            return []

        forced = [
            d for d in open_d
            if d in self.race_dates or (d in self.overrides and self.overrides[d].preferred)
        ]
        if wi in self.lean_weeks:  # few runs here: every chosen or joint day keeps its place
            forced = [d for d in open_d if self._stays(d)]
        forced.sort(key=lambda d: d not in agreed)
        if len(open_d) <= needed and not self.spaced:
            return sorted(open_d)

        picked = list(forced[:needed])
        occ = set(picked) | self.completed_dates | set(self.match_map.keys()) | (prior_chosen or set())
        pref_set = set(self.prefs.preferred_days)
        # One day gets the long-run bonus, also with the choice between Saturday and Sunday
        long_pick = max((d for d in open_d if self._on_long_day(d)), key=self._fit_for_long_run, default=None)

        def score(d: date) -> float:
            wd = _wd(d)
            sc = 0.0
            if wd in pref_set:
                sc += 35.0
            if d == long_pick:
                sc += 60.0 if wi in self.lean_weeks else 18.0  # a week laid out by rule keeps that day
            if (d - timedelta(days=1)) in occ or (d + timedelta(days=1)) in occ:
                sc -= 24.0
            # Extra avoidance for MD+1 (24h post-match) and MD-1 (24h pre-match)
            if self.match_map.get(d - timedelta(days=1), 0) >= 60:
                sc -= 48.0
            elif self.match_map.get(d - timedelta(days=1), 0) >= 40:
                sc -= 18.0
            if self.match_map.get(d + timedelta(days=1), 0) >= 60:
                sc -= 38.0
            elif self.match_map.get(d + timedelta(days=1), 0) >= 40:
                sc -= 12.0
            cap_d = self.day_cap_min.get(d)
            sc += min(8.0, (cap_d if cap_d is not None else 90) / 12.0)
            if cap_d is not None and cap_d <= 22 and wd not in pref_set and not (d in self.overrides and self.overrides[d].preferred):
                free_roomy = sum(
                    1
                    for x in open_d
                    if x not in picked
                    and (self.day_cap_min.get(x) is None or self.day_cap_min.get(x) >= 30)
                    and self.match_map.get(x - timedelta(days=1), 0) < 60
                )
                if free_roomy >= (needed - len(picked)):
                    sc -= 38.0  # Strongly avoid 15-20m micro-slots when full open days exist
                else:
                    sc -= 14.0
            if jitter:
                sc += rng.uniform(-14.0, 14.0)
            return sc

        if self.spaced:
            # When not all fit: the race first, then a day with a minimum duration
            stays = sorted((d for d in open_d if self._stays(d)), key=lambda d: (d not in self.race_dates, d not in agreed))
            forced = stays[: max(needed, len(agreed | (self.race_dates & set(open_d))))]
            taken = set(forced) | (prior_chosen or set())
            free = [d for d in open_d if not self._stays(d) and not beside(d, taken)]
            points = {d: score(d) for d in free}
            best = max(spaced_sets(free, needed - len(forced)), key=lambda c: sum(points[d] for d in c))
            return sorted([*forced, *best])

        while len(picked) < needed:
            scored = [(score(d), d) for d in open_d if d not in picked]
            scored.sort(key=lambda x: x[0], reverse=True)
            picked.append(scored[0][1])
            occ.add(scored[0][1])
        return sorted(picked)

    def _build_seed_candidate(
        self, rng: random.Random, style: str, dur_scale: float, jitter_days: bool
    ) -> dict[date, tuple[str, int]]:
        sched: dict[date, tuple[str, int]] = {}
        run_counter = 0
        prev_long_day: date | None = None
        seed_sim_runs: list[tuple[date, int]] = []

        for wi in range(len(self.weeks)):
            days = self._pick_week_days(wi, rng, jitter=jitter_days, prior_chosen=set(sched.keys()))
            if not days:
                continue
            phase, _ = self.week_phases[wi]
            done_w = len([d for d in self.weeks[wi] if d in self.completed_dates])
            exp_rem = len(days)
            scale_w0 = (
                (exp_rem / max(1, self.prefs.runs_per_week))
                if (wi == 0 and done_w == 0 and exp_rem < self.prefs.runs_per_week and wi not in self.lean_weeks)
                else 1.0
            )
            tgt_min = self.week_target_mins[wi] * scale_w0 * dur_scale

            # Pick long-run day in this week (respect explicit LONG_RUN request & NO_LONG / EASY_ONLY filters!)
            long_day: date | None = None
            non_race = [d for d in days if d not in self.race_dates]
            explicit_lr = next(
                (d for d in non_race if (self.overrides.get(d) and self.overrides[d].requested_workout_type in LONG_RUN_TYPES)),
                None,
            )
            if explicit_lr is not None:
                long_day = explicit_lr
            elif self.prefs.allow_long_runs and phase not in ("recovery", "taper") and self.week_target_lr_mins[wi] >= 33:
                eligible_lr = [
                    d for d in non_race
                    if not (
                        self.overrides.get(d)
                        and self.overrides[d].requested_workout_type in ("FILTER:EASY_ONLY", "FILTER:NO_LONG", "FILTER:INTERVALS")
                    )
                ]
                safe_lr_days = [
                    d for d in eligible_lr
                    if self.match_map.get(d + timedelta(days=1), 0) < 40
                    and self.match_map.get(d - timedelta(days=1), 0) < 40
                ]
                lr_pool = safe_lr_days if safe_lr_days else eligible_lr
                if lr_pool:
                    def _lr_candidate_score(cand: date) -> float:
                        cap_c = self.day_cap_min.get(cand)
                        sc = min(120.0, float(cap_c if cap_c is not None else 120))
                        if cap_c is not None and cap_c < 40:
                            sc -= 60.0
                        # Prefer later slot in week 0 when building from cold-start/micro history so session 1 steps up anchor first
                        if wi == 0 and self.hist_30d_max_on_day.get(cand, 0.0) < 31.0:
                            sc += (cand - days[0]).days * 3.0
                        # Prefer days not adjacent to football matches
                        if self.match_map.get(cand - timedelta(days=1), 0) >= 45:
                            sc -= 35.0
                        if self.match_map.get(cand + timedelta(days=1), 0) >= 45:
                            sc -= 35.0
                        # Ideal ~6-8 day spacing from previous long run
                        if prev_long_day is not None:
                            gap = (cand - prev_long_day).days
                            if gap < 5:
                                sc -= (5 - gap) * 35.0
                            else:
                                sc -= abs(gap - 7) * 4.0
                        if jitter_days:
                            sc += rng.uniform(-18.0, 18.0)
                        return sc

                    on_day = [d for d in lr_pool if self._on_long_day(d)]
                    if on_day:
                        long_day = on_day[0] if len(on_day) == 1 else max(on_day, key=_lr_candidate_score)
                    if long_day is None and (len(lr_pool) >= 2 or (len(lr_pool) == 1 and len(non_race) >= 1)):
                        long_day = max(lr_pool, key=_lr_candidate_score)
            if long_day is not None:
                prev_long_day = long_day

            n_non = max(1, len(non_race))
            base_lr_tgt = self.week_target_lr_mins[wi]
            lr_share = 0.58 if n_non <= 2 else (0.50 if n_non == 3 else 0.40)
            lr_min = max(base_lr_tgt, int(round(tgt_min * lr_share * min(1.04, dur_scale)))) if long_day else 0
            other_min = max(28 if phase != "taper" else 24, int(round((tgt_min - lr_min) / max(1, n_non - (1 if long_day else 0)))))

            quality_picked = False
            for d in days:
                safe_30d_d = self._safe_session_cap_for_day(d, seed_sim_runs)
                is_lr = (d == long_day) and (safe_30d_d >= 33 or d == explicit_lr)
                allowed = self._allowed_types_for_day(d, wi, is_lr, run_counter)
                if d in self.race_dates:
                    wtype = "RACE"
                    dur = self._clamp_dur(wtype, 45, d)
                elif is_lr:
                    wtype = allowed[0]
                    dur = self._clamp_dur(wtype, lr_min, d, max_30d_cap=safe_30d_d)
                else:
                    # Pick according to requested seed style
                    if style == "norwegian" and not quality_picked and "SUB_THRESHOLD_CRUISE" in allowed:
                        wtype = "SUB_THRESHOLD_CRUISE"
                        quality_picked = True
                    elif style == "pyramidal" and not quality_picked:
                        cycle = (wi + d.isocalendar().week) % 3
                        pref_order = (
                            ["STRIDES_EASY", "SUB_THRESHOLD_CRUISE", "PROGRESSION_RUN"]
                            if cycle == 0
                            else (["SUB_THRESHOLD_CRUISE", "PROGRESSION_RUN", "STRIDES_EASY"] if cycle == 1 else ["PROGRESSION_RUN", "THRESHOLD_INTERVALS", "STRIDES_EASY"])
                        )
                        wtype = next((t for t in pref_order if t in allowed), allowed[0])
                        if TYPE_SPECS[wtype][2]:
                            quality_picked = True
                    elif style == "polarized" and not quality_picked:
                        wtype = next((t for t in ("VO2MAX_INTERVALS", "THRESHOLD_INTERVALS", "SUB_THRESHOLD_CRUISE", "STRIDES_EASY") if t in allowed), allowed[0])
                        if TYPE_SPECS[wtype][2]:
                            quality_picked = True
                    elif style == "aerobic_safe":
                        wtype = next((t for t in ("EASY_RUN", "STRIDES_EASY", "ECONOMY_RUN") if t in allowed), allowed[0])
                    else:
                        wtype = rng.choice(allowed)
                    dur = self._clamp_dur(wtype, other_min, d, max_30d_cap=safe_30d_d)
                sched[d] = (wtype, dur)
                if wtype != "RACE":
                    seed_sim_runs.append((d, dur))
                run_counter += 1
        return sched

    def _mutate(
        self, sched: dict[date, tuple[str, int]], rng: random.Random
    ) -> dict[date, tuple[str, int]]:
        cand = dict(sched)
        if not cand:
            return cand

        op = rng.random()
        sorted_days = sorted(cand.keys())

        def _prior_runs_before(target_d: date, m_sched: dict[date, tuple[str, int]]) -> list[tuple[date, int]]:
            return [(x, m) for x, (t, m) in sorted(m_sched.items()) if x < target_d and t != "RACE"]

        if op < 0.42:
            # Mutate workout type on a non-race day
            idx = rng.randrange(len(sorted_days))
            d = sorted_days[idx]
            wi = self.day_to_week[d]
            cur_type, cur_min = cand[d]
            safe_30d_d = self._safe_session_cap_for_day(d, _prior_runs_before(d, cand))
            week_has_lr = any(
                t in LONG_RUN_TYPES for x, (t, _) in cand.items() if self.day_to_week[x] == wi
            )
            is_lr = (cur_type in LONG_RUN_TYPES or (
                self.prefs.allow_long_runs
                and not week_has_lr
                and (not self.prefs.long_run_day or self._on_long_day(d))
            )) and safe_30d_d >= 33
            allowed = self._allowed_types_for_day(d, wi, is_lr, idx)
            if len(allowed) > 1:
                new_type = rng.choice(allowed)
                cand[d] = (new_type, self._clamp_dur(new_type, cur_min, d, max_30d_cap=safe_30d_d))
        elif op < 0.80:
            # Mutate duration (+/- 3, 5, 8 min)
            d = rng.choice(sorted_days)
            cur_type, cur_min = cand[d]
            safe_30d_d = self._safe_session_cap_for_day(d, _prior_runs_before(d, cand))
            delta = rng.choice([-8, -5, -3, 3, 5, 8])
            if cur_type in LONG_RUN_TYPES and safe_30d_d < 33:
                cur_type = "EASY_RUN"
            cand[d] = (cur_type, self._clamp_dur(cur_type, cur_min + delta, d, max_30d_cap=safe_30d_d))
        else:
            # Swap a workout onto another open day in the same week (including LONG_RUN when no fixed day!)
            d = rng.choice(sorted_days)
            cur_type, cur_min = cand[d]
            weekend = self.prefs.long_run_day == LONG_RUN_WEEKEND
            lock_lr = cur_type in LONG_RUN_TYPES and bool(self.prefs.long_run_day) and not weekend
            if (
                d in self.race_dates
                or lock_lr
                or (d in self.overrides and self.overrides[d].preferred)
                or ((self.spaced or self.day_to_week[d] in self.lean_weeks) and self._stays(d))
            ):
                return cand
            wi = self.day_to_week[d]
            free_days = [x for x in self.open_days_by_week[wi] if x not in cand]
            if self.spaced:
                free_days = [x for x in free_days if self._stays(x) or not beside(x, cand.keys() - {d})]
            if weekend and cur_type in LONG_RUN_TYPES and self._on_long_day(d):
                free_days = [x for x in free_days if self._on_long_day(x)]  # only between Saturday and Sunday
            if free_days:
                dst = rng.choice(free_days)
                cand.pop(d)
                safe_30d_dst = self._safe_session_cap_for_day(dst, _prior_runs_before(dst, cand))
                new_idx = sum(1 for x in cand if x < dst)
                allowed_dst = self._allowed_types_for_day(
                    dst, wi, (cur_type in LONG_RUN_TYPES and safe_30d_dst >= 33), new_idx
                )
                new_t = cur_type if cur_type in allowed_dst else allowed_dst[0]
                cand[dst] = (new_t, self._clamp_dur(new_t, cur_min, dst, max_30d_cap=safe_30d_dst))
        return cand

    def vary(self, sched: dict[date, tuple[str, int]]) -> dict[date, tuple[str, int]]:
        """Not the same session (kind and duration) twice in a row, when another one is just as safe.

        The other one is equally hard or lighter, never longer and with no worse safety score. With moderate recovery
        or complaints it is never a heavier kind. Nothing there: the repeat stays.
        """
        sched = dict(sched)
        careful = self.snap.risk_band != "green" or bool(self.latest_readiness and self.latest_readiness.soreness)
        days = sorted(sched)
        for i in range(1, len(days)):
            d = days[i]
            kind, mins = sched[d]
            if sched[d] != sched[days[i - 1]] or kind not in VARIETY_GROUPS or self._stays(d) or self._chosen_type(d) or (
                self.day_to_week[d] in self.lean_weeks
            ):
                continue
            group = VARIETY_GROUPS[kind]
            allowed = self._allowed_types_for_day(d, self.day_to_week[d], False, i)
            cap = self._safe_session_cap_for_day(d, [(x, sched[x][1]) for x in days[:i] if sched[x][0] != "RACE"])
            before = self.simulate_and_score(sched)
            found: list[tuple[int, int, str]] = []
            for rank, other in enumerate(group):
                step = rank - group.index(kind)
                # A lighter kind is always possible; a heavier one only when the day allows it and all is well
                if not step or (step > 0 and (careful or other not in allowed)):
                    continue
                if other == "ECONOMY_RUN" and not self.prefs.allow_economy_micro_runs:
                    continue
                dur = self._clamp_dur(other, mins, d, max_30d_cap=cap)
                if dur > mins:
                    continue
                after = self.simulate_and_score({**sched, d: (other, dur)})
                if after.hard_violations <= before.hard_violations and after.injury_safety >= before.injury_safety - 0.5:
                    found.append((dur, -abs(step), other))
            if found:  # the one that keeps the most minutes, then the closest kind
                dur, _, other = max(found)
                sched[d] = (other, dur)
        return sched

    def optimize(
        self, beam_seeds: int = 180, annealing_steps: int = 1600
    ) -> tuple[dict[date, tuple[str, int]], OptimizationReport]:
        """Run 2-phase Beam Search + Guided Simulated Annealing optimization."""
        t0 = time.perf_counter()
        rng = _deterministic_rng(self.athlete, self.as_of, self.snap)

        styles = ["pyramidal", "norwegian", "polarized", "aerobic_safe", "random"]
        scales = [0.88, 0.96, 1.0, 1.06, 1.12]

        # Phase 1: Diverse beam generation
        beam: list[tuple[ScoreBreakdown, dict[date, tuple[str, int]]]] = []
        for i in range(beam_seeds):
            style = styles[i % len(styles)]
            scale = scales[(i // len(styles)) % len(scales)]
            jitter = i >= len(styles) * len(scales)
            cand = self._build_seed_candidate(rng, style, scale, jitter)
            sb = self.simulate_and_score(cand)
            beam.append((sb, cand))

        beam.sort(key=lambda x: x[0].total, reverse=True)
        top_elites = beam[:8]

        best_sb, best_sched = top_elites[0]
        runner_up_sb: ScoreBreakdown = top_elites[1][0] if len(top_elites) > 1 else best_sb
        runner_up_sched: dict[date, tuple[str, int]] = top_elites[1][1] if len(top_elites) > 1 else best_sched

        def _strategy_signature(s: dict[date, tuple[str, int]]) -> tuple:
            """Compare distinct workout-type strategies (not just shifting 1 day)."""
            return tuple(t for _, (t, _) in sorted(s.items()))

        best_sig = _strategy_signature(best_sched)
        # Find best runner-up with a genuinely different workout-type strategy
        runner_up_sb = best_sb
        runner_up_sched = best_sched
        for sb_b, sc_b in beam:
            if _strategy_signature(sc_b) != best_sig:
                runner_up_sb, runner_up_sched = sb_b, sc_b
                break

        # Phase 2: Multi-start Guided Simulated Annealing from top elites
        starts = min(4, len(top_elites))
        steps_per_start = max(150, annealing_steps // starts)

        for start_idx in range(starts):
            cur_sb, cur_sched = top_elites[start_idx]
            temp = 6.5
            cooling = (0.12 / temp) ** (1.0 / steps_per_start)

            for _ in range(steps_per_start):
                nxt_sched = self._mutate(cur_sched, rng)
                nxt_sb = self.simulate_and_score(nxt_sched)
                delta = nxt_sb.total - cur_sb.total
                if delta >= 0 or rng.random() < math.exp(delta / max(0.05, temp)):
                    cur_sb, cur_sched = nxt_sb, nxt_sched
                    cur_sig = _strategy_signature(cur_sched)
                    if cur_sb.total > best_sb.total:
                        if cur_sig != best_sig:
                            runner_up_sb, runner_up_sched = best_sb, best_sched
                        best_sb, best_sched = cur_sb, cur_sched
                        best_sig = cur_sig
                    elif cur_sig != best_sig and (
                        _strategy_signature(runner_up_sched) == best_sig
                        or cur_sb.total > runner_up_sb.total
                    ):
                        runner_up_sb, runner_up_sched = cur_sb, cur_sched
                temp *= cooling

        self._add_held_back_weeks(best_sched)
        if self.lean_weeks:
            best_sched = self._shape_small_weeks(best_sched)
            best_sb = self.simulate_and_score(best_sched)
        runtime_ms = int(round((time.perf_counter() - t0) * 1000))

        # Clamp display total cleanly to [0, 100] only after optimization has ranked all candidates
        disp_best = max(0.0, min(100.0, best_sb.total))
        disp_runner = max(0.0, min(100.0, runner_up_sb.total))
        best_sb.total = disp_best
        margin = max(0.0, disp_best - disp_runner)
        winner_types = [t for _, (t, _) in sorted(best_sched.items())]
        runner_types = [t for _, (t, _) in sorted(runner_up_sched.items())]
        has_sub_t = "SUB_THRESHOLD_CRUISE" in winner_types
        has_strides = "STRIDES_EASY" in winner_types
        reasons = [
            "Van de schema's die de app heeft uitgeprobeerd past dit het best bij haar eigen rekenregels.",
            _load_note(best_sb, self.cv_acwr_cap, self.mech_acwr_cap, bool(self.race_date)),
        ]
        ctl_change = best_sb.projected_end_ctl - self.snap.ctl
        trend = "meer training gewend bent dan nu" if ctl_change >= 1 else (
            "minder training gewend bent dan nu" if ctl_change <= -1 else "ongeveer evenveel training gewend bent als nu"
        )
        reasons.append(f"Schatting: aan het eind van deze periode zie je dat je {trend}.")
        easy = 5 * round(best_sb.easy_pct / 5)
        mix = "Bijna al je looptijd is rustig." if easy >= 95 else f"Ongeveer {easy:.0f}% van je looptijd is rustig."
        extras = (["stevige maar beheerste blokken"] if has_sub_t else []) + (["korte versnellingen"] if has_strides else [])
        if extras:
            mix += f" Daarnaast zitten er {' en '.join(extras)} in."
        reasons.append(mix)
        if self.horizon_match_days:
            sport_nm = self.prefs.external_sport.sport_name.lower()
            reasons.append(
                f"De app telt {len(self.horizon_match_days)}× {sport_nm}wedstrijd mee in je belasting "
                f"en probeert daaromheen rustig te plannen."
            )
        nice = {
            "SUB_THRESHOLD_CRUISE": "stevige maar beheerste blokken",
            "PROGRESSION_RUN": "een loop die steeds iets sneller gaat",
            "THRESHOLD_INTERVALS": "stevige intervallen",
            "VO2MAX_INTERVALS": "korte snelle intervallen",
            "STRIDES_EASY": "een rustige loop met versnellingen",
            "EASY_RUN": "een extra rustige duurloop",
            "ECONOMY_RUN": "een korte ontspannen loop",
            "LONG_RUN": "een lange rustige duurloop",
            "LONG_RUN_STEADY": "een lange duurloop met een steviger slot",
        }
        only_runner = [nice[t] for t in runner_types if t in nice and t not in winner_types]
        alt_label = only_runner[0] if only_runner else "een andere indeling"
        diff_note = f"Ook bekeken: een schema met {alt_label}. Volgens de rekenregels van de app paste dat minder goed."

        report = OptimizationReport(
            candidates_evaluated=self.eval_count,
            runtime_ms=runtime_ms,
            best_score=best_sb,
            runner_up_score=disp_runner,
            runner_up_diff_note=diff_note,
            winner_explanation=" ".join(reasons),
            twin_summary=self.twin.to_dict(),
        )
        return best_sched, report
