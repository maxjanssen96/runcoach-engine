"""Planning, preferences, overrides, day quick-edit, readiness & RPE form actions."""

from __future__ import annotations

import logging
from datetime import date, timedelta
from functools import wraps
from urllib.parse import quote_plus

from flask import Blueprint, Response, request

from engine.season import GOAL_TYPES, MAIN, SIDE, day_nl, parse_clock
from models import LONG_RUN_WEEKEND, WEEKDAY_CODES, DayOverride, Goal, Preferences, SportBreak
from web.components import pause_help
from web.components.planning import day_choices_text, erasable_day_choices
from web.components.races import races_state
from web.state import current_user, get_service, get_state, resolve_form_athlete, see_other
from web.state import can_access_athlete

log = logging.getLogger("runcoach.web.plan")
plan_bp = Blueprint("plan", __name__)


def _day_result(aid: str, td: date, flash: str) -> str:
    """The message after saving a day: what really happened, then a line for each warning about that run."""
    svc = get_service()
    problem = svc.unplanned_reason(aid, td)
    if problem:
        return f"Je instelling voor {td.strftime('%d-%m')} is opgeslagen, maar de training is niet gepland zoals je vroeg: {problem}."
    w = svc.db.get_workout_for_date(aid, td)
    if not w or w.status != "planned":
        return flash
    route = svc.db.get_selected_workout_route(aid, td)
    if route and not svc.routing.route_fits(route, w):
        flash += " Je route past niet meer bij de nieuwe afstand. Maak nieuwe routes; je startplek blijft staan."
    return "\n".join([flash, *svc.run_warnings(aid).get(td, [])])


def _unplanned_note(aid: str) -> str:
    return get_service().unplanned_note(aid)


def _auth_action():
    user = current_user()
    if not user:
        return None, "", "plan", see_other("/login")
    aid, tab, err = resolve_form_athlete(user)
    return user, aid, tab, err


@plan_bp.post("/actions/recalc")
def recalc():
    _user, aid, tab, err = _auth_action()
    if err is not None:
        return err
    try:
        svc = get_service()
        svc.recalculate_plan(aid)
        msg = "14-daags schema herberekend!" + _unplanned_note(aid)
        return see_other(f"/?athlete={aid}&tab=plan&msg={quote_plus(msg)}")
    except Exception as exc:
        log.warning("Action /actions/recalc failed for %s: %s", aid, exc)
        return see_other(f"/?athlete={aid}&tab={tab}&msg=Er+ging+iets+mis+bij+het+opslaan.+Probeer+het+opnieuw.")


@plan_bp.post("/actions/sync")
def sync():
    _user, aid, tab, err = _auth_action()
    if err is not None:
        return err
    svc = get_service()
    try:
        res = svc.sync_athlete(aid)
        n_new = len(res["new_activities"])
        if n_new > 0:
            try:
                from bot.telegram_coach import TelegramCoachBot

                fresh_a = svc.db.get_athlete(aid)
                if fresh_a:
                    TelegramCoachBot(svc).notify_new_runs(fresh_a, res["new_activities"])
            except Exception as notify_exc:
                log.warning("Post-sync notification failed for %s: %s", aid, notify_exc)
        return see_other(f"/?athlete={aid}&tab=plan&msg=Sync+klaar+({n_new}+nieuwe+runs).")
    except Exception as exc:
        log.warning("Action /actions/sync failed for %s: %s", aid, exc)
        return see_other(f"/?athlete={aid}&tab={tab}&msg=Er+ging+iets+mis+bij+het+opslaan.+Probeer+het+opnieuw.")


@plan_bp.post("/actions/runner_active")
def runner_active():
    """Admin: switch another runner on or off. Data is kept; planned joint runs are cancelled."""
    user, aid, _tab, err = _auth_action()
    if err is not None:
        return err
    svc = get_service()
    runner = svc.db.get_athlete(request.form.get("runner_id") or "")
    if not user["is_admin"] or not runner or runner.athlete_id == user["athlete_id"]:
        return see_other(f"/?athlete={aid}&tab=settings&msg=Dit+kan+niet.")
    runner.active = request.form.get("active") == "1"
    if not runner.active:
        today = date.today()
        svc.db.upsert_athlete(runner)  # switched off first: they get no message about these
        for d, other in svc.db.list_joint_run_days(today, today + timedelta(days=60), runner.athlete_id).items():
            svc.set_joint_run_day(*sorted((runner.athlete_id, other)), d, enabled=False)
        svc.db.delete_athlete_sessions(runner.athlete_id)
        fresh = svc.db.get_athlete(runner.athlete_id) or runner
        fresh.active = False
        runner = fresh
    svc.db.upsert_athlete(runner)
    msg = f"{runner.name} staat {'aan' if runner.active else 'uit'}."
    if runner.active and not any(u["password_state"] for u in svc.db.list_users() if u["athlete_id"] == runner.athlete_id):
        msg += " Er is nog geen wachtwoord gegeven. Klik bij deze gebruiker op Nieuw wachtwoord."
    return see_other(f"/?athlete={user['athlete_id']}&tab=settings&msg={quote_plus(msg)}")


