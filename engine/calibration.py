"""Physiological calibration: HR zones, Daniels VDOT pace zones, and auto-calibration."""

from __future__ import annotations

import math
from datetime import date, timedelta
from statistics import median

from models import Activity, Athlete, HeartRateZones, PaceZones


def compute_hr_zones(athlete: Athlete) -> HeartRateZones:
    """Compute 5-zone HR boundaries.

    Uses Friel LTHR model when LTHR is known (most accurate for running),
    falling back to Karvonen Heart Rate Reserve (HRR) otherwise.
    """
    hr_max = max(140, min(225, athlete.hr_max))
    hr_rest = max(35, min(100, athlete.hr_rest))
    if athlete.lthr and 115 <= athlete.lthr < hr_max:
        lthr = athlete.lthr
        z1_max = round(lthr * 0.81)
        z2_max = round(lthr * 0.89)
        z3_max = round(lthr * 0.94)
        z4_max = round(lthr * 1.00)
        return HeartRateZones(
            z1_max=max(hr_rest + 30, z1_max),
            z2_max=min(hr_max - 15, max(z1_max + 5, z2_max)),
            z3_max=min(hr_max - 10, max(z2_max + 4, z3_max)),
            z4_max=min(hr_max - 4, max(z3_max + 4, z4_max)),
            z5_max=hr_max,
        )

    hrr = max(60, hr_max - hr_rest)
    return HeartRateZones(
        z1_max=round(hr_rest + 0.60 * hrr),
        z2_max=round(hr_rest + 0.72 * hrr),
        z3_max=round(hr_rest + 0.82 * hrr),
        z4_max=round(hr_rest + 0.90 * hrr),
        z5_max=hr_max,
    )


def _vo2_from_velocity_m_per_min(v: float) -> float:
    """Daniels & Gilbert oxygen cost equation (ml/kg/min) for running velocity (m/min)."""
    return -4.60 + 0.182258 * v + 0.000104 * (v ** 2)


def _velocity_from_vo2(vo2: float) -> float:
    """Inverse of Daniels & Gilbert equation: returns running velocity in m/min."""
    a = 0.000104
    b = 0.182258
    c = -4.60 - vo2
    disc = max(0.0, b * b - 4.0 * a * c)
    return (-b + math.sqrt(disc)) / (2.0 * a)


def _pct_vo2max_for_duration_min(t_min: float) -> float:
    """Fraction of VO2max sustainable for duration t_min (Daniels & Gilbert)."""
    return (
        0.8
        + 0.1894393 * math.exp(-0.012778 * t_min)
        + 0.2989558 * math.exp(-0.1932605 * t_min)
    )


def vdot_from_performance(distance_m: float, duration_sec: float) -> float:
    """Estimate Daniels VDOT from a maximal / hard effort."""
    if distance_m < 800 or duration_sec < 180:
        return 35.0
    t_min = duration_sec / 60.0
    v_m_per_min = distance_m / t_min
    vo2 = _vo2_from_velocity_m_per_min(v_m_per_min)
    pct = _pct_vo2max_for_duration_min(t_min)
    vdot = vo2 / max(0.5, pct)
    return max(24.0, min(80.0, vdot))


def pace_sec_per_km_at_intensity(vdot: float, pct_vdot: float) -> int:
    """Return pace in sec/km corresponding to a fraction of VDOT."""
    target_vo2 = max(12.0, vdot * pct_vdot)
    v_m_per_min = max(60.0, _velocity_from_vo2(target_vo2))
    return int(round(1000.0 / v_m_per_min * 60.0))


def pace_zones_from_vdot(vdot: float, heat_factor: float = 1.0) -> PaceZones:
    """Derive training pace zones (sec/km) from VDOT with optional heat slowdown factor.

    Standard Daniels physiological fractions:
    - Easy: 66% - 72% VDOT (~25-30s/km wide for comfortable Apple Watch / Garmin pacing)
    - Steady / Marathon: 75% - 82% VDOT
    - Threshold (T): 85% - 89% VDOT
    - Interval / VO2max (I): 95% - 99% VDOT
    - Repetition / Strides (R): ~105% VDOT
    """
    hf = max(1.0, min(1.12, heat_factor))
    return PaceZones(
        easy_slow_sec=int(round(pace_sec_per_km_at_intensity(vdot, 0.66) * hf)),
        easy_fast_sec=int(round(pace_sec_per_km_at_intensity(vdot, 0.72) * hf)),
        steady_slow_sec=int(round(pace_sec_per_km_at_intensity(vdot, 0.75) * hf)),
        steady_fast_sec=int(round(pace_sec_per_km_at_intensity(vdot, 0.82) * hf)),
        threshold_slow_sec=int(round(pace_sec_per_km_at_intensity(vdot, 0.85) * hf)),
        threshold_fast_sec=int(round(pace_sec_per_km_at_intensity(vdot, 0.89) * hf)),
        interval_slow_sec=int(round(pace_sec_per_km_at_intensity(vdot, 0.94) * hf)),
        interval_fast_sec=int(round(pace_sec_per_km_at_intensity(vdot, 0.99) * hf)),
        repetition_sec=int(round(pace_sec_per_km_at_intensity(vdot, 1.04) * hf)),
    )


