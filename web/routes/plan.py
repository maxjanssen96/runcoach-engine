"""Planning, preferences, overrides, day quick-edit, readiness & RPE form actions."""

from __future__ import annotations

import logging
from datetime import date, timedelta
from urllib.parse import quote_plus

from flask import Blueprint, request

from models import WEEKDAY_CODES, DayOverride, Goal, SportBreak
from web.state import current_user, get_service, resolve_form_athlete, see_other

log = logging.getLogger("runcoach.web.plan")
plan_bp = Blueprint("plan", __name__)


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
        get_service().recalculate_plan(aid)
        return see_other(f"/?athlete={aid}&tab=plan&msg=14-daags+schema+herberekend!")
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


@plan_bp.post("/actions/toggle_shadow")
def toggle_shadow():
    _user, aid, tab, err = _auth_action()
    if err is not None:
        return err
    svc = get_service()
    try:
        athlete = svc.db.get_athlete(aid)
        msg_txt = "Modus aangepast."
        if athlete:
            athlete.shadow_mode = not athlete.shadow_mode
            svc.db.upsert_athlete(athlete)
            provider = svc.watch.push_provider(athlete)
            if not athlete.shadow_mode and provider is not None:
                ws = svc.db.list_planned_workouts(
                    aid, start_date=date.today(), end_date=date.today() + timedelta(days=21)
                )
                pushed = svc.watch.push(athlete, ws)
                last = svc.db.last_sync_log(aid, "watch_push") or {}
                if last.get("status") == "error":
                    msg_txt = f"Live gezet (push mislukt: {str(last.get('message') or '')[:160]})"
                else:
                    msg_txt = f"Live gezet en {pushed} workouts naar {provider.label} gepusht!"
            elif athlete.shadow_mode:
                msg_txt = "Shadow-modus aangezet (horloge-push gepauzeerd)."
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
                for wd in WEEKDAY_CODES:
                    st = form.get(f"day_status_{wd}", "available")
                    if st == "preferred":
                        pref_days.append(wd)
                    elif st == "unavailable":
                        unavail_days.append(wd)
                    raw_m = (form.get(f"max_min_{wd}") or "").strip()
                    if raw_m.isdigit():
                        new_caps[wd] = max(15, min(180, int(raw_m)))
                if len(unavail_days) >= 7:
                    unavail_days.pop()
                athlete.preferences.preferred_days = pref_days
                athlete.preferences.unavailable_weekdays = unavail_days
                athlete.preferences.max_minutes_by_day = new_caps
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
            athlete.preferences.long_run_day = raw_lr_day if raw_lr_day in WEEKDAY_CODES else ""
            athlete.preferences.injury_sensitivity = form.get(
                "injury_sensitivity", athlete.preferences.injury_sensitivity
            )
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

            rd_str = (form.get("race_date") or "").strip()
            race_name = (form.get("race_name") or "").strip()
            athlete.preferences.goal = Goal(
                goal_type=form.get("goal_type", "general_fitness"),
                race_date=date.fromisoformat(rd_str) if rd_str else None,
                race_name=race_name,
            )
            svc.db.upsert_athlete(athlete)
            svc.recalculate_plan(aid, fetch_weather=False, sync_external_calendar=False)
        return see_other(f"/?athlete={aid}&tab=plan&msg=Weekrooster+en+wensen+opgeslagen;+schema+direct+bijgewerkt!")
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
            f"/?athlete={aid}&tab=plan&msg=3-weekse+eenmalige+agenda+opgeslagen+({changed}+uitzonderingen);+schema+herberekend!"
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
        svc.db.clear_user_overrides(aid, today, end_d)
        athlete = svc.db.get_athlete(aid)
        if athlete:
            cur_d = today
            while cur_d <= end_d:
                athlete.preferences.external_sport.date_overrides.pop(cur_d.isoformat(), None)
                cur_d += timedelta(days=1)
            svc.db.upsert_athlete(athlete)
        svc.recalculate_plan(aid, fetch_weather=False, sync_external_calendar=False)
        return see_other(f"/?athlete={aid}&tab=schedule&msg=Alle+eenmalige+wijzigingen+gewist;+standaard+weekrooster+hersteld.")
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


@plan_bp.post("/actions/day_quick_edit")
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
                run_st = (form.get("run_setting") or "default").strip()
                raw_m = (form.get("max_minutes") or "").strip()
                max_m = max(15, min(180, int(raw_m))) if raw_m.isdigit() else None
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

                want_joint = "joint_run" in form and run_st != "blocked" and match_st not in ("45", "90")
                cur_joint_partner = svc.db.get_joint_partner_for_date(aid, td)
                other_athletes = [a for a in svc.db.list_athletes(active_only=True) if a.athlete_id != aid]
                partner_obj = other_athletes[0] if other_athletes else None

                if match_st in ("45", "90") and run_st == "preferred":
                    run_st = "default"
                if want_joint and partner_obj is not None:
                    if max_m is not None or req_wt is not None:
                        svc.db.upsert_day_override(
                            DayOverride(
                                override_date=td,
                                athlete_id=aid,
                                blocked=False,
                                preferred=True,
                                max_minutes=max_m,
                                requested_workout_type=req_wt,
                                reason=f"Samenlopen met {partner_obj.name}",
                                source="joint",
                            )
                        )
                    svc.set_joint_run_day(aid, partner_obj.athlete_id, td, enabled=True)
                    flash = f"Samenloopdag met {partner_obj.name} op {td.strftime('%d-%m')} ingesteld; beide schema's gesynchroniseerd!"
                    return see_other(f"/?athlete={aid}&tab={ret_tab}&msg={quote_plus(flash)}")
                if cur_joint_partner and not want_joint:
                    svc.set_joint_run_day(aid, cur_joint_partner, td, enabled=False)

                if run_st == "default" and max_m is None and req_wt is None:
                    svc.db.delete_day_override(aid, td)
                else:
                    svc.db.upsert_day_override(
                        DayOverride(
                            override_date=td,
                            athlete_id=aid,
                            blocked=(run_st == "blocked"),
                            preferred=(run_st == "preferred"),
                            max_minutes=max_m,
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
                    flash = f"Samenloopdag en uitzonderingen op {td.strftime('%d-%m')} hersteld naar standaard!"
                    return see_other(f"/?athlete={aid}&tab={ret_tab}&msg={quote_plus(flash)}")
                flash = f"Uitzonderingen op {td.strftime('%d-%m')} hersteld naar standaard!"
            svc.recalculate_plan(aid, fetch_weather=False, sync_external_calendar=False)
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
        get_service().log_readiness(
            athlete_id=aid,
            energy=int(form.get("energy", "4")),
            soreness=int(form.get("soreness", "0")),
            sleep_quality=int(form.get("sleep_quality", "4")),
            sick=("sick" in form),
            note=(form.get("note") or ""),
        )
        return see_other(f"/?athlete={aid}&tab=plan&msg=Readiness+verwerkt+en+schema+aangepast.")
    except Exception as exc:
        log.warning("Action /actions/readiness failed for %s: %s", aid, exc)
        return see_other(f"/?athlete={aid}&tab={tab}&msg=Er+ging+iets+mis+bij+het+opslaan.+Probeer+het+opnieuw.")
