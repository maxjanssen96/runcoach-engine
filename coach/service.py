"""Transport-agnostic AI Running Coach service (shared by Web chat & Telegram bot).

Handles:
- Running-only security scope guard
- Quick slash-command formatting (/start, /help, /nieuw, /agenda, /sync, /vandaag, /week, /status)
- AI coach through OpenRouter or the Claude API (tool use, scoped per athlete)
- Antigravity CLI (`agy -p`) with sanitized environment & per-athlete locking
- Deterministic Dutch NL parser fallback
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from coach.claude import AICoach
from coach.connection import CoachError, UnusableAnswer, connection
from coach.guard import BLOCKED_REQUEST_REPLY, is_blocked_off_topic_request
from coach.nl_parser import parse_dutch_message
from config import BASE_DIR, Settings
from engine.adherence import compute_workout_adherence
from engine.calibration import pace_zones_from_vdot
from engine.season import goal_text, races_text
from engine.workouts import format_workout_human
from models import (
    WEEKDAY_CODES,
    WEEKDAY_NL,
    WEEKDAY_SHORT_NL,
    Activity,
    Athlete,
    PlannedWorkout,
    format_duration,
    format_pace,
    long_run_text,
)

if TYPE_CHECKING:
    from service import RunCoachService

log = logging.getLogger("runcoach.coach")

MARK_NOTE = "Past de AI-coach je schema aan, dan zie je een regel met ✅. Zonder die regel heeft de coach niets veranderd."


@dataclass
class CoachReply:
    text: str
    parse_markdown: bool = True
    workout_for_keyboard: PlannedWorkout | None = None


# Given to the AI coach, which reads raw load numbers in its prompt
PLAIN_TEXT_RULE = (
    "Gebruik gewone woorden: noem CTL, ATL, TSB, ACWR of VDOT alleen als de atleet ernaar vraagt en leg ze dan uit. "
    "Blessurerisico en voorspellingen zijn schattingen. Noem niets veilig als een grens van de app is overschreden. "
    "Peesbelasting wordt niet gemeten."
)


def _risk_word(band: str) -> str:
    return {"green": "🟢 laag", "yellow": "🟡 matig", "orange": "🟠 verhoogd", "red": "🔴 hoog"}.get(band, "onbekend")


def _load_word(acwr: float) -> str:
    if acwr < 0.80:
        return "minder dan je gewend bent"
    return "ongeveer wat je gewend bent" if acwr <= 1.25 else "meer dan je gewend bent"


def _ms_since(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


class CoachService:
    """Transport-agnostic coaching orchestrator used by both Web UI and Telegram bot."""

    def __init__(self, service: "RunCoachService", settings: Settings | None = None):
        self.service = service
        self.settings = settings or service.settings

    # --- Compact message formatters ---

    @staticmethod
    def format_workout_compact(workout: PlannedWorkout) -> str:
        """Compact, mobile-friendly summary of a single workout."""
        km = workout.estimated_distance_m / 1000.0
        lines = [f"**{workout.title}** · ~{km:.1f} km"]
        for s in workout.steps:
            if s.substeps:
                sub_parts = []
                for sub in s.substeps:
                    dur_s = (
                        f"{sub.duration_sec // 60}m"
                        if sub.duration_sec % 60 == 0
                        else f"{sub.duration_sec // 60}m{sub.duration_sec % 60}s"
                    )
                    if sub.pace_fast_sec and sub.pace_slow_sec:
                        pf = format_pace(sub.pace_fast_sec).replace("/km", "")
                        ps = format_pace(sub.pace_slow_sec).replace("/km", "")
                        sub_parts.append(f"{dur_s} @ {pf}–{ps}/km")
                    else:
                        sub_parts.append(f"{dur_s} {sub.label.lower()}")
                lines.append(f"• {s.repeat}× ({' / '.join(sub_parts)})")
            else:
                dur_s = (
                    f"{s.duration_sec // 60}m"
                    if s.duration_sec % 60 == 0
                    else f"{s.duration_sec // 60}m{s.duration_sec % 60}s"
                )
                if s.pace_fast_sec and s.pace_slow_sec:
                    pf = format_pace(s.pace_fast_sec).replace("/km", "")
                    ps = format_pace(s.pace_slow_sec).replace("/km", "")
                    lines.append(f"• {dur_s} {s.label} ({pf}–{ps}/km)")
                else:
                    lines.append(f"• {dur_s} {s.label}")
        if workout.weather_note:
            lines.append(f"🌤 {workout.weather_note}")
        return "\n".join(lines)

    def warning_lines(self, athlete: Athlete, day: date) -> str:
        """The warnings about the run on this day, to put above its description ("" when there are none)."""
        return "".join(f"⚠️ {line}\n\n" for line in self.service.run_warnings(athlete.athlete_id).get(day, []))

    def format_week_overview(self, athlete: Athlete, start: date, detailed: bool = False) -> str:
        workouts = self.service.db.list_planned_workouts(
            athlete.athlete_id, start_date=start, end_date=start + timedelta(days=6)
        )
        by_date = {w.scheduled_date: w for w in workouts}
        lines = [
            f"📅 **Weekoverzicht {athlete.name}** ({start.strftime('%d-%m')} t/m {(start + timedelta(days=6)).strftime('%d-%m')})",
            "",
        ]
        total_min = 0
        total_km = 0.0
        run_count = 0
        for i in range(7):
            d = start + timedelta(days=i)
            wd = WEEKDAY_SHORT_NL[WEEKDAY_CODES[d.weekday()]].capitalize()
            w = by_date.get(d)
            if w and w.status != "skipped":
                run_count += 1
                mins = int(round(w.total_duration_sec / 60.0))
                km = w.estimated_distance_m / 1000.0
                total_min += mins
                total_km += km
                icon = "✅" if w.status == "completed" else "🏃"
                lines.append(f"{icon} **{wd} {d.strftime('%d-%m')}:** {w.title} (~{km:.1f} km)")
        if run_count == 0:
            lines.append("🛋 Geen runs gepland deze week.")
        else:
            lines.append(f"\nTotaal: **{run_count} runs** · ~{total_min} min · ~{total_km:.1f} km")
        lines.append("Iets aanpassen? Stuur gewoon een berichtje.")
        return "\n".join(lines)

    def format_status(self, athlete: Athlete) -> str:
        snap = self.service.get_snapshot(athlete.athlete_id)
        paces = pace_zones_from_vdot(athlete.vdot)
        band_nl = _risk_word(snap.risk_band)
        ef_fast = format_pace(paces.easy_fast_sec).replace("/km", "")
        ef_slow = format_pace(paces.easy_slow_sec).replace("/km", "")
        tf_fast = format_pace(paces.threshold_fast_sec).replace("/km", "")
        tf_slow = format_pace(paces.threshold_slow_sec).replace("/km", "")
        return "\n".join(
            [
                f"📊 **Status {athlete.name}**",
                f"• Schema: {athlete.preferences.runs_per_week}×/wk · 7d: {snap.weekly_minutes_7d:.0f}m ({snap.weekly_km_7d:.1f} km)",
                f"• Deze week: {_load_word(snap.acwr)} · blessurerisico (schatting): {band_nl}",
                f"• Easy: {ef_fast}–{ef_slow}/km | Drempel: {tf_fast}–{tf_slow}/km",
            ]
        )

    def format_post_run_feedback(self, athlete: Athlete, act: Activity) -> str:
        km = act.distance_m / 1000.0
        pace = format_pace(act.avg_pace_sec_per_km)
        hr_str = f" · {act.avg_hr:.0f} bpm" if act.avg_hr else ""
        planned = self.service.db.get_workout_for_date(athlete.athlete_id, act.run_date)

        next_ws = [
            w
            for w in self.service.db.list_planned_workouts(
                athlete.athlete_id, start_date=date.today() + timedelta(days=1)
            )
            if w.status == "planned"
        ]
        next_line = ""
        if next_ws:
            nw = next_ws[0]
            wd = WEEKDAY_SHORT_NL[WEEKDAY_CODES[nw.scheduled_date.weekday()]].capitalize()
            next_line = f"\n📅 Volgende: **{wd} {nw.scheduled_date.strftime('%d-%m')}** · {nw.title}"

        if planned is not None and planned.total_duration_sec > 0:
            adh = compute_workout_adherence(planned, act)
            badge = "⭐" if adh.has_star else ("🟡" if adh.band == "yellow" else ("🟠" if adh.band == "orange" else "🔴"))
            plan_km = planned.estimated_distance_m / 1000.0
            return (
                f"{badge} **Run verwerkt · {adh.adherence_pct:.0f}% ({adh.label_nl})**\n"
                f"• Uitgevoerd: {format_duration(act.moving_time_sec)} · {km:.2f} km · {pace}{hr_str}\n"
                f"• Gepland: {format_duration(planned.total_duration_sec)} · {plan_km:.2f} km ({planned.title})\n"
                f"💬 {adh.feedback_nl}"
                f"{next_line}"
            )

        return (
            f"🏃 **Run verwerkt, {athlete.name}**\n"
            f"• {format_duration(act.moving_time_sec)} · {km:.2f} km · {pace}{hr_str}"
            f"{next_line}"
        )

    def reply_today(self, athlete: Athlete, today: date) -> CoachReply:
        w = self.service.db.get_workout_for_date(athlete.athlete_id, today)
        if not w or w.status == "skipped":
            upcoming = self.service.db.list_planned_workouts(
                athlete.athlete_id, start_date=today + timedelta(days=1)
            )
            nxt = ""
            if upcoming:
                nw = upcoming[0]
                wd = WEEKDAY_SHORT_NL[WEEKDAY_CODES[nw.scheduled_date.weekday()]].capitalize()
                nxt = f"\nVolgende: **{wd} {nw.scheduled_date.strftime('%d-%m')}** · {nw.title}"
            why = self.service.rest_reasons(athlete.athlete_id).get(today, "")
            return CoachReply(text=f"🛋 Vandaag rustdag voor {athlete.name}. {why}".rstrip() + nxt, parse_markdown=True)
        return CoachReply(text=self.warning_lines(athlete, today) + self.format_workout_compact(w), parse_markdown=True, workout_for_keyboard=w)

    # --- Antigravity CLI bridge ---

    def build_agy_prompt(self, athlete: Athlete, user_message: str) -> str:
        today = date.today()
        snap = self.service.get_snapshot(athlete.athlete_id, as_of=today)
        workouts = self.service.db.list_planned_workouts(
            athlete.athlete_id, start_date=today, end_date=today + timedelta(days=13)
        )
        p = athlete.preferences
        plan_lines = []
        for w in workouts:
            wd = WEEKDAY_SHORT_NL[WEEKDAY_CODES[w.scheduled_date.weekday()]].upper()
            plan_lines.append(
                f"  - {wd} {w.scheduled_date.isoformat()}: {w.title} (~{w.estimated_distance_m/1000:.1f} km, status={w.status})"
            )
        plan_block = "\n".join(plan_lines) if plan_lines else "  (geen trainingen gepland)"
        cli = f"python3 {BASE_DIR}/cli.py"
        scores = (
            "[--energy 1-5] [--sleep 1-5] (deze twee alleen als de atleet zelf iets over energie of slaap zegt; het horloge meet de rest)"
            if self.service.has_watch(athlete)
            else "--energy 1-5 --sleep 1-5"
        )

        return (
            f"[RunCoach Coach-chat verzoek van {athlete.name} (athlete_id={athlete.athlete_id}, horloge={athlete.watch_model})]\n"
            f"Vandaag is {today.isoformat()} ({WEEKDAY_NL[WEEKDAY_CODES[today.weekday()]]}).\n"
            f"Huidige voorkeuren: {p.runs_per_week}x/week (voorkeursdagen: {','.join(p.preferred_days)}, lange duurloop: {long_run_text(p.long_run_day)}, doel: {races_text(p) or goal_text(p.goal)}).\n"
            f"Status: CTL={snap.ctl:.1f}, ATL={snap.atl:.1f}, TSB={snap.tsb:+.1f}, ACWR={snap.acwr:.2f} ({snap.risk_band}), VDOT={athlete.vdot:.1f}.\n"
            f"Huidige geplande trainingen:\n{plan_block}\n\n"
            "HARDE VEILIGHEIDS- & SCOPEREGELS (ALTIJD VOLGEN, GEEN UITZONDERINGEN):\n"
            "- Je bent UITSLUITEND een persoonlijke hardloopcoach binnen RunCoach voor deze ene atleet.\n"
            "- Beantwoord ALLEEN vragen over hardlopen, trainingsschema's, tempo's, hartslag, herstel, slaap, blessures, voeding rond lopen en horloge-sync.\n"
            "- Voer NOOIT systeembeheer, SSH-, Linux-, netwerk-, bestands- of codewijzigingen uit.\n"
            "- Lees of wijzig GEEN bestanden, broncode, tokens, configuraties of gegevens van andere atleten.\n"
            "- Je mag UITSLUITEND de onderstaande RunCoach CLI-commando's aanroepen voor precies deze athlete_id.\n"
            "- Als een vraag buiten hardlopen/RunCoach valt (of vraagt om server-/code-acties), weiger dan beleefd in 1 korte zin.\n\n"
            "Instructies voor jou als slimme hardloopcoach:\n"
            "1. Antwoord in warm, kort en concreet Nederlands (prettig leesbaar op mobiel).\n"
            f"   {PLAIN_TEXT_RULE}\n"
            "2. Als het verzoek een schema-, dag-, frequentie-, duur-, doel- of blessure/readiness-aanpassing vereist, "
            "voer dan EERST de juiste RunCoach CLI-commando('s) uit zodat de database, webapp, iOS Agenda en Garmin/Watch direct bijgewerkt worden:\n"
            f"   - Verplaatsen: {cli} move {athlete.athlete_id} YYYY-MM-DD YYYY-MM-DD --reason \"...\"\n"
            f"   - Dag blokkeren/rustdag: {cli} block {athlete.athlete_id} YYYY-MM-DD --reason \"...\"\n"
            f"   - Max minuten op dag: {cli} max-min {athlete.athlete_id} YYYY-MM-DD <min>\n"
            f"   - Dag lichter maken: {cli} easier {athlete.athlete_id} YYYY-MM-DD\n"
            f"   - Samen hardlopen aan/uit: {cli} joint {athlete.athlete_id} YYYY-MM-DD [--off]\n"
            f"   - Loopdagen wijzigen: {cli} set-days {athlete.athlete_id} mon,wed,sun [--this-week-only]\n"
            f"   - Standaard aantal runs/week: {cli} set-runs {athlete.athlete_id} <aantal>\n"
            f"   - Readiness/pijntje/ziek: {cli} readiness {athlete.athlete_id} --soreness 0-3 [--sick] --note \"...\" {scores}\n"
            f"   - Doel instellen: {cli} goal {athlete.athlete_id} <5k|10k|half_marathon|marathon|general_fitness> [--race-date YYYY-MM-DD] [--km 26] [--extra]  (--extra = naast de bestaande wedstrijd)\n"
            f"   - Actuele context/schema lezen: {cli} context {athlete.athlete_id}\n"
            "3. Bevestig kort wat je hebt aangepast en toon het bijgewerkte overzicht als het schema veranderd is.\n\n"
            f"Bericht van {athlete.name}:\n{user_message}"
        )

    def ask_antigravity(self, athlete: Athlete, user_message: str) -> str:
        """Route a coaching message to headless Antigravity (`agy -p`) strictly scoped to RunCoach."""
        if is_blocked_off_topic_request(user_message):
            return BLOCKED_REQUEST_REPLY
        agy_path = Path(self.settings.agy_bin)
        if not self.settings.agy_enabled or not agy_path.exists():
            raise RuntimeError("agy_unavailable")

        prompt = self.build_agy_prompt(athlete, user_message)
        cmd = [
            str(agy_path),
            "-p",
            prompt,
            "--output-format",
            "json",
            "--model",
            self.settings.agy_model,
            "--print-timeout",
            f"{self.settings.agy_timeout_sec}s",
        ]
        if athlete.telegram_conversation_id:
            cmd.extend(["--conversation", athlete.telegram_conversation_id])

        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("SSH_AUTH_SOCK", "SSH_AGENT_PID")
            and not k.startswith("RUNCOACH_")
            and not k.startswith("STRAVA_")
        }
        agy_lock = self.service._agy_lock_for(athlete.athlete_id)
        with agy_lock:
            proc = subprocess.run(
                cmd,
                cwd=str(BASE_DIR),
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=self.settings.agy_timeout_sec + 30,
            )

        parsed: dict[str, Any] | None = None
        for line in reversed(proc.stdout.splitlines()):
            s = line.strip()
            if s.startswith("{") and s.endswith("}"):
                try:
                    parsed = json.loads(s)
                    break
                except json.JSONDecodeError:
                    continue

        if proc.returncode != 0 and not parsed:
            err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            raise RuntimeError(f"Antigravity fout: {err[-300:]}")

        if not parsed:
            return proc.stdout.strip() or "(Geen antwoord van Antigravity)"

        new_conv = parsed.get("conversation_id")
        if new_conv and new_conv != athlete.telegram_conversation_id:
            athlete.telegram_conversation_id = str(new_conv)
            self.service.db.upsert_athlete(athlete)

        response = (parsed.get("response") or "").strip()
        if not response:
            raise RuntimeError(f"Leeg Antigravity antwoord (status={parsed.get('status')})")
        return response

    # --- Local NL parser fallback ---

    def handle_with_local_parser(self, athlete: Athlete, clean: str, today: date, ai_failed: bool = False) -> CoachReply:
        """Fast deterministic Dutch fallback parser when AI backends are disabled or offline."""
        intent = parse_dutch_message(clean, today=today)

        if intent.action == "show_today":
            return self.reply_today(athlete, today)
        if intent.action == "show_week":
            return CoachReply(text=self.format_week_overview(athlete, today), parse_markdown=True)
        if intent.action == "show_status":
            return CoachReply(text=self.format_status(athlete), parse_markdown=True)

        if intent.action == "move":
            src_d: date = intent.params["from_date"]
            dst_d: date = intent.params["to_date"]
            self.service.move_workout(athlete.athlete_id, src_d, dst_d, reason=clean[:80])
            return CoachReply(
                text=(
                    f"🔄 Geregeld! Training verplaatst van {src_d.strftime('%d-%m')} naar {dst_d.strftime('%d-%m')}.\n\n"
                    + self.format_week_overview(athlete, today)
                ),
                parse_markdown=True,
            )

        if intent.action == "block":
            td: date = intent.params["target_date"]
            self.service.block_day(athlete.athlete_id, td, reason=intent.params["reason"])
            return CoachReply(
                text=(
                    f"🛋 {td.strftime('%d-%m')} staat nu als rustdag. Ik heb je week aangepast:\n\n"
                    + self.format_week_overview(athlete, today)
                ),
                parse_markdown=True,
            )

        if intent.action == "max_minutes":
            td = intent.params["target_date"]
            mins = intent.params["minutes"]
            self.service.set_day_max_minutes(athlete.athlete_id, td, mins)
            w = self.service.db.get_workout_for_date(athlete.athlete_id, td)
            if w:
                return CoachReply(
                    text=f"⏱ Aangepast naar max {mins} min op {td.strftime('%d-%m')}:\n\n" + format_workout_human(w),
                    parse_markdown=True,
                    workout_for_keyboard=w,
                )
            return CoachReply(text=f"⏱ Tijdslimiet van {mins} min opgeslagen voor {td.strftime('%d-%m')}.", parse_markdown=True)

        if intent.action == "joint_run":
            td = intent.params["target_date"]
            en = bool(intent.params.get("enabled", True))
            partner, question = self.service.pick_joint_partner(athlete.athlete_id, td, clean, en)
            if not partner:
                return CoachReply(text=question, parse_markdown=False)
            try:
                w_a, _ = self.service.set_joint_run_day(athlete.athlete_id, partner.athlete_id, td, enabled=en)
            except ValueError as exc:
                return CoachReply(text=str(exc), parse_markdown=False)
            if en:
                detail = f"\n\n{format_workout_human(w_a)}" if w_a else ""
                return CoachReply(
                    text=f"🤝 Samenloop met {partner.name} op {td.strftime('%d-%m')} ingeschakeld! Beide schema's zijn gesynchroniseerd.{detail}",
                    parse_markdown=True,
                    workout_for_keyboard=w_a,
                )
            return CoachReply(
                text=f"🔀 Samenloop op {td.strftime('%d-%m')} uitgeschakeld. Beide schema's zijn weer apart berekend.\n\n"
                + self.format_week_overview(athlete, today),
                parse_markdown=True,
            )

        if intent.action == "easier":
            td = intent.params["target_date"]
            self.service.make_day_easier(athlete.athlete_id, td)
            w = self.service.db.get_workout_for_date(athlete.athlete_id, td)
            if w:
                return CoachReply(
                    text=f"😴 Ik heb {td.strftime('%d-%m')} rustiger gemaakt:\n\n" + format_workout_human(w),
                    parse_markdown=True,
                    workout_for_keyboard=w,
                )
            return CoachReply(text=f"😴 {td.strftime('%d-%m')} is verlicht.", parse_markdown=True)

        if intent.action == "set_days":
            wds = intent.params["weekdays"]
            perm = intent.params["permanent"]
            self.service.set_preferred_weekdays(athlete.athlete_id, wds, permanent=perm)
            labels = ", ".join(WEEKDAY_NL[d] for d in wds)
            scope = "voortaan standaard" if perm else "voor komende week"
            return CoachReply(
                text=f"📅 Top! Ik plan je trainingen {scope} op: {labels}.\n\n" + self.format_week_overview(athlete, today),
                parse_markdown=True,
            )

        if intent.action == "readiness":
            # With a watch only what the athlete says himself counts, not the parser's estimate
            scores = intent.params["stated"] if self.service.has_watch(athlete) else intent.params
            _, snap = self.service.log_readiness(
                athlete_id=athlete.athlete_id,
                energy=scores.get("energy"),
                soreness=intent.params["soreness"],
                sleep_quality=scores.get("sleep_quality"),
                sick=intent.params["sick"],
                note=intent.params["note"],
                keep_complaints=intent.params["soreness"] > 0,  # only "I feel great" cancels an earlier report
            )
            extra = (
                "Neem vooral rust en forceer niets — ik heb extra herstel ingepland."
                if (intent.params["sick"] or intent.params["soreness"] >= 2)
                else "Je schema is direct bijgewerkt op basis van hoe je je voelt."
            )
            return CoachReply(
                text=(
                    f"🩺 Genoteerd (blessurerisico nu, geschat: {_risk_word(snap.risk_band)}). {extra}{self.service.unplanned_note(athlete.athlete_id)}\n\n"
                    + self.format_week_overview(athlete, today)
                ),
                parse_markdown=True,
            )

        if intent.action == "goal":
            gt = intent.params["goal_type"]
            rd = intent.params["race_date"]
            try:
                self.service.set_goal(athlete.athlete_id, gt, race_date=rd, extra=bool(intent.params.get("extra")),
                                      distance_km=intent.params.get("distance_km"))
            except ValueError as exc:
                return CoachReply(text=f"Er is niets veranderd: {exc}", parse_markdown=False)
            rd_txt = f" op {rd.isoformat()}" if rd else ""
            prefs = self.service.db.get_athlete(athlete.athlete_id).preferences
            stored = next((r for r in prefs.all_races() if r.race_date == rd), prefs.goal)
            races = races_text(prefs)
            if races:
                rd_txt += f". Al je wedstrijden: {races}"
            return CoachReply(
                text=(
                    f"🎯 Nieuw doel ingesteld: {goal_text(stored).upper()}{rd_txt}! Periodisering en taper zijn direct verwerkt.\n\n"
                    + self.format_week_overview(athlete, today)
                ),
                parse_markdown=True,
            )

        ai_on = connection(self.settings) is not None or (self.settings.agy_enabled and Path(self.settings.agy_bin).exists())
        if ai_failed:
            lead = "De AI-coach geeft nu geen antwoord. Ik begrijp nu alleen vaste opdrachten."
        elif ai_on:
            lead = "Ik begreep dat niet helemaal 🤔"
        else:
            lead = "De AI-coach is niet gekoppeld. Ik begrijp nu alleen vaste opdrachten."
        if (ai_failed or not ai_on) and any(
            u["is_admin"] and u["athlete_id"] == athlete.athlete_id for u in self.service.db.list_users()
        ):
            what = "Bekijk de fout" if ai_failed else "Koppel hem"
            lead += f" {what} in de app bij Instellingen > Koppelingen."
        return CoachReply(
            text=(
                lead + " Probeer bijv.:\n"
                "• 'Verplaats vandaag naar morgen'\n"
                "• 'Ik kan donderdag niet'\n"
                "• 'Deze week wil ik ma, wo en zo lopen'\n"
                "• 'Zware benen' of /help"
            ),
            parse_markdown=True,
        )

    # --- Unified message entrypoint ---

    def _mark_note(self) -> str:
        """How to tell a real change from a claim; only the OpenRouter coach always marks its changes."""
        conn = connection(self.settings)
        return f"\n\n{MARK_NOTE}" if conn and conn.service == "openrouter" else ""

    def handle_message(
        self,
        athlete: Athlete,
        text: str,
        use_agy: bool = True,
        today: date | None = None,
    ) -> CoachReply:
        """Process a slash command or free-form Dutch coaching message for a resolved athlete."""
        clean = text.strip()
        low = clean.lower()
        today = today or date.today()

        if low.startswith("/start") or low.startswith("/help"):
            return CoachReply(
                text=(
                    f"Hoi {athlete.name}! Ik ben jouw slimme hardloopcoach 🏃\n\n"
                    "Elke maandagochtend stuur ik je het complete weekoverzicht.\n\n"
                    "Snelle commando's:\n"
                    "• /week — Overzicht komende 7 dagen\n"
                    "• /vandaag — Workout van vandaag (met snelle knoppen)\n"
                    "• /status — Belasting, geschat risico & tempo's\n"
                    "• /agenda — iOS Agenda abonnementslink\n"
                    "• /sync — Synchroniseer Strava & horloge nu\n"
                    "• /nieuw — Start een nieuw coach-gesprek\n\n"
                    "Of praat gewoon vrij met me in het Nederlands:\n"
                    "• 'Deze week wil ik 3 keer lopen: ma, wo en za'\n"
                    "• 'Ik kan donderdag niet en heb vrijdag maar 30 min'\n"
                    "• 'Mijn kuit voelt stijf na gisteren, wat is slim?'\n"
                    "• 'Ik wil trainen voor een 10K op 2027-05-10'"
                    + self._mark_note()
                ),
                parse_markdown=False,
            )

        if low.startswith("/nieuw") or low.startswith("/reset"):
            athlete.telegram_conversation_id = None
            self.service.db.upsert_athlete(athlete)
            text = "🆕 Nieuw coach-gesprek gestart! Waarmee kan ik je helpen?" + self._mark_note()
            return CoachReply(text=text, parse_markdown=False)

        if low.startswith("/agenda"):
            ics_url = f"{self.settings.public_base_url}/calendar/{athlete.athlete_id}/{athlete.ics_token}.ics"
            webcal = ics_url.replace("https://", "webcal://").replace("http://", "webcal://")
            return CoachReply(
                text=(
                    f"📅 iOS Agenda-koppeling voor {athlete.name}:\n\n"
                    f"Open op je iPhone (of Agenda → Agenda's → Voeg agenda-abonnement toe):\n"
                    f"{webcal}\n\n"
                    f"(HTTPS-link: {ics_url})"
                ),
                parse_markdown=False,
            )

        if low.startswith("/sync"):
            res = self.service.sync_athlete(athlete.athlete_id)
            return CoachReply(
                text=(
                    f"☁️ Sync klaar voor {athlete.name}: {len(res['new_activities'])} nieuwe runs, "
                    f"14-daags schema bijgewerkt."
                ),
                parse_markdown=False,
            )

        if low.startswith("/vandaag"):
            return self.reply_today(athlete, today)

        if low.startswith("/week"):
            return CoachReply(text=self.format_week_overview(athlete, today, detailed=True), parse_markdown=True)

        if low.startswith("/status"):
            return CoachReply(text=self.format_status(athlete), parse_markdown=True)

        if is_blocked_off_topic_request(clean):
            return CoachReply(text=BLOCKED_REQUEST_REPLY, parse_markdown=False)

        ai_failed = False
        if conn := connection(self.settings):
            started = time.monotonic()
            try:
                coach = AICoach(self.service, self.settings)
                answer = coach.ask(athlete, clean)
            except Exception as exc:
                ai_failed = True
                reason = str(exc) if isinstance(exc, CoachError) else f"Onverwachte fout ({type(exc).__name__})."
                log.warning("AI coach failed for %s: %s", athlete.athlete_id, reason)
                self.service.db.log_sync(conn.log_name, "fallback", reason, athlete.athlete_id, _ms_since(started))
                if isinstance(exc, UnusableAnswer):
                    return CoachReply(text=f"{reason} Er is niets aan je schema veranderd.", parse_markdown=False)
            else:
                # The plan may have changed already: a failing log must not run the message a second time
                try:
                    status = "fallback" if coach.problem else "ok"
                    self.service.db.log_sync(conn.log_name, status, coach.problem or "Antwoord gegeven.", athlete.athlete_id, _ms_since(started))
                except Exception as exc:
                    log.warning("AI coach answer not logged: %s", type(exc).__name__)
                return CoachReply(text=answer, parse_markdown=True)

        # agy has no zero-retention setting, so a runner linked through OpenRouter never falls back to it
        if use_agy and not (conn and conn.service == "openrouter") and self.settings.agy_enabled and Path(self.settings.agy_bin).exists():
            try:
                return CoachReply(text=self.ask_antigravity(athlete, clean), parse_markdown=True)
            except Exception as exc:
                log.warning("Antigravity coach failed for %s: %s", athlete.athlete_id, exc)
                # A process error quotes its command line, and that holds the chat
                reason = type(exc).__name__ if isinstance(exc, subprocess.SubprocessError) else str(exc)
                self.service.db.log_sync("telegram_agy", "fallback", reason, athlete.athlete_id)

        return self.handle_with_local_parser(athlete, clean, today, ai_failed)
