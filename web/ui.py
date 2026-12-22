"""RunCoach Frontend Orchestrator — Jinja2-rendered TrainAsONE-Style Adaptive Running Platform."""

from __future__ import annotations

from datetime import date, timedelta
from urllib.parse import urlparse

from config import Settings
from engine.adherence import match_activities_to_planned
from service import RunCoachService
from web.analytics import compute_fitness_timeseries, compute_weekly_duration_bars
from web.components import esc
from web.components.analytics_view import render_analytics_view
from web.components.notifications_view import render_notifications_view
from web.components.overview import render_overview_view
from web.components.planning import render_calendar_window_payload, render_planning_view
from web.components.settings import render_settings_view
from web.components.training_log import render_training_log_view
from web.templating import render_template_str


def _group_activities_by_date(
    activities: list,
    adherence_map: dict,
    start_date: date,
    end_date: date,
) -> dict[date, list[tuple]]:
    """Group running activities by date (longest run first), paired with planned workout & adherence."""
    grouped: dict[date, list[tuple]] = {}
    for a in activities:
        if (
            a.sport_type.lower() in ("run", "trailrun", "virtualrun", "treadmill")
            and start_date <= a.run_date <= end_date
        ):
            pw, adh = adherence_map.get(a.activity_id, (None, None))
            grouped.setdefault(a.run_date, []).append((a, pw, adh))
    for _d, items in grouped.items():
        items.sort(key=lambda item: (item[2] is not None, item[0].moving_time_sec), reverse=True)
    return grouped


def _watch_sync_pill(service: RunCoachService, athlete) -> str:
    """Truthful watch-sync status, derived from the athlete's push connection (integrations/watch_providers.py)."""
    settings_href = f"/?athlete={esc(athlete.athlete_id)}&tab=settings"
    provider = service.watch.push_provider(athlete)
    if provider is None:
        return (
            f"<a class='pill pill-neutral' href='{settings_href}' "
            "title='Koppel je horloge in Instellingen om trainingen naar je horloge te sturen'>"
            "Horloge niet gekoppeld</a>"
        )
    if athlete.shadow_mode:
        return "<span class='pill pill-amber' title='Schema wordt berekend maar niet naar je horloge gestuurd'>Shadow-modus</span>"
    last = service.db.last_sync_log(athlete.athlete_id, "watch_push")
    if not last:
        return (
            "<span class='pill pill-neutral' title='Gekoppeld; de eerste push volgt bij de volgende sync of herberekening'>"
            "Watch-sync: nog geen push</span>"
        )
    when = str(last.get("created_at") or "")[:16]
    if last.get("status") == "error":
        return (
            f"<a class='pill pill-red' href='{settings_href}' title='{esc(when)} UTC: {esc(str(last.get('message') or '')[:200])}'>"
            "Watch-sync fout</a>"
        )
    return (
        f"<span class='pill pill-green' title='Laatste push via {esc(provider.label)}: {esc(when)} UTC. "
        "Je horloge haalt de trainingen op bij de volgende sync.'>Watch-sync actief</span>"
    )


def build_calendar_window_json(
    service: RunCoachService,
    athlete_id: str,
    window_start: date,
    num_weeks: int = 2,
    selected_date: date | None = None,
) -> dict | None:
    """Build JSON payload for the interactive AJAX calendar window endpoint (supports unlimited history)."""
    athlete = service.db.get_athlete(athlete_id)
    if not athlete:
        return None
    today = date.today()
    num_weeks = max(1, min(3, int(num_weeks)))
    win_start = window_start - timedelta(days=window_start.weekday())
    win_end = win_start + timedelta(days=num_weeks * 7 - 1)

    activities = service.db.list_activities(
        athlete.athlete_id, since=win_start, until=win_end, running_only=True
    )
    workouts = service.db.list_planned_workouts(
        athlete.athlete_id, start_date=win_start, end_date=win_end
    )
    adherence_map = match_activities_to_planned(activities, workouts)
    activities_by_date = _group_activities_by_date(activities, adherence_map, win_start, win_end)
    existing_overrides = service.db.list_day_overrides(athlete.athlete_id, win_start, win_end)
    all_active = service.db.list_athletes(active_only=True)
    partner = next((a for a in all_active if a.athlete_id != athlete.athlete_id), None)
    joint_map = service.db.list_joint_run_days(win_start, win_end)
    joint_dates = {d for d, pair in joint_map.items() if athlete.athlete_id in pair}

    return render_calendar_window_payload(
        athlete=athlete,
        today=today,
        window_start=win_start,
        num_weeks=num_weeks,
        existing_overrides=existing_overrides,
        workouts=workouts,
        activities_by_date=activities_by_date,
        selected_date=selected_date,
        joint_partner_name=partner.name if partner else None,
        joint_dates=joint_dates,
    )


