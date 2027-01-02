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
     │     engine/      │ │  integrations/   │ │     routing/      │
     │ Dual-Load, VDOT, │ │ WatchSync, ICU,  │ │ RouteService,     │
     │ Optimizer, Twin  │ │ Garmin, Strava,  │ │ Planner, OSM data │
     │ Streams, Planner │ │ Weather, ICS, WP │ │ GPX/TCX/RunGo*    │
     └──────────────────┘ └──────────────────┘ └───────────────────┘
                                    │
                                    ▼
                          ┌───────────────────┐
                          │        db/        │
                          │ SQLite WAL repos  │
                          │ + schema versions │
                          └───────────────────┘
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
- `db/auth.py` — `AuthMixin`: users (own and temporary passwords) and expiring session tokens.
- `db/notifications.py` — `NotificationsMixin`: sync logs (with periodic pruning), Garmin push bookkeeping, Web Push subscriptions, coach chat history, and in-app notifications.
- `db/routes.py` — `RoutesMixin`: generated workout route candidates, active selections, favorites, and optional RunGo sync IDs.
- `db/__init__.py` — Composes all mixins into `Database`.

### `routing/` — Decoupled Automated Running Route Service
See [ROUTING.md](ROUTING.md) for full details, scoring weights, and API specs.

- `routing/models.py`, `routing/geometry.py`, `routing/turns.py` — Dataclasses, spherical geometry and turn-by-turn cues.
- `routing/osm_area.py`, `routing/local_planner.py` — Cached OpenStreetMap extract, and the loop planner and scoring that run on it.
- `routing/exporters.py` — Pluggable `RouteExporter` implementations: universal `GpxExporter` & `TcxExporter` (Garmin Course / WorkOutDoors), plus optional per-athlete `RunGoExporter` (Apple Watch voice navigation).
- `routing/service.py` — `RouteService` orchestrating generation, persistence, file exports, and optional cloud push/cleanup.

### `coach/` — Transport-Agnostic AI Running Coach
Decouples coaching logic from `bot/telegram_coach.py` so the Web UI, Telegram bot, and weekly audit share one service cleanly.

- `coach/guard.py` — Strict running-only security filter (`is_blocked_off_topic_request`) rejecting host/system/credential prompts before reaching any LLM backend.
- `coach/claude.py` — `AICoach` (per-athlete scoped tool use, strict argument checks).
- `coach/connection.py` — connection to OpenRouter (linked in the app) or the Anthropic API (environment), error texts and privacy filter.
- `coach/nl_parser.py` — Deterministic Dutch natural-language intent parser (offline fallback).
- `coach/service.py` — `CoachService`: slash commands (`/week`, `/vandaag`, `/status`, `/agenda`, `/sync`, `/nieuw`, `/help`), compact message formatters, Claude/CLI routing, and fallback handling.
- `bot/claude_coach.py` & `bot/nl_parser.py` remain thin compatibility re-exports.

### `web/` — Flask Blueprints, Waitress WSGI & Jinja2 Templates
Replaces the former 1,400-line stdlib `BaseHTTPRequestHandler` (`do_POST` was 917 lines) with a clean Flask application factory and production Waitress WSGI server.

