"""Modular RunCoach test suite: Streams, Wellness, Adherence & Joint Run."""

from __future__ import annotations
from datetime import date, datetime, timedelta
from engine.audit import run_sanity_checks
from engine.calibration import compute_hr_zones
from engine.metrics import compute_activity_loads
from models import Activity
from tests.base import RunCoachTestCase

class EngineStreamsWellnessTests(RunCoachTestCase):

    def test_autonomic_wellness_hrv_rhr_calibration_and_hrv_guided_gating(self) -> None:
        from engine.wellness import analyze_wellness
        from models import WellnessDay

        as_of = date(2026, 12, 10)
        self._seed_history("runner_a", as_of - timedelta(days=1), weeks=6)
        max_a = self.db.get_athlete("runner_a")
        assert max_a
        max_a.hr_rest = 52
        self.db.upsert_athlete(max_a)

        # Seed 60 days of healthy Apple Watch SDNN baseline (~46 ms, RHR ~58 bpm, p15 ~55 bpm, sleep 7.4h)
        for i in range(60, 3, -1):
            d = as_of - timedelta(days=i)
            rhr = 55.0 if (i % 5 == 0) else 58.0
            self.db.upsert_wellness_day(
                WellnessDay(
                    wellness_date=d,
                    athlete_id="runner_a",
                    resting_hr=rhr,
                    hrv_ms=46.0 + (i % 3) - 1.0,
                    hrv_type="SDNN",
                    sleep_secs=int(7.4 * 3600),
                    respiration_rpm=10.8,
                    spo2_pct=97.0,
                    steps=6500,
                )
            )

        # Simulate 4-day autonomic stress / pre-illness drop (HRV 31 ms, RHR 66 bpm, Resp 12.8/min, Sleep 5.1h)
        for i in range(3, -1, -1):
            d = as_of - timedelta(days=i)
            self.db.upsert_wellness_day(
                WellnessDay(
                    wellness_date=d,
                    athlete_id="runner_a",
                    resting_hr=66.0,
                    hrv_ms=31.0,
                    hrv_type="SDNN",
                    sleep_secs=int(5.1 * 3600),
                    respiration_rpm=12.8,
                    spo2_pct=96.0,
                    steps=4000,
                )
            )

        all_w = self.db.list_wellness("runner_a", since=as_of - timedelta(days=90), until=as_of)
        summary = analyze_wellness(all_w, as_of)
        self.assertTrue(summary.has_data)
        self.assertEqual(summary.hrv_type, "SDNN")
        self.assertEqual(summary.status_band, "red")
        self.assertFalse(summary.intensity_allowed)
        self.assertTrue(summary.illness_warning)
        self.assertGreaterEqual(summary.calibrated_hr_rest or 0, 54)

        # Planner must auto-calibrate hr_rest AND block hard workouts in week 0!
        ws, snap, notes = self.service.recalculate_plan(
            "runner_a", as_of=as_of, horizon_days=14, fetch_weather=False, sync_external_calendar=False, push_to_watch=False
        )
        max_after = self.db.get_athlete("runner_a")
        assert max_after
        self.assertGreaterEqual(max_after.hr_rest, 54)
        self.assertEqual(snap.wellness_band, "red")
        week0_sun = as_of + timedelta(days=(6 - as_of.weekday()))
        for w in ws:
            if w.scheduled_date <= week0_sun:
                self.assertIn(
                    w.workout_type,
                    ("RECOVERY_RUN", "ECONOMY_RUN", "EASY_RUN"),
                    f"Red autonomic recovery allowed non-easy workout {w.workout_type} in week 0!",
                )

    def test_biometric_illness_48h_rest_and_wide_apple_watch_pace_ranges(self) -> None:
        from engine.workouts import build_workout
        from models import WellnessDay

        as_of = date(2026, 12, 10)
        self._seed_history("runner_a", as_of - timedelta(days=2), weeks=5)
        for i in range(55, 2, -1):
            d = as_of - timedelta(days=i)
            self.db.upsert_wellness_day(
                WellnessDay(wellness_date=d, athlete_id="runner_a", resting_hr=56.0, hrv_ms=46.0, hrv_type="SDNN", sleep_secs=26500, respiration_rpm=10.8)
            )
        for i in range(2, -1, -1):
            d = as_of - timedelta(days=i)
            self.db.upsert_wellness_day(
                WellnessDay(wellness_date=d, athlete_id="runner_a", resting_hr=66.0, hrv_ms=30.0, hrv_type="SDNN", sleep_secs=19000, respiration_rpm=13.0)
            )
        ws, snap, _ = self.service.recalculate_plan(
            "runner_a", as_of=as_of, horizon_days=14, fetch_weather=False, sync_external_calendar=False, push_to_watch=False
        )
        self.assertTrue((snap.wellness_summary or {}).get("illness_warning"))
        sched_dates = {w.scheduled_date for w in ws}
        self.assertNotIn(as_of, sched_dates)
        self.assertNotIn(as_of + timedelta(days=1), sched_dates)

        # Hard constraint: Easy & Long Run pace ranges MUST stay wide (~22-35s/km at 0.66-0.72 VDOT) for Apple Watch comfort!
        max_a = self.db.get_athlete("runner_a")
        assert max_a
        self.assertEqual(max_a.preferences.intensity_mode, "pace")
        w_easy = build_workout(max_a, as_of + timedelta(days=3), "EASY_RUN", 35, "build", "Test")
        main_step = next(s for s in w_easy.steps if s.step_type == "active")
        self.assertEqual(main_step.target_type, "pace")
        assert main_step.pace_slow_sec and main_step.pace_fast_sec
        pace_width = main_step.pace_slow_sec - main_step.pace_fast_sec
        self.assertGreaterEqual(pace_width, 22, f"Easy pace range narrowed to {pace_width}s/km (<22s violates Apple Watch guardrail!)")

    def test_engine_v7_wellness_vdot_loads_twin_optimizer_and_workouts(self) -> None:
        """Comprehensive regression test for RunCoach Engine v7.0 scientific upgrades."""
        from copy import deepcopy
        from engine.audit import run_sanity_checks
        from engine.calibration import _heat_speed_correction, calibrate_athlete_from_activities, predict_race_times
        from engine.digital_twin import fit_digital_twin
        from engine.metrics import compute_activity_loads, compute_fitness_snapshot
        from engine.planner import generate_adaptive_plan
        from engine.stream_metrics import compute_submax_hrr60
        from engine.wellness import analyze_wellness
        from engine.workouts import build_workout
        from models import Athlete, ReadinessCheckin, SportBreak, WellnessDay

        # 1. Wellness v7: non-sleep RHR spike rejected + rhr_2d_delta recovery day is GREEN (no phantom RED!)
        as_of = date(2026, 12, 15)
        w_days = [
            WellnessDay(
                wellness_date=as_of - timedelta(days=i),
                athlete_id="runner_b",
                resting_hr=58.0 + ((i % 3) - 1),
                hrv_ms=44.0 + ((i % 4) - 1.5),
                hrv_type="rMSSD",
                sleep_secs=int(7.5 * 3600),
                respiration_rpm=13.0,
            )
            for i in range(45, 1, -1)
        ]
        # Yesterday: watch worn only pre-run -> fake daytime RHR 101 bpm, NO sleep!
        w_days.append(WellnessDay(wellness_date=as_of - timedelta(days=1), athlete_id="runner_b", resting_hr=101.0, sleep_secs=None))
        # Today: healthy recovery day RHR 59 bpm with sleep
        w_days.append(WellnessDay(wellness_date=as_of, athlete_id="runner_b", resting_hr=59.0, hrv_ms=45.0, hrv_type="rMSSD", sleep_secs=int(7.6 * 3600)))
        ws_evi = analyze_wellness(w_days, as_of)
        self.assertEqual(ws_evi.status_band, "green")
        self.assertLess(ws_evi.rhr_sd_60d or 99.0, 5.0)
        self.assertIsNotNone(ws_evi.hrv_cv_7d_pct)

        # 1b. Wellness v7: single-night alcohol (+1.5 rpm, 1d RHR +7) is NOT 48h illness, whereas extreme fever (+2.8 rpm) IS!
        w_alc = [
            WellnessDay(
                wellness_date=as_of - timedelta(days=i), athlete_id="runner_a",
                resting_hr=57.0, hrv_ms=45.0, hrv_type="SDNN", sleep_secs=26000, respiration_rpm=11.0 + (i % 2) * 0.2
            )
            for i in range(40, 0, -1)
        ] + [
            WellnessDay(wellness_date=as_of, athlete_id="runner_a", resting_hr=64.0, hrv_ms=44.0, hrv_type="SDNN", sleep_secs=23000, respiration_rpm=12.6)
        ]
        self.assertFalse(analyze_wellness(w_alc, as_of).illness_warning)
        w_fev = w_alc[:-1] + [
            WellnessDay(wellness_date=as_of, athlete_id="runner_a", resting_hr=69.0, hrv_ms=34.0, hrv_type="SDNN", sleep_secs=21000, respiration_rpm=14.0)
        ]
        self.assertTrue(analyze_wellness(w_fev, as_of).illness_warning)

        # 2. Wellness double-counting eliminated: synthetic Auto wellness sync check-in ignored when live wellness active
        max_a = deepcopy(self.db.get_athlete("runner_a"))
        assert max_a
        auto_ci = ReadinessCheckin(
            checkin_date=as_of, athlete_id="runner_a", energy=4, soreness=0, sleep_quality=2,
            sick=False, resting_hr=63, note="Auto wellness sync (Intervals.icu)",
        )
        snap_no_dbl = compute_fitness_snapshot(max_a, [], as_of, latest_readiness=auto_ci, wellness_summary=ws_evi)
        self.assertGreaterEqual(snap_no_dbl.readiness_score, 0.80)

        # 3. HRR60 rejects 1 km steady auto-laps when velocities show no recovery slowdown
        ts_h = [float(i) for i in range(600)]
        hr_steady = [155.0] * 300 + [153.0] * 300
        v_steady = [2.5] * 600
        laps = [{"start_index": 0, "end_index": 300, "elapsed_time": 300}, {"start_index": 300, "end_index": 600, "elapsed_time": 300}]
        self.assertEqual(compute_submax_hrr60(ts_h, hr_steady, laps, velocities=v_steady), {})

        # 4. Dewpoint + VDOT heat correction & continuous durability race predictor
        h_cool = _heat_speed_correction({"average_weather_temp": 14.0}, vdot=32.0)
        h_warm_dry = _heat_speed_correction({"average_weather_temp": 24.0, "average_weather_dewpoint": 10.0}, vdot=32.0)
        h_warm_hum = _heat_speed_correction({"average_weather_temp": 24.0, "average_weather_dewpoint": 20.0}, vdot=32.0)
        self.assertEqual(h_cool, 1.0)
        self.assertGreater(h_warm_hum, h_warm_dry)
        _, _, hm_low_d = predict_race_times(38.0, weekly_km_avg=20.0, longest_km_recent=10.0, durability_index=0.65)
        _, _, hm_high_d = predict_race_times(38.0, weekly_km_avg=20.0, longest_km_recent=10.0, durability_index=0.95)
        self.assertLess(hm_high_d, hm_low_d)

        # 5. Metabolic rTSS (p=3.2) harmonizes Easy load (~52/hr) & WeightTraining has 0 running mech_load + 24h flag
        easy_act = Activity(
            activity_id="v7-easy", athlete_id="runner_a", source="test", external_id="v7e",
            start_time=datetime(2026, 12, 14, 18, 0), sport_type="Run",
            distance_m=9500.0, moving_time_sec=3600, elapsed_time_sec=3600, avg_hr=142.0, avg_cadence=165.0,
        )
        max_a.vdot = 39.4
        compute_activity_loads(easy_act, max_a)
        self.assertGreaterEqual(easy_act.rtss, 44.0)
        self.assertLessEqual(easy_act.rtss, 60.0)
        for stype in ("WeightTraining", "TraditionalStrengthTraining", "FunctionalStrengthTraining", "Workout"):
            wt_act = Activity(
                activity_id=f"v7-{stype}", athlete_id="runner_a", source="test", external_id=f"v7w-{stype}",
                start_time=datetime(2026, 12, 15, 10, 0), sport_type=stype,
                distance_m=0.0, moving_time_sec=3600, elapsed_time_sec=3600, avg_hr=135.0,
            )
            compute_activity_loads(wt_act, max_a)
            self.assertEqual(wt_act.trimp, 0.0)
            self.assertEqual(wt_act.mech_load, 0.0)
            self.assertEqual(wt_act.training_load, 0.0)
        snap_base = compute_fitness_snapshot(max_a, [easy_act], as_of)
        snap_wt = compute_fitness_snapshot(max_a, [easy_act, wt_act], as_of)
        self.assertFalse(snap_wt.recent_strength_24h)
        self.assertEqual(snap_base.ctl, snap_wt.ctl)
        self.assertEqual(snap_base.atl, snap_wt.atl)

        # 6. Digital Twin v7: Foster external-intensity RPE prevents false +9% tolerance inflation on easy runs
        rpe_acts = [
            Activity(
                activity_id=f"rpe-{i}", athlete_id="runner_b", source="intervals", external_id=f"rpe-{i}",
                start_time=datetime(2026, 12, 1 + i * 3, 10, 0), sport_type="Run",
                distance_m=1500.0, moving_time_sec=620, elapsed_time_sec=620,
                avg_hr=150.0, perceived_effort=2,
            )
            for i in range(5)
        ]
        evi_a = deepcopy(self.db.get_athlete("runner_b"))
        assert evi_a
        for ra in rpe_acts:
            compute_activity_loads(ra, evi_a)
        dt_evi = fit_digital_twin(evi_a, rpe_acts, as_of)
        self.assertLessEqual(dt_evi.tolerance_factor, 1.04)

        # 7. Explicit LONG_RUN (100% Easy, NO silent Steady Finish!) vs LONG_RUN_STEADY + wide WU/CD bands
        w_lr = build_workout(max_a, as_of, "LONG_RUN", 75, "build", "Pure easy long run")
        self.assertEqual(w_lr.intensity_bucket, "easy")
        self.assertFalse(any("steady finish" in s.label.lower() for s in w_lr.steps))
        wu_step = next(s for s in w_lr.steps if s.step_type == "warmup")
        cd_step = next(s for s in w_lr.steps if s.step_type == "cooldown")
        assert wu_step.pace_slow_sec and wu_step.pace_fast_sec and cd_step.pace_slow_sec and cd_step.pace_fast_sec
        self.assertGreaterEqual(wu_step.pace_slow_sec - wu_step.pace_fast_sec, 30)
        self.assertGreaterEqual(cd_step.pace_slow_sec - cd_step.pace_fast_sec, 32)
        w_lrs = build_workout(max_a, as_of, "LONG_RUN_STEADY", 75, "build", "Explicit steady finish")
        self.assertEqual(w_lrs.intensity_bucket, "moderate")
        self.assertTrue(any("steady finish" in s.label.lower() for s in w_lrs.steps))

        # 8. RED wellness protects across Monday week boundary (Friday fever -> Wed next week still easy!)
        fri_fev = date(2026, 10, 2)  # Friday!
        w_oct = [
            WellnessDay(wellness_date=fri_fev - timedelta(days=i), athlete_id="runner_a", resting_hr=57.0, hrv_ms=45.0, hrv_type="SDNN", sleep_secs=26000, respiration_rpm=10.8)
            for i in range(40, 0, -1)
        ] + [
            WellnessDay(wellness_date=fri_fev, athlete_id="runner_a", resting_hr=70.0, hrv_ms=30.0, hrv_type="SDNN", sleep_secs=20000, respiration_rpm=14.2)
        ]
        max_fev = deepcopy(max_a)
        max_fev.preferences.preferred_days = ["wed", "sat"]
        max_fev.preferences.external_sport.enabled = False
        hist_oct = [
            Activity(
                activity_id=f"ho-{k}", athlete_id="runner_a", source="test", external_id=f"ho-{k}",
                start_time=datetime.combine(fri_fev - timedelta(days=3 + k * 4), datetime.min.time().replace(hour=18)),
                sport_type="Run", distance_m=7000.0, moving_time_sec=2600, elapsed_time_sec=2600, avg_hr=142.0,
            )
            for k in range(6)
        ]
        ws_fev, _, _ = generate_adaptive_plan(max_fev, hist_oct, as_of=fri_fev, horizon_days=14, wellness_days=w_oct)
        for w in ws_fev:
            if (w.scheduled_date - fri_fev).days <= 5:
                self.assertIn(w.workout_type, ("RECOVERY_RUN", "ECONOMY_RUN", "EASY_RUN", "LONG_RUN"))

        # 9. Joint-run awareness: faster partner gets Easy on shared date so quality moves to solo day
        sat_j = date(2026, 12, 26)
        max_j = deepcopy(max_a)
        max_j.preferences.preferred_days = ["wed", "sat"]
        max_j.preferences.external_sport.enabled = False
        hist_j = [
            Activity(
                activity_id=f"hj-{k}", athlete_id="runner_a", source="test", external_id=f"hj-{k}",
                start_time=datetime.combine(date(2026, 12, 20) - timedelta(days=k * 4), datetime.min.time().replace(hour=18)),
                sport_type="Run", distance_m=7500.0, moving_time_sec=2700, elapsed_time_sec=2700, avg_hr=142.0,
            )
            for k in range(6)
        ]
        ws_j, snap_j, _ = generate_adaptive_plan(
            max_j, hist_j, as_of=date(2026, 12, 22), horizon_days=14,
            joint_run_dates={sat_j}, joint_is_faster=True,
        )
        w_sat_j = next((w for w in ws_j if w.scheduled_date == sat_j), None)
        if w_sat_j is not None:
            self.assertIn(w_sat_j.workout_type, ("EASY_RUN", "LONG_RUN", "STRIDES_EASY", "ECONOMY_RUN"))
        # Audit uses Time-in-Zone (<=24% above Z2), zero false INTENSITY_BALANCE on balanced 2x/wk plan!
        findings = run_sanity_checks(max_j, ws_j, snap_j)
        self.assertFalse(any(f.code == "INTENSITY_BALANCE" for f in findings))

        # 10. Strict idempotency of VDOT & Auto-LTHR (WU/CD threshold runs must NEVER drift LTHR down!)
        evi_idem = Athlete(
            athlete_id="evi_idem", name="EviIdem", sex="female",
            watch_platform="garmin", watch_model="FR165",
            hr_max=192, hr_rest=56, lthr=171, vdot=32.0,
        )
        idem_acts = [
            Activity(
                activity_id=f"ie-{k}", athlete_id="evi_idem", source="intervals", external_id=f"ie-{k}",
                start_time=datetime(2026, 12, 1 + k * 4, 11, 0), sport_type="Run",
                distance_m=6200.0, moving_time_sec=2650, elapsed_time_sec=2650,
                avg_hr=152.0, max_hr=168.0, elevation_gain_m=10.0, avg_cadence=168.0,
                name="Easy Duurloop",
            )
            for k in range(3)
        ] + [
            Activity(
                activity_id="it-1", athlete_id="evi_idem", source="intervals", external_id="it-1",
                start_time=datetime(2026, 12, 6, 11, 0), sport_type="Run",
                distance_m=7700.0, moving_time_sec=3120, elapsed_time_sec=3120,
                avg_hr=166.0, max_hr=184.0, elevation_gain_m=15.0, avg_cadence=170.0,
                name="W272S Threshold",
            ),
            Activity(
                activity_id="it-2", athlete_id="evi_idem", source="intervals", external_id="it-2",
                start_time=datetime(2026, 11, 29, 11, 0), sport_type="Run",
                distance_m=7200.0, moving_time_sec=2820, elapsed_time_sec=2820,
                avg_hr=166.0, max_hr=183.0, elevation_gain_m=12.0, avg_cadence=170.0,
                name="W268T Threshold",
            ),
        ]
        snaps_idem = []
        for _ in range(3):
            calibrate_athlete_from_activities(evi_idem, idem_acts, as_of=date(2026, 12, 22))
            snaps_idem.append((evi_idem.vdot, evi_idem.lthr))
        self.assertEqual(snaps_idem[0], snaps_idem[1])
        self.assertEqual(snaps_idem[1], snaps_idem[2])
        self.assertEqual(evi_idem.lthr, 171)

    def test_handoff_20261212_vdot_guard_and_joint_idempotency(self) -> None:
        from engine.calibration import calibrate_athlete_from_activities, compute_hr_zones
        from engine.joint_run import align_joint_workout_pair
        from engine.workouts import build_workout

        evi = self.db.get_athlete("runner_b")
        max_a = self.db.get_athlete("runner_a")
        assert evi and max_a
        evi.vdot = 31.4
        max_a.vdot = 39.5

        # 1. Submax HRR VDOT (~32) must NOT be dragged down by a non-maximal peak_6min_mps (~27 VDOT)
        as_of = date(2026, 12, 12)
        acts: list[Activity] = []
        for i in range(4):
            d = as_of - timedelta(days=3 + i * 4)
            acts.append(
                Activity(
                    activity_id=f"submax-{i}",
                    athlete_id="runner_b",
                    source="intervals",
                    external_id=f"iv-sm-{i}",
                    start_time=datetime.combine(d, datetime.min.time().replace(hour=18)),
                    sport_type="Run",
                    distance_m=4800.0,
                    moving_time_sec=2100,
                    elapsed_time_sec=2100,
                    avg_hr=148.0,
                    max_hr=160.0,
                    name=f"Easy {i}",
                    raw_json={"peak_6min_mps": 2.75 if i == 0 else None},
                )
            )
        old_vdot = evi.vdot
        evi.vdot_updated_at = None
        calibrate_athlete_from_activities(evi, acts, as_of=as_of)
        self.assertGreaterEqual(evi.vdot, old_vdot - 0.5, f"Non-maximal peak_6min dragged VDOT down to {evi.vdot}")

        # 2. Joint run alignment: idempotent '(samen met ...)' label & slower runner keeps own Z2 HR bounds
        sat = date(2026, 12, 19)
        w_max = build_workout(max_a, sat, "EASY_RUN", 50, "build", "Max easy")
        w_evi = build_workout(evi, sat, "EASY_RUN", 40, "base", "Evi easy")
        z2_lo, z2_hi = compute_hr_zones(evi).bounds(2)

        w_max_1, w_evi_1 = align_joint_workout_pair(max_a, w_max, evi, w_evi)
        w_max_2, w_evi_2 = align_joint_workout_pair(max_a, w_max_1, evi, w_evi_1)

        self.assertEqual(w_evi_2.steps[0].label.lower().count("samen met runner a"), 1)
        self.assertEqual(w_max_2.steps[0].label.lower().count("samen met runner b"), 1)
        evi_main = next(s for s in w_evi_2.steps if s.step_type == "active")
        self.assertEqual(evi_main.hr_low, z2_lo)
        self.assertEqual(evi_main.hr_high, z2_hi)

    def test_intra_run_steady_state_stream_extraction_and_vdot_calibration(self) -> None:
        from engine.calibration import estimate_vdot_from_submax_run
        from integrations.intervals_icu import analyze_run_streams

        evi = self.db.get_athlete("runner_b")
        assert evi
        evi.hr_rest = 56
        evi.hr_max = 192

        # 1. Easy run: 5m slow warmup (1.9 m/s, HR 130) + 25m steady Z2 (2.38 m/s = 7:00/km, HR 146) + 5m cooldown (1.9 m/s, HR 134)
        times_e = [float(t) for t in range(2100)]
        vels_e = [1.90] * 300 + [2.38] * 1500 + [1.90] * 300
        hrs_e = [130.0] * 300 + [146.0] * 1500 + [134.0] * 300
        sm_e = analyze_run_streams(times_e, vels_e, hrs_e)
        self.assertIn("steady_mps", sm_e)
        self.assertAlmostEqual(sm_e["steady_mps"], 2.38, delta=0.05)
        self.assertAlmostEqual(sm_e["steady_hr"], 146.0, delta=1.5)

        # 2. Structured Threshold workout: 5m WU + 3x(6m @ 2.74 m/s = 6:05/km HR 168 + 2m walk @ 1.2 m/s HR 135) + 5m CD
        vels_t = [1.90] * 300 + ([2.74] * 360 + [1.20] * 120) * 3 + [1.90] * 300
        hrs_t = [132.0] * 300 + ([168.0] * 360 + [135.0] * 120) * 3 + [138.0] * 300
        times_t = [float(t) for t in range(len(vels_t))]
        sm_t = analyze_run_streams(times_t, vels_t, hrs_t)
        self.assertIn("steady5_mps", sm_t)
        self.assertAlmostEqual(sm_t["steady5_mps"], 2.74, delta=0.05)
        self.assertAlmostEqual(sm_t["steady5_hr"], 168.0, delta=1.5)

        # Whole-run average is dragged down by walk rests (2.25 m/s @ 155 bpm), whereas stream block yields true ~34+ VDOT
        act_t_with_stream = Activity(
            activity_id="thr-stream", athlete_id="runner_b", source="intervals", external_id="ts1",
            start_time=datetime(2026, 12, 6, 10, 0), sport_type="Run",
            distance_m=sum(vels_t), moving_time_sec=len(vels_t), elapsed_time_sec=len(vels_t),
            avg_hr=sum(hrs_t) / len(hrs_t), name="Utrecht - W272S Threshold", raw_json=sm_t,
        )
        v_stream = estimate_vdot_from_submax_run(act_t_with_stream, evi)
        assert v_stream is not None
        self.assertGreaterEqual(v_stream, 33.0, f"Expected stream-based Threshold VDOT >= 33.0, got {v_stream}")

        # Without streams, a 'Threshold' workout must be skipped by whole-run fallback so it cannot drag VDOT down
        act_t_no_stream = Activity(
            activity_id="thr-nostream", athlete_id="runner_b", source="strava_archive", external_id="ts2",
            start_time=datetime(2026, 12, 6, 10, 0), sport_type="Run",
            distance_m=sum(vels_t), moving_time_sec=len(vels_t), elapsed_time_sec=len(vels_t),
            avg_hr=sum(hrs_t) / len(hrs_t), name="Utrecht - W272S Threshold", raw_json={},
        )
        self.assertIsNone(estimate_vdot_from_submax_run(act_t_no_stream, evi))

    def test_joint_run_day_alignment_both_directions_and_service_sync(self) -> None:
        from engine.joint_run import align_joint_workout_pair
        from engine.workouts import build_workout

        max_a = self.db.get_athlete("runner_a")
        evi_a = self.db.get_athlete("runner_b")
        assert max_a and evi_a
        max_a.vdot = 40.0
        evi_a.vdot = 32.5
        self.db.upsert_athlete(max_a)
        self.db.upsert_athlete(evi_a)

        sat = date(2026, 12, 12)
        # 1. Case A: Max's plan is longer (60m) than Evi's (38m)
        w_max_raw = build_workout(max_a, sat, "LONG_RUN", 60, "build", "Max long")
        w_evi_raw = build_workout(evi_a, sat, "EASY_RUN", 38, "base", "Evi easy")
        w_max_j, w_evi_j = align_joint_workout_pair(max_a, w_max_raw, evi_a, w_evi_raw)

        # Shared prefix steps (WU + main block; Max skips Evi's cooldown to continue directly into his solo block!)
        self.assertEqual(len(w_evi_j.steps), 3)
        self.assertEqual(len(w_max_j.steps), 4)  # shared WU + shared main + solo active + solo cooldown
        for i in range(2):
            self.assertEqual(w_max_j.steps[i].duration_sec, w_evi_j.steps[i].duration_sec)
            self.assertEqual(w_max_j.steps[i].pace_fast_sec, w_evi_j.steps[i].pace_fast_sec)
            self.assertEqual(w_max_j.steps[i].pace_slow_sec, w_evi_j.steps[i].pace_slow_sec)
        # Max's total duration is load-compensated (>=60m, <=74m) with solo continuation at Max's own faster pace
        self.assertGreaterEqual(w_max_j.total_duration_sec, 60 * 60)
        self.assertLessEqual(w_max_j.total_duration_sec, 74 * 60)
        self.assertEqual(w_evi_j.total_duration_sec, 38 * 60)
        self.assertLess(w_max_j.steps[2].pace_slow_sec or 999, w_evi_j.steps[1].pace_slow_sec or 0)
        self.assertEqual(w_max_j.steps[-1].step_type, "cooldown")
        self.assertIn("solo", w_max_j.title.lower())
        self.assertNotIn("solo", w_evi_j.title.lower())

        # 1a. Quality solo continuation: when Max had SUB_THRESHOLD_CRUISE, solo block stays Sub-Threshold quality!
        w_max_subt = build_workout(max_a, sat, "SUB_THRESHOLD_CRUISE", 44, "build", "Max Sub-T")
        w_max_subt_j, _ = align_joint_workout_pair(max_a, w_max_subt, evi_a, w_evi_raw)
        self.assertEqual(w_max_subt_j.workout_type, "SUB_THRESHOLD_CRUISE")
        self.assertIn("Sub-Threshold", w_max_subt_j.steps[2].label)

        # 1b. Load compensation when durations are close (Max 43m vs Evi 39m):
        #     Because Max runs slower at Evi's pace (~70-75% load/min), he gets a load-compensated solo extension!
        w_max_43 = build_workout(max_a, sat, "EASY_RUN", 43, "build", "Max easy 43")
        w_evi_39 = build_workout(evi_a, sat, "EASY_RUN", 39, "base", "Evi easy 39")
        w_max_c, w_evi_c = align_joint_workout_pair(max_a, w_max_43, evi_a, w_evi_39)
        self.assertEqual(w_evi_c.total_duration_sec, 39 * 60)
        self.assertGreaterEqual(w_max_c.total_duration_sec, 48 * 60)
        self.assertIn("solo", w_max_c.title.lower())
        # Respects explicit max_minutes ceiling when set
        w_max_cap, _ = align_joint_workout_pair(max_a, w_max_43, evi_a, w_evi_39, max_minutes_a=45)
        self.assertLessEqual(w_max_cap.total_duration_sec, 45 * 60)

        # 1c. Slower runner (Evi) has a structured interval workout (SUB_THRESHOLD_CRUISE 4x6m):
        #     Her intervals MUST be preserved 1-to-1 for BOTH Evi and Max (never downgraded to easy jog!)
        mon = date(2026, 12, 14)
        w_evi_int = build_workout(evi_a, mon, "SUB_THRESHOLD_CRUISE", 44, "base", "Evi Sub-T")
        w_max_easy = build_workout(max_a, mon, "EASY_RUN", 40, "build", "Max easy")
        w_max_int_j, w_evi_int_j = align_joint_workout_pair(max_a, w_max_easy, evi_a, w_evi_int)
        # Evi keeps her exact repeat interval block & intensity_bucket
        evi_rep = next((s for s in w_evi_int_j.steps if s.substeps), None)
        max_rep = next((s for s in w_max_int_j.steps if s.substeps), None)
        self.assertIsNotNone(evi_rep, "Evi's interval repeat block was lost on Joint Run day!")
        self.assertIsNotNone(max_rep, "Max did not receive Evi's shared interval repeat block!")
        assert evi_rep and max_rep
        self.assertEqual(evi_rep.repeat, max_rep.repeat)
        self.assertEqual(evi_rep.substeps[0].duration_sec, max_rep.substeps[0].duration_sec)
        self.assertEqual(evi_rep.substeps[0].pace_fast_sec, max_rep.substeps[0].pace_fast_sec)
        self.assertEqual(evi_rep.substeps[0].pace_slow_sec, max_rep.substeps[0].pace_slow_sec)
        self.assertEqual(w_evi_int_j.intensity_bucket, "moderate")
        self.assertIn("Sub-Threshold", w_evi_int_j.title)
        self.assertIn("Sub-Threshold", w_max_int_j.title)

        # 2. Case B (symmetric!): Evi's plan is longer (52m) than Max's (32m)
        w_max_short = build_workout(max_a, sat, "EASY_RUN", 32, "build", "Max short")
        w_evi_long = build_workout(evi_a, sat, "LONG_RUN", 52, "base", "Evi long")
        w_max_j2, w_evi_j2 = align_joint_workout_pair(max_a, w_max_short, evi_a, w_evi_long)
        self.assertGreaterEqual(len(w_evi_j2.steps), 4)
        for i in range(3):
            self.assertEqual(w_max_j2.steps[i].duration_sec, w_evi_j2.steps[i].duration_sec)
            self.assertEqual(w_max_j2.steps[i].pace_fast_sec, w_evi_j2.steps[i].pace_fast_sec)
            self.assertEqual(w_max_j2.steps[i].pace_slow_sec, w_evi_j2.steps[i].pace_slow_sec)
        self.assertEqual(w_evi_j2.total_duration_sec, 52 * 60)
        self.assertIn("solo", w_evi_j2.title.lower())

        # 3. Full service flow: enable joint run on Saturday -> both athletes synced -> disable -> restored!
        as_of = date(2026, 12, 11)
        self._seed_history("runner_a", as_of - timedelta(days=2), weeks=5)
        self._seed_history("runner_b", as_of - timedelta(days=2), weeks=5)
        wm, we = self.service.set_joint_run_day("runner_a", "runner_b", sat, enabled=True, as_of=as_of, push_to_watch=False)
        self.assertIsNotNone(wm)
        self.assertIsNotNone(we)
        assert wm and we
        self.assertIn("Samenloop met Runner B", wm.title)
        self.assertIn("Samenloop met Runner A", we.title)
        self.assertEqual(self.db.get_joint_partner_for_date("runner_a", sat), "runner_b")
        self.assertEqual(self.db.get_joint_partner_for_date("runner_b", sat), "runner_a")
        # Shared WU + main block match 1-to-1 (faster runner skips partner's cooldown when continuing solo)
        shared_check_n = min(len(wm.steps), len(we.steps)) - 1
        for i in range(max(1, shared_check_n)):
            self.assertEqual(wm.steps[i].duration_sec, we.steps[i].duration_sec)
            self.assertEqual(wm.steps[i].pace_fast_sec, we.steps[i].pace_fast_sec)
            self.assertEqual(wm.steps[i].pace_slow_sec, we.steps[i].pace_slow_sec)

        # Disable joint run day cleanly removes marker
        self.service.set_joint_run_day("runner_a", "runner_b", sat, enabled=False, as_of=as_of, push_to_watch=False)
        self.assertIsNone(self.db.get_joint_partner_for_date("runner_a", sat))

    def test_stream_physiology_trimp_ngp_and_step_adherence(self) -> None:
        from engine.adherence import compute_workout_adherence
        from engine.metrics import compute_activity_loads
        from engine.stream_metrics import compute_stream_physiology, evaluate_workout_step_execution
        from engine.workouts import build_workout
        from integrations.intervals_icu import analyze_run_streams
        from web.components import render_stream_breakdown

        today = date(2026, 12, 16)
        max_a = self.db.get_athlete("runner_a")
        assert max_a
        max_a.vdot = 39.0
        self.db.upsert_athlete(max_a)

        # 1. Jensen's inequality: interval run (alternating fast/slow) MUST produce higher 30s Normalized Speed
        #    and higher second-by-second Banister TRIMP than a flat run with the exact same average speed & HR!
        ts = [float(i) for i in range(1800)]
        flat_v = [2.80] * 1800
        flat_hr = [155.0] * 1800
        int_v = ([3.40] * 300 + [2.20] * 300) * 3  # Same mean = 2.80 m/s
        int_hr = ([175.0] * 300 + [135.0] * 300) * 3  # Same mean = 155.0 bpm

        p_flat = compute_stream_physiology(ts, flat_v, flat_hr, max_a)
        p_int = compute_stream_physiology(ts, int_v, int_hr, max_a)
        self.assertGreater(p_int["norm_speed_mps"], p_flat["norm_speed_mps"] + 0.12)
        self.assertGreater(p_int["stream_trimp"], p_flat["stream_trimp"] + 5.0)
        self.assertIn("z2", p_flat["hr_zone_pct"])

        # Metrics integrates stream_trimp & norm_speed_mps into higher training_load
        a_flat = Activity(
            activity_id="sf1", athlete_id="runner_a", source="intervals", external_id="sf1",
            start_time=datetime(2026, 12, 16, 10, 0), sport_type="Run",
            distance_m=5040, moving_time_sec=1800, elapsed_time_sec=1800, avg_hr=155.0,
            raw_json=dict(p_flat),
        )
        a_int = Activity(
            activity_id="si1", athlete_id="runner_a", source="intervals", external_id="si1",
            start_time=datetime(2026, 12, 16, 10, 0), sport_type="Run",
            distance_m=5040, moving_time_sec=1800, elapsed_time_sec=1800, avg_hr=155.0,
            raw_json=dict(p_int),
        )
        compute_activity_loads(a_flat, max_a)
        compute_activity_loads(a_int, max_a)
        self.assertGreater(a_int.training_load, a_flat.training_load + 3.0)

        # 2. Step-by-step execution: well-executed Progression vs flat-jogged Progression
        w_prog = build_workout(max_a, today, "PROGRESSION_RUN", 28, "build", "test")
        # Build matching velocity stream for each planned step
        good_v: list[float] = []
        good_hr: list[float] = []
        for s in w_prog.steps:
            mid_p = ((s.pace_fast_sec or 370) + (s.pace_slow_sec or 390)) / 2.0
            spd = 1000.0 / mid_p
            hr_m = ((s.hr_low or 135) + (s.hr_high or 150)) / 2.0
            good_v.extend([spd] * s.duration_sec)
            good_hr.extend([hr_m] * s.duration_sec)
        t_prog = [float(i) for i in range(len(good_v))]

        sm_good = analyze_run_streams(t_prog, good_v, good_hr, athlete=max_a, planned_workout=w_prog)
        self.assertGreaterEqual(sm_good.get("step_adherence_pct", 0), 85.0)
        self.assertEqual(len(sm_good.get("step_execution", [])), len(w_prog.steps))

        # Flat-jogged version (way too fast during easy, way too slow during steady) with same total distance/time
        bad_v = [1000.0 / 350.0] * len(good_v)  # constant 5:50/km misses WU, Easy & Steady ranges
        sm_bad = evaluate_workout_step_execution(w_prog, t_prog, bad_v, good_hr)
        self.assertLess(sm_bad.get("step_adherence_pct", 100), 65.0)

        act_good = Activity(
            activity_id="pg-good", athlete_id="runner_a", source="intervals", external_id="pgg",
            start_time=datetime(2026, 12, 16, 12, 0), sport_type="Run",
            distance_m=w_prog.estimated_distance_m, moving_time_sec=w_prog.total_duration_sec,
            elapsed_time_sec=w_prog.total_duration_sec, avg_hr=148.0, raw_json=sm_good,
        )
        adh_good = compute_workout_adherence(w_prog, act_good, athlete=max_a)
        self.assertTrue(adh_good.has_star)
        self.assertGreaterEqual(adh_good.step_adherence_pct or 0, 85.0)

        # HTML breakdown renders cleanly
        html_sb = render_stream_breakdown(act_good, adh_good)
        self.assertIn("Stap-voor-stap uitvoering", html_sb)
        self.assertIn("Hartslag Tijd-in-Zone", html_sb)

        # 3. True Z3+ HR Time-in-Zone triggers Grey-Zone feedback on Easy Run
        w_easy = build_workout(max_a, today, "EASY_RUN", 35, "base", "test")
        act_gz = Activity(
            activity_id="gz-1", athlete_id="runner_a", source="intervals", external_id="gz1",
            start_time=datetime(2026, 12, 16, 12, 0), sport_type="Run",
            distance_m=w_easy.estimated_distance_m, moving_time_sec=w_easy.total_duration_sec,
            elapsed_time_sec=w_easy.total_duration_sec, avg_hr=145.0,
            raw_json={"hr_zone_pct": {"z1": 10.0, "z2": 55.0, "z3": 32.0, "z4": 3.0, "z5": 0.0}},
        )
        adh_gz = compute_workout_adherence(w_easy, act_gz, athlete=max_a)
        self.assertIn("35%", adh_gz.zone_discipline_note)
        self.assertIn("Grey-zone", adh_gz.zone_discipline_note)

        # 4. Raw 1 Hz distance stream + watch FIT laps must prevent velocity_smooth lag on 20s strides
        w_str = build_workout(max_a, today, "STRIDES_EASY", 20, "base", "test")
        from engine.stream_metrics import _flatten_planned_steps
        segs = _flatten_planned_steps(w_str.steps)
        t_s: list[float] = []
        d_s: list[float] = []
        v_raw_s: list[float] = []
        hr_s: list[float] = []
        laps_s: list[dict] = []
        cum_d = 0.0
        cur_t = 0
        for seg in segs:
            mid_p = ((seg["pace_fast_sec"] or 360) + (seg["pace_slow_sec"] or 380)) / 2.0
            spd = 1000.0 / mid_p
            st_idx = len(t_s)
            for k in range(seg["planned_sec"]):
                t_s.append(float(cur_t))
                d_s.append(cum_d)
                v_raw_s.append(spd)
                # Warmup ramps HR from 115 -> 145; rest stays at 150
                hr_s.append(115.0 + 30.0 * (k / max(1, seg["planned_sec"])) if seg["step_type"] == "warmup" else 150.0)
                cum_d += spd
                cur_t += 1
            laps_s.append({"start_index": st_idx, "end_index": len(t_s), "elapsed_time": seg["planned_sec"]})
        # Simulate heavy 15s lagged velocity_smooth (like Intervals.icu)
        v_lagged = [sum(v_raw_s[max(0, i - 15):i + 1]) / len(v_raw_s[max(0, i - 15):i + 1]) for i in range(len(v_raw_s))]
        res_dist = evaluate_workout_step_execution(w_str, t_s, v_lagged, hr_s, distances=d_s, watch_intervals=laps_s)
        stride_row = next(r for r in res_dist["step_execution"] if "stride" in r["label"].lower())
        wu_row = next(r for r in res_dist["step_execution"] if r["step_type"] == "warmup")
        # Exact stride pace within +-3s/km of target band despite lagged velocity_smooth!
        self.assertLessEqual(abs(stride_row["pace_delta_sec"]), 3)
        self.assertGreaterEqual(stride_row["in_target_pct"], 80.0)
        # Warmup HR reflects full ramp (~130 bpm), not skipping the first 60s (~135+ bpm)
        self.assertLess(wu_row["avg_hr"], 133.0)

        # 5. Minetti GAP + eccentric downhill + sparse Apple Watch 9 speed-controlled GCT fatigue drift
        from engine.stream_metrics import compute_biomech_and_grade, compute_submax_hrr60
        n_b = 2400  # 40 min run
        ts_b = [float(i) for i in range(n_b)]
        ds_b = [i * 2.6 for i in range(n_b)]
        vs_b = [2.6] * n_b
        alt_flat = [10.0 + (0.2 if (i % 10) < 5 else 0.0) for i in range(n_b)]  # tiny barometer jitter
        alt_hill = [min(i, n_b - i) * 2.6 * 0.06 for i in range(n_b)]  # +6% up then -6% down
        # Sparse Apple Watch 9 sampling (~1 sample every 5s) with +7% GCT fatigue drift in 2nd half
        gct_sparse = [
            (265.0 if i < 1350 else 284.0) if (i % 5 == 0) else None
            for i in range(n_b)
        ]
        bg_flat = compute_biomech_and_grade(ts_b, vs_b, distances=ds_b, altitudes=alt_flat, stance_times=gct_sparse)
        bg_hill = compute_biomech_and_grade(ts_b, vs_b, distances=ds_b, altitudes=alt_hill, stance_times=[270.0] * n_b)
        self.assertEqual(bg_flat["eccentric_downhill_mult"], 1.0)
        self.assertGreater(bg_flat["gct_drift_pct"], 6.0)
        self.assertGreater(bg_hill["minetti_gap_mult"], 1.04)
        self.assertGreater(bg_hill["eccentric_downhill_mult"], 1.15)
        # Verify mech_load responds to real GCT fatigue drift & eccentric downhill
        a_base = Activity(
            activity_id="m0", athlete_id="runner_a", source="intervals", external_id="m0",
            start_time=datetime(2026, 12, 16, 10, 0), sport_type="Run",
            distance_m=6240, moving_time_sec=2400, elapsed_time_sec=2400, avg_hr=148.0, raw_json={},
        )
        a_fat = Activity(
            activity_id="m1", athlete_id="runner_a", source="intervals", external_id="m1",
            start_time=datetime(2026, 12, 16, 10, 0), sport_type="Run",
            distance_m=6240, moving_time_sec=2400, elapsed_time_sec=2400, avg_hr=148.0, raw_json=dict(bg_flat),
        )
        compute_activity_loads(a_base, max_a)
        compute_activity_loads(a_fat, max_a)
        self.assertGreater(a_fat.mech_load, a_base.mech_load + 1.5)
        # Passive Lamberts HRR60 test
        hr_int = [165.0] * 180 + [165.0 - 0.5 * k for k in range(60)]  # drops 30 bpm over 60s
        hrr = compute_submax_hrr60(
            [float(i) for i in range(240)],
            hr_int,
            [{"start_index": 0, "end_index": 180, "elapsed_time": 180}, {"start_index": 180, "end_index": 240, "elapsed_time": 60}],
        )
        self.assertGreater(hrr.get("hrr60_bpm", 0), 22.0)

    def test_week_lock_preserves_current_week_and_completed_joint_partner(self) -> None:
        sat = date(2026, 12, 12)  # Saturday of week Mon Dec 7 .. Sun Dec 13
        mon = date(2026, 12, 7)
        self._seed_history("runner_a", mon - timedelta(days=2), weeks=4)
        self._seed_history("runner_b", mon - timedelta(days=2), weeks=4)

        # 1. Set joint run on Saturday Dec 12 -> both get aligned workouts
        w_max_j, w_evi_j = self.service.set_joint_run_day("runner_a", "runner_b", sat, enabled=True, as_of=mon, push_to_watch=False)
        assert w_max_j and w_evi_j
        self.assertIn("Samenloop met Runner B", w_max_j.title)
        orig_max_title = w_max_j.title
        orig_max_dur = w_max_j.total_duration_sec

        # 2. Evi finishes & syncs 10 min earlier -> her Dec 12 workout becomes 'completed'
        self.db.update_workout_status("runner_b", sat, "completed")

        # 3. Automatic background sync (preserve_current_week=True) for Max on Saturday MUST NOT overwrite his joint workout!
        ws_auto, _, _ = self.service.recalculate_plan(
            "runner_a", as_of=sat, fetch_weather=False, sync_external_calendar=False, push_to_watch=False, preserve_current_week=True
        )
        w_max_after_auto = next((w for w in ws_auto if w.scheduled_date == sat), None)
        assert w_max_after_auto is not None
        self.assertEqual(w_max_after_auto.title, orig_max_title)
        self.assertEqual(w_max_after_auto.total_duration_sec, orig_max_dur)

        # 4. Even an explicit manual recalc (preserve_current_week=False) keeps joint alignment when partner is already 'completed'!
        ws_man, _, _ = self.service.recalculate_plan(
            "runner_a", as_of=sat, fetch_weather=False, sync_external_calendar=False, push_to_watch=False, preserve_current_week=False
        )
        w_max_after_man = next((w for w in ws_man if w.scheduled_date == sat), None)
        assert w_max_after_man is not None
        self.assertIn("Samenloop met Runner B", w_max_after_man.title)

    def test_wellness_v2_ewma_acute_sleep_and_alcohol_rebound(self) -> None:
        from engine.wellness import analyze_wellness
        from models import WellnessDay

        as_of = date(2026, 12, 10)
        base_days: list[WellnessDay] = []
        for i in range(60, 0, -1):
            d = as_of - timedelta(days=i)
            base_days.append(
                WellnessDay(
                    wellness_date=d,
                    athlete_id="runner_a",
                    resting_hr=57.0 + ((i % 3) - 1),
                    hrv_ms=45.0 + ((i % 5) - 2),
                    hrv_type="SDNN",
                    sleep_secs=int(7.4 * 3600),
                    respiration_rpm=11.0,
                )
            )

        # 1. Isolated single short night (4.8h) with normal HRV/RHR -> GREEN + acute_today_only, volume_multiplier == 1.0!
        days_short = list(base_days) + [
            WellnessDay(
                wellness_date=as_of,
                athlete_id="runner_a",
                resting_hr=57.0,
                hrv_ms=45.0,
                hrv_type="SDNN",
                sleep_secs=int(4.8 * 3600),
                respiration_rpm=11.0,
            )
        ]
        s_short = analyze_wellness(days_short, as_of)
        self.assertEqual(s_short.status_band, "green")
        self.assertTrue(s_short.acute_today_only)
        self.assertEqual(s_short.volume_multiplier, 1.0)
        self.assertTrue(s_short.high_intensity_allowed)

        # 2. Isolated 1-day post-alcohol RHR spike (+8 bpm, normal HRV & resp) -> GREEN + acute_today_only (NOT red!)
        days_alc = list(base_days) + [
            WellnessDay(
                wellness_date=as_of,
                athlete_id="runner_a",
                resting_hr=65.0,
                hrv_ms=46.0,
                hrv_type="SDNN",
                sleep_secs=int(6.5 * 3600),
                respiration_rpm=11.1,
            )
        ]
        s_alc = analyze_wellness(days_alc, as_of)
        self.assertEqual(s_alc.status_band, "green")
        self.assertTrue(s_alc.acute_today_only)
        self.assertEqual(s_alc.volume_multiplier, 1.0)

        # 3. Single extreme HRV sensor outlier (17 ms) 3 days ago followed by 2 normal nights (49 & 52 ms) -> REBOUNDED GREEN!
        days_outlier = list(base_days[:-3]) + [
            WellnessDay(wellness_date=as_of - timedelta(days=3), athlete_id="runner_a", resting_hr=57.0, hrv_ms=17.0, hrv_type="SDNN", sleep_secs=int(7.2 * 3600), respiration_rpm=11.0),
            WellnessDay(wellness_date=as_of - timedelta(days=2), athlete_id="runner_a", resting_hr=56.0, hrv_ms=49.0, hrv_type="SDNN", sleep_secs=int(7.8 * 3600), respiration_rpm=10.9),
            WellnessDay(wellness_date=as_of - timedelta(days=1), athlete_id="runner_a", resting_hr=55.0, hrv_ms=52.0, hrv_type="SDNN", sleep_secs=int(7.5 * 3600), respiration_rpm=10.8),
            WellnessDay(wellness_date=as_of, athlete_id="runner_a", resting_hr=56.0, hrv_ms=47.0, hrv_type="SDNN", sleep_secs=int(7.4 * 3600), respiration_rpm=10.9),
        ]
        s_out = analyze_wellness(days_outlier, as_of)
        self.assertEqual(s_out.status_band, "green")
        self.assertFalse(s_out.acute_today_only)

    def test_workout_adherence_scoring_and_matching(self) -> None:
        from datetime import datetime
        from engine.adherence import compute_workout_adherence, match_activities_to_planned
        from engine.workouts import build_workout
        from models import Activity

        max_a = self.db.get_athlete("runner_a")
        assert max_a
        run_day = date(2026, 11, 13)
        pw = build_workout(max_a, run_day, "LONG_RUN", 48, "build", "Test")

        # 1. Near-exact execution (~100%) -> green with star
        act_ok = Activity(
            activity_id="act-ok",
            athlete_id="runner_a",
            source="strava",
            external_id="1",
            start_time=datetime(2026, 11, 13, 15, 36),
            sport_type="Run",
            distance_m=pw.estimated_distance_m * 1.007,
            moving_time_sec=int(pw.total_duration_sec * 0.991),
            elapsed_time_sec=int(pw.total_duration_sec * 0.991),
            avg_hr=152.0,
            perceived_effort=7,
            name="Namiddagloop",
        )
        adh_ok = compute_workout_adherence(pw, act_ok)
        self.assertEqual(adh_ok.band, "green")
        self.assertTrue(adh_ok.has_star)
        self.assertAlmostEqual(adh_ok.duration_pct, 99.1, delta=0.5)
        self.assertAlmostEqual(adh_ok.distance_pct, 100.7, delta=0.5)

        # 2. Severe overrun (155% duration & distance) -> red, no star
        act_over = Activity(
            activity_id="act-over",
            athlete_id="runner_a",
            source="strava",
            external_id="2",
            start_time=datetime(2026, 11, 13, 15, 36),
            sport_type="Run",
            distance_m=pw.estimated_distance_m * 1.55,
            moving_time_sec=int(pw.total_duration_sec * 1.55),
            elapsed_time_sec=int(pw.total_duration_sec * 1.55),
            avg_hr=165.0,
        )
        adh_over = compute_workout_adherence(pw, act_over)
        self.assertEqual(adh_over.band, "red")
        self.assertFalse(adh_over.has_star)
        self.assertGreater(adh_over.adherence_pct, 140.0)

        # 3. Matching picks longest run on that date
        short_act = Activity(
            activity_id="act-short",
            athlete_id="runner_a",
            source="strava",
            external_id="3",
            start_time=datetime(2026, 11, 13, 15, 0),
            sport_type="Run",
            distance_m=500.0,
            moving_time_sec=200,
            elapsed_time_sec=200,
        )
        matched = match_activities_to_planned([short_act, act_ok], [pw])
        self.assertIn("act-ok", matched)
        self.assertNotIn("act-short", matched)
