"""One season with several races: which week is for building, tapering, racing or recovering, and how long the long run should be.

Only used when the athlete has two or more races (`Preferences.races`); with one goal or none the planner works as before.
The calendar is counted back from every race. Pure functions, no database.

What is evidence and what is convention:
- Taper of about two weeks at 41-60% less volume: Bosquet 2007 (doi:10.1249/mss.0b013e31806010e0), Wang 2023 (doi:10.1371/journal.pone.0282838).
- Longer long runs go with faster (half) marathons, observational: Fokkema 2020 (doi:10.1111/sms.13725).
- No trial tested how to space races. Recovery weeks, main/side priority and the lengths below are coaching convention.

A race with an own distance (`Goal.custom`) also uses the season, even as the only race. Its long runs aim at time on
feet: 80% of the expected race time (target time or the app's estimate), never below the usual length for that
distance, at most 150 minutes (180 above 32 km, 135 with two runs a week). These numbers are coaching convention;
no trial tested them. Elevation and terrain are not modelled.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import date, timedelta

from models import FitnessSnapshot, Goal, Preferences

WEEK = timedelta(days=7)
MAIN, SIDE = "main", "side"
GOAL_TYPES = ["general_fitness", "5k", "10k", "half_marathon", "marathon"]
_CLOSE_DAYS = 42  # within six weeks two races share one build-up

# Longest training run to reach before the race, in minutes
_LONG_RUN = {"5k": 60, "10k": 75, "half_marathon": 105, "marathon": 150}
# The weeks after a race: (phase, share of the normal volume). "deload" still allows short accelerations.
_AFTER = {
    "half_marathon": (("recovery", 0.55), ("deload", 0.80)),
    "marathon": (("recovery", 0.45), ("recovery", 0.60), ("deload", 0.80)),
}
_AFTER_SHORT = (("deload", 0.80),)
_REST_DAYS = {"half_marathon": 2, "marathon": 4}  # days without running right after the race, others 1
_WEEKLY_GROWTH = 1.06  # counting back; slower than the +10% safety rule, so a missed week does no harm
_LIGHT_SHARE = 0.75  # longest run of a lighter week, as a share of the longest recent one
_TIME_ON_FEET = 0.8  # share of the expected race time to reach in the longest training run
_USUAL_LONG = ((5.0, 60), (10.0, 75), (21.0975, 105), (42.195, 150))
_FALLBACK_PACE = 390  # sec/km when the app has no estimate yet


def estimated_seconds(km: float, snap: FitnessSnapshot | None) -> float:
    """The app's finish time for any distance, on the curve through its 5 km and half marathon estimates."""
    five, half = (snap.pred_5k_sec, snap.pred_hm_sec) if snap else (0, 0)
    if not five or not half or half <= five:
        return km * _FALLBACK_PACE
    return five * (km / 5.0) ** (math.log(half / five) / math.log(21.0975 / 5.0))


def expected_seconds(race: Goal, snap: FitnessSnapshot | None) -> float:
    """How long the race takes: the target time, else the app's estimate."""
    return race.target_time_sec or estimated_seconds(race.km, snap)


def _usual_long_run(km: float) -> float:
    if km <= _USUAL_LONG[0][0]:
        return _USUAL_LONG[0][1]
    for (a, x), (b, y) in zip(_USUAL_LONG, _USUAL_LONG[1:], strict=False):
        if km <= b:
            return x + (y - x) * (km - a) / (b - a)
    return _USUAL_LONG[-1][1]


def monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def auto_priority(race: Goal, races: list[Goal]) -> str:
    """Side race when a longer one (or a later one just as long) is within six weeks; otherwise a main race."""
    for other in races:
        if other is race or not other.race_date or not race.race_date:
            continue
        near = abs((other.race_date - race.race_date).days) <= _CLOSE_DAYS
        if near and (other.km, other.race_date) > (race.km, race.race_date):
            return SIDE
    return MAIN


def priority(race: Goal, races: list[Goal]) -> str:
    return race.priority if race.priority in (MAIN, SIDE) else auto_priority(race, races)


