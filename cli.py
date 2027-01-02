#!/usr/bin/env python3
"""RunCoach CLI entrypoint for web server, Telegram bot, sync, planning, coach actions & simulation."""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta

import checks
from bot.telegram_coach import TelegramCoachBot, run_all_bots_forever
from config import coach_link, configure_logging, get_settings
from db import Database
from engine.audit import run_full_audit
from engine.calibration import compute_hr_zones, pace_zones_from_vdot
from engine.season import goal_text, races_text
from engine.workouts import format_workout_human
from integrations import status
from models import (
    LONG_RUN_WEEKEND,
    WEEKDAY_CODES,
    WEEKDAY_NL,
    WEEKDAY_SHORT_NL,
    WEEKEND_LABEL_NL,
    Activity,
    format_duration,
    format_pace,
)
from service import RunCoachService
from web.server import run_server


def cmd_plan(args: argparse.Namespace) -> None:
    svc = RunCoachService()
    workouts, snap, cal_notes = svc.recalculate_plan(
        args.athlete,
        fetch_weather=not args.no_weather,
        sync_external_calendar=not args.no_calendar,
        push_to_watch=args.push,
    )
    print(f"=== RunCoach Schema voor {args.athlete} ===")
    print(
        f"CTL={snap.ctl:.1f} | ATL={snap.atl:.1f} | TSB={snap.tsb:+.1f} | "
        f"ACWR={snap.acwr:.2f} | Risico={snap.risk_band} ({int(snap.injury_risk*100)}%) | VDOT={snap.vdot:.1f}"
    )
    for n in cal_notes:
        print(f"Kalibratie: {n}")
    print()
    for w in workouts:
        wd = WEEKDAY_SHORT_NL[WEEKDAY_CODES[w.scheduled_date.weekday()]].upper()
        print(f"--- {wd} {w.scheduled_date.isoformat()} ---")
        print(format_workout_human(w))
        print()


def cmd_context(args: argparse.Namespace) -> None:
    svc = RunCoachService()
    athlete = svc.db.get_athlete(args.athlete)
    if not athlete:
        print(f"Onbekende atleet: {args.athlete}", file=sys.stderr)
        sys.exit(1)
    today = date.today()
    snap = svc.get_snapshot(athlete.athlete_id, as_of=today)
    hr = compute_hr_zones(athlete)
    paces = pace_zones_from_vdot(athlete.vdot)
    workouts = svc.db.list_planned_workouts(
        athlete.athlete_id, start_date=today, end_date=today + timedelta(days=13)
    )
    recent_acts = svc.db.list_activities(
        athlete.athlete_id, since=today - timedelta(days=21), running_only=True
    )
    p = athlete.preferences
    pref_days = ", ".join(WEEKDAY_NL[d] for d in p.preferred_days)
    print(f"Atleet: {athlete.name} (id={athlete.athlete_id}, horloge={athlete.watch_model}, horloge gepauzeerd={'ja' if athlete.shadow_mode else 'nee'})")
    print(f"Vandaag: {today.isoformat()} ({WEEKDAY_NL[WEEKDAY_CODES[today.weekday()]]})")
    lr_lbl = WEEKDAY_NL.get(p.long_run_day, WEEKEND_LABEL_NL if p.long_run_day == LONG_RUN_WEEKEND else "geen voorkeur")
    print(f"Voorkeuren: {p.runs_per_week}x/week (dagen: {pref_days}, lange duurloop: {lr_lbl}, gevoeligheid: {p.injury_sensitivity})")
    print(f"Doel: {goal_text(p.goal)} (wedstrijddatum: {p.goal.race_date.isoformat() if p.goal.race_date else 'geen'})")
    if p.races:
        print(f"Wedstrijden: {races_text(p)}")
    print(
        f"Status: CTL={snap.ctl:.1f}, ATL={snap.atl:.1f}, TSB={snap.tsb:+.1f}, ACWR={snap.acwr:.2f}, "
        f"Risico={snap.risk_band} ({int(snap.injury_risk*100)}%), VDOT={athlete.vdot:.1f}"
    )
    print(
        f"Zones: Z2={hr.bounds(2)[0]}-{hr.bounds(2)[1]} bpm (~{format_pace(paces.easy_fast_sec)}-{format_pace(paces.easy_slow_sec)}), "
        f"Z4={hr.bounds(4)[0]}-{hr.bounds(4)[1]} bpm (~{format_pace(paces.threshold_fast_sec)}-{format_pace(paces.threshold_slow_sec)})"
    )
    print("\nRecente runs (laatste 21 dagen):")
    if not recent_acts:
        print("  (nog geen runs geïmporteerd)")
    for a in recent_acts[-6:]:
        print(
            f"  - {a.run_date.isoformat()}: {a.name} | {a.distance_m/1000:.1f} km in {format_duration(a.moving_time_sec)} "
            f"({format_pace(a.avg_pace_sec_per_km)}) | HR {a.avg_hr or '-'} | load {a.training_load:.0f}"
        )
    print("\nGeplande workouts (komende 14 dagen):")
    for w in workouts:
        wd = WEEKDAY_SHORT_NL[WEEKDAY_CODES[w.scheduled_date.weekday()]].upper()
        print(
            f"  - {wd} {w.scheduled_date.isoformat()}: {w.title} | ~{w.estimated_distance_m/1000:.1f} km | "
            f"status={w.status} | fase={w.phase}"
        )


