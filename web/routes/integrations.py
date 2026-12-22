"""Integrations, settings, Strava archive upload, Garmin & audit form actions."""

from __future__ import annotations

import logging
from urllib.parse import quote_plus

import requests
from flask import Blueprint, Response, request

from config import get_settings, save_env_values
from engine.audit import run_full_audit
from integrations.garmin import GarminError
from integrations.strava import StravaClient
from integrations.strava_archive import import_strava_upload
from integrations.watch_providers import WATCH_PLATFORMS
from integrations.weather import resolve_location
from web.state import (
    can_access_athlete,
    current_user,
    get_service,
    get_state,
    resolve_form_athlete,
    see_other,
)

log = logging.getLogger("runcoach.web.integrations")
integrations_bp = Blueprint("integrations", __name__)


def _auth_action():
    user = current_user()
    if not user:
        return None, "", "settings", see_other("/login")
    aid, tab, err = resolve_form_athlete(user)
    return user, aid, tab, err


@integrations_bp.post("/actions/import_strava_archive")
def import_strava_archive():
    user = current_user()
    if not user:
        return see_other("/login")
    aid = (request.form.get("athlete_id") or user["athlete_id"]).strip()
    if not can_access_athlete(user, aid):
        return Response("Forbidden", status=403, mimetype="text/plain")
    up = request.files.get("archive_file")
    if not up or not up.filename:
        return see_other(f"/?athlete={aid}&tab=recovery&msg=Geen+bestand+geselecteerd.")
    file_bytes = up.read()
    if not file_bytes or len(file_bytes) > 50 * 1024 * 1024:
        return see_other(
            "/?tab=recovery&msg=Bestand+is+leeg+of+groter+dan+50+MB+(tip:+upload+alleen+activities.csv+uit+de+zip)."
        )
    svc = get_service()
    try:
        athlete = svc.db.get_athlete(aid)
        if not athlete:
            raise ValueError("Onbekende atleet")
        inserted, total = import_strava_upload(svc.db, athlete, up.filename, file_bytes)
        svc.recalculate_plan(aid, fetch_weather=True, sync_external_calendar=False, push_to_watch=False)
        return see_other(
            f"/?athlete={aid}&tab=plan&msg=Strava-archief+geïmporteerd:+{inserted}+nieuwe+runs+({total}+totaal)!+Schema+en+zones+zijn+gekalibreerd."
        )
    except Exception as exc:
        log.warning("Strava archive import failed for %s: %s", aid, exc)
        return see_other(f"/?athlete={aid}&tab=recovery&msg={quote_plus('Import fout: ' + str(exc))}")


@integrations_bp.post("/actions/strava_app")
def strava_app():
    user, aid, _tab, err = _auth_action()
    if err is not None:
        return err
    if not user["is_admin"]:
        return Response("Forbidden", status=403, mimetype="text/plain")
    svc = get_service()
    state = get_state()
    cid = (request.form.get("strava_client_id") or "").strip()
    csec = (request.form.get("strava_client_secret") or "").strip() or svc.settings.strava_client_secret
    if not cid or not csec:
        return see_other(f"/?athlete={aid}&tab=settings&msg=Vul+zowel+Client+ID+als+Client+Secret+in.")
    save_env_values({"STRAVA_CLIENT_ID": cid, "STRAVA_CLIENT_SECRET": csec})
    with state.state_lock:
        svc.settings = get_settings()
        svc.strava = StravaClient(svc.db, svc.settings)
    return see_other(f"/?athlete={aid}&tab=settings&msg=Strava+API+opgeslagen!+Klik+nu+op+Koppel+Strava.")


@integrations_bp.post("/actions/run_audit")
def run_audit():
    user, aid, _tab, err = _auth_action()
    if err is not None:
        return err
    if not user["is_admin"]:
        return Response("Forbidden", status=403, mimetype="text/plain")
    rep = run_full_audit(get_service(), include_ai=False, notify_max=False)
    st = "waarschuwingen+gevonden" if rep["has_issues"] else "alle+checks+groen!"
    return see_other(f"/?athlete={aid}&tab=settings&msg=Algoritme-audit+voltooid:+{st}")


