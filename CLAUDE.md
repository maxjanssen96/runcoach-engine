# CLAUDE.md — RunCoach Repository Guide

This file gives coding agents (Claude Code, etc.) a fast, accurate map of the RunCoach codebase, layer boundaries, conventions, and verification commands.

## Quick Commands

```bash
# Install dev & runtime dependencies
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt

# Run full test suite (42 tests)
pytest -v

# Lint
ruff check .

# Run web server locally (Flask + Waitress on :8765)
python3 cli.py web

# Run offline 6-week planning simulation
python3 cli.py simulate
```

## Architecture & Layer Boundaries

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the full design and refactoring map.

| Layer | Path | Responsibility | Import rules |
|---|---|---|---|
| **Models & Config** | `models.py`, `config.py` | Pure dataclasses & env-driven `Settings` | Stdlib only |
| **Persistence** | `db/` (`schema.py`, `base.py`, `athletes.py`, `activities.py`, `workouts.py`, `auth.py`, `notifications.py`) | SQLite (WAL) + `PRAGMA user_version` migrations; unified `Database` facade in `db/__init__.py` | `models`, stdlib |
| **Physiology Engine** | `engine/` (`calibration.py`, `stream_metrics.py`, `metrics.py`, `digital_twin.py`, `wellness.py`, `external_sport.py`, `optimizer.py`, `planner.py`, `workouts.py`, `joint_run.py`, `adherence.py`, `audit.py`) | Pure training science, 1 Hz stream analysis, 21-day trajectory optimization, adherence & sanity audits | `models`, `engine/*` (only `audit.py` orchestrates `service` / `coach.claude`) |
| **Integrations** | `integrations/` (`watch_providers.py`, `intervals_icu.py`, `garmin.py`, `fit_streams.py`, `strava.py`, `strava_archive.py`, `weather.py`, `calendar_ics.py`, `garmin_export.py`, `web_push.py`) | External watch/calendar/weather/push APIs | `models`, `db`, `engine` |
| **Application Service** | `service.py` (`RunCoachService`) | Orchestrates sync, calibration, planning, week-lock policy, joint runs, per-athlete thread + `fcntl.flock` locks | `config`, `db`, `engine`, `integrations`, `models` |
| **AI Coach** | `coach/` (`service.py`, `guard.py`, `claude.py`, `nl_parser.py`) | Transport-agnostic AI coach (Claude tool use, CLI bridge, Dutch NL fallback, running-only scope guard) | `config`, `models`, `engine`, `service` (never imports `web` or `bot`) |
| **Web App** | `web/` (`app.py`, `state.py`, `server.py`, `templating.py`, `ui.py`, `routes/*.py`, `templates/`, `components/`, `static/`) | Flask app factory (`create_app`), 5 domain Blueprints, Jinja2 templates (`autoescape=True`), Waitress WSGI server | `service`, `coach`, `integrations`, `models` (never imports `bot` for chat) |
| **Telegram Bot** | `bot/telegram_coach.py` | Optional Telegram polling, inline keyboards & notification delivery; delegates coaching to `coach.service.CoachService` | `coach`, `service`, `models` |
| **CLI & Scheduler** | `cli.py`, `docker/scheduler.py` | CLI subcommands (`web`, `bot`, `sync`, `plan`, `weekly-plan`, `briefing`, `daily-briefing`, `audit`, `simulate`, `set-password`) | Any layer |

## Key Invariants — Do Not Break

1. **Backward-compatible public facades:**
   - `from db import Database, hash_password, verify_password` must continue to work via `db/__init__.py`.
   - `bot/claude_coach.py` and `bot/nl_parser.py` are thin re-exports of `coach.claude` and `coach.nl_parser`.
   - `web.server.run_server()` and `web.server.RunCoachHTTPServer` remain supported.
2. **Non-destructive DB seeding & migrations:**
   - `Database.seed_default_athletes()` and `seed_default_users()` only seed demo rows (`runner_a`, `runner_b`) when the `athletes`/`users` tables are empty. Never insert demo rows into populated databases.
   - Schema changes must be added idempotently in `db/schema.py` with an incremented `SCHEMA_VERSION`.
3. **Security boundaries:**
   - CSRF `Origin`/`Referer` verification runs globally in `web/app.py` (`before_request`) for **all** `POST` routes including multipart uploads (`/actions/import_strava_archive`).
   - Every athlete-scoped route must verify `can_access_athlete(user, athlete_id)`.
   - All user-controlled strings in Jinja2 templates rely on `autoescape=True`; use `|safe` only for pre-escaped component HTML.
   - AI Coach prompts pass through `coach.guard.is_blocked_off_topic_request()` before calling any model backend.
4. **No personal/deployment details in code:**
   - Deployment-specific values (URLs, coordinates, quick-login hints, tokens, default athlete) belong in environment variables (`config/env` or `~/.config/runcoach/env`), never hardcoded in Python or templates.
5. **Testing expectations:**
   - Add or update tests in `tests/` (`test_engine_core.py`, `test_engine_streams_wellness.py`, `test_integrations_and_db.py`, `test_web_and_security.py`, `test_coach_and_bot.py`) for every behavioral change.
   - Keep `pytest -v` and `ruff check .` green before opening a PR.