@dataclass(frozen=True)
class SeasonWeek:
    kind: str  # race, taper, after, easier, build
    phase: str  # the planner's own phases
    volume: float
    race: Goal  # the race this week belongs to, or builds toward


class Season:
    def __init__(self, prefs: Preferences, snap: FitnessSnapshot | None = None):
        self._snap = snap  # for the expected time of an own distance
        self.races = sorted((r for r in prefs.all_races() if r.race_date), key=lambda r: r.race_date)
        self.main = [r for r in self.races if priority(r, self.races) == MAIN] or self.races
        self.dates = {r.race_date for r in self.races}
        self._runs = prefs.runs_per_week
        self._fixed: dict[date, SeasonWeek] = {}
        after = [
            (monday(r.race_date) + i * WEEK, SeasonWeek("after", phase, volume, r))
            for r in self.races
            for i, (phase, volume) in enumerate(_AFTER.get(r.goal_type, _AFTER_SHORT), start=1)
        ]
        recovery: dict[date, SeasonWeek] = {}
        for week, info in after:
            if info.phase == "recovery" and (week not in recovery or info.volume < recovery[week].volume):
                recovery[week] = info
        # Recovering goes before racing and tapering: such a week keeps the lower volume and has easy runs only
        for r in self.races:
            week, volume = monday(r.race_date), 0.44 if r in self.main else 0.70
            rest = recovery.get(week)
            self._fixed[week] = SeasonWeek("race", "recovery" if rest else "taper", min(volume, rest.volume) if rest else volume, r)
        for week, info in recovery.items():
            self._fixed.setdefault(week, info)
        for r in self.main:
            self._fixed.setdefault(monday(r.race_date) - WEEK, SeasonWeek("taper", "taper", 0.72, r))
        for week, info in after:
            self._fixed.setdefault(week, info)
        # A lighter week counted back from each main race until the main race before it: after every two build weeks up
        # to 3 runs a week (then the 2 taper weeks follow two build weeks), else every fourth week. Convention, not proven.
        easier = 0.85 if prefs.runs_per_week <= 3 else 0.80
        first, every = (4, 3) if prefs.runs_per_week <= 3 else (6, 4)
        for i, r in enumerate(self.main):
            start = monday(self.main[i - 1].race_date) if i else date.min
            for n in range(first, 80, every):
                week = monday(r.race_date) - n * WEEK
                if week <= start:
                    break
                near = {self._fixed[w].kind for w in (week - WEEK, week + WEEK) if w in self._fixed}
                if not near & {"after", "race", "easier"}:  # those weeks are easier already
                    self._fixed.setdefault(week, SeasonWeek("easier", "deload", easier, r))

    @classmethod
    def of(cls, prefs: Preferences, snap: FitnessSnapshot | None = None) -> Season | None:
        """The season, or None with fewer than two races and no own distance (then nothing changes)."""
        wanted = len(prefs.races) >= 2 or any(r.custom and r.race_date for r in prefs.all_races())
        return cls(prefs, snap) if wanted else None

    def race_on(self, d: date) -> Goal | None:
        return next((r for r in self.races if r.race_date == d), None)

    def week(self, d: date) -> SeasonWeek | None:
        """The week of day `d`; None from six weeks after the last race."""
        start = monday(d)
        if start in self._fixed:
            return self._fixed[start]
        ahead = next((r for r in self.main + self.races if r.race_date >= start), None)
        if not ahead:  # a last race still counts as a long run for 30 days, so keep the season until it doesn't
            last = self.races[-1]
            return SeasonWeek("build", "build", 1.0, last) if start <= monday(last.race_date) + 5 * WEEK else None
        near = (ahead.race_date - start).days <= 38
        return SeasonWeek("build", "peak" if near else "build", 1.04 if near else 1.0, ahead)

    def rest_day(self, d: date) -> bool:
        """No running right after a race."""
        return any(1 <= (d - r.race_date).days <= _REST_DAYS.get(r.goal_type, 1) for r in self.races)

    def peak_long_run(self, race: Goal) -> int:
        """Longest training run to reach before this race; a side race needs less."""
        minutes = _LONG_RUN.get(race.goal_type, 60)
        if race.goal_type == "marathon" and self._runs <= 2:
            minutes = 135
        if race.custom:
            cap = 135 if self._runs <= 2 else 150 if race.km <= 32 else 180
            on_feet = _TIME_ON_FEET * expected_seconds(race, self._snap) / 60.0
            minutes = 5 * round(min(cap, max(_usual_long_run(race.km), on_feet)) / 5)
        return minutes if race in self.main else round(minutes * 0.8)

    def last_long_run_week(self, race: Goal) -> date:
        """Monday of the last week with a full long run before this race."""
        if race not in self.main:
            return monday(race.race_date) - WEEK
        return monday(race.race_date) - (3 if race.goal_type == "marathon" else 2) * WEEK

    def long_run(self, d: date, recent_longest: float) -> int:
        """Long-run target for the week of `d`, counted back from ALL later races (0 = no long run this week).

        `recent_longest` is the longest training run of the last 30 days: what is already built is kept.
        The optimizer applies the +10% rule for a single run afterwards.
        """
        start = monday(d)
        week = self.week(start)
        if week is None or week.phase in ("recovery", "taper"):
            return 0
        need = 60.0 if self.races[-1].race_date < start else 0.0
        for r in self.races:
            if r.race_date < start:
                continue
            last = self.last_long_run_week(r)
            minutes, w = float(self.peak_long_run(r)), last
            while w > start:
                counted = self.week(w)
                if counted and counted.kind == "build":
                    minutes /= _WEEKLY_GROWTH
                w -= WEEK
            if week.kind == "build" and r is week.race:
                minutes = max(minutes, min(self.peak_long_run(r), recent_longest))
            need = max(need, minutes * (0.7 if start > last else 1.0))
        if week.kind == "after":  # already coming down from a race: keep some of what was built
            need = max(need, min(recent_longest, 75.0))
        return round(need * (0.8 if week.kind in ("easier", "after") else 1.0))

    def wanted_long_run(self, d: date, recent_longest: float) -> int:
        """`long_run` with the pattern for up to 3 runs a week, before the +10% rule for a single run.

        A build week goes straight for the longest run of the race (the +10% rule sets the pace), a lighter week
        holds a clearly shorter one.
        """
        minutes, week = self.long_run(d, recent_longest), self.week(d)
        if not minutes or self._runs > 3:
            return minutes
        if week.kind == "build" and monday(d) <= self.last_long_run_week(week.race):
            return max(minutes, self.peak_long_run(week.race))
        if week.kind == "easier":
            return min(minutes, max(33, round(_LIGHT_SHARE * recent_longest)))  # 33 min: still a long run
        return minutes