@plan_bp.post("/actions/user_delete")
def user_delete():
    """Admin: erase a user and all their data. Never yourself; the last admin stays."""
    user = current_user()
    if not user:
        return see_other("/login")
    if not user["is_admin"]:
        return Response("Forbidden", status=403, mimetype="text/plain")
    runner_id = request.form.get("runner_id") or ""

    def back(msg: str) -> Response:
        return see_other(f"/?athlete={user['athlete_id']}&tab=settings&section=admin&msg={quote_plus(msg)}")

    if runner_id == user["athlete_id"]:
        return back("Jezelf kun je niet verwijderen.")
    try:
        name = get_service().delete_runner(runner_id)
    except ValueError as exc:
        return back(str(exc))
    except Exception:
        log.exception("Deleting a user failed")
        return back("Verwijderen is niet helemaal gelukt. Probeer het opnieuw.")
    state = get_state()
    with state.state_lock:
        state.chat_rate_limits.pop(runner_id, None)
        state.failed_usernames.pop(f"id:{runner_id}", None)
        for nonce in [k for k, (aid, _exp) in state.oauth_states.items() if aid == runner_id]:
            del state.oauth_states[nonce]
    return back(f"{name} is verwijderd, met alle gegevens.")


@plan_bp.post("/actions/runner_name")
def runner_name():
    """Change a runner's name: the admin for everyone, others only for themselves."""
    user, aid, _tab, err = _auth_action()
    if err is not None:
        return err
    runner_id = request.form.get("runner_id") or aid
    if not can_access_athlete(user, runner_id):
        return Response("Forbidden", status=403, mimetype="text/plain")
    try:
        msg = f"Naam opgeslagen: {get_service().rename_athlete(runner_id, request.form.get('name') or '')}."
    except ValueError as exc:
        msg = str(exc)
    except Exception as exc:
        log.warning("Action /actions/runner_name failed for %s: %s", runner_id, exc)
        msg = "Er ging iets mis bij het opslaan. Probeer het opnieuw."
    return see_other(f"/?athlete={aid}&tab=settings&msg={quote_plus(msg)}")


@plan_bp.post("/actions/toggle_shadow")
def toggle_shadow():
    _user, aid, tab, err = _auth_action()
    if err is not None:
        return err
    svc = get_service()
    try:
        athlete = svc.db.get_athlete(aid)
        msg_txt = "Er is niets aangepast."
        if athlete:
            athlete.shadow_mode = not athlete.shadow_mode
            svc.db.upsert_athlete(athlete)
            provider = svc.watch.push_provider(athlete)
            if athlete.shadow_mode:
                msg_txt = f"Horloge gepauzeerd. {pause_help(bool(svc.joint_partners(aid)))}"
            elif provider is None:
                msg_txt = "Horloge hervat. Je krijgt ook weer meldingen."
            else:
                ws = svc.db.list_planned_workouts(
                    aid, start_date=date.today(), end_date=date.today() + timedelta(days=21)
                )
                pushed = svc.watch.push(athlete, ws)
                last = svc.db.last_sync_log(aid, "watch_push") or {}
                if last.get("status") == "error":
                    msg_txt = f"Horloge hervat, maar versturen mislukte: {str(last.get('message') or '')[:160]}"
                elif last.get("status") == "skipped":
                    msg_txt = f"Horloge hervat, maar er is nog niets gestuurd. {str(last.get('message') or '')[:160]}"
                else:
                    msg_txt = f"Horloge hervat: {pushed} workouts naar {provider.label} gestuurd. Je krijgt ook weer meldingen."
        return see_other(f"/?athlete={aid}&tab=plan&msg={quote_plus(msg_txt)}")
    except Exception as exc:
        log.warning("Action /actions/toggle_shadow failed for %s: %s", aid, exc)
        return see_other(f"/?athlete={aid}&tab={tab}&msg=Er+ging+iets+mis+bij+het+opslaan.+Probeer+het+opnieuw.")


@plan_bp.post("/actions/move")
def move_workout():
    _user, aid, tab, err = _auth_action()
    if err is not None:
        return err
    try:
        from_d = date.fromisoformat(request.form["from_date"])
        delta = int(request.form.get("delta_days", "1"))
        get_service().move_workout(aid, from_d, from_d + timedelta(days=delta))
        return see_other(f"/?athlete={aid}&tab=plan&msg=Workout+verplaatst+en+schema+aangepast.")
    except Exception as exc:
        log.warning("Action /actions/move failed for %s: %s", aid, exc)
        return see_other(f"/?athlete={aid}&tab={tab}&msg=Er+ging+iets+mis+bij+het+opslaan.+Probeer+het+opnieuw.")


@plan_bp.post("/actions/easier")
def make_easier():
    _user, aid, tab, err = _auth_action()
    if err is not None:
        return err
    try:
        td = date.fromisoformat(request.form["target_date"])
        get_service().make_day_easier(aid, td)
        return see_other(f"/?athlete={aid}&tab=plan&msg=Training+omgezet+naar+rustige+herstelloop.")
    except Exception as exc:
        log.warning("Action /actions/easier failed for %s: %s", aid, exc)
        return see_other(f"/?athlete={aid}&tab={tab}&msg=Er+ging+iets+mis+bij+het+opslaan.+Probeer+het+opnieuw.")


@plan_bp.post("/actions/shorter")
def make_shorter():
    _user, aid, tab, err = _auth_action()
    if err is not None:
        return err
    try:
        td = date.fromisoformat(request.form["target_date"])
        mins = int(request.form.get("minutes", "30"))
        get_service().set_day_max_minutes(aid, td, mins)
        return see_other(f"/?athlete={aid}&tab=plan&msg=Tijdslimiet+op+{mins}+min+gezet.")
    except Exception as exc:
        log.warning("Action /actions/shorter failed for %s: %s", aid, exc)
        return see_other(f"/?athlete={aid}&tab={tab}&msg=Er+ging+iets+mis+bij+het+opslaan.+Probeer+het+opnieuw.")


