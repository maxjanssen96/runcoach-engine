"""A season with little weekly volume: short easy runs around a longest run, safe limits and honest texts."""

from __future__ import annotations

import unittest
from dataclasses import replace
from datetime import date, timedelta

from coach.run_data import coming_plan
from engine.planner import generate_adaptive_plan
from engine.season import Season, expected_long_runs, hold_note, next_step, season_overview, time_notes
from models import DayOverride, Goal, Preferences
from tests.base import RunCoachTestCase
from tests.test_multi_race import MON, athlete, optimizer_for, prefs, run

AS_OF = MON - timedelta(days=2)  # a Saturday
WEEK = timedelta(weeks=1)
LONGEST = 64


def sparse_prefs(name: str = "") -> Preferences:
    p = prefs()
    p.preferred_days = []
    p.min_minutes_by_day = {"wed": 30}
    first = Goal(race_date=AS_OF + timedelta(weeks=14), priority="main", race_name=name)
    first.set_distance(27)
    p.set_races([first, Goal(goal_type="10k", race_date=AS_OF + timedelta(weeks=24), race_name=name)], AS_OF)
    return p


def sparse_runs(today: date = AS_OF) -> list:
    """Few runs with empty weeks in between, and one much longer run a few days ago."""
    return [run(today - timedelta(days=back), minutes) for back, minutes in ((42, 35), (35, 38), (28, 40), (10, 40), (2, LONGEST))]