def render_login_page(error_msg: str = "", settings: Settings | None = None) -> str:
    quick_users = settings.login_quick_users if settings else ()
    if quick_users:
        placeholder = " of ".join(u for u, _ in quick_users[:2])
    else:
        placeholder = "Gebruikersnaam"
    host_label = "RunCoach"
    if settings and settings.public_base_url:
        host_label = urlparse(settings.public_base_url).netloc or settings.public_base_url
    return render_template_str(
        "login.html",
        error_msg=error_msg,
        quick_users=quick_users,
        username_placeholder=placeholder,
        host_label=host_label,
    )


def render_dashboard(
    service: RunCoachService,
    selected_id: str,
    session_user: dict,
    flash_msg: str = "",
    active_tab: str = "plan",
) -> str:
    is_admin = bool(session_user.get("is_admin"))
    own_id = session_user["athlete_id"]
    if not is_admin:
        selected_id = own_id

    athletes = service.db.list_athletes() if is_admin else [service.db.get_athlete(own_id)]
    athletes = [a for a in athletes if a is not None]
    athlete = service.db.get_athlete(selected_id) or (athletes[0] if athletes else None)
    if not athlete:
        return "<h1>Geen atleet gevonden</h1>"

    today = date.today()
    week_start = today - timedelta(days=today.weekday())
    plan_end = week_start + timedelta(days=20)
    workouts = service.db.list_planned_workouts(
        athlete.athlete_id, start_date=week_start, end_date=plan_end
    )
    future_workouts = [w for w in workouts if w.scheduled_date >= today and w.status not in ("skipped", "missed")]
    has_stale_past_planned = any(w.scheduled_date < today and w.status == "planned" for w in workouts)
    if (
        has_stale_past_planned
        or not future_workouts
        or max(w.scheduled_date for w in future_workouts) < (week_start + timedelta(days=13))
    ):
        _, snap, _ = service.recalculate_plan(
            athlete.athlete_id,
            as_of=today,
            fetch_weather=False,
            sync_external_calendar=False,
            push_to_watch=False,
        )
        workouts = service.db.list_planned_workouts(
            athlete.athlete_id, start_date=week_start, end_date=plan_end
        )
        future_workouts = [w for w in workouts if w.scheduled_date >= today and w.status not in ("skipped", "missed")]
        athlete = service.db.get_athlete(athlete.athlete_id) or athlete
    else:
        snap = service.get_snapshot(athlete.athlete_id, as_of=today)

    activities = service.db.list_activities(athlete.athlete_id, since=today - timedelta(days=140))
    recent_runs = [
        a for a in reversed(activities)
        if a.sport_type.lower() in ("run", "trailrun", "virtualrun", "treadmill")
    ][:15]
    series = compute_fitness_timeseries(athlete, activities, future_workouts, today)
    weekly_bars = compute_weekly_duration_bars(activities, workouts, today)
    wellness_days = service.db.list_wellness(athlete.athlete_id, since=today - timedelta(days=90), until=today)
    all_planned_60d = service.db.list_planned_workouts(
        athlete.athlete_id, start_date=today - timedelta(days=60), end_date=plan_end
    )
    adherence_map = match_activities_to_planned(activities, all_planned_60d, athlete=athlete)
    activities_by_date = _group_activities_by_date(activities, adherence_map, week_start, plan_end)
    earliest_date = service.db.get_earliest_activity_date(athlete.athlete_id)
    latest_adherence = next(
        ((a, *adherence_map[a.activity_id]) for a in recent_runs if a.activity_id in adherence_map),
        None,
    )
    existing_overrides = service.db.list_day_overrides(athlete.athlete_id, week_start, plan_end)
    intervals_ok = service.intervals.is_configured(athlete)
    watch_pill_html = _watch_sync_pill(service, athlete)
    can_push = service.watch.push_provider(athlete) is not None

    base_url = service.settings.public_base_url
    ics_url = f"{base_url}/calendar/{athlete.athlete_id}/{athlete.ics_token}.ics"
    webcal_url = ics_url.replace("https://", "webcal://").replace("http://", "webcal://")

    goal = athlete.preferences.goal
    goal_labels = {
        "general_fitness": "Conditie & Basis",
        "5k": "5 km",
        "10k": "10 km",
        "half_marathon": "Halve marathon",
        "marathon": "Marathon",
    }
    goal_title = goal.race_name or goal_labels.get(goal.goal_type, goal.goal_type)
    if goal.race_date and goal.race_date >= today:
        goal_sub = f"Over {(goal.race_date - today).days} dagen ({goal.race_date.strftime('%d-%m-%Y')})"
    else:
        goal_sub = f"Doorlopend · {athlete.preferences.runs_per_week}× per week"

    overview_html, sheet_templates_html = render_overview_view(
        athlete, snap, today, week_start, workouts, future_workouts, activities, existing_overrides, goal_title, goal_sub,
        latest_adherence=latest_adherence,
    )
    all_active = service.db.list_athletes(active_only=True)
    partner = next((a for a in all_active if a.athlete_id != athlete.athlete_id), None)
    joint_map = service.db.list_joint_run_days(week_start, plan_end)
    joint_dates = {d for d, pair in joint_map.items() if athlete.athlete_id in pair}
    planning_html = render_planning_view(
        athlete,
        today,
        week_start,
        existing_overrides,
        workouts,
        activities_by_date=activities_by_date,
        earliest_date=earliest_date,
        joint_partner_name=partner.name if partner else None,
        joint_dates=joint_dates,
    )
    analytics_html = render_analytics_view(
        athlete, snap, series, weekly_bars=weekly_bars, wellness_days=wellness_days
    )
    training_log_html = render_training_log_view(athlete, snap, recent_runs, adherence_map=adherence_map)
    settings_html = render_settings_view(
        service, athlete, session_user, is_admin, intervals_ok, ics_url, webcal_url
    )

    from integrations.web_push import WebPushManager

    wp = WebPushManager(
        service.db,
        service.settings.db_path.parent,
        subject=service.settings.vapid_subject,
    )
    coach_msgs = service.db.list_coach_messages(athlete.athlete_id, limit=40)
    app_notifs = service.db.list_notifications(athlete.athlete_id, limit=25)
    push_subs = service.db.list_push_subscriptions(athlete.athlete_id)
    if active_tab == "notifications":
        service.db.mark_notifications_read(athlete.athlete_id)
        unread_notifs = 0
    else:
        unread_notifs = service.db.count_unread_notifications(athlete.athlete_id)

    notifications_html = render_notifications_view(
        athlete=athlete,
        messages=coach_msgs,
        notifications=app_notifs,
        sub_count=len(push_subs),
        vapid_public_key=wp.public_key_b64url,
    )

    valid_tabs = {"plan", "schedule", "analytics", "recovery", "notifications", "settings"}
    if active_tab not in valid_tabs:
        active_tab = "plan"

    view_titles = {
        "plan": "Dashboard",
        "schedule": "Kalender & Planning",
        "analytics": "Grafieken & Analyse",
        "recovery": "Geschiedenis & Check-in",
        "notifications": "Coach & Meldingen",
        "settings": "Instellingen",
    }

    return render_template_str(
        "dashboard.html",
        athlete=athlete,
        athletes=athletes,
        session_user=session_user,
        active_tab=active_tab,
        view_title=view_titles[active_tab],
        watch_pill_html=watch_pill_html,
        can_push=can_push,
        flash_msg=flash_msg,
        show_push_banner=len(push_subs) == 0,
        vapid_public_key=wp.public_key_b64url,
        unread_notifs=unread_notifs,
        overview_html=overview_html,
        planning_html=planning_html,
        analytics_html=analytics_html,
        training_log_html=training_log_html,
        notifications_html=notifications_html,
        settings_html=settings_html,
        sheet_templates_html=sheet_templates_html,
    )
