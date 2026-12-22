# RunCoach Architecture & Refactoring Guide

This document explains how RunCoach is structured after the Phase 1 + 2 architecture refactoring, how the layers interact, and where code moved from the earlier monolithic layout.

---

## 1. High-Level Architecture

```
                         ┌────────────────────────┐
                         │  cli.py / scheduler.py │
                         └───────────┬────────────┘
                                     │
         ┌───────────────────────────┼───────────────────────────┐
         ▼                           ▼                           ▼
┌──────────────────┐       ┌──────────────────┐       ┌─────────────────────┐
│    web/ (Flask)  │       │  bot/ (Telegram) │       │   engine/audit.py   │
│  app.py + routes │       │ telegram_coach.py│       └──────────┬──────────┘
│  templates (J2)  │       └────────┬─────────┘                  │
└────────┬─────────┘                │                            │
         │                          ▼                            │
         │                ┌──────────────────┐                   │
         └───────────────►│     coach/       │◄──────────────────┘
                          │ service / claude │
                          │ guard / nl_parser│
                          └────────┬─────────┘
                                   │
                                   ▼
                         ┌────────────────────┐
                         │ service.py         │
                         │ (RunCoachService)  │
                         └────┬─────┬─────┬───┘
                              │     │     │
               ┌──────────────┘     │     └──────────────┐
               ▼                    ▼                    ▼
     ┌──────────────────┐ ┌──────────────────┐ ┌───────────────────┐
     │     engine/      │ │  integrations/   │ │        db/        │
     │ Dual-Load, VDOT, │ │ WatchSync, ICU,  │ │ SQLite WAL repos  │
     │ Optimizer, Twin  │ │ Garmin, Strava,  │ │ + schema versions │
     │ Streams, Planner │ │ Weather, ICS, WP │ └───────────────────┘
     └──────────────────┘ └──────────────────┘
```

---

## 2. Directory & Module Map

### `db/` — Modular SQLite Persistence
Replaces the former 1,576-line `db.py` monolith while preserving `from db import Database, hash_password, verify_password`.

- `db/schema.py` — Full `SCHEMA_SQL`, `SCHEMA_VERSION`, and idempotent `apply_migrations(conn)` backed by `PRAGMA user_version`.
- `db/base.py` — `BaseDatabase` (WAL mode, `busy_timeout=30000`, `foreign_keys=ON`, transactional `connect()` context manager) and PBKDF2-HMAC-SHA256 password hashing.
- `db/athletes.py` — `AthletesMixin`: athlete CRUD, OAuth tokens, and empty-table-only demo seeding (`runner_a`, `runner_b`).
- `db/activities.py` — `ActivitiesMixin`: activities with cross-source deduplication (`±3h`, `±3%` distance, `±20s` duration), readiness check-ins, and daily wellness biometrics.
- `db/workouts.py` — `WorkoutsMixin`: planned workouts, reconciliation, day overrides, and joint run days.
- `db/auth.py` — `AuthMixin`: users and expiring session tokens.
- `db/notifications.py` — `NotificationsMixin`: sync logs (with periodic pruning), Garmin push bookkeeping, Web Push subscriptions, coach chat history, and in-app notifications.
- `db/__init__.py` — Composes all mixins into `Database`.

### `coach/` — Transport-Agnostic AI Running Coach
Decouples coaching logic from `bot/telegram_coach.py` so the Web UI, Telegram bot, and weekly audit share one service cleanly.

- `coach/guard.py` — Strict running-only security filter (`is_blocked_off_topic_request`) rejecting host/system/credential prompts before reaching any LLM backend.
- `coach/claude.py` — `ClaudeCoach` (Anthropic Messages API with per-athlete scoped tool use).
- `coach/nl_parser.py` — Deterministic Dutch natural-language intent parser (offline fallback).
- `coach/service.py` — `CoachService`: slash commands (`/week`, `/vandaag`, `/status`, `/agenda`, `/sync`, `/nieuw`, `/help`), compact message formatters, Claude/CLI routing, and fallback handling.
- `bot/claude_coach.py` & `bot/nl_parser.py` remain thin compatibility re-exports.

### `web/` — Flask Blueprints, Waitress WSGI & Jinja2 Templates
Replaces the former 1,400-line stdlib `BaseHTTPRequestHandler` (`do_POST` was 917 lines) with a clean Flask application factory and production Waitress WSGI server.

