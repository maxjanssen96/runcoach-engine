"""Modular RunCoach test suite: Integrations & Database Persistence."""

from __future__ import annotations
import tempfile
from datetime import date, timedelta
from pathlib import Path
from db import Database
from integrations.calendar_ics import generate_ics_feed, parse_external_ics_availability
from integrations.garmin_export import workout_to_garmin_json
from integrations.intervals_icu import workout_to_intervals_description
from integrations.strava_archive import import_strava_upload
from tests.base import RunCoachTestCase

class IntegrationsAndDbTests(RunCoachTestCase):

    def test_intervals_and_garmin_exports(self) -> None:
        as_of = date(2026, 12, 10)
        self._seed_history("runner_b", as_of, weeks=4)
        workouts, _, _ = self.service.recalculate_plan(
            "runner_b", as_of=as_of, fetch_weather=False, sync_external_calendar=False, push_to_watch=False
        )
        self.assertGreaterEqual(len(workouts), 3)
        for w in workouts:
            desc = workout_to_intervals_description(w)
            self.assertIn("Coach:", desc)
            # Default intensity_mode is pace: watch receives Pace targets, not HR targets!
            self.assertIn("/km Pace", desc)
            self.assertNotIn("bpm HR", desc)
            garmin = workout_to_garmin_json(w)
            self.assertEqual(garmin["sportType"]["sportTypeKey"], "running")
            steps = garmin["workoutSegments"][0]["workoutSteps"]
            self.assertGreater(len(steps), 0)
            for st in steps:
                if st["type"] == "ExecutableStepDTO":
                    self.assertIn(st["targetType"]["workoutTargetTypeKey"], ("pace.zone", "no.target"))

    def test_ios_calendar_outbound_and_inbound_blocking(self) -> None:
        as_of = date(2026, 12, 14)  # Monday
        self._seed_history("runner_b", as_of, weeks=3)
        evi = self.db.get_athlete("runner_b")
        assert evi

        sample_ics = "\r\n".join(
            [
                "BEGIN:VCALENDAR",
                "VERSION:2.0",
                "BEGIN:VEVENT",
                "DTSTART;VALUE=DATE:20261215",
                "DTEND;VALUE=DATE:20261217",
                "SUMMARY:Weekend weg / vakantie",
                "END:VEVENT",
                "BEGIN:VEVENT",
                "DTSTART:20261217T180000",
                "DTEND:20261217T210000",
                "SUMMARY:Etentje met vrienden",
                "END:VEVENT",
                "END:VCALENDAR",
            ]
        )
        overrides = parse_external_ics_availability(
            sample_ics, evi, as_of, as_of + timedelta(days=13)
        )
        ov_map = {o.override_date: o for o in overrides}
        self.assertTrue(ov_map[date(2026, 12, 15)].blocked)
        self.assertTrue(ov_map[date(2026, 12, 16)].blocked)
        self.assertFalse(ov_map[date(2026, 12, 17)].blocked)
        self.assertEqual(ov_map[date(2026, 12, 17)].max_minutes, 30)

        for o in overrides:
            self.db.upsert_day_override(o)

        workouts, _, _ = self.service.recalculate_plan(
            "runner_b", as_of=as_of, fetch_weather=False, sync_external_calendar=False, push_to_watch=False
        )
        w_dates = {w.scheduled_date for w in workouts}
        self.assertNotIn(date(2026, 12, 15), w_dates)
        self.assertNotIn(date(2026, 12, 16), w_dates)

        ics_out = generate_ics_feed(evi, workouts)
        self.assertIn("BEGIN:VCALENDAR", ics_out)
        self.assertIn("BEGIN:VEVENT", ics_out)
        self.assertIn("Europe/Amsterdam", ics_out)

    def test_strava_archive_csv_import(self) -> None:
        sample_csv = (
            "Activity ID,Activity Date,Activity Name,Activity Type,Elapsed Time,Distance,Max Heart Rate,Relative Effort,Moving Time,Distance,Max Speed,Average Speed,Elevation Gain,Average Heart Rate,Average Cadence\n"
            "1001,\"Nov 10, 2026, 6:15:00 PM\",Avondloop,Run,2160,6.20,174,45,2130,6200.0,3.8,2.91,18.5,156.0,84.0\n"
            "1002,\"Nov 15, 2026, 9:00:00 AM\",Zondag Duurloop,Run,3660,10.50,179,80,3600,10500.0,3.6,2.92,32.0,159.0,85.0\n"
        ).encode("utf-8")
        max_a = self.db.get_athlete("runner_a")
        assert max_a
        inserted, total = import_strava_upload(self.db, max_a, "activities.csv", sample_csv)
        self.assertEqual(total, 2)
        self.assertEqual(inserted, 2)
        acts = self.db.list_activities("runner_a")
        self.assertEqual(len(acts), 2)
        self.assertAlmostEqual(acts[0].distance_m, 6200.0)
        self.assertEqual(acts[0].avg_hr, 156.0)
        self.assertAlmostEqual(acts[0].avg_cadence, 168.0)  # doubled steps/min
        self.assertGreater(acts[0].training_load, 20.0)
        self.assertGreater(acts[0].mech_load, 20.0)

    def test_db_schema_version_and_non_destructive_seeding(self) -> None:
        with self.db.connect() as conn:
            uv = int(conn.execute("PRAGMA user_version").fetchone()[0])
        self.assertGreaterEqual(uv, 1)

        # Seeding again on a populated DB must never overwrite or duplicate athletes/users
        before_athletes = [a.athlete_id for a in self.db.list_athletes()]
        before_users = [u["username"] for u in self.db.list_users()]
        self.db.seed_default_athletes()
        self.assertEqual([a.athlete_id for a in self.db.list_athletes()], before_athletes)
        self.assertEqual([u["username"] for u in self.db.list_users()], before_users)

        # Custom athlete-only DB must NOT get demo runner_a/runner_b injected
        with tempfile.TemporaryDirectory() as td:
            custom_db = Database(Path(td) / "custom.db")
            from models import Athlete

            custom_db.upsert_athlete(
                Athlete(
                    athlete_id="alice",
                    name="Alice",
                    sex="female",
                    watch_platform="garmin",
                    watch_model="Garmin Forerunner 165",
                )
            )
            custom_db.upsert_user("alice", "alice", "alice-pass-123", is_admin=True)
            custom_db.seed_default_athletes()
            self.assertEqual([a.athlete_id for a in custom_db.list_athletes()], ["alice"])
            self.assertEqual([u["username"] for u in custom_db.list_users()], ["alice"])
