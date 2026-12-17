"""Runtime configuration for the RunCoach backend (env-driven, Docker friendly)."""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("RUNCOACH_DATA_DIR", str(BASE_DIR / "data"))).resolve()


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Settings:
    data_dir: Path
    db_path: Path
    public_base_url: str
    session_secret: str
    admin_username: str
    admin_password: str
    admin_name: str
    strava_client_id: str = ""
    strava_client_secret: str = ""
    # Optional AI review CLI used by engine/audit.py (disabled by default)
    agy_enabled: bool = False
    agy_bin: str = ""
    agy_model: str = ""
    vapid_contact: str = "mailto:admin@example.com"
    cookie_secure: bool = False


def _load_session_secret(data_dir: Path) -> str:
    env = os.environ.get("RUNCOACH_SESSION_SECRET", "").strip()
    if env:
        return env
    f = data_dir / "session_secret"
    if f.exists():
        return f.read_text().strip()
    val = secrets.token_urlsafe(48)
    f.write_text(val)
    os.chmod(f, 0o600)
    return val


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    return Settings(
        data_dir=DATA_DIR,
        db_path=DATA_DIR / "runcoach.db",
        public_base_url=os.environ.get("RUNCOACH_PUBLIC_URL", "http://localhost:8080").rstrip("/"),
        session_secret=_load_session_secret(DATA_DIR),
        admin_username=os.environ.get("RUNCOACH_ADMIN_USER", "admin"),
        admin_password=os.environ.get("RUNCOACH_ADMIN_PASSWORD", ""),
        admin_name=os.environ.get("RUNCOACH_ADMIN_NAME", "Admin"),
        strava_client_id=os.environ.get("STRAVA_CLIENT_ID", ""),
        strava_client_secret=os.environ.get("STRAVA_CLIENT_SECRET", ""),
        agy_enabled=_env_bool("RUNCOACH_AGY_ENABLED"),
        agy_bin=os.environ.get("RUNCOACH_AGY_BIN", ""),
        agy_model=os.environ.get("RUNCOACH_AGY_MODEL", ""),
        vapid_contact=os.environ.get("RUNCOACH_VAPID_CONTACT", "mailto:admin@example.com"),
        cookie_secure=_env_bool("RUNCOACH_COOKIE_SECURE"),
    )
