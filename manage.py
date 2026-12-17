"""RunCoach admin CLI.

  python manage.py add-user <username> <name> [--sex male|female] [--admin] [--hr-max N] [--hr-rest N]
        (password read from RUNCOACH_NEW_PASSWORD or prompted)
  python manage.py set-athlete <athlete_id> key=value ...   e.g. hr_max=<bpm> hr_rest=<bpm> sex=<male|female>
  python manage.py list
  python manage.py sync <athlete_id> [--full]
  python manage.py recalc <athlete_id>
  python manage.py demo-data <athlete_id> [--days 120]      synthetic runs (for local dev only)
"""

from __future__ import annotations

import argparse
import getpass
import os
import random
from datetime import date, datetime, timedelta

from config import get_settings
from models import Activity, Athlete
from service import RunCoachService


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("add-user")
    p.add_argument("username")
    p.add_argument("name")
    p.add_argument("--sex", default="male", choices=["male", "female"])
    p.add_argument("--admin", action="store_true")
    p.add_argument("--hr-max", type=int, default=190)
    p.add_argument("--hr-rest", type=int, default=55)
    p.add_argument("--watch", default="garmin", choices=["garmin", "apple_watch"])
    p.add_argument("--watch-model", default="")
    p = sub.add_parser("set-athlete")
    p.add_argument("athlete_id")
    p.add_argument("pairs", nargs="+")
    sub.add_parser("list")
    p = sub.add_parser("sync")
    p.add_argument("athlete_id")
    p.add_argument("--full", action="store_true")
    p = sub.add_parser("recalc")
    p.add_argument("athlete_id")
    p = sub.add_parser("demo-data")
    p.add_argument("athlete_id")
    p.add_argument("--days", type=int, default=120)
    a = ap.parse_args()

    svc = RunCoachService(get_settings())
    svc.ensure_bootstrap_admin()
    if a.cmd == "add-user":
        pw = os.environ.get("RUNCOACH_NEW_PASSWORD") or getpass.getpass("Password: ")
        if len(pw) < 8:
            raise SystemExit("password must be >= 8 chars")
        ath = svc.create_athlete_user(a.username, pw, a.name, sex=a.sex, is_admin=a.admin, hr_max=a.hr_max,
                                      hr_rest=a.hr_rest, watch_platform=a.watch, watch_model=a.watch_model)
        print(f"created {ath.athlete_id}")
    elif a.cmd == "set-athlete":
        ath = svc.db.get_athlete(a.athlete_id)
        for pair in a.pairs:
            k, v = pair.split("=", 1)
            cur = getattr(ath, k)
            setattr(ath, k, type(cur)(v) if cur is not None and not isinstance(cur, bool) else
                    (v.lower() in ("1", "true", "yes") if isinstance(cur, bool) else v))
        svc.db.upsert_athlete(ath)
        print("ok")
    elif a.cmd == "list":
        for ath in svc.db.list_athletes():
            u = svc.db.get_user_by_athlete(ath.athlete_id) or {}
            print(f"{ath.athlete_id:12} {ath.name:20} admin={bool(u.get('is_admin'))} vdot={ath.vdot:.1f} "
                  f"hr={ath.hr_rest}/{ath.hr_max} intervals={'yes' if svc.intervals.is_configured(ath) else 'no'}")
    elif a.cmd == "sync":
        print(svc.sync_athlete(a.athlete_id, full=a.full))
    elif a.cmd == "recalc":
        ws, snap, notes = svc.recalculate_plan(a.athlete_id)
        print(f"{len(ws)} workouts; CTL {snap.ctl:.1f} ACWR {snap.acwr:.2f} {snap.risk_band}")
        for n in notes:
            print(" -", n)
    elif a.cmd == "demo-data":
        demo(svc, a.athlete_id, a.days)


def demo(svc: RunCoachService, aid: str, days: int) -> None:
    ath: Athlete = svc.db.get_athlete(aid)
    if ath is None:
        raise SystemExit(f"unknown athlete {aid!r} (see: manage.py list)")
    rnd = random.Random(42)
    today = date.today()
    n = 0
    for k in range(days, 0, -1):
        d = today - timedelta(days=k)
        if d.weekday() not in (1, 3, 6):
            continue
        mins = 60 + rnd.randint(-5, 25) if d.weekday() == 6 else 35 + rnd.randint(-5, 10)
        pace = 340 + rnd.randint(-15, 20)  # sec/km
        secs = mins * 60
        act = Activity(
            activity_id=f"{aid}-demo-{d.isoformat()}", athlete_id=aid, source="sim", external_id=d.isoformat(),
            start_time=datetime.combine(d, datetime.min.time()).replace(hour=18), sport_type="Run",
            distance_m=secs / pace * 1000, moving_time_sec=secs, elapsed_time_sec=secs + 60,
            avg_hr=145 + rnd.randint(-6, 8), max_hr=170 + rnd.randint(-5, 8), elevation_gain_m=20,
            avg_cadence=168, name="Demo run",
        )
        from engine.metrics import compute_activity_loads

        svc.db.upsert_activity(compute_activity_loads(act, ath))
        n += 1
    print(f"inserted {n} demo runs")


if __name__ == "__main__":
    main()
