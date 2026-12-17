# Watches: Garmin and Apple Watch

RunCoach supports Garmin and Apple Watch through one shared watch layer (`integrations/watch_providers.py`). The runner chooses their platform and model under **Instellingen → Horloge**. Below that card, the page shows how to link that platform.

## What each platform uses

| Platform | Read (runs, HR, HRV, sleep) | Workouts to the watch |
|---|---|---|
| **Garmin** | Direct: Garmin Connect Personal API (official), and/or Intervals.icu | Direct: Garmin Connect calendar (see [GARMIN.md](GARMIN.md)), or Intervals.icu → Garmin Connect |
| **Apple Watch** | Intervals.icu (filled by the Intervals Companion or HealthFit iPhone app) | Intervals.icu → Intervals Companion → Apple WorkoutKit |

Apple has no web API for Health or Workouts, so an Apple Watch always goes through an iPhone app. The iOS Calendar subscription (`.ics`) works for every platform.

## Rules of the watch layer

- **Read:** every linked connection is pulled on each sync. Cross-source duplicates (the same run arriving from Garmin and from Intervals.icu) are dropped by `Database.upsert_activity`. A new connection fetches 180 days of history, then switches to a rolling window.
- **Push:** exactly **one** connection per runner, so a workout never shows up on the watch twice. That is the first linked connection in `PUSH_PRIORITY` for the runner's platform:
  - `garmin`: `garmin_connect` (direct), then `intervals`
  - `apple_watch`: `intervals`
- Push results are logged as sync-log component `watch_push`. The header pill ("Horloge niet gekoppeld", "Shadow-modus", "Watch-sync actief", …) reads that log, and the shadow/live toggle is only shown when there is a push connection.

## Adding a platform or connection

Implement the `WatchProvider` protocol, or wrap an existing client with `ClientProvider`:

```python
def my_provider(client) -> ClientProvider:
    return ClientProvider(
        key="coros", label="COROS", platforms=("coros",), source="coros", log_component="coros",
        _can_read=lambda a: client.read_configured(a),
        _can_push=lambda a: client.push_configured(a),
        _pull_activities=lambda a, d: client.pull_activities(a, days_back=d),
        _pull_wellness=lambda a: client.pull_wellness(a),
        _push=lambda a, ws: client.push_planned_workouts(a, ws),
    )
```

Then:
1. Add the platform to `WATCH_PLATFORMS`.
2. Add its order to `PUSH_PRIORITY`.
3. Register the provider in `RunCoachService.__init__`.
4. Add a settings card for linking it.

No sync or push code changes are needed.
