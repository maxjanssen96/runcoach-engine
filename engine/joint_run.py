"""Joint Run ("Samenloopdag") workout alignment between two athletes (e.g. Runner A & Runner B).

Design goal: zero changes to the core v6.0 optimization engine (planner/optimizer/metrics).
Both athletes first receive their own physiologically optimal workout from Engine v6.0.
Then, on dates marked as a Joint Run day, this lightweight post-processor aligns both
workouts while PRESERVING the slower runner's exact workout structure (intervals,
progression, strides, easy, or long run!):
- The slower runner keeps their exact planned steps & paces (never downgrading the slower runner's
  Sub-Threshold / Progression / Strides into a flat easy jog!).
- The faster runner receives the exact same steps & paces for the shared portion
  (100% synchronized step-for-step on Apple Watch & Garmin!).
- For whichever runner still has a training-load deficit (e.g. faster runner running
  at the slower partner's pace) or a longer planned duration, a clean solo continuation
  block at their own pace zone is appended right after the shared steps finish.
"""

from __future__ import annotations

from copy import deepcopy
import re

from engine.calibration import compute_hr_zones, pace_zones_from_vdot
from engine.workouts import _estimate_distance_m, _estimate_load, _estimate_mech_load
from models import Athlete, PlannedWorkout, WorkoutStep, format_pace


def _clone_steps_for_runner(
    steps: list[WorkoutStep],
    runner: Athlete,
    partner_name: str,
    prefix_first: bool = True,
    mark_last_transition: bool = False,
    adapt_hr: bool = True,
) -> list[WorkoutStep]:
    """Clone partner's workout steps 1-to-1 (preserving exact durations, repeats & paces)
    while adapting HR metadata & target_type to `runner`."""
    hr = compute_hr_zones(runner)
    z1_lo, z1_hi = hr.bounds(1)
    z2_lo, z2_hi = hr.bounds(2)
    mode = runner.preferences.intensity_mode
    target_mode = "pace" if mode == "pace" else "hr_zone"

    cloned = deepcopy(steps)

    def _adapt(step_list: list[WorkoutStep]) -> None:
        for s in step_list:
            if s.substeps:
                _adapt(s.substeps)
            else:
                if s.pace_fast_sec and s.pace_slow_sec:
                    s.target_type = target_mode
                if adapt_hr:
                    s.hr_low = z1_lo
                    s.hr_high = z2_hi if s.step_type != "cooldown" else z1_hi + 4

    _adapt(cloned)
    if cloned:
        if prefix_first:
            base_lbl = re.sub(r"\s*\(samen met [^)]+\)", "", cloned[0].label, flags=re.I).strip()
            cloned[0].label = f"{base_lbl} (samen met {partner_name})"
        if mark_last_transition and not cloned[-1].substeps:
            if cloned[-1].step_type == "cooldown":
                cloned[-1].step_type = "recovery"
            cloned[-1].label = f"Samen uitlopen / einde {partner_name}"
            cloned[-1].notes = (
                f"Samen uitlopen tot {partner_name} klaar is; daarna pak jij je eigen vervolgblok op."
            )
    return cloned


def _estimate_steps_load_for_runner(
    steps: list[WorkoutStep],
    runner: Athlete,
) -> float:
    """Compute realistic Cardio load (rTSS-equivalent) of arbitrary steps for `runner`."""
    paces = pace_zones_from_vdot(runner.vdot)
    thr_speed = 1000.0 / max(180.0, float(paces.threshold_fast_sec))
    default_pace = float(paces.easy_slow_sec)

    def _step_load(s: WorkoutStep) -> float:
        if s.substeps:
            return s.repeat * sum(_step_load(sub) for sub in s.substeps)
        dur = max(0, int(s.duration_sec)) * max(1, int(s.repeat))
        if dur <= 0:
            return 0.0
        if s.pace_fast_sec and s.pace_slow_sec:
            mid_pace = (s.pace_fast_sec + s.pace_slow_sec) / 2.0
        elif s.pace_fast_sec:
            mid_pace = float(s.pace_fast_sec)
        else:
            mid_pace = default_pace
        spd = 1000.0 / max(180.0, mid_pace)
        # Map speed ratio vs threshold to IF (aligned with easy_mid ≈ 0.72, threshold ≈ 0.90)
        if_val = max(0.52, min(0.96, (spd / thr_speed) * 0.91))
        return (dur / 3600.0) * (if_val ** 2) * 100.0

    return round(sum(_step_load(s) for s in steps), 1)