class RaceInputError(ValueError):
    """Something the athlete can correct in the list of races; the message is shown."""


def _races_from_form(form, prefs: Preferences) -> list[Goal]:
    """All races from the rows of the settings page. A new race can't be in the past; a finished one may stay."""
    known = {r.race_date for r in prefs.all_races()}
    races: dict[date, Goal] = {}
    columns = [form.getlist(f"races_{k}") for k in ("date", "type", "name", "target", "priority")]
    columns.append(form.getlist("races_km") or [""] * len(columns[0]))  # a page opened before an update has no km field
    for raw_date, kind, name, target, prio, km in zip(*columns, strict=True):
        if not raw_date.strip():
            raise RaceInputError("Vul bij elke wedstrijd een datum in, of haal de lege weg.")
        day = date.fromisoformat(raw_date.strip())
        if kind not in (*GOAL_TYPES, "custom") or prio not in ("", MAIN, SIDE):
            raise ValueError("unknown race choice")
        if day in races:
            raise RaceInputError(f"Er staan twee wedstrijden op {day_nl(day)}. Eén per dag kan.")
        if day not in known and not date.today() <= day <= date.today() + timedelta(days=1095):
            raise RaceInputError(f"De datum {day.strftime('%d-%m-%Y')} is al geweest of te ver weg.")
        race = Goal(goal_type=kind, race_date=day, race_name=name.strip()[:80], priority=prio)
        if kind == "custom":
            try:
                own = float(km.strip().replace(",", "."))
            except ValueError as exc:
                raise RaceInputError("Vul bij Eigen afstand het aantal kilometers in.") from exc
            try:
                race.set_distance(own)
            except ValueError as exc:
                raise RaceInputError(str(exc)) from exc
        try:
            race.target_time_sec = parse_clock(target, race.goal_type, race.km if race.custom else 0.0)
        except ValueError as exc:
            raise RaceInputError(str(exc)) from exc
        races[day] = race
    return list(races.values())


@plan_bp.post("/actions/preferences")
def save_preferences():
    _user, aid, tab, err = _auth_action()
    if err is not None:
        return err
    svc = get_service()
    form = request.form
    try:
        athlete = svc.db.get_athlete(aid)
        if athlete:
            pref_days: list[str] = []
            unavail_days: list[str] = []
            has_matrix = any(f"day_status_{wd}" in form for wd in WEEKDAY_CODES)

            if has_matrix:
                new_caps: dict[str, int] = {}
                new_mins: dict[str, int] = {}
                for wd in WEEKDAY_CODES:
                    st = form.get(f"day_status_{wd}", "available")
                    if st == "preferred":
                        pref_days.append(wd)
                    elif st == "unavailable":
                        unavail_days.append(wd)
                    raw_m = (form.get(f"max_min_{wd}") or "").strip()
                    if raw_m.isdigit():
                        new_caps[wd] = max(15, min(180, int(raw_m)))
                    raw_min = (form.get(f"min_min_{wd}") or "").strip()
                    if raw_min.isdigit():
                        new_mins[wd] = max(15, min(180, int(raw_min)))
                        if new_mins[wd] > new_caps.get(wd, 180):
                            new_mins[wd], new_caps[wd] = new_caps[wd], new_mins[wd]
                if len(unavail_days) >= 7:
                    unavail_days.pop()
                athlete.preferences.preferred_days = pref_days
                athlete.preferences.unavailable_weekdays = unavail_days
                athlete.preferences.max_minutes_by_day = new_caps
                athlete.preferences.min_minutes_by_day = new_mins
            else:
                days = form.getlist("preferred_days") or athlete.preferences.preferred_days
                athlete.preferences.preferred_days = [d for d in days if d in WEEKDAY_CODES]

            athlete.preferences.runs_per_week = max(
                1, min(7, int(form.get("runs_per_week", str(athlete.preferences.runs_per_week))))
            )
            athlete.preferences.max_runs_per_week = max(
                athlete.preferences.max_runs_per_week, athlete.preferences.runs_per_week
            )
            raw_lr_day = form.get("long_run_day", athlete.preferences.long_run_day).strip().lower()
            athlete.preferences.long_run_day = raw_lr_day if raw_lr_day in (*WEEKDAY_CODES, LONG_RUN_WEEKEND) else ""
            athlete.preferences.injury_sensitivity = form.get(
                "injury_sensitivity", athlete.preferences.injury_sensitivity
            )
            # Only a box the athlete changed is a choice; otherwise the default keeps following the runs per week
            if "rest_between_runs_shown" in form:
                ticked = "rest_between_runs" in form
                if ticked != (form["rest_between_runs_shown"] == "1"):
                    athlete.preferences.rest_between_runs = ticked
            athlete.preferences.intensity_mode = form.get(
                "intensity_mode", athlete.preferences.intensity_mode
            )
            athlete.preferences.enable_assessments = "enable_assessments" in form
            athlete.preferences.allow_economy_micro_runs = "allow_economy_micro_runs" in form
            if "has_style_toggles" in form:
                athlete.preferences.allow_intervals = "allow_intervals" in form
                athlete.preferences.allow_long_runs = "allow_long_runs" in form

            pw_hr = (form.get("preferred_workout_hour") or "").strip()
            we_hr = (form.get("weekend_workout_hour") or "").strip()
            if pw_hr.isdigit():
                athlete.preferences.preferred_workout_hour = max(5, min(22, int(pw_hr)))
            if we_hr.isdigit():
                athlete.preferences.weekend_workout_hour = max(6, min(22, int(we_hr)))

            prefs = athlete.preferences
            if "has_races" in form:
                if form.get("races_shown") != races_state(prefs):
                    raise RaceInputError("Je wedstrijden zijn intussen veranderd. Kijk ze na en sla opnieuw op.")
                races = _races_from_form(form, prefs)
                if races or prefs.all_races():  # without any race the undated goal keeps its name and target time
                    prefs.set_races(races, date.today())
                if not prefs.goal.race_date and form.get("goal_type"):
                    prefs.goal.goal_type = form["goal_type"]
            elif "goal_type" in form or form.get("race_date"):  # the race calculator, or an older form with one goal
                rd_str = (form.get("race_date") or "").strip()
                rd = date.fromisoformat(rd_str) if rd_str else None
                old = next((r for r in prefs.all_races() if r.race_date == rd), prefs.goal)
                kind = form.get("goal_type", old.goal_type)
                same = old.goal_type == kind and old.race_date == rd and not old.custom
                goal = Goal(
                    goal_type=kind,
                    race_date=rd,
                    target_time_sec=old.target_time_sec if same else None,
                    race_name=(form.get("race_name") or "").strip(),
                    priority=old.priority,
                )
                if not prefs.races:
                    prefs.goal = goal
                elif rd:  # keep the other races
                    prefs.set_races([r for r in prefs.races if r.race_date != rd] + [goal], date.today())
            svc.db.upsert_athlete(athlete)
            svc.recalculate_plan(aid, fetch_weather=False, sync_external_calendar=False)
        return see_other(f"/?athlete={aid}&tab=plan&msg=Weekrooster+en+wensen+opgeslagen;+schema+direct+bijgewerkt!")
    except RaceInputError as exc:
        return see_other(f"/?athlete={aid}&tab={tab}&msg={quote_plus(f'Niet opgeslagen. {exc}')}")
    except Exception as exc:
        log.warning("Action /actions/preferences failed for %s: %s", aid, exc)
        return see_other(f"/?athlete={aid}&tab={tab}&msg=Er+ging+iets+mis+bij+het+opslaan.+Probeer+het+opnieuw.")


