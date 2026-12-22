"""Physiological Digital Twin: Personal Parameter Fitting from Athlete History.

Fits athlete-specific physiological parameters directly from historical runs rather
than relying on generic population constants:
1. Critical Speed (CS, m/s) & Anaerobic Distance Capacity (D', meters) via
   upper-envelope hyperbolic speed-duration fitting (Jones / Skiba model).
2. Runner Archetype classification (Aerobic Diesel / Balanced / Speedster).
3. Personal Fatigue Decay Time Constant (tau_atl, 5.0-10.0 days) estimated from
   post-hard-run Aerobic Efficiency recovery lag in the athlete's own history.
4. Aerobic Durability Index (long-run vs short-run efficiency retention + Pa:Hr drift).
5. Adaptive Bayesian tolerance factor updated from post-run RPE feedback.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, timedelta
from statistics import mean, median
from typing import Any

from engine.calibration import fit_hr_pace_profile, is_cadence_locked_hr, pace_zones_from_vdot
from models import Activity, Athlete, format_pace


RUN_SPORTS = {"run", "trailrun", "virtualrun", "treadmill"}


@dataclass
class DigitalTwinProfile:
    critical_speed_mps: float  # Highest sustainable aerobic speed (m/s)
    d_prime_m: float  # Finite anaerobic work capacity above CS (meters)
    archetype: str  # "aerobic_diesel", "balanced", "speedster"
    archetype_label_nl: str
    personal_atl_tau: float  # Fitted fatigue decay constant (days, default 7.0)
    personal_hard_gap_days: int  # Minimum recovery days after hard/long run (2 or 3)
    durability_index: float  # 0.0 - 1.0 (long-run HR efficiency retention)
    efficiency_trend_per_month_pct: float  # 90d efficiency slope
    hr_pace_slope: float
    hr_pace_intercept: float
    hr_pace_r2: float
    hr_pace_samples: int
    tolerance_factor: float = 1.0  # Bayesian RPE feedback multiplier (0.80 - 1.20)
    avg_decoupling_pct: float | None = None
    fitted_from_runs: int = 0
    summary_notes: list[str] = field(default_factory=list)

    @property
    def cs_pace_sec_per_km(self) -> int:
        return int(round(1000.0 / max(1.5, self.critical_speed_mps)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "critical_speed_mps": round(self.critical_speed_mps, 3),
            "cs_pace_sec_per_km": self.cs_pace_sec_per_km,
            "d_prime_m": round(self.d_prime_m, 1),
            "archetype": self.archetype,
            "archetype_label_nl": self.archetype_label_nl,
            "personal_atl_tau": round(self.personal_atl_tau, 2),
            "personal_hard_gap_days": self.personal_hard_gap_days,
            "durability_index": round(self.durability_index, 2),
            "efficiency_trend_per_month_pct": round(self.efficiency_trend_per_month_pct, 2),
            "hr_pace_slope": self.hr_pace_slope,
            "hr_pace_intercept": self.hr_pace_intercept,
            "hr_pace_r2": self.hr_pace_r2,
            "hr_pace_samples": self.hr_pace_samples,
            "tolerance_factor": round(self.tolerance_factor, 3),
            "avg_decoupling_pct": (
                round(self.avg_decoupling_pct, 2) if self.avg_decoupling_pct is not None else None
            ),
            "fitted_from_runs": self.fitted_from_runs,
            "summary_notes": list(self.summary_notes),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> DigitalTwinProfile | None:
        if not data or "critical_speed_mps" not in data:
            return None
        return cls(
            critical_speed_mps=float(data["critical_speed_mps"]),
            d_prime_m=float(data.get("d_prime_m", 160.0)),
            archetype=str(data.get("archetype", "balanced")),
            archetype_label_nl=str(data.get("archetype_label_nl", "Gebalanceerd")),
            personal_atl_tau=float(data.get("personal_atl_tau", 7.0)),
            personal_hard_gap_days=int(data.get("personal_hard_gap_days", 2)),
            durability_index=float(data.get("durability_index", 0.78)),
            efficiency_trend_per_month_pct=float(data.get("efficiency_trend_per_month_pct", 0.0)),
            hr_pace_slope=float(data.get("hr_pace_slope", 0.0)),
            hr_pace_intercept=float(data.get("hr_pace_intercept", 0.0)),
            hr_pace_r2=float(data.get("hr_pace_r2", 0.0)),
            hr_pace_samples=int(data.get("hr_pace_samples", 0)),
            tolerance_factor=float(data.get("tolerance_factor", 1.0)),
            avg_decoupling_pct=data.get("avg_decoupling_pct"),
            fitted_from_runs=int(data.get("fitted_from_runs", 0)),
            summary_notes=list(data.get("summary_notes") or []),
        )


def _fit_critical_speed_and_d_prime(
    athlete: Athlete, runs: list[Activity], as_of: date
) -> tuple[float, float, str, str]:
    """Fit hyperbolic Critical Speed (CS) and D' within the physiologically valid 2-20 min domain.

    Grounded in Jones et al. (2019 Sports Med; 2023 J Physiol):
    - Strictly limits maximal envelope to 180-1260s (3-21 min) over the last 180 days.
    - Requires high-intensity verification (`max_hr >= 91% HRmax` or `>= 82-84% HRR` + brisk speed)
      so submaximal easy runs or unverified `peak_6min_mps` streams cannot corrupt CS / D'.
    - Applies Bayesian shrinkage toward physiological VDOT prior (vdot_cs_mps, D'=165m).
    """
    paces = pace_zones_from_vdot(athlete.vdot)
    vdot_cs_mps = 1000.0 / paces.threshold_slow_sec  # physiological prior CS
    hrr = max(50.0, float(athlete.hr_max - athlete.hr_rest))

    cutoff = as_of - timedelta(days=180)
    short_best: tuple[float, float] | None = None  # (t_sec, dist_m) in 180..480s
    med_best: tuple[float, float] | None = None    # (t_sec, dist_m) in 600..1260s

    for a in runs:
        if a.run_date < cutoff or a.run_date > as_of:
            continue
        raw = a.raw_json if isinstance(a.raw_json, dict) else {}
        cad_locked = is_cadence_locked_hr(a, athlete)
        pct_hrr = ((a.avg_hr - athlete.hr_rest) / hrr) if (a.avg_hr and not cad_locked) else 0.0
        is_max_hr = bool(a.max_hr and not cad_locked and a.max_hr >= athlete.hr_max * 0.91)

        # Stream peak 6-min effort only when HR-verified as near-maximal
        p6 = float(raw.get("peak_6min_mps") or 0.0)
        if p6 >= max(2.2, vdot_cs_mps * 0.98) and p6 <= 6.5 and is_max_hr:
            if short_best is None or p6 > (short_best[1] / short_best[0]):
                short_best = (360.0, p6 * 360.0)

        if 180 <= a.moving_time_sec <= 480 and a.distance_m >= 700:
            gap_d = a.distance_m + 8.0 * max(0.0, a.elevation_gain_m)
            spd = gap_d / a.moving_time_sec
            if (is_max_hr or pct_hrr >= 0.84) and vdot_cs_mps * 0.98 <= spd <= 6.5:
                if short_best is None or spd > (short_best[1] / short_best[0]):
                    short_best = (float(a.moving_time_sec), gap_d)

        if 600 <= a.moving_time_sec <= 1260 and a.distance_m >= 1800:
            gap_d = a.distance_m + 8.0 * max(0.0, a.elevation_gain_m)
            spd = gap_d / a.moving_time_sec
            if (is_max_hr or pct_hrr >= 0.82) and vdot_cs_mps * 0.93 <= spd <= 6.5:
                if med_best is None or spd > (med_best[1] / med_best[0]):
                    med_best = (float(a.moving_time_sec), gap_d)

    cs_mps = vdot_cs_mps
    d_prime = 165.0

    if short_best is not None and med_best is not None and (med_best[0] - short_best[0]) >= 240.0:
        raw_cs = (med_best[1] - short_best[1]) / (med_best[0] - short_best[0])
        raw_dp = short_best[1] - raw_cs * short_best[0]
        if (0.85 * vdot_cs_mps) <= raw_cs <= (1.15 * vdot_cs_mps) and 60.0 <= raw_dp <= 340.0:
            cs_mps = 0.55 * raw_cs + 0.45 * vdot_cs_mps
            d_prime = 0.55 * raw_dp + 0.45 * 165.0
    elif med_best is not None:
        imp_cs = (med_best[1] - 165.0) / med_best[0]
        if (0.88 * vdot_cs_mps) <= imp_cs <= (1.12 * vdot_cs_mps):
            cs_mps = 0.35 * imp_cs + 0.65 * vdot_cs_mps

    # Classify runner archetype from D' relative to CS
    if d_prime >= 210.0:
        archetype = "speedster"
        label = "Snelheidstype (hoge D' — extra winst met Sub-Threshold)"
    elif d_prime <= 125.0:
        archetype = "aerobic_diesel"
        label = "Aerobe Diesel (sterke duur — extra winst met strides & tempo)"
    else:
        archetype = "balanced"
        label = "Gebalanceerde Duurloper"

    return (cs_mps, d_prime, archetype, label)


def _fit_personal_recovery_tau(
    athlete: Athlete, runs: list[Activity], as_of: date
) -> tuple[float, int]:
    """Estimate individual fatigue decay constant (tau_atl) from efficiency recovery lag.

    Measures how quickly Aerobic Efficiency (speed / HR) returns to baseline 1, 2, or 3+
    days after a substantial run (>= 35 min or load >= 40).
    """
    cutoff = as_of - timedelta(days=365)
    eff_runs = sorted(
        [
            a
            for a in runs
            if a.run_date >= cutoff
            and a.run_date <= as_of
            and a.efficiency_factor is not None
            and a.moving_time_sec >= 1200
        ],
        key=lambda a: a.run_date,
    )
    if len(eff_runs) < 10:
        return (7.0, 2)

    base_eff = median(a.efficiency_factor for a in eff_runs if a.efficiency_factor)
    lag_deltas: dict[int, list[float]] = {1: [], 2: [], 3: []}

    for i in range(len(eff_runs) - 1):
        prev = eff_runs[i]
        if prev.moving_time_sec < 2100 and prev.training_load < 40:
            continue
        nxt = eff_runs[i + 1]
        gap = (nxt.run_date - prev.run_date).days
        if gap in lag_deltas and nxt.efficiency_factor and base_eff > 0:
            pct_diff = ((nxt.efficiency_factor - base_eff) / base_eff) * 100.0
            lag_deltas[gap].append(pct_diff)

    # If efficiency is still depressed (> 2.5% below baseline) 2 days after a big run -> slower recovery
    tau = 7.0
    hard_gap = 2
    if lag_deltas[2] and mean(lag_deltas[2]) < -2.5:
        tau = 8.5
        hard_gap = 3
    elif lag_deltas[1] and len(lag_deltas[1]) >= 3 and mean(lag_deltas[1]) > -1.0:
        tau = 6.0
        hard_gap = 2
    elif lag_deltas[1] and mean(lag_deltas[1]) < -3.5:
        tau = 8.0
        hard_gap = 2

    return (tau, hard_gap)


def _fit_durability_and_efficiency_trend(
    runs: list[Activity], as_of: date
) -> tuple[float, float, float | None]:
    """Estimate Aerobic Durability (long vs short steady-state EF) & clean 90d efficiency slope.

    Strictly filters to steady-state runs >= 20 min (1200s) so legacy <20m runs with HR warm-up lag
    cannot create spurious negative EF trends, and excludes non-steady workouts from decoupling.
    """
    cutoff_365 = as_of - timedelta(days=365)
    valid = [
        a
        for a in runs
        if a.run_date >= cutoff_365
        and a.run_date <= as_of
        and a.efficiency_factor is not None
        and a.moving_time_sec >= 1200
    ]

    # 1. Durability: ratio of long-run EF (>= 45 min) to medium steady-state EF (20-35 min)
    short_efs = [a.efficiency_factor for a in valid if 1200 <= a.moving_time_sec <= 2100 and a.efficiency_factor]
    long_efs = [a.efficiency_factor for a in valid if a.moving_time_sec >= 2700 and a.efficiency_factor]
    durability = 0.80
    if len(short_efs) >= 3 and len(long_efs) >= 2:
        ratio = mean(long_efs) / max(0.01, mean(short_efs))
        # ratio ~1.00 => excellent durability (~0.90); ratio ~0.88 => moderate (~0.64)
        durability = max(0.45, min(0.98, 0.90 - max(0.0, 1.0 - ratio) * 2.2))

    # Incorporate actual intra-run Pa:Hr decoupling from steady-state >=35m Intervals.icu streams
    _non_steady_dec_kw = ("progress", "interval", "threshold", "drempel", "vo2", "strides", "assess")
    decouplings = [
        float(a.raw_json["decoupling_pct"])
        for a in valid
        if isinstance(a.raw_json, dict)
        and a.raw_json.get("decoupling_pct") is not None
        and a.moving_time_sec >= 2100
        and not any(k in (a.name or "").lower() for k in _non_steady_dec_kw)
    ]
    avg_decoupling = round(mean(decouplings), 2) if decouplings else None
    if avg_decoupling is not None:
        # <3% decoupling = strong durability; >7% = needs aerobic base
        stream_dur = max(0.45, min(0.98, 1.0 - max(0.0, avg_decoupling - 2.0) * 0.055))
        durability = 0.55 * stream_dur + 0.45 * durability

    # Blend speed-controlled intra-run GCT fatigue drift (neuromuscular durability, Maunder & Jones 2021-2023)
    gct_drifts = [
        float(a.raw_json["gct_drift_pct"])
        for a in valid
        if isinstance(a.raw_json, dict) and a.raw_json.get("gct_drift_pct") is not None
    ]
    if gct_drifts:
        avg_gct_drift = mean(gct_drifts)
        bio_dur = max(0.50, min(0.98, 1.0 - max(0.0, avg_gct_drift - 2.0) * 0.045))
        durability = 0.80 * durability + 0.20 * bio_dur

    # 2. 90-day efficiency slope (% change per month)
    cutoff_90 = as_of - timedelta(days=90)
    r90 = [a for a in valid if a.run_date >= cutoff_90 and a.efficiency_factor]
    slope_pct_month = 0.0
    if len(r90) >= 6:
        xs = [(a.run_date - cutoff_90).days for a in r90]
        ys = [a.efficiency_factor for a in r90 if a.efficiency_factor]
        mx = mean(xs)
        my = mean(ys)
        sxx = sum((x - mx) ** 2 for x in xs)
        if sxx > 50 and my > 0:
            slope_per_day = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
            slope_pct_month = max(-8.0, min(8.0, (slope_per_day * 30.0 / my) * 100.0))

    return (round(durability, 2), round(slope_pct_month, 2), avg_decoupling)


def fit_digital_twin(
    athlete: Athlete,
    activities: list[Activity],
    as_of: date,
    prior_tolerance: float = 1.0,
) -> DigitalTwinProfile:
    """Build a complete personalized Physiological Digital Twin from an athlete's runs."""
    runs = [
        a for a in activities
        if a.run_date <= as_of and a.sport_type.lower() in RUN_SPORTS and a.moving_time_sec >= 300
    ]

    cs_mps, d_prime, archetype, arch_label = _fit_critical_speed_and_d_prime(athlete, runs, as_of)
    tau_atl, hard_gap = _fit_personal_recovery_tau(athlete, runs, as_of)
    durability, eff_slope, avg_dec = _fit_durability_and_efficiency_trend(runs, as_of)
    slope, intercept, r2, n_hr = fit_hr_pace_profile(athlete, runs, as_of)

    # Stateless EWMA RPE tolerance calibration anchored to neutral prior 1.0
    # Uses Foster (2001) external-intensity + duration RPE expectation (immune to HR inflation!)
    tol = 1.0
    rpe_runs = [
        a for a in runs
        if (as_of - a.run_date).days <= 28 and a.perceived_effort is not None
    ]
    if rpe_runs:
        w_sum = 0.0
        diff_w_sum = 0.0
        for a in rpe_runs:
            dur_m = max(5.0, a.moving_time_sec / 60.0)
            # Derive metabolic intensity factor from external pace rTSS (immune to high HR/cadence lock)
            if a.rtss and a.rtss > 0:
                if_met = math.sqrt(max(0.20, (a.rtss / max(0.1, dur_m / 60.0)) / 100.0))
            else:
                if_met = math.sqrt(max(0.20, (a.training_load / max(0.1, dur_m / 60.0)) / 100.0))
            exp_rpe = max(
                1.5,
                min(9.5, 1.8 + 4.8 * max(0.0, if_met - 0.55) + 0.028 * max(0.0, dur_m - 20.0)),
            )
            age_d = max(0, (as_of - a.run_date).days)
            w_rpe = math.exp(-age_d / 14.0)
            w_sum += w_rpe
            diff_w_sum += (float(a.perceived_effort) - exp_rpe) * w_rpe
        mean_diff = diff_w_sum / max(1e-6, w_sum)
        # Shrinkage toward 1.0 when few RPE samples exist (full confidence at >=5 runs)
        conf = min(1.0, len(rpe_runs) / 5.0)
        # Tighter safe tolerance range [0.88, 1.08] prevents runaway volume inflation
        tol = max(0.88, min(1.08, 1.0 - mean_diff * 0.025 * conf))

    notes: list[str] = [
        f"Critical Speed gefit op {format_pace(1000.0 / cs_mps)} (D'={d_prime:.0f}m) → {arch_label}.",
        f"Persoonlijke hersteltijd τ₂={tau_atl:.1f} dagen (min. {hard_gap} dagen tussen zware prikkels).",
        f"Aerobe duurzaamheid: {int(durability * 100)}% (90d trend {eff_slope:+.1f}%/mnd).",
    ]
    if avg_dec is not None:
        notes.append(f"Gemiddelde intra-run Pa:Hr cardiac drift uit streams: {avg_dec:.1f}%.")

    return DigitalTwinProfile(
        critical_speed_mps=round(cs_mps, 3),
        d_prime_m=round(d_prime, 1),
        archetype=archetype,
        archetype_label_nl=arch_label,
        personal_atl_tau=round(tau_atl, 2),
        personal_hard_gap_days=hard_gap,
        durability_index=durability,
        efficiency_trend_per_month_pct=eff_slope,
        hr_pace_slope=slope,
        hr_pace_intercept=intercept,
        hr_pace_r2=r2,
        hr_pace_samples=n_hr,
        tolerance_factor=round(tol, 3),
        avg_decoupling_pct=avg_dec,
        fitted_from_runs=len(runs),
        summary_notes=notes,
    )