_NON_STEADY_KEYWORDS = (
    "interval",
    "threshold",
    "sub-threshold",
    "assessment",
    "fartlek",
    "progression",
    "progressie",
    "vo2",
    "hill",
    "heuvel",
    "sprint",
    "track",
    "baan",
    "strides",
    "tempo",
)


def _heat_speed_correction(raw: dict, vdot: float | None = None) -> float:
    """Inverse heat & humidity correction factor (>=1.0) for warm runs (>16°C).

    Grounded in Ely et al. (2007, MSSE) & Mantzios et al. (2022):
    - Above 16°C ambient temperature, thermal strain slows running pace by ~0.35%/°C.
    - High dewpoint (>15°C) impairs evaporative cooling (~+0.22%/°C above 15°C).
    - Recreational / slower runners (VDOT < 38) experience ~15% larger relative slowdown
      due to prolonged heat exposure and lower sweat-efficiency adaptation.
    """
    temp = raw.get("average_weather_temp")
    if temp is None:
        return 1.0
    try:
        t_c = float(temp)
    except (TypeError, ValueError):
        return 1.0
    if t_c <= 16.0 or t_c > 45.0:
        return 1.0
    base_pen = (t_c - 16.0) * 0.0035
    dew = raw.get("average_weather_dewpoint")
    if dew is not None:
        try:
            d_c = float(dew)
            if 15.0 < d_c <= 35.0:
                base_pen += (d_c - 15.0) * 0.0022
        except (TypeError, ValueError):
            pass
    # VDOT scaling (Ely et al. 2007): 1.15x below VDOT 38, linearly tapering to 1.0x at VDOT >= 46
    vdot_scale = 1.0
    if vdot is not None and vdot < 46.0:
        vdot_scale = 1.0 + min(0.15, max(0.0, (46.0 - float(vdot)) / 8.0) * 0.15)
    return min(1.10, 1.0 + base_pen * vdot_scale)


def _expected_hr_from_pace(v_mps: float, athlete: Athlete) -> float:
    """Estimate expected physiological HR (bpm) for running speed via Daniels VO2 + %HRR."""
    vdot = max(24.0, float(athlete.vdot))
    hrr = max(50.0, float(athlete.hr_max - athlete.hr_rest))
    vo2 = _vo2_from_velocity_m_per_min(v_mps * 60.0)
    pct_hrr = max(0.35, min(1.0, (vo2 - 3.5) / max(15.0, vdot - 3.5)))
    return float(athlete.hr_rest) + pct_hrr * hrr


def is_cadence_locked_hr(act: Activity, athlete: Athlete | None = None) -> bool:
    """Detect optical wrist heart-rate cadence lock (sensor locking onto step frequency).

    Uses two layers so genuine Threshold / Assessment / Interval / Progression / Race runs are NOT falsely flagged:
    1. Stream-level detection (`cadence_locked` / `cadence_lock_pct >= 35%` from v2 multi-evidence
       1 Hz stream analysis — trusted regardless of pace because stream analysis is pace-aware).
       Runs verified clean by v2 stream analysis (`cadence_lock_algo_v == 2` and `< 35%`) are not
       overridden by the coarser whole-run fallback.
    2. Whole-run fallback (when no cadence stream exists): requires ALL of:
       - Not a named high-intensity workout (Threshold, Interval, Assessment, VO2, Tempo, Race, Progression)
       - Aerobic/easy whole-run pace (slower than steady_slow_sec when athlete VDOT is known)
       - `145 <= full_cadence <= 205` and `|avg_hr - full_cadence| <= 5.5`
       - `avg_hr >= max(145, expected_hr_from_pace + 12)` when athlete physiology is known
         (or `avg_hr >= 158` and `full_cadence >= 150` when athlete is None)
       - `max_hr` not peaking far above cadence (`max_hr <= full_cadence + 9.0`), because genuine hard
         efforts climb past cadence (e.g. max HR 184 at 171 spm) whereas optical lock stays pinned.
    """
    raw = act.raw_json if isinstance(act.raw_json, dict) else {}

    # Layer 1: Stream-level multi-evidence cadence-lock verdict (highest reliability)
    if raw.get("cadence_locked") or float(raw.get("cadence_lock_pct") or 0.0) >= 35.0:
        return True
    if raw.get("cadence_lock_algo_v") == 2 and "cadence_lock_pct" in raw:
        return False

    # Layer 2: Conservative whole-run fallback (no 1 Hz cadence stream available)
    pace_s = act.avg_pace_sec_per_km
    is_fast_effort = False
    if athlete is not None and pace_s is not None:
        paces = pace_zones_from_vdot(athlete.vdot)
        if pace_s <= paces.steady_slow_sec:
            is_fast_effort = True
    if is_fast_effort:
        return False

    name_l = (act.name or "").lower()
    if any(kw in name_l for kw in _NON_STEADY_KEYWORDS) or "race" in name_l or "wedstrijd" in name_l:
        return False

    if act.avg_hr and act.avg_cadence:
        cad_full = act.avg_cadence * 2.0 if act.avg_cadence < 120.0 else act.avg_cadence
        if not (145.0 <= cad_full <= 205.0 and abs(act.avg_hr - cad_full) <= 5.5):
            return False
        if act.max_hr is not None and act.max_hr > cad_full + 9.0:
            return False
        if athlete is not None and act.distance_m > 500 and act.moving_time_sec > 300:
            gap_v = (act.distance_m + 8.0 * max(0.0, act.elevation_gain_m)) / act.moving_time_sec
            exp_hr = _expected_hr_from_pace(gap_v, athlete)
            return act.avg_hr >= max(145.0, exp_hr + 12.0)
        return act.avg_hr >= 158.0 and cad_full >= 150.0
    return False