@plan_bp.post("/actions/calendar_overrides")
def save_calendar_overrides():
    _user, aid, tab, err = _auth_action()
    if err is not None:
        return err
    svc = get_service()
    form = request.form
    try:
        today = date.today()
        week_start = today - timedelta(days=today.weekday())
        end_d = week_start + timedelta(days=20)
        athlete = svc.db.get_athlete(aid)
        existing_ovs = svc.db.list_day_overrides(aid, today, end_d)
        cur_d = today
        changed = 0
        while cur_d <= end_d:
            d_iso = cur_d.isoformat()
            status_key = f"ov_status_{d_iso}"
            max_key = f"ov_max_{d_iso}"
            match_key = f"match_ov_{d_iso}"
            if status_key in form or max_key in form:
                prev_ov = existing_ovs.get(cur_d)
                st = (form.get(status_key) or "default").strip()
                if max_key in form:
                    raw_m = (form.get(max_key) or "").strip()
                    max_m = max(15, min(180, int(raw_m))) if raw_m.isdigit() else None
                else:
                    max_m = prev_ov.max_minutes if prev_ov else None
                req_wt = prev_ov.requested_workout_type if prev_ov else None
                if st == "default" and max_m is None and not req_wt:
                    svc.db.delete_day_override(aid, cur_d)
                else:
                    svc.db.upsert_day_override(
                        DayOverride(
                            override_date=cur_d,
                            athlete_id=aid,
                            blocked=(st == "blocked"),
                            preferred=(st == "preferred"),
                            max_minutes=max_m,
                            min_minutes=prev_ov.min_minutes if prev_ov and st != "blocked" else None,
                            requested_workout_type=req_wt,
                            reason=(
                                "Eenmalig niet lopen"
                                if st == "blocked"
                                else (
                                    "Eenmalig wel lopen"
                                    if st == "preferred"
                                    else (prev_ov.reason if prev_ov else f"Eenmalig max {max_m} min")
                                )
                            ),
                            source="user",
                        )
                    )
                    changed += 1
            if athlete and match_key in form:
                raw_mo = (form.get(match_key) or "auto").strip()
                if raw_mo == "auto":
                    athlete.preferences.external_sport.date_overrides.pop(d_iso, None)
                elif raw_mo.isdigit():
                    athlete.preferences.external_sport.date_overrides[d_iso] = max(0, min(120, int(raw_mo)))
                    changed += 1
            cur_d += timedelta(days=1)
        if athlete:
            svc.db.upsert_athlete(athlete)
        svc.recalculate_plan(aid, fetch_weather=False, sync_external_calendar=False)
        return see_other(
            f"/?athlete={aid}&tab=plan&msg=3-weekse+eenmalige+agenda+opgeslagen+({quote_plus(day_choices_text(changed))});+schema+herberekend!"
        )
    except Exception as exc:
        log.warning("Action /actions/calendar_overrides failed for %s: %s", aid, exc)
        return see_other(f"/?athlete={aid}&tab={tab}&msg=Er+ging+iets+mis+bij+het+opslaan.+Probeer+het+opnieuw.")


