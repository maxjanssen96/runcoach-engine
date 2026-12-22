"""Modular SQLite persistence layer for RunCoach.

Public facade `Database` combines domain repository mixins while preserving full
backward compatibility for `from db import Database, hash_password, verify_password`.
"""

from __future__ import annotations

from db.activities import ActivitiesMixin
from db.athletes import AthletesMixin
from db.auth import AuthMixin
from db.base import BaseDatabase, hash_password, verify_password
from db.notifications import NotificationsMixin
from db.schema import SCHEMA_SQL, SCHEMA_VERSION
from db.workouts import WorkoutsMixin


class Database(
    AthletesMixin,
    ActivitiesMixin,
    WorkoutsMixin,
    AuthMixin,
    NotificationsMixin,
    BaseDatabase,
):
    """Unified SQLite persistence facade composed from domain repository mixins."""


__all__ = [
    "Database",
    "SCHEMA_SQL",
    "SCHEMA_VERSION",
    "hash_password",
    "verify_password",
]