def estimate_vdot_from_submax_run(act: Activity, athlete: Athlete) -> float | None:
    """Estimate VDOT from a submaximal steady effort using Heart Rate Reserve (HRR) ratio.

    Priority 1 (stream-based, highest accuracy): uses the clean intra-run steady-state
    segment (`steady_mps`/`steady_hr`, or `steady5_mps`/`steady5_hr` for structured workouts)
    extracted from second-by-second streams — completely free of warm-up, cooldown & rest pauses.

    Priority 2 (whole-run fallback for CSV/legacy runs without streams): only uses genuine
    steady-state aerobic runs >= 20 min (1200s) with 58%-85% HRR, excluding interval,
    threshold, progression, and assessment workouts whose rest pauses distort whole-run averages.
    """
    hrr = max(50.0, athlete.hr_max - athlete.hr_rest)
    raw = act.raw_json if isinstance(act.raw_json, dict) else {}

    # 1. Stream-based intra-run steady-state block (WU/CD/rest-free!)
    # Reject stream steady HR on heavily cadence-locked runs (>= 55% locked).
    s_mps = raw.get("steady_mps") or raw.get("steady5_mps")
    s_hr = raw.get("steady_hr") or raw.get("steady5_hr")
    heavy_lock = is_cadence_locked_hr(act, athlete) and float(raw.get("cadence_lock_pct") or 100.0) >= 55.0
    if s_mps and s_hr and act.moving_time_sec >= 900 and not heavy_lock:
        mps = float(s_mps)
        hr_val = float(s_hr)
        pct_hrr = (hr_val - athlete.hr_rest) / hrr
        if 1.65 <= mps <= 6.5 and 0.56 <= pct_hrr <= 0.94:
            # Apply gentle proportional elevation adjustment if the run was hilly
            elev_ratio = (
                (8.0 * max(0.0, act.elevation_gain_m)) / max(1000.0, act.distance_m)
                if act.distance_m >= 1500
                else 0.0
            )
            elev_factor = 1.0 + min(0.12, elev_ratio)
            heat_corr = _heat_speed_correction(raw, vdot=athlete.vdot)
            v_m_per_min = mps * 60.0 * elev_factor * heat_corr
            vo2_run = _vo2_from_velocity_m_per_min(v_m_per_min)
            # Swain (1997) + Daniels recreational economy offset (eliminates double -8.10 shift & speed bias)
            pct_vdot = 0.14 + 0.86 * pct_hrr
            est_vdot = vo2_run / max(0.45, pct_vdot)
            if 24.0 <= est_vdot <= 75.0:
                return est_vdot

    # 2. Whole-run fallback (when no intra-run streams are available)
    if is_cadence_locked_hr(act, athlete):
        return None
    if act.moving_time_sec < 1200 or act.distance_m < 2500 or not act.avg_hr:
        return None
    name_l = (act.name or "").lower()
    if any(kw in name_l for kw in _NON_STEADY_KEYWORDS):
        return None
    vi = raw.get("icu_variability_index")
    if vi is not None and float(vi) > 1.08:
        return None
    pct_hrr = (act.avg_hr - athlete.hr_rest) / hrr
    # Whole-run fallback capped at 85% HRR (above 85% HRR non-stream runs are typically threshold/intervals)
    if pct_hrr < 0.56 or pct_hrr > 0.85:
        return None
    # Gentle duration cardiac-drift correction (-0.08% HR/min above 30 min, capped at 50 extra min)
    dur_m = act.moving_time_sec / 60.0
    drift_hr_adj = 1.0 - (0.0008 * max(0.0, min(50.0, dur_m - 30.0)))
    pct_hrr_adj = max(0.52, min(0.92, ((act.avg_hr * drift_hr_adj) - athlete.hr_rest) / hrr))
    # Grade-adjusted distance (10m gain ≈ +80m flat energy cost) + inverse heat/dewpoint correction
    adj_dist = act.distance_m + 8.0 * max(0.0, act.elevation_gain_m)
    heat_corr = _heat_speed_correction(raw, vdot=athlete.vdot)
    v_m_per_min = (adj_dist / dur_m) * heat_corr
    vo2_run = _vo2_from_velocity_m_per_min(v_m_per_min)
    pct_vdot = 0.14 + 0.86 * pct_hrr_adj
    est_vdot = vo2_run / max(0.45, pct_vdot)
    if 24.0 <= est_vdot <= 75.0:
        return est_vdot
    return None


