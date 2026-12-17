"""Generic watch layer: one interface for every way RunCoach talks to a sports watch.

A *provider* is a connection that can read completed activities + wellness from a watch platform
and/or push planned structured workouts back to it. The service only talks to this layer, so adding
a platform (Coros, Polar, Suunto, ...) means adding one provider class, not touching sync/push code.

Built-in providers
------------------
=================  =======================  ====  ====  =============================================
key                platforms                read  push  how
=================  =======================  ====  ====  =============================================
``garmin_connect``  garmin                  yes   yes   official Personal API (read) + garminconnect
                                                        (workout upload/schedule)
``intervals``       garmin, apple_watch     yes   yes   Intervals.icu; it syncs to Garmin Connect, and
                                                        to the Apple Watch via the Intervals Companion
                                                        / HealthFit apps (Apple WorkoutKit)
=================  =======================  ====  ====  =============================================

Rules
-----
* **Read**: every configured provider is pulled; cross-source duplicates are dropped by
  ``Database.upsert_activity``.
* **Push**: exactly ONE provider per athlete, so a workout never lands on the watch twice. It's the
  first configured push-capable provider in ``PUSH_PRIORITY[athlete.watch_platform]`` (direct
  connections before relays).
* Push outcomes are logged as sync-log component ``watch_push`` (drives the header status pill).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Protocol

from db import Database
from models import Activity, Athlete, PlannedWorkout

WATCH_PLATFORMS: dict[str, str] = {
    "garmin": "Garmin",
    "apple_watch": "Apple Watch",
}

# Which push connection wins when several are configured, per watch platform
PUSH_PRIORITY: dict[str, tuple[str, ...]] = {
    "garmin": ("garmin_connect", "intervals"),
    "apple_watch": ("intervals",),
}


class WatchProvider(Protocol):
    key: str
    label: str
    platforms: tuple[str, ...]
    source: str  # Activity.source written by this provider
    log_component: str  # sync-log component for read results

    def can_read(self, athlete: Athlete) -> bool: ...
    def can_push(self, athlete: Athlete) -> bool: ...
    def pull_activities(self, athlete: Athlete, days_back: int) -> list[Activity]: ...
    def pull_wellness(self, athlete: Athlete) -> int: ...
    def push_planned_workouts(self, athlete: Athlete, workouts: list[PlannedWorkout]) -> int: ...


@dataclass
class ClientProvider:
    """Adapter that turns an integration client into a WatchProvider via small callables."""

    key: str
    label: str
    platforms: tuple[str, ...]
    source: str
    log_component: str
    _can_read: Callable[[Athlete], bool]
    _can_push: Callable[[Athlete], bool]
    _pull_activities: Callable[[Athlete, int], list[Activity]]
    _pull_wellness: Callable[[Athlete], int]
    _push: Callable[[Athlete, list[PlannedWorkout]], int]

    def can_read(self, athlete: Athlete) -> bool:
        return self._can_read(athlete)

    def can_push(self, athlete: Athlete) -> bool:
        return self._can_push(athlete)

    def pull_activities(self, athlete: Athlete, days_back: int) -> list[Activity]:
        return self._pull_activities(athlete, days_back)

    def pull_wellness(self, athlete: Athlete) -> int:
        return self._pull_wellness(athlete)

    def push_planned_workouts(self, athlete: Athlete, workouts: list[PlannedWorkout]) -> int:
        return self._push(athlete, workouts)


def intervals_provider(client) -> ClientProvider:
    return ClientProvider(
        key="intervals",
        label="Intervals.icu",
        platforms=("garmin", "apple_watch"),
        source="intervals",
        log_component="intervals",
        # late-bound lambdas: always call the client's current methods
        _can_read=lambda a: client.is_configured(a),
        _can_push=lambda a: client.is_configured(a),
        _pull_activities=lambda a, d: client.pull_activities(a, days_back=d),
        _pull_wellness=lambda a: client.pull_wellness(a),
        _push=lambda a, ws: client.push_planned_workouts(a, ws),
    )


def garmin_connect_provider(client) -> ClientProvider:
    return ClientProvider(
        key="garmin_connect",
        label="Garmin Connect",
        platforms=("garmin",),
        source="garmin",
        log_component="garmin",
        _can_read=lambda a: client.read_configured(a),
        _can_push=lambda a: client.push_configured(a),
        _pull_activities=lambda a, d: client.pull_activities(a, days_back=d),
        _pull_wellness=lambda a: client.pull_wellness(a),
        _push=lambda a, ws: client.push_planned_workouts(a, ws),
    )


class WatchSync:
    def __init__(self, db: Database, providers: list[WatchProvider]):
        self.db = db
        self.providers = {p.key: p for p in providers}

    def readers(self, athlete: Athlete) -> list[WatchProvider]:
        return [p for p in self.providers.values() if p.can_read(athlete)]

    def push_provider(self, athlete: Athlete) -> WatchProvider | None:
        for key in PUSH_PRIORITY.get(athlete.watch_platform, tuple(self.providers)):
            p = self.providers.get(key)
            if p is not None and athlete.watch_platform in p.platforms and p.can_push(athlete):
                return p
        return None

    def is_linked(self, athlete: Athlete) -> bool:
        return self.push_provider(athlete) is not None or bool(self.readers(athlete))

    def pull(self, athlete: Athlete) -> tuple[list[Activity], int]:
        """Pull activities + wellness from every configured provider (errors logged, never raised)."""
        new: list[Activity] = []
        wellness = 0
        for p in self.readers(athlete):
            own = sum(1 for a in self.db.list_activities(athlete.athlete_id) if a.source == p.source)
            days = 180 if own < 5 else 45  # full history on first link, rolling window afterwards
            try:
                new.extend(p.pull_activities(athlete, days))
            except Exception as exc:
                self.db.log_sync(p.log_component, "error", f"Activities pull: {exc}"[:500], athlete.athlete_id)
            try:
                wellness += p.pull_wellness(athlete)
            except Exception as exc:
                self.db.log_sync(p.log_component, "error", f"Wellness pull: {exc}"[:500], athlete.athlete_id)
        return new, wellness

    def push(self, athlete: Athlete, workouts: list[PlannedWorkout]) -> int | None:
        """Push via the athlete's single push provider. Returns count, or None if nothing is linked."""
        p = self.push_provider(athlete)
        if p is None:
            return None
        try:
            return p.push_planned_workouts(athlete, workouts)
        except Exception as exc:
            last = self.db.last_sync_log(athlete.athlete_id, "watch_push") or {}
            if last.get("status") != "error" or str(exc)[:80] not in str(last.get("message", "")):
                self.db.log_sync("watch_push", "error", f"{p.label} push: {exc}"[:500], athlete.athlete_id)
            return 0