@plan_bp.post("/actions/clear_overrides")
def clear_overrides():
    _user, aid, tab, err = _auth_action()
    if err is not None:
        return err
    svc = get_service()
    try:
        today = date.today()
        week_start = today - timedelta(days=today.weekday())
        end_d = week_start + timedelta(days=20)
        athlete = svc.db.get_athlete(aid)
        erased = erasable_day_choices(athlete, svc.db.list_day_overrides(aid, today, end_d), today) if athlete else {}
        svc.db.clear_user_overrides(aid, today, end_d)
        if athlete:
            cur_d = today
            while cur_d <= end_d:
                athlete.preferences.external_sport.date_overrides.pop(cur_d.isoformat(), None)
                cur_d += timedelta(days=1)
            svc.db.upsert_athlete(athlete)
        svc.recalculate_plan(aid, fetch_weather=False, sync_external_calendar=False)
        return see_other(f"/?athlete={aid}&tab=schedule&msg={quote_plus(day_choices_text(len(erased)) + ' gewist; je vaste weekrooster geldt weer.')}")
    except Exception as exc:
        log.warning("Action /actions/clear_overrides failed for %s: %s", aid, exc)
        return see_other(f"/?athlete={aid}&tab={tab}&msg=Er+ging+iets+mis+bij+het+opslaan.+Probeer+het+opnieuw.")


@plan_bp.post("/actions/external_sport")
def external_sport():
    _user, aid, tab, err = _auth_action()
    if err is not None:
        return err
    svc = get_service()
    form = request.form
    try:
        athlete = svc.db.get_athlete(aid)
        if athlete:
            ext = athlete.preferences.external_sport
            ext.enabled = "ext_enabled" in form
            ext.sport_name = "Voetbal (Amateur)"
            ext.intensity_level = "low_amateur"
            wd = (form.get("ext_match_weekday") or ext.match_weekday).strip().lower()
            if wd in WEEKDAY_CODES:
                ext.match_weekday = wd
            dm = (form.get("ext_default_minutes") or str(ext.default_minutes)).strip()
            if dm.isdigit():
                ext.default_minutes = max(15, min(120, int(dm)))
            svc.db.upsert_athlete(athlete)
            svc.recalculate_plan(aid, fetch_weather=False, sync_external_calendar=False)
        return see_other(f"/?athlete={aid}&tab=schedule&msg=Wedstrijdinstellingen+opgeslagen+en+schema+herberekend!")
    except Exception as exc:
        log.warning("Action /actions/external_sport failed for %s: %s", aid, exc)
        return see_other(f"/?athlete={aid}&tab={tab}&msg=Er+ging+iets+mis+bij+het+opslaan.+Probeer+het+opnieuw.")


@plan_bp.post("/actions/cancel_joint")
def cancel_joint():
    _user, aid, tab, err = _auth_action()
    if err is not None:
        return err
    ret_tab = request.form.get("return_tab")
    if ret_tab not in ("plan", "schedule", "notifications"):
        ret_tab = "plan"
    try:
        msg = get_service().cancel_joint_run(aid, date.fromisoformat(request.form.get("target_date") or ""))
    except Exception as exc:
        log.warning("Action /actions/cancel_joint failed for %s: %s", aid, exc)
        msg = "Er ging iets mis bij het afzeggen. Probeer het opnieuw."
    return see_other(f"/?athlete={aid}&tab={ret_tab}&msg={quote_plus(msg)}")


def _telling_partner(view):
    """One joint run message for everything a day form changes (see joint_notice.py)."""

    @wraps(view)
    def wrapped():
        try:
            td = date.fromisoformat(request.form["target_date"])
        except (KeyError, ValueError):
            return view()
        with get_service().joint_notice(td, request.form.get("athlete_id") or ""):
            return view()

    return wrapped


