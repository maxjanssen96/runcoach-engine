"""TrainAsOne-style Post-Workout Adherence Scoring (Planned vs. Executed).

Compares a completed running Activity against the PlannedWorkout scheduled for that date:
- Duration % (actual_moving_time / planned_duration * 100)
- Distance % (actual_distance / planned_distance * 100)
- Pace % (planned_avg_pace / actual_avg_pace * 100; >100% = faster, <100% = slower)
- Composite Adherence % centered around 100.0% (symmetric TAO gauge: under-shooting pulls left,
  over-shooting/over-running pulls right, 92–108% earns the green star sweet spot).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from models import RUN_SPORTS, Activity, Athlete, PlannedWorkout, format_pace


@dataclass
class WorkoutAdherence:
    adherence_pct: float  # Centered on 100.0%
    duration_pct: float
    distance_pct: float
    pace_pct: float
    band: str  # green, lightgreen, yellow, orange, red
    has_star: bool
    label_nl: str
    feedback_nl: str
    zone_discipline_note: str = ""
    step_adherence_pct: float | None = None  # 0..100% step-by-step target accuracy from streams
    step_execution: list[dict[str, Any]] = field(default_factory=list)
    hr_zone_pct: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "adherence_pct": round(self.adherence_pct, 1),
            "duration_pct": round(self.duration_pct, 1),
            "distance_pct": round(self.distance_pct, 1),
            "pace_pct": round(self.pace_pct, 1),
            "band": self.band,
            "has_star": self.has_star,
            "label_nl": self.label_nl,
            "feedback_nl": self.feedback_nl,
            "zone_discipline_note": self.zone_discipline_note,
            "step_adherence_pct": round(self.step_adherence_pct, 1) if self.step_adherence_pct is not None else None,
            "step_execution": list(self.step_execution),
            "hr_zone_pct": dict(self.hr_zone_pct),
        }


def adherence_band_for_pct(pct: float) -> tuple[str, bool, str]:
    """Return (band, has_star, Dutch label) for a 100%-centered adherence percentage."""
    dev = abs(pct - 100.0)
    if dev <= 8.0:
        return ("green", True, "Uitstekend")
    if dev <= 15.0:
        return ("lightgreen", True, "Goed")
    if dev <= 25.0:
        return ("yellow", False, "Afwijkend")
    if dev <= 38.0:
        return ("orange", False, "Sterk afwijkend")
    return ("red", False, "Buiten bereik")


def compute_workout_adherence(
    planned: PlannedWorkout,
    activity: Activity,
    athlete: Athlete | None = None,
) -> WorkoutAdherence:
    """Compute TrainAsOne-style Adherence, Duration, Distance & Grey-Zone Pacing Discipline."""
    plan_dur = max(60.0, float(planned.total_duration_sec))
    plan_dist = max(200.0, float(planned.estimated_distance_m))
    act_dur = max(1.0, float(activity.moving_time_sec))
    act_dist = max(1.0, float(activity.distance_m))

    duration_pct = (act_dur / plan_dur) * 100.0
    distance_pct = (act_dist / plan_dist) * 100.0

    plan_pace = plan_dur / (plan_dist / 1000.0)
    act_pace = act_dur / (act_dist / 1000.0)
    pace_pct = (plan_pace / max(120.0, act_pace)) * 100.0

    # Weighted composite centered at 100%
    weighted = 0.45 * duration_pct + 0.35 * distance_pct + 0.20 * pace_pct

    # Anti-cancellation guard: preserve volume (duration/distance) sign when duration and pace
    # point in opposite directions (e.g. 20% shorter but 25% faster must not flip to >100%).
    d_dev = duration_pct - 100.0
    s_dev = distance_pct - 100.0
    p_dev = pace_pct - 100.0
    max_abs = max(abs(d_dev), abs(s_dev), abs(p_dev))
    opposite_dur_pace = (d_dev * p_dev) < -100.0  # e.g. -15% dur and +15% pace
    if max_abs > 16.0 and abs(weighted - 100.0) < max_abs * 0.45:
        if opposite_dur_pace:
            dom = d_dev if abs(d_dev) >= abs(s_dev) else s_dev
        else:
            dom = max([d_dev, s_dev, p_dev], key=abs)
        adherence_pct = 100.0 + dom * 0.85
    else:
        adherence_pct = weighted

    adherence_pct = round(max(10.0, min(200.0, adherence_pct)), 1)
    duration_pct = round(max(10.0, min(200.0, duration_pct)), 1)
    distance_pct = round(max(10.0, min(200.0, distance_pct)), 1)
    pace_pct = round(max(50.0, min(160.0, pace_pct)), 1)

    # Extract stream-based step-by-step execution & true 5-zone HR Time-in-Zone when available
    raw = activity.raw_json if isinstance(activity.raw_json, dict) else {}
    step_exec = raw.get("step_execution") if isinstance(raw.get("step_execution"), list) else []
    step_adh_raw = raw.get("step_adherence_pct")
    step_adh: float | None = round(float(step_adh_raw), 1) if step_adh_raw is not None else None
    hr_zones_raw = raw.get("hr_zone_pct") if isinstance(raw.get("hr_zone_pct"), dict) else {}
    hr_zone_pct = {str(k): round(float(v), 1) for k, v in hr_zones_raw.items() if k in ("z1", "z2", "z3", "z4", "z5")}

    # Step-execution reality check: prevents a flat-jogged interval/progression workout from
    # scoring a false "100% ★ Uitstekend" solely because whole-run averages happened to match!
    step_note = ""
    if step_exec and step_adh is not None:
        main_steps = [s for s in step_exec if s.get("step_type") in ("active", "stride")]
        off_main = [s for s in main_steps if s.get("status") in ("too_fast", "too_slow", "short")]
        all_off = [s for s in step_exec if s.get("status") in ("too_fast", "too_slow", "short")]
        # Only penalize overall adherence when a main work block itself was off-target
        if off_main and step_adh < 72.0 and abs(adherence_pct - 100.0) < 15.0:
            fast_cnt = sum(1 for s in all_off if s.get("status") == "too_fast")
            slow_cnt = sum(1 for s in all_off if s.get("status") in ("too_slow", "short"))
            shift = max(14.0, (75.0 - step_adh) * 0.65)
            # If tied or no clear direction, follow pace_pct sign (>=100 -> faster, <100 -> slower)
            go_fast = (fast_cnt > slow_cnt) or (fast_cnt == slow_cnt and pace_pct >= 100.0)
            adherence_pct = round(
                max(10.0, min(200.0, 100.0 + shift if go_fast else 100.0 - shift)),
                1,
            )
        if main_steps:
            # Summarize primary work block pace & HR
            prim = max(main_steps, key=lambda s: int(s.get("planned_sec") or 0))
            p_act = format_pace(prim.get("actual_pace_sec")) if prim.get("actual_pace_sec") else "-"
            hr_bit = f", HR {int(round(float(prim['avg_hr'])))} bpm" if prim.get("avg_hr") else ""
            if step_adh >= 78.0:
                step_note = f"Stap-uitvoering: {step_adh:.0f}% op doel ({prim.get('label', 'Hoofdblok')} gem. {p_act}{hr_bit})."
            elif prim.get("status") == "too_fast":
                step_note = f"Sub-tempo's: {prim.get('label', 'Hoofdblok')} liep gemiddeld te snel ({p_act}{hr_bit}; {step_adh:.0f}% op doel)."
            elif prim.get("status") == "too_slow":
                step_note = f"Sub-tempo's: {prim.get('label', 'Hoofdblok')} bleef wat onder doeltempo ({p_act}{hr_bit}; {step_adh:.0f}% op doel)."
            else:
                step_note = f"Stap-uitvoering: {step_adh:.0f}% binnen doeltempo ({prim.get('label', 'Hoofdblok')} {p_act}{hr_bit})."

    band, has_star, label_nl = adherence_band_for_pct(adherence_pct)

    # Grey-Zone & Pacing-Discipline check:
    # Priority 1: True stream 5-zone HR Time-in-Zone (Seiler 2010: >=25% in Z3+ on Easy/Long = grey-zone drift).
    # Priority 2: Whole-run avg_hr fallback (with cadence-lock protection).
    zone_note = ""
    if planned.intensity_bucket == "easy":
        if athlete is not None and activity.avg_hr:
            from engine.calibration import compute_hr_zones, is_cadence_locked_hr

            if is_cadence_locked_hr(activity, athlete):
                hr_zone_pct = {}
                zone_note = (
                    "Let op: je polshartslag lijkt op je pasfrequentie te zijn gelockt (cadans-lock) — "
                    "we filteren deze hartslag automatisch uit je conditie- en VDOT-berekening."
                )
            elif hr_zone_pct:
                z3_plus = hr_zone_pct.get("z3", 0.0) + hr_zone_pct.get("z4", 0.0) + hr_zone_pct.get("z5", 0.0)
                if z3_plus >= 25.0:
                    zone_note = (
                        f"Grey-zone signaal: {z3_plus:.0f}% van je tijd zat in Z3+ (doel: Z1–Z2) — "
                        "start volgende keer 10–15s/km rustiger."
                    )
            else:
                zones = compute_hr_zones(athlete)
                if activity.avg_hr > zones.z2_max + 3:
                    zone_note = (
                        f"Grey-zone signaal: gem. HR {int(round(activity.avg_hr))} bpm zat boven je Z2-plafond "
                        f"({zones.z2_max} bpm) — start volgende keer 10–15s/km rustiger."
                    )
        if not zone_note and not hr_zone_pct and pace_pct >= 106.0:
            zone_note = "Iets te vlot op een rustige dag — houd de eerste 10 min echt ontspannen in Z2."
    dec_pct = raw.get("decoupling_pct")
    if not zone_note and dec_pct is not None and float(dec_pct) > 6.5 and activity.moving_time_sec >= 2400:
        zone_note = (
            f"Cardiac drift was {float(dec_pct):.1f}% in de tweede helft — rustiger openen helpt je duurbasis."
        )

    if opposite_dur_pace and abs(d_dev) >= 15.0 and abs(p_dev) >= 12.0:
        if d_dev < 0 and p_dev > 0:
            feedback = (
                f"Korter ({duration_pct:.0f}% duur) maar duidelijk sneller ({pace_pct:.0f}% tempo) dan gepland."
            )
        else:
            feedback = (
                f"Langer ({duration_pct:.0f}% duur) maar rustiger ({pace_pct:.0f}% tempo) dan gepland."
            )
    elif band == "green":
        feedback = "Uitstekend op schema gelopen — duur, afstand en tempo sluiten nauw aan bij het plan."
    elif band == "lightgreen":
        direction = "iets steviger/langer" if adherence_pct > 100 else "iets korter/rustiger"
        feedback = f"Goed uitgevoerd ({direction} dan gepland); past prima binnen je belastingsruimte."
    elif adherence_pct > 115.0:
        if planned.intensity_bucket == "easy":
            feedback = (
                f"Ruimer/sneller dan gepland ({adherence_pct:.0f}%). "
                "Let op dat rustige runs echt rustig blijven zodat je pezen en herstel op peil blijven."
            )
        else:
            feedback = f"Langer of sneller uitgevoerd dan gepland ({adherence_pct:.0f}%) — je volgende dagen passen zich automatisch aan."
    else:
        feedback = f"Korter of rustiger uitgevoerd dan gepland ({adherence_pct:.0f}%) — geen probleem, het schema herrekent automatisch door."

    if step_note:
        feedback = f"{feedback} {step_note}"
    if zone_note:
        feedback = f"{feedback} {zone_note}"

    return WorkoutAdherence(
        adherence_pct=adherence_pct,
        duration_pct=duration_pct,
        distance_pct=distance_pct,
        pace_pct=pace_pct,
        band=band,
        has_star=has_star,
        label_nl=label_nl,
        feedback_nl=feedback,
        zone_discipline_note=zone_note,
        step_adherence_pct=step_adh,
        step_execution=step_exec,
        hr_zone_pct=hr_zone_pct,
    )


def match_activities_to_planned(
    activities: list[Activity],
    planned_workouts: list[PlannedWorkout],
    athlete: Athlete | None = None,
) -> dict[str, tuple[PlannedWorkout, WorkoutAdherence]]:
    """Map activity_id -> (PlannedWorkout, WorkoutAdherence) for same-day completed runs."""
    _status_prio = {"completed": 3, "planned": 2, "missed": 1}
    plan_by_date: dict = {}
    for w in planned_workouts:
        if w.status == "skipped":
            continue
        prev_w = plan_by_date.get(w.scheduled_date)
        if prev_w is None or _status_prio.get(w.status, 0) >= _status_prio.get(prev_w.status, 0):
            plan_by_date[w.scheduled_date] = w
    # Pick the primary (longest) running activity per date
    best_act_by_date: dict = {}
    for a in activities:
        if a.sport_type.lower() not in RUN_SPORTS or a.moving_time_sec < 120:
            continue
        prev = best_act_by_date.get(a.run_date)
        if prev is None or a.moving_time_sec > prev.moving_time_sec:
            best_act_by_date[a.run_date] = a

    matched: dict[str, tuple[PlannedWorkout, WorkoutAdherence]] = {}
    for d, act in best_act_by_date.items():
        pw = plan_by_date.get(d)
        if pw is not None:
            matched[act.activity_id] = (pw, compute_workout_adherence(pw, act, athlete=athlete))
    return matched