class SparseSeasonTests(unittest.TestCase):
    def setUp(self) -> None:
        self.optimizer, self.plan = optimizer_for(sparse_prefs(), AS_OF, sparse_runs(), risk_band="yellow")

    def week(self, index: int) -> list:
        start = MON + timedelta(weeks=index)
        return [w for w in self.plan if start <= w.scheduled_date < start + timedelta(weeks=1)]

    def minutes(self, workouts: list, index: int) -> list[int]:
        start = MON + index * WEEK
        return sorted(w.total_duration_sec // 60 for w in workouts if start <= w.scheduled_date < start + WEEK)

    def test_on_yellow_the_week_is_not_raised_and_holds_two_runs_when_three_do_not_fit(self) -> None:
        for index in (1, 2):
            budget = self.optimizer.week_target_mins[index + 1]  # the optimizer's week 0 is this week
            self.assertEqual(budget, self.optimizer.week_cap_mins[index + 1])
            self.assertLess(budget, 60)  # three runs of 20 minutes don't fit
            short, longest = self.minutes(self.plan, index)
            self.assertEqual(short, 20)
            self.assertTrue(short < longest <= min(LONGEST, budget - short), (short, longest, budget))
        reasons = next(w.reasoning for w in self.week(1) if w.workout_type == "LONG_RUN")
        self.assertIn("andere runs kort en rustig", reasons)
        self.assertIn(f"in plaats van {LONGEST} minuten", reasons)

    def test_no_raise_after_a_week_off_also_not_in_later_weeks(self) -> None:
        optimizer, _ = optimizer_for(sparse_prefs(), AS_OF, sparse_runs(AS_OF - WEEK))
        self.assertEqual(optimizer.week_target_mins[1:], optimizer.week_cap_mins[1:])
        self.assertLess(optimizer.week_target_mins[1], 60)

    def test_chosen_days_and_the_minimum_runs_are_never_dropped(self) -> None:
        days = [MON + timedelta(days=7 + n) for n in (0, 2, 4)]
        chosen = {d: DayOverride("synth", d, preferred=True) for d in days}
        _, workouts = optimizer_for(sparse_prefs(), AS_OF, sparse_runs(), risk_band="yellow", overrides=chosen)
        self.assertLessEqual(set(days), {w.scheduled_date for w in workouts})
        p = sparse_prefs()
        p.min_runs_per_week = 3
        optimizer, workouts = optimizer_for(p, AS_OF, sparse_runs(), risk_band="yellow")
        self.assertEqual(optimizer.week_target_runs[1], 3)
        self.assertEqual(len([w for w in workouts if MON + WEEK <= w.scheduled_date < MON + 2 * WEEK]), 3)

    def test_fewer_open_days_than_runs_still_gives_one_longest_run(self) -> None:
        p = sparse_prefs()
        p.runs_per_week = 4
        p.unavailable_weekdays = ["mon", "tue", "thu", "fri"]
        optimizer, workouts = optimizer_for(p, AS_OF, sparse_runs(), risk_band="yellow")
        short, longest = self.minutes(workouts, 1)
        self.assertTrue(20 <= short < longest, (short, longest))
        self.assertLessEqual(short + longest, optimizer.week_target_mins[2])

    def test_a_week_too_small_for_a_long_run_keeps_a_short_run_and_says_so(self) -> None:
        monday = MON + WEEK
        done = run(monday, 35)  # of the about 52 minutes
        _, workouts = optimizer_for(sparse_prefs(), monday + timedelta(days=1), [*sparse_runs(), done], risk_band="yellow")
        week = [w for w in workouts if w.scheduled_date < monday + WEEK]
        self.assertEqual(len(week), 1)
        self.assertIn("lange duurloop past deze week niet", week[0].reasoning)

    def test_no_build_up_on_orange(self) -> None:
        _, workouts = optimizer_for(sparse_prefs(), AS_OF, sparse_runs(), risk_band="orange")
        self.assertLess(max(w.total_duration_sec // 60 for w in workouts), LONGEST - 20)


class PatternTests(unittest.TestCase):
    def test_two_build_weeks_then_a_lighter_one_and_two_taper_weeks(self) -> None:
        season = Season(sparse_prefs())
        race_week = MON + 13 * WEEK
        kinds = [season.week(race_week - n * WEEK).kind for n in range(11)]
        self.assertEqual(kinds, ["race", "taper", "build", "build", "easier", "build", "build", "easier", "build", "build", "easier"])
        light = season.wanted_long_run(race_week - 4 * WEEK, 80)
        self.assertEqual(light, 60)
        self.assertEqual(season.wanted_long_run(race_week - 3 * WEEK, 80), season.peak_long_run(season.races[0]))
        often = sparse_prefs()
        often.runs_per_week = 4  # unchanged: every fourth week
        self.assertEqual([Season(often).week(race_week - n * WEEK).kind for n in (4, 6, 10)], ["build", "easier", "easier"])

    def test_followed_for_weeks_it_keeps_three_runs_and_grows_safely(self) -> None:
        p, acts, longest = sparse_prefs(), sparse_runs(), {}
        a = athlete(p)
        for index in range(9):
            as_of = MON + index * WEEK
            planned = generate_adaptive_plan(a, acts, as_of, horizon_days=21)[0]
            week = [w for w in planned if w.scheduled_date < as_of + WEEK]
            for w in week:
                before = max((x.moving_time_sec / 60 for x in acts if 1 <= (w.scheduled_date - x.run_date).days <= 30), default=28)
                self.assertLessEqual(w.total_duration_sec / 60, max(30, next_step(before, False) + 3), w.scheduled_date)
            acts += [run(w.scheduled_date, w.total_duration_sec / 60) for w in week]
            longest[index] = max(w.total_duration_sec // 60 for w in week)
            if index >= 2:
                self.assertEqual(len(week), 3, as_of)
        self.assertGreaterEqual(max(longest.values()), longest[1] + 10, longest)  # it keeps growing


class HonestTextTests(unittest.TestCase):
    def snap(self, band: str):
        optimizer, _ = optimizer_for(sparse_prefs(), AS_OF, sparse_runs())
        return replace(optimizer.snap, risk_band=band, recent_longest_min_30d=float(LONGEST))

    def test_the_promise_says_when_the_long_run_is_held(self) -> None:
        green, yellow, red = (self.snap(band) for band in ("green", "yellow", "red"))
        self.assertEqual(hold_note(green), "")
        self.assertIn(f"niet langer dan {LONGEST} minuten", time_notes(sparse_prefs(), AS_OF, yellow)[-1])
        self.assertIn("duurloop niet op", time_notes(sparse_prefs(), AS_OF, red)[-1])
        season = Season(sparse_prefs(), green)
        build_week = AS_OF + WEEK  # the week after it is a build week
        first = [next(iter(expected_long_runs(season, build_week, LONGEST, False, s).values())) for s in (green, yellow, red)]
        self.assertGreater(first[0], LONGEST)
        self.assertEqual(first[1:], [LONGEST, 0.0])

    def test_the_promise_says_when_a_week_is_too_small_for_it(self) -> None:
        small, big = (replace(self.snap("green"), chronic_weekly_min_28d=m) for m in (55.0, 400.0))
        for lines in (time_notes, lambda p, d, s: season_overview(p, d, LONGEST, s)):
            self.assertIn("ongeveer 55 minuten per week", "\n".join(lines(sparse_prefs(), AS_OF, small)))
            self.assertNotIn("minuten per week. Een", "\n".join(lines(sparse_prefs(), AS_OF, big)))

    def test_overview_has_the_weeks_and_no_race_names(self) -> None:
        text = "\n".join(season_overview(sparse_prefs("Plaatsnaamloop"), AS_OF, LONGEST, self.snap("yellow")))
        self.assertIn("opbouwen naar je 27 km", text)
        self.assertIn("4 jan 48, 11 jan", text)  # a lighter week first
        self.assertNotIn("Plaatsnaamloop", text)
        self.assertEqual(season_overview(Preferences(), AS_OF, LONGEST), [])


class CoachSeasonTests(RunCoachTestCase):
    def test_the_coach_reads_the_season_with_the_plan(self) -> None:
        today = date.today()
        a = self.db.get_athlete("runner_a")
        a.preferences = athlete(prefs()).preferences
        race = Goal(race_date=today + timedelta(weeks=14), race_name="Plaatsnaamloop")
        race.set_distance(27)
        a.preferences.set_races([race], today)
        self.db.upsert_athlete(a)
        text = coming_plan(self.service, a, today)
        self.assertIn("Verwachte lange duurloop", text)
        self.assertNotIn("Plaatsnaamloop", text)


if __name__ == "__main__":
    unittest.main()