@plan_bp.post("/actions/day_quick_edit")
@_telling_partner
def day_quick_edit():
    _user, aid, tab, err = _auth_action()
    if err is not None:
        return err
    svc = get_service()
    form = request.form
    try:
        td = date.fromisoformat(form["target_date"])
        d_iso = td.isoformat()
        op = (form.get("day_op") or "").strip()
        ret_tab = (form.get("return_tab") or "plan").strip()
        if ret_tab not in ("plan", "schedule", "analytics", "recovery", "settings"):
            ret_tab = "plan"
        athlete = svc.db.get_athlete(aid)
        flash = "Dag aangepast en schema herberekend."
        if athlete:
            ext = athlete.preferences.external_sport
            if op == "save_day_settings":
                partner_obj = None
                if "joint_run" in form or svc.db.get_joint_partner_for_date(aid, td):
                    # Who is meant: the choice in the form, else the partner of that day, else the only other user
                    others = svc.joint_partners(aid)
                    chosen = form.get("joint_with") or svc.db.get_joint_partner_for_date(aid, td)
                    chosen = chosen or (others[0].athlete_id if len(others) == 1 else "")
                    partner_obj = svc.db.get_athlete(chosen) if chosen else None
                    wanted = "joint_run" in form and form.get("run_setting") != "blocked" and form.get("match_setting") not in ("45", "90")
                    if wanted and others:  # nothing is saved when it cannot be done
                        if refusal := svc.joint_refusal(aid, chosen, td):
                            return see_other(f"/?athlete={aid}&tab={ret_tab}&msg={quote_plus(refusal)}")
                run_st = (form.get("run_setting") or "default").strip()
                raw_m = (form.get("max_minutes") or "").strip()
                max_m = max(15, min(180, int(raw_m))) if raw_m.isdigit() else None
                raw_min = (form.get("min_minutes") or "").strip()
                min_m = max(15, min(180, int(raw_min))) if raw_min.isdigit() and run_st != "blocked" else None
                if min_m and max_m and min_m > max_m:
                    min_m, max_m = max_m, min_m
                if min_m and run_st == "default":
                    run_st = "preferred"  # a minimum duration means: I run this day
                match_st = (form.get("match_setting") or "auto").strip()
                raw_focus = (form.get("workout_focus") or "auto").strip()
                valid_focus = {
                    "FILTER:EASY_ONLY",
                    "FILTER:NO_INTERVALS",
                    "FILTER:NO_LONG",
                    "FILTER:INTERVALS",
                    "LONG_RUN",
                }
                req_wt = raw_focus if raw_focus in valid_focus else None

                if ext.enabled:
                    if match_st == "auto":
                        ext.date_overrides.pop(d_iso, None)
                    elif match_st in ("0", "45", "90"):
                        ext.date_overrides[d_iso] = int(match_st)
                    svc.db.upsert_athlete(athlete)

                has_joint_toggle = "has_joint_toggle" in form
                want_joint = "joint_run" in form and run_st != "blocked" and match_st not in ("45", "90")
                cur_joint_partner = svc.db.get_joint_partner_for_date(aid, td)

                if match_st in ("45", "90") and run_st == "preferred":
                    run_st = "default"
                # What the form was filled in with; it has no button for every workout type
                shown = svc.db.list_day_overrides(aid, td, td).get(td)
                shown_wt = shown.requested_workout_type if shown and shown.requested_workout_type in valid_focus else None
                filled_in = (shown.max_minutes, shown.min_minutes, shown_wt) if shown else (None, None, None)
                changed = (max_m, min_m, req_wt) != filled_in
                if match_st == "0" and ext.enabled and not cur_joint_partner:
                    svc.keep_match_off(td, aid)
                if cur_joint_partner and changed and (want_joint or not has_joint_toggle):
                    own = None
                    if (max_m, min_m, req_wt) != (None, None, None):
                        own = DayOverride(
                            override_date=td,
                            athlete_id=aid,
                            blocked=(run_st == "blocked"),
                            preferred=(run_st == "preferred"),
                            max_minutes=max_m,
                            min_minutes=min_m,
                            requested_workout_type=req_wt,
                            reason="Eigen keuze",
                            source="user",
                        )
                    svc.change_own_choice(td, aid, own)
                if want_joint and partner_obj is not None:
                    if (cur_joint_partner and changed) or (max_m, min_m, req_wt) != (None, None, None):
                        svc.db.upsert_day_override(
                            DayOverride(
                                override_date=td,
                                athlete_id=aid,
                                blocked=False,
                                preferred=True,
                                max_minutes=max_m,
                                min_minutes=min_m,
                                requested_workout_type=req_wt,
                                reason=f"Samenlopen met {partner_obj.name}",
                                source="joint",
                            )
                        )
                    svc.set_joint_run_day(aid, partner_obj.athlete_id, td, enabled=True)
                    flash = f"Samenloopdag met {partner_obj.name} op {td.strftime('%d-%m')} ingesteld; beide schema's gesynchroniseerd!"
                    flash = _day_result(aid, td, flash)
                    return see_other(f"/?athlete={aid}&tab={ret_tab}&msg={quote_plus(flash)}")
                should_disable_joint = bool(
                    cur_joint_partner
                    and not want_joint
                    and (has_joint_toggle or run_st == "blocked" or match_st in ("45", "90"))
                )
                if should_disable_joint and cur_joint_partner:
                    # Only the tick removed, the rest is what the joint run filled in: cancel, keep the own choice
                    only_unticked = bool(
                        shown
                        and shown.source == "joint"
                        and run_st == "preferred"
                        and not changed
                    )
                    svc.set_joint_run_day(aid, cur_joint_partner, td, enabled=False)
                    if only_unticked:
                        svc.recalculate_plan(aid, fetch_weather=False, sync_external_calendar=False)
                        flash = _day_result(aid, td, f"Samen hardlopen op {td.strftime('%d-%m')} is afgezegd.")
                        return see_other(f"/?athlete={aid}&tab={ret_tab}&msg={quote_plus(flash)}")
                elif cur_joint_partner and not has_joint_toggle:
                    # Form without joint toggle edited max_minutes/focus on an active Joint Run day:
                    # preserve the joint run and re-sync both athletes cleanly!
                    svc.db.upsert_day_override(
                        DayOverride(
                            override_date=td,
                            athlete_id=aid,
                            blocked=False,
                            preferred=True,
                            max_minutes=max_m,
                            min_minutes=min_m,
                            requested_workout_type=req_wt,
                            reason=f"Samenlopen met {partner_obj.name if partner_obj else cur_joint_partner}",
                            source="joint",
                        )
                    )
                    svc.set_joint_run_day(aid, cur_joint_partner, td, enabled=True)
                    flash = f"Instellingen voor samenloopdag op {td.strftime('%d-%m')} opgeslagen en gesynchroniseerd!"
                    flash = _day_result(aid, td, flash)
                    return see_other(f"/?athlete={aid}&tab={ret_tab}&msg={quote_plus(flash)}")

                if run_st == "default" and max_m is None and min_m is None and req_wt is None:
                    svc.db.delete_day_override(aid, td)
                else:
                    svc.db.upsert_day_override(
                        DayOverride(
                            override_date=td,
                            athlete_id=aid,
                            blocked=(run_st == "blocked"),
                            preferred=(run_st == "preferred"),
                            max_minutes=max_m,
                            min_minutes=min_m,
                            requested_workout_type=req_wt,
                            reason=(
                                "Eenmalig niet lopen"
                                if run_st == "blocked"
                                else (
                                    "Eenmalig wel lopen" + (f" (max {max_m}m)" if max_m else "")
                                    if run_st == "preferred"
                                    else (f"Max {max_m} min" if max_m else "Dag-voorkeur")
                                )
                            ),
                            source="user",
                        )
                    )
                flash = f"Instellingen voor {td.strftime('%d-%m')} opgeslagen en schema herberekend!"
            elif op == "match_off":
                ext.date_overrides[d_iso] = 0
                svc.db.upsert_athlete(athlete)
                flash = f"Geen wedstrijd op {td.strftime('%d-%m')}; schema herberekend!"
            elif op == "match_off_and_run":
                ext.date_overrides[d_iso] = 0
                svc.db.upsert_athlete(athlete)
                svc.db.upsert_day_override(
                    DayOverride(
                        override_date=td,
                        athlete_id=aid,
                        blocked=False,
                        preferred=True,
                        reason="Geen wedstrijd — wel hardlopen",
                        source="user",
                    )
                )
                flash = f"Wedstrijd uitgezet en hardlopen ingepland op {td.strftime('%d-%m')}!"
            elif op in ("match_45", "match_90"):
                mins = 45 if op == "match_45" else 90
                ext.date_overrides[d_iso] = mins
                svc.db.upsert_athlete(athlete)
                existing_ov = svc.db.list_day_overrides(aid, td, td).get(td)
                if existing_ov and existing_ov.preferred:
                    svc.db.delete_day_override(aid, td)
                flash = f"Voetbalwedstrijd ({mins} min) op {td.strftime('%d-%m')} ingesteld; schema aangepast!"
            elif op == "run_prefer":
                raw_m = (form.get("max_minutes") or "").strip()
                max_m = max(15, min(180, int(raw_m))) if raw_m.isdigit() else None
                if ext.enabled and td.isoformat() not in ext.date_overrides:
                    from engine.external_sport import get_match_minutes_for_date

                    if get_match_minutes_for_date(athlete.preferences, td) > 0:
                        ext.date_overrides[d_iso] = 0
                        svc.db.upsert_athlete(athlete)
                svc.db.upsert_day_override(
                    DayOverride(
                        override_date=td,
                        athlete_id=aid,
                        blocked=False,
                        preferred=True,
                        max_minutes=max_m,
                        reason="Eenmalig wel lopen" + (f" (max {max_m}m)" if max_m else ""),
                        source="user",
                    )
                )
                flash = f"Hardlopen op {td.strftime('%d-%m')} aangevraagd; schema herberekend!"
            elif op == "run_block":
                cur_joint_partner = svc.db.get_joint_partner_for_date(aid, td)
                if cur_joint_partner:
                    svc.set_joint_run_day(aid, cur_joint_partner, td, enabled=False)
                svc.db.upsert_day_override(
                    DayOverride(
                        override_date=td,
                        athlete_id=aid,
                        blocked=True,
                        preferred=False,
                        reason="Eenmalig niet lopen",
                        source="user",
                    )
                )
                try:
                    svc.routing.clear_routes_for_date(aid, td)
                except Exception:
                    pass
                flash = f"{td.strftime('%d-%m')} gemarkeerd als rustdag; training verplaatst!"
            elif op == "set_max_min":
                raw_m = (form.get("max_minutes") or "").strip()
                if raw_m.isdigit():
                    max_m = max(15, min(180, int(raw_m)))
                    existing_ov = svc.db.list_day_overrides(aid, td, td).get(td)
                    svc.db.upsert_day_override(
                        DayOverride(
                            override_date=td,
                            athlete_id=aid,
                            blocked=False,
                            preferred=bool(existing_ov.preferred) if existing_ov else False,
                            max_minutes=max_m,
                            reason=f"Max {max_m} min",
                            source="user",
                        )
                    )
                    flash = f"Max duur op {td.strftime('%d-%m')} gezet op {max_m} min!"
            elif op == "day_reset":
                cur_joint_partner = svc.db.get_joint_partner_for_date(aid, td)
                svc.db.delete_day_override(aid, td)
                ext.date_overrides.pop(d_iso, None)
                svc.db.upsert_athlete(athlete)
                if cur_joint_partner:
                    svc.set_joint_run_day(aid, cur_joint_partner, td, enabled=False)
                    flash = f"Samenloopdag en dagkeuzes op {td.strftime('%d-%m')} gewist; je vaste weekrooster geldt weer."
                    return see_other(f"/?athlete={aid}&tab={ret_tab}&msg={quote_plus(flash)}")
                flash = f"Dagkeuzes op {td.strftime('%d-%m')} gewist; je vaste weekrooster geldt weer."
            svc.recalculate_plan(aid, fetch_weather=False, sync_external_calendar=False)
            flash = _day_result(aid, td, flash)
        return see_other(f"/?athlete={aid}&tab={ret_tab}&msg={quote_plus(flash)}")
    except Exception as exc:
        log.warning("Action /actions/day_quick_edit failed for %s: %s", aid, exc)
        return see_other(f"/?athlete={aid}&tab={tab}&msg=Er+ging+iets+mis+bij+het+opslaan.+Probeer+het+opnieuw.")


