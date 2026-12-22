"""RunCoach configuration loader.

Loads environment variables from (in order of precedence):
1. Existing process environment variables
2. ~/.config/runcoach/env (preferred user-local secret location)
3. ./config/env (project-local fallback)
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DEFAULT_DB_PATH = DATA_DIR / "runcoach.db"

ENV_CANDIDATES = [
    Path.home() / ".config" / "runcoach" / "env",
    BASE_DIR / "config" / "env",
]


def configure_logging(level: str | None = None) -> None:
    """Configure structured standard-library logging for RunCoach processes."""
    lvl_name = (level or os.environ.get("RUNCOACH_LOG_LEVEL") or "INFO").strip().upper()
    lvl = getattr(logging, lvl_name, logging.INFO)
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(
            level=lvl,
            format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    else:
        root.setLevel(lvl)


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        values[key] = val
    return values


def load_env() -> dict[str, str]:
    merged: dict[str, str] = {}
    for candidate in reversed(ENV_CANDIDATES):
        merged.update(_parse_env_file(candidate))
    for key, val in merged.items():
        os.environ.setdefault(key, val)
    return merged


def _parse_quick_users(raw: str) -> tuple[tuple[str, str], ...]:
    items: list[tuple[str, str]] = []
    for chunk in raw.split(","):
        part = chunk.strip()
        if not part:
            continue
        if ":" in part:
            uname, label = part.split(":", 1)
            uname = uname.strip().lower()
            label = label.strip() or uname.capitalize()
        else:
            uname = part.lower()
            label = part.capitalize()
        if uname:
            items.append((uname, label))
    return tuple(items)


@dataclass(frozen=True)
class Settings:
    db_path: Path
    timezone: str
    web_host: str
    web_port: int
    public_base_url: str
    default_lat: float
    default_lon: float
    default_location_name: str
    strava_client_id: str
    strava_client_secret: str
    telegram_bot_token: str
    telegram_allowed_chat_ids: tuple[str, ...]
    sync_interval_minutes: int
    agy_enabled: bool
    agy_bin: str
    agy_model: str
    agy_timeout_sec: int
    telegram_bot_tokens: dict[str, str] = field(default_factory=dict)
    # Coach chat provider: "agy" (Antigravity CLI, default) or "claude" (Anthropic Messages API)
    coach_provider: str = "agy"
    anthropic_api_key: str = ""
    claude_model: str = "claude-sonnet-5-5"
    claude_max_tokens: int = 4096
    claude_timeout_sec: int = 120
    vapid_subject: str = "mailto:runcoach@example.com"
    default_athlete: str = "runner_b"
    login_quick_users: tuple[tuple[str, str], ...] = ()
    tg_notify_bin: str = ""

    def token_for_athlete(self, athlete_id: str) -> str:
        """Return the athlete-specific Telegram bot token if configured, else default token."""
        return (
            self.telegram_bot_tokens.get(athlete_id.strip().lower(), "")
            or self.telegram_bot_token
        )


def save_env_values(updates: dict[str, str], target_path: Path | None = None) -> Path:
    """Persist key=value pairs safely (chmod 600) and update current process os.environ."""
    path = target_path or (BASE_DIR / "config" / "env")
    path.parent.mkdir(parents=True, exist_ok=True)
    current = _parse_env_file(path)
    for k, v in updates.items():
        current[k] = v.strip()
        os.environ[k] = v.strip()
    lines = [f"{k}={v}" for k, v in sorted(current.items()) if v]
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(path, 0o600)
    return path


def get_settings() -> Settings:
    load_env()
    raw_chats = os.environ.get("RUNCOACH_TELEGRAM_ALLOWED_CHAT_IDS", "").strip()
    allowed = tuple(c.strip() for c in raw_chats.split(",") if c.strip())
    per_athlete_tokens: dict[str, str] = {}
    prefix = "RUNCOACH_TELEGRAM_BOT_TOKEN_"
    for env_k, env_v in os.environ.items():
        if env_k.startswith(prefix) and env_v.strip():
            aid_key = env_k[len(prefix) :].strip().lower()
            if aid_key:
                per_athlete_tokens[aid_key] = env_v.strip()
    quick_users = _parse_quick_users(os.environ.get("RUNCOACH_LOGIN_QUICK_USERS", ""))
    return Settings(
        db_path=Path(os.environ.get("RUNCOACH_DB_PATH", str(DEFAULT_DB_PATH))),
        timezone=os.environ.get("RUNCOACH_TZ", "Europe/Amsterdam"),
        web_host=os.environ.get("RUNCOACH_WEB_HOST", "0.0.0.0"),
        web_port=int(os.environ.get("RUNCOACH_WEB_PORT", "8765")),
        public_base_url=os.environ.get(
            "RUNCOACH_PUBLIC_BASE_URL", "http://127.0.0.1:8765"
        ).rstrip("/"),
        default_lat=float(os.environ.get("RUNCOACH_WEATHER_LAT", "52.0907")),
        default_lon=float(os.environ.get("RUNCOACH_WEATHER_LON", "5.1214")),
        default_location_name=os.environ.get("RUNCOACH_WEATHER_LOCATION", "Utrecht"),
        strava_client_id=os.environ.get("STRAVA_CLIENT_ID", "").strip(),
        strava_client_secret=os.environ.get("STRAVA_CLIENT_SECRET", "").strip(),
        telegram_bot_token=os.environ.get("RUNCOACH_TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_allowed_chat_ids=allowed,
        sync_interval_minutes=int(os.environ.get("RUNCOACH_SYNC_MINUTES", "30")),
        agy_enabled=os.environ.get("RUNCOACH_AGY_ENABLED", "1").strip()
        not in ("0", "false", "no"),
        agy_bin=os.environ.get("RUNCOACH_AGY_BIN", str(Path.home() / ".local" / "bin" / "agy")),
        agy_model=os.environ.get("RUNCOACH_AGY_MODEL", "gemini-4-neon-low"),
        agy_timeout_sec=int(os.environ.get("RUNCOACH_AGY_TIMEOUT", "180")),
        telegram_bot_tokens=per_athlete_tokens,
        coach_provider=os.environ.get("RUNCOACH_COACH_PROVIDER", "agy").strip().lower() or "agy",
        anthropic_api_key=(
            os.environ.get("RUNCOACH_ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_API_KEY", "")
        ).strip(),
        claude_model=os.environ.get("RUNCOACH_CLAUDE_MODEL", "claude-sonnet-5-5").strip()
        or "claude-sonnet-5-5",
        claude_max_tokens=int(os.environ.get("RUNCOACH_CLAUDE_MAX_TOKENS", "4096")),
        claude_timeout_sec=int(os.environ.get("RUNCOACH_CLAUDE_TIMEOUT", "120")),
        vapid_subject=os.environ.get("RUNCOACH_VAPID_SUBJECT", "mailto:runcoach@example.com").strip()
        or "mailto:runcoach@example.com",
        default_athlete=os.environ.get("RUNCOACH_DEFAULT_ATHLETE", "runner_b").strip().lower()
        or "runner_b",
        login_quick_users=quick_users,
        tg_notify_bin=os.environ.get(
            "RUNCOACH_TG_NOTIFY_BIN", str(Path.home() / ".local" / "bin" / "tg-notify")
        ).strip(),
    )
