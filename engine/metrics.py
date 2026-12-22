"""Engine v2 Dual-Load Physiology:
- Internal Cardiovascular Load: sex-specific Banister TRIMP + GAP rTSS (42d CTL / 7d ATL)
- External Mechanical / Orthopedic Load: impact-weighted running stress (56d CTL / 7d ATL)
- Uncoupled EWMA ACWR (Lolli / Windt & Gabbett mathematical coupling fix)
- Personal HR-Pace regression R², 21-day longest-run guardrail & durability race predictions.
"""

from __future__ import annotations

import math
from datetime import date, timedelta
from statistics import mean, pstdev
from typing import Any

from engine.calibration import (
    _heat_speed_correction,
    compute_hr_zones,
    fit_hr_pace_profile,
    is_cadence_locked_hr,
    pace_zones_from_vdot,
    predict_race_times,
)
from engine.external_sport import (
    EXTERNAL_TRACKED_SPORTS,
    estimate_match_loads,
    get_match_intensity_scale,
    get_match_minutes_for_date,
)
from models import RUN_SPORTS, Activity, Athlete, FitnessSnapshot, ReadinessCheckin


def _is_strength_sport(sport_type: str) -> bool:
    """Identify strength/gym workouts (excluded from running load & planning)."""
    s = (sport_type or "").lower()
    return s == "workout" or any(k in s for k in ("weight", "strength", "crossfit", "gym", "kracht"))


