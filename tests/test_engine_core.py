"""Modular RunCoach test suite: Engine Core, Periodization & Optimizer."""

from __future__ import annotations
from datetime import date, datetime, timedelta
from engine.audit import run_sanity_checks
from engine.calibration import compute_hr_zones, pace_zones_from_vdot, vdot_from_performance
from engine.metrics import compute_activity_loads
from engine.planner import determine_training_phase
from integrations.weather import compute_heat_pace_factor
from models import Activity
from tests.base import RunCoachTestCase

class EngineCoreTests(RunCoachTestCase):

    def test_acwr_overload_triggers_protective_downscaling(self) -> None:
        as_of = date(2026, 12, 10)
        self._seed_history("runner_b", as_of, weeks=4)
        for i in range(1, 4):
            d = as_of - timedelta(days=i)
            self.service.add_manual_activity(
                Activity(
                    activity_id=f"spike-{i}",
                    athlete_id="runner_b",
                    source="sim",
                    external_id=f"spike-{i}",
                    start_time=datetime(d.year, d.month, d.day, 18, 0),
                    sport_type="Run",
                    distance_m=16000,
                    moving_time_sec=92 * 60,
                    elapsed_time_sec=93 * 60,
                    avg_hr=178,
                    max_hr=190,
                    name="Overload run",
                )
            )
        workouts, snap, _ = self.service.recalculate_plan(
            "runner_b", as_of=as_of, fetch_weather=False, sync_external_calendar=False, push_to_watch=False
        )
        self.assertGreater(snap.acwr, 1.35)
        self.assertIn(snap.risk_band, ("orange", "red"))
        self.assertTrue(len(workouts) > 0)
        self.assertNotIn(workouts[0].workout_type, ("THRESHOLD_INTERVALS", "VO2MAX_INTERVALS"))

    def test_bosquet_exponential_taper_maintains_frequency_intensity_and_pre_race_rest(self) -> None:
        from models import Goal

        race_d = date(2027, 2, 21)  # Sunday
        as_of = race_d - timedelta(days=13)  # Monday of Taper Week -2 (2027-02-08)
        self._seed_history("runner_b", as_of - timedelta(days=1), weeks=6)
        evi = self.db.get_athlete("runner_b")
        assert evi
        evi.preferences.runs_per_week = 3
        evi.preferences.preferred_days = []
        evi.preferences.allow_intervals = True
        evi.preferences.goal = Goal(goal_type="half_marathon", race_date=race_d, race_name="Voorjaars HM")
        self.db.upsert_athlete(evi)

        ws, _, _ = self.service.recalculate_plan(
            "runner_b", as_of=as_of, horizon_days=14, fetch_weather=False, sync_external_calendar=False, push_to_watch=False
        )
        by_d = {w.scheduled_date: w for w in ws}
        self.assertIn(race_d, by_d)
        self.assertEqual(by_d[race_d].workout_type, "RACE")
        # 24h pre-race rest day protected
        self.assertNotIn(race_d - timedelta(days=1), by_d)

        wk_minus_2 = [w for w in ws if as_of <= w.scheduled_date <= as_of + timedelta(days=6)]
        wk_minus_1_prerace = [w for w in ws if as_of + timedelta(days=7) <= w.scheduled_date < race_d]
        self.assertEqual(len(wk_minus_2), 3)
        self.assertEqual(len(wk_minus_1_prerace), 2)
        vol_w2 = sum(w.total_duration_sec / 60.0 for w in wk_minus_2)
        vol_w1 = sum(w.total_duration_sec / 60.0 for w in wk_minus_1_prerace)
        self.assertLess(vol_w1, vol_w2 * 0.85, f"Expected exponential volume step-down Wk-2 ({vol_w2}m) -> Wk-1 ({vol_w1}m)")
        has_quality_touch = any(
            w.workout_type in ("SUB_THRESHOLD_CRUISE", "PROGRESSION_RUN", "THRESHOLD_INTERVALS")
            for w in wk_minus_2 + wk_minus_1_prerace
        )
        self.assertTrue(has_quality_touch, f"Expected Bosquet intensity tune-up in taper, got {[w.workout_type for w in ws]}")

    def test_concurrent_football_no_compound_decay_and_wed_fri_placement(self) -> None:
        from models import ExternalSportConfig, Goal

        start_d = date(2027, 2, 1)  # Monday
        self._seed_history("runner_a", start_d - timedelta(days=2), weeks=5)
        max_a = self.db.get_athlete("runner_a")
        assert max_a
        max_a.preferences.runs_per_week = 2
        max_a.preferences.preferred_days = []
        max_a.preferences.max_minutes_by_day = {"tue": 15, "thu": 15}
        max_a.preferences.goal = Goal(goal_type="half_marathon")
        max_a.preferences.external_sport = ExternalSportConfig(
            enabled=True, sport_name="Voetbal (Amateur)", match_weekday="sun", default_minutes=90
        )
        self.db.upsert_athlete(max_a)

        wk_totals: list[float] = []
        cur = start_d
        for wk in range(5):
            ws, _, _ = self.service.recalculate_plan(
                "runner_a", as_of=cur, horizon_days=21, fetch_weather=False, sync_external_calendar=False, push_to_watch=False
            )
            wk_end = cur + timedelta(days=6)
            this_wk = [w for w in ws if cur <= w.scheduled_date <= wk_end]
            self.assertEqual(len(this_wk), 2)
            for w in this_wk:
                # Must strictly avoid Sunday match (6), Monday MD+1 (0), and Saturday MD-1 (5)
                self.assertNotIn(
                    w.scheduled_date.weekday(),
                    (5, 6, 0),
                    f"Must avoid MD-1/MD/MD+1 around Sunday football, got {w.scheduled_date} ({w.workout_type})",
                )
                self.service.add_manual_activity(
                    Activity(
                        activity_id=f"fb-sim-{w.scheduled_date.isoformat()}",
                        athlete_id="runner_a",
                        source="sim",
                        external_id=f"fb-{w.scheduled_date.isoformat()}",
                        start_time=datetime.combine(w.scheduled_date, datetime.min.time().replace(hour=18)),
                        sport_type="Run",
                        distance_m=float(w.estimated_distance_m),
                        moving_time_sec=int(w.total_duration_sec),
                        elapsed_time_sec=int(w.total_duration_sec),
                        avg_hr=145.0,
                        max_hr=160.0,
                        name=w.title,
                    )
                )
            wk_totals.append(sum(w.total_duration_sec / 60.0 for w in this_wk))
            cur = wk_end + timedelta(days=1)

        # Verify no 0.86^n compound volume collapse across multi-week football blocks
        self.assertGreaterEqual(max(wk_totals[-2:]), wk_totals[0] * 0.95, f"Football volume decayed across weeks: {wk_totals}")

    def test_defaults_two_runs_per_week(self) -> None:
        evi = self.db.get_athlete("runner_b")
        max_a = self.db.get_athlete("runner_a")
        assert evi and max_a
        self.assertEqual(evi.preferences.runs_per_week, 2)
        self.assertEqual(max_a.preferences.runs_per_week, 2)
        self.assertEqual(evi.preferences.preferred_days, ["wed", "sun"])

    def test_detraining_and_heat_safety_and_audit_checks(self) -> None:
        from engine.planner import generate_adaptive_plan
        from models import WeatherDay

        as_of = date(2026, 12, 14)
        # Seed history ending 14 days ago -> detraining break
        self._seed_history("runner_b", as_of - timedelta(days=14), weeks=4)
        evi = self.db.get_athlete("runner_b")
        assert evi
        acts = self.db.list_activities("runner_b")

        hot = {
            as_of + timedelta(days=i): WeatherDay(
                as_of + timedelta(days=i), 29.0, 25.0, 75.0, 10.0, 0.0, 0, 1.06, "Hittewaarschuwing"
            )
            for i in range(14)
        }
        ws, snap, _ = generate_adaptive_plan(evi, acts, as_of, 14, weather_by_date=hot)
        self.assertTrue(len(ws) > 0)
        # First runs after 14-day break & in heatwave must be gentle (never assessment/hard!)
        self.assertIn(ws[0].workout_type, ("EASY_RUN", "ECONOMY_RUN", "RECOVERY_RUN"))
        for w in ws:
            self.assertNotIn(w.intensity_bucket, ("hard", "assessment"))

        findings = run_sanity_checks(evi, ws, snap)
        self.assertEqual(findings[0].severity, "ok")

    def test_earned_deload_gating_and_winterstop_transition_cap(self) -> None:
        """Literature-grounded deload gating (Mujika & Padilla 2000; Bell et al. 2023)
        and smooth football->Winterstop transition (Gabbett 2016; Nielsen 2025).
        """
        from engine.planner import generate_adaptive_plan
        from models import FitnessSnapshot, SportBreak

        max_a = self.db.get_athlete("runner_a")
        max_a.preferences.runs_per_week = 2
        max_a.preferences.goal.race_date = None
        # ISO week 52 of 2026 (2026-12-21..27) has iso_week % 4 == 0; target Thu 2026-12-24
        deload_thu = date(2026, 12, 24)

        def _mk_run(d: date, mins: float) -> Activity:
            return Activity(
                activity_id=f"r-{d.isoformat()}-{int(mins)}",
                athlete_id="runner_a",
                source="intervals",
                external_id=f"ext-{d.isoformat()}-{int(mins)}",
                start_time=datetime(d.year, d.month, d.day, 10, 0),
                sport_type="Run",
                distance_m=mins * 155.0,
                moving_time_sec=int(mins * 60),
                elapsed_time_sec=int(mins * 60),
                avg_hr=143.0,
                max_hr=158.0,
            )

        # 1. Micro-run (<18m) + 12-day gap must NOT earn a redundant deload
        acts_gapped = [
            _mk_run(date(2026, 11, 30), 62.0),
            _mk_run(date(2026, 12, 1), 10.0),   # <18m micro shakeout
            _mk_run(date(2026, 12, 12), 50.0),  # 12-day gap after 30-11
            _mk_run(date(2026, 12, 16), 28.0),
            _mk_run(date(2026, 12, 20), 50.0),
        ]
        ph_gap, _ = determine_training_phase(max_a, deload_thu, activities=acts_gapped)
        self.assertNotEqual(ph_gap, "deload")

        # 2. Continuous 3-week substantive build (>=18m, max gap <=10d) with fatigue DOES earn deload
        acts_steady = [
            _mk_run(date(2026, 12, 6), 52.0),
            _mk_run(date(2026, 12, 12), 40.0),
            _mk_run(date(2026, 12, 16), 20.0),  # 20m Strides counts (>=18m)
            _mk_run(date(2026, 12, 19), 59.0),
        ]
        snap_fatigued = FitnessSnapshot(
            snapshot_date=date(2026, 12, 20), ctl=8.0, atl=14.1, tsb=-8.1, acwr=1.20,
            weekly_minutes_7d=79.0, weekly_km_7d=11.1, prev_weekly_minutes_7d=40.0,
            monotony=0.9, strain=60.0, hard_days_last_7d=0, days_since_last_hard=14,
            days_since_last_run=1, efficiency_trend_pct=0.0, injury_risk=0.15,
            risk_band="green", readiness_score=0.80, vdot=32.0, recent_runs_count_28d=6,
            cv_acwr=1.20, mech_acwr=0.81,
        )
        ph_earned, mult_earned = determine_training_phase(
            max_a, deload_thu, activities=acts_steady, snap=snap_fatigued
        )
        self.assertEqual(ph_earned, "deload")
        self.assertAlmostEqual(mult_earned, 0.85)

        # 3. Same steady dates but objectively fresh/underloaded snapshot skips redundant deload
        snap_fresh = FitnessSnapshot(
            snapshot_date=date(2026, 12, 20), ctl=10.9, atl=7.1, tsb=2.9, acwr=0.51,
            weekly_minutes_7d=28.0, weekly_km_7d=4.5, prev_weekly_minutes_7d=50.0,
            monotony=0.5, strain=18.0, hard_days_last_7d=0, days_since_last_hard=14,
            days_since_last_run=4, efficiency_trend_pct=0.0, injury_risk=0.12,
            risk_band="green", readiness_score=0.88, vdot=38.4, recent_runs_count_28d=6,
            cv_acwr=0.51, mech_acwr=0.37,
        )
        ph_fresh, _ = determine_training_phase(
            max_a, deload_thu, activities=acts_steady, snap=snap_fresh
        )
        self.assertNotEqual(ph_fresh, "deload")

        # 4. Football -> Winterstop transition after an already match-free prior week & 1-run week
        # must anchor to chronic capacity (not collapse Sunday to ~35m)
        max_a.preferences.external_sport.enabled = True
        max_a.preferences.external_sport.match_weekday = "sun"
        max_a.preferences.external_sport.default_minutes = 90
        max_a.preferences.external_sport.breaks = [
            SportBreak("Winterstop", date(2026, 12, 21), date(2027, 1, 30))
        ]
        max_a.preferences.external_sport.date_overrides = {
            "2026-12-13": 0,
            "2026-12-20": 0,
        }
        acts_break = [
            _mk_run(date(2026, 11, 23), 48.0),
            _mk_run(date(2026, 11, 30), 62.0),
            _mk_run(date(2026, 12, 12), 50.0),
            _mk_run(date(2026, 12, 16), 28.0),
        ]
        plan_brk, _, _ = generate_adaptive_plan(
            athlete=max_a, activities=acts_break, as_of=date(2026, 12, 20), horizon_days=14
        )
        sun_w = next((w for w in plan_brk if w.scheduled_date == date(2026, 12, 20)), None)
        self.assertIsNotNone(sun_w)
        # Should plan a realistic ~45-58 min run (safe vs 62m 30d max), not collapse to 35m
        self.assertGreaterEqual(sun_w.total_duration_sec, 45 * 60)
        self.assertLessEqual(sun_w.total_duration_sec, 62 * 60)

    def test_engine_v2_dual_load_sub_threshold_and_predictions(self) -> None:
        from engine.calibration import predict_race_times
        from engine.workouts import build_workout

        as_of = date(2026, 12, 10)
        self._seed_history("runner_a", as_of, weeks=5)
        snap = self.service.get_snapshot("runner_a", as_of=as_of)
        self.assertGreater(snap.mech_ctl, 0)
        self.assertGreater(snap.pred_5k_sec, 900)
        self.assertGreater(snap.pred_10k_sec, snap.pred_5k_sec * 2.0)
        self.assertGreater(snap.pred_hm_sec, snap.pred_10k_sec * 2.1)

        # Cross-training Ride should add CV load but ZERO mechanical running impact
        max_a = self.db.get_athlete("runner_a")
        assert max_a
        ride = compute_activity_loads(
            Activity(
                activity_id="ride-1",
                athlete_id="runner_a",
                source="test",
                external_id="r1",
                start_time=datetime(2026, 12, 9, 18, 0),
                sport_type="Ride",
                distance_m=30000,
                moving_time_sec=3600,
                elapsed_time_sec=3600,
                avg_hr=145,
            ),
            max_a,
        )
        self.assertGreater(ride.training_load, 10.0)
        self.assertEqual(ride.mech_load, 0.0)

        # Norwegian Sub-Threshold Cruise workout carries purpose, RPE & dual load
        w = build_workout(max_a, as_of, "SUB_THRESHOLD_CRUISE", 42, "build", "Test")
        self.assertIn("Sub-Threshold Cruise", w.title)
        self.assertIn("Norwegian Sub-Threshold", w.physiological_purpose)
        self.assertIn("RPE", w.rpe_target)
        self.assertGreater(w.estimated_mech_load, 15.0)

        # Race time durability: higher weekly volume yields faster HM prediction for same VDOT
        _, _, hm_low = predict_race_times(42.0, weekly_km_avg=15.0, longest_km_recent=8.0)
        _, _, hm_high = predict_race_times(42.0, weekly_km_avg=55.0, longest_km_recent=18.0)
        self.assertLess(hm_high, hm_low)

    def test_engine_v3_optimizer_digital_twin_and_stream_decoupling(self) -> None:
        from integrations.intervals_icu import analyze_run_streams

        # 1. Test second-by-second Pa:Hr cardiac drift & 6-min sliding window
        times = [float(i) for i in range(2400)]  # 40 min run
        vels = [2.8] * 2400
        # Insert a faster 6-min (360s) block at 3.5 m/s
        for i in range(900, 1260):
            vels[i] = 3.5
        # Simulate cardiac drift: 145 bpm first half, 155 bpm second half at constant speed
        hrs = [145.0] * 1500 + [155.0] * 900
        sm = analyze_run_streams(times, vels, hrs)
        self.assertIn("peak_6min_mps", sm)
        self.assertGreater(sm["peak_6min_mps"], 3.4)
        self.assertIn("decoupling_pct", sm)
        self.assertGreater(sm["decoupling_pct"], 2.0)

        # 2. Test full Engine v3 Digital Twin + Multi-Objective Optimizer (> 1,500 candidates)
        as_of = date(2026, 12, 10)
        self._seed_history("runner_a", as_of, weeks=6)
        ws, snap, _ = self.service.recalculate_plan(
            "runner_a", as_of=as_of, fetch_weather=False, sync_external_calendar=False, push_to_watch=False
        )
        m = self.db.get_athlete("runner_a")
        assert m
        self.assertGreater(len(ws), 3)
        self.assertIn("critical_speed_mps", m.twin_profile)
        self.assertIn("candidates_evaluated", m.last_optimization)
        self.assertGreaterEqual(m.last_optimization["candidates_evaluated"], 1500)
        self.assertEqual(m.last_optimization["best_score"]["hard_violations"], 0)
        self.assertGreater(m.last_optimization["best_score"]["total"], 70.0)

        # 3. Verify week-boundary spacing: no Sun -> Mon back-to-back runs for 2-3x/week
        sched_dates = sorted(w.scheduled_date for w in ws)
        for i in range(1, len(sched_dates)):
            self.assertGreaterEqual((sched_dates[i] - sched_dates[i - 1]).days, 2)

    def test_external_sport_football_physiology_and_backtest(self) -> None:
        from engine.external_sport import estimate_match_loads, get_match_minutes_for_date
        from models import ExternalSportConfig, SportBreak

        # 1. Verify eccentric asymmetry (mech > cv) & nonlinear 45m vs 90m scaling
        cv90, mech90 = estimate_match_loads(90, "low_amateur")
        cv45, mech45 = estimate_match_loads(45, "low_amateur")
        self.assertGreater(mech90, cv90)
        self.assertLess(mech45 / mech90, 0.50)  # 2nd half drives disproportionate eccentric load
        self.assertGreater(cv45 / cv90, 0.50)

        # 2. Configure Max with Sunday 90m football + Winterstop break + one-off cancellation
        as_of = date(2026, 12, 14)  # Monday
        self._seed_history("runner_a", as_of - timedelta(days=1), weeks=6)
        max_a = self.db.get_athlete("runner_a")
        assert max_a
        max_a.preferences.max_minutes_by_day = {}
        max_a.preferences.external_sport = ExternalSportConfig(
            enabled=True,
            sport_name="Voetbal",
            match_weekday="sun",
            default_minutes=90,
            intensity_level="low_amateur",
            breaks=[SportBreak("Winterstop", date(2026, 12, 21), date(2027, 1, 24))],
            date_overrides={"2026-12-27": 45},  # Practice match during break
        )
        self.db.upsert_athlete(max_a)

        self.assertEqual(get_match_minutes_for_date(max_a.preferences, date(2026, 12, 20)), 90)
        self.assertEqual(get_match_minutes_for_date(max_a.preferences, date(2027, 1, 3)), 0)
        self.assertEqual(get_match_minutes_for_date(max_a.preferences, date(2026, 12, 27)), 45)

        # 3. Run multi-week plan across match week + winterstop and assert safety invariants
        ws, snap, _ = self.service.recalculate_plan(
            "runner_a", as_of=as_of, horizon_days=21, fetch_weather=False, sync_external_calendar=False, push_to_watch=False
        )
        self.assertGreater(len(ws), 3)
        for w in ws:
            d = w.scheduled_date
            self.assertEqual(get_match_minutes_for_date(max_a.preferences, d), 0)
            if get_match_minutes_for_date(max_a.preferences, d + timedelta(days=1)) >= 60:
                self.assertNotIn(w.intensity_bucket, ("hard", "assessment"))
                self.assertNotEqual(w.workout_type, "LONG_RUN")
                self.assertLessEqual(w.total_duration_sec, 38 * 60)
            if get_match_minutes_for_date(max_a.preferences, d - timedelta(days=1)) >= 60:
                self.assertEqual(w.workout_type, "RECOVERY_RUN")
            if get_match_minutes_for_date(max_a.preferences, d - timedelta(days=2)) >= 60:
                self.assertNotIn(w.workout_type, ("VO2MAX_INTERVALS", "THRESHOLD_INTERVALS", "ASSESSMENT_6MIN"))

        # 4. Evi remains completely untouched
        evi = self.db.get_athlete("runner_b")
        assert evi
        self.assertFalse(evi.preferences.external_sport.enabled)

    def test_female_trimp_parity_and_long_run_five_day_spacing(self) -> None:
        from copy import deepcopy
        from engine.metrics import compute_activity_loads
        from engine.planner import generate_adaptive_plan

        # 1. Female & male athletes at identical 85% HRR & pace must produce comparable cardio load (no +15-20% female inflation)
        male = self.db.get_athlete("runner_a")
        female = self.db.get_athlete("runner_b")
        assert male and female
        male_c = deepcopy(male)
        female_c = deepcopy(female)
        male_c.vdot = female_c.vdot = 35.0
        male_c.hr_rest = female_c.hr_rest = 55
        male_c.hr_max = female_c.hr_max = 190
        hr_85 = 55 + 0.85 * (190 - 55)
        a_m = Activity(
            activity_id="parity-m", athlete_id="runner_a", source="test", external_id="pm",
            start_time=datetime(2026, 12, 10, 18, 0), sport_type="Run",
            distance_m=9000.0, moving_time_sec=3600, elapsed_time_sec=3600, avg_hr=hr_85,
        )
        a_f = deepcopy(a_m)
        a_f.activity_id = "parity-f"
        a_f.athlete_id = "runner_b"
        compute_activity_loads(a_m, male_c)
        compute_activity_loads(a_f, female_c)
        self.assertLess(abs(a_f.training_load - a_m.training_load), 4.0,
                        f"Female ({a_f.training_load}) vs Male ({a_m.training_load}) load diverged at 85% HRR")

        # 2. Consecutive LONG_RUNs across week boundary (Sat -> Mon = 2 days) must be separated by >= 5 days
        as_of = date(2026, 12, 21)  # Monday
        self._seed_history("runner_b", as_of - timedelta(days=2), weeks=5)
        evi_p = self.db.get_athlete("runner_b")
        assert evi_p
        evi_p.preferences.runs_per_week = 2
        evi_p.preferences.preferred_days = ["mon", "sat", "sun"]
        evi_p.preferences.unavailable_weekdays = ["tue", "thu", "fri"]
        evi_p.preferences.long_run_day = ""
        self.db.upsert_athlete(evi_p)
        ws, _, _ = generate_adaptive_plan(evi_p, self.db.list_activities("runner_b"), as_of=as_of, horizon_days=21)
        lr_dates = sorted(w.scheduled_date for w in ws if w.workout_type == "LONG_RUN")
        for i in range(1, len(lr_dates)):
            self.assertGreaterEqual((lr_dates[i] - lr_dates[i - 1]).days, 5,
                                    f"Back-to-back LONG_RUNs too close: {lr_dates}")

    def test_low_frequency_weekly_stimulus_and_true_time_in_zone(self) -> None:
        # A healthy 2x/week runner with allow_intervals=True (no football match) should get regular
        # weekly speed/tempo/strides stimulus (>= 2 across a 21d horizon) while keeping true time-in-zone >= 78% easy.
        as_of = date(2026, 12, 11)
        self._seed_history("runner_a", as_of - timedelta(days=3), weeks=6)
        max_a = self.db.get_athlete("runner_a")
        assert max_a
        max_a.preferences.runs_per_week = 2
        max_a.preferences.allow_intervals = True
        max_a.preferences.allow_long_runs = True
        max_a.preferences.external_sport.enabled = False
        self.db.upsert_athlete(max_a)

        ws, snap, _ = self.service.recalculate_plan(
            "runner_a", as_of=as_of, horizon_days=21, fetch_weather=False, sync_external_calendar=False, push_to_watch=False
        )
        stim_runs = [
            w for w in ws
            if w.workout_type in ("SUB_THRESHOLD_CRUISE", "PROGRESSION_RUN", "THRESHOLD_INTERVALS", "VO2MAX_INTERVALS", "STRIDES_EASY")
        ]
        self.assertGreaterEqual(len(stim_runs), 2, f"Expected >=2 stimulus runs in 21d, got {[w.workout_type for w in ws]}")
        after = self.db.get_athlete("runner_a")
        assert after
        easy_tiz = after.last_optimization.get("best_score", {}).get("easy_pct", 0.0)
        self.assertGreaterEqual(easy_tiz, 78.0)

    def test_missed_workout_auto_reconciles_and_replans_next_day(self) -> None:
        from models import DayOverride

        thu = date(2026, 12, 10)
        fri = date(2026, 12, 11)
        self._seed_history("runner_a", thu - timedelta(days=1), weeks=4)
        self.db.upsert_day_override(DayOverride(override_date=thu, athlete_id="runner_a", preferred=True))

        # Day 1 (Thu): plan includes Thursday run
        ws_thu, _, _ = self.service.recalculate_plan(
            "runner_a", as_of=thu, horizon_days=14, fetch_weather=False, sync_external_calendar=False, push_to_watch=False
        )
        self.assertTrue(any(w.scheduled_date == thu for w in ws_thu))

        # Day 2 (Fri): athlete did NOT run on Thu -> automatic sync / dashboard replans without manual action
        ws_fri, _, _ = self.service.recalculate_plan(
            "runner_a", as_of=fri, horizon_days=14, fetch_weather=False, sync_external_calendar=False, push_to_watch=False
        )
        thu_row = self.db.get_workout_for_date("runner_a", thu)
        assert thu_row
        self.assertEqual(thu_row.status, "missed")
        self.assertTrue(all(w.scheduled_date >= fri for w in ws_fri))
        self.assertGreaterEqual(len([w for w in ws_fri if w.scheduled_date <= date(2026, 12, 13)]), 1)

    def test_nielsen_30d_single_session_spike_and_no_unrequested_micro_runs(self) -> None:
        # Athlete with only 14-min TAO micro-runs in past 30d + 15m Tue/Thu caps:
        # 1) Must NOT waste runs on 15m Tue/Thu when uncapped Wed/Fri/Sat exist
        # 2) Must NOT jump straight from 14m to a 45-60m run (Nielsen et al. 2025 BJSM 30d spike <= 1.15x)
        as_of = date(2026, 11, 9)  # Monday
        for i in range(4):
            d = as_of - timedelta(days=4 + i * 6)
            self.service.add_manual_activity(
                Activity(
                    activity_id=f"micro-{i}",
                    athlete_id="runner_a",
                    source="sim",
                    external_id=f"m-{i}",
                    start_time=datetime(d.year, d.month, d.day, 18, 0),
                    sport_type="Run",
                    distance_m=2150.0,
                    moving_time_sec=14 * 60,
                    elapsed_time_sec=14 * 60 + 15,
                    avg_hr=144.0,
                    max_hr=158.0,
                    name="Short Economy",
                )
            )
        max_a = self.db.get_athlete("runner_a")
        assert max_a
        max_a.preferences.runs_per_week = 2
        max_a.preferences.preferred_days = []
        max_a.preferences.max_minutes_by_day = {"tue": 15, "thu": 15}
        max_a.preferences.external_sport.enabled = False
        self.db.upsert_athlete(max_a)

        ws, _, _ = self.service.recalculate_plan(
            "runner_a", as_of=as_of, horizon_days=21, fetch_weather=False, sync_external_calendar=False, push_to_watch=False
        )
        self.assertGreaterEqual(len(ws), 5)
        rolling_30d = 28.0  # Safe novice/re-entry floor
        for w in sorted(ws, key=lambda x: x.scheduled_date):
            dur_m = w.total_duration_sec / 60.0
            self.assertNotIn(w.scheduled_date.weekday(), (1, 3), f"Unnecessarily picked 15m-capped Tue/Thu on {w.scheduled_date}")
            self.assertGreaterEqual(dur_m, 24.0, f"Unrequested micro-run {dur_m}m on open day {w.scheduled_date}")
            self.assertLessEqual(
                dur_m / rolling_30d,
                1.15,
                f"Nielsen 30d single-session spike {dur_m:.1f}m vs {rolling_30d:.1f}m ({dur_m/rolling_30d:.2f}x) on {w.scheduled_date}",
            )
            rolling_30d = max(rolling_30d, dur_m)

    def test_no_long_run_day_preference_smart_placement_and_spacing(self) -> None:
        from models import ExternalSportConfig

        # 1. Default seeded athletes have long_run_day == "" (Geen voorkeur)
        max_a = self.db.get_athlete("runner_a")
        evi_a = self.db.get_athlete("runner_b")
        assert max_a and evi_a
        self.assertEqual(max_a.preferences.long_run_day, "")
        self.assertEqual(evi_a.preferences.long_run_day, "")

        # 2. With no preference, Sunday football 90m, and Tue/Thu 15-min caps:
        #    - LONG_RUN never lands on short-capped Tue/Thu, never on match day Sun,
        #      never on MD-1 Sat or MD+1 Mon
        #    - Consecutive LONG_RUNs are spaced >= 5 days apart across week boundaries
        as_of = date(2026, 12, 7)  # Monday
        self._seed_history("runner_a", as_of - timedelta(days=3), weeks=6)
        max_a.preferences.preferred_days = []
        max_a.preferences.runs_per_week = 2
        max_a.preferences.long_run_day = ""
        max_a.preferences.max_minutes_by_day = {"tue": 15, "thu": 15}
        max_a.preferences.external_sport = ExternalSportConfig(
            enabled=True, sport_name="Voetbal (Amateur)", match_weekday="sun", default_minutes=90
        )
        self.db.upsert_athlete(max_a)

        ws, _, _ = self.service.recalculate_plan(
            "runner_a", as_of=as_of, horizon_days=21, fetch_weather=False, sync_external_calendar=False, push_to_watch=False
        )
        lr_days = sorted(w.scheduled_date for w in ws if w.workout_type == "LONG_RUN")
        self.assertGreaterEqual(len(lr_days), 1)
        for d in lr_days:
            wd = d.weekday()  # 0=Mon .. 6=Sun
            self.assertNotIn(wd, (1, 3), f"LONG_RUN placed on 15m-capped day {d}")
            self.assertNotIn(wd, (5, 6, 0), f"LONG_RUN placed on football MD-1/MD/MD+1 day {d}")
        for i in range(1, len(lr_days)):
            self.assertGreaterEqual((lr_days[i] - lr_days[i - 1]).days, 5)

    def test_race_periodization_and_taper(self) -> None:
        as_of = date(2026, 12, 10)
        self._seed_history("runner_b", as_of, weeks=4)
        race_day = as_of + timedelta(days=10)
        workouts = self.service.set_goal(
            "runner_b", "10k", race_date=race_day, race_name="Winter 10K", as_of=as_of
        )
        by_date = {w.scheduled_date: w for w in workouts}
        self.assertIn(race_day, by_date)
        self.assertEqual(by_date[race_day].workout_type, "RACE")
        taper_phase, mult = determine_training_phase(self.db.get_athlete("runner_b"), race_day - timedelta(days=4))
        self.assertEqual(taper_phase, "taper")
        self.assertLess(mult, 0.70)

    def test_sex_specific_trimp_and_hr_zones(self) -> None:
        evi = self.db.get_athlete("runner_b")
        max_a = self.db.get_athlete("runner_a")
        assert evi and max_a
        zones = compute_hr_zones(evi)
        self.assertLess(zones.z1_max, zones.z2_max)
        self.assertLess(zones.z2_max, zones.z3_max)
        self.assertLess(zones.z3_max, zones.z4_max)

        base_act = lambda aid: Activity(
            activity_id=f"a-{aid}",
            athlete_id=aid,
            source="test",
            external_id="1",
            start_time=datetime(2026, 12, 1, 18, 0),
            sport_type="Run",
            distance_m=6000,
            moving_time_sec=36 * 60,
            elapsed_time_sec=36 * 60,
            avg_hr=158,
            max_hr=172,
        )
        a_evi = compute_activity_loads(base_act("runner_b"), evi)
        a_max = compute_activity_loads(base_act("runner_a"), max_a)
        self.assertGreater(a_evi.trimp, 0)
        self.assertGreater(a_max.trimp, 0)
        self.assertNotEqual(a_evi.trimp, a_max.trimp)

    def test_sickness_readiness_enforces_rest_buffer(self) -> None:
        as_of = date(2026, 12, 10)
        self._seed_history("runner_b", as_of, weeks=3)
        workouts, snap = self.service.log_readiness(
            "runner_b", energy=1, soreness=1, sleep_quality=2, sick=True, note="Griep", checkin_date=as_of
        )
        self.assertEqual(snap.risk_band, "red")
        scheduled_dates = {w.scheduled_date for w in workouts}
        self.assertNotIn(as_of, scheduled_dates)
        self.assertNotIn(as_of + timedelta(days=1), scheduled_dates)

    def test_strict_duration_cap_across_all_workout_types_and_weekday_caps(self) -> None:
        from engine.workouts import build_workout
        from models import DayOverride

        max_a = self.db.get_athlete("runner_a")
        assert max_a
        all_types = [
            "RECOVERY_RUN",
            "ECONOMY_RUN",
            "EASY_RUN",
            "STRIDES_EASY",
            "LONG_RUN",
            "PROGRESSION_RUN",
            "SUB_THRESHOLD_CRUISE",
            "THRESHOLD_INTERVALS",
            "VO2MAX_INTERVALS",
            "ASSESSMENT_6MIN",
            "ASSESSMENT_ECONOMY",
        ]
        # 1. Exhaustive invariant: build_workout MUST NEVER exceed max_minutes * 60 for ANY type or cap!
        for wtype in all_types:
            for cap in (15, 20, 25, 30, 35, 45):
                w = build_workout(max_a, date(2026, 12, 10), wtype, 60, "build", "Test", max_minutes=cap)
                self.assertLessEqual(
                    w.total_duration_sec,
                    cap * 60,
                    f"{wtype} with max_minutes={cap} produced {w.total_duration_sec}s > {cap*60}s!",
                )

        # 2. Fixed weekday cap (Thu = 15 min) + forced run on Thu MUST strictly produce <= 15 min (900s)!
        as_of = date(2026, 12, 10)  # Thursday
        self._seed_history("runner_a", as_of - timedelta(days=1), weeks=5)
        max_a.preferences.max_minutes_by_day = {"thu": 15}
        self.db.upsert_athlete(max_a)
        self.db.upsert_day_override(
            DayOverride(override_date=as_of, athlete_id="runner_a", preferred=True)
        )
        ws, _, _ = self.service.recalculate_plan(
            "runner_a", as_of=as_of, horizon_days=14, fetch_weather=False, sync_external_calendar=False, push_to_watch=False
        )
        for w in ws:
            if w.scheduled_date.weekday() == 3:  # Thursday
                self.assertLessEqual(w.total_duration_sec, 15 * 60)
                self.assertIn(w.workout_type, ("ECONOMY_RUN", "RECOVERY_RUN"))

    def test_vdot_and_pace_zones(self) -> None:
        vdot_5k = vdot_from_performance(5000, 25 * 60)
        self.assertGreater(vdot_5k, 36.5)
        self.assertLess(vdot_5k, 40.5)

        paces_cool = pace_zones_from_vdot(vdot_5k, heat_factor=1.0)
        paces_hot = pace_zones_from_vdot(vdot_5k, heat_factor=1.05)
        self.assertGreater(paces_cool.easy_slow_sec, paces_cool.threshold_fast_sec)
        self.assertGreater(paces_hot.threshold_fast_sec, paces_cool.threshold_fast_sec)

        f_cool, _ = compute_heat_pace_factor(12.0, 60.0)
        f_hot, adv = compute_heat_pace_factor(28.0, 75.0)
        self.assertEqual(f_cool, 1.0)
        self.assertGreater(f_hot, 1.04)
        self.assertTrue(len(adv) > 0)

    def test_workout_type_filters_per_day_and_global(self) -> None:
        from models import DayOverride

        as_of = date(2026, 12, 14)  # Monday
        self._seed_history("runner_a", as_of - timedelta(days=1), weeks=6)
        max_a = self.db.get_athlete("runner_a")
        assert max_a
        max_a.preferences.max_minutes_by_day = {}
        max_a.preferences.preferred_days = ["wed", "fri"]
        max_a.preferences.allow_intervals = False
        max_a.preferences.allow_long_runs = False
        self.db.upsert_athlete(max_a)

        # 1. Global toggles off -> zero intervals and zero long runs
        ws_off, _, _ = self.service.recalculate_plan(
            "runner_a", as_of=as_of, horizon_days=14, fetch_weather=False, sync_external_calendar=False, push_to_watch=False
        )
        self.assertGreater(len(ws_off), 2)
        for w in ws_off:
            self.assertNotIn(
                w.workout_type,
                ("LONG_RUN", "SUB_THRESHOLD_CRUISE", "THRESHOLD_INTERVALS", "VO2MAX_INTERVALS", "PROGRESSION_RUN"),
            )

        # 2. Re-enable globally and test per-day filters:
        #    Wed 16 dec = FILTER:EASY_ONLY (no intervals/long), Fri 18 dec = LONG_RUN
        max_a = self.db.get_athlete("runner_a")
        assert max_a
        max_a.preferences.allow_intervals = True
        max_a.preferences.allow_long_runs = True
        self.db.upsert_athlete(max_a)
        self.db.upsert_day_override(
            DayOverride(
                override_date=date(2026, 12, 16),
                athlete_id="runner_a",
                preferred=True,
                requested_workout_type="FILTER:EASY_ONLY",
            )
        )
        self.db.upsert_day_override(
            DayOverride(
                override_date=date(2026, 12, 18),
                athlete_id="runner_a",
                preferred=True,
                requested_workout_type="LONG_RUN",
            )
        )
        ws_day, _, _ = self.service.recalculate_plan(
            "runner_a", as_of=as_of, horizon_days=14, fetch_weather=False, sync_external_calendar=False, push_to_watch=False
        )
        by_d = {w.scheduled_date: w for w in ws_day}
        self.assertIn(by_d[date(2026, 12, 16)].workout_type, ("EASY_RUN", "ECONOMY_RUN", "RECOVERY_RUN"))
        self.assertEqual(by_d[date(2026, 12, 18)].workout_type, "LONG_RUN")