@plan_bp.post("/actions/sport_break_add")
def sport_break_add():
    _user, aid, tab, err = _auth_action()
    if err is not None:
        return err
    svc = get_service()
    form = request.form
    try:
        athlete = svc.db.get_athlete(aid)
        if athlete:
            b_name = (form.get("break_name") or "Seizoenspauze").strip() or "Seizoenspauze"
            s_raw = (form.get("break_start") or "").strip()
            e_raw = (form.get("break_end") or "").strip()
            if s_raw and e_raw:
                s_d = date.fromisoformat(s_raw)
                e_d = date.fromisoformat(e_raw)
                if e_d < s_d:
                    s_d, e_d = e_d, s_d
                athlete.preferences.external_sport.breaks.append(SportBreak(b_name, s_d, e_d))
                athlete.preferences.external_sport.breaks.sort(key=lambda b: b.start_date)
                svc.db.upsert_athlete(athlete)
                svc.recalculate_plan(aid, fetch_weather=False, sync_external_calendar=False)
        return see_other(f"/?athlete={aid}&tab=schedule&msg=Seizoenspauze+toegevoegd+en+schema+herberekend!")
    except Exception as exc:
        log.warning("Action /actions/sport_break_add failed for %s: %s", aid, exc)
        return see_other(f"/?athlete={aid}&tab={tab}&msg=Er+ging+iets+mis+bij+het+opslaan.+Probeer+het+opnieuw.")


