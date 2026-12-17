# RunCoach backend: setup, configuration & known gaps

The engine and `web/` components import modules that were not in the repo
(`service`, `config`, `db`, `integrations.web_push`), so the app could not start.
This adds a minimal backend that implements exactly the interface the existing code calls.
No engine or `web/` file is changed.

## What was added

| File | Role |
|---|---|
| `config.py` | `get_settings()`, `BASE_DIR`, `DATA_DIR` (env-driven, see `.env.example`) |
| `db.py` | `Database`: SQLite (WAL), one JSON document per row, indexed by athlete/date. Tables: users, athletes, activities, planned_workouts, day_overrides, wellness, readiness, joint_run_days, notifications, coach_messages, push_subscriptions, oauth_tokens, kv |
| `service.py` | `RunCoachService`: `recalculate_plan()` (calls `generate_adaptive_plan`, persists calibration/twin, settles past workouts, aligns joint-run days), `get_snapshot()`, `sync_athlete()`, Open-Meteo weather → `WeatherDay.heat_pace_factor`, Strava archive import |
| `integrations/intervals.py` | Intervals.icu activities + 1 Hz streams (→ `analyze_run_streams` into `raw_json`) + wellness (HRV rMSSD/SDNN, RHR, sleep, …) |
| `integrations/strava.py` | Strava OAuth + activity/stream sync (deduplicated against Intervals) |
| `integrations/web_push.py` | `WebPushManager`: VAPID keypair in `/data`, sends via `pywebpush` |
| `server.py` | FastAPI app: login/session, dashboard, every `/actions/*` form and `/api/*` endpoint used by `web/`, `/sw.js`, manifest, ICS feed, Strava OAuth, background sync loop |
| `manage.py` | CLI: `add-user`, `set-athlete`, `list`, `sync`, `recalc`, `demo-data` |
| `Dockerfile`, `compose.yml`, `.env.example` | Container packaging |
| `tests/smoke.py` | End-to-end smoke test (45 checks: pages, all actions, APIs, authz) |

## Run it

```bash
cp .env.example .env        # fill in at least PUBLIC_URL + ADMIN_PASSWORD
docker compose up -d --build
docker exec runcoach python manage.py add-user partner "Partner Name" --sex female   # second athlete
docker exec runcoach python manage.py set-athlete admin hr_max=<bpm> hr_rest=<bpm> sex=<male|female> watch_model="<model>"
```

Local dev without Docker:

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
export RUNCOACH_DATA_DIR=./devdata RUNCOACH_ADMIN_USER=dev RUNCOACH_ADMIN_PASSWORD=devpass123 RUNCOACH_SYNC_INTERVAL_MIN=0
.venv/bin/python manage.py demo-data dev
.venv/bin/uvicorn server:app --reload --port 8765
.venv/bin/python tests/smoke.py http://127.0.0.1:8765 dev devpass123
```

## Configuration needed to use it properly

1. **Athlete profile.** Set `sex`, `hr_max`, `hr_rest` and `watch_platform` for each athlete with
   `manage.py set-athlete`. TRIMP, HR zones and calibration depend on them, and the UI has no form for them.
2. **Data source (per athlete).** Settings → Koppelingen: Intervals.icu athlete ID (`i12345`) + API key.
   The first sync pulls 365 days of activities, streams for runs from the last 150 days, and 90 days of wellness data.
   Activities that Intervals.icu received *from Strava* come back as stubs from its API, so the watch should
   upload to Intervals.icu directly (Garmin Connect / Apple Health link).
3. **HTTPS.** Web Push (service worker) only works in a secure context, so put the app behind a reverse proxy
   with TLS and set `RUNCOACH_COOKIE_SECURE=1`.
4. **Two-runner setup.** Joint runs assume exactly two active athletes (the first other active athlete is the partner).
5. **Weather location.** `weather_lat`/`weather_lon` default to Utrecht. Change them with `set-athlete`.
6. **Backups.** Everything is in `/data` (`runcoach.db`, `vapid_private.pem`, `session_secret`).
   Use `sqlite3 runcoach.db ".backup snap.db"`, and don't copy the live file while it is in WAL mode.

## Still missing / stubbed (UI shows it, backend does not do it yet)

- **Watch push** (`push_to_watch`): structured workouts to Garmin Connect / Apple Watch. Not implemented;
  only a text export (`/api/athletes/{id}/workouts/{date}/intervals.txt`) and an ICS feed exist.
- **Telegram** notifications/bot (`telegram_chat_id` is stored but unused). `engine/audit.py` refers to a
  `TG_NOTIFY_BIN` that is not in the repo.
- **External calendar ICS import** (`external_calendar_ics_url`, `sync_external_calendar`): stored, not read.
- **Coach chat**: only active when an OpenAI-compatible endpoint is configured. The original "agy" integration is unknown.
- **Morning reminder / weekly summary** notifications (the `morning`/`weekly` kinds in `notifications_view`): no scheduler.
- **Static assets**: `web/static/apple-touch-icon.jpg` and `manifest.json` are referenced but missing.
  The backend serves a generated SVG icon and manifest as a fallback.
- **Strava archive import**: summary CSV only (no FIT/GPX streams).
- **Profile settings form** in the UI (see config item 1).
- **Activity tags** from the RPE dialog are stored in `raw_json["rpe_tag"]`; the engine does not use them.

## Design choices worth reviewing

- Day actions ("Maak lichter", "Max 30 min", "Verplaats +1d") are implemented as `DayOverride`s followed by a
  replan, so the optimizer stays the single source of truth. They do not edit workouts directly.
- On replan, unlocked future workouts are replaced. Past `planned` workouts become `completed`/`missed`
  depending on whether a run exists that day. That keeps `render_dashboard` from replanning on every page load.
- Plan horizon = through Sunday of week+2 (what `render_dashboard` displays), with a minimum of 14 days.
- Heat factor ≈ +0.35 %/°C above 15 °C, plus a humidity term, capped at +12 %. This is a placeholder;
  the original formula is unknown.