def fit_hr_pace_profile(
    athlete: Athlete, activities: list[Activity], as_of: date, lookback_days: int = 180
) -> tuple[float, float, float, int]:
    """Fit a recency-weighted linear regression of running speed (m/min) vs avg HR (bpm).

    Returns (slope, intercept, r_squared, sample_count).
    Uses exponential recency half-life of 60 days so recent fitness dominates.
    """
    cutoff = as_of - timedelta(days=lookback_days)
    pts: list[tuple[float, float, float]] = []  # (hr, speed_m_min, weight)
    for a in activities:
        if (
            a.run_date < cutoff
            or a.run_date > as_of
            or a.sport_type.lower() not in ("run", "trailrun", "virtualrun", "treadmill")
            or a.moving_time_sec < 600
            or a.distance_m < 1500
            or not a.avg_hr
            or is_cadence_locked_hr(a, athlete)
            or not (athlete.hr_rest + 25 <= a.avg_hr <= athlete.hr_max)
        ):
            continue
        age_days = max(0, (as_of - a.run_date).days)
        w = math.exp(-age_days / 60.0)
        adj_dist = a.distance_m + 8.0 * max(0.0, a.elevation_gain_m)
        spd = adj_dist / (a.moving_time_sec / 60.0)
        if 85.0 <= spd <= 350.0:
            pts.append((a.avg_hr, spd, w))

    n = len(pts)
    if n < 5:
        return (0.0, 0.0, 0.0, n)

    w_sum = sum(w for _, _, w in pts)
    mx = sum(x * w for x, _, w in pts) / w_sum
    my = sum(y * w for _, y, w in pts) / w_sum
    sxx = sum(w * (x - mx) ** 2 for x, _, w in pts)
    syy = sum(w * (y - my) ** 2 for _, y, w in pts)
    sxy = sum(w * (x - mx) * (y - my) for x, y, w in pts)

    if sxx < 10.0 or syy < 5.0:
        return (0.0, 0.0, 0.0, n)

    slope = sxy / sxx
    intercept = my - slope * mx
    r2 = max(0.0, min(1.0, (sxy ** 2) / (sxx * syy)))
    if slope <= 0:
        return (0.0, 0.0, 0.0, n)
    return (round(slope, 4), round(intercept, 2), round(r2, 3), n)


def predict_race_times(
    vdot: float,
    weekly_km_avg: float = 15.0,
    longest_km_recent: float = 8.0,
    durability_index: float = 0.85,
) -> tuple[int, int, int]:
    """Predict realistic 5K, 10K, and Half Marathon times (seconds) via Emig-Peltonen / Smyth Durability model.

    Replaces coarse 3-step Riegel thresholds with a smooth continuous endurance-decay exponent
    governed by 28-day weekly mileage, longest recent run, and physiological durability_index
    (Emig & Peltonen 2020 Nature Comm; Smyth et al. 2022 EJAP).
    """
    # Exact 5K velocity from Daniels equations via binary search on duration
    lo_min, hi_min = 12.0, 45.0
    for _ in range(28):
        mid = (lo_min + hi_min) / 2.0
        v = 5000.0 / mid
        est_vdot = _vo2_from_velocity_m_per_min(v) / max(0.5, _pct_vo2max_for_duration_min(mid))
        if est_vdot > vdot:
            lo_min = mid
        else:
            hi_min = mid
    t5k_sec = ((lo_min + hi_min) / 2.0) * 60.0

    # Continuous Durability-Endurance exponent (smoothly spans ~1.058 elite/high-vol to ~1.115 low-vol/low-dur)
    wk_km = max(0.0, float(weekly_km_avg))
    lr_km = max(0.0, float(longest_km_recent))
    dur = max(0.45, min(0.98, float(durability_index)))
    vol_factor = 0.55 * math.exp(-wk_km / 38.0) + 0.45 * math.exp(-lr_km / 14.0)
    dur_scale = 1.30 - 0.55 * dur
    exp_hm = max(1.056, min(1.125, 1.058 + 0.052 * vol_factor * dur_scale))
    exp_10k = max(1.050, min(1.098, 1.052 + 0.72 * (exp_hm - 1.058)))

    t10k_sec = t5k_sec * (2.0 ** exp_10k)
    thm_sec = t5k_sec * ((21.0975 / 5.0) ** exp_hm)
    return (int(round(t5k_sec)), int(round(t10k_sec)), int(round(thm_sec)))