@integrations_bp.post("/actions/weather_location")
def weather_location():
    _user, aid, _tab, err = _auth_action()
    if err is not None:
        return err
    svc = get_service()
    place = (request.form.get("weather_place") or "").strip()[:120]
    athlete = svc.db.get_athlete(aid)
    if not athlete or not place:
        return see_other(f"/?athlete={aid}&tab=settings&msg=Vul+een+woonplaats+of+co%C3%B6rdinaten+in.")
    try:
        found = resolve_location(place)
    except Exception:
        return see_other(f"/?athlete={aid}&tab=settings&msg=Weerdienst+niet+bereikbaar.+Probeer+het+later+opnieuw.")
    if not found:
        return see_other(
            f"/?athlete={aid}&tab=settings&msg=Locatie+%27{quote_plus(place)}%27+niet+gevonden.+Probeer+bijv.+%27Amsterdam%2C+NL%27."
        )
    athlete.weather_lat, athlete.weather_lon, athlete.weather_location = found
    svc.db.upsert_athlete(athlete)
    svc.recalculate_plan(aid, fetch_weather=True, sync_external_calendar=False)
    return see_other(
        f"/?athlete={aid}&tab=settings&msg=Weerlocatie+ingesteld+op+{quote_plus(found[2])}+en+schema+herberekend."
    )


@integrations_bp.post("/actions/watch_profile")
def watch_profile():
    _user, aid, _tab, err = _auth_action()
    if err is not None:
        return err
    svc = get_service()
    athlete = svc.db.get_athlete(aid)
    platform = request.form.get("watch_platform") or ""
    if athlete and platform in WATCH_PLATFORMS:
        athlete.watch_platform = platform
        model = (request.form.get("watch_model") or "").strip()[:60]
        athlete.watch_model = model or WATCH_PLATFORMS[platform]
        svc.db.upsert_athlete(athlete)
        return see_other(f"/?athlete={aid}&tab=settings&msg=Horloge+opgeslagen.")
    return see_other(f"/?athlete={aid}&tab=settings&msg=Onbekend+horloge-platform.")


@integrations_bp.post("/actions/garmin_key")
def garmin_key():
    _user, aid, _tab, err = _auth_action()
    if err is not None:
        return err
    svc = get_service()
    athlete = svc.db.get_athlete(aid)
    op = request.form.get("op") or "save"
    if not athlete:
        return see_other(f"/?athlete={aid}&tab=settings")
    if op == "remove":
        athlete.garmin_api_key = ""
        svc.db.upsert_athlete(athlete)
        return see_other(f"/?athlete={aid}&tab=settings&msg=Garmin+API-key+verwijderd.")
    new_key = (request.form.get("garmin_api_key") or "").strip()
    if new_key:
        athlete.garmin_api_key = new_key[:512]
    if not athlete.garmin_api_key:
        return see_other(f"/?athlete={aid}&tab=settings&msg=Plak+eerst+je+Garmin+Personal+API+key.")
    try:
        info = svc.garmin.test_read(athlete)
    except (GarminError, requests.RequestException) as exc:
        msg = str(exc) if isinstance(exc, GarminError) else "Garmin niet bereikbaar of key ongeldig."
        return see_other(f"/?athlete={aid}&tab=settings&msg={quote_plus(msg)}")
    svc.db.upsert_athlete(athlete)
    svc.db.log_sync("garmin", "ok", f"API-key gekoppeld: {info}", aid)
    res = svc.sync_athlete(aid)
    msg = f"Garmin gekoppeld ({info}). {len(res['new_activities'])} nieuwe activiteiten ingeladen."
    return see_other(f"/?athlete={aid}&tab=settings&msg={quote_plus(msg)}")