def cmd_sync(args: argparse.Namespace) -> None:
    svc = RunCoachService()
    bot = TelegramCoachBot(svc)
    targets = [args.athlete] if args.athlete else [a.athlete_id for a in svc.db.list_athletes(active_only=True)]
    for aid in targets:
        res = svc.sync_athlete(aid)
        athlete = svc.db.get_athlete(aid)
        if athlete and res["new_activities"]:
            try:
                bot.notify_new_runs(athlete, res["new_activities"])
            except Exception:
                pass
        print(
            f"[{aid}] {len(res['new_activities'])} nieuwe runs, "
            f"{res['wellness_synced']} wellness dagen, "
            f"{len(res['workouts'])} geplande workouts (ACWR={res['snapshot'].acwr:.2f})"
        )


def cmd_briefing(_args: argparse.Namespace) -> None:
    svc = RunCoachService()
    bot = TelegramCoachBot(svc)
    sent = bot.send_weekly_briefings()
    print(f"Wekelijkse maandag-briefings verzonden: {sent}")


def cmd_daily_briefing(_args: argparse.Namespace) -> None:
    svc = RunCoachService()
    bot = TelegramCoachBot(svc)
    sent = bot.send_daily_morning_reminders()
    print(f"Dagelijkse ochtendmeldingen verzonden: {sent}")


def cmd_route_push(_args: argparse.Namespace) -> None:
    """Evening job: put the coming routes on Garmin Connect / RunGo (opt-in per athlete)."""
    ready = RunCoachService().routing.push_route_window()
    found = ", ".join(f"{a} ({', '.join(f'{d:%d-%m}' for d in days)})" for a, days in ready.items())
    print(f"Routes klaargezet: {found or 'geen'}")


def cmd_weekly_plan(_args: argparse.Namespace) -> None:
    """Sunday-evening final plan calculation for the upcoming week (Mon-Sun + 2 weeks)."""
    svc = RunCoachService()
    today = date.today()
    # On Sunday evening (21:00), plan from Monday morning so the upcoming week is freshly locked in
    plan_from = today + timedelta(days=1) if today.weekday() == 6 else today
    for ath in svc.db.list_athletes(active_only=True):
        workouts, snap, _ = svc.recalculate_plan(
            ath.athlete_id,
            as_of=plan_from,
            fetch_weather=True,
            sync_external_calendar=True,
            push_to_watch=True,
            preserve_current_week=False,
        )
        print(
            f"[weekly-plan:{ath.athlete_id}] {len(workouts)} workouts gepland vanaf {plan_from.isoformat()} "
            f"(VDOT={ath.vdot:.2f}, ACWR={snap.acwr:.2f})"
        )


