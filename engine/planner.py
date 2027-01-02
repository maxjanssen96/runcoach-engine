"""RunCoach Engine v3 Adaptive Planner — Digital Twin + Multi-Objective Optimizer.

Combines:
1. Auto-calibration of VDOT, HR bounds & physiological assessments (calibration.py)
2. Personalized Digital Twin fitting: Critical Speed (CS), D', runner archetype,
   personal recovery time constant (tau_atl), durability & Bayesian RPE tolerance (digital_twin.py)
3. Dual-Load Uncoupled EWMA physiology: Cardio (42d) + Tendon/Impact (56d) (metrics.py)
4. 2-Phase Multi-Objective Trajectory Optimizer: Beam Search + Simulated Annealing
   evaluating ~1,800+ candidate 21-day schedules to find the mathematically optimal plan (optimizer.py)
"""

from __future__ import annotations

from datetime import date, timedelta
from functools import partial

from engine.calibration import calibrate_athlete_from_activities
from engine.digital_twin import DigitalTwinProfile, fit_digital_twin
from engine.external_sport import (
    EXTERNAL_TRACKED_SPORTS,
    estimate_match_loads,
    estimate_weekly_match_ctl_contribution,
    get_active_break_name,
    get_break_periodization_phase,
    get_match_intensity_scale,
    get_match_minutes_for_date,
)
from engine.jump import big_jumps, jump_level, planned_references, rest_days
from engine.metrics import compute_activity_loads, compute_fitness_snapshot
from engine.optimizer import LONG_RUN_TYPES, OptimizationReport, TrajectoryOptimizer
from engine.season import Season
from engine.wellness import WellnessSummary, analyze_wellness
from engine.workouts import build_workout
from models import (
    WEEKDAY_CODES,
    WEEKDAY_NL,
    Activity,
    Athlete,
    DayOverride,
    FitnessSnapshot,
    PlannedWorkout,
    Preferences,
    ReadinessCheckin,
    WeatherDay,
    WellnessDay,
)


def _weekday_code(d: date) -> str:
    return WEEKDAY_CODES[d.weekday()]


