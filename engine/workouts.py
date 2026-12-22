"""Structured workout builders with HR/pace zones, weather adjustment & step details."""

from __future__ import annotations

import math
import uuid
from datetime import date

from engine.calibration import compute_hr_zones, pace_zones_from_vdot
from models import (
    Athlete,
    PlannedWorkout,
    WeatherDay,
    WorkoutStep,
    format_duration,
    format_pace,
)


def _estimate_distance_m(steps: list[WorkoutStep], default_pace_sec: int) -> int:
    total_m = 0.0
    for s in steps:
        if s.substeps:
            total_m += s.repeat * _estimate_distance_m(s.substeps, default_pace_sec)
        else:
            if s.pace_fast_sec and s.pace_slow_sec:
                pace = (s.pace_fast_sec + s.pace_slow_sec) / 2.0
            elif s.pace_fast_sec:
                pace = float(s.pace_fast_sec)
            else:
                pace = float(default_pace_sec)
            total_m += (s.repeat * s.duration_sec / max(180.0, pace)) * 1000.0
    return int(round(total_m))


def estimate_planned_cv_load(
    duration_sec: int, intensity_factor: float, athlete: Athlete | None = None
) -> float:
    """Harmonized planned CV load matching metrics.py v7.0 (55% LTHR-anchored iTRIMP + 45% rTSS)."""
    if duration_sec <= 0:
        return 0.0
    hrs = duration_sec / 3600.0
    if athlete is None:
        return round(hrs * (intensity_factor ** 2) * 100.0, 1)
    dur_min = duration_sec / 60.0
    hrr = max(50.0, float(athlete.hr_max - athlete.hr_rest))
    is_f = athlete.sex.lower() == "female"
    trimp_a = 0.86 if is_f else 0.64
    trimp_b = 1.67 if is_f else 1.92
    lthr_v = (
        float(athlete.lthr)
        if (athlete.lthr and 115 <= athlete.lthr < athlete.hr_max)
        else float(round(athlete.hr_rest + 0.85 * hrr))
    )
    d_lthr = max(0.70, min(0.95, (lthr_v - athlete.hr_rest) / hrr))
    ref = 60.0 * d_lthr * trimp_a * math.exp(trimp_b * d_lthr)
    d_hr = max(0.50, min(0.95, intensity_factor * 0.96))
    trimp_sc = (dur_min * d_hr * trimp_a * math.exp(trimp_b * d_hr)) * (100.0 / max(100.0, ref))
    pz = pace_zones_from_vdot(athlete.vdot)
    easy_pace_if = pz.threshold_fast_sec / ((pz.easy_fast_sec + pz.easy_slow_sec) / 2.0)
    pace_if = max(0.65, min(1.08, easy_pace_if + (intensity_factor - 0.72) * 0.90))
    rtss = hrs * (pace_if ** 3.2) * 100.0
    return round(0.55 * trimp_sc + 0.45 * rtss, 1)


def _estimate_load(duration_sec: int, intensity_factor: float, athlete: Athlete | None = None) -> float:
    return estimate_planned_cv_load(duration_sec, intensity_factor, athlete)


def _estimate_mech_load(distance_m: int, duration_sec: int, easy_mid_sec: int) -> float:
    """Cumulative tissue-damage mechanical load aligned 1-to-1 with engine/metrics.py v7.0."""
    if distance_m <= 100 or duration_sec <= 60:
        return 0.0
    dist_km = distance_m / 1000.0
    easy_mid_speed = 1000.0 / max(220, easy_mid_sec)
    raw_speed = distance_m / duration_sec
    speed_ratio = max(0.70, min(1.55, raw_speed / max(1.5, easy_mid_speed)))
    return round(dist_km * (speed_ratio ** 1.65) * 5.65, 1)


WORKOUT_META: dict[str, tuple[str, str]] = {
    "RECOVERY_RUN": (
        "Actief herstel, doorbloeding & verlagen van spierspanning",
        "RPE 2–3/10 • Zeer licht, ontspannen",
    ),
    "ECONOMY_RUN": (
        "Aerobe loopeconomie & loopfrequentie met minimale peesbelasting",
        "RPE 3/10 • Ontspannen praattempo",
    ),
    "EASY_RUN": (
        "Mitochondriële dichtheid, capillariteit & vetverbranding",
        "RPE 3–4/10 • Volledig praattempo",
    ),
    "STRIDES_EASY": (
        "Aerobe basis + neuromusculaire souplesse & loopeconomie (strides)",
        "RPE 3–4/10 (strides: soepel snel, RPE 7/10)",
    ),
    "LONG_RUN": (
        "Uithoudingsvermogen, glycogeen-efficiëntie & peesadaptatie (100% aeroob Z2)",
        "RPE 3–4/10 • Gelijkmatig en ontspannen",
    ),
    "LONG_RUN_STEADY": (
        "Duurbasis + vermoeidheidsresistentie met gecontroleerde Z3 Steady Finish",
        "RPE 4 → 6/10 • Ontspannen starten, laatste 20% stevig",
    ),
    "PROGRESSION_RUN": (
        "Aerobe duurzaamheid & vermoeidheidsresistentie (negatieve split)",
        "RPE 4 → 6/10 • Gecontroleerd versnellen",
    ),
    "SUB_THRESHOLD_CRUISE": (
        "Lactaatklaring & drempelverschuiving (Norwegian Sub-Threshold)",
        "RPE 6–7/10 • Stevig maar beheerst (net onder drempel)",
    ),
    "THRESHOLD_INTERVALS": (
        "Verhogen lactaatdrempel (LT2) & duursnelheid",
        "RPE 7–8/10 • Comfortably hard, constant tempo",
    ),
    "VO2MAX_INTERVALS": (
        "Maximale zuurstofopname (VO2max) & slagvolume",
        "RPE 8–9/10 • Snel maar technisch gecontroleerd",
    ),
    "ASSESSMENT_6MIN": (
        "Fysiologische snelheids- en VDOT-kalibratie",
        "RPE 9/10 tijdens 6-min blok • Gelijkmatig maximaal",
    ),
    "ASSESSMENT_ECONOMY": (
        "Kalibratie loopeconomie (hartslag vs. constant tempo)",
        "RPE 5–6/10 • Strak constant tempo",
    ),
    "RACE": (
        "Piekprestatie op wedstrijddag",
        "RPE 8–10/10 • Beheerst starten, sterk finishen",
    ),
}