# ---------- What the athlete reads ----------
RACE_NL = {"5k": "5 km", "10k": "10 km", "half_marathon": "halve marathon", "marathon": "marathon", "general_fitness": "wedstrijd"}
_MONTHS = ["jan", "feb", "mrt", "apr", "mei", "juni", "juli", "aug", "sep", "okt", "nov", "dec"]
_RECOVER_DAYS = {"half_marathon": 14, "marathon": 28}  # shortest sensible gap to the next race, others 7


def day_nl(d: date) -> str:
    return f"{d.day} {_MONTHS[d.month - 1]}"


def distance_label(race: Goal) -> str:
    distance = RACE_NL.get(race.goal_type, "wedstrijd")
    if race.distance_km:
        distance = f"{race.distance_km:g} km".replace(".", ",")
    return distance


def goal_text(goal: Goal) -> str:
    """The goal for the coach and the command line: the plain type, or the own distance."""
    return distance_label(goal) if goal.custom else goal.goal_type


def time_notes(prefs: Preferences, today: date, snap: FitnessSnapshot | None) -> list[str]:
    """Per coming own distance: how long it probably takes, where that comes from, and the long run aimed at."""
    season = Season(prefs, snap)
    notes = []
    for r in season.races:
        if not r.custom or r.race_date < today:
            continue
        seconds = expected_seconds(r, snap)
        about = clock(300 * round(seconds / 300))[:-3]
        how = "Dat is je streeftijd." if r.target_time_sec else "Dat volgt uit je recente trainingen."
        notes.append(
            f"{distance_label(r)[0].upper()}{distance_label(r)[1:]}: naar schatting ongeveer {about} uur onderweg. {how} "
            f"De app mikt op een langste training van ongeveer {season.peak_long_run(r)} minuten. Dat is een vuistregel, niet bewezen."
        )
    if notes:
        peak = max(season.peak_long_run(r) for r in season.races if r.custom and r.race_date >= today)
        notes += [note for note in (volume_note(snap, peak), hold_note(snap)) if note]
    return notes


