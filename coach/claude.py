"""Claude coach: native Anthropic Messages API with tool use, scoped to one athlete.

Alternative to the Antigravity (`agy -p`) bridge. Instead of letting a CLI agent run shell commands,
Claude gets a fixed set of tools that call RunCoachService methods directly for the *bound* athlete
(the athlete_id is never a tool parameter), so it cannot touch other athletes, files or the host.

Enable with:
    RUNCOACH_COACH_PROVIDER=claude
    ANTHROPIC_API_KEY=sk-ant-...            (Claude Console API key)
    RUNCOACH_CLAUDE_MODEL=claude-sonnet-5-5 (optional)
"""

from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

import requests

from models import WEEKDAY_CODES, WEEKDAY_NL, WEEKDAY_SHORT_NL, Athlete

if TYPE_CHECKING:
    from service import RunCoachService

log = logging.getLogger("runcoach.coach.claude")

API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2023-06-01"
MAX_TOOL_ROUNDS = 6
HISTORY_MESSAGES = 12

_DATE = {"type": "string", "description": "Datum in ISO-formaat YYYY-MM-DD"}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "get_plan",
        "description": "Lees de geplande trainingen (titel, duur, afstand, status) voor een datumbereik.",
        "input_schema": {
            "type": "object",
            "properties": {"start_date": _DATE, "end_date": _DATE},
            "required": ["start_date", "end_date"],
        },
    },
    {
        "name": "move_workout",
        "description": "Verplaats de training van één datum naar een andere datum en herbereken het schema.",
        "input_schema": {
            "type": "object",
            "properties": {"from_date": _DATE, "to_date": _DATE, "reason": {"type": "string"}},
            "required": ["from_date", "to_date"],
        },
    },
    {
        "name": "block_day",
        "description": "Maak van een datum een rustdag (geen training) en herbereken het schema.",
        "input_schema": {
            "type": "object",
            "properties": {"date": _DATE, "reason": {"type": "string"}},
            "required": ["date"],
        },
    },
    {
        "name": "set_max_minutes",
        "description": "Beperk de trainingsduur op een datum tot maximaal N minuten.",
        "input_schema": {
            "type": "object",
            "properties": {"date": _DATE, "minutes": {"type": "integer", "minimum": 10, "maximum": 240}},
            "required": ["date", "minutes"],
        },
    },
    {
        "name": "make_easier",
        "description": "Maak de training op een datum een rustige herstelloop.",
        "input_schema": {"type": "object", "properties": {"date": _DATE}, "required": ["date"]},
    },
    {
        "name": "set_run_days",
        "description": "Stel de loopdagen in (mon..sun). this_week_only=true geldt alleen voor deze week.",
        "input_schema": {
            "type": "object",
            "properties": {
                "days": {"type": "array", "items": {"type": "string", "enum": list(WEEKDAY_CODES)}, "minItems": 1},
                "this_week_only": {"type": "boolean"},
            },
            "required": ["days"],
        },
    },
    {
        "name": "set_runs_per_week",
        "description": "Stel het standaard aantal runs per week in (1-7).",
        "input_schema": {
            "type": "object",
            "properties": {"count": {"type": "integer", "minimum": 1, "maximum": 7}},
            "required": ["count"],
        },
    },
    {
        "name": "log_readiness",
        "description": "Log een readiness check-in (energie, spierpijn/blessure, slaap, ziek) en pas het schema aan.",
        "input_schema": {
            "type": "object",
            "properties": {
                "energy": {"type": "integer", "minimum": 1, "maximum": 5, "description": "1 uitgeput .. 5 fris"},
                "soreness": {"type": "integer", "minimum": 0, "maximum": 3, "description": "0 geen .. 3 scherpe pijn"},
                "sleep": {"type": "integer", "minimum": 1, "maximum": 5},
                "sick": {"type": "boolean"},
                "note": {"type": "string"},
            },
            "required": ["energy", "soreness", "sleep"],
        },
    },
    {
        "name": "set_goal",
        "description": "Stel het trainingsdoel in, optioneel met wedstrijddatum en -naam.",
        "input_schema": {
            "type": "object",
            "properties": {
                "goal_type": {"type": "string", "enum": ["general_fitness", "5k", "10k", "half_marathon", "marathon"]},
                "race_date": _DATE,
                "race_name": {"type": "string"},
            },
            "required": ["goal_type"],
        },
    },
]


def is_configured(settings) -> bool:
    return getattr(settings, "coach_provider", "") == "claude" and bool(getattr(settings, "anthropic_api_key", ""))


