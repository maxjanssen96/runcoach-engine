"""What the athlete really did, as compact Dutch text for the AI coach. Read-only, always for one athlete.

Everything here goes to the AI service, so only figures and texts the app wrote itself are used: never activity
titles, notes, step labels, reasons typed by a person or from a calendar, or anything with a position. On a joint
run the targets and the explanation come from the partner's plan too, so those are left out.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

from engine.adherence import match_activities_to_planned
from engine.calibration import compute_hr_zones, is_cadence_locked_hr
from engine.external_sport import get_match_minutes_for_date
from engine.season import season_overview
from models import (
    RUN_SPORTS,
    WEEKDAY_CODES,
    WEEKDAY_NL,
    WEEKDAY_SHORT_NL,
    Activity,
    Athlete,
    PlannedWorkout,
    format_pace,
)
from service import REST_AFTER_MATCH, REST_BEFORE_MATCH, REST_BLOCKED, REST_WEEKDAY

if TYPE_CHECKING:
    from service import RunCoachService

RUN_LOOKBACK_DAYS = 365
SUMMARY_RUNS = 3
SUMMARY_DAYS = 30

_STEP_NL = {"warmup": "warming-up", "active": "blok", "recovery": "herstel", "cooldown": "cooling-down", "stride": "versnelling"}
_STATUS_NL = {"on_target": "op doel", "too_fast": "te snel", "too_slow": "te langzaam", "short": "(deels) niet gedaan", "open": ""}
_BAND_NL = {"green": "goed", "yellow": "iets minder", "red": "blijft achter"}
# "Ingepland op jouw verzoek (…)" quotes a typed reason or a calendar title; a break has a name of its own
_TYPED_REASON = re.compile(r"Ingepland op jouw verzoek \(.*\)\.", re.S)
_BREAK_NAME = re.compile(r"Tijdens .*? is er meer ruimte")


def _day(d: date) -> str:
    return f"{WEEKDAY_SHORT_NL[WEEKDAY_CODES[d.weekday()]]} {d.isoformat()}"


def _min(sec: float) -> str:
    return f"{sec / 60:.0f} min" if sec >= 90 else f"{sec:.0f} s"


def _pace(sec: Any) -> str:
    return format_pace(sec) if sec else "onbekend"


def _is_joint(service: "RunCoachService", w: PlannedWorkout) -> bool:
    return w.title.startswith("Samenloop") or bool(service.db.get_joint_partner_for_date(w.athlete_id, w.scheduled_date))


def _title(service: "RunCoachService", w: PlannedWorkout) -> str:
    if _is_joint(service, w):
        return "Samenloop"
    return "Wedstrijd" if w.workout_type == "RACE" else w.title  # a race name can be a place


def _runs(service: "RunCoachService", athlete_id: str, since: date, until: date) -> list[Activity]:
    """Newest first."""
    found = service.db.list_activities(athlete_id, since=since, until=until)
    return [a for a in reversed(found) if a.sport_type.lower() in RUN_SPORTS]


def _matches(service: "RunCoachService", athlete: Athlete, runs: list[Activity]) -> dict:
    if not runs:
        return {}
    planned = service.db.list_planned_workouts(
        athlete.athlete_id, start_date=runs[-1].run_date, end_date=runs[0].run_date
    )
    return match_activities_to_planned(runs, planned, athlete)


def _zones(raw: dict) -> str:
    pct = raw.get("hr_zone_pct")
    if not isinstance(pct, dict) or not pct:
        return "niet gemeten"
    return " ".join(f"z{i} {float(pct.get(f'z{i}', 0)):.0f}%" for i in range(1, 6))


def _run_line(service: "RunCoachService", athlete: Athlete, act: Activity, match: tuple | None) -> str:
    locked = is_cadence_locked_hr(act, athlete)
    if locked:
        hr = "hartslag onbetrouwbaar (meter volgde de pasfrequentie)"
        zones = ""
    else:
        hr = f"hartslag gem/max {f'{act.avg_hr:.0f}' if act.avg_hr else '?'}/{f'{act.max_hr:.0f}' if act.max_hr else '?'}"
        zones = f", zones {_zones(act.raw_json)}"
    plan = "niet gepland"
    if match:
        w, adh = match
        plan = (
            f"gepland {_title(service, w)}: {_min(w.total_duration_sec)}, {w.estimated_distance_m / 1000:.1f} km; "
            f"uitgevoerd {adh.adherence_pct:.0f}% ({adh.label_nl.lower()}, 100% = volgens plan)"
        )
    rating = f"{act.perceived_effort}/10" if act.perceived_effort else "niet gegeven"
    return (
        f"- {_day(act.run_date)}: {act.distance_m / 1000:.2f} km, {_min(act.moving_time_sec)}, "
        f"{_pace(act.avg_pace_sec_per_km)}, {hr}{zones}; {plan}; eigen zwaarte {rating}"
    )


def _step_lines(service: "RunCoachService", athlete: Athlete, act: Activity, match: tuple | None) -> list[str]:
    """Planned against done for every step, as measured from the watch data."""
    steps = act.raw_json.get("step_execution")
    if not isinstance(steps, list) or not steps:
        return []
    joint = _is_joint(service, match[0]) if match else bool(
        service.db.get_joint_partner_for_date(athlete.athlete_id, act.run_date)
    )
    locked = is_cadence_locked_hr(act, athlete)
    lines = []
    for s in steps:
        if not isinstance(s, dict):
            continue
        kind = _STEP_NL.get(str(s.get("step_type")), "stap")
        line = (
            f"  • {kind}: gepland {_min(float(s.get('planned_sec') or 0))}, gedaan {_min(float(s.get('actual_sec') or 0))}, "
            f"tempo {_pace(s.get('actual_pace_sec'))}"
        )
        if not joint and s.get("target_pace_fast") and s.get("target_pace_slow"):
            line += f" (doel {_pace(s['target_pace_fast'])}–{_pace(s['target_pace_slow'])})"
        if s.get("avg_hr") and not locked:
            line += f", hartslag {float(s['avg_hr']):.0f}"
        if status := _STATUS_NL.get(str(s.get("status")), ""):
            line += f", {status}"
        lines.append(line)
    return lines


def last_runs_summary(service: "RunCoachService", athlete: Athlete, today: date) -> str:
    """The block that goes with every message, so a simple question needs no tool call."""
    runs = _runs(service, athlete.athlete_id, today - timedelta(days=SUMMARY_DAYS), today)[:SUMMARY_RUNS]
    if not runs:
        return f"Laatste runs: geen run bekend in de laatste {SUMMARY_DAYS} dagen."
    matches = _matches(service, athlete, runs)
    lines = ["Laatste runs (nieuwste eerst; stappen alleen van de nieuwste):"]
    for i, act in enumerate(runs):
        match = matches.get(act.activity_id)
        lines.append(_run_line(service, athlete, act, match))
        if i == 0:
            lines += _step_lines(service, athlete, act, match)
    return "\n".join(lines)


def recent_runs(service: "RunCoachService", athlete: Athlete, today: date, count: int = 5) -> str:
    runs = _runs(service, athlete.athlete_id, today - timedelta(days=RUN_LOOKBACK_DAYS), today)[:count]
    if not runs:
        return "Geen runs bekend in het afgelopen jaar."
    matches = _matches(service, athlete, runs)
    lines = []
    for act in runs:
        match = matches.get(act.activity_id)
        lines.append(_run_line(service, athlete, act, match))
        lines += _step_lines(service, athlete, act, match)
    return "\n".join(lines)


def run_detail(service: "RunCoachService", athlete: Athlete, day: date) -> str:
    runs = _runs(service, athlete.athlete_id, day, day)
    if not runs:
        return f"Geen run bekend op {day.isoformat()}."
    matches = _matches(service, athlete, runs)
    z = compute_hr_zones(athlete)
    lines = [f"Hartslagzones (bpm): z1 t/m {z.z1_max}, z2 t/m {z.z2_max}, z3 t/m {z.z3_max}, z4 t/m {z.z4_max}, z5 erboven."]
    for act in runs:
        match = matches.get(act.activity_id)
        lines.append(_run_line(service, athlete, act, match))
        raw = act.raw_json
        locked = is_cadence_locked_hr(act, athlete)
        extra = [f"hoogtemeters {act.elevation_gain_m:.0f} m"]
        if act.avg_cadence:
            extra.append(f"pasfrequentie {act.avg_cadence:.0f}/min")
        if raw.get("average_weather_temp") is not None:
            extra.append(f"temperatuur {float(raw['average_weather_temp']):.0f}°C")
        if raw.get("decoupling_pct") is not None and not locked:
            extra.append(f"hartslagdrift tweede helft {float(raw['decoupling_pct']):.1f}%")
        if raw.get("hrr60_bpm") is not None and not locked:
            extra.append(f"hartslagdaling in 1 min na een blok {float(raw['hrr60_bpm']):.0f} bpm")
        if raw.get("step_adherence_pct") is not None:
            extra.append(f"stappen voor {float(raw['step_adherence_pct']):.0f}% op doel")
        lines.append("  " + ", ".join(extra))
        lines += _step_lines(service, athlete, act, match) or ["  (geen gegevens per stap)"]
    return "\n".join(lines)


def recovery(service: "RunCoachService", athlete: Athlete, today: date, days: int = 7) -> str:
    aid = athlete.athlete_id
    first = today - timedelta(days=days - 1)
    measured = {w.wellness_date: w for w in service.db.list_wellness(aid, since=first, until=today)}
    lines = []
    for i in range(days):
        d = today - timedelta(days=i)
        w = measured.get(d)
        parts = []
        if w and w.sleep_secs:
            parts.append(f"slaap {w.sleep_secs / 3600:.1f} u")
        if w and w.hrv_ms:
            parts.append(f"HRV {w.hrv_ms:.0f} ms")
        if w and w.resting_hr:
            parts.append(f"rusthartslag {w.resting_hr:.0f}")
        c = service.db.get_latest_readiness(aid, d, max_age_days=0)
        if c and not c.is_automatic:  # the note is free text and stays here
            said = [f"spierpijn/pijn {c.soreness}/3"]
            if c.energy:
                said.append(f"energie {c.energy}/5")
            if c.sleep_quality:
                said.append(f"slaapgevoel {c.sleep_quality}/5")
            if c.sick:
                said.append("ziek")
            parts.append("zelf gemeld: " + ", ".join(said))
        lines.append(f"- {_day(d)}: {'; '.join(parts) or 'niets gemeten'}")

    snap = service.get_snapshot(aid, as_of=today)
    ws = snap.wellness_summary or {}
    if not ws.get("has_data"):
        lines.append("Geen recente slaap-, HRV- of rusthartslagmetingen om een herstelscore op te baseren.")
    else:
        normal = []
        if ws.get("hrv_swc_low") is not None:
            normal.append(f"HRV {ws['hrv_swc_low']:.0f}–{ws['hrv_swc_high']:.0f} ms")
        if ws.get("rhr_baseline_60d") is not None:
            normal.append(f"rusthartslag {ws['rhr_baseline_60d']:.0f}")
        if ws.get("sleep_baseline_60d_h") is not None:
            normal.append(f"slaap {ws['sleep_baseline_60d_h']:.1f} u")
        if normal:
            lines.append("Normaal voor deze atleet: " + ", ".join(normal) + ".")
        lines.append(
            f"Herstelscore (schatting): {ws.get('recovery_score', 0):.0f}/100, {_BAND_NL.get(ws.get('status_band'), 'onbekend')}."
            f"{' Signalen: ' + '; '.join(ws.get('flags', []) + ws.get('acute_flags', [])) + '.' if ws.get('flags') or ws.get('acute_flags') else ''}"
        )
    lines.append(
        f"Gelopen: {snap.weekly_minutes_7d:.0f} min in 7 dagen; gemiddeld {snap.chronic_weekly_min_28d:.0f} min per week in 28 dagen."
    )
    return "\n".join(lines)


def _rest_lines(service: "RunCoachService", athlete: Athlete, today: date, taken: set[date]) -> list[str]:
    """The days without a run that have a known reason, one line per reason. Other days are ordinary rest."""
    aid, end = athlete.athlete_id, today + timedelta(days=13)
    after_long = service.rest_reasons(aid)
    overrides = service.db.list_day_overrides(aid, today, end)
    taken = taken | {a.run_date for a in _runs(service, aid, today, end)}
    prefs = athlete.preferences
    found: dict[str, list[str]] = {}
    for d in (today + timedelta(days=i) for i in range(14)):
        if d in taken:
            continue
        wd = WEEKDAY_CODES[d.weekday()]
        ov = overrides.get(d)
        if minutes := get_match_minutes_for_date(prefs, d):
            why = f"Voetbalwedstrijd ({minutes} min)."
        elif ov and ov.blocked:
            why = REST_BLOCKED
        elif d in after_long:
            why = after_long[d]
        elif cause := service.rest_cause(aid, d):  # today and tomorrow only
            why = f"Rust, want {cause}."
        elif get_match_minutes_for_date(prefs, d - timedelta(days=1)) >= 60:
            why = REST_AFTER_MATCH
        elif get_match_minutes_for_date(prefs, d + timedelta(days=1)) >= 60:
            why = REST_BEFORE_MATCH
        elif wd in prefs.unavailable_weekdays:
            why = REST_WEEKDAY.format(weekday=WEEKDAY_NL[wd].capitalize())
        else:
            continue
        found.setdefault(why, []).append(_day(d))
    return [f"- rust {', '.join(days)}: {why}" for why, days in found.items()]


def coming_plan(service: "RunCoachService", athlete: Athlete, today: date) -> str:
    """The next two weeks with why each run is there and what to watch out for."""
    aid, end = athlete.athlete_id, today + timedelta(days=13)
    warnings = service.run_warnings(aid)
    said: set[str] = set()  # the same explanation comes back on many days
    lines = []
    workouts = service.db.list_planned_workouts(aid, start_date=today, end_date=end)
    for w in workouts:
        lines.append(
            f"- {_day(w.scheduled_date)}: {_title(service, w)} ({_min(w.total_duration_sec)}, "
            f"{w.estimated_distance_m / 1000:.1f} km, fase {w.phase}, status {w.status})"
        )
        if not _is_joint(service, w):
            why = _BREAK_NAME.sub("In de pauze is er meer ruimte", _TYPED_REASON.sub("Ingepland op jouw verzoek.", w.reasoning))
            new = [s for s in re.split(r"(?<=[.!?])\s+", why.strip()) if s and s not in said]
            said.update(new)
            if new:
                lines.append("  waarom: " + " ".join(new))
            if w.weather_note:
                lines.append(f"  weer: {w.weather_note}")
        lines += [f"  waarschuwing: {text}" for text in warnings.get(w.scheduled_date, [])]
    lines = lines or ["(geen trainingen gepland in de komende 14 dagen)"]
    lines += _rest_lines(service, athlete, today, {w.scheduled_date for w in workouts})
    season = season_overview(
        athlete.preferences, today, service.longest_training_run(athlete), service.get_snapshot(aid, as_of=today)
    )
    if season:
        lines += ["Seizoen (de opbouw na deze 14 dagen):", *season]
    return "\n".join(lines)