@plan_bp.post("/actions/sport_break_delete")
def sport_break_delete():
    _user, aid, tab, err = _auth_action()
    if err is not None:
        return err
    svc = get_service()
    form = request.form
    try:
        athlete = svc.db.get_athlete(aid)
        idx_raw = (form.get("break_index") or "").strip()
        if athlete and idx_raw.isdigit():
            idx = int(idx_raw)
            if 0 <= idx < len(athlete.preferences.external_sport.breaks):
                athlete.preferences.external_sport.breaks.pop(idx)
                svc.db.upsert_athlete(athlete)
                svc.recalculate_plan(aid, fetch_weather=False, sync_external_calendar=False)
        return see_other(f"/?athlete={aid}&tab=schedule&msg=Seizoenspauze+verwijderd+en+schema+herberekend!")
    except Exception as exc:
        log.warning("Action /actions/sport_break_delete failed for %s: %s", aid, exc)
        return see_other(f"/?athlete={aid}&tab={tab}&msg=Er+ging+iets+mis+bij+het+opslaan.+Probeer+het+opnieuw.")


@plan_bp.post("/actions/activity_rpe")
def activity_rpe():
    _user, aid, tab, err = _auth_action()
    if err is not None:
        return err
    svc = get_service()
    form = request.form
    try:
        act_id = (form.get("activity_id") or "").strip()
        rpe_raw = (form.get("rpe") or "").strip()
        if act_id and rpe_raw.isdigit():
            svc.log_activity_rpe(aid, act_id, int(rpe_raw))
            return see_other(
                f"/?athlete={aid}&tab=recovery&msg=RPE+{rpe_raw}/10+opgeslagen;+Digital+Twin+en+schema+zijn+direct+bijgesteld!"
            )
        return see_other(f"/?athlete={aid}&tab=recovery&msg=Kies+eerst+een+RPE-waarde+(1-10).")
    except Exception as exc:
        log.warning("Action /actions/activity_rpe failed for %s: %s", aid, exc)
        return see_other(f"/?athlete={aid}&tab={tab}&msg=Er+ging+iets+mis+bij+het+opslaan.+Probeer+het+opnieuw.")


@plan_bp.post("/actions/readiness")
def readiness():
    _user, aid, tab, err = _auth_action()
    if err is not None:
        return err
    form = request.form
    try:
        if "energy" not in form:  # the one-tap buttons for athletes with a watch
            soreness, sick = form.get("soreness"), form.get("sick")
            get_service().log_complaints(aid, None if soreness is None else int(soreness), None if sick is None else sick == "1")
            done = "Uitgezet" if "0" in (soreness, sick) else "Opgeslagen"
            msg = f"{done}. Je schema is bijgewerkt." + _unplanned_note(aid)
            return see_other(f"/?athlete={aid}&tab=plan&msg={quote_plus(msg)}")
        get_service().log_readiness(
            athlete_id=aid,
            energy=int(form.get("energy", "4")),
            soreness=int(form.get("soreness", "0")),
            sleep_quality=int(form.get("sleep_quality", "4")),
            sick=("sick" in form),
            note=(form.get("note") or ""),
        )
        msg = "Check-in opgeslagen. Je schema is bijgewerkt." + _unplanned_note(aid)
        return see_other(f"/?athlete={aid}&tab=plan&msg={quote_plus(msg)}")
    except Exception as exc:
        log.warning("Action /actions/readiness failed for %s: %s", aid, exc)
        return see_other(f"/?athlete={aid}&tab={tab}&msg=Er+ging+iets+mis+bij+het+opslaan.+Probeer+het+opnieuw.")