@integrations_bp.post("/actions/garmin_push")
def garmin_push():
    _user, aid, _tab, err = _auth_action()
    if err is not None:
        return err
    svc = get_service()
    op = request.form.get("op") or ""
    athlete = svc.db.get_athlete(aid)
    if not athlete:
        return see_other(f"/?athlete={aid}&tab=settings")
    if op == "logout":
        svc.garmin.disconnect_push(aid)
        return see_other(f"/?athlete={aid}&tab=settings&msg=Garmin+workout-push+ontkoppeld.")
    try:
        if op == "login":
            email = (request.form.get("garmin_email") or "").strip()
            password = request.form.get("garmin_password") or ""
            if not email or not password:
                return see_other(f"/?athlete={aid}&tab=settings&msg=Vul+je+Garmin+e-mail+en+wachtwoord+in.")
            status = svc.garmin.connect_push(athlete, email, password)
            del password
            if status == "needs_mfa":
                return see_other(
                    f"/?athlete={aid}&tab=settings&msg=Garmin+stuurde+een+verificatiecode.+Vul+die+hieronder+in."
                )
        elif op == "mfa":
            svc.garmin.finish_mfa(athlete, request.form.get("garmin_mfa") or "")
        elif op == "push_now":
            if not svc.garmin.push_configured(athlete):
                return see_other(f"/?athlete={aid}&tab=settings&msg=Log+eerst+in+bij+Garmin+om+trainingen+te+sturen.")
        else:
            return Response("Unknown op", status=400, mimetype="text/plain")
    except Exception as exc:
        log.warning("Garmin %s failed for %s: %s", op, aid, type(exc).__name__)
        name = type(exc).__name__
        hint = (
            "Inloggen+bij+Garmin+mislukt+(e-mail%2Fwachtwoord+of+code+onjuist)."
            if "Authentication" in name or "MFA" in name.upper()
            else "Garmin+weigert+de+login+tijdelijk+(te+veel+pogingen%3F).+Probeer+het+over+een+uur+opnieuw."
            if "TooManyRequests" in name or "429" in str(exc)
            else quote_plus(f"Garmin-koppeling mislukt: {str(exc)[:160]}")
        )
        return see_other(f"/?athlete={aid}&tab=settings&msg={hint}")

    svc.recalculate_plan(aid, fetch_weather=True, sync_external_calendar=False)
    last = svc.db.last_sync_log(aid, "watch_push") or {}
    lead = "Verstuurd." if op == "push_now" else "Garmin gekoppeld."
    provider = svc.watch.push_provider(athlete)
    if last.get("status") == "error":
        msg = f"{lead} Pushen mislukte: {str(last.get('message') or '')[:160]}"
    elif athlete.shadow_mode:
        msg = f"{lead} Shadow-modus staat aan: zet Live om trainingen naar je horloge te sturen."
    elif provider is None or provider.key != "garmin_connect":
        msg = f"{lead} Let op: je horloge-platform staat niet op Garmin, dus er wordt niet via Garmin Connect gepusht."
    else:
        msg = f"{lead} {str(last.get('message') or '')[:160]}"
    return see_other(f"/?athlete={aid}&tab=settings&msg={quote_plus(msg)}")


@integrations_bp.post("/actions/integrations")
def save_integrations():
    _user, aid, tab, err = _auth_action()
    if err is not None:
        return err
    svc = get_service()
    form = request.form
    try:
        athlete = svc.db.get_athlete(aid)
        if athlete:
            athlete.intervals_athlete_id = (form.get("intervals_athlete_id") or "").strip()
            new_icu_key = (form.get("intervals_api_key") or "").strip()
            if new_icu_key:
                athlete.intervals_api_key = new_icu_key
            athlete.external_calendar_ics_url = (form.get("external_calendar_ics_url") or "").strip()
            tg_id = (form.get("telegram_chat_id") or "").strip()
            athlete.telegram_chat_id = tg_id or None
            svc.db.upsert_athlete(athlete)
            if svc.intervals.is_configured(athlete):
                res = svc.sync_athlete(aid)
                n_new = len(res["new_activities"])
                return see_other(
                    f"/?athlete={aid}&tab=plan&msg=Intervals.icu+gekoppeld!+{n_new}+runs+ingeladen+en+schema+gekalibreerd."
                )
        return see_other(f"/?athlete={aid}&tab=settings&msg=Koppelingen+opgeslagen!")
    except Exception as exc:
        log.warning("Action /actions/integrations failed for %s: %s", aid, exc)
        return see_other(f"/?athlete={aid}&tab={tab}&msg=Er+ging+iets+mis+bij+het+opslaan.+Probeer+het+opnieuw.")
