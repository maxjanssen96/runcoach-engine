"""Interactive multi-user Telegram Running Coach bot (transport layer).

Coaching intelligence, scope guards, Claude API, Antigravity CLI bridge and Dutch NL
fallback live in `coach.service.CoachService` so Web UI and Telegram share one clean core.
"""

from __future__ import annotations

import html
import logging
import re
import threading
import time
from datetime import date, timedelta
from typing import Any

import requests

from coach.guard import is_blocked_off_topic_request
from coach.service import CoachService
from config import Settings
from models import Activity, Athlete, PlannedWorkout
from service import RunCoachService

log = logging.getLogger("runcoach.bot.telegram")


def _markdown_to_tg_html(text: str) -> str:
    """Convert common Markdown constructs to Telegram-safe HTML."""
    inline_codes: list[str] = []

    def _repl_inline(m: re.Match[str]) -> str:
        idx = len(inline_codes)
        inline_codes.append(f"<code>{html.escape(m.group(1))}</code>")
        return f"\x00CODE{idx}\x00"

    text = re.sub(r"`([^`\n]+)`", _repl_inline, text)
    text = html.escape(text)
    text = re.sub(r"(?m)^#{1,6}\s+(.+)$", r"<b>\1</b>", text)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    for idx, snippet in enumerate(inline_codes):
        text = text.replace(f"\x00CODE{idx}\x00", snippet)
    return text