def cmd_simulate(_args: argparse.Namespace) -> None:
    """Run an end-to-end 6-week realistic simulation for a demo athlete."""
    from tempfile import TemporaryDirectory

    with TemporaryDirectory() as tmp:
        from db import Database

        db = Database(f"{tmp}/sim.db")
        db.seed_default_athletes()
        svc = RunCoachService(db=db)
        sim_aid = "runner_b"
        start = date(2026, 11, 2)  # Monday

        runs = [
            (2, 5200, 32 * 60, 152, "Rustige duurloop"),
            (6, 7500, 48 * 60, 154, "Zondag duurloop"),
            (9, 5800, 35 * 60, 162, "Tempo blokken"),
            (13, 8200, 52 * 60, 155, "Lange duurloop"),
            (16, 1250, 360, 181, "6 min assessment"),
            (20, 8800, 56 * 60, 156, "Lange duurloop"),
            (23, 6200, 37 * 60, 163, "Drempelintervallen"),
            (27, 9400, 60 * 60, 155, "Lange duurloop"),
        ]
        for day_off, dist, sec, hr, title in runs:
            d = start + timedelta(days=day_off)
            svc.add_manual_activity(
                Activity(
                    activity_id=f"sim-{day_off}",
                    athlete_id=sim_aid,
                    source="sim",
                    external_id=str(day_off),
                    start_time=datetime(d.year, d.month, d.day, 18, 0),
                    sport_type="Run",
                    distance_m=dist,
                    moving_time_sec=sec,
                    elapsed_time_sec=sec + 30,
                    avg_hr=hr,
                    max_hr=hr + 15,
                    elevation_gain_m=15,
                    name=title,
                )
            )

        as_of = start + timedelta(days=28)
        svc.set_goal(sim_aid, "10k", race_date=as_of + timedelta(days=49), race_name="10K Voorjaarsloop", as_of=as_of)
        workouts, snap, notes = svc.recalculate_plan(
            sim_aid, as_of=as_of, fetch_weather=False, sync_external_calendar=False, push_to_watch=False
        )
        print("=== SIMULATIE RUNNER B (2x/week standaard, na 4 weken data, doel 10K over 7 weken) ===")
        print(
            f"CTL={snap.ctl:.1f} | ATL={snap.atl:.1f} | TSB={snap.tsb:+.1f} | "
            f"ACWR={snap.acwr:.2f} | Risico={snap.risk_band} ({int(snap.injury_risk*100)}%) | VDOT={snap.vdot:.1f}"
        )
        for n in notes:
            print(f"• {n}")
        print()
        for w in workouts:
            wd = WEEKDAY_SHORT_NL[WEEKDAY_CODES[w.scheduled_date.weekday()]].upper()
            print(f"{wd} {w.scheduled_date.isoformat()} | {w.title:38s} | ~{w.estimated_distance_m/1000:4.1f} km | load {w.estimated_load:4.1f} | {w.phase}")