class ClaudeCoach:
    def __init__(self, service: "RunCoachService", settings=None):
        self.service = service
        self.settings = settings or service.settings

    def _plan_lines(self, athlete_id: str, start: date, end: date) -> str:
        lines = []
        for w in self.service.db.list_planned_workouts(athlete_id, start_date=start, end_date=end):
            wd = WEEKDAY_SHORT_NL[WEEKDAY_CODES[w.scheduled_date.weekday()]].upper()
            lines.append(
                f"- {wd} {w.scheduled_date.isoformat()}: {w.title} (~{w.total_duration_sec // 60} min, "
                f"~{w.estimated_distance_m / 1000:.1f} km, status={w.status})"
            )
        return "\n".join(lines) or "(geen trainingen gepland)"

    def _system_prompt(self, athlete: Athlete) -> str:
        today = date.today()
        snap = self.service.get_snapshot(athlete.athlete_id, as_of=today)
        p = athlete.preferences
        return (
            "Je bent de persoonlijke hardloopcoach in RunCoach voor één atleet. Antwoord in warm, kort en concreet "
            "Nederlands, prettig leesbaar op mobiel.\n"
            "Regels:\n"
            "- Beantwoord alleen vragen over hardlopen, trainingsschema, tempo's, hartslag, herstel, slaap, "
            "blessures, voeding rond lopen en horloge-sync. Weiger andere onderwerpen beleefd in één zin.\n"
            "- Wil de atleet iets aan het schema veranderen, gebruik dan de tools (die herberekenen het schema) "
            "en bevestig daarna kort wat er veranderd is. Verzin geen wijzigingen die je niet via een tool deed.\n"
            "- Bij pijn of blessure: wees voorzichtig, adviseer rust/minder belasting en bij aanhoudende of "
            "scherpe pijn een arts of fysiotherapeut.\n\n"
            f"Vandaag: {today.isoformat()} ({WEEKDAY_NL[WEEKDAY_CODES[today.weekday()]]}).\n"
            f"Atleet: {athlete.name} (horloge: {athlete.watch_model}).\n"
            f"Voorkeuren: {p.runs_per_week}x/week, dagen {','.join(p.preferred_days)}, "
            f"lange duurloop {p.long_run_day or 'geen voorkeur'}, doel {p.goal.goal_type}"
            f"{' op ' + p.goal.race_date.isoformat() if p.goal.race_date else ''}.\n"
            f"Status: CTL={snap.ctl:.1f}, ATL={snap.atl:.1f}, TSB={snap.tsb:+.1f}, ACWR={snap.acwr:.2f} "
            f"({snap.risk_band}), VDOT={athlete.vdot:.1f}.\n"
            f"Geplande trainingen komende 14 dagen:\n{self._plan_lines(athlete.athlete_id, today, today + timedelta(days=13))}"
        )

    def _history(self, athlete_id: str, current: str) -> list[dict[str, Any]]:
        rows = list(reversed(self.service.db.list_coach_messages(athlete_id, limit=HISTORY_MESSAGES + 1)))
        if rows and rows[-1].get("role") == "user" and rows[-1].get("content") == current:
            rows = rows[:-1]
        turns: list[dict[str, Any]] = []
        for r in rows[-HISTORY_MESSAGES:]:
            role = "user" if r.get("role") == "user" else "assistant"
            text = str(r.get("content") or "").strip()
            if not text:
                continue
            if turns and turns[-1]["role"] == role:
                turns[-1]["content"] += "\n\n" + text
            else:
                turns.append({"role": role, "content": text})
        while turns and turns[0]["role"] != "user":
            turns.pop(0)
        if turns and turns[-1]["role"] == "user":
            turns[-1]["content"] += "\n\n" + current
        else:
            turns.append({"role": "user", "content": current})
        return turns

    def _run_tool(self, athlete_id: str, name: str, args: dict[str, Any]) -> str:
        svc = self.service

        def _d(k: str) -> date:
            return date.fromisoformat(str(args[k]))

        if name == "get_plan":
            return self._plan_lines(athlete_id, _d("start_date"), _d("end_date"))
        if name == "move_workout":
            svc.move_workout(athlete_id, _d("from_date"), _d("to_date"), args.get("reason") or "Verplaatst via coach")
            return f"OK: training verplaatst van {args['from_date']} naar {args['to_date']}."
        if name == "block_day":
            svc.block_day(athlete_id, _d("date"), args.get("reason") or "Rustdag via coach")
            return f"OK: {args['date']} is nu een rustdag."
        if name == "set_max_minutes":
            svc.set_day_max_minutes(athlete_id, _d("date"), int(args["minutes"]))
            return f"OK: {args['date']} maximaal {int(args['minutes'])} min."
        if name == "make_easier":
            svc.make_day_easier(athlete_id, _d("date"))
            return f"OK: {args['date']} is nu een rustige herstelloop."
        if name == "set_run_days":
            days = [x for x in (args.get("days") or []) if x in WEEKDAY_CODES]
            svc.set_preferred_weekdays(athlete_id, days, permanent=not bool(args.get("this_week_only")))
            return f"OK: loopdagen {','.join(days)}."
        if name == "set_runs_per_week":
            a = svc.db.get_athlete(athlete_id)
            if a is None:
                return "Fout: atleet niet gevonden."
            count = max(1, min(7, int(args["count"])))
            a.preferences.runs_per_week = count
            a.preferences.max_runs_per_week = max(a.preferences.max_runs_per_week, count)
            svc.db.upsert_athlete(a)
            svc.recalculate_plan(athlete_id, fetch_weather=False, sync_external_calendar=False)
            return f"OK: standaard {count} runs per week."
        if name == "log_readiness":
            _, snap = svc.log_readiness(
                athlete_id,
                energy=int(args.get("energy", 4)),
                soreness=int(args.get("soreness", 0)),
                sleep_quality=int(args.get("sleep", 4)),
                sick=bool(args.get("sick", False)),
                note=str(args.get("note") or "")[:300],
            )
            return f"OK: check-in gelogd, risico nu {snap.risk_band} ({int(snap.injury_risk * 100)}%)."
        if name == "set_goal":
            rd = date.fromisoformat(args["race_date"]) if args.get("race_date") else None
            svc.set_goal(athlete_id, args["goal_type"], race_date=rd, race_name=str(args.get("race_name") or ""))
            return f"OK: doel {args['goal_type']} ingesteld."
        return f"Onbekende tool: {name}"

    def _call(self, system: str, messages: list[dict[str, Any]], tools: list[dict] | None) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.settings.claude_model,
            "max_tokens": self.settings.claude_max_tokens,
            "system": system,
            "messages": messages,
        }
        if tools:
            body["tools"] = tools
        r = requests.post(
            API_URL,
            headers={
                "x-api-key": self.settings.anthropic_api_key,
                "anthropic-version": API_VERSION,
                "content-type": "application/json",
            },
            data=json.dumps(body),
            timeout=self.settings.claude_timeout_sec,
        )
        if r.status_code >= 400:
            raise RuntimeError(f"Claude API {r.status_code}: {r.text[:300]}")
        return r.json()

    def ask(self, athlete: Athlete, user_message: str) -> str:
        system = self._system_prompt(athlete)
        messages = self._history(athlete.athlete_id, user_message)
        changed = False
        for _ in range(MAX_TOOL_ROUNDS):
            resp = self._call(system, messages, TOOLS)
            content = resp.get("content") or []
            tool_uses = [b for b in content if b.get("type") == "tool_use"]
            if resp.get("stop_reason") != "tool_use" or not tool_uses:
                text = "".join(b.get("text", "") for b in content if b.get("type") == "text").strip()
                if not text:
                    raise RuntimeError(f"Leeg Claude-antwoord (stop_reason={resp.get('stop_reason')})")
                return text
            messages.append({"role": "assistant", "content": content})
            results = []
            for tu in tool_uses:
                try:
                    out = self._run_tool(athlete.athlete_id, tu["name"], tu.get("input") or {})
                    changed = changed or tu["name"] != "get_plan"
                    results.append({"type": "tool_result", "tool_use_id": tu["id"], "content": out})
                except Exception as exc:
                    log.warning("claude tool %s failed: %s", tu.get("name"), exc)
                    results.append(
                        {"type": "tool_result", "tool_use_id": tu["id"], "content": f"Fout: {exc}", "is_error": True}
                    )
            messages.append({"role": "user", "content": results})
        if changed:
            return "Ik heb je schema aangepast. Bekijk het overzicht in de app voor de details."
        raise RuntimeError("Claude gebruikte te veel tool-rondes zonder antwoord")

    def review(self, prompt: str) -> str:
        """One-shot text completion without tools (used for the weekly AI audit review)."""
        resp = self._call(
            "Je bent een kritische sportwetenschapper die een trainingsalgoritme beoordeelt.",
            [{"role": "user", "content": prompt}],
            None,
        )
        return "".join(b.get("text", "") for b in resp.get("content") or [] if b.get("type") == "text").strip()