- `web/app.py` — `create_app(service)` factory: registers all Blueprints, configures `MAX_CONTENT_LENGTH` (50 MB; the Garmin archive upload raises it to 500 MB for itself), enforces global CSRF `Origin`/`Referer` checks on **all** `POST` endpoints (`before_request`), and attaches security headers (`X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin`, HSTS on HTTPS).
- `web/state.py` — `WebAppState` (thread-safe locks, login/chat rate limits, OAuth state nonces, lazy `WebPushManager`) and request helpers (`current_user`, `can_access_athlete`, `check_csrf_origin`, `resolve_form_athlete`).
- `web/server.py` — `run_server()` powered by `waitress.serve`, plus a Werkzeug-backed `RunCoachHTTPServer` compatibility wrapper for live-socket integration tests.
- `web/routes/` — Domain Blueprints:
  - `auth.py` — `/login`, `/logout`, `/new-password`, `/actions/change_password`, and for the admin `/actions/user_add`, `/actions/user_password` (adding lives in `accounts.py`)
  - `views.py` — `/`, `/health`, `/sw.js`, `/static/*`, `/calendar/<athlete_id>/<token>.ics`, `/auth/strava/*`
  - `plan.py` — `/actions/recalc`, `/actions/sync`, `/actions/toggle_shadow`, `/actions/runner_name`, `/actions/user_delete` (the erasing lives in `deletion.py`), `/actions/move`, `/actions/easier`, `/actions/shorter`, `/actions/preferences`, `/actions/calendar_overrides`, `/actions/clear_overrides`, `/actions/external_sport`, `/actions/day_quick_edit`, `/actions/sport_break_*`, `/actions/activity_rpe`, `/actions/readiness`
  - `integrations.py` — `/actions/import_strava_archive`, `/actions/import_garmin_archive`, `/actions/strava_app`, `/actions/run_audit`, `/actions/weather_location`, `/actions/watch_profile`, `/actions/garmin_key`, `/actions/garmin_push`, `/actions/integrations`
  - `api.py` — `/api/push/*`, `/api/notifications/*`, `/api/athletes/*`, `/api/activities/rpe`, `/api/external-sport/checkin`, `/api/coach/*`
  - `routes_api.py` — `/api/athletes/<id>/routes/*`, `/api/routes/generate`, `/api/routes/select`, `/api/routes/favorite`, `/api/routes/push` (GPX/TCX & optional RunGo)
- `web/templating.py` & `web/templates/` — Jinja2 environment (`autoescape=True`) with `base.html`, `login.html`, `dashboard.html`, and `components/notifications_view.html`.
- `web/components/` & `web/static/` — Dashboard view renderers, CSS, PWA Service Worker (`sw.js`), and vanilla JS (`app.js`).

### `engine/` — Physiology & Adaptive Optimization Core
- `calibration.py` — VDOT, Karvonen HR zones, Huber-weighted stream-first VDOT calibration, race predictions.
- `stream_metrics.py` — 1 Hz stream analysis (Banister TRIMP, Minetti 2002 GAP Normalized Speed, eccentric downhill load, cadence-lock filter, biomechanical fatigue drift, passive `HRR60`, step-by-step execution).
- `metrics.py` — Dual-load physiology (Cardio CTL 42d / ATL 7d, Tendon/Impact CTL 56d / ATL 7d, uncoupled ACWR).
- `digital_twin.py` — Critical Speed & D', archetype fitting, durability index, stateless RPE tolerance.
- `wellness.py` — Biometric readiness (EWMA HRV for rMSSD & SDNN, 2-day RHR delta, acute vs. chronic sleep debt, illness detection).
- `optimizer.py` & `planner.py` — 21-day Beam Search + Simulated Annealing trajectory optimizer, Nielsen 30d single-session spike cap, 5-day long-run spacing, Bosquet exponential taper, earned deload gating.
- `jump.py` — Rule for a run much longer than the longest of the 30 days before it (more than 10%, about double): the warnings the athlete reads and the easy days around it.
- `season.py` — Several races in one season (`Preferences.races`, used with two or more races, or one race with its own distance): week calendar counted back from every race (build, taper, race, recovery), long-run milestones, plain-Dutch season lines and feasibility warnings. Up to 3 runs a week: two build weeks, then a lighter one; in weeks too small for normal runs the optimizer keeps the run count with short easy runs around one longest run. Otherwise it is not used and plans are unchanged.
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

## Systeemstatus