def build_workout(
    athlete: Athlete,
    scheduled_date: date,
    workout_type: str,
    target_minutes: int,
    phase: str,
    reasoning: str,
    weather: WeatherDay | None = None,
    max_minutes: int | None = None,
) -> PlannedWorkout:
    """Construct a fully structured workout ready for Garmin, Apple Watch & Calendar.

    If `max_minutes` is provided, guarantees `total_duration_sec <= max_minutes * 60`.
    """
    hr = compute_hr_zones(athlete)
    heat_factor = weather.heat_pace_factor if weather else 1.0
    paces = pace_zones_from_vdot(athlete.vdot, heat_factor=heat_factor)
    mode = athlete.preferences.intensity_mode  # heart_rate, pace, hybrid

    z1_lo, z1_hi = hr.bounds(1)
    z2_lo, z2_hi = hr.bounds(2)
    z3_lo, z3_hi = hr.bounds(3)
    z4_lo, z4_hi = hr.bounds(4)
    z5_lo, z5_hi = hr.bounds(5)

    easy_target_type = "pace" if mode == "pace" else "hr_zone"
    quality_target_type = "hr_zone" if mode == "heart_rate" else "pace"
    recovery_target_type = "pace" if mode == "pace" else "hr_zone"

    # Ergonomic watch pace bands (v7.0): generous WU (~32-37s/km), CD (~35-40s/km) & 20s Strides
    # while preserving the broad Easy Z2 band [easy_fast_sec .. easy_slow_sec] (0.66-0.72 VDOT).
    wu_fast = paces.easy_fast_sec + 8
    wu_slow = paces.easy_slow_sec + 15
    cd_fast = paces.easy_fast_sec + 10
    cd_slow = paces.easy_slow_sec + 20
    stride_fast = max(180, paces.repetition_sec - 10)
    stride_slow = paces.threshold_fast_sec

    mins = max(15, int(round(target_minutes)))
    if max_minutes is not None:
        mins = max(10, min(mins, int(max_minutes)))
    steps: list[WorkoutStep] = []
    title = ""
    intensity_bucket = "easy"
    est_if = 0.72

    if workout_type == "RECOVERY_RUN":
        mins = max(10, min(35, mins))
        title = f"Herstelloop ({mins} min)"
        intensity_bucket = "easy"
        est_if = 0.64
        steps = [
            WorkoutStep(
                label="Rustige herstelloop",
                step_type="active",
                duration_sec=mins * 60,
                target_type=easy_target_type,
                hr_low=z1_lo,
                hr_high=z1_hi + 4,
                pace_fast_sec=paces.easy_slow_sec - 10,
                pace_slow_sec=paces.easy_slow_sec + 10,
                notes="Heel ontspannen, praattempo. Liever te langzaam dan te hard.",
            )
        ]

    elif workout_type == "ECONOMY_RUN":
        # TrainAsOne signature short, relaxed economy run — scales cleanly down to 15 min
        mins = max(10, min(32, mins))
        title = f"Economy Run ({mins} min)"
        intensity_bucket = "easy"
        est_if = 0.69
        wu = (3 if mins <= 18 else 5) * 60
        cd = (2 if mins <= 18 else 4) * 60
        main = max(5 * 60, mins * 60 - wu - cd)
        steps = [
            WorkoutStep(
                label="Rustige start",
                step_type="warmup",
                duration_sec=wu,
                target_type=easy_target_type,
                hr_low=z1_lo,
                hr_high=z2_lo + 4,
                pace_fast_sec=wu_fast,
                pace_slow_sec=wu_slow,
            ),
            WorkoutStep(
                label="Ontspannen aerobe economy",
                step_type="active",
                duration_sec=main,
                target_type=easy_target_type,
                hr_low=z2_lo,
                hr_high=z2_hi - 2,
                pace_fast_sec=paces.easy_fast_sec + 5,
                pace_slow_sec=paces.easy_slow_sec,
                notes="Focus op een lichte, ontspannen pas binnen het rustige streeftempo.",
            ),
            WorkoutStep(
                label="Uitlopen",
                step_type="cooldown",
                duration_sec=cd,
                target_type=easy_target_type,
                hr_low=z1_lo,
                hr_high=z1_hi + 3,
                pace_fast_sec=cd_fast,
                pace_slow_sec=cd_slow,
            ),
        ]

    elif workout_type == "EASY_RUN":
        title = f"Easy Duurloop ({mins} min)"
        intensity_bucket = "easy"
        est_if = 0.72
        wu = (3 if mins <= 18 else 5) * 60
        cd = (2 if mins <= 18 else 5) * 60
        main = max(5 * 60, mins * 60 - wu - cd)
        steps = [
            WorkoutStep(
                label="Warming-up",
                step_type="warmup",
                duration_sec=wu,
                target_type=easy_target_type,
                hr_low=z1_lo,
                hr_high=z2_lo + 3,
                pace_fast_sec=wu_fast,
                pace_slow_sec=wu_slow,
            ),
            WorkoutStep(
                label="Aerobe duurloop (Z2)",
                step_type="active",
                duration_sec=main,
                target_type=easy_target_type,
                hr_low=z2_lo,
                hr_high=z2_hi,
                pace_fast_sec=paces.easy_fast_sec,
                pace_slow_sec=paces.easy_slow_sec,
                notes="Comfortabel praattempo — niet te snel starten.",
            ),
            WorkoutStep(
                label="Cooling-down",
                step_type="cooldown",
                duration_sec=cd,
                target_type=easy_target_type,
                hr_low=z1_lo,
                hr_high=z1_hi + 4,
                pace_fast_sec=cd_fast,
                pace_slow_sec=cd_slow,
            ),
        ]

    elif workout_type == "STRIDES_EASY":
        n_strides = 3 if mins < 24 else (4 if mins < 40 else 6)
        stride_block_sec = n_strides * (20 + 60)
        wu = (3 if mins < 24 else 5) * 60
        cd = (3 if mins < 24 else (4 if mins < 32 else 5)) * 60
        easy_main = max(4 * 60, mins * 60 - wu - cd - stride_block_sec)
        intensity_bucket = "easy"
        est_if = 0.74
        steps = [
            WorkoutStep(
                label="Warming-up",
                step_type="warmup",
                duration_sec=wu,
                target_type=easy_target_type,
                hr_low=z1_lo,
                hr_high=z2_lo + 3,
                pace_fast_sec=wu_fast,
                pace_slow_sec=wu_slow,
            ),
            WorkoutStep(
                label="Easy aerobe basis (Z2)",
                step_type="active",
                duration_sec=easy_main,
                target_type=easy_target_type,
                hr_low=z2_lo,
                hr_high=z2_hi,
                pace_fast_sec=paces.easy_fast_sec,
                pace_slow_sec=paces.easy_slow_sec,
            ),
            WorkoutStep(
                label=f"{n_strides}× Strides",
                step_type="stride",
                duration_sec=0,
                target_type="pace",
                repeat=n_strides,
                substeps=[
                    WorkoutStep(
                        label="Vlotte stride (soepel, niet sprinten)",
                        step_type="active",
                        duration_sec=20,
                        target_type="pace",
                        pace_fast_sec=stride_fast,
                        pace_slow_sec=stride_slow,
                    ),
                    WorkoutStep(
                        label="Rustig dribbelen/wandelen",
                        step_type="recovery",
                        duration_sec=60,
                        target_type=recovery_target_type,
                        hr_low=z1_lo,
                        hr_high=z2_lo,
                        pace_fast_sec=paces.easy_slow_sec + 10,
                        pace_slow_sec=paces.easy_slow_sec + 45,
                    ),
                ],
            ),
            WorkoutStep(
                label="Cooling-down",
                step_type="cooldown",
                duration_sec=cd,
                target_type=easy_target_type,
                hr_low=z1_lo,
                hr_high=z1_hi + 4,
                pace_fast_sec=cd_fast,
                pace_slow_sec=cd_slow,
            ),
        ]
        actual_m = int(round(sum(s.total_duration_sec() for s in steps) / 60.0))
        title = f"Easy + {n_strides}×20s Strides ({actual_m} min)"

    elif workout_type == "LONG_RUN":
        # Pure 100% Easy Z1-Z2 Long Run (no silent Steady Finish injection — preserves honest 80/20!)
        intensity_bucket = "easy"
        est_if = 0.72
        wu = 5 * 60 if mins < 45 else 8 * 60
        cd = 5 * 60
        main = max(18 * 60, mins * 60 - wu - cd)
        steps = [
            WorkoutStep(
                label="Rustige start",
                step_type="warmup",
                duration_sec=wu,
                target_type=easy_target_type,
                hr_low=z1_lo,
                hr_high=z2_lo + 4,
                pace_fast_sec=wu_fast,
                pace_slow_sec=wu_slow,
            ),
            WorkoutStep(
                label="Lange aerobe duurloop (Z2)",
                step_type="active",
                duration_sec=main,
                target_type=easy_target_type,
                hr_low=z2_lo,
                hr_high=z2_hi,
                pace_fast_sec=paces.easy_fast_sec,
                pace_slow_sec=paces.easy_slow_sec,
                notes="Blijf ontspannen op rustig easy-tempo; neem water mee bij >60 min.",
            ),
            WorkoutStep(
                label="Cooling-down",
                step_type="cooldown",
                duration_sec=cd,
                target_type=easy_target_type,
                hr_low=z1_lo,
                hr_high=z1_hi + 5,
                pace_fast_sec=cd_fast,
                pace_slow_sec=cd_slow,
            ),
        ]
        actual_m = int(round(sum(s.total_duration_sec() for s in steps) / 60.0))
        title = f"Lange Duurloop ({actual_m} min)"

    elif workout_type == "LONG_RUN_STEADY":
        # Explicit Moderate/Quality Long Run with 20% Z3 Steady Finish (only when explicitly chosen by optimizer!)
        intensity_bucket = "moderate"
        est_if = 0.77
        wu = 5 * 60 if mins < 45 else 8 * 60
        cd = 5 * 60
        steady_sec = int(round(mins * 60 * 0.20))
        easy_sec = max(18 * 60, mins * 60 - wu - cd - steady_sec)
        steps = [
            WorkoutStep(
                label="Rustige start",
                step_type="warmup",
                duration_sec=wu,
                target_type=easy_target_type,
                hr_low=z1_lo,
                hr_high=z2_lo + 4,
                pace_fast_sec=wu_fast,
                pace_slow_sec=wu_slow,
            ),
            WorkoutStep(
                label="Lange aerobe duurloop (Z2)",
                step_type="active",
                duration_sec=easy_sec,
                target_type=easy_target_type,
                hr_low=z2_lo,
                hr_high=z2_hi,
                pace_fast_sec=paces.easy_fast_sec,
                pace_slow_sec=paces.easy_slow_sec,
            ),
            WorkoutStep(
                label="Steady finish (Z3)",
                step_type="active",
                duration_sec=steady_sec,
                target_type=quality_target_type,
                hr_low=z3_lo,
                hr_high=z3_hi,
                pace_fast_sec=paces.steady_fast_sec,
                pace_slow_sec=paces.steady_slow_sec,
                notes="Gecontroleerd versnellen naar steady-tempo, niet forceren.",
            ),
            WorkoutStep(
                label="Cooling-down",
                step_type="cooldown",
                duration_sec=cd,
                target_type=easy_target_type,
                hr_low=z1_lo,
                hr_high=z1_hi + 5,
                pace_fast_sec=cd_fast,
                pace_slow_sec=cd_slow,
            ),
        ]
        actual_m = int(round(sum(s.total_duration_sec() for s in steps) / 60.0))
        title = f"Lange Duurloop met Steady Finish ({actual_m} min)"

    elif workout_type == "PROGRESSION_RUN":
        intensity_bucket = "moderate"
        est_if = 0.76
        wu = (5 if mins < 28 else 8) * 60
        cd = (3 if mins <= 22 else (4 if mins < 28 else 5)) * 60
        work = max(8 * 60, mins * 60 - wu - cd)
        easy_part = int(round(work * 0.55))
        steady_part = work - easy_part
        title = f"Progressieloop ({int(round((wu + work + cd) / 60.0))} min)"
        steps = [
            WorkoutStep(
                label="Warming-up",
                step_type="warmup",
                duration_sec=wu,
                target_type=easy_target_type,
                hr_low=z1_lo,
                hr_high=z2_lo + 4,
                pace_fast_sec=wu_fast,
                pace_slow_sec=wu_slow,
            ),
            WorkoutStep(
                label="Rustige opbouw (Z2)",
                step_type="active",
                duration_sec=easy_part,
                target_type=easy_target_type,
                hr_low=z2_lo,
                hr_high=z2_hi,
                pace_fast_sec=paces.easy_fast_sec,
                pace_slow_sec=paces.easy_slow_sec,
            ),
            WorkoutStep(
                label="Steady versnelling (Z3)",
                step_type="active",
                duration_sec=steady_part,
                target_type=quality_target_type,
                hr_low=z3_lo,
                hr_high=z3_hi,
                pace_fast_sec=paces.steady_fast_sec,
                pace_slow_sec=paces.steady_slow_sec,
                notes="Vlot maar beheerst — je kunt nog korte zinnen spreken.",
            ),
            WorkoutStep(
                label="Cooling-down",
                step_type="cooldown",
                duration_sec=cd,
                target_type=easy_target_type,
                hr_low=z1_lo,
                hr_high=z1_hi + 5,
                pace_fast_sec=cd_fast,
                pace_slow_sec=cd_slow,
            ),
        ]

    elif workout_type == "SUB_THRESHOLD_CRUISE":
        # Norwegian Sub-Threshold / Cruise Intervals (82-86% VDOT: high lactate clearance, low breakdown)
        wu = (6 if mins <= 32 else 8) * 60
        cd = (5 if mins <= 32 else 6) * 60
        avail_work = max(12 * 60, mins * 60 - wu - cd)
        if avail_work >= 28 * 60:
            reps, rep_min, rec_sec = 4, 6, 90
        elif avail_work >= 22 * 60:
            reps, rep_min, rec_sec = 3, 6, 90
        elif avail_work >= 19 * 60:
            reps, rep_min, rec_sec = 3, 5, 90
        else:
            reps, rep_min, rec_sec = 3, 4, 60
        sub_t_fast = int(round((paces.steady_fast_sec + paces.threshold_slow_sec) / 2.0))
        sub_t_slow = paces.steady_fast_sec + 8
        # Digital Twin Critical Speed anchoring (94-97% CS) when reliably fitted (>=10 runs)
        tp = athlete.twin_profile if isinstance(athlete.twin_profile, dict) else {}
        cs_mps = float(tp.get("critical_speed_mps") or 0.0)
        if cs_mps >= 2.0 and int(tp.get("fitted_from_runs") or 0) >= 10:
            hf = weather.heat_pace_factor if weather else 1.0
            cs_sub_fast = int(round((1000.0 / (cs_mps * 0.97)) * hf))
            cs_sub_slow = int(round((1000.0 / (cs_mps * 0.94)) * hf))
            # Guard within ±6% of Daniels VDOT band for safety
            if 0.94 * sub_t_fast <= cs_sub_fast <= 1.06 * sub_t_fast:
                sub_t_fast = cs_sub_fast
                sub_t_slow = max(sub_t_fast + 8, min(int(round(sub_t_slow * 1.06)), cs_sub_slow))
        title = f"Sub-Threshold Cruise {reps}×{rep_min} min"
        intensity_bucket = "moderate"
        est_if = 0.77
        steps = [
            WorkoutStep(
                label="Warming-up",
                step_type="warmup",
                duration_sec=wu,
                target_type=easy_target_type,
                hr_low=z1_lo,
                hr_high=z2_hi - 3,
                pace_fast_sec=wu_fast,
                pace_slow_sec=wu_slow,
            ),
            WorkoutStep(
                label=f"{reps}× Sub-Threshold Cruise",
                step_type="active",
                duration_sec=0,
                target_type=quality_target_type,
                repeat=reps,
                substeps=[
                    WorkoutStep(
                        label="Sub-Threshold tempo",
                        step_type="active",
                        duration_sec=rep_min * 60,
                        target_type=quality_target_type,
                        hr_low=z3_hi - 4,
                        hr_high=z4_lo + 4,
                        pace_fast_sec=sub_t_fast,
                        pace_slow_sec=sub_t_slow,
                        notes="Net onder drempel: stevig ritme maar je zou na afloop nog 1 extra blok aankunnen.",
                    ),
                    WorkoutStep(
                        label="Rustig dribbelherstel",
                        step_type="recovery",
                        duration_sec=rec_sec,
                        target_type=recovery_target_type,
                        hr_low=z1_lo,
                        hr_high=z2_lo + 2,
                        pace_fast_sec=paces.easy_slow_sec + 10,
                        pace_slow_sec=paces.easy_slow_sec + 40,
                    ),
                ],
            ),
            WorkoutStep(
                label="Cooling-down",
                step_type="cooldown",
                duration_sec=cd,
                target_type=easy_target_type,
                hr_low=z1_lo,
                hr_high=z1_hi + 5,
                pace_fast_sec=cd_fast,
                pace_slow_sec=cd_slow,
            ),
        ]

    elif workout_type == "THRESHOLD_INTERVALS":
        wu = (7 if mins <= 36 else 10) * 60
        cd = (6 if mins <= 36 else 8) * 60
        avail_work = max(12 * 60, mins * 60 - wu - cd)
        if avail_work >= 28 * 60:
            reps, rep_min, rec_min = 3, 8, 2
        elif avail_work >= 22 * 60:
            reps, rep_min, rec_min = 3, 6, 2
        elif avail_work >= 19 * 60:
            reps, rep_min, rec_min = 3, 5, 2
        else:
            reps, rep_min, rec_min = 3, 4, 2
        title = f"Drempelintervallen {reps}×{rep_min} min"
        intensity_bucket = "hard"
        est_if = 0.79
        thr_fast = paces.threshold_fast_sec
        thr_slow = paces.threshold_slow_sec
        tp = athlete.twin_profile if isinstance(athlete.twin_profile, dict) else {}
        cs_mps = float(tp.get("critical_speed_mps") or 0.0)
        if cs_mps >= 2.0 and int(tp.get("fitted_from_runs") or 0) >= 10:
            hf = weather.heat_pace_factor if weather else 1.0
            cs_thr_fast = int(round((1000.0 / (cs_mps * 1.01)) * hf))
            cs_thr_slow = int(round((1000.0 / (cs_mps * 0.98)) * hf))
            if 0.94 * thr_fast <= cs_thr_fast <= 1.06 * thr_fast:
                thr_fast = cs_thr_fast
                thr_slow = max(thr_fast + 6, min(int(round(thr_slow * 1.06)), cs_thr_slow))
        steps = [
            WorkoutStep(
                label="Warming-up (Z1-Z2)",
                step_type="warmup",
                duration_sec=wu,
                target_type=easy_target_type,
                hr_low=z1_lo,
                hr_high=z2_hi - 3,
                pace_fast_sec=wu_fast,
                pace_slow_sec=wu_slow,
            ),
            WorkoutStep(
                label=f"{reps}× Drempelblok",
                step_type="active",
                duration_sec=0,
                target_type=quality_target_type,
                repeat=reps,
                substeps=[
                    WorkoutStep(
                        label="Drempeltempo (Z4)",
                        step_type="active",
                        duration_sec=rep_min * 60,
                        target_type=quality_target_type,
                        hr_low=z4_lo,
                        hr_high=z4_hi,
                        pace_fast_sec=thr_fast,
                        pace_slow_sec=thr_slow,
                        notes="Stevig maar constant (comfortably hard, niet sprinten).",
                    ),
                    WorkoutStep(
                        label="Dribbelherstel",
                        step_type="recovery",
                        duration_sec=rec_min * 60,
                        target_type=recovery_target_type,
                        hr_low=z1_lo,
                        hr_high=z2_lo + 2,
                        pace_fast_sec=paces.easy_slow_sec + 10,
                        pace_slow_sec=paces.easy_slow_sec + 40,
                    ),
                ],
            ),
            WorkoutStep(
                label="Cooling-down",
                step_type="cooldown",
                duration_sec=cd,
                target_type=easy_target_type,
                hr_low=z1_lo,
                hr_high=z1_hi + 5,
                pace_fast_sec=cd_fast,
                pace_slow_sec=cd_slow,
            ),
        ]

    elif workout_type == "VO2MAX_INTERVALS":
        wu = (7 if mins <= 36 else 10) * 60
        cd = (6 if mins <= 36 else 8) * 60
        avail_work = max(12 * 60, mins * 60 - wu - cd)
        if avail_work >= 25 * 60:
            reps, rep_sec, rec_sec = 5, 180, 120
        elif avail_work >= 19 * 60:
            reps, rep_sec, rec_sec = 4, 180, 120
        elif avail_work >= 16 * 60:
            reps, rep_sec, rec_sec = 5, 120, 90
        else:
            reps, rep_sec, rec_sec = 4, 120, 90
        title = f"VO2max Intervallen {reps}×{rep_sec // 60} min"
        intensity_bucket = "hard"
        est_if = 0.81
        steps = [
            WorkoutStep(
                label="Warming-up (Z1-Z2)",
                step_type="warmup",
                duration_sec=wu,
                target_type=easy_target_type,
                hr_low=z1_lo,
                hr_high=z2_hi - 3,
                pace_fast_sec=wu_fast,
                pace_slow_sec=wu_slow,
            ),
            WorkoutStep(
                label=f"{reps}× VO2max Interval",
                step_type="active",
                duration_sec=0,
                target_type=quality_target_type,
                repeat=reps,
                substeps=[
                    WorkoutStep(
                        label="Snel interval (Z4-Z5)",
                        step_type="active",
                        duration_sec=rep_sec,
                        target_type=quality_target_type,
                        hr_low=z4_hi - 3,
                        hr_high=z5_hi - 3,
                        pace_fast_sec=paces.interval_fast_sec,
                        pace_slow_sec=paces.interval_slow_sec,
                        notes="Gelijkmatig snel tempo over alle herhalingen.",
                    ),
                    WorkoutStep(
                        label="Rustig herstel",
                        step_type="recovery",
                        duration_sec=rec_sec,
                        target_type=recovery_target_type,
                        hr_low=z1_lo,
                        hr_high=z2_lo,
                        pace_fast_sec=paces.easy_slow_sec + 10,
                        pace_slow_sec=paces.easy_slow_sec + 50,
                    ),
                ],
            ),
            WorkoutStep(
                label="Cooling-down",
                step_type="cooldown",
                duration_sec=cd,
                target_type=easy_target_type,
                hr_low=z1_lo,
                hr_high=z1_hi + 5,
                pace_fast_sec=cd_fast,
                pace_slow_sec=cd_slow,
            ),
        ]

    elif workout_type == "ASSESSMENT_6MIN":
        # TrainAsOne signature 6-Minute Perceived Effort Assessment
        title = "6-Minuten Assessment (Kalibratie)"
        intensity_bucket = "assessment"
        est_if = 0.79
        steps = [
            WorkoutStep(
                label="Rustige warming-up",
                step_type="warmup",
                duration_sec=10 * 60,
                target_type=easy_target_type,
                hr_low=z1_lo,
                hr_high=z2_hi - 4,
                pace_fast_sec=wu_fast,
                pace_slow_sec=wu_slow,
            ),
            WorkoutStep(
                label="6 min Assessment (maximaal gelijkmatig)",
                step_type="active",
                duration_sec=6 * 60,
                target_type="pace" if mode == "pace" else "open",
                pace_fast_sec=paces.interval_fast_sec,
                pace_slow_sec=paces.threshold_fast_sec,
                notes="Loop 6 minuten zo ver mogelijk in een zo gelijkmatig mogelijk tempo. Dit kalibreert jouw zones!",
            ),
            WorkoutStep(
                label="Rustig uitlopen",
                step_type="cooldown",
                duration_sec=10 * 60,
                target_type=easy_target_type,
                hr_low=z1_lo,
                hr_high=z1_hi + 4,
                pace_fast_sec=paces.easy_slow_sec,
                pace_slow_sec=paces.easy_slow_sec + 30,
            ),
        ]

    elif workout_type == "ASSESSMENT_ECONOMY":
        # TrainAsOne 3.2 km constant-pace economy assessment (~16-22 min main block)
        est_main_sec = int(round(3.2 * paces.steady_slow_sec))
        title = "Economy Assessment (3.2 km steady)"
        intensity_bucket = "assessment"
        est_if = 0.76
        steps = [
            WorkoutStep(
                label="Warming-up",
                step_type="warmup",
                duration_sec=8 * 60,
                target_type=easy_target_type,
                hr_low=z1_lo,
                hr_high=z2_lo + 4,
                pace_fast_sec=wu_fast,
                pace_slow_sec=wu_slow,
            ),
            WorkoutStep(
                label="Constante economy-test (~3.2 km)",
                step_type="active",
                duration_sec=est_main_sec,
                target_type="pace",
                hr_low=z2_lo,
                hr_high=z3_hi,
                pace_fast_sec=paces.steady_slow_sec - 5,
                pace_slow_sec=paces.steady_slow_sec + 10,
                notes="Houd een strak, constant tempo aan op vlak terrein om je loopeconomie (hartslag vs. tempo) te meten.",
            ),
            WorkoutStep(
                label="Cooling-down",
                step_type="cooldown",
                duration_sec=7 * 60,
                target_type=easy_target_type,
                hr_low=z1_lo,
                hr_high=z1_hi + 4,
                pace_fast_sec=cd_fast,
                pace_slow_sec=cd_slow,
            ),
        ]

    elif workout_type == "RACE":
        goal_label = athlete.preferences.goal.race_name or athlete.preferences.goal.goal_type.upper()
        title = f"Wedstrijddag: {goal_label}"
        intensity_bucket = "hard"
        est_if = 0.94
        steps = [
            WorkoutStep(
                label="Warming-up + 3 korte strides",
                step_type="warmup",
                duration_sec=10 * 60,
                target_type=easy_target_type,
                hr_low=z1_lo,
                hr_high=z2_hi,
                pace_fast_sec=paces.easy_fast_sec + 5,
                pace_slow_sec=paces.easy_slow_sec + 10,
            ),
            WorkoutStep(
                label=f"Wedstrijd ({goal_label})",
                step_type="active",
                duration_sec=max(20, mins) * 60,
                target_type="open",
                notes="Start beheerst, bouw op in de tweede helft. Succes!",
            ),
        ]

    else:
        return build_workout(
            athlete, scheduled_date, "EASY_RUN", mins, phase, reasoning, weather, max_minutes=max_minutes
        )

    # Align discrete interval workouts closely with target_minutes (no unrequested +2-3m overshoot or -6m shortfall)
    if workout_type in ("SUB_THRESHOLD_CRUISE", "THRESHOLD_INTERVALS", "VO2MAX_INTERVALS"):
        target_sec = mins * 60
        cur_sec = sum(s.total_duration_sec() for s in steps)
        if cur_sec > target_sec:
            over = cur_sec - target_sec
            for st_type, floor_s in (("cooldown", 4 * 60), ("warmup", 5 * 60)):
                for s in steps:
                    if over > 0 and not s.substeps and s.step_type == st_type and s.duration_sec > floor_s:
                        cut = min(over, s.duration_sec - floor_s)
                        s.duration_sec -= cut
                        over -= cut
        elif cur_sec < target_sec - 60:
            add_total = target_sec - cur_sec
            wu_add = (add_total // 2 // 60) * 60
            cd_add = ((add_total - wu_add) // 60) * 60
            for s in steps:
                if not s.substeps and s.step_type == "warmup" and wu_add > 0:
                    s.duration_sec = min(14 * 60, s.duration_sec + wu_add)
                elif not s.substeps and s.step_type == "cooldown" and cd_add > 0:
                    s.duration_sec = min(12 * 60, s.duration_sec + cd_add)

    # Hard duration ceiling enforcement: NEVER exceed athlete's explicit max_minutes!
    if max_minutes is not None and workout_type != "RACE":
        cap_sec = max(10 * 60, int(max_minutes) * 60)
        cur_sec = sum(s.total_duration_sec() for s in steps)
        if cur_sec > cap_sec:
            excess = cur_sec - cap_sec
            # First trim non-repeat steps (active, then cooldown, then warmup)
            for target_st in ("active", "cooldown", "warmup"):
                for s in steps:
                    if excess <= 0:
                        break
                    if not s.substeps and s.step_type == target_st and s.duration_sec > 120:
                        cut = min(excess, s.duration_sec - 120)
                        s.duration_sec -= cut
                        excess -= cut
            # If still above cap (e.g. fixed repeat block), reduce repeats or fall back to Economy Run
            trimmed_repeat: int | None = None
            for s in steps:
                while excess > 0 and s.substeps and s.repeat > 1:
                    one_rep = sum(sub.duration_sec for sub in s.substeps)
                    s.repeat -= 1
                    excess -= one_rep
                    trimmed_repeat = s.repeat
                    if "×" in s.label:
                        import re as _re
                        s.label = _re.sub(r"^\d+×", f"{s.repeat}×", s.label)
            if sum(s.total_duration_sec() for s in steps) > cap_sec:
                return build_workout(
                    athlete,
                    scheduled_date,
                    "ECONOMY_RUN" if cap_sec >= 15 * 60 else "RECOVERY_RUN",
                    int(max_minutes),
                    phase,
                    reasoning,
                    weather,
                    max_minutes=max_minutes,
                )
            # Refresh repeat count and/or duration in title if present
            if trimmed_repeat is not None and "×" in title:
                import re as _re
                title = _re.sub(r"\b\d+×", f"{trimmed_repeat}×", title, count=1)
            new_m = int(round(sum(s.total_duration_sec() for s in steps) / 60.0))
            if "(" in title and "min)" in title:
                title = title[: title.rfind("(")] + f"({new_m} min)"

    total_sec = sum(s.total_duration_sec() for s in steps)
    est_dist = _estimate_distance_m(steps, paces.easy_slow_sec)
    est_load = _estimate_load(total_sec, est_if, athlete)
    easy_mid_sec = int(round((paces.easy_fast_sec + paces.easy_slow_sec) / 2.0))
    est_mech = _estimate_mech_load(est_dist, total_sec, easy_mid_sec)
    purpose, rpe = WORKOUT_META.get(
        workout_type,
        ("Algemene aerobe opbouw", "RPE 3–4/10 • Ontspannen"),
    )

    weather_note = ""
    if weather:
        parts = [f"{weather.temp_max_c:.0f}°C"]
        if weather.precip_mm >= 1.5:
            parts.append(f"{weather.precip_mm:.1f}mm regen")
        if weather.wind_kmh >= 25:
            parts.append(f"wind {weather.wind_kmh:.0f} km/u")
        if weather.heat_pace_factor > 1.005:
            pct = (weather.heat_pace_factor - 1.0) * 100
            parts.append(f"tempo +{pct:.1f}% aangepast voor warmte")
        if weather.advisory:
            parts.append(weather.advisory)
        weather_note = " | ".join(parts)

    return PlannedWorkout(
        workout_id=f"{athlete.athlete_id}-{scheduled_date.isoformat()}-{uuid.uuid4().hex[:6]}",
        athlete_id=athlete.athlete_id,
        scheduled_date=scheduled_date,
        workout_type=workout_type,
        title=title,
        phase=phase,
        intensity_bucket=intensity_bucket,
        total_duration_sec=total_sec,
        estimated_distance_m=est_dist,
        estimated_load=est_load,
        steps=steps,
        reasoning=reasoning,
        weather_note=weather_note,
        status="planned",
        physiological_purpose=purpose,
        rpe_target=rpe,
        estimated_mech_load=est_mech,
    )


def format_workout_human(w: PlannedWorkout) -> str:
    """Render a structured workout into clean Dutch text for Telegram & Calendar."""
    km = w.estimated_distance_m / 1000.0
    lines = [
        f"🏃 {w.title}",
        f"⏱ ~{format_duration(w.total_duration_sec)} | 📏 ~{km:.1f} km | 🔥 Cardio {w.estimated_load:.0f} / Impact {w.estimated_mech_load:.0f}",
    ]
    if w.physiological_purpose:
        lines.append(f"🎯 Doel: {w.physiological_purpose}")
    if w.rpe_target:
        lines.append(f"💬 Gevoel: {w.rpe_target}")
    lines.extend(["", "Stappen:"])
    for idx, step in enumerate(w.steps, 1):
        if step.substeps:
            lines.append(f"{idx}. {step.repeat}× blok:")
            for sub in step.substeps:
                lines.append(f"   • {_format_single_step(sub)}")
        else:
            lines.append(f"{idx}. {_format_single_step(step)}")
    if w.weather_note:
        lines.append(f"\n🌤 Weer: {w.weather_note}")
    lines.append(f"\n💡 Coach: {w.reasoning}")
    return "\n".join(lines)


def _format_single_step(s: WorkoutStep) -> str:
    dur = format_duration(s.duration_sec)
    target = ""
    if s.target_type == "hr_zone" and s.hr_low and s.hr_high:
        target = f" @ {s.hr_low}-{s.hr_high} bpm"
        if s.pace_fast_sec and s.pace_slow_sec:
            target += f" (~{format_pace(s.pace_fast_sec)}–{format_pace(s.pace_slow_sec)})"
    elif s.target_type == "pace" and s.pace_fast_sec and s.pace_slow_sec:
        target = f" @ {format_pace(s.pace_fast_sec)}–{format_pace(s.pace_slow_sec)}"
    elif s.pace_fast_sec and s.pace_slow_sec:
        target = f" (richtlijn {format_pace(s.pace_fast_sec)}–{format_pace(s.pace_slow_sec)})"
    extra = f" — {s.notes}" if s.notes else ""
    return f"{s.label}: {dur}{target}{extra}"