def _dispatch(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    if args.cmd == "web":
        run_server()
    elif args.cmd == "bot":
        run_all_bots_forever(RunCoachService())
    elif args.cmd == "plan":
        cmd_plan(args)
    elif args.cmd == "context":
        cmd_context(args)
    elif args.cmd == "sync":
        cmd_sync(args)
    elif args.cmd == "check":
        cmd_check(args)
    elif args.cmd == "briefing":
        cmd_briefing(args)
    elif args.cmd == "daily-briefing":
        cmd_daily_briefing(args)
    elif args.cmd == "route-push":
        cmd_route_push(args)
    elif args.cmd == "audit":
        svc = RunCoachService()
        # A coach linked in the app also writes the weekly review; the scheduler runs this job without --ai
        rep = run_full_audit(svc, include_ai=args.ai or bool(coach_link()[0]), notify_max=args.notify)
        print(f"Audit voltooid ({rep['generated_at']}) — issues={rep['has_issues']}")
        for ar in rep["athletes"]:
            print(f"• {ar['name']} (ACWR={ar['acwr']}, {ar['risk_band']}):")
            for f in ar["findings"]:
                print(f"    [{f['severity'].upper()}] {f['code']}: {f['message']}")
        if rep.get("ai_review"):
            print("\n=== AI Coach Review ===\n" + rep["ai_review"])
    elif args.cmd == "simulate":
        cmd_simulate(args)
    elif args.cmd == "move":
        svc = RunCoachService()
        svc.move_workout(args.athlete, date.fromisoformat(args.from_date), date.fromisoformat(args.to_date), args.reason)
        print(f"OK: verplaatst van {args.from_date} naar {args.to_date}")
    elif args.cmd == "block":
        svc = RunCoachService()
        svc.block_day(args.athlete, date.fromisoformat(args.target_date), args.reason)
        print(f"OK: {args.target_date} geblokkeerd als rustdag")
    elif args.cmd == "max-min":
        svc = RunCoachService()
        svc.set_day_max_minutes(args.athlete, date.fromisoformat(args.target_date), args.minutes)
        print(f"OK: {args.target_date} max {args.minutes} min")
    elif args.cmd == "easier":
        svc = RunCoachService()
        svc.make_day_easier(args.athlete, date.fromisoformat(args.target_date))
        print(f"OK: {args.target_date} aangepast naar rustige herstelloop")
    elif args.cmd == "joint":
        svc = RunCoachService()
        td = date.fromisoformat(args.target_date)
        enabled = not bool(args.off)
        partner, question = svc.pick_joint_partner(args.athlete, td, args.partner or "", enabled)
        if not partner:
            sys.exit(question)
        try:
            w_a, w_b = svc.set_joint_run_day(args.athlete, partner.athlete_id, td, enabled=enabled)
        except ValueError as exc:
            sys.exit(str(exc))
        state = f"ingeschakeld met {partner.name}" if enabled else "uitgeschakeld"
        print(f"OK: samenlopen op {args.target_date} {state}")
        if w_a:
            print(f"  - {args.athlete}: {w_a.title} (~{w_a.estimated_distance_m/1000:.1f} km)")
        if w_b:
            print(f"  - {partner.athlete_id}: {w_b.title} (~{w_b.estimated_distance_m/1000:.1f} km)")
    elif args.cmd == "set-days":
        svc = RunCoachService()
        days = [d.strip().lower() for d in args.days.split(",") if d.strip()]
        svc.set_preferred_weekdays(args.athlete, days, permanent=not args.this_week_only)
        print(f"OK: voorkeursdagen ingesteld op {','.join(days)} (permanent={not args.this_week_only})")
    elif args.cmd == "set-runs":
        svc = RunCoachService()
        a = svc.db.get_athlete(args.athlete)
        if not a:
            sys.exit(f"Onbekende atleet: {args.athlete}")
        count = max(1, min(7, args.count))
        a.preferences.runs_per_week = count
        a.preferences.max_runs_per_week = max(a.preferences.max_runs_per_week, count)
        svc.db.upsert_athlete(a)
        svc.recalculate_plan(args.athlete, fetch_weather=False, sync_external_calendar=False)
        print(f"OK: standaard runs per week voor {args.athlete} gezet op {count}")
    elif args.cmd == "readiness":
        svc = RunCoachService()
        _, snap = svc.log_readiness(
            args.athlete,
            energy=svc.assumed_score(args.athlete, 4) if args.energy is None else args.energy,
            soreness=args.soreness,
            sleep_quality=svc.assumed_score(args.athlete, 4) if args.sleep is None else args.sleep,
            sick=args.sick,
            note=args.note,
        )
        print(f"OK: readiness gelogd (risico={snap.risk_band}, {int(snap.injury_risk*100)}%).{svc.unplanned_note(args.athlete)}")
    elif args.cmd == "goal":
        if not args.goal_type and args.km is None:
            sys.exit("Fout: geef een doel of --km.")
        svc = RunCoachService()
        rd = date.fromisoformat(args.race_date) if args.race_date else None
        try:
            svc.set_goal(args.athlete, args.goal_type or "general_fitness", race_date=rd, race_name=args.race_name, extra=args.extra,
                         distance_km=args.km)
        except ValueError as exc:
            sys.exit(f"Fout: {exc}")
        prefs = svc.db.get_athlete(args.athlete).preferences
        stored = next((r for r in prefs.all_races() if r.race_date == rd), prefs.goal)
        print(f"OK: doel {goal_text(stored)} ingesteld (race_date={args.race_date or 'geen'})")
    elif args.cmd == "set-password":
        svc = RunCoachService()
        runners = {u["athlete_id"] for u in svc.db.login_accounts(args.username)}
        if len(runners) != 1:
            sys.exit(f"Onbekende gebruiker: {args.username}" if not runners else "Meer gebruikers met deze naam: gebruik de oude gebruikersnaam.")
        svc.db.set_password(runners.pop(), args.password)
        print(f"OK: wachtwoord bijgewerkt voor gebruiker '{args.username}'")
    elif args.cmd == "weekly-plan":
        cmd_weekly_plan(args)
    elif args.cmd == "route":
        svc = RunCoachService()
        if args.target_date:
            d_rt = date.fromisoformat(args.target_date)
        else:
            ws = svc.db.list_planned_workouts(args.athlete, start_date=date.today())
            nxt = next((w for w in ws if w.status == "planned"), None)
            if not nxt:
                print(f"Geen geplande training gevonden voor {args.athlete}.")
                return
            d_rt = nxt.scheduled_date
        routes = svc.routing.generate_for_workout(args.athlete, d_rt, count=3, preset_name=args.preset)
        for idx, r in enumerate(routes, 1):
            m = r.get("metrics") or {}
            print(
                f"#{idx} {r['label']:18s} | {r['distance_m']/1000:.2f} km ({m.get('diff_pct', 0):+.1f}%) "
                f"| score {r['quality_score']:.1f} | verhard {m.get('paved_pct', 100):.0f}% "
                f"| druk {m.get('busy_road_pct', 0):.1f}% | bochten {m.get('turns_per_km', 0):.1f}/km"
            )
        if args.push and routes:
            ath = svc.db.get_athlete(args.athlete)
            if ath and svc.routing.is_rungo_enabled_for(ath):
                pushed = svc.routing.push_route(args.athlete, d_rt, exporter_key="rungo", route_id=routes[0]["route_id"])
                print(f"RunGo URL: {pushed.get('rungo_url')}")
            if ath and svc.routing.is_garmin_enabled_for(ath):
                pushed_g = svc.routing.push_route(args.athlete, d_rt, exporter_key="garmin", route_id=routes[0]["route_id"])
                print(f"Garmin Course URL: {pushed_g.get('garmin_course_url')}")
    else:
        sys.exit(1)


def cmd_check(args: argparse.Namespace) -> None:
    """Check the connections whose turn it is (run by the scheduler every few minutes)."""
    svc = RunCoachService()
    checks.beat(svc.db)
    print(f"Koppelingen gecontroleerd: {checks.run_checks(svc, startup=args.startup)}")


# What the scheduler runs; their last result is shown on "Systeemstatus"
JOBS = ("sync", "briefing", "daily-briefing", "route-push", "audit", "weekly-plan")


def _run_job(name: str, run: Callable[[], None]) -> None:
    started = time.monotonic()
    try:
        db = Database(get_settings().db_path)
    except Exception:
        db = None  # the job itself will tell what is wrong
    took = lambda: int((time.monotonic() - started) * 1000)  # noqa: E731
    try:
        run()
    except BaseException as exc:
        if db:
            status.fail(f"job:{name}", problem=exc, db=db, duration_ms=took())
        raise
    if db:
        status.ok(f"job:{name}", db=db, duration_ms=took())


def main() -> None:
    configure_logging()
    default_athlete = get_settings().default_athlete
    parser = argparse.ArgumentParser(description="RunCoach CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("web", help="Start web dashboard & iOS ICS server")
    sub.add_parser("bot", help="Start interactive Telegram coach bot")

    p_plan = sub.add_parser("plan", help="Generate/print 14-day plan for an athlete")
    p_plan.add_argument("athlete", nargs="?", default=default_athlete)
    p_plan.add_argument("--no-weather", action="store_true")
    p_plan.add_argument("--no-calendar", action="store_true")
    p_plan.add_argument("--push", action="store_true")

    p_ctx = sub.add_parser("context", help="Print athlete context summary for AI coaching")
    p_ctx.add_argument("athlete", nargs="?", default=default_athlete)

    p_sync = sub.add_parser("sync", help="Run full Strava/Intervals/Calendar sync")
    p_sync.add_argument("athlete", nargs="?", default=None)

    sub.add_parser("briefing", help="Send weekly Monday morning briefings (web push or Telegram)")
    sub.add_parser("daily-briefing", help="Send daily morning workout reminders for today's planned runs")
    sub.add_parser("route-push", help="Put the coming routes on Garmin Connect / RunGo for athletes who enabled it")
    p_audit = sub.add_parser("audit", help="Run algorithm sanity & optional AI coach audit")
    p_audit.add_argument("--ai", action="store_true", help="Include Antigravity AI coach review")
    p_audit.add_argument("--notify", action="store_true", help="Send summary via tg-notify")
    sub.add_parser("simulate", help="Run realistic offline simulation")

    # Direct mutation subcommands (used by Antigravity when handling Telegram requests)
    p_move = sub.add_parser("move", help="Move a workout from one date to another")
    p_move.add_argument("athlete")
    p_move.add_argument("from_date")
    p_move.add_argument("to_date")
    p_move.add_argument("--reason", default="Verplaatst op verzoek")

    p_block = sub.add_parser("block", help="Block a date as rest day")
    p_block.add_argument("athlete")
    p_block.add_argument("target_date")
    p_block.add_argument("--reason", default="Geblokkeerd op verzoek")

    p_max = sub.add_parser("max-min", help="Limit workout duration on a specific date")
    p_max.add_argument("athlete")
    p_max.add_argument("target_date")
    p_max.add_argument("minutes", type=int)

    p_easy = sub.add_parser("easier", help="Make a date's workout an easy recovery run")
    p_easy.add_argument("athlete")
    p_easy.add_argument("target_date")

    p_joint = sub.add_parser("joint", help="Enable or disable a Joint Run ('Samenlopen') on a date")
    p_joint.add_argument("athlete")
    p_joint.add_argument("target_date")
    p_joint.add_argument("--with", dest="partner", help="Name of the other runner (needed with more than one)")
    p_joint.add_argument("--off", action="store_true", help="Disable joint run on this date")

    p_days = sub.add_parser("set-days", help="Set running weekdays (e.g. mon,wed,sat)")
    p_days.add_argument("athlete")
    p_days.add_argument("days", help="Comma-separated: mon,tue,wed,thu,fri,sat,sun")
    p_days.add_argument("--this-week-only", action="store_true")

    p_runs = sub.add_parser("set-runs", help="Set default runs per week (1-7)")
    p_runs.add_argument("athlete")
    p_runs.add_argument("count", type=int)

    p_ready = sub.add_parser("readiness", help="Log readiness check-in and adapt plan")
    p_ready.add_argument("athlete")
    p_ready.add_argument("--energy", type=int, help="1-5, only when the athlete says so")
    p_ready.add_argument("--soreness", type=int, default=0)
    p_ready.add_argument("--sleep", type=int, help="1-5, only when the athlete says so")
    p_ready.add_argument("--sick", action="store_true")
    p_ready.add_argument("--note", default="")

    p_goal = sub.add_parser("goal", help="Set race/training goal")
    p_goal.add_argument("athlete")
    p_goal.add_argument("goal_type", nargs="?", choices=["general_fitness", "5k", "10k", "half_marathon", "marathon"])
    p_goal.add_argument("--km", type=float, help="Own distance (3-100 km), instead of goal_type")
    p_goal.add_argument("--race-date", default="")
    p_goal.add_argument("--race-name", default="")
    p_goal.add_argument("--extra", action="store_true", help="Add this race next to the ones already set")

    p_pw = sub.add_parser("set-password", help="Set web login password for a user")
    p_pw.add_argument("username", metavar="name", help="The user's name (quote it when it has spaces)")
    p_pw.add_argument("password")

    p_rt = sub.add_parser("route", help="Generate automated running routes for a planned workout")
    p_rt.add_argument("athlete", nargs="?", default=default_athlete)
    p_rt.add_argument("target_date", nargs="?", default="", help="YYYY-MM-DD (default: next planned run)")
    p_rt.add_argument("--preset", default="", help="Optional saved start preset name")
    p_rt.add_argument("--push", action="store_true", help="Push best route directly to RunGo")

    sub.add_parser("weekly-plan", help="Sunday-evening fresh plan calculation for the upcoming week")

    p_check = sub.add_parser("check", help="Check the configured connections (only those that are due)")
    p_check.add_argument("--startup", action="store_true", help="Just started: also check what is not due yet")

    args = parser.parse_args()
    if args.cmd in JOBS:
        _run_job(args.cmd, lambda: _dispatch(args, parser))
    else:
        _dispatch(args, parser)


if __name__ == "__main__":
    main()
