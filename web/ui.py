"""RunCoach v5 Frontend Orchestrator — Authentic 2026 TrainAsONE-Style Adaptive Running Platform."""

from __future__ import annotations

from datetime import date, timedelta

from service import RunCoachService
from engine.adherence import match_activities_to_planned
from web.analytics import compute_fitness_timeseries, compute_weekly_duration_bars
from web.components import ASSET_VERSION, esc
from web.components.analytics_view import render_analytics_view
from web.components.notifications_view import render_notifications_view
from web.components.overview import render_overview_view
from web.components.planning import render_calendar_window_payload, render_planning_view
from web.components.settings import render_settings_view
from web.components.training_log import render_training_log_view
from web.icons import icon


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
    for d, items in grouped.items():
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


def render_login_page(error_msg: str = "") -> str:
    err_html = f"<div class='login-err'>{esc(error_msg)}</div>" if error_msg else ""
    return f"""<!doctype html>
<html lang="nl">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>RunCoach — Inloggen</title>
  <link rel="apple-touch-icon" sizes="180x180" href="/static/apple-touch-icon.jpg?v={ASSET_VERSION}">
  <link rel="icon" type="image/png" sizes="192x192" href="/static/icon-192.png?v={ASSET_VERSION}">
  <link rel="icon" type="image/jpeg" href="/static/apple-touch-icon.jpg?v={ASSET_VERSION}">
  <link rel="manifest" href="/static/manifest.json?v={ASSET_VERSION}">
  <meta name="theme-color" content="#e55317">
  <meta name="mobile-web-app-capable" content="yes">
  <meta name="apple-mobile-web-app-capable" content="yes">
  <meta name="apple-mobile-web-app-title" content="RunCoach">
  <meta name="apple-mobile-web-app-status-bar-style" content="default">
  <link rel="stylesheet" href="/static/app.css?v={ASSET_VERSION}">
</head>
<body>
  <div class="login-shell">
    <aside class="login-aside">
      <div style="display:flex;align-items:center;gap:10px">
        {icon('logo')}
        <div>
          <div style="font-size:18px;font-weight:800;letter-spacing:-0.02em;color:#fff">RunCoach</div>
          <div style="font-size:12.5px;color:#cbd5e1">Adaptive AI · Persoonlijke Hardloopcoach</div>
        </div>
      </div>
      <div>
        <h2>Adaptieve hardloopschema's op basis van jouw eigen lichaam.</h2>
        <p>Elke week opnieuw geoptimaliseerd uit 1.780+ scenario's, met aparte bewaking voor hart-longconditie, peesbelasting en nevensport.</p>
        <div class="login-feats">
          <div class="login-feat"><span class="login-feat-ic">{icon('chart')}</span> <span>Dual-Load model: Cardio (42d) &amp; Pezen/Impact (56d)</span></div>
          <div class="login-feat"><span class="login-feat-ic">{icon('sliders')}</span> <span>Tempo-gestuurde trainingen op Apple Watch &amp; Garmin</span></div>
          <div class="login-feat"><span class="login-feat-ic">{icon('shield')}</span> <span>100% privé op eigen server</span></div>
        </div>
      </div>
      <div style="font-size:13px;color:#94a3b8">runcoach.example.com</div>
    </aside>

    <main class="login-main">
      <div class="login-card">
        <div style="display:flex;align-items:center;gap:10px;margin-bottom:20px">
          {icon('logo')}
          <span style="font-size:18px;font-weight:800">RunCoach</span>
        </div>
        <h1>Welkom terug</h1>
        <p class="sub">Log in om jouw persoonlijke schema en conditie te bekijken.</p>
        {err_html}
        <form method="post" action="/login">
          <label class="fld" for="username">Gebruikersnaam</label>
          <input id="username" name="username" type="text" autocomplete="username" required autofocus placeholder="runner_a of runner_b">
          <label class="fld" for="password">Wachtwoord</label>
          <input id="password" name="password" type="password" autocomplete="current-password" required placeholder="Wachtwoord">
          <button class="btn btn-navy btn-block" type="submit" style="margin-top:18px">Inloggen</button>
        </form>
        <div class="quick-users">
          <button type="button" class="btn btn-pill-outline btn-sm" style="flex:1" data-quick-user="runner_b">Runner B</button>
          <button type="button" class="btn btn-pill-outline btn-sm" style="flex:1" data-quick-user="runner_a">Runner A</button>
        </div>
      </div>
    </main>
  </div>
  <script src="/static/app.js?v={ASSET_VERSION}"></script>
</body>
</html>"""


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
    # Shadow/Live only means something once workouts can actually be pushed to a watch
    shadow_form_html = (
        "<form method='post' action='/actions/toggle_shadow' style='margin:0'>"
        f"<input type='hidden' name='athlete_id' value='{esc(athlete.athlete_id)}'>"
        f"<button class='btn btn-subtle btn-sm' type='submit'>{'Zet Live' if athlete.shadow_mode else 'Zet Shadow'}</button>"
        "</form>"
        if can_push
        else ""
    )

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
    _wp = WebPushManager(service.db, service.settings.db_path.parent)
    coach_msgs = service.db.list_coach_messages(athlete.athlete_id, limit=40)
    app_notifs = service.db.list_notifications(athlete.athlete_id, limit=25)
    push_subs = service.db.list_push_subscriptions(athlete.athlete_id)
    if active_tab == "notifications":
        service.db.mark_notifications_read(athlete.athlete_id)
        unread_notifs = 0
    else:
        unread_notifs = service.db.count_unread_notifications(athlete.athlete_id)
    notif_badge_html = (
        f"<span class='notif-badge' id='notif-badge' style='display:inline-flex;align-items:center;justify-content:center;"
        f"min-width:17px;height:17px;padding:0 5px;border-radius:999px;background:#ef4444;color:#fff;font-size:10px;"
        f"font-weight:700;margin-left:4px'>{unread_notifs}</span>"
        if unread_notifs > 0
        else ""
    )
    notifications_html = render_notifications_view(
        athlete=athlete,
        messages=coach_msgs,
        notifications=app_notifs,
        sub_count=len(push_subs),
        vapid_public_key=_wp.public_key_b64url,
    )

    switcher_html = ""
    if len(athletes) > 1:
        links = "".join(
            f"<a class='ath-sw-link {'active' if a.athlete_id == athlete.athlete_id else ''}' "
            f"href='/?athlete={esc(a.athlete_id)}'>{esc(a.name)}</a>"
            for a in athletes
        )
        switcher_html = f"<div class='ath-switch'>{links}</div>"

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

    def _vcls(name: str) -> str:
        return "active" if active_tab == name else ""

    flash_html = f"<div class='flash'>{icon('check')} <span>{esc(flash_msg)}</span></div>" if flash_msg else ""
    aid = esc(athlete.athlete_id)
    push_prompt_html = ""
    if len(push_subs) == 0:
        push_prompt_html = f"""
    <div id="push-once-banner" class="push-once-banner" style="display:none" data-athlete-id="{aid}" data-vapid-key="{esc(_wp.public_key_b64url)}">
      <div class="push-once-text">
        <strong>{icon('bell')} Pushmeldingen aanzetten?</strong>
        <span>Ontvang je ochtend-reminder en uitslag direct via deze app (Telegram-meldingen gaan dan automatisch uit).</span>
      </div>
      <div class="push-once-actions">
        <button type="button" class="btn btn-primary btn-sm" id="btn-banner-enable-push">Aanzetten</button>
        <button type="button" class="btn btn-subtle btn-sm" id="btn-banner-dismiss-push">Niet nu</button>
      </div>
    </div>"""

    return f"""<!doctype html>
<html lang="nl">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>RunCoach — {esc(athlete.name)}</title>
  <link rel="apple-touch-icon" sizes="180x180" href="/static/apple-touch-icon.jpg?v={ASSET_VERSION}">
  <link rel="icon" type="image/png" sizes="192x192" href="/static/icon-192.png?v={ASSET_VERSION}">
  <link rel="icon" type="image/jpeg" href="/static/apple-touch-icon.jpg?v={ASSET_VERSION}">
  <link rel="manifest" href="/static/manifest.json?v={ASSET_VERSION}">
  <meta name="theme-color" content="#e55317">
  <meta name="mobile-web-app-capable" content="yes">
  <meta name="apple-mobile-web-app-capable" content="yes">
  <meta name="apple-mobile-web-app-title" content="RunCoach">
  <meta name="apple-mobile-web-app-status-bar-style" content="default">
  <link rel="stylesheet" href="/static/app.css?v={ASSET_VERSION}">
</head>
<body>
  <!-- Authentic 2026 TrainAsONE Light/Charcoal Top Header with Orange Pill Nav -->
  <header class="topbar">
    <div class="topbar-inner">
      <a class="brand" href="/?athlete={aid}">
        {icon('logo')}
        <span>RunCoach</span>
      </a>

      <nav class="top-nav" aria-label="Hoofdnavigatie">
        <button class="top-nav-btn {_vcls('plan')}" data-view-target="plan" type="button">{icon('overview')} Dashboard</button>
        <button class="top-nav-btn {_vcls('schedule')}" data-view-target="schedule" type="button">{icon('calendar')} Kalender</button>
        <button class="top-nav-btn {_vcls('analytics')}" data-view-target="analytics" type="button">{icon('chart')} Grafieken</button>
        <button class="top-nav-btn {_vcls('recovery')}" data-view-target="recovery" type="button">{icon('activity')} Historie</button>
        <button class="top-nav-btn {_vcls('notifications')}" data-view-target="notifications" data-athlete-id="{aid}" type="button">{icon('coach_ai')} Coach{notif_badge_html}</button>
        <button class="top-nav-btn {_vcls('settings')}" data-view-target="settings" type="button">{icon('settings')} Instellingen</button>
      </nav>

      <div class="topbar-right">
        {switcher_html}
        <button type="button" class="nav-icon-btn sq mobile-only-btn" data-view-target="notifications" data-athlete-id="{aid}" title="AI Coach & Meldingen">{icon('coach_ai')}{notif_badge_html}</button>
        <button type="button" class="nav-icon-btn sq mobile-only-btn" data-view-target="settings" title="Instellingen">{icon('settings')}</button>
        <button type="button" class="nav-icon-btn desktop-only-btn" data-toggle-theme title="Wissel licht/donker thema">
          {icon('moon')} <span class="theme-lbl-txt" data-theme-label>Donker</span>
        </button>
        <form method="post" action="/logout" class="desktop-only-btn" style="margin:0">
          <button class="nav-icon-btn sq" type="submit" title="Uitloggen ({esc(session_user['username'])})">{icon('logout')}</button>
        </form>
      </div>
    </div>
  </header>

  <!-- Crisp TAO Sub-Header Ribbon -->
  <div class="subbar">
    <div class="subbar-inner">
      <div class="subbar-left">
        <h1 id="page-title" class="page-h1">{view_titles[active_tab]}</h1>
        <div class="context-meta">
          <span>{esc(athlete.name)}</span>
          <span>·</span>
          <span>{icon('watch')} {esc(athlete.watch_model)}</span>
          <span>·</span>
          {watch_pill_html}
        </div>
      </div>

      <div class="context-actions">
        <form method="post" action="/actions/recalc" style="margin:0">
          <input type="hidden" name="athlete_id" value="{aid}">
          <button class="btn btn-pill-outline btn-sm" type="submit">{icon('refresh')} Herbereken</button>
        </form>
        <form method="post" action="/actions/sync" style="margin:0">
          <input type="hidden" name="athlete_id" value="{aid}">
          <button class="btn btn-navy btn-sm" type="submit">{icon('cloud')} Sync nu</button>
        </form>
        {shadow_form_html}
      </div>
    </div>
  </div>

  <!-- Main Workspace -->
  <main class="page-wrap">
    {flash_html}
    {push_prompt_html}

    <section id="view-plan" class="view {_vcls('plan')}">{overview_html}</section>
    <section id="view-schedule" class="view {_vcls('schedule')}">{planning_html}</section>
    <section id="view-analytics" class="view {_vcls('analytics')}">{analytics_html}</section>
    <section id="view-recovery" class="view {_vcls('recovery')}">{training_log_html}</section>
    <section id="view-notifications" class="view {_vcls('notifications')}">{notifications_html}</section>
    <section id="view-settings" class="view {_vcls('settings')}">{settings_html}</section>
  </main>

  <!-- Slide-Over Day & Workout Sheet -->
  <div id="sheet-backdrop" class="sheet-backdrop"></div>
  <aside id="workout-sheet" class="sheet" aria-label="Trainingsdetails">
    <div class="sheet-head">
      <h2 id="sheet-title" style="margin:0;font-size:17px;font-weight:800">Trainingsdetails</h2>
      <button type="button" class="nav-icon-btn sq" data-close-sheet title="Sluiten">{icon('x')}</button>
    </div>
    <div id="sheet-body" class="sheet-body"></div>
  </aside>
  {sheet_templates_html}

  <!-- Authentic TrainAsONE Mobile Bottom Bar (Orange Pill Active + Center Green Action Button) -->
  <nav class="mobile-nav" aria-label="Mobiele navigatie">
    <button class="m-nav-btn {_vcls('plan')}" data-view-target="plan" type="button"><span class="m-pill">{icon('overview')}</span><span>Home</span></button>
    <button class="m-nav-btn {_vcls('schedule')}" data-view-target="schedule" type="button"><span class="m-pill">{icon('calendar')}</span><span>Kalender</span></button>
    <form method="post" action="/actions/recalc" class="m-center-form">
      <input type="hidden" name="athlete_id" value="{aid}">
      <button class="m-center-fab" type="submit" title="Schema herberekenen">{icon('refresh')}</button>
    </form>
    <button class="m-nav-btn {_vcls('recovery')}" data-view-target="recovery" type="button"><span class="m-pill">{icon('activity')}</span><span>Historie</span></button>
    <button class="m-nav-btn {_vcls('analytics')}" data-view-target="analytics" type="button"><span class="m-pill">{icon('chart')}</span><span>Grafieken</span></button>
  </nav>

  <div id="toast" class="toast"></div>
  <script src="/static/app.js?v={ASSET_VERSION}"></script>
</body>
</html>"""