Admin card under Instellingen → Beheer (`web/components/system_status.py`). `checks.py` actively checks every
configured connection with one small read; the scheduler runs `cli.py check` at start and every 15 minutes, and the
button "Nu controleren" runs them on demand (5 minute cooldown). Results are stored as `check:<key>` in
`service_status`, and the verdict rests on them only. Drawing the page calls no service.

| Connection | What is checked | Automatically every |
|---|---|---|
| Garmin read | key → token, then the newest activity (Personal API) | 6 h |
| Garmin watch upload | stored session: one profile read; never the password, nothing to the watch | 12 h |
| Intervals.icu, Strava | own athlete profile (Strava: token refreshed when expired) | 1 h |
| Telegram | `getMe` per bot token (not whether the bot process runs) | 1 h |
| AI coach | OpenRouter key info (per-key limit only) or Anthropic model info; both free | 1 h |
| Weather, map data, elevation | tiny forecast for 0,0; Overpass `/status`; HEAD of one tile | 1 h |
| Map tiles | HEAD of one tile, no image | 24 h |
| Calendar | the .ics starts like a calendar | 1 h |
| Web push | VAPID keys match, subscriptions complete; delivery only with the test button | 15 min |
| Database, disk | `quick_check`, free space | 15 min |
| Scheduler | time since it last ran a check or job | on drawing |

Not checked: RunGo (would need a password login), a custom Overpass address without `/interpreter`.
A 429 pauses that connection for the time the service names, otherwise 60 minutes; checks skip it until then.
The stored Garmin session is used by one process at a time (`tokens.lock`).
Error texts are cleaned before they are stored and shown as our own Dutch words. The action log (`sync_logs`,
with `duration_ms`; 5000 rows, 30 days) is kept as before.

---

## 4. Module Reference

### Core Training Engine (`engine/` & `models.py`)
- `models.py` — Dataclasses for `Athlete`, `Preferences`, `Activity`, `PlannedWorkout`, `WorkoutStep`, `FitnessSnapshot`, `WellnessDay`, `DayOverride`, `ExternalSportConfig`.
- `engine/calibration.py` — Jack Daniels VDOT & pace zones (`0.66–0.72` VDOT easy band), Karvonen HR zones, idempotent Huber-weighted stream-first VDOT calibration, HR-vs-pace regression, Riegel durability race predictions.
- `engine/stream_metrics.py` — Second-by-second Banister TRIMP, 30s Minetti (2002) GAP Normalized Speed (`±2%` deadband) + eccentric downhill impact, zero-lag raw 1 Hz `distance` + watch FIT-lap step execution analysis, speed-controlled intra-run GCT/Vertical-Ratio fatigue drift, and passive Lamberts `HRR60` logging.
- `engine/metrics.py` — Dual-load physiology: sex-specific Banister TRIMP + GAP rTSS (Cardio CTL 42d / ATL 7d) and Orthopedic/Tendon load (CTL 56d / ATL 7d), uncoupled EWMA ACWR, monotony/strain, steady-state Efficiency Factor.
- `engine/digital_twin.py` — Personal physiological parameter fitting: Critical Speed (CS) & D' envelope, runner archetype, personal fatigue decay `tau_atl`, cardiovascular + biomechanical durability index, stateless EWMA RPE tolerance.
- `engine/wellness.py` — Biometric readiness & recovery model (EWMA HRV supporting both rMSSD & Apple Watch SDNN, 2-day RHR delta, acute vs. chronic sleep debt, alcohol-rebound vs. illness differentiation).
- `engine/external_sport.py` — Concurrent sport load modeling (e.g., Sunday amateur football: MD-1 / MD+1 / MD+2 recovery protection, seasonal breaks).
- `engine/optimizer.py` — 2-phase Beam Search + Simulated Annealing 21-day trajectory optimizer with 6-part multi-objective scoring, Nielsen 30d single-session spike guardrail, 5-day minimum spacing between `LONG_RUN`s, and Bosquet exponential taper.
- `engine/jump.py` — One rule for a run that is much longer than the recent ones: warning text and easy days around it.
- `engine/planner.py` — Macro periodization (base/build/peak/taper/deload), weekly target minutes, and coach rationale generation.
- `engine/workouts.py` — Structured workout builder (Easy, Economy, Long Run, Strides, Progression, Norwegian Sub-Threshold Cruise, Threshold/VO2max Intervals, 6-min Assessment).
- `engine/joint_run.py` — Joint Run ("Samenloopdag") post-processor aligning two runners step-for-step with load-compensated solo continuation for the faster runner.
- `engine/adherence.py` — Planned-vs-actual workout adherence scoring (duration, distance, step-by-step sub-pace execution & 5-zone HR discipline).
- `engine/audit.py` — Automated physiological safety & consistency checks.