class TelegramCoachBot:
    def __init__(
        self,
        service: RunCoachService,
        settings: Settings | None = None,
        token_override: str | None = None,
        bound_athlete_id: str | None = None,
    ):
        self.service = service
        self.settings = settings or service.settings
        self.coach = CoachService(service, self.settings)
        self.bound_athlete_id = bound_athlete_id.strip().lower() if bound_athlete_id else None
        self.token = (token_override or self.settings.telegram_bot_token).strip()
        self.api_base = f"https://api.telegram.org/bot{self.token}" if self.token else ""
        self._offset = 0
        self._agy_lock = threading.Lock()

    # --- Telegram Bot API transport ---

    def _api(
        self,
        method: str,
        payload: dict | None = None,
        timeout: int = 35,
        token_override: str | None = None,
    ) -> dict:
        tok = (token_override or self.token).strip()
        if not tok:
            raise RuntimeError("RUNCOACH_TELEGRAM_BOT_TOKEN is niet ingesteld.")
        resp = requests.post(
            f"https://api.telegram.org/bot{tok}/{method}",
            json=payload or {},
            timeout=timeout,
        )
        resp.raise_for_status()
        return resp.json()

    def send_typing(self, chat_id: str) -> None:
        try:
            self._api("sendChatAction", {"chat_id": chat_id, "action": "typing"}, timeout=10)
        except Exception:
            pass

    def send_message(
        self,
        chat_id: str,
        text: str,
        reply_markup: dict | None = None,
        parse_html: bool = False,
        token_override: str | None = None,
    ) -> None:
        body = _markdown_to_tg_html(text) if parse_html else text
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": body[:4000],
            "disable_web_page_preview": True,
        }
        if parse_html:
            payload["parse_mode"] = "HTML"
        if reply_markup:
            payload["reply_markup"] = reply_markup
        try:
            self._api("sendMessage", payload, timeout=20, token_override=token_override)
        except Exception:
            if parse_html:
                payload.pop("parse_mode", None)
                payload["text"] = text[:4000]
                self._api("sendMessage", payload, timeout=20, token_override=token_override)
            else:
                raise

    def send_to_athlete(
        self,
        athlete: Athlete,
        text: str,
        reply_markup: dict | None = None,
        parse_html: bool = False,
    ) -> bool:
        """Send a message to an athlete using their dedicated bot token if configured."""
        if not athlete.telegram_chat_id:
            return False
        tok = self.settings.token_for_athlete(athlete.athlete_id) or self.token
        if not tok:
            return False
        self.send_message(
            athlete.telegram_chat_id,
            text,
            reply_markup=reply_markup,
            parse_html=parse_html,
            token_override=tok,
        )
        return True

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        try:
            self._api("answerCallbackQuery", {"callback_query_id": callback_id, "text": text[:180]}, timeout=10)
        except Exception:
            pass

    def set_bot_commands(self) -> None:
        commands = [
            {"command": "week", "description": "Weekoverzicht komende 7 dagen"},
            {"command": "vandaag", "description": "Workout van vandaag met snelle knoppen"},
            {"command": "status", "description": "Conditie (CTL/ATL/ACWR), VDOT & zones"},
            {"command": "agenda", "description": "iOS Agenda abonnementslink"},
            {"command": "sync", "description": "Synchroniseer Strava & horloge nu"},
            {"command": "nieuw", "description": "Start nieuw coach-gesprek"},
            {"command": "help", "description": "Uitleg & voorbeelden"},
        ]
        try:
            self._api("setMyCommands", {"commands": commands}, timeout=15)
        except Exception:
            pass

    # --- Inline keyboards ---

    def _workout_keyboard(self, workout: PlannedWorkout) -> dict:
        d = workout.scheduled_date.isoformat()
        aid = workout.athlete_id
        return {
            "inline_keyboard": [
                [
                    {"text": "✅ Gedaan", "callback_data": f"done|{aid}|{d}"},
                    {"text": "↪ +1 dag", "callback_data": f"move|{aid}|{d}|1"},
                    {"text": "😴 Lichter", "callback_data": f"easier|{aid}|{d}"},
                ],
                [
                    {"text": "⏱ Max 30m", "callback_data": f"short|{aid}|{d}|30"},
                    {"text": "❌ Sla over", "callback_data": f"skip|{aid}|{d}"},
                ],
            ]
        }

    def _weekly_briefing_keyboard(self, athlete: Athlete) -> dict:
        aid = athlete.athlete_id
        today_s = date.today().isoformat()
        return {
            "inline_keyboard": [
                [
                    {"text": "✅ Schema klopt!", "callback_data": f"week_ok|{aid}|{today_s}"},
                    {"text": "📊 Status & Zones", "callback_data": f"status|{aid}|{today_s}"},
                ],
                [
                    {"text": "📅 iOS Agenda link", "callback_data": f"agenda|{aid}|{today_s}"},
                ],
            ]
        }

    @staticmethod
    def _post_run_feedback_keyboard(athlete_id: str, act: Activity) -> dict:
        d_s = act.run_date.isoformat()
        return {
            "inline_keyboard": [
                [
                    {"text": "😊 Makkelijk", "callback_data": f"rpe|{athlete_id}|{d_s}|3"},
                    {"text": "💪 Precies goed", "callback_data": f"rpe|{athlete_id}|{d_s}|5"},
                    {"text": "🥵 Zwaar / pijntje", "callback_data": f"rpe|{athlete_id}|{d_s}|8"},
                ]
            ]
        }

    # --- Delegated formatting & coaching compatibility methods ---

    @classmethod
    def is_blocked_off_topic_request(cls, user_message: str) -> bool:
        return is_blocked_off_topic_request(user_message)

    def _format_workout_compact(self, workout: PlannedWorkout) -> str:
        return self.coach.format_workout_compact(workout)

    def _format_week_overview(self, athlete: Athlete, start: date, detailed: bool = False) -> str:
        return self.coach.format_week_overview(athlete, start, detailed=detailed)

    def _format_status(self, athlete: Athlete) -> str:
        return self.coach.format_status(athlete)

    def format_post_run_feedback(self, athlete: Athlete, act: Activity) -> str:
        return self.coach.format_post_run_feedback(athlete, act)

    def _build_agy_prompt(self, athlete: Athlete, user_message: str) -> str:
        return self.coach.build_agy_prompt(athlete, user_message)

    def _ask_antigravity(self, athlete: Athlete, user_message: str) -> str:
        return self.coach.ask_antigravity(athlete, user_message)

    def _handle_with_local_parser(
        self, athlete: Athlete, clean: str, today: date
    ) -> tuple[str, dict | None]:
        rep = self.coach.handle_with_local_parser(athlete, clean, today)
        kb = self._workout_keyboard(rep.workout_for_keyboard) if rep.workout_for_keyboard else None
        return (rep.text, kb)

    # --- Notification delivery (Web Push first, Telegram fallback) ---

    def _has_web_push(self, athlete_id: str) -> bool:
        try:
            return len(self.service.db.list_push_subscriptions(athlete_id)) > 0
        except Exception:
            return False

    def _deliver_notification(
        self,
        athlete: Athlete,
        title: str,
        tg_text: str,
        push_body: str,
        kind: str = "info",
        url: str = "/?tab=notifications",
        reply_markup: dict | None = None,
    ) -> bool:
        """Route notifications to Web Push if enabled for this athlete (suppressing Telegram),
        otherwise fall back to Telegram while logging into the in-app inbox."""
        if self._has_web_push(athlete.athlete_id):
            from integrations.web_push import WebPushManager

            wp = WebPushManager(
                self.service.db,
                self.service.settings.db_path.parent,
                subject=self.service.settings.vapid_subject,
            )
            res = wp.send_to_athlete(athlete.athlete_id, title=title, body=push_body, kind=kind, url=url)
            if res.get("sent", 0) > 0:
                return True
            if athlete.telegram_chat_id and not str(athlete.telegram_chat_id).startswith("web-"):
                return self.send_to_athlete(athlete, tg_text, reply_markup=reply_markup, parse_html=True)
            return False

        try:
            self.service.db.add_notification(athlete.athlete_id, title=title, body=push_body, kind=kind, url=url)
        except Exception:
            pass
        if athlete.telegram_chat_id and str(athlete.telegram_chat_id).startswith("web-"):
            return False
        return self.send_to_athlete(athlete, tg_text, reply_markup=reply_markup, parse_html=True)

    def notify_new_runs(self, athlete: Athlete, new_activities: list[Activity]) -> int:
        """Send post-run adherence feedback via Web Push (if enabled) or Telegram."""
        if athlete.shadow_mode:
            return 0
        has_push = self._has_web_push(athlete.athlete_id)
        tok = self.settings.token_for_athlete(athlete.athlete_id) or self.token
        if not has_push and (not tok or not athlete.telegram_chat_id):
            return 0
        sent = 0
        today = date.today()
        for act in new_activities:
            if act.sport_type.lower() not in ("run", "trailrun", "virtualrun", "treadmill"):
                continue
            if (today - act.run_date).days > 2:
                continue
            fb = self.format_post_run_feedback(athlete, act)
            plain = re.sub(r"\*\*(.+?)\*\*", r"\1", fb)
            lines = [ln.strip() for ln in plain.splitlines() if ln.strip()]
            title = lines[0] if lines else f"Run verwerkt · {athlete.name}"
            body = "\n".join(lines[1:]) if len(lines) > 1 else plain
            if self._deliver_notification(
                athlete,
                title=title,
                tg_text=fb,
                push_body=body,
                kind="run",
                url=f"/?athlete={athlete.athlete_id}&tab=recovery",
                reply_markup=self._post_run_feedback_keyboard(athlete.athlete_id, act),
            ):
                sent += 1
        return sent

    # --- Message & callback handling ---

    def handle_text_message(
        self,
        chat_id: str,
        text: str,
        use_agy: bool = True,
        source: str = "telegram",
    ) -> tuple[str, dict | None, bool]:
        """Process a Telegram command or Dutch coaching message.

        Returns (reply_text, reply_markup, parse_as_html).
        """
        clean = text.strip()
        low = clean.lower()
        is_web = (source == "web") or str(chat_id).startswith("web-")

        if not is_web:
            allowed = self.settings.telegram_allowed_chat_ids
            if allowed and str(chat_id) not in allowed:
                return ("⛔ Deze chat heeft geen toegang tot RunCoach.", None, False)

        if not is_web and low.startswith("/koppel"):
            parts = low.split()
            if len(parts) < 2:
                if self.bound_athlete_id:
                    aid = self.bound_athlete_id
                else:
                    names = ", ".join(a.athlete_id for a in self.service.db.list_athletes())
                    return (f"Gebruik: /koppel <naam> (beschikbaar: {names})", None, False)
            else:
                aid = parts[1]
            if self.bound_athlete_id and aid != self.bound_athlete_id:
                return (
                    f"⛔ Deze persoonlijke bot hoort bij profiel '{self.bound_athlete_id}'.",
                    None,
                    False,
                )
            athlete = self.service.db.get_athlete(aid)
            if not athlete:
                return (f"Onbekend profiel '{aid}'.", None, False)
            athlete.telegram_chat_id = str(chat_id)
            self.service.db.upsert_athlete(athlete)
            return (
                f"✅ Gekoppeld aan profiel **{athlete.name}** ({athlete.watch_model})!\n\n"
                "• Elke ochtend krijg je een bericht als er die dag een run gepland staat.\n"
                "• Elke maandagochtend krijg je het complete weekoverzicht.\n"
                "• Tussendoor kun je me gewoon een bericht sturen in het Nederlands.",
                None,
                True,
            )

        athlete = None if is_web else self.service.db.get_athlete_by_chat_id(str(chat_id))
        if self.bound_athlete_id:
            bound_a = self.service.db.get_athlete(self.bound_athlete_id)
            if bound_a:
                if not is_web and bound_a.telegram_chat_id != str(chat_id):
                    if not bound_a.telegram_chat_id or str(bound_a.telegram_chat_id).startswith("web-"):
                        bound_a.telegram_chat_id = str(chat_id)
                        self.service.db.upsert_athlete(bound_a)
                athlete = bound_a
        if not athlete:
            names = ", ".join(a.athlete_id for a in self.service.db.list_athletes())
            return (
                f"Welkom bij RunCoach! 🏃\n"
                f"Koppel eerst je profiel met `/koppel <naam>` (beschikbaar: {names}).\n"
                f"Jouw chat_id is: `{chat_id}`",
                None,
                True,
            )

        rep = self.coach.handle_message(athlete, clean, use_agy=use_agy)
        kb = self._workout_keyboard(rep.workout_for_keyboard) if rep.workout_for_keyboard else None
        return (rep.text, kb, rep.parse_markdown)

    def handle_callback(self, callback_data: str, chat_id: str | None = None) -> tuple[str, str]:
        """Handle inline keyboard callback. Returns (toast, message_text)."""
        allowed = self.settings.telegram_allowed_chat_ids
        if chat_id and allowed and str(chat_id) not in allowed:
            return ("⛔ Geen toegang", "")
        parts = (callback_data or "").split("|")
        if len(parts) < 3:
            return ("Ongeldige actie", "")
        action = parts[0]
        aid = parts[1]
        try:
            d = date.fromisoformat(parts[2])
        except ValueError:
            return ("Ongeldige datum", "")
        if self.bound_athlete_id and aid != self.bound_athlete_id:
            return ("⛔ Ander profiel", "")
        today = date.today()
        athlete = self.service.db.get_athlete(aid)
        if chat_id and athlete and athlete.telegram_chat_id and str(athlete.telegram_chat_id) != str(chat_id):
            if not str(athlete.telegram_chat_id).startswith("web-"):
                return ("⛔ Niet geautoriseerd", "")

        if action == "week_ok":
            return ("Top, succes deze week! 💪", "✅ Super, veel loopplezier deze week! Stuur maar een berichtje als er toch iets schuift.")
        if action == "status" and athlete:
            return ("Status geladen", self._format_status(athlete))
        if action == "agenda" and athlete:
            ics_url = f"{self.settings.public_base_url}/calendar/{athlete.athlete_id}/{athlete.ics_token}.ics"
            webcal = ics_url.replace("https://", "webcal://").replace("http://", "webcal://")
            return ("Agenda-link verstuurd", f"📅 iOS Agenda-abonnement:\n{webcal}")
        if action == "rpe" and athlete:
            try:
                rpe_val = max(1, min(10, int(parts[3]))) if len(parts) > 3 else 5
            except ValueError:
                rpe_val = 5
            acts = self.service.db.list_activities(aid, since=d, until=d, running_only=True)
            if acts:
                self.service.log_activity_rpe(aid, acts[-1].activity_id, rpe_val)
            if rpe_val >= 8:
                self.service.log_readiness(aid, energy=2, soreness=2, sleep_quality=3, note="Post-run zwaar/pijntje via Telegram")
                return ("Genoteerd — herstel beschermd 🩹", "🩹 Genoteerd (zwaar/pijntje). Je komende dagen zijn direct iets rustiger gemaakt.")
            lbl = "makkelijk 😊" if rpe_val <= 3 else "precies goed 💪"
            return (f"RPE {rpe_val}/10 opgeslagen", f"✅ Gevoel ({lbl}, RPE {rpe_val}/10) opgeslagen voor {d.strftime('%d-%m')}!")
        if action == "done":
            self.service.db.update_workout_status(aid, d, "completed")
            return ("Gemarkeerd als gedaan ✅", f"✅ Training op {d.strftime('%d-%m')} gemarkeerd als afgerond!")
        if action == "move":
            delta = int(parts[3]) if len(parts) > 3 else 1
            dst = d + timedelta(days=delta)
            self.service.move_workout(aid, d, dst, reason="Verplaatst via Telegram-knop")
            overview = self._format_week_overview(athlete, today) if athlete else ""
            return (f"Verplaatst naar {dst.strftime('%d-%m')}", f"↪ Training verplaatst naar {dst.strftime('%d-%m')}.\n\n{overview}")
        if action == "easier":
            self.service.make_day_easier(aid, d, reason="Lichter via Telegram-knop")
            w = self.service.db.get_workout_for_date(aid, d)
            return ("Lichter gemaakt 😴", "😴 Aangepast naar herstelloop:\n\n" + (self._format_workout_compact(w) if w else ""))
        if action == "short":
            mins = int(parts[3]) if len(parts) > 3 else 30
            self.service.set_day_max_minutes(aid, d, mins, reason="Korter via Telegram-knop")
            w = self.service.db.get_workout_for_date(aid, d)
            return (f"Max {mins} min", f"⏱ Ingekort naar max {mins} min:\n\n" + (self._format_workout_compact(w) if w else ""))
        if action == "skip":
            self.service.block_day(aid, d, reason="Overgeslagen via Telegram-knop")
            overview = self._format_week_overview(athlete, today) if athlete else ""
            return ("Overgeslagen ❌", f"❌ {d.strftime('%d-%m')} overgeslagen. Week aangepast:\n\n{overview}")
        return ("Onbekende actie", "")

    # --- Scheduled briefings & polling ---

    def send_weekly_briefings(self) -> int:
        sent = 0
        today = date.today()
        for athlete in self.service.db.list_athletes(active_only=True):
            try:
                if athlete.shadow_mode:
                    continue
                if not self._has_web_push(athlete.athlete_id) and not athlete.telegram_chat_id:
                    continue
                overview = self._format_week_overview(athlete, today, detailed=False)
                msg = f"☀️ **Goedemorgen {athlete.name}!**\n\n{overview}"
                plain = re.sub(r"\*\*(.+?)\*\*", r"\1", overview)
                if self._deliver_notification(
                    athlete,
                    title=f"📅 Weekoverzicht {athlete.name}",
                    tg_text=msg,
                    push_body=plain,
                    kind="weekly",
                    url=f"/?athlete={athlete.athlete_id}&tab=schedule",
                    reply_markup=self._weekly_briefing_keyboard(athlete),
                ):
                    sent += 1
            except Exception as exc:
                self.service.db.log_sync("weekly_briefing", "error", str(exc), athlete.athlete_id)
        return sent

    def send_daily_morning_reminders(self, target_date: date | None = None) -> int:
        sent = 0
        today = target_date or date.today()
        for athlete in self.service.db.list_athletes(active_only=True):
            try:
                if athlete.shadow_mode:
                    continue
                if not self._has_web_push(athlete.athlete_id) and not athlete.telegram_chat_id:
                    continue
                w = self.service.db.get_workout_for_date(athlete.athlete_id, today)
                if not w or w.status != "planned":
                    continue
                compact = self._format_workout_compact(w)
                msg = f"🏃 **Goedemorgen {athlete.name} — vandaag op het programma**\n\n{compact}"
                plain = re.sub(r"\*\*(.+?)\*\*", r"\1", compact)
                if self._deliver_notification(
                    athlete,
                    title=f"🏃 Vandaag: {w.title}",
                    tg_text=msg,
                    push_body=plain,
                    kind="morning",
                    url=f"/?athlete={athlete.athlete_id}&tab=plan",
                    reply_markup=self._workout_keyboard(w),
                ):
                    sent += 1
            except Exception as exc:
                self.service.db.log_sync("daily_briefing", "error", str(exc), athlete.athlete_id)
        return sent

    def _process_message_async(self, chat_id: str, text: str) -> None:
        stop_typing = threading.Event()

        def _typing_loop() -> None:
            while not stop_typing.is_set():
                self.send_typing(chat_id)
                stop_typing.wait(4.0)

        t = threading.Thread(target=_typing_loop, daemon=True)
        t.start()
        try:
            reply, kb, as_html = self.handle_text_message(chat_id, text)
            if reply:
                self.send_message(chat_id, reply, reply_markup=kb, parse_html=as_html)
        except Exception as exc:
            log.warning("Failed to process Telegram message: %s", exc)
            self.send_message(chat_id, f"❌ Er ging iets mis: {exc}")
        finally:
            stop_typing.set()

    def _process_callback_async(self, cq: dict) -> None:
        try:
            chat_id = str(cq["message"]["chat"]["id"])
            toast, reply = self.handle_callback(cq.get("data", ""), chat_id=chat_id)
            self.answer_callback(cq["id"], toast)
            if reply:
                self.send_message(chat_id, reply, parse_html=True)
        except Exception as exc:
            log.warning("Telegram callback error: %s", exc)

    def _run_background_sync_once(self) -> None:
        for athlete in self.service.db.list_athletes(active_only=True):
            try:
                sync_res = self.service.sync_athlete(athlete.athlete_id)
                fresh_a = self.service.db.get_athlete(athlete.athlete_id) or athlete
                self.notify_new_runs(fresh_a, sync_res["new_activities"])
            except Exception as exc:
                self.service.db.log_sync("bg_sync", "error", str(exc), athlete.athlete_id)

    def poll_forever(self, run_background_sync: bool = True) -> None:
        if not self.token:
            raise RuntimeError("Stel RUNCOACH_TELEGRAM_BOT_TOKEN in om de bot te starten.")
        self.set_bot_commands()
        label = f"bot:{self.bound_athlete_id}" if self.bound_athlete_id else "default"
        log.info("RunCoach Telegram bot (%s) gestart.", label)
        last_sync_ts = 0.0
        sync_period_sec = max(300, self.settings.sync_interval_minutes * 60)
        sync_thread: threading.Thread | None = None

        while True:
            try:
                res = self._api("getUpdates", {"offset": self._offset, "timeout": 25}, timeout=35)
                for upd in res.get("result", []):
                    self._offset = max(self._offset, upd["update_id"] + 1)
                    if "message" in upd and upd["message"].get("text"):
                        chat_id = str(upd["message"]["chat"]["id"])
                        txt = upd["message"]["text"]
                        threading.Thread(
                            target=self._process_message_async,
                            args=(chat_id, txt),
                            daemon=True,
                        ).start()
                    elif "callback_query" in upd:
                        threading.Thread(
                            target=self._process_callback_async,
                            args=(upd["callback_query"],),
                            daemon=True,
                        ).start()

                if run_background_sync:
                    now = time.time()
                    if now - last_sync_ts >= sync_period_sec and (sync_thread is None or not sync_thread.is_alive()):
                        last_sync_ts = now
                        sync_thread = threading.Thread(
                            target=self._run_background_sync_once,
                            daemon=True,
                        )
                        sync_thread.start()

            except KeyboardInterrupt:
                break
            except Exception as exc:
                log.warning("Telegram bot (%s) loop error: %s", label, exc)
                time.sleep(5)


def run_all_bots_forever(service: RunCoachService) -> None:
    """Poll all configured Telegram bots (default + per-athlete bots) in one service process."""
    settings = service.settings
    bots: list[TelegramCoachBot] = []
    seen_tokens: set[str] = set()

    if settings.telegram_bot_token:
        bots.append(TelegramCoachBot(service, settings, token_override=settings.telegram_bot_token))
        seen_tokens.add(settings.telegram_bot_token)

    for aid, tok in sorted(settings.telegram_bot_tokens.items()):
        if tok and tok not in seen_tokens:
            bots.append(
                TelegramCoachBot(service, settings, token_override=tok, bound_athlete_id=aid)
            )
            seen_tokens.add(tok)

    if not bots:
        raise RuntimeError("Geen Telegram bot tokens geconfigureerd in config/env.")

    for extra_bot in bots[1:]:
        threading.Thread(
            target=extra_bot.poll_forever,
            kwargs={"run_background_sync": False},
            daemon=True,
        ).start()
    bots[0].poll_forever(run_background_sync=True)


if __name__ == "__main__":
    svc = RunCoachService()
    run_all_bots_forever(svc)