def race_label(race: Goal) -> str:
    distance = distance_label(race)
    return f"{race.race_name} ({distance})" if race.race_name else distance


def races_text(prefs: Preferences) -> str:
    """All races in one line, for the coach and the command line; empty with fewer than two."""
    names = {MAIN: "hoofddoel", SIDE: "tussendoel"}
    return "; ".join(
        f"{race_label(r)} op {r.race_date.isoformat()} ({names[priority(r, prefs.races)]}"
        f"{', streeftijd ' + clock(r.target_time_sec) if r.target_time_sec else ''})"
        for r in prefs.races
        if r.race_date
    )


def clock(seconds: float) -> str:
    total = int(seconds)
    return f"{total // 3600}:{total % 3600 // 60:02d}:{total % 60:02d}" if total >= 3600 else f"{total // 60}:{total % 60:02d}"


def next_step(longest: float, cautious: bool) -> float:
    """The longest run allowed after `longest`: the same +10% (cautious +7%) rule as for every other run in the optimizer."""
    base = max(28.0, longest)
    return min(base * (1.07 if cautious else 1.10), base + (5.5 if cautious else 7.5))


def hold_note(snap: FitnessSnapshot | None) -> str:
    """Why the long run doesn't grow for now; empty when all is well."""
    band = snap.risk_band if snap else "green"
    if band in ("orange", "red"):
        return (
            f"Je belasting of herstel staat nu op {'oranje' if band == 'orange' else 'rood'}: zolang dat zo is, bouwt de app "
            "je lange duurloop niet op."
        )
    if band == "yellow" and snap.recent_longest_min_30d >= 33:
        return (
            f"Je belasting of herstel staat nu op geel: zolang dat zo is, wordt je lange duurloop niet langer dan "
            f"{snap.recent_longest_min_30d:.0f} minuten. Bij groen bouwt de app weer op."
        )
    return ""


def volume_note(snap: FitnessSnapshot | None, peak: int) -> str:
    """The long run aimed at is longer than a whole week now: say that it may well end lower."""
    weekly = snap.chronic_weekly_min_28d if snap else 0.0
    if not 0 < weekly < peak:
        return ""
    return (
        f"Nu loop je ongeveer {5 * round(weekly / 5)} minuten per week. Een training van {peak} minuten past daar nog niet bij. "
        "De app laat je weken niet sneller groeien dan veilig is, dus je langste training kan flink lager uitkomen."
    )


def expected_long_runs(
    season: Season, today: date, longest: float, cautious: bool, snap: FitnessSnapshot | None = None
) -> dict[date, float]:
    """Long run per coming week when nothing is missed: the milestone, but never a bigger step than the +10% rule.

    The first week also follows today's `snap`, as the plan does: no growth on yellow, none at all on orange or red.
    """
    band = snap.risk_band if snap else "green"
    recent, found = [longest], {}
    week = monday(today) + WEEK
    while week < season.races[-1].race_date:
        best = max(recent[-4:])
        run = min(float(season.wanted_long_run(week, best)), next_step(best, cautious))
        if not found and band != "green":
            run = min(run, best) if band == "yellow" else 0.0
        found[week] = run
        recent.append(run)
        week += WEEK
    return found