### Backend, CLI, AI Coach & Integrations
- `config.py`, `models.py`, `service.py`, `cli.py` — Environment-driven configuration loader, domain models, orchestration service (`recalculate_plan`, week-lock policy, sync, joint-run alignment), and CLI (`web`, `bot`, `sync`, `plan`, `weekly-plan`, `briefing`, `daily-briefing`, `audit`, `simulate`, `set-password`).
- `db/` — Modular SQLite (WAL) persistence package with versioned migrations (`schema.py`, `base.py`, `athletes.py`, `activities.py`, `workouts.py`, `routes.py`, `auth.py`, `notifications.py`).
- `routing/` — Decoupled running route service (`service.py`, `local_planner.py`, `osm_area.py`, `joint.py`, `turns.py`, `geometry.py`, `exporters.py`, `models.py`) with GPX/TCX exports and optional per-athlete RunGo push. See [ROUTING.md](ROUTING.md).
- `coach/` — Transport-agnostic AI running coach service (`service.py`, `guard.py`, `claude.py`, `nl_parser.py`) shared by both the Web UI and Telegram bot.
- `integrations/intervals_icu.py` — Intervals.icu bi-directional sync: pulls activities, 1 Hz streams (`time, distance, fixed_altitude, velocity_smooth, heartrate, cadence, stance_time, vertical_oscillation, step_length`), FIT laps (`/intervals`), optical cadence-lock filter, wellness (HRV/RHR/sleep), and pushes structured pace-targeted workouts to Garmin & Apple Watch.
- `integrations/watch_providers.py` — Generic watch layer (Garmin & Apple Watch): every linked connection is read, exactly one push connection per runner. See `docs/WATCHES.md`.
- `integrations/garmin.py` — Direct Garmin Connect: official Personal API read (activities + FIT streams, HRV, sleep, resting HR) and structured-workout push to the Garmin calendar. See `docs/GARMIN.md`.
- `integrations/weather.py` — Open-Meteo 16-day forecast + Ely et al. (2007) / Dew-Point heat pace adjustment (`heat_pace_factor`).
- `integrations/calendar_ics.py`, `integrations/garmin_export.py`, `integrations/strava.py`, `integrations/strava_archive.py`, `integrations/garmin_archive.py`, `integrations/web_push.py` — Outbound/inbound iOS Calendar ICS, Garmin JSON/ZWO export, Strava OAuth & ZIP archive import, VAPID Web Push.
- `web/` — Flask Blueprints (`app.py`, `state.py`, `routes/auth.py`, `routes/views.py`, `routes/plan.py`, `routes/integrations.py`, `routes/api.py`, `routes/routes_api.py`), Waitress WSGI server (`server.py`), Jinja2 templates (`templates/`), dashboard components (`components/`), and PWA static assets (`static/`, incl. self-hosted Leaflet).
- `bot/telegram_coach.py` — Optional Telegram bot transport layer (polling, inline keyboards, notifications) delegating coaching intelligence to `coach/`.
- `tests/`, `pyproject.toml`, `.github/workflows/ci.yml` — Modular `pytest` test suite and GitHub Actions CI (`ruff` + `pytest`).