def _strip_joint_prefix(title: str) -> str:
    """Avoid double-prefixing if alignment is re-applied idempotently."""
    t = title.strip()
    if t.lower().startswith("samenloop met "):
        colon = t.find(":")
        if colon != -1:
            t = t[colon + 1 :].strip()
    # Strip any trailing (+XXm solo) marker
    idx = t.rfind(" (+")
    if idx != -1 and "solo)" in t[idx:]:
        t = t[:idx].strip()
    return t


def _recompute_workout_metrics(
    athlete: Athlete,
    workout: PlannedWorkout,
    total_load_override: float | None = None,
) -> PlannedWorkout:
    paces = pace_zones_from_vdot(athlete.vdot)
    total_sec = sum(s.total_duration_sec() for s in workout.steps)
    est_dist = _estimate_distance_m(workout.steps, paces.easy_slow_sec)
    workout.total_duration_sec = total_sec
    workout.estimated_distance_m = est_dist
    workout.estimated_load = (
        round(total_load_override, 1)
        if total_load_override is not None
        else _estimate_steps_load_for_runner(workout.steps, athlete)
    )
    workout.estimated_mech_load = _estimate_mech_load(est_dist, total_sec, paces.easy_slow_sec)
    return workout


def align_joint_workout_pair(
    athlete_a: Athlete,
    workout_a: PlannedWorkout,
    athlete_b: Athlete,
    workout_b: PlannedWorkout,
    max_minutes_a: int | None = None,
    max_minutes_b: int | None = None,
) -> tuple[PlannedWorkout, PlannedWorkout]:
    """Align two planned workouts on the same date into a synchronized Joint Run pair.

    Preserves the slower runner's exact planned workout structure (including intervals,
    Sub-Threshold, Progression, Strides, Easy, or Long Run!) so quality workouts are
    never overwritten by a slow easy jog. The faster runner runs the exact same shared
    steps up to the slower runner's finish, followed by a load-compensated solo block
    if needed for their own training progression.
    """
    wa = deepcopy(workout_a)
    wb = deepcopy(workout_b)

    paces_a = pace_zones_from_vdot(athlete_a.vdot)
    paces_b = pace_zones_from_vdot(athlete_b.vdot)
    a_is_slower = paces_a.easy_slow_sec >= paces_b.easy_slow_sec

    slower_ath, faster_ath = (athlete_a, athlete_b) if a_is_slower else (athlete_b, athlete_a)
    slower_w, faster_w = (wa, wb) if a_is_slower else (wb, wa)
    slower_paces, faster_paces = (paces_a, paces_b) if a_is_slower else (paces_b, paces_a)
    slower_cap, faster_cap = (max_minutes_a, max_minutes_b) if a_is_slower else (max_minutes_b, max_minutes_a)

    slower_dur = max(15 * 60, int(slower_w.total_duration_sec))
    faster_dur = max(15 * 60, int(faster_w.total_duration_sec))

    # Case 1 (standard & most common): Slower runner (e.g. Runner B) is shorter OR equal OR has a quality/structured workout
    # -> Keep slower runner's EXACT steps 1-to-1 as the shared template!
    slower_is_structured = slower_w.workout_type in (
        "SUB_THRESHOLD_CRUISE",
        "PROGRESSION_RUN",
        "THRESHOLD_INTERVALS",
        "VO2MAX_INTERVALS",
        "STRIDES_EASY",
        "ASSESSMENT_6MIN",
        "ASSESSMENT_ECONOMY",
    )
    use_slower_full_template = (slower_dur <= faster_dur + 4 * 60) or slower_is_structured

    if use_slower_full_template:
        shared_steps_template = deepcopy(slower_w.steps)
        actual_shared_sec = sum(s.total_duration_sec() for s in shared_steps_template)
        actual_shared_min = int(round(actual_shared_sec / 60.0))
        base_title = _strip_joint_prefix(slower_w.title)

        # --- Slower runner keeps their exact planned workout (just labeled as Samenloop!) ---
        slower_w.steps = _clone_steps_for_runner(
            shared_steps_template, slower_ath, faster_ath.name, prefix_first=True, mark_last_transition=False, adapt_hr=False
        )
        slower_w.title = f"Samenloop met {faster_ath.name}: {base_title}"
        slower_w.reasoning = (
            f"Samenloopdag met {faster_ath.name}: jouw eigen training ({base_title}) blijft volledig intact "
            f"op jouw tempo's, en {faster_ath.name} loopt precies dit schema met je mee."
        )
        _recompute_workout_metrics(slower_ath, slower_w, total_load_override=slower_w.estimated_load)

        # --- Faster runner runs shared WU + main block first, skipping partner's cooldown when continuing solo! ---
        orig_faster_type = faster_w.workout_type
        orig_faster_hard = orig_faster_type in (
            "SUB_THRESHOLD_CRUISE",
            "THRESHOLD_INTERVALS",
            "VO2MAX_INTERVALS",
        )
        orig_faster_tempo = orig_faster_hard or orig_faster_type == "PROGRESSION_RUN"

        # Check if faster runner needs a solo continuation; if so, skip partner's trailing cooldown
        # so the faster runner transitions seamlessly from the shared main block into their own tempo/solo block!
        has_partner_cd = len(shared_steps_template) >= 2 and not shared_steps_template[-1].substeps and shared_steps_template[-1].step_type == "cooldown"
        prelim_shared_load = _estimate_steps_load_for_runner(shared_steps_template, faster_ath)
        target_load_faster = max(0.0, float(faster_w.estimated_load))
        prelim_missing = max(0.0, target_load_faster - prelim_shared_load)
        prelim_dur_extra = max(0, faster_dur - actual_shared_sec)
        solo_if = 0.85 if orig_faster_hard else (0.81 if orig_faster_tempo else 0.72)
        load_per_sec = ((solo_if ** 2) * 100.0) / 3600.0
        prelim_load_extra = int(round(prelim_missing / max(1e-6, load_per_sec))) if prelim_missing >= 4.0 else 0
        wants_solo = max(prelim_dur_extra, prelim_load_extra) >= 5 * 60

        skip_partner_cd = bool(wants_solo and has_partner_cd)
        faster_shared_template = shared_steps_template[:-1] if skip_partner_cd else shared_steps_template
        faster_shared_sec = sum(s.total_duration_sec() for s in faster_shared_template)
        faster_shared_min = int(round(faster_shared_sec / 60.0))
        shared_load_for_faster = _estimate_steps_load_for_runner(faster_shared_template, faster_ath)
        missing_load = max(0.0, target_load_faster - shared_load_for_faster)

        dur_extra_sec = max(0, faster_dur - faster_shared_sec)
        load_extra_sec = int(round(missing_load / max(1e-6, load_per_sec))) if missing_load >= 4.0 else 0
        raw_extra_sec = max(dur_extra_sec, load_extra_sec)
        max_total_sec = max(faster_dur, actual_shared_sec) + 14 * 60
        if faster_cap is not None:
            max_total_sec = min(max_total_sec, int(faster_cap) * 60)
        extra_sec = min(raw_extra_sec, max(0, max_total_sec - faster_shared_sec))
        extra_sec = int(round(extra_sec / 60.0)) * 60
        has_solo_ext = extra_sec >= 5 * 60

        if not has_solo_ext and skip_partner_cd:
            # Cap prevented solo extension -> keep partner's cooldown so workout still ends cleanly
            skip_partner_cd = False
            faster_shared_template = shared_steps_template
            faster_shared_sec = actual_shared_sec
            faster_shared_min = actual_shared_min
            shared_load_for_faster = prelim_shared_load

        faster_steps = _clone_steps_for_runner(
            faster_shared_template,
            faster_ath,
            slower_ath.name,
            prefix_first=True,
            mark_last_transition=(has_solo_ext and not skip_partner_cd),
        )

        if has_solo_ext:
            hr_f = compute_hr_zones(faster_ath)
            z1_lo, z1_hi = hr_f.bounds(1)
            z2_lo, z2_hi = hr_f.bounds(2)
            z3_lo, z3_hi = hr_f.bounds(3)
            z4_lo, z4_hi = hr_f.bounds(4)
            mode_f = faster_ath.preferences.intensity_mode
            easy_t = "pace" if mode_f == "pace" else "hr_zone"
            qual_t = "hr_zone" if mode_f == "heart_rate" else "pace"

            extra_min = int(round(extra_sec / 60.0))
            # Always include a finishing cooldown at the end of the solo extension
            solo_cd_sec = 5 * 60 if extra_sec >= 12 * 60 else (3 * 60 if extra_sec >= 7 * 60 else 2 * 60)
            solo_work_sec = max(3 * 60, extra_sec - solo_cd_sec)

            if orig_faster_hard and solo_work_sec >= 6 * 60:
                sub_t_fast = int(round((faster_paces.steady_fast_sec + faster_paces.threshold_slow_sec) / 2.0))
                sub_t_slow = faster_paces.steady_fast_sec + 6
                faster_steps.append(
                    WorkoutStep(
                        label="Solo vervolg (eigen Sub-Threshold tempo)",
                        step_type="active",
                        duration_sec=solo_work_sec,
                        target_type=qual_t,
                        hr_low=z3_hi - 4,
                        hr_high=z4_lo + 4,
                        pace_fast_sec=sub_t_fast,
                        pace_slow_sec=sub_t_slow,
                        notes=f"Zodra {slower_ath.name} gaat uitlopen, schakel jij direct door naar jouw eigen Sub-Threshold kwaliteitsblok.",
                    )
                )
                solo_load = _estimate_load(solo_work_sec, 0.86) + _estimate_load(solo_cd_sec, 0.65)
                faster_w.intensity_bucket = "moderate"
                faster_w.workout_type = "SUB_THRESHOLD_CRUISE"
                rpe_solo = "RPE 2–3/10 samen • RPE 6–7/10 solo kwaliteit"
            elif orig_faster_tempo and solo_work_sec >= 6 * 60:
                faster_steps.append(
                    WorkoutStep(
                        label="Solo vervolg (eigen steady-tempo)",
                        step_type="active",
                        duration_sec=solo_work_sec,
                        target_type=qual_t,
                        hr_low=z3_lo,
                        hr_high=z3_hi,
                        pace_fast_sec=faster_paces.steady_fast_sec,
                        pace_slow_sec=faster_paces.steady_slow_sec,
                        notes=f"Zodra {slower_ath.name} gaat uitlopen, loop jij direct door op jouw eigen gecontroleerde steady-tempo.",
                    )
                )
                solo_load = _estimate_load(solo_work_sec, 0.81) + _estimate_load(solo_cd_sec, 0.65)
                faster_w.intensity_bucket = "moderate"
                faster_w.workout_type = "PROGRESSION_RUN"
                rpe_solo = "RPE 2–3/10 samen • RPE 4–6/10 solo steady"
            else:
                faster_steps.append(
                    WorkoutStep(
                        label="Solo vervolg (eigen easy-tempo)",
                        step_type="active",
                        duration_sec=solo_work_sec,
                        target_type=easy_t,
                        hr_low=z2_lo,
                        hr_high=z2_hi,
                        pace_fast_sec=faster_paces.easy_fast_sec,
                        pace_slow_sec=faster_paces.easy_slow_sec,
                        notes=f"Zodra {slower_ath.name} gaat uitlopen, pak jij direct jouw eigen Z2-duurloopvervolg op.",
                    )
                )
                solo_load = _estimate_load(solo_work_sec, 0.72) + _estimate_load(solo_cd_sec, 0.65)
                faster_w.intensity_bucket = "easy"
                faster_w.workout_type = "LONG_RUN" if orig_faster_type in ("LONG_RUN", "LONG_RUN_STEADY") else "EASY_RUN"
                rpe_solo = "RPE 2–3/10 samen • RPE 3–4/10 solo vervolg"

            if solo_cd_sec > 0:
                faster_steps.append(
                    WorkoutStep(
                        label="Cooling-down (solo)",
                        step_type="cooldown",
                        duration_sec=solo_cd_sec,
                        target_type=easy_t,
                        hr_low=z1_lo,
                        hr_high=z1_hi + 4,
                        pace_fast_sec=faster_paces.easy_slow_sec,
                        pace_slow_sec=faster_paces.easy_slow_sec + 10,
                    )
                )

            tot_m = int(round(sum(s.total_duration_sec() for s in faster_steps) / 60.0))
            faster_w.steps = faster_steps
            faster_w.title = f"Samenloop met {slower_ath.name}: {base_title} ({tot_m} min · +{extra_min}m solo)"
            faster_w.physiological_purpose = (
                f"Samenlopen met {slower_ath.name} ({faster_shared_min}m) + load-gecompenseerd solo vervolg ({extra_min}m)"
            )
            faster_w.rpe_target = rpe_solo
            p_poss = "haar" if slower_ath.sex.lower() == "female" else "zijn"
            cd_note = (
                f" Zodra {slower_ath.name} aan {p_poss} cooling-down begint, pak jij direct door met {extra_min} min solo op je eigen tempo (totaal {tot_m} min, inclusief eigen cooling-down)."
                if skip_partner_cd
                else f" Daarna pak je nog {extra_min} min solo op je eigen tempo (totaal {tot_m} min)."
            )
            faster_w.reasoning = (
                f"Samenloopdag met {slower_ath.name}: je loopt de eerste {faster_shared_min} minuten exact gelijk met "
                f"{slower_ath.name}'s training ({base_title}) op {p_poss} tempo's.{cd_note}"
            )
            _recompute_workout_metrics(
                faster_ath, faster_w, total_load_override=shared_load_for_faster + solo_load
            )
        else:
            faster_w.steps = faster_steps
            faster_w.intensity_bucket = "easy"
            faster_w.workout_type = "EASY_RUN"
            faster_w.title = f"Samenloop met {slower_ath.name}: {base_title}"
            faster_w.physiological_purpose = (
                f"Gezamenlijke training met {slower_ath.name} ({actual_shared_min} min)"
            )
            faster_w.rpe_target = "RPE 2–3/10 • Ontspannen samen op tempo van partner"
            p_poss = "haar" if slower_ath.sex.lower() == "female" else "zijn"
            faster_w.reasoning = (
                f"Samenloopdag met {slower_ath.name}: jullie lopen {slower_ath.name}'s volledige training "
                f"({base_title}, {actual_shared_min} min) samen op {p_poss} tempo's."
            )
            _recompute_workout_metrics(
                faster_ath, faster_w, total_load_override=shared_load_for_faster
            )

    else:
        # Case 2 (symmetric): Slower runner's easy/long run is >4 min LONGER than faster runner's plan
        # -> Shared easy portion = faster_dur at slower runner's easy pace; slower runner finishes solo!
        shared_min = int(round(faster_dur / 60.0))
        wu_sec = (3 if shared_min <= 18 else 5) * 60
        cd_sec = (2 if shared_min <= 18 else 5) * 60
        main_sec = max(5 * 60, faster_dur - wu_sec - cd_sec)
        actual_shared_sec = wu_sec + main_sec + cd_sec
        actual_shared_min = int(round(actual_shared_sec / 60.0))
        shared_pace_lbl = f"{format_pace(slower_paces.easy_fast_sec)}–{format_pace(slower_paces.easy_slow_sec)}"

        hr_s = compute_hr_zones(slower_ath)
        s_mode = "pace" if slower_ath.preferences.intensity_mode == "pace" else "hr_zone"
        shared_steps = [
            WorkoutStep(
                label=f"Warming-up (samen met {faster_ath.name})",
                step_type="warmup",
                duration_sec=wu_sec,
                target_type=s_mode,
                hr_low=hr_s.bounds(1)[0],
                hr_high=hr_s.bounds(2)[0] + 4,
                pace_fast_sec=slower_paces.easy_slow_sec - 5,
                pace_slow_sec=slower_paces.easy_slow_sec + 10,
            ),
            WorkoutStep(
                label=f"Samen hardlopen met {faster_ath.name}",
                step_type="active",
                duration_sec=main_sec,
                target_type=s_mode,
                hr_low=hr_s.bounds(1)[0],
                hr_high=hr_s.bounds(2)[1],
                pace_fast_sec=slower_paces.easy_fast_sec,
                pace_slow_sec=slower_paces.easy_slow_sec,
            ),
            WorkoutStep(
                label=f"Uitlopen (samen met {faster_ath.name})",
                step_type="cooldown",
                duration_sec=cd_sec,
                target_type=s_mode,
                hr_low=hr_s.bounds(1)[0],
                hr_high=hr_s.bounds(1)[1] + 4,
                pace_fast_sec=slower_paces.easy_slow_sec,
                pace_slow_sec=slower_paces.easy_slow_sec + 10,
            ),
        ]

        # Faster runner finishes at actual_shared_sec
        faster_w.steps = _clone_steps_for_runner(
            shared_steps, faster_ath, slower_ath.name, prefix_first=False, mark_last_transition=False
        )
        faster_w.steps[0].label = f"Warming-up (samen met {slower_ath.name})"
        faster_w.steps[1].label = f"Samen hardlopen met {slower_ath.name}"
        faster_w.steps[2].label = f"Uitlopen (samen met {slower_ath.name})"
        faster_w.intensity_bucket = "easy"
        faster_w.workout_type = "EASY_RUN"
        faster_w.title = f"Samenloop met {slower_ath.name} ({actual_shared_min} min)"
        faster_w.reasoning = (
            f"Samenloopdag met {slower_ath.name}: de eerste {actual_shared_min} minuten lopen jullie samen "
            f"op {slower_ath.name}'s rustige tempo ({shared_pace_lbl}); daarna loopt {slower_ath.name} zelf nog door."
        )
        _recompute_workout_metrics(faster_ath, faster_w)

        # Slower runner gets identical shared prefix + own solo continuation
        extra_s_sec = max(5 * 60, slower_dur - actual_shared_sec)
        if slower_cap is not None:
            extra_s_sec = min(extra_s_sec, max(0, int(slower_cap) * 60 - actual_shared_sec))
        extra_s_min = int(round(extra_s_sec / 60.0))
        s_steps = deepcopy(shared_steps)
        if extra_s_sec >= 5 * 60:
            s_steps[-1].step_type = "recovery"
            s_steps[-1].label = f"Samen uitlopen / einde {faster_ath.name}"
            solo_cd = 4 * 60 if extra_s_sec >= 9 * 60 else 2 * 60
            solo_work = max(3 * 60, extra_s_sec - solo_cd)
            s_steps.append(
                WorkoutStep(
                    label="Solo vervolg (eigen easy-tempo)",
                    step_type="active",
                    duration_sec=solo_work,
                    target_type=s_mode,
                    hr_low=hr_s.bounds(2)[0],
                    hr_high=hr_s.bounds(2)[1],
                    pace_fast_sec=slower_paces.easy_fast_sec,
                    pace_slow_sec=slower_paces.easy_slow_sec,
                )
            )
            if solo_cd > 0:
                s_steps.append(
                    WorkoutStep(
                        label="Cooling-down (solo)",
                        step_type="cooldown",
                        duration_sec=solo_cd,
                        target_type=s_mode,
                        hr_low=hr_s.bounds(1)[0],
                        hr_high=hr_s.bounds(1)[1] + 4,
                        pace_fast_sec=slower_paces.easy_slow_sec,
                        pace_slow_sec=slower_paces.easy_slow_sec + 10,
                    )
                )
            slower_w.title = f"Samenloop met {faster_ath.name} ({actual_shared_min}m + {extra_s_min}m solo)"
            slower_w.reasoning = (
                f"Samenloopdag met {faster_ath.name}: de eerste {actual_shared_min} minuten lopen jullie samen "
                f"op jouw tempo ({shared_pace_lbl}), daarna loop je zelf nog {extra_s_min} min door voor jouw lange duurloop."
            )
        else:
            slower_w.title = f"Samenloop met {faster_ath.name} ({actual_shared_min} min)"
        slower_w.steps = s_steps
        _recompute_workout_metrics(slower_ath, slower_w)

    return (slower_w, faster_w) if a_is_slower else (faster_w, slower_w)
