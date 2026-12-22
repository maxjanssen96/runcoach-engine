"""Shared test base class and fixtures for RunCoach test modules."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.request import HTTPRedirectHandler

from config import Settings
from db import Database
from models import Activity
from service import RunCoachService


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class RunCoachTestCase(unittest.TestCase):
    """Isolated test case with a fresh SQLite DB, two demo athletes (`runner_b`, `runner_a`), and service."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test.db"
        self.settings = Settings(
            db_path=self.db_path,
            timezone="Europe/Amsterdam",
            web_host="127.0.0.1",
            web_port=0,
            public_base_url="http://127.0.0.1:8765",
            default_lat=52.0907,
            default_lon=5.1214,
            default_location_name="Utrecht",
            strava_client_id="",
            strava_client_secret="",
            telegram_bot_token="",
            telegram_allowed_chat_ids=(),
            sync_interval_minutes=30,
            agy_enabled=False,
            agy_bin="/nonexistent/agy",
            agy_model="gemini-4-neon-medium",
            agy_timeout_sec=30,
            login_quick_users=(("runner_b", "Runner B"), ("runner_a", "Runner A")),
        )
        self.db = Database(self.db_path)
        self.db.seed_default_athletes()
        # Preserve shadow_mode=True on runner_a in tests where admin starts in shadow mode if expected
        runner_a = self.db.get_athlete("runner_a")
        if runner_a:
            runner_a.shadow_mode = True
            self.db.upsert_athlete(runner_a)
        self.db.upsert_user("runner_b", "runner_b", "runner-b-secret-123", is_admin=False)
        self.db.upsert_user("runner_a", "runner_a", "runner-a-secret-123", is_admin=True)
        self.service = RunCoachService(db=self.db, settings=self.settings)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_history(self, athlete_id: str, as_of: date, weeks: int = 4) -> None:
        start = as_of - timedelta(days=weeks * 7)
        day_offsets = [2, 6]
        for w in range(weeks):
            for idx, off in enumerate(day_offsets):
                d = start + timedelta(days=w * 7 + off)
                dist = 5500 + w * 400 if idx == 0 else 8000 + w * 500
                dur = int(dist / 2.65)
                hr = 152 if idx == 0 else 156
                self.service.add_manual_activity(
                    Activity(
                        activity_id=f"hist-{athlete_id}-{w}-{idx}",
                        athlete_id=athlete_id,
                        source="sim",
                        external_id=f"{w}-{idx}",
                        start_time=datetime(d.year, d.month, d.day, 18, 0),
                        sport_type="Run",
                        distance_m=dist,
                        moving_time_sec=dur,
                        elapsed_time_sec=dur + 20,
                        avg_hr=hr,
                        max_hr=hr + 14,
                        elevation_gain_m=10,
                        name="Training",
                    )
                )