- `web/app.py` — `create_app(service)` factory: registers all Blueprints, configures `MAX_CONTENT_LENGTH` (50 MB), enforces global CSRF `Origin`/`Referer` checks on **all** `POST` endpoints (`before_request`), and attaches security headers (`X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin`, HSTS on HTTPS).
- `web/state.py` — `WebAppState` (thread-safe locks, login/chat rate limits, OAuth state nonces, lazy `WebPushManager`) and request helpers (`current_user`, `can_access_athlete`, `check_csrf_origin`, `resolve_form_athlete`).
- `web/server.py` — `run_server()` powered by `waitress.serve`, plus a Werkzeug-backed `RunCoachHTTPServer` compatibility wrapper for live-socket integration tests.
- `web/routes/` — Domain Blueprints:
  - `auth.py` — `/login`, `/logout`, `/actions/change_password`
  - `views.py` — `/`, `/health`, `/sw.js`, `/static/*`, `/calendar/<athlete_id>/<token>.ics`, `/auth/strava/*`
  - `plan.py` — `/actions/recalc`, `/actions/sync`, `/actions/toggle_shadow`, `/actions/move`, `/actions/easier`, `/actions/shorter`, `/actions/preferences`, `/actions/calendar_overrides`, `/actions/clear_overrides`, `/actions/external_sport`, `/actions/day_quick_edit`, `/actions/sport_break_*`, `/actions/activity_rpe`, `/actions/readiness`
  - `integrations.py` — `/actions/import_strava_archive`, `/actions/strava_app`, `/actions/run_audit`, `/actions/weather_location`, `/actions/watch_profile`, `/actions/garmin_key`, `/actions/garmin_push`, `/actions/integrations`
  - `api.py` — `/api/push/*`, `/api/notifications/*`, `/api/athletes/*`, `/api/activities/rpe`, `/api/external-sport/checkin`, `/api/coach/*`
- `web/templating.py` & `web/templates/` — Jinja2 environment (`autoescape=True`) with `base.html`, `login.html`, `dashboard.html`, and `components/notifications_view.html`.
- `web/components/` & `web/static/` — Dashboard view renderers, CSS, PWA Service Worker (`sw.js`), and vanilla JS (`app.js`).

### `engine/` — Physiology & Adaptive Optimization Core
- `calibration.py` — VDOT, Karvonen HR zones, Huber-weighted stream-first VDOT calibration, race predictions.
- `stream_metrics.py` — 1 Hz stream analysis (Banister TRIMP, Minetti 2002 GAP Normalized Speed, eccentric downhill load, cadence-lock filter, biomechanical fatigue drift, passive `HRR60`, step-by-step execution).
- `metrics.py` — Dual-load physiology (Cardio CTL 42d / ATL 7d, Tendon/Impact CTL 56d / ATL 7d, uncoupled ACWR).
- `digital_twin.py` — Critical Speed & D', archetype fitting, durability index, stateless RPE tolerance.
- `wellness.py` — Biometric readiness (EWMA HRV for rMSSD & SDNN, 2-day RHR delta, acute vs. chronic sleep debt, illness detection).
- `optimizer.py` & `planner.py` — 21-day Beam Search + Simulated Annealing trajectory optimizer, Nielsen 30d single-session spike cap, 5-day long-run spacing, Bosquet exponential taper, earned deload gating.
- `workouts.py`, `joint_run.py`, `external_sport.py`, `adherence.py`, `audit.py`.

### `tests/`, Tooling & CI
- `pyproject.toml` — Packaging metadata, `pytest` configuration, and `ruff` linting rules.
- `.github/workflows/ci.yml` — Runs `ruff check .` and `pytest -v` on Python 3.12 and 3.13 for pushes and PRs.
- `tests/` — Modular test suite split by domain:
  - `tests/base.py` — Isolated temporary SQLite DB fixture (`RunCoachTestCase`)
  - `tests/test_engine_core.py` — VDOT, zones, ACWR, periodization, optimizer, external sport, taper, deloads
  - `tests/test_engine_streams_wellness.py` — Streams, HRV/RHR wellness, adherence, joint runs, week-lock, engine v7
  - `tests/test_integrations_and_db.py` — ICS, Garmin/Intervals exports, Strava archive CSV, DB migrations & non-destructive seeding
  - `tests/test_web_and_security.py` — Auth isolation, CSRF (including multipart uploads), Jinja2 autoescaping, calendar AJAX, security checks
  - `tests/test_coach_and_bot.py` — Decoupled `CoachService`, scope guard, Dutch NL parser, Telegram bot routing & reminders

---

## 3. Refactoring File-Move Cheat Sheet (for Open Branches / PRs)

| Old Location | New Location | Notes |
|---|---|---|
| `db.py` | `db/*.py` (`db/__init__.py`) | `from db import Database` is unchanged |
| `web/server.py` (`do_GET`/`do_POST`) | `web/app.py` + `web/routes/*.py` + `web/state.py` | Flask Blueprints; `web/server.py` now hosts Waitress + `RunCoachHTTPServer` wrapper |
| Inline HTML in `web/ui.py` & `notifications_view.py` | `web/templates/*.html` via `web/templating.py` | Jinja2 `autoescape=True` |
| AI coach logic in `bot/telegram_coach.py` | `coach/service.py` & `coach/guard.py` | Shared by Web chat and Telegram |
| `bot/claude_coach.py` & `bot/nl_parser.py` | `coach/claude.py` & `coach/nl_parser.py` | Old paths kept as compatibility re-exports |
| Hardcoded host/location/quick-user defaults | `config.py` env vars (`.env.example`) | Set `RUNCOACH_PUBLIC_BASE_URL`, `RUNCOACH_WEATHER_*`, `RUNCOACH_VAPID_SUBJECT`, `RUNCOACH_LOGIN_QUICK_USERS`, `RUNCOACH_DEFAULT_ATHLETE` |
| Single-file tests | `tests/test_*.py` + `tests/base.py` | Included in repo + GitHub Actions CI |