def determine_training_phase(
    athlete: Athlete,
    target_date: date,
    activities: list[Activity] | None = None,
    snap: FitnessSnapshot | None = None,
) -> tuple[str, float]:
    """Determine macro training phase and volume multiplier for a given date.

    Implements:
    - Bosquet et al. (2007, MSSE) 2-week exponential taper (72% in Wk -2 -> 44% pre-race in Wk -1).
    - Literature-grounded Adaptive Deload Gating (Mujika & Padilla 2000; Bell et al. 2023;
      Holloszy & Coyle 1984): only triggers periodic 4th-week deloads when the athlete actually
      accumulated continuous, substantive training load over the prior 3 weeks:
        1. Only substantive runs (>= 18 min) count toward the session minimum (micro shakeouts <18m
           do not drive cumulative fatigue).
        2. No internal layoff/detraining gap > 10 days between substantive runs inside the 21-day
           build block (an involuntary 11+ day break already dissipated cumulative fatigue).
        3. When a current FitnessSnapshot is available for the imminent deload week, skip redundant
           deloads if the athlete is objectively fresh and underloaded (green risk band,
           CV & Mech ACWR < 0.80, and TSB > +1.0).
      Uses gentler -15% reduction for low-frequency (<=3x/wk) runners to prevent detraining.
    """
    prefs = athlete.preferences
    goal = prefs.goal
    deload_mult = 0.85 if prefs.runs_per_week <= 3 else 0.80

    def _earned_deload() -> bool:
        if activities is None:
            return True
        d_lo = target_date - timedelta(days=24)
        d_hi = target_date - timedelta(days=3)
        substantive_runs = [
            a
            for a in activities
            if d_lo <= a.run_date <= d_hi
            and a.sport_type.lower() in ("run", "trailrun", "virtualrun", "treadmill")
            and (a.moving_time_sec or 0) >= 18 * 60
        ]
        min_needed = max(3, int(round(prefs.runs_per_week * 1.8)))
        if len(substantive_runs) < min_needed:
            return False
        run_dates = sorted({a.run_date for a in substantive_runs})
        if (target_date - run_dates[-1]).days > 10:
            return False
        # An internal layoff > 10 days already served as an involuntary recovery/detraining block
        if len(run_dates) >= 2:
            max_gap = max((run_dates[i + 1] - run_dates[i]).days for i in range(len(run_dates) - 1))
            if max_gap > 10:
                return False
        # Recent-deload check: suppress back-to-back deloads if the MOST RECENT week already dropped <75%
        # of prior build weeks, or week-2 dropped <72% of week-3 (never penalize a ramping-up build block!).
        wk_vols = []
        for bi in range(3):
            b_hi = d_hi - timedelta(days=7 * bi)
            b_lo = b_hi - timedelta(days=6)
            wk_vols.append(
                sum((a.moving_time_sec or 0) / 60.0 for a in substantive_runs if b_lo <= a.run_date <= b_hi)
            )
        if max(wk_vols[1], wk_vols[2]) >= 50.0 and wk_vols[0] < max(wk_vols[1], wk_vols[2]) * 0.86:
            return False
        if wk_vols[2] >= 55.0 and wk_vols[1] < wk_vols[2] * 0.72 and wk_vols[0] <= wk_vols[2]:
            return False
        # Physiological fatigue gate for imminent deload weeks: skip when clearly fresh & underloaded
        if snap is not None and 0 <= (target_date - snap.snapshot_date).days <= 10:
            if (
                snap.risk_band == "green"
                and snap.acwr < 0.80
                and snap.mech_acwr < 0.80
                and snap.tsb > 1.0
            ):
                return False
        return True

    def _rolling_deload_due() -> bool:
        """Rolling fatigue/build-block deload trigger (replaces arbitrary calendar iso_week % 4 spam!)."""
        if not _earned_deload():
            return False
        # Objective fatigue override: TSB < -14 + negative EF trend triggers recovery week immediately
        if (
            snap is not None
            and 0 <= (target_date - snap.snapshot_date).days <= 10
            and snap.tsb < -14.0
            and snap.efficiency_trend_pct < -3.0
        ):
            return True
        if activities is None:
            return (target_date.isocalendar().week % 4) == 0
        # Require 3 consecutive active build weeks (each with >=1 substantive run) ending before target_date
        d_hi = target_date - timedelta(days=3)
        wk_mins_3: list[float] = []
        for bi in range(3):
            b_hi = d_hi - timedelta(days=7 * bi)
            b_lo = b_hi - timedelta(days=6)
            m_b = sum(
                (a.moving_time_sec or 0) / 60.0
                for a in activities
                if b_lo <= a.run_date <= b_hi
                and a.sport_type.lower() in ("run", "trailrun", "virtualrun", "treadmill")
                and (a.moving_time_sec or 0) >= 18 * 60
            )
            wk_mins_3.append(m_b)
        if not all(m >= 20.0 for m in wk_mins_3):
            return False
        # Trigger on natural 4th-week cadence OR when genuine overreaching fatigue accumulates
        if snap is not None and 0 <= (target_date - snap.snapshot_date).days <= 10:
            if snap.tsb <= -15.0 or (snap.tsb <= -12.0 and snap.acwr >= 1.30):
                return True
        return (target_date.isocalendar().week % 4) == 0

    season = Season.of(prefs)
    if season and (week := season.week(target_date)):
        # Skip an easier week when the athlete hardly ran before it; for later weeks that isn't known yet
        near = snap is None or (target_date - snap.snapshot_date).days <= 3
        if week.kind == "easier" and near and not _earned_deload():
            return ("build", 1.0)
        return (week.phase, week.volume)

    if goal.race_date and not season:
        days_to_race = (goal.race_date - target_date).days
        w_mon = target_date - timedelta(days=target_date.weekday())
        w_sun = w_mon + timedelta(days=6)
        if days_to_race == 0:
            return ("race", 1.0)
        if -7 <= days_to_race < 0 and not (w_mon <= goal.race_date <= w_sun):
            return ("recovery", 0.55)
        if w_mon <= goal.race_date <= w_sun:
            # Race week (Bosquet Wk -1): pre-race tune-up volume = 44% of chronic peak (excluding race itself)
            return ("taper", 0.44)
        if 1 <= days_to_race <= 14:
            # Taper Wk -2 (8..14d out): exponential step 1 = 72% of chronic volume
            mult = 0.48 if days_to_race <= 7 else 0.72
            return ("taper", mult)
        if 15 <= days_to_race <= 35:
            return ("peak", 1.04)
        if 36 <= days_to_race <= 84:
            if ((days_to_race // 7) % 4) == 0 and _earned_deload():
                return ("deload", deload_mult)
            return ("build", 1.0)
        if days_to_race > 84:
            if _rolling_deload_due():
                return ("deload", deload_mult)
            return ("base", 0.96)

    if _rolling_deload_due():
        return ("deload", deload_mult)
    return ("base" if athlete.vdot < 35 else "build", 1.0)


def _compute_weekly_target_minutes(
    athlete: Athlete,
    snap: FitnessSnapshot,
    twin: DigitalTwinProfile,
    phase: str,
    phase_mult: float,
    week_idx: int = 0,
) -> float:
    """Compute safe progressive target weekly running minutes (pure-running equivalent before match discount).

    Fixes two classic pitfalls uncovered in 20-week backtests:
    1. Uses match-normalized, deload-resilient 28d chronic running capacity (`chronic_weekly_min_28d`)
       so concurrent football weeks (`×0.86`) never compound geometrically into a volume death spiral,
       and scheduled deload weeks never erase pre-deload fitness memory.
    2. Uses physically accurate TSS-to-minutes scaling (`1 running CTL ≈ 7.6 easy min/wk`, since
       60m @ IF 0.72 = 51.8 TSS -> 7.4 CTL) with bounded progressive overload toward the athlete's goal.
    """
    prefs = athlete.preferences
    match_ctl_eq = estimate_weekly_match_ctl_contribution(prefs.external_sport)
    running_ctl = max(0.0, snap.ctl - match_ctl_eq)
    # Harmonized with metabolic rTSS (p=3.2): ~50-52 CV units/hr easy => 1 running CTL ≈ 8.3 easy min/wk
    ctl_implied_min = max(60.0, running_ctl * 8.3)

    recent_avg = (
        (snap.weekly_minutes_7d + snap.prev_weekly_minutes_7d) / 2.0
        if (snap.weekly_minutes_7d > 0 or snap.prev_weekly_minutes_7d > 0)
        else 0.0
    )
    chronic_28d = getattr(snap, "chronic_weekly_min_28d", 0.0) or 0.0
    longest_30d = max(getattr(snap, "recent_longest_min_30d", 0.0) or 0.0, snap.recent_longest_min_21d)

    goal_dur_bonus = 0.16 if prefs.goal.goal_type in ("half_marathon", "marathon") else 0.06
    durability_floor = (
        min(165.0, longest_30d * (1.42 + 0.22 * twin.durability_index + goal_dur_bonus))
        if longest_30d >= 32.0
        else 0.0
    )

    starter_default = prefs.runs_per_week * 31.0
    active_anchor = max(chronic_28d, recent_avg)
    # Viable weekly floor when athlete already proved a >=36m long run within 30d (without >=14d break):
    # keeps room for 1 Long Run (~82% of proven 30d max) + 28m per companion run!
    viable_lr_wk = (
        (longest_30d * 0.82 + 28.0 * max(0, prefs.runs_per_week - 1))
        if (longest_30d >= 36.0 and snap.days_since_last_run < 14 and prefs.allow_long_runs)
        else 0.0
    )
    if active_anchor >= 35.0:
        # Anchor to proven 28-35d weekly volume while preserving proven long-run viability (never jumping >+28%)
        aux_floor = min(
            max(active_anchor * 1.04, min(active_anchor * 1.28, viable_lr_wk)),
            max(ctl_implied_min * 0.85, durability_floor, viable_lr_wk),
        )
        baseline = max(active_anchor, aux_floor, starter_default * 0.82)
    elif active_anchor > 0 or durability_floor > 0:
        baseline = max(active_anchor, min(starter_default * 1.18, max(ctl_implied_min * 0.85, durability_floor, viable_lr_wk)), starter_default * 0.85)
    else:
        baseline = starter_default

    ramp_pct = {"conservative": 0.055, "balanced": 0.085, "ambitious": 0.105}.get(
        prefs.injury_sensitivity, 0.08
    )
    max_abs_add = {1: 5.5, 2: 9.5, 3: 12.5}.get(prefs.runs_per_week, 15.0)

    if snap.risk_band == "red":
        progressed = baseline * (0.58 if week_idx == 0 else 0.78)
    elif snap.risk_band == "orange":
        progressed = baseline * (0.80 if week_idx == 0 else 0.90)
    elif snap.risk_band == "yellow":
        progressed = baseline * 1.00
    elif phase in ("base", "build", "peak"):
        # Progressive overload: bounded by both % ramp and absolute weekly add
        step_add = min(baseline * ramp_pct, max_abs_add)
        progressed = baseline + step_add
    else:
        progressed = baseline

    # Apply return-from-break caution primarily in week 0 (re-entry); release in week 1-2 once moving again
    if week_idx == 0:
        if snap.days_since_last_run >= 21:
            progressed = min(progressed, max(52.0, starter_default * 0.88))
        elif snap.days_since_last_run >= 12:
            progressed *= 0.78
        elif snap.days_since_last_run >= 7:
            progressed *= 0.90
    elif week_idx == 1 and snap.days_since_last_run >= 18:
        progressed = min(progressed, max(60.0, starter_default * 0.98))

    target = progressed * phase_mult * twin.tolerance_factor

    goal_max = {
        "general_fitness": 240.0,
        "5k": 240.0,
        "10k": 300.0,
        "half_marathon": 220.0 if prefs.runs_per_week <= 2 else 360.0,
        "marathon": 280.0 if prefs.runs_per_week <= 2 else 460.0,
    }.get(prefs.goal.goal_type, 260.0)
    if phase == "taper":
        min_floor = 25.0
    else:
        min_floor = max(52.0, prefs.min_runs_per_week * max(28, prefs.min_run_minutes))
    return round(max(min_floor, min(goal_max, target)), 1)


def _season_limit(
    season: Season, activities: list[Activity], week_start: date, week_idx: int
) -> tuple[list[tuple[date, float]], date, float, float]:
    """The runs (races left out), this Monday, the usual week of the last four and the most a week may hold."""
    runs = [
        (a.run_date, a.moving_time_sec / 60.0)
        for a in activities
        if a.sport_type.lower() in ("run", "trailrun", "virtualrun", "treadmill") and a.run_date not in season.dates
    ]
    this_monday = week_start - timedelta(days=7 * week_idx)
    weeks = [sum(m for d, m in runs if 1 <= (this_monday - d).days - 7 * k <= 7) for k in range(4)]
    usual = max(sum(weeks) / 4.0, sorted(weeks)[-2])  # one unusual week doesn't count
    return runs, this_monday, usual, (usual * 1.12 + 5.0) * 1.06**week_idx


def _season_week_minutes(
    season: Season,
    activities: list[Activity],
    week_start: date,
    week_idx: int,
    minutes: float,
    volume: float,
    prefs: Preferences,
    snap: FitnessSnapshot,
) -> float:
    """Weekly minutes in a season with several races: room for the long run, about 12% growth a week, races left out."""
    runs, this_monday, usual, limit = _season_limit(season, activities, week_start, week_idx)
    minutes = min(minutes, max(52.0, limit * volume))
    # Only lift the minutes for the long run when all is well: after a break or on yellow the reduced minutes stand
    if snap.risk_band != "green" or snap.days_since_last_run >= 7 or volume < 0.8:
        return round(minutes, 1)
    longest = max((m for d, m in runs if 0 <= (this_monday - d).days <= 30), default=0.0)
    long_run, others = season.long_run(week_start, longest), prefs.runs_per_week - 1
    # Enough for this race: more only when the athlete already runs more
    enough = max(usual * volume, long_run + 50.0 * others)
    return round(max(min(minutes, enough), min(long_run + 32.0 * others, limit)), 1)


def _needs_assessment(athlete: Athlete, as_of: date) -> str | None:
    """Check if a calibration assessment is due (only if stale > 56 days)."""
    if not athlete.preferences.enable_assessments:
        return None
    if not athlete.last_6min_assessment:
        return "ASSESSMENT_6MIN"
    try:
        last6 = date.fromisoformat(athlete.last_6min_assessment)
        if (as_of - last6).days >= 56:
            return "ASSESSMENT_6MIN"
    except ValueError:
        return "ASSESSMENT_6MIN"

    if not athlete.last_economy_assessment:
        return "ASSESSMENT_ECONOMY"
    try:
        last_eco = date.fromisoformat(athlete.last_economy_assessment)
        if (as_of - last_eco).days >= 42:
            return "ASSESSMENT_ECONOMY"
    except ValueError:
        return "ASSESSMENT_ECONOMY"
    return None


def _compose_workout_reasoning(
    athlete: Athlete,
    d: date,
    wtype: str,
    mins: int,
    phase: str,
    snap: FitnessSnapshot,
    twin: DigitalTwinProfile,
    report: OptimizationReport,
    ov: DayOverride | None,
    weather: WeatherDay | None,
    week_idx: int,
    jump: str = "",
) -> str:
    wd_nl = WEEKDAY_NL[_weekday_code(d)]
    parts: list[str] = []

    if wtype == "RACE":
        parts.append("Wedstrijddag! Het schema bouwt de dagen ervoor af, zodat je uitgerust kunt starten.")
    elif ov and ov.requested_workout_type and not ov.requested_workout_type.startswith("FILTER:"):
        parts.append(f"Ingepland op jouw verzoek ({ov.reason or wtype}).")
    elif jump and wtype in ("EASY_RUN", "LONG_RUN"):
        parts.append(f"Rustige duurloop op {wd_nl}, langer dan je recente runs. Blijf de hele run op praattempo.")
    elif wtype == "SUB_THRESHOLD_CRUISE":
        parts.append(
            f"Stevige maar beheerste blokken op {wd_nl}, net onder je zwaarste duurtempo. "
            "Zo leer je langer flink door te lopen."
        )
    elif wtype == "STRIDES_EASY":
        parts.append(f"Rustige loop met een paar korte versnellingen op {wd_nl}, voor een soepele looppas.")
    elif wtype == "LONG_RUN":
        if phase == "deload":
            parts.append(f"Kortere lange duurloop op {wd_nl} in je rustweek, zodat je lichaam kan bijkomen.")
        else:
            parts.append(f"Rustige lange duurloop op {wd_nl} in praattempo. Hiermee bouw je uithoudingsvermogen op.")
    elif wtype == "LONG_RUN_STEADY":
        parts.append(f"Lange duurloop op {wd_nl} met aan het eind een steviger stuk: zo leer je doorlopen als je moe wordt.")
    elif wtype == "PROGRESSION_RUN":
        parts.append(f"Loop op {wd_nl} die je rustig begint en steeds iets sneller maakt.")
    elif wtype == "THRESHOLD_INTERVALS":
        parts.append(f"Stevige intervallen op {wd_nl}, om een vlot tempo langer vol te houden.")
    elif wtype == "VO2MAX_INTERVALS":
        parts.append(f"Korte, snelle intervallen op {wd_nl}, om je conditie en snelheid te trainen.")
    elif wtype == "RECOVERY_RUN":
        parts.append(f"Heel rustig loopje op {wd_nl} om te herstellen.")
    elif wtype == "ECONOMY_RUN":
        if phase == "deload":
            parts.append(f"Rustweek: korte, ontspannen loop op {wd_nl}.")
        else:
            parts.append(f"Korte, ontspannen loop op {wd_nl}: je houdt je loopritme zonder veel belasting.")
    elif wtype in ("ASSESSMENT_6MIN", "ASSESSMENT_ECONOMY"):
        parts.append("Testloop om je tempo's opnieuw te schatten; het is daar weer tijd voor.")
    else:
        parts.append(f"Rustige loop in praattempo op {wd_nl}. Rustige kilometers zijn de basis van je schema.")

    eff_day_cap = (
        ov.max_minutes
        if (ov and ov.max_minutes is not None)
        else athlete.preferences.max_minutes_by_day.get(_weekday_code(d))
    )
    if eff_day_cap is not None:
        parts.append(f"Duur afgestemd op jouw max {eff_day_cap} min op {wd_nl}.")
    if ov and ov.min_minutes:
        parts.append(f"Minimaal {ov.min_minutes} min, zoals jij voor deze dag hebt ingesteld.")
    elif mins >= athlete.preferences.min_minutes_by_day.get(_weekday_code(d), 999):
        parts.append(f"Minimaal {athlete.preferences.min_minutes_by_day[_weekday_code(d)]} min volgens je vaste weekrooster.")
    if ov and ov.requested_workout_type:
        flt_notes = {
            "FILTER:EASY_ONLY": "Afgestemd op jouw dag-instelling: alleen rustig (geen intervallen of lange duurloop).",
            "FILTER:NO_INTERVALS": "Afgestemd op jouw dag-instelling: geen intervallen op deze dag.",
            "FILTER:NO_LONG": "Afgestemd op jouw dag-instelling: geen lange duurloop op deze dag.",
            "FILTER:INTERVALS": "Afgestemd op jouw dag-instelling: focus op tempo / intervallen.",
        }
        if ov.requested_workout_type in flt_notes:
            parts.append(flt_notes[ov.requested_workout_type])
    if athlete.preferences.external_sport.enabled:
        pre_m = get_match_minutes_for_date(athlete.preferences, d + timedelta(days=1))
        post_24 = get_match_minutes_for_date(athlete.preferences, d - timedelta(days=1))
        post_48 = get_match_minutes_for_date(athlete.preferences, d - timedelta(days=2))
        post_72 = get_match_minutes_for_date(athlete.preferences, d - timedelta(days=3))
        post_96 = get_match_minutes_for_date(athlete.preferences, d - timedelta(days=4))
        brk = get_active_break_name(athlete.preferences, d)
        ext = athlete.preferences.external_sport
        was_cancelled = (
            d.isoformat() in ext.date_overrides and ext.date_overrides[d.isoformat()] == 0
        )
        if pre_m >= 60:
            parts.append(f"Bewust rustig en kort gehouden omdat je morgen {pre_m} min voetbal (amateur) speelt (zo start je met frisse benen).")
        elif post_24 >= 60:
            parts.append(f"Licht loopje de dag na je {post_24} min voetbalwedstrijd.")
        elif post_48 >= 60 and wtype in ("RECOVERY_RUN", "ECONOMY_RUN", "EASY_RUN"):
            parts.append("Rustige loop twee dagen na je voetbalwedstrijd.")
        elif (post_72 >= 60 or post_96 >= 60) and wtype in ("SUB_THRESHOLD_CRUISE", "PROGRESSION_RUN", "LONG_RUN", "LONG_RUN_STEADY", "STRIDES_EASY"):
            parts.append("Gepland een paar dagen na je voetbalwedstrijd.")
        elif was_cancelled:
            parts.append("Omdat je wedstrijd op deze dag is uitgezet, kun je deze dag voor hardlopen gebruiken.")
        elif brk:
            parts.append(f"Tijdens {brk} is er meer ruimte om te hardlopen.")
    if weather and (weather.temp_max_c >= 26.0 or weather.heat_pace_factor >= 1.04):
        parts.append("Streeftempo is automatisch rustiger gezet voor de warmte.")
    if snap.efficiency_trend_pct < -3.5 and week_idx == 0:
        if athlete.preferences.intensity_mode == "pace":
            parts.append(
                "Je recente hartslag wijst mogelijk op lichte vermoeidheid; "
                "blijf daarom aan de rustige kant van je streeftempo."
            )
        else:
            parts.append(
                "Let op: je hartslag lag recent iets hoger dan normaal; "
                "blijf binnen je hartslagzone."
            )
    ws_info = snap.wellness_summary or {}
    if ws_info.get("illness_warning") and ov and wtype != "RACE" and 0 <= (d - snap.snapshot_date).days <= 1:
        parts.append(
            f"Let op: je lichaam liet op {snap.snapshot_date.strftime('%d-%m')} tekenen zien van onvoldoende herstel. "
            "Je koos zelf voor deze dag, dus de training blijft staan, maar inkorten of overslaan is verstandig."
        )
    if ws_info.get("coach_note"):
        day_offset = (d - snap.snapshot_date).days
        caution_h = int(ws_info.get("caution_horizon_days", 2))
        if snap.wellness_band == "red" and week_idx == 0:
            parts.append(str(ws_info["coach_note"]))
        elif snap.wellness_band == "yellow" and 0 <= day_offset <= caution_h:
            parts.append(str(ws_info["coach_note"]))
        elif ws_info.get("acute_today_only") and day_offset == 0:
            parts.append(str(ws_info["coach_note"]))
    return " ".join(parts)


def generate_adaptive_plan(
    athlete: Athlete,
    activities: list[Activity],
    as_of: date,
    horizon_days: int = 14,
    overrides: dict[date, DayOverride] | None = None,
    weather_by_date: dict[date, WeatherDay] | None = None,
    latest_readiness: ReadinessCheckin | None = None,
    wellness_days: list[WellnessDay] | None = None,
    joint_run_dates: set[date] | None = None,
    joint_is_faster: bool = False,
    no_run_days: set[date] | None = None,
) -> tuple[list[PlannedWorkout], FitnessSnapshot, list[str]]:
    """Generate a mathematically optimized multi-week plan using Digital Twin + Wellness + TrajectoryOptimizer."""
    overrides = overrides or {}
    weather_by_date = weather_by_date or {}
    cal_notes: list[str] = []

    # 1a. Analyze 60-day autonomic wellness biometrics (HRV, RHR, Sleep, Respiration) & auto-calibrate hr_rest FIRST
    # so VDOT submax calibration immediately uses the accurate calibrated hr_rest!
    wellness = analyze_wellness(wellness_days or [], as_of)
    if wellness.has_data and wellness.calibrated_hr_rest and abs(wellness.calibrated_hr_rest - athlete.hr_rest) >= 2:
        old_rhr = athlete.hr_rest
        athlete.hr_rest = wellness.calibrated_hr_rest
        cal_notes.append(
            f"Rusthartslag automatisch gekalibreerd van {old_rhr} → {athlete.hr_rest} bpm (60d p15 Apple Watch/Garmin)."
        )

    # 1b. Auto-calibrate VDOT, HR bounds & physiological assessments
    athlete, vdot_notes = calibrate_athlete_from_activities(athlete, activities, as_of)
    cal_notes.extend(vdot_notes)

    # 2. Compute current Dual-Load physiological snapshot (with autonomic wellness)
    snap = compute_fitness_snapshot(athlete, activities, as_of, latest_readiness, wellness_summary=wellness)

    # 3. Fit Personalized Digital Twin (CS, D', archetype, personal tau_atl, durability, RPE tolerance)
    prior_tol = float((athlete.twin_profile or {}).get("tolerance_factor", 1.0))
    twin = fit_digital_twin(athlete, activities, as_of, prior_tolerance=prior_tol)
    athlete.twin_profile = twin.to_dict()

    prefs = athlete.preferences
    completed_dates = {
        a.run_date
        for a in activities
        if a.sport_type.lower() in ("run", "trailrun", "virtualrun", "treadmill")
    }

    # Build calendar week buckets covering [as_of, as_of + horizon_days - 1]
    end_date = as_of + timedelta(days=horizon_days - 1)
    first_monday = as_of - timedelta(days=as_of.weekday())
    weeks: list[list[date]] = []
    cur = first_monday
    while cur <= end_date:
        weeks.append([cur + timedelta(days=i) for i in range(7)])
        cur += timedelta(days=7)

    prefs.refresh_goal(as_of)
    season = Season.of(prefs, snap)
    if season and not season.week(as_of):  # long after the last race there is no season any more
        season = None
    race_dates = season.dates if season else {prefs.goal.race_date}
    week_phases: list[tuple[str, float]] = []
    week_target_mins: list[float] = []
    week_target_runs: list[int] = []
    week_cap_mins: list[float] = []  # how far the long run may raise a week; the target itself when it may not

    recent_match_days_ago = [
        k
        for k in range(1, 15)
        if get_match_minutes_for_date(prefs, as_of - timedelta(days=k)) >= 60
    ]
    recent_had_match = bool(recent_match_days_ago)
    days_since_last_match = min(recent_match_days_ago) if recent_match_days_ago else 999
    matches_past_21d = sum(
        1 for k in range(1, 22) if get_match_minutes_for_date(prefs, as_of - timedelta(days=k)) >= 60
    )
    # Anchor break-transition cap against both recent actual week and proven match-discounted
    # 28d chronic capacity (Gabbett 2016) so a single partial/1-run week never collapses break volume.
    actual_recent_run_wk = max(
        snap.weekly_minutes_7d,
        snap.prev_weekly_minutes_7d,
        (getattr(snap, "chronic_weekly_min_28d", 0.0) or 0.0) * 0.86,
    )
    build_step = 0
    resumed_match_step = 0
    deload_scheduled_in_horizon = False

    for wi, wdays in enumerate(weeks):
        race_in_week = bool(race_dates & set(wdays))
        phase, phase_mult = determine_training_phase(athlete, wdays[3], activities=activities, snap=snap)
        # Never schedule two deload weeks back-to-back inside a 21-day horizon!
        if phase == "deload" and not season:
            if deload_scheduled_in_horizon:
                phase, phase_mult = ("base" if athlete.vdot < 35 else "build", 1.0)
            else:
                deload_scheduled_in_horizon = True
        week_phases.append((phase, phase_mult))

        tgt_runs = prefs.runs_per_week
        if snap.risk_band == "red" and wi == 0:
            tgt_runs = max(prefs.min_runs_per_week, tgt_runs - 1)
        elif phase == "taper":
            # Bosquet et al. (2007): maintain 100% frequency in Taper Wk -2; in Race Week keep
            # (runs_per_week - 1) crisp pre-race tune-ups + Race = 100% total session count!
            if race_in_week:
                tgt_runs = max(2, prefs.runs_per_week)
        # In a double-match week (>=135 min football in 1 week, e.g. mid-week cup + Sunday), protect tendons
        week_match_min = sum(get_match_minutes_for_date(prefs, d) for d in wdays)
        if week_match_min >= 135:
            tgt_runs = max(prefs.min_runs_per_week, tgt_runs - 1)
        # Post-break restart during active football season (Max 2024-2026 forensic fix):
        # When restarting after >=14d off running while football already fills ~0.88 ACWR, plan 1 clean 28-32m
        # mid-week run in week 0 (and week 1 if week 0 starts Thu-Sun after >=21d off) rather than MD+1 micro-runs.
        if (
            (wi == 0 or (wi == 1 and snap.days_since_last_run >= 21 and as_of.weekday() >= 3))
            and snap.days_since_last_run >= 14
            and week_match_min >= 75
            and prefs.runs_per_week <= 2
        ):
            tgt_runs = max(prefs.min_runs_per_week, 1)
        # In a partial current week (e.g. starting Fri), never cram back-to-back runs into remaining open days for <=4x/wk runners
        if wi == 0:
            done_w0 = sum(1 for d in wdays if d <= as_of and d in completed_dates)
            unavail_set = set(prefs.unavailable_weekdays)
            open_rem_w0 = [
                d
                for d in wdays
                if as_of <= d <= end_date
                and d not in completed_dates
                and (
                    d in race_dates
                    or (d in overrides and overrides[d].preferred and not overrides[d].blocked)
                    or (
                        _weekday_code(d) not in unavail_set
                        and not (d in overrides and overrides[d].blocked)
                        and get_match_minutes_for_date(prefs, d) == 0
                    )
                )
            ]
            span_w0 = ((max(open_rem_w0) - min(open_rem_w0)).days + 1) if open_rem_w0 else 0
            forced_w0 = sum(
                1
                for d in wdays
                if as_of <= d <= end_date
                and (d in race_dates or (d in overrides and overrides[d].preferred and not overrides[d].blocked))
            )
            if prefs.runs_per_week <= 4 and (as_of > wdays[0] or len(open_rem_w0) < prefs.runs_per_week * 2):
                if as_of > wdays[0]:
                    max_spaced_rem = max(forced_w0, (span_w0 + 1) // 2) if span_w0 > 0 else 0
                    tgt_runs = min(tgt_runs, done_w0 + max_spaced_rem)
            rem_non_match = [
                d for d in wdays
                if as_of <= d <= end_date
                and get_match_minutes_for_date(prefs, d) == 0
                and get_match_minutes_for_date(prefs, d + timedelta(days=1)) < 60
            ]
            if len(rem_non_match) <= 2 and any(get_match_minutes_for_date(prefs, d) >= 60 for d in wdays if d >= as_of):
                tgt_runs = min(tgt_runs, max(done_w0 + forced_w0, done_w0 + 1))
        week_target_runs.append(tgt_runs)

        w_min = _compute_weekly_target_minutes(athlete, snap, twin, phase, phase_mult, week_idx=wi)
        if wi >= 1 and phase in ("base", "build", "peak") and snap.risk_band == "green":
            build_step += 1
            w_min = round(w_min * (1.0 + 0.045 * build_step), 1)
        if season and season.week(wdays[0]):
            w_min = _season_week_minutes(season, activities, wdays[0], wi, w_min, phase_mult, prefs, snap)
        phase_reduced = phase_mult < 1.0 or week_match_min >= 40
        # Concurrent-load adjustment: double-match week 62%, full 90m week 86% (72-79% first 2 wks back from Winterstop!), 45m week 94%, no-match 100%
        if week_match_min >= 135:
            w_min = round(w_min * 0.62, 1)
        elif week_match_min >= 75:
            if matches_past_21d == 0 and resumed_match_step == 0:
                w_min = round(w_min * 0.72, 1)
            elif matches_past_21d <= 1 and resumed_match_step <= 1:
                w_min = round(w_min * 0.79, 1)
            else:
                w_min = round(w_min * 0.86, 1)
            resumed_match_step += 1
        elif week_match_min >= 40:
            w_min = round(w_min * 0.94, 1)
        elif recent_had_match and actual_recent_run_wk >= 35.0 and phase in ("base", "build", "peak"):
            # Smooth transition INTO Winterstop/Zomerstop: avoid an abrupt +25% running jump in week 1 of break.
            # If the prior week was already match-free (last match >= 8d ago), advance transition step by 1.
            transition_step = wi + (1 if days_since_last_match >= 8 else 0)
            cap_break_jump = actual_recent_run_wk * (1.13 + 0.08 * transition_step) + 6.0 * (transition_step + 1)
            w_min = round(min(w_min, cap_break_jump), 1)
            phase_reduced = True

        # Winterstop / Zomerstop micro-periodization: gentle endurance boost mid-break, fresh transition week before return
        brk_phase = get_break_periodization_phase(prefs, wdays[3])
        if brk_phase == "boost" and phase in ("base", "build", "peak") and snap.risk_band == "green":
            w_min = round(w_min * 1.05, 1)
        elif brk_phase == "transition" and phase in ("base", "build", "peak"):
            w_min = round(w_min * 0.92, 1)

        if wi == 0 and wellness.has_data and wellness.volume_multiplier < 1.0:
            w_min = round(w_min * wellness.volume_multiplier, 1)
        done_min_w = sum(
            a.moving_time_sec / 60.0
            for a in activities
            if a.run_date in wdays
            and a.sport_type.lower() in ("run", "trailrun", "virtualrun", "treadmill")
        )
        min_rem = 18.0 if phase == "taper" else 24.0
        week_target_mins.append(max(min_rem, w_min - done_min_w))
        cap = week_target_mins[-1]
        if (
            season
            and season.week(wdays[0])
            and snap.risk_band == "green"
            and snap.days_since_last_run < 7
            and not phase_reduced
            and brk_phase != "transition"
            and not (wellness.has_data and wellness.volume_multiplier < 1.0)
            and not done_min_w
        ):
            cap = max(cap, 52.0, _season_limit(season, activities, wdays[0], wi)[3])
        week_cap_mins.append(cap)

    assessment_due = _needs_assessment(athlete, as_of)
    recent_run_history = [
        (a.run_date, a.moving_time_sec / 60.0)
        for a in activities
        if a.sport_type.lower() in ("run", "trailrun", "virtualrun", "treadmill")
        and 0 <= (as_of - a.run_date).days <= 31
    ]
    # Exact prior 6-day (cv_load, mech_load) history [as_of-6 .. as_of-1] so optimizer rolling-7d ACWR has zero uniform-seed sawtooth!
    prior_6d_cv: dict[date, float] = {as_of - timedelta(days=k): 0.0 for k in range(6, 0, -1)}
    prior_6d_mech: dict[date, float] = {as_of - timedelta(days=k): 0.0 for k in range(6, 0, -1)}
    tracked_ext_prior: set[date] = set()
    for a in activities:
        if a.run_date in prior_6d_cv:
            ea = (
                a
                if (a.training_load > 0 and (a.mech_load > 0 or a.sport_type.lower() not in ("run", "trailrun", "virtualrun", "treadmill")))
                else compute_activity_loads(a, athlete)
            )
            prior_6d_cv[a.run_date] += ea.training_load
            prior_6d_mech[a.run_date] += ea.mech_load
            if a.sport_type.lower() in EXTERNAL_TRACKED_SPORTS:
                tracked_ext_prior.add(a.run_date)
    ext_lvl = prefs.external_sport.intensity_level
    for d_prev in list(prior_6d_cv.keys()):
        if d_prev in tracked_ext_prior:
            continue
        m_prev = get_match_minutes_for_date(prefs, d_prev)
        if m_prev > 0:
            m_scale = get_match_intensity_scale(prefs, d_prev)
            mc, mm = estimate_match_loads(m_prev, ext_lvl, intensity_scale=m_scale)
            prior_6d_cv[d_prev] += mc
            prior_6d_mech[d_prev] += mm
    prior_6d_loads = [
        (prior_6d_cv[as_of - timedelta(days=k)], prior_6d_mech[as_of - timedelta(days=k)])
        for k in range(6, 0, -1)
    ]

    # 4. Run 2-Phase Multi-Objective Optimizer (Beam Search + Guided Simulated Annealing)
    optimizer_for = partial(
        TrajectoryOptimizer,
        athlete=athlete,
        snap=snap,
        twin=twin,
        as_of=as_of,
        end_date=end_date,
        weeks=weeks,
        week_phases=week_phases,
        week_target_mins=week_target_mins,
        week_target_runs=week_target_runs,
        week_cap_mins=week_cap_mins,
        completed_dates=completed_dates,
        overrides=overrides,
        weather_by_date=weather_by_date,
        latest_readiness=latest_readiness,
        assessment_due=assessment_due,
        wellness_summary=wellness,
        recent_run_history=recent_run_history,
        prior_6d_loads=prior_6d_loads,
        joint_run_dates=joint_run_dates,
        joint_is_faster=joint_is_faster,
        season=season,
        no_run_days=no_run_days,
    )

    def run_minutes(sched: dict[date, tuple[str, int]], races: bool = False) -> list[tuple[date, float]]:
        return [(d, float(m)) for d, (t, m) in sched.items() if races or t != "RACE"]

    def long_runs(sched: dict[date, tuple[str, int]]) -> tuple[set[date], set[date]]:
        """Days with a big jump, and the rest days after every much longer run (a race too)."""
        yesterday = as_of - timedelta(days=1)
        return (
            big_jumps(recent_run_history, run_minutes(sched), since=yesterday),
            set(rest_days(recent_run_history, run_minutes(sched, races=True), since=yesterday)),
        )

    jump_days, rest = long_runs({})
    optimizer = optimizer_for(jump_days=jump_days, rest_days=rest)
    best_sched, report = optimizer.optimize(beam_seeds=180, annealing_steps=1600)
    planned_jumps, planned_rest = long_runs(best_sched)
    if planned_jumps != jump_days or (planned_rest - rest) & best_sched.keys():
        # Only a plan with a much longer run is made again, now with rest or easy days around that run
        optimizer = optimizer_for(jump_days=planned_jumps, rest_days=planned_rest)
        best_sched, report = optimizer.optimize(beam_seeds=180, annealing_steps=1600)
    best_sched = optimizer.vary(best_sched)
    athlete.last_optimization = report.to_dict()

    # 5. Materialize winning schedule into rich structured PlannedWorkouts
    day_to_week = {d: wi for wi, wdays in enumerate(weeks) for d in wdays}
    references = planned_references(recent_run_history, run_minutes(best_sched))
    planned: list[PlannedWorkout] = []
    for d in sorted(best_sched.keys()):
        wtype, mins = best_sched[d]
        wi = day_to_week[d]
        phase, _ = week_phases[wi]
        ov = overrides.get(d)
        weather = weather_by_date.get(d)
        reasoning = _compose_workout_reasoning(
            athlete, d, wtype, mins, phase, snap, twin, report, ov, weather, wi,
            jump=jump_level(mins, references.get(d, 0.0)),
        )
        reasoning += optimizer.long_run_note(d, best_sched)
        eff_cap = (
            ov.max_minutes
            if (ov and ov.max_minutes is not None)
            else athlete.preferences.max_minutes_by_day.get(_weekday_code(d))
        )
        workout = build_workout(
            athlete=athlete,
            scheduled_date=d,
            workout_type=wtype,
            target_minutes=mins,
            phase=phase,
            reasoning=reasoning,
            weather=weather,
            max_minutes=eff_cap,
            min_minutes=optimizer.requested_min(d) or None,
        )
        planned.append(workout)

    return planned, snap, cal_notes