def compute_activity_loads(act: Activity, athlete: Athlete) -> Activity:
    """Populate trimp, rtss, training_load (CV), mech_load (orthopedic) & efficiency_factor."""
    dur_min = max(0.0, act.moving_time_sec / 60.0)
    sport_l = act.sport_type.lower()
    is_run = sport_l in RUN_SPORTS
    if _is_strength_sport(sport_l):
        act.trimp = 0.0
        act.rtss = 0.0
        act.training_load = 0.0
        act.mech_load = 0.0
        act.efficiency_factor = None
        return act

    # 1. Banister exponential TRIMP anchored to personal LTHR (Manzi et al. 2009: 1h @ LTHR = 100 CV units)
    # Priority 1: Second-by-second integrated TRIMP from verified clean HR stream (corrects Jensen's inequality).
    # Priority 2: Whole-run Banister TRIMP fallback (with cadence-lock guard).
    raw = act.raw_json if isinstance(act.raw_json, dict) else {}
    cadence_locked = is_run and is_cadence_locked_hr(act, athlete)
    lock_pct_val = float(raw.get("cadence_lock_pct") or 0.0)
    effective_hr: float | None = act.avg_hr
    if cadence_locked:
        clean_hr = raw.get("clean_avg_hr")
        # Only fall back to clean_avg_hr if a substantial clean segment (<55% locked) was verified
        if clean_hr and float(clean_hr) > athlete.hr_rest + 15 and lock_pct_val < 55.0:
            effective_hr = float(clean_hr)
        else:
            effective_hr = None

    hrr = max(50.0, float(athlete.hr_max - athlete.hr_rest))
    is_female = athlete.sex.lower() == "female"
    trimp_a = 0.86 if is_female else 0.64
    trimp_b = 1.67 if is_female else 1.92
    lthr_val = (
        float(athlete.lthr)
        if (athlete.lthr and 115 <= athlete.lthr < athlete.hr_max)
        else float(round(athlete.hr_rest + 0.85 * hrr))
    )
    delta_lthr = max(0.70, min(0.95, (lthr_val - athlete.hr_rest) / hrr))
    trimp_norm_ref = 60.0 * delta_lthr * trimp_a * math.exp(trimp_b * delta_lthr)

    trimp = 0.0
    stream_trimp_val = raw.get("stream_trimp")
    if is_run and not cadence_locked and stream_trimp_val is not None and float(stream_trimp_val) > 0:
        trimp = float(stream_trimp_val)
    elif effective_hr and effective_hr > athlete.hr_rest + 15 and dur_min > 0:
        delta_hr = max(0.05, min(1.0, (effective_hr - athlete.hr_rest) / hrr))
        trimp = dur_min * delta_hr * trimp_a * math.exp(trimp_b * delta_hr)

    # 2. Metabolic Grade-Adjusted Pace rTSS (p=3.2 harmonizes Easy pace with TRIMP & Optimizer across all VDOTs)
    # 3. Cumulative Tissue Damage Mechanical Load (Edwards 2018; Paquette 2020: speed^1.65 on easy_mid + cadence)
    rtss = 0.0
    mech_load = 0.0
    if is_run and act.distance_m > 200 and act.moving_time_sec > 60:
        paces = pace_zones_from_vdot(athlete.vdot)
        threshold_speed = 1000.0 / paces.threshold_fast_sec  # m/s
        easy_mid_speed = 1000.0 / ((paces.easy_fast_sec + paces.easy_slow_sec) / 2.0)  # m/s
        gap_dist = act.distance_m + 8.0 * max(0.0, act.elevation_gain_m)
        grade_factor = gap_dist / max(1.0, act.distance_m)
        norm_spd = raw.get("norm_speed_mps")
        if norm_spd is not None and 1.4 <= float(norm_spd) <= 7.0:
            # Avoid double-counting elevation when norm_speed_mps already includes per-second Minetti GAP
            gap_speed = float(norm_spd) if raw.get("gap_applied") else (float(norm_spd) * grade_factor)
        else:
            gap_speed = gap_dist / act.moving_time_sec
        intensity_factor = max(0.50, min(1.25, gap_speed / max(1.5, threshold_speed)))
        rtss = (act.moving_time_sec / 3600.0) * (intensity_factor ** 3.2) * 100.0

        dist_km = act.distance_m / 1000.0
        raw_speed = act.distance_m / act.moving_time_sec
        speed_ratio = max(0.70, min(1.55, raw_speed / max(1.5, easy_mid_speed)))
        elev_per_km = max(0.0, act.elevation_gain_m) / max(1.0, dist_km)
        hill_impact = 1.0 + min(0.35, elev_per_km * 0.006)
        ecc_down = raw.get("eccentric_downhill_mult")
        if ecc_down is not None and float(ecc_down) > 1.0:
            hill_impact = max(hill_impact, min(1.35, float(ecc_down)))
        cad_mult = 1.0
        if act.avg_cadence and 135.0 <= act.avg_cadence <= 205.0:
            cad_mult = max(0.92, min(1.08, 1.0 + (165.0 - act.avg_cadence) * 0.0035))
        gct_drift = raw.get("gct_drift_pct")
        fatigue_mech_mult = 1.0
        if gct_drift is not None and float(gct_drift) > 3.5:
            fatigue_mech_mult = 1.0 + min(0.15, (float(gct_drift) - 3.5) * 0.025)
        mech_load = dist_km * (speed_ratio ** 1.65) * hill_impact * cad_mult * fatigue_mech_mult * 5.65

    trimp_scaled = trimp * (100.0 / max(100.0, trimp_norm_ref))

    if is_run:
        if trimp_scaled > 0 and rtss > 0:
            load = 0.55 * trimp_scaled + 0.45 * rtss
        elif rtss > 0:
            load = rtss
        elif trimp_scaled > 0:
            load = trimp_scaled
        else:
            load = dur_min * 0.75
    else:
        # Cross-training loads cardiovascular system partially, with 0 running orthopedic impact
        factor = 0.55 if sport_l in ("ride", "virtualride", "swim") else 0.30
        load = (trimp_scaled if trimp_scaled > 0 else dur_min * 0.5) * factor
        mech_load = 0.0

    # Aerobic Efficiency Factor: Grade- & Heat/Dewpoint-Adjusted speed (m/min) per bpm
    # Requires >= 20 min (1200s) steady-state running & clean (non-cadence-locked) HR
    eff = None
    if is_run and effective_hr and effective_hr > 90 and act.moving_time_sec >= 1200:
        gap_dist = act.distance_m + 8.0 * max(0.0, act.elevation_gain_m)
        heat_corr = _heat_speed_correction(raw, vdot=athlete.vdot)
        eff = round(((gap_dist / dur_min) * heat_corr) / effective_hr, 4)

    act.trimp = round(trimp, 1)
    act.rtss = round(rtss, 1)
    act.training_load = round(load, 1)
    act.mech_load = round(mech_load, 1)
    act.efficiency_factor = eff
    return act


