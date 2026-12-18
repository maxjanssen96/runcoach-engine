<p align="center">
  <img src="web/static/icon-192.png" width="128" height="128" alt="RunCoach logo">
</p>

# RunCoach — Adaptive Running Coach (Engine + Backend + Web UI)

Self-hosted adaptive running coach in pure Python (`requests` is the only external pip dependency; Web Push uses OpenSSL CLI). All personal credentials, databases, and private deployment details are excluded — two mock demo athletes (`runner_a` admin & `runner_b`) are seeded automatically on first start.

## Quick Start

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example config/env
chmod 600 config/env
# Optional: edit config/env (set RUNCOACH_RUNNER_A_PASSWORD, RUNCOACH_RUNNER_B_PASSWORD, coordinates, etc.)

# Start the web dashboard (default http://0.0.0.0:8765)
.venv/bin/python cli.py web
```

On first start, `db.py` creates `data/runcoach.db` and seeds `runner_a` (admin) and `runner_b`. If passwords weren't set via env vars, randomly generated credentials are written to `data/initial_credentials.txt` (`chmod 600`). You can also set passwords at any time with:

```bash
.venv/bin/python cli.py set-password runner_a <password>
```

## Docker

See [docs/DOCKER.md](docs/DOCKER.md): `cp .env.example .env && docker compose up -d --build` starts the web app plus a scheduler for sync, weekly plan, briefings and audit.

## Coach chat with Claude

Set `RUNCOACH_COACH_PROVIDER=claude` and `ANTHROPIC_API_KEY` to use Claude (tool use, scoped per athlete) for the coach chat, the Telegram bot and the weekly AI audit. See [docs/COACH_CLAUDE_SETUP.md](docs/COACH_CLAUDE_SETUP.md).

## Architecture Overview

### Core Training Engine (`engine/` & `models.py`)
- `models.py` — Dataclasses for `Athlete`, `Preferences`, `Activity`, `PlannedWorkout`, `WorkoutStep`, `FitnessSnapshot`, `WellnessDay`, `DayOverride`, `ExternalSportConfig`.
- `engine/calibration.py` — Jack Daniels VDOT & pace zones (`0.66–0.72` VDOT easy band), Karvonen HR zones, idempotent Huber-weighted stream-first VDOT calibration, HR-vs-pace regression, Riegel durability race predictions.
- `engine/stream_metrics.py` — Second-by-second Banister TRIMP, 30s Minetti (2002) GAP Normalized Speed (`±2%` deadband) + eccentric downhill impact, zero-lag raw 1 Hz `distance` + watch FIT-lap step execution analysis, speed-controlled intra-run GCT/Vertical-Ratio fatigue drift, and passive Lamberts `HRR60` logging.
- `engine/metrics.py` — Dual-load physiology: sex-specific Banister TRIMP + GAP rTSS (Cardio CTL 42d / ATL 7d) and Orthopedic/Tendon load (CTL 56d / ATL 7d), uncoupled EWMA ACWR, monotony/strain, steady-state Efficiency Factor.
- `engine/digital_twin.py` — Personal physiological parameter fitting: Critical Speed (CS) & D' envelope, runner archetype, personal fatigue decay `tau_atl`, cardiovascular + biomechanical durability index, stateless EWMA RPE tolerance.
- `engine/wellness.py` — Biometric readiness & recovery model (EWMA HRV supporting both rMSSD & Apple Watch SDNN, 2-day RHR delta, acute vs. chronic sleep debt, alcohol-rebound vs. illness differentiation).
- `engine/external_sport.py` — Concurrent sport load modeling (e.g., Sunday amateur football: MD-1 / MD+1 / MD+2 recovery protection, seasonal breaks).
- `engine/optimizer.py` — 2-phase Beam Search + Simulated Annealing 21-day trajectory optimizer with 6-part multi-objective scoring, Nielsen 30d single-session spike guardrail, 5-day minimum spacing between `LONG_RUN`s, and Bosquet exponential taper.
- `engine/planner.py` — Macro periodization (base/build/peak/taper/deload), weekly target minutes, and coach rationale generation.
- `engine/workouts.py` — Structured workout builder (Easy, Economy, Long Run, Strides, Progression, Norwegian Sub-Threshold Cruise, Threshold/VO2max Intervals, 6-min Assessment).
- `engine/joint_run.py` — Joint Run ("Samenloopdag") post-processor aligning two runners step-for-step with load-compensated solo continuation for the faster runner.
- `engine/adherence.py` — Planned-vs-actual workout adherence scoring (duration, distance, step-by-step sub-pace execution & 5-zone HR discipline).
- `engine/audit.py` — Automated physiological safety & consistency checks.

### Backend, CLI & Integrations
- `config.py`, `db.py`, `service.py`, `cli.py` — Configuration loader, SQLite (WAL) persistence, orchestration service (`recalculate_plan`, week-lock policy, sync, joint-run alignment), and full CLI (`web`, `bot`, `sync`, `plan`, `weekly-plan`, `briefing`, `daily-briefing`, `audit`, `simulate`, `set-password`).
- `integrations/intervals_icu.py` — Intervals.icu bi-directional sync: pulls activities, 1 Hz streams (`time, distance, fixed_altitude, velocity_smooth, heartrate, cadence, stance_time, vertical_oscillation, step_length`), FIT laps (`/intervals`), optical cadence-lock filter, wellness (HRV/RHR/sleep), and pushes structured pace-targeted workouts to Garmin & Apple Watch.
- `integrations/watch_providers.py` — Generic watch layer (Garmin & Apple Watch): every linked connection is read, exactly one push connection per runner. See `docs/WATCHES.md`.
- `integrations/garmin.py` — Direct Garmin Connect: official Personal API read (activities + FIT streams, HRV, sleep, resting HR) and structured-workout push to the Garmin calendar. See `docs/GARMIN.md`.
- `integrations/weather.py` — Open-Meteo 16-day forecast + Ely et al. (2007) / Dew-Point heat pace adjustment (`heat_pace_factor`).
- `integrations/calendar_ics.py`, `integrations/garmin_export.py`, `integrations/strava.py`, `integrations/strava_archive.py`, `integrations/web_push.py` — Outbound/inbound iOS Calendar ICS, Garmin JSON/ZWO export, Strava OAuth & ZIP archive import, zero-dependency VAPID Web Push.
- `web/server.py`, `web/ui.py`, `web/components/*`, `web/static/*` — Authenticated mobile-first PWA dashboard, interactive fitness chart, 2-week calendar, workout detail sheets, and Service Worker.
- `bot/telegram_coach.py`, `bot/nl_parser.py` — Optional Telegram coach bot with deterministic Dutch natural-language parser.
