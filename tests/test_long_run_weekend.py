"""The long-run setting "weekend": Saturday or Sunday, whichever fits that week."""

from __future__ import annotations

import io
import unittest
import unittest.mock
from contextlib import redirect_stdout
from datetime import date, timedelta
from types import SimpleNamespace

import cli
from models import DayOverride, Goal, Preferences, long_run_days
from tests.test_multi_race import MON, plan, prefs, regular, sunday
from tests.test_web_actions import WebTestCase

WEEK = timedelta(days=7)


def weekend_prefs(choice: str = "weekend", season: bool = False) -> Preferences:
    p = prefs(("10k", sunday(12)), ("half_marathon", sunday(24))) if season else prefs(("half_marathon", sunday(16)))
    p.preferred_days = ["tue", "thu"]
    p.long_run_day = choice
    return p


def long_runs(workouts: list) -> dict[int, date]:
    return {(w.scheduled_date - MON).days // 7: w.scheduled_date for w in workouts if w.workout_type.startswith("LONG_RUN")}


class SettingTests(unittest.TestCase):
    def test_stored_and_read_back_and_single_days_unchanged(self) -> None:
        for value, days in (("weekend", ("sat", "sun")), ("sun", ("sun",)), ("", ())):
            self.assertEqual(Preferences.from_dict({"long_run_day": value}).long_run_day, value)
            self.assertEqual(long_run_days(value), days)
        self.assertEqual(Preferences.from_dict({"long_run_day": "someday"}).long_run_day, "")


class PlanTests(unittest.TestCase):
    def check(self, season: bool) -> None:
        for blocked_day, expected in ((5, 6), (6, 5)):  # Saturday blocked gives Sunday, and the other way round
            overrides = {
                d: DayOverride("synth", d, blocked=True) for d in (MON + timedelta(days=blocked_day) + n * WEEK for n in range(3))
            }
            found = long_runs(plan(weekend_prefs(season=season), MON, regular(MON), overrides=overrides))
            self.assertTrue(found)
            self.assertEqual({d.weekday() for d in found.values()}, {expected}, (season, found))

    def test_the_free_weekend_day_gets_the_long_run(self) -> None:
        self.check(season=False)
        self.check(season=True)

    def test_a_match_decides_between_the_two(self) -> None:
        p = weekend_prefs()
        p.external_sport.enabled = True
        p.external_sport.match_weekday = "sun"
        p.external_sport.default_minutes = 45
        found = long_runs(plan(p, MON, regular(MON)))
        self.assertNotIn(6, {d.weekday() for d in found.values()}, found)

    def test_a_small_season_week_uses_the_weekend_too(self) -> None:
        p = weekend_prefs()
        race = Goal(race_date=sunday(14), priority="main")
        race.set_distance(27)
        p.set_races([race], MON)
        found = long_runs(plan(p, MON, regular(MON, 40, weeks=6)))
        self.assertTrue(found)
        self.assertLessEqual({d.weekday() for d in found.values()}, {5, 6}, found)


class WebTests(WebTestCase):
    def test_the_settings_form_offers_saves_and_shows_it(self) -> None:
        self.act("preferences", long_run_day="weekend", runs_per_week="3")
        self.assertEqual(self.athlete().preferences.long_run_day, "weekend")
        page = self.web.get("/?tab=settings&section=training").get_data(as_text=True)
        self.assertIn("<option value='weekend' selected>Weekend (zaterdag of zondag)</option>", page)
        out = io.StringIO()
        with redirect_stdout(out), unittest.mock.patch("cli.RunCoachService", return_value=self.service):
            cli.cmd_context(SimpleNamespace(athlete="runner_a"))
        self.assertIn("lange duurloop: weekend (zaterdag of zondag)", out.getvalue())