def is_hard_session(act: Activity, athlete: Athlete) -> bool:
    """Classify whether an activity was a high-stress / quality / long run."""
    if act.sport_type.lower() not in RUN_SPORTS:
        return False
    zones = compute_hr_zones(athlete)
    if act.training_load >= 68 or act.mech_load >= 65:
        return True
    if act.avg_hr and act.avg_hr > zones.z3_max and not is_cadence_locked_hr(act, athlete):
        return True
    if act.moving_time_sec >= 70 * 60:
        return True
    if act.perceived_effort and act.perceived_effort >= 7:
        return True
    return False


def compute_fitness_snapshot(
    athlete: Athlete,
    activities: list[Activity],
    as_of: date,
    latest_readiness: ReadinessCheckin | None = None,
    wellness_summary: Any = None,
) -> FitnessSnapshot:
    """Compute Dual-Load CTL/ATL/TSB, Uncoupled EWMA ACWR, Monotony, Race Predictions & Injury Risk."""
    # Use persisted historical loads (reflecting fitness at the time of the run); recompute if missing
    # OR if a legacy cadence-locked run still has inflated HR TRIMP / efficiency_factor stored.
    start_day = as_of - timedelta(days=140)
    enriched = [
        compute_activity_loads(a, athlete)
        if (
            a.training_load <= 0
            or (a.mech_load <= 0 and a.sport_type.lower() in RUN_SPORTS)
            or (a.trimp > 0 and a.sport_type.lower() in RUN_SPORTS and is_cadence_locked_hr(a, athlete))
        )
        else a
        for a in activities
        if a.run_date <= as_of and not _is_strength_sport(a.sport_type)
    ]

    # Build daily CV & Mechanical load maps over last 140 days up to as_of
    daily_cv: dict[date, float] = {}
    daily_mech: dict[date, float] = {}
    tracked_ext_dates: set[date] = set()
    earliest_act_date: date | None = None
    for a in enriched:
        if a.run_date >= start_day:
            daily_cv[a.run_date] = daily_cv.get(a.run_date, 0.0) + a.training_load
            daily_mech[a.run_date] = daily_mech.get(a.run_date, 0.0) + a.mech_load
            if a.sport_type.lower() in EXTERNAL_TRACKED_SPORTS:
                tracked_ext_dates.add(a.run_date)
            if earliest_act_date is None or a.run_date < earliest_act_date:
                earliest_act_date = a.run_date

    # Inject untracked recurring external sport matches (e.g. Sunday amateur football)
    ext_match_dates: dict[date, int] = {}
    if athlete.preferences.external_sport.enabled:
        lvl = athlete.preferences.external_sport.intensity_level
        c_day = start_day
        while c_day <= as_of:
            if c_day not in tracked_ext_dates:
                m_min = get_match_minutes_for_date(athlete.preferences, c_day)
                if m_min > 0:
                    m_scale = get_match_intensity_scale(athlete.preferences, c_day)
                    m_cv, m_mech = estimate_match_loads(m_min, lvl, intensity_scale=m_scale)
                    daily_cv[c_day] = daily_cv.get(c_day, 0.0) + m_cv
                    daily_mech[c_day] = daily_mech.get(c_day, 0.0) + m_mech
                    ext_match_dates[c_day] = m_min
                    if earliest_act_date is None or c_day < earliest_act_date:
                        earliest_act_date = c_day
            c_day += timedelta(days=1)

    ewma_start = earliest_act_date if earliest_act_date else start_day
    cv_ctl = 0.0
    cv_atl = 0.0
    cv_ctl_prev = 0.0
    cv_atl_prev = 0.0

    mech_ctl = 0.0
    mech_atl = 0.0

    k_cv_ctl = 1.0 - math.exp(-1.0 / 42.0)
    k_mech_ctl = 1.0 - math.exp(-1.0 / 56.0)  # Tendons/bones adapt slower than heart/lungs
    k_atl = 1.0 - math.exp(-1.0 / 7.0)

    # Track chronic load 7 days prior for true Uncoupled EWMA ACWR
    cv_ctl_history: dict[date, float] = {}
    mech_ctl_history: dict[date, float] = {}

    cursor = ewma_start
    days_processed = 0
    while cursor <= as_of:
        c_load = daily_cv.get(cursor, 0.0)
        m_load = daily_mech.get(cursor, 0.0)
        cv_ctl_prev = cv_ctl
        cv_atl_prev = cv_atl

        cv_ctl = cv_ctl + k_cv_ctl * (c_load - cv_ctl)
        cv_atl = cv_atl + k_atl * (c_load - cv_atl)
        mech_ctl = mech_ctl + k_mech_ctl * (m_load - mech_ctl)
        mech_atl = mech_atl + k_atl * (m_load - mech_atl)

        days_processed += 1
        # Store bias-corrected chronic snapshot for uncoupled ACWR lookup
        if earliest_act_date and 7 <= days_processed < 90:
            c_corr = cv_ctl / max(0.25, 1.0 - math.exp(-days_processed / 42.0))
            m_corr = mech_ctl / max(0.22, 1.0 - math.exp(-days_processed / 56.0))
        else:
            c_corr = cv_ctl
            m_corr = mech_ctl
        cv_ctl_history[cursor] = c_corr
        mech_ctl_history[cursor] = m_corr
        cursor += timedelta(days=1)

    if earliest_act_date and 7 <= days_processed < 90:
        cv_ctl_adj = cv_ctl / max(0.25, 1.0 - math.exp(-days_processed / 42.0))
        cv_atl_adj = cv_atl / max(0.50, 1.0 - math.exp(-days_processed / 7.0))
        cv_ctl_prev_adj = cv_ctl_prev / max(0.25, 1.0 - math.exp(-max(1, days_processed - 1) / 42.0))
        cv_atl_prev_adj = cv_atl_prev / max(0.50, 1.0 - math.exp(-max(1, days_processed - 1) / 7.0))
        mech_ctl_adj = mech_ctl / max(0.22, 1.0 - math.exp(-days_processed / 56.0))
        mech_atl_adj = mech_atl / max(0.50, 1.0 - math.exp(-days_processed / 7.0))
    else:
        cv_ctl_adj, cv_atl_adj = cv_ctl, cv_atl
        cv_ctl_prev_adj, cv_atl_prev_adj = cv_ctl_prev, cv_atl_prev
        mech_ctl_adj, mech_atl_adj = mech_ctl, mech_atl

    tsb = cv_ctl_prev_adj - cv_atl_prev_adj

    # Uncoupled Microcycle ACWR: compare Mon-Sun microcycle / 14d rate against chronic EWMA 7 days prior.
    # Eliminates both once-per-week bolus sawtooth (Sunday football) AND weekday-shift double-counting
    # (e.g. Sunday Long Run in Wk 1 followed by Friday/Saturday Long Run in Wk 2), while still catching
    # genuine multi-day binge spikes via a 4-day acute overload guard.
    ref_day = as_of - timedelta(days=7)
    cv_chronic_ref = max(11.5, cv_ctl_history.get(ref_day, cv_ctl_adj))
    mech_chronic_ref = max(11.5, mech_ctl_history.get(ref_day, mech_ctl_adj))

    cur_mon = as_of - timedelta(days=as_of.weekday())
    prev_mon = cur_mon - timedelta(days=7)
    days_into_wk = (as_of - cur_mon).days + 1

    cv_7d = sum(daily_cv.get(as_of - timedelta(days=i), 0.0) for i in range(7)) / 7.0
    mech_7d = sum(daily_mech.get(as_of - timedelta(days=i), 0.0) for i in range(7)) / 7.0
    cv_4d_sum = sum(daily_cv.get(as_of - timedelta(days=i), 0.0) for i in range(4))
    mech_4d_sum = sum(daily_mech.get(as_of - timedelta(days=i), 0.0) for i in range(4))

    cv_cur_wk = sum(daily_cv.get(cur_mon + timedelta(days=i), 0.0) for i in range(days_into_wk)) / 7.0
    mech_cur_wk = sum(daily_mech.get(cur_mon + timedelta(days=i), 0.0) for i in range(days_into_wk)) / 7.0
    cv_prev_wk = sum(daily_cv.get(prev_mon + timedelta(days=i), 0.0) for i in range(7)) / 7.0
    mech_prev_wk = sum(daily_mech.get(prev_mon + timedelta(days=i), 0.0) for i in range(7)) / 7.0
    cv_14d = sum(daily_cv.get(as_of - timedelta(days=i), 0.0) for i in range(14)) / 14.0
    mech_14d = sum(daily_mech.get(as_of - timedelta(days=i), 0.0) for i in range(14)) / 14.0

    cv_micro = max(cv_cur_wk, cv_prev_wk if days_into_wk <= 2 else 0.0, cv_14d)
    mech_micro = max(mech_cur_wk, mech_prev_wk if days_into_wk <= 2 else 0.0, mech_14d)

    # Use raw 7d sliding window only if last 4 days alone exceed 148% of a full 7d chronic week (multi-day binge);
    # otherwise use microcycle / 14d rate so shifting Long Run from Sun (Wk 1) to Fri/Sat (Wk 2) never double-counts!
    cv_acute_eff = cv_7d if cv_4d_sum > (cv_chronic_ref * 7.0 * 1.48) else cv_micro
    mech_acute_eff = mech_7d if mech_4d_sum > (mech_chronic_ref * 7.0 * 1.48) else mech_micro

    cv_acwr = cv_acute_eff / cv_chronic_ref
    mech_acwr = mech_acute_eff / mech_chronic_ref
    acwr = max(cv_acwr, mech_acwr)

    # Rolling volume windows (including 30-day Nielsen 2025 single-session spike anchor
    # and match-normalized, deload-resilient 28-day chronic weekly running capacity)
    d7 = as_of - timedelta(days=6)
    d14 = as_of - timedelta(days=13)
    d21 = as_of - timedelta(days=20)
    d28 = as_of - timedelta(days=27)
    d30 = as_of - timedelta(days=29)
    d35 = as_of - timedelta(days=34)

    runs_7d = [a for a in enriched if a.sport_type.lower() in RUN_SPORTS and d7 <= a.run_date <= as_of]
    runs_prev_7d = [a for a in enriched if a.sport_type.lower() in RUN_SPORTS and d14 <= a.run_date < d7]
    runs_21d = [a for a in enriched if a.sport_type.lower() in RUN_SPORTS and d21 <= a.run_date <= as_of]
    runs_28d = [a for a in enriched if a.sport_type.lower() in RUN_SPORTS and d28 <= a.run_date <= as_of]
    runs_30d = [a for a in enriched if a.sport_type.lower() in RUN_SPORTS and d30 <= a.run_date <= as_of]
    runs_35d = [a for a in enriched if a.sport_type.lower() in RUN_SPORTS and d35 <= a.run_date <= as_of]

    weekly_min = sum(a.moving_time_sec / 60.0 for a in runs_7d)
    weekly_km = sum(a.distance_m / 1000.0 for a in runs_7d)
    prev_weekly_min = sum(a.moving_time_sec / 60.0 for a in runs_prev_7d)
    recent_longest_min_21d = max((a.moving_time_sec / 60.0 for a in runs_21d), default=0.0)
    recent_longest_min_30d = max((a.moving_time_sec / 60.0 for a in runs_30d), default=0.0)
    recent_longest_km_30d = max((a.distance_m / 1000.0 for a in runs_30d), default=0.0)
    recent_longest_km_28d = max((a.distance_m / 1000.0 for a in runs_28d), default=0.0)
    avg_weekly_km_28d = sum(a.distance_m / 1000.0 for a in runs_28d) / 4.0

    # Nielsen (2025) pause-decay: if there was a >=10d hiatus, attenuate >18d-old longest anchors
    runs_18d = [a for a in runs_30d if a.run_date >= as_of - timedelta(days=17)]
    max_min_18d = max((a.moving_time_sec / 60.0 for a in runs_18d), default=0.0)
    max_km_18d = max((a.distance_m / 1000.0 for a in runs_18d), default=0.0)
    run_dates_30 = sorted({a.run_date for a in runs_30d})
    had_gap_10d = False
    if run_dates_30:
        if (as_of - run_dates_30[-1]).days >= 10:
            had_gap_10d = True
        for gi in range(1, len(run_dates_30)):
            if (run_dates_30[gi] - run_dates_30[gi - 1]).days >= 10:
                had_gap_10d = True
                break
    if had_gap_10d and recent_longest_min_30d > max_min_18d and max_min_18d > 0:
        recent_longest_min_30d = 0.5 * max_min_18d + 0.5 * recent_longest_min_30d
        recent_longest_km_30d = 0.5 * max_km_18d + 0.5 * recent_longest_km_30d

    # Strength training is predominantly upper-body and self-scheduled by the athlete -> no running interference gate
    recent_strength_24h = False

    # Compute match-normalized 5-week blocks and take top-3 active blocks so:
    # (a) 0.86 football week scaling never compounds geometrically week-over-week into a volume collapse, and
    # (b) a scheduled 1-week deload or 1 quiet micro-run week never erases proven 30-day endurance capacity.
    norm_wk_blocks: list[float] = []
    for bi in range(5):
        b_end = as_of - timedelta(days=7 * bi)
        b_start = b_end - timedelta(days=6)
        b_run_min = sum(
            a.moving_time_sec / 60.0
            for a in runs_35d
            if b_start <= a.run_date <= b_end
        )
        b_match_min = sum(
            m for md, m in ext_match_dates.items() if b_start <= md <= b_end
        )
        if b_run_min > 0:
            m_scale = 0.62 if b_match_min >= 135 else (0.86 if b_match_min >= 75 else (0.94 if b_match_min >= 40 else 1.0))
            norm_wk_blocks.append(b_run_min / m_scale)
        else:
            norm_wk_blocks.append(0.0)
    active_blocks = sorted([x for x in norm_wk_blocks if x > 0], reverse=True)
    if not active_blocks:
        chronic_weekly_min_28d = 0.0
    elif len(active_blocks) == 1:
        recent_14d_active = norm_wk_blocks[0] > 0 or norm_wk_blocks[1] > 0
        chronic_weekly_min_28d = active_blocks[0] if recent_14d_active else active_blocks[0] * 0.72
    else:
        top_k = active_blocks[:3]
        capped_top0 = min(top_k[0], max(top_k[1] * 1.32, recent_longest_min_30d * 1.28))
        top_k_capped = [capped_top0] + top_k[1:]
        chronic_weekly_min_28d = 0.50 * capped_top0 + 0.50 * (sum(top_k_capped) / len(top_k_capped))

    # Foster's Training Monotony & Strain over last 7 days
    loads_7d = [daily_cv.get(as_of - timedelta(days=i), 0.0) for i in range(7)]
    mean_7d = mean(loads_7d)
    sd_7d = pstdev(loads_7d)
    monotony = (mean_7d / sd_7d) if sd_7d > 1.0 else (1.0 if mean_7d == 0 else 2.5)
    monotony = min(3.5, monotony)
    strain = sum(loads_7d) * monotony

    # Hard days & recency (include external football matches >= 45 min as stressful physiological days)
    hard_runs = [a for a in enriched if is_hard_session(a, athlete)]
    hard_dates_all = {a.run_date for a in hard_runs} | {
        d for d, m in ext_match_dates.items() if m >= 45
    }
    hard_days_7d = len({d for d in hard_dates_all if d7 <= d <= as_of})
    days_since_hard = min((as_of - d).days for d in hard_dates_all) if hard_dates_all else 14
    all_runs = [a for a in enriched if a.sport_type.lower() in RUN_SPORTS]
    days_since_run_only = min((as_of - a.run_date).days for a in all_runs) if all_runs else 14
    past_matches = [d for d, m in ext_match_dates.items() if d <= as_of and m >= 45]
    days_since_match = min((as_of - d).days for d in past_matches) if past_matches else 99
    # A >=45m football match delivers 4-9 km of aerobic + running-impact load -> prevents false "couch detraining"
    # for short 7-17d gaps, while still activating running-specific tendon re-entry if zero runs for >=18 days.
    days_since_run = (
        days_since_run_only
        if (all_runs and days_since_run_only >= 18)
        else min(days_since_run_only, days_since_match)
    )

    # Aerobic Efficiency trend (recent steady-state runs >=20m vs steady-state baseline)
    # Only flags current cardiac fatigue when runs are genuinely recent (<= 7d or >= 2 runs in <= 10d)
    recent_eff_acts = [
        a
        for a in enriched
        if a.efficiency_factor is not None
        and a.moving_time_sec >= 1200
        and a.run_date >= as_of - timedelta(days=10)
    ]
    eff_trend_pct = 0.0
    has_fresh_eff = bool(
        recent_eff_acts
        and (
            len(recent_eff_acts) >= 2
            or (as_of - max(a.run_date for a in recent_eff_acts)).days <= 6
        )
    )
    if has_fresh_eff and athlete.baseline_efficiency and athlete.baseline_efficiency > 0:
        eff_trend_pct = (
            (mean(a.efficiency_factor for a in recent_eff_acts if a.efficiency_factor is not None) - athlete.baseline_efficiency)
            / athlete.baseline_efficiency
            * 100.0
        )

    # Personal HR-Pace regression & continuous durability-adjusted race predictions (Emig & Peltonen 2020; Smyth 2022)
    _, _, hr_r2, hr_n = fit_hr_pace_profile(athlete, enriched, as_of)
    dur_est = 0.85
    if isinstance(getattr(athlete, "twin_profile", None), dict) and athlete.twin_profile.get("durability_index"):
        dur_est = float(athlete.twin_profile["durability_index"])
    pred_5k, pred_10k, pred_hm = predict_race_times(
        athlete.vdot,
        weekly_km_avg=avg_weekly_km_28d,
        longest_km_recent=recent_longest_km_28d,
        durability_index=dur_est,
    )

    # Readiness score (0.0 - 1.0)
    # Eliminate wellness double-counting: ignore synthetic 'Auto wellness sync (Intervals.icu)' check-ins
    # whenever live objective `wellness_summary.has_data` is already active!
    has_live_wellness = bool(wellness_summary is not None and getattr(wellness_summary, "has_data", False))
    effective_readiness = latest_readiness
    if (
        has_live_wellness
        and latest_readiness is not None
        and "auto wellness sync" in (latest_readiness.note or "").lower()
        and not latest_readiness.sick
        and latest_readiness.soreness == 0
    ):
        effective_readiness = None

    readiness = 0.85
    if effective_readiness:
        if effective_readiness.sick or effective_readiness.soreness >= 3:
            readiness = 0.15
        else:
            e_norm = (effective_readiness.energy - 1) / 4.0
            s_norm = (effective_readiness.sleep_quality - 1) / 4.0
            sore_pen = {0: 0.0, 1: 0.12, 2: 0.32, 3: 0.70}.get(effective_readiness.soreness, 0.0)
            rhr_pen = 0.0
            if effective_readiness.resting_hr and effective_readiness.resting_hr > athlete.hr_rest + 5:
                rhr_pen = min(0.25, (effective_readiness.resting_hr - athlete.hr_rest - 4) * 0.03)
            readiness = max(0.15, min(1.0, 0.50 * e_norm + 0.35 * s_norm + 0.15 - sore_pen - rhr_pen))

    # --- Composite Dual-Load Injury Risk Score (0.0 - 1.0) ---
    # Evidence-weighted (Frandsen/Nielsen 2025 BJSM; Impellizzeri 2020/2021; Busso 2003):
    # Tempers raw ACWR ratio dominance while directly tracking single-session spikes, 4d binges & biometrics.
    sens_mult = {"conservative": 1.15, "balanced": 1.0, "ambitious": 0.88}.get(
        athlete.preferences.injury_sensitivity, 1.0
    )

    risk = 0.12
    # 1. Dominant Uncoupled ACWR (tempered per Impellizzeri 2020/2021 while keeping strong overload guard)
    if acwr > 1.20:
        risk += min(0.40, (acwr - 1.20) * 0.90)
    # Extra orthopedic penalty when mechanical ACWR specifically spikes above 1.28
    if mech_acwr > 1.28:
        risk += min(0.16, (mech_acwr - 1.28) * 0.42)
    # 1b. Direct Nielsen (2025 BJSM) single-session spike risk (latest 7d longest vs prior 30d longest)
    if runs_7d:
        prev_30_runs = [a for a in runs_30d if a.run_date < d7]
        prev_max_km = max((a.distance_m / 1000.0 for a in prev_30_runs), default=0.0)
        cur_max_km = max((a.distance_m / 1000.0 for a in runs_7d), default=0.0)
        if prev_max_km >= 3.0 and cur_max_km > prev_max_km * 1.15:
            spike_ratio = (cur_max_km / prev_max_km) - 1.15
            risk += min(0.22, spike_ratio * 0.45)
    # 2. Week-over-week volume jump (compare against max of prev 7d and proven 28d chronic capacity)
    vol_jump_ref = max(prev_weekly_min, chronic_weekly_min_28d * 0.92)
    if vol_jump_ref >= 45 and weekly_min > vol_jump_ref * 1.15:
        jump = (weekly_min / vol_jump_ref) - 1.15
        risk += min(0.25, jump * 0.65)
    # 3. High monotony (> 2.0)
    if monotony > 2.0 and weekly_min > 90:
        risk += min(0.15, (monotony - 2.0) * 0.12)
    # 4. Negative efficiency trend (cardiac drift / fatigue)
    if eff_trend_pct < -3.5:
        risk += min(0.18, abs(eff_trend_pct + 3.5) * 0.035)
    # 5. Low TSB / clustered hard load
    if tsb < -24:
        risk += min(0.20, abs(tsb + 24) * 0.015)
    if hard_days_7d >= 3:
        risk += 0.14
    # 6. Subjective soreness / sickness (manual check-in)
    if effective_readiness:
        if effective_readiness.sick:
            risk = max(risk, 0.90)
        elif effective_readiness.soreness >= 3:
            risk = max(risk, 0.92)
        elif effective_readiness.soreness == 2:
            risk += 0.25
        elif effective_readiness.soreness == 1:
            risk += 0.08
        if effective_readiness.energy <= 2:
            risk += 0.12

    # 7. Objective autonomic biometrics (HRV EWMA + CV, sleep-validated RHR, sleep, respiration)
    if has_live_wellness:
        risk += float(getattr(wellness_summary, "injury_risk_delta", 0.0))
        bio_readiness = float(getattr(wellness_summary, "recovery_score", 80.0)) / 100.0
        if not (effective_readiness and (effective_readiness.sick or effective_readiness.soreness >= 2)):
            # When no separate manual check-in exists, let objective biometrics drive readiness cleanly
            if effective_readiness is None:
                readiness = round(max(0.15, min(1.0, bio_readiness)), 2)
            else:
                readiness = round(max(0.15, min(1.0, 0.55 * readiness + 0.45 * bio_readiness)), 2)

    injury_risk = round(max(0.05, min(1.0, risk * sens_mult)), 2)
    if injury_risk >= 0.72:
        risk_band = "red"
    elif injury_risk >= 0.52:
        risk_band = "orange"
    elif injury_risk >= 0.34:
        risk_band = "yellow"
    else:
        risk_band = "green"

    return FitnessSnapshot(
        snapshot_date=as_of,
        ctl=round(cv_ctl_adj, 1),
        atl=round(cv_atl_adj, 1),
        tsb=round(tsb, 1),
        acwr=round(acwr, 2),
        weekly_minutes_7d=round(weekly_min, 1),
        weekly_km_7d=round(weekly_km, 1),
        prev_weekly_minutes_7d=round(prev_weekly_min, 1),
        monotony=round(monotony, 2),
        strain=round(strain, 0),
        hard_days_last_7d=hard_days_7d,
        days_since_last_hard=days_since_hard,
        days_since_last_run=days_since_run,
        efficiency_trend_pct=round(eff_trend_pct, 1),
        injury_risk=injury_risk,
        risk_band=risk_band,
        readiness_score=round(readiness, 2),
        vdot=athlete.vdot,
        recent_runs_count_28d=len(runs_28d),
        cv_acwr=round(cv_acwr, 2),
        mech_ctl=round(mech_ctl_adj, 1),
        mech_atl=round(mech_atl_adj, 1),
        mech_acwr=round(mech_acwr, 2),
        recent_longest_min_21d=round(recent_longest_min_21d, 1),
        recent_longest_min_30d=round(recent_longest_min_30d, 1),
        recent_longest_km_30d=round(recent_longest_km_30d, 2),
        chronic_weekly_min_28d=round(chronic_weekly_min_28d, 1),
        recent_strength_24h=recent_strength_24h,
        pred_5k_sec=pred_5k,
        pred_10k_sec=pred_10k,
        pred_hm_sec=pred_hm,
        hr_pace_r2=hr_r2,
        hr_pace_samples=hr_n,
        wellness_score=(
            round(float(wellness_summary.recovery_score), 0)
            if (wellness_summary is not None and getattr(wellness_summary, "has_data", False))
            else None
        ),
        wellness_band=(
            str(wellness_summary.status_band)
            if (wellness_summary is not None and getattr(wellness_summary, "has_data", False))
            else ""
        ),
        wellness_summary=(
            wellness_summary.to_dict()
            if (wellness_summary is not None and getattr(wellness_summary, "has_data", False))
            else {}
        ),
    )