def calibrate_athlete_from_activities(
    athlete: Athlete, activities: list[Activity], as_of: date
) -> tuple[Athlete, list[str]]:
    """Update athlete VDOT, baseline efficiency, assessment dates & HR bounds from recent runs.

    Recognizes assessments both by title AND physiologically (e.g. an Apple Watch run
    titled 'Hardloopsessie' of 10-35 min peaking at >= 93% HRmax is a valid 6-min/speed
    calibration effort, and 4+ recent HR+pace runs already calibrate running economy).
    """
    notes: list[str] = []
    cutoff = as_of - timedelta(days=120)
    runs = [
        a
        for a in activities
        if a.run_date >= cutoff
        and a.run_date <= as_of
        and a.sport_type.lower() in ("run", "trailrun", "virtualrun", "treadmill")
        and a.distance_m >= 1000
        and a.moving_time_sec >= 300
    ]
    if not runs:
        return athlete, notes

    # 1. Check for plausible higher observed HR max (ignore spikes > 215 and cadence-locked runs)
    valid_max_hrs = [
        int(round(a.max_hr))
        for a in runs
        if a.max_hr and 155 <= a.max_hr <= 215 and not is_cadence_locked_hr(a, athlete)
    ]
    if valid_max_hrs:
        observed_max = max(valid_max_hrs)
        if observed_max > athlete.hr_max and observed_max <= athlete.hr_max + 12:
            athlete.hr_max = observed_max
            notes.append(f"HR max bijgesteld naar {observed_max} bpm op basis van recente run.")

    # 2. Multi-Evidence Bayesian VDOT & Auto-LTHR evidence extraction
    hrr = max(50.0, float(athlete.hr_max - athlete.hr_rest))
    lthr_est = (
        float(athlete.lthr)
        if (athlete.lthr and 115 <= athlete.lthr < athlete.hr_max)
        else float(round(athlete.hr_rest + 0.86 * hrr))
    )
    verified_perf_samples: list[tuple[float, float]] = []  # (vdot, weight) bidirectional continuous races/TTs
    speed_test_samples: list[tuple[float, float]] = []  # (vdot, weight) solo 6-min field tests (lower bound)
    submax_samples: list[tuple[float, float, bool]] = []  # (vdot, weight, is_stream)
    reg_pts: list[tuple[float, float, float]] = []  # (hr, v_m_min, weight) for Ridge v(HR)@LTHR
    lthr_candidates: list[float] = []
    eff_values: list[float] = []
    hr_runs_45d: list[Activity] = []

    _wucd_workout_kw = (
        "interval",
        "strides",
        "6 min",
        "6-min",
        "assess",
        "threshold",
        "drempel",
        "easy",
        "recovery",
        "herstel",
        "samenloop",
    )

    for a in runs:
        name_l = a.name.lower()
        age_days = max(0, (as_of - a.run_date).days)
        recency = math.exp(-age_days / 48.0)
        raw = a.raw_json if isinstance(a.raw_json, dict) else {}
        heat_corr = _heat_speed_correction(raw, vdot=athlete.vdot)
        cad_locked = is_cadence_locked_hr(a, athlete)
        is_6min_name = "6 min" in name_l or "6-min" in name_l or "assessment" in name_l
        # Physiological signature of a TAO 6-min assessment (incl. WU/CD: 10-35 min with peak >= 93% HRmax)
        # Guarded against cadence-lock so PPG HR spikes (e.g. 180 bpm on an Easy run) never fake a speed test!
        is_phys_speed_test = bool(
            not cad_locked
            and a.max_hr
            and a.max_hr >= athlete.hr_max * 0.93
            and 600 <= a.moving_time_sec <= 2400
        )
        # Or a solid threshold/tempo/race run (>= 25 min peaking >= 90% HRmax)
        is_hard_calibration_run = bool(
            not cad_locked
            and a.max_hr
            and a.max_hr >= athlete.hr_max * 0.90
            and a.moving_time_sec >= 1500
        )

        # Auto-LTHR evidence: genuine continuous race / TT runs ONLY (no WU/CD workouts whose
        # warm-up/cool-down artificially depress whole-run avg_hr by 5-10 bpm!).
        if (
            not cad_locked
            and a.avg_hr
            and a.max_hr
            and 1200 <= a.moving_time_sec <= 3600
            and a.avg_hr >= athlete.hr_max * 0.875
            and a.max_hr >= athlete.hr_max * 0.94
            and not any(k in name_l for k in _wucd_workout_kw)
        ):
            # 20-28m continuous all-out race sits slightly above 60m LTHR (~1.03x); >=28m approximates LTHR
            cand_lthr = a.avg_hr * (0.97 if a.moving_time_sec < 1680 else 1.0)
            lthr_candidates.append(cand_lthr)

        peak6_mps = float(raw.get("peak_6min_mps") or 0.0)
        if peak6_mps >= 2.2 and not cad_locked and (is_6min_name or is_phys_speed_test):
            # Solo 6-min field test: Daniels 6-min curve assumes 106.9% VO2max (all-out track race),
            # so solo recreational field tests are treated as an upward lower bound (never dragging
            # clean aerobic VDOT down by >2 pts).
            if a.max_hr and a.max_hr >= athlete.hr_max * 0.93:
                effort_adj = min(1.03, max(1.0, (0.97 / (a.max_hr / athlete.hr_max))))
                v6 = vdot_from_performance(peak6_mps * 360.0 * heat_corr * effort_adj, 360.0)
                speed_test_samples.append((v6, 2.0 * recency))
            if not athlete.last_6min_assessment or a.run_date.isoformat() > athlete.last_6min_assessment:
                athlete.last_6min_assessment = a.run_date.isoformat()
        elif is_6min_name and 300 <= a.moving_time_sec <= 480:
            adj_d = (a.distance_m + 8.0 * max(0.0, a.elevation_gain_m)) * heat_corr
            v = vdot_from_performance(adj_d, a.moving_time_sec)
            speed_test_samples.append((v, 2.0 * recency))
            if not athlete.last_6min_assessment or a.run_date.isoformat() > athlete.last_6min_assessment:
                athlete.last_6min_assessment = a.run_date.isoformat()
        elif is_phys_speed_test or is_hard_calibration_run:
            if not athlete.last_6min_assessment or a.run_date.isoformat() > athlete.last_6min_assessment:
                athlete.last_6min_assessment = a.run_date.isoformat()

        if "economy" in name_l and a.distance_m >= 2800:
            if not athlete.last_economy_assessment or a.run_date.isoformat() > athlete.last_economy_assessment:
                athlete.last_economy_assessment = a.run_date.isoformat()

        # Genuine continuous near-maximal race / time-trial (>= 15 min, avg HR >= 90% HRmax, no WU/CD)
        # Bidirectional: calibrates VDOT both UP and DOWN when an athlete runs an actual race/TT.
        if (
            a.avg_hr
            and not cad_locked
            and a.moving_time_sec >= 900
            and a.avg_hr >= athlete.hr_max * 0.90
            and not any(k in name_l for k in ("interval", "strides", "6 min", "6-min", "assess", "threshold", "drempel"))
        ):
            adj_d = (a.distance_m + 8.0 * max(0.0, a.elevation_gain_m)) * heat_corr
            verified_perf_samples.append((vdot_from_performance(adj_d, a.moving_time_sec), 2.5 * recency))

        sub_v = estimate_vdot_from_submax_run(a, athlete)
        if sub_v is not None:
            has_long_stream = bool(raw.get("steady_mps"))
            has_short_stream = bool(raw.get("steady5_mps"))
            is_stream = has_long_stream or has_short_stream
            stream_mult = 1.75 if has_long_stream else (1.20 if has_short_stream else 1.0)
            dur_conf = min(1.0, max(0.55, a.moving_time_sec / 2100.0))
            hr_used = float(raw.get("steady_hr") or raw.get("steady5_hr") or a.avg_hr or 0.0)
            pct_hrr_used = (hr_used - athlete.hr_rest) / hrr if hr_used else 0.70
            # Down-weight very slow runs (<62% HRR, e.g. faster partner on joint run) to prevent low-speed bias
            spd_conf = 0.45 if pct_hrr_used < 0.62 else 1.0
            if any(kw in name_l for kw in ("progression", "progressie", "interval", "threshold")):
                dur_conf *= 0.75
            w_sample = recency * stream_mult * dur_conf * spd_conf
            submax_samples.append((sub_v, w_sample, is_stream))

            # Feed clean (HR, speed) pair into Ridge v(HR)@LTHR estimator
            if is_stream:
                v_reg = float(raw.get("steady_mps") or raw.get("steady5_mps") or 0.0) * 60.0 * heat_corr
            else:
                adj_d = a.distance_m + 8.0 * max(0.0, a.elevation_gain_m)
                v_reg = (adj_d / (a.moving_time_sec / 60.0)) * heat_corr
            if 0.56 <= pct_hrr_used <= 0.90 and 100.0 <= v_reg <= 260.0:
                reg_pts.append((hr_used, v_reg, recency * (1.8 if is_stream else 1.0)))

        if a.avg_hr and not cad_locked and a.avg_hr > athlete.hr_rest + 25 and a.moving_time_sec >= 600:
            if (as_of - a.run_date).days <= 45:
                hr_runs_45d.append(a)

    # Stateless / idempotent Auto-LTHR calibration (only from genuine continuous races/TTs)
    lthr_lo = int(round(athlete.hr_max * 0.85))
    lthr_hi = int(round(athlete.hr_max * 0.92))
    prior_lthr = max(lthr_lo, min(lthr_hi, int(round(athlete.hr_rest + 0.86 * hrr))))
    if lthr_candidates and (athlete.lthr is None or len(lthr_candidates) >= 2):
        med_lthr = median(lthr_candidates)
        clamped_lthr = max(lthr_lo, min(lthr_hi, int(round(med_lthr))))
        if athlete.lthr is None:
            athlete.lthr = clamped_lthr
            notes.append(f"LTHR automatisch gekalibreerd op {clamped_lthr} bpm.")
        else:
            # Anchor blend on stateless physiological prior (NOT recursive athlete.lthr) for strict idempotency
            target_lthr = max(lthr_lo, min(lthr_hi, int(round(0.4 * prior_lthr + 0.6 * clamped_lthr))))
            if abs(target_lthr - athlete.lthr) >= 3:
                athlete.lthr = target_lthr
                notes.append(f"LTHR bijgesteld naar {target_lthr} bpm op basis van continue races/tests.")

    # Steady-state (>= 20 min) Efficiency Factor baseline over last 180d (avoids 10-min HR warm-up lag inflation)
    eff_cutoff = as_of - timedelta(days=180)
    for a in activities:
        if (
            eff_cutoff <= a.run_date <= as_of
            and a.sport_type.lower() in ("run", "trailrun", "virtualrun", "treadmill")
            and a.avg_hr
            and not is_cadence_locked_hr(a, athlete)
            and a.avg_hr > athlete.hr_rest + 25
            and a.moving_time_sec >= 1200
            and a.distance_m >= 2000
        ):
            adj_dist = a.distance_m + 8.0 * max(0.0, a.elevation_gain_m)
            heat_corr = _heat_speed_correction(a.raw_json if isinstance(a.raw_json, dict) else {}, vdot=athlete.vdot)
            speed_m_min = (adj_dist / (a.moving_time_sec / 60.0)) * heat_corr
            eff_values.append(speed_m_min / a.avg_hr)

    # If the athlete has >= 4 recent runs with HR & pace data, running economy is already calibrated
    if len(hr_runs_45d) >= 4:
        latest_hr_date = max(a.run_date for a in hr_runs_45d).isoformat()
        if not athlete.last_economy_assessment or latest_hr_date > athlete.last_economy_assessment:
            athlete.last_economy_assessment = latest_hr_date

    # Idempotent (stateless) Multi-Evidence Bayesian VDOT Fusion:
    # 1) Huber-damped submax steady-state pool
    # 2) Interpolation-gated & Ridge-regularized v(HR)@LTHR regression (no blind extrapolation!)
    # 3) Bidirectional confidence-weighted verified tests / threshold / race performances
    sub_target: float | None = None
    sub_total_w = 0.0
    has_stream_sub = any(is_s for _, _, is_s in submax_samples)
    if len(submax_samples) >= 2 or has_stream_sub:
        weights = [w for _, w, _ in submax_samples]
        values = [v for v, _, _ in submax_samples]
        # Single-run dominance cap: when >=3 runs exist, no single run may exceed 35% of total weight
        if len(weights) >= 3:
            for _ in range(3):
                tot = sum(weights)
                if tot <= 0:
                    break
                cap_w = 0.35 * tot
                weights = [min(w, cap_w) for w in weights]
        # 1. Weighted median as robust center
        paired = sorted(zip(values, weights), key=lambda item: item[0])
        total_w = sum(w for _, w in paired)
        cum_w = 0.0
        med_v = paired[-1][0]
        for v_s, w_s in paired:
            cum_w += w_s
            if cum_w >= 0.50 * total_w:
                med_v = v_s
                break
        # 2. One-step Huber-damped weighted mean around median (delta = 1.5 VDOT points)
        delta_h = 1.5
        h_num = 0.0
        h_den = 0.0
        for v_s, w_s in paired:
            resid = abs(v_s - med_v)
            h_scale = 1.0 if resid <= delta_h else (delta_h / resid)
            hw = w_s * h_scale
            h_num += v_s * hw
            h_den += hw
        sub_target = (h_num / h_den) if h_den > 0 else med_v
        sub_total_w = min(4.0, h_den)

    # Interpolation-gated & Ridge-regularized v(HR)@LTHR estimator
    reg_vdot: float | None = None
    reg_w = 0.0
    if len(reg_pts) >= 8:
        hrs_only = [h for h, _, _ in reg_pts]
        if (max(hrs_only) - min(hrs_only)) >= 20.0 and max(hrs_only) >= (lthr_est - 14.0):
            w_sum = sum(w for _, _, w in reg_pts)
            mh = sum(h * w for h, _, w in reg_pts) / w_sum
            mv = sum(v * w for _, v, w in reg_pts) / w_sum
            sxx = sum(w * (h - mh) ** 2 for h, _, w in reg_pts)
            syy = sum(w * (v - mv) ** 2 for _, v, w in reg_pts)
            sxy = sum(w * (h - mh) * (v - mv) for h, v, w in reg_pts)
            if sxx > 40.0 and syy > 20.0 and sxy > 0:
                r_val = sxy / math.sqrt(sxx * syy)
                if r_val >= 0.50:
                    # Ridge shrinkage toward physiological prior slope b0 = 1.05 m/min/bpm
                    lam = 60.0
                    b = max(0.35, min(1.55, (sxy + lam * 1.05) / (sxx + lam)))
                    v_lthr = mv + b * (lthr_est - mh)
                    if 115.0 <= v_lthr <= 310.0:
                        est_r = _vo2_from_velocity_m_per_min(v_lthr) / 0.88
                        if sub_target is not None:
                            est_r = max(sub_target - 2.5, min(sub_target + 2.5, est_r))
                        if 24.0 <= est_r <= 75.0:
                            reg_vdot = est_r
                            reg_w = 1.6 * (r_val ** 2)

    # Multi-evidence fusion (replaces one-way hard>=sub ratchet so verified tests can calibrate BOTH ways!)
    components: list[tuple[float, float]] = []
    if sub_target is not None:
        components.append((sub_target, max(1.0, sub_total_w)))
    if reg_vdot is not None:
        components.append((reg_vdot, reg_w))
    if verified_perf_samples:
        # Outlier guard: reject single uncorroborated GPS spike > 7 VDOT above submax estimate
        clean_perf = [
            (hv, w)
            for hv, w in verified_perf_samples
            if not (sub_target is not None and len(verified_perf_samples) == 1 and hv > sub_target + 7.0)
        ]
        if clean_perf:
            vp_tot = sum(w for _, w in clean_perf)
            vp_val = sum(v * w for v, w in clean_perf) / vp_tot
            components.append((vp_val, min(4.5, vp_tot * 1.4)))
    if speed_test_samples:
        clean_st = [
            (hv, w)
            for hv, w in speed_test_samples
            if not (sub_target is not None and len(speed_test_samples) == 1 and hv > sub_target + 7.0)
        ]
        if clean_st:
            st_tot = sum(w for _, w in clean_st)
            st_val = sum(v * w for v, w in clean_st) / st_tot
            # Solo 6-min field tests assume 106.9% VO2max (Daniels track curve), so recreational
            # athletes often under-pace them; only blend if >= sub_target - 1.5 (or no submax exists).
            if sub_target is None or st_val >= sub_target - 1.5:
                components.append((st_val, min(3.0, st_tot)))

    target_vdot: float | None = None
    if components:
        c_tot = sum(w for _, w in components)
        target_vdot = sum(v * w for v, w in components) / c_tot

    if target_vdot is not None:
        new_vdot = round(max(25.0, min(75.0, target_vdot)), 2)
        if abs(new_vdot - athlete.vdot) >= 0.15:
            notes.append(f"VDOT gekalibreerd van {athlete.vdot:.1f} naar {new_vdot:.1f}.")
            athlete.vdot = new_vdot
            athlete.vdot_updated_at = as_of.isoformat()

    if len(eff_values) >= 3:
        athlete.baseline_efficiency = round(median(eff_values), 4)

    return athlete, notes