def season_lines(prefs: Preferences, today: date, longest: float, snap: FitnessSnapshot | None = None) -> list[str]:
    """The season in a few lines of plain Dutch, from this week until the recovery after the last race."""
    season = Season(prefs, snap)
    ahead = [r for r in season.races if r.race_date >= today]
    if not ahead:
        return []
    runs = expected_long_runs(season, today, longest, prefs.injury_sensitivity == "conservative", snap)
    parts: list[tuple[str, Goal, date, date]] = []  # (group, race, first Monday, last Monday)
    week, end = monday(today), monday(ahead[-1].race_date) + 3 * WEEK
    while week <= end:
        info = season.week(week)
        if info and (info.kind != "build" or week <= monday(ahead[-1].race_date)):
            group = {"easier": "build", "taper": "race"}.get(info.kind, info.kind)
            if parts and parts[-1][0] == group and parts[-1][1] is info.race:
                parts[-1] = (*parts[-1][:3], week)
            else:
                parts.append((group, info.race, week, week))
        week += WEEK
    lines = []
    for i, (group, race, first, last) in enumerate(parts):
        until = day_nl(last + timedelta(days=6))
        when = f"Nu t/m {until}" if i == 0 else f"{day_nl(first)} t/m {until}"
        label = race_label(race)
        if group == "build":
            top = max((m for w, m in runs.items() if first <= w <= last), default=0)
            grow = f" Je langste training komt op ongeveer {5 * round(top / 5)} minuten." if top >= 33 else ""
            lines.append(f"{when}: opbouwen naar je {label}.{grow}")
        elif group == "race":
            extra = "minder trainen, daarna" if race in season.main else "een iets rustiger week met"
            lines.append(f"{when}: {extra} je {label} op {day_nl(race.race_date)}.")
        else:
            lines.append(f"{when}: herstellen van je {label}.")
    return lines


def season_overview(prefs: Preferences, today: date, longest: float, snap: FitnessSnapshot | None = None) -> list[str]:
    """The season and the long run per week for the coach. No race names: they can be place names."""
    season = Season.of(prefs, snap)
    if not season or season.races[-1].race_date < today:
        return []
    nameless = replace(prefs, goal=replace(prefs.goal, race_name=""), races=[replace(r, race_name="") for r in prefs.races])
    runs = expected_long_runs(season, today, longest, prefs.injury_sensitivity == "conservative", snap)
    weeks = ", ".join(f"{day_nl(w)} {m:.0f}" if m >= 33 else f"{day_nl(w)} geen" for w, m in runs.items())
    lines = season_lines(nameless, today, longest, snap)
    if weeks:
        lines.append(
            f"Verwachte lange duurloop in minuten per week (begin van de week; schatting als niets uitvalt, "
            f"het schema kan afwijken): {weeks}."
        )
    peak = max(season.peak_long_run(r) for r in season.races if r.race_date >= today)
    return lines + [note for note in (volume_note(snap, peak), hold_note(snap)) if note]


