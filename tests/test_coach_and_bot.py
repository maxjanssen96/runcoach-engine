"""Modular RunCoach test suite: AI Coach Service & Telegram Bot."""

from __future__ import annotations
from datetime import date, datetime, timedelta
from bot.nl_parser import parse_dutch_message
from bot.telegram_coach import TelegramCoachBot
from models import Activity
from tests.base import RunCoachTestCase

class CoachAndBotTests(RunCoachTestCase):

    def test_multi_bot_routing_daily_morning_reminders_and_dedup(self) -> None:
        from dataclasses import replace

        # 1. Cross-source deduplication: Strava archive (UTC) + Intervals.icu (CET +1h) -> single richer Intervals row
        self.db.upsert_activity(
            Activity(
                activity_id="strava-dup-1",
                athlete_id="runner_b",
                source="strava_archive",
                external_id="s1",
                start_time=datetime(2026, 11, 22, 10, 20, 15),
                sport_type="Run",
                distance_m=8022.4,
                moving_time_sec=3267,
                elapsed_time_sec=3280,
                avg_hr=163.0,
                name="Run",
            )
        )
        self.db.upsert_activity(
            Activity(
                activity_id="iv-dup-1",
                athlete_id="runner_b",
                source="intervals",
                external_id="i1",
                start_time=datetime(2026, 11, 22, 11, 20, 15),
                sport_type="Run",
                distance_m=8022.4,
                moving_time_sec=3268,
                elapsed_time_sec=3280,
                avg_hr=163.0,
                name="Utrecht - 3.2K Assessment",
            )
        )
        evi_acts = self.db.list_activities("runner_b")
        self.assertEqual(len(evi_acts), 1)
        self.assertEqual(evi_acts[0].source, "intervals")

        # 2. Per-athlete Telegram bot token routing & auto-binding for Evi's dedicated bot
        multi_settings = replace(
            self.settings,
            telegram_bot_token="111:MAX_TOKEN",
            telegram_bot_tokens={"runner_b": "222:EVI_TOKEN"},
        )
        self.assertEqual(multi_settings.token_for_athlete("runner_a"), "111:MAX_TOKEN")
        self.assertEqual(multi_settings.token_for_athlete("runner_b"), "222:EVI_TOKEN")

        evi_bot = TelegramCoachBot(
            self.service, multi_settings, token_override="222:EVI_TOKEN", bound_athlete_id="runner_b"
        )
        # First /start on Evi's personal bot auto-links her chat_id to 'runner_b'
        reply, _, _ = evi_bot.handle_text_message("777888", "/start", use_agy=False)
        self.assertIn("Runner B", reply)
        evi_after = self.db.get_athlete("runner_b")
        assert evi_after
        self.assertEqual(evi_after.telegram_chat_id, "777888")
        # Link Max too and disable shadow_mode so both receive morning reminders when planned
        max_a = self.db.get_athlete("runner_a")
        assert max_a
        max_a.telegram_chat_id = "555666"
        max_a.shadow_mode = False
        self.db.upsert_athlete(max_a)

        # 3. Daily morning reminders: only send to athletes with a planned run on target_date, via their own bot token!
        as_of = date(2026, 12, 16)
        self._seed_history("runner_b", as_of - timedelta(days=2), weeks=4)
        self._seed_history("runner_a", as_of - timedelta(days=2), weeks=4)
        self.service.recalculate_plan("runner_b", as_of=as_of, fetch_weather=False, sync_external_calendar=False, push_to_watch=False)
        self.service.recalculate_plan("runner_a", as_of=as_of, fetch_weather=False, sync_external_calendar=False, push_to_watch=False)

        # Find a date where Evi has a planned run, and block Max on that date (rest day)
        evi_plan = self.db.list_planned_workouts("runner_b", start_date=as_of)
        self.assertTrue(len(evi_plan) > 0)
        run_day = evi_plan[0].scheduled_date
        self.service.block_day("runner_a", run_day, reason="Rustdag test")

        sent_calls: list[tuple[str, str, str]] = []
        dispatcher = TelegramCoachBot(self.service, multi_settings)

        def _fake_send(chat_id: str, text: str, reply_markup=None, parse_html=False, token_override=None):
            sent_calls.append((chat_id, token_override or "", text))

        dispatcher.send_message = _fake_send  # type: ignore[method-assign]
        n_sent = dispatcher.send_daily_morning_reminders(target_date=run_day)
        self.assertEqual(n_sent, 1)
        self.assertEqual(len(sent_calls), 1)
        self.assertEqual(sent_calls[0][0], "777888")
        self.assertEqual(sent_calls[0][1], "222:EVI_TOKEN")
        self.assertIn("Goedemorgen Runner B", sent_calls[0][2])

    def test_telegram_bot_agy_prompt_and_fallback_flows(self) -> None:
        today = date(2026, 12, 10)
        self.assertEqual(parse_dutch_message("verplaats vandaag naar morgen", today).action, "move")
        self.assertEqual(parse_dutch_message("ik kan donderdag niet lopen", today).action, "block")

        bot = TelegramCoachBot(self.service, self.settings)
        reply, _, _ = bot.handle_text_message("999111", "/koppel runner_b", use_agy=False)
        self.assertIn("Runner B", reply)

        self.service.recalculate_plan(
            "runner_b", fetch_weather=False, sync_external_calendar=False, push_to_watch=False
        )
        evi = self.db.get_athlete("runner_b")
        assert evi
        # Verify Antigravity prompt includes live athlete context & CLI commands
        agy_prompt = bot._build_agy_prompt(evi, "Ik wil volgende week 3 keer lopen")
        self.assertIn("athlete_id=runner_b", agy_prompt)
        self.assertIn("cli.py set-runs runner_b", agy_prompt)
        self.assertIn("2x/week", agy_prompt)

        rep_week, _, _ = bot.handle_text_message("999111", "/week", use_agy=False)
        self.assertIn("Weekoverzicht", rep_week)
        self.assertRegex(rep_week, r"[23] runs")

        rep_status, _, _ = bot.handle_text_message("999111", "/status", use_agy=False)
        self.assertIn("ACWR", rep_status)

        rep_move, _, _ = bot.handle_text_message("999111", "ik heb morgen maar 30 min", use_agy=False)
        self.assertIn("30 min", rep_move)

    def test_decoupled_coach_service_without_telegram(self) -> None:
        from coach import BLOCKED_REQUEST_REPLY, CoachService

        coach = CoachService(self.service, self.settings)
        athlete = self.db.get_athlete("runner_b")
        assert athlete is not None

        # Blocked off-topic host/system command
        blocked = coach.handle_message(athlete, "Voer sudo systemctl restart uit", use_agy=False)
        self.assertEqual(blocked.text, BLOCKED_REQUEST_REPLY)

        # Slash commands work directly via CoachService
        status_rep = coach.handle_message(athlete, "/status", use_agy=False)
        self.assertIn("VDOT", status_rep.text)

        week_rep = coach.handle_message(athlete, "/week", use_agy=False)
        self.assertIn("Weekoverzicht", week_rep.text)

        # Local NL fallback works directly via CoachService
        nl_rep = coach.handle_message(athlete, "Ik ben ziek vandaag", use_agy=False)
        self.assertIn("Genoteerd", nl_rep.text)