def season_warnings(
    prefs: Preferences, today: date, longest: float, estimates: dict[str, float], snap: FitnessSnapshot | None = None
) -> list[str]:
    """Honest warnings: too little time to build up, races too close together, or a target time that doesn't fit.

    `estimates` is the app's own finish time per distance in seconds.
    """
    season = Season(prefs, snap)
    ahead = [r for r in season.races if r.race_date >= today]
    cautious = prefs.injury_sensitivity == "conservative"
    runs = expected_long_runs(season, today, longest, cautious, snap) if ahead else {}
    found = []
    for r in ahead:
        label, day = race_label(r), day_nl(r.race_date)
        peak = season.peak_long_run(r)
        reach = max([longest] + [m for w, m in runs.items() if w <= season.last_long_run_week(r)])
        # A race at least as long, shortly before, is preparation too
        reach = max(
            [reach]
            + [
                min(peak, season.peak_long_run(x)) if r.custom or x.custom else peak
                for x in season.races
                if x.km >= r.km and 0 < (r.race_date - x.race_date).days <= 84
            ]
        )
        if reach < 0.85 * peak:
            weeks, best = 0, longest
            while best < 0.85 * peak:
                weeks += 1
                best = next_step(best, cautious) if weeks % 4 else best
            back = (r.race_date - season.last_long_run_week(r)).days // 7
            start = today + (weeks + back + 1) * WEEK
            short = "te weinig tijd voor een goede voorbereiding" if reach < 0.6 * peak else "krap"
            found.append(
                f"{label[0].upper()}{label[1:]} op {day}: {short}. Je langste training komt dan op ongeveer {5 * round(reach / 5)} minuten; "
                f"ongeveer {5 * round(peak / 5)} is beter. Loop hem rustig, zonder tijdsdoel, of kies een datum vanaf ongeveer {day_nl(start)}."
            )
        if r.custom and expected_seconds(r, snap) > 4 * 3600:
            found.append(
                f"Je {label} duurt waarschijnlijk meer dan vier uur. De app traint tot ongeveer {5 * round(peak / 5)} minuten achter elkaar "
                "en is niet gemaakt voor ultra's. Zoek daarvoor een eigen ultraschema."
            )
        if r.custom and not prefs.allow_long_runs:
            found.append(f"Lange duurlopen staan uit. Zonder die bereidt het schema je niet voor op je {label}.")
        # An own distance: compare with the estimate for exactly that distance
        estimate = (estimated_seconds(r.km, snap) if snap else 0) if r.custom else estimates.get(r.goal_type) or 0
        room = min(0.10, 0.03 + 0.0025 * ((r.race_date - today).days / 7))
        if r.target_time_sec and estimate and r.target_time_sec < estimate * (1 - room):
            found.append(
                f"Je streeftijd {clock(r.target_time_sec)} voor je {label} is waarschijnlijk te snel. "
                f"De app schat nu ongeveer {clock(60 * round(estimate / 60))}, en zoveel sneller worden voor {day} lukt meestal niet. "
                "Die schatting is grof: een testloop van 5 km maakt hem beter."
            )
    for a, b in zip(season.races, season.races[1:], strict=False):
        if b.race_date < today:
            continue
        gap, need = (b.race_date - a.race_date).days, _RECOVER_DAYS.get(a.goal_type, 7)
        pair = f"Je {race_label(a)} en je {race_label(b)} liggen dicht op elkaar."
        if gap < need:
            found.append(f"{pair} In {gap} dagen herstel je niet genoeg: loop er één van de twee rustig.")
        elif gap <= _CLOSE_DAYS and a in season.main and b in season.main:
            found.append(f"{pair} Twee keer op je best zijn binnen zes weken lukt meestal niet: maak er één je hoofddoel.")
    return found


_PLAUSIBLE_MIN = {"5k": (12, 75), "10k": (25, 150), "half_marathon": (58, 240), "marathon": (120, 480)}


def parse_clock(text: str, goal_type: str, km: float = 0.0) -> int | None:
    """Seconds from a target time such as 1:55:00, 1:55 or 52:30; None when empty. Raises ValueError with a Dutch message."""
    text = text.strip().replace(".", ":")
    if not text:
        return None
    low, high = _PLAUSIBLE_MIN.get(goal_type, (10, 600))
    if km:  # an own distance
        low, high = km * 2.7, km * 20  # up to a walking pace: hilly trails take long
    try:
        parts = [int(p) for p in text.split(":")]
    except ValueError:
        parts = []
    options = []
    if len(parts) == 3:
        options = [parts[0] * 3600 + parts[1] * 60 + parts[2]]
    elif len(parts) == 2:  # hours and minutes, or minutes and seconds: only one of them fits the distance
        options = [parts[0] * 3600 + parts[1] * 60, parts[0] * 60 + parts[1]]
    elif len(parts) == 1:
        options = [parts[0] * 60]
    for seconds in options:
        if all(0 <= p < 60 for p in parts[1:]) and low * 60 <= seconds <= high * 60:
            return seconds
    raise ValueError(f"De streeftijd {text[:12]} past niet bij deze afstand. Schrijf hem als 1:55:00 of 52:30.")
