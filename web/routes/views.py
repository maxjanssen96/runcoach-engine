"""Core page, static asset, health, ICS calendar and Strava OAuth routes."""

from __future__ import annotations

import hmac
import logging
import secrets
import time
from datetime import date, timedelta

from flask import Blueprint, Response, request

from integrations.calendar_ics import generate_ics_feed
from web.state import (
    STATIC_DIR,
    STATIC_FILES,
    can_access_athlete,
    current_user,
    get_service,
    get_state,
    see_other,
)
from web.ui import render_dashboard

log = logging.getLogger("runcoach.web.views")
views_bp = Blueprint("views", __name__)


def _serve_static_file(rel: str, cache_control: str = "public, max-age=3600", extra_headers: dict | None = None):
    ctype = STATIC_FILES.get(rel)
    target = (STATIC_DIR / rel) if ctype else None
    if not ctype or not target or not target.is_file():
        return Response("Not found", status=404, mimetype="text/plain")
    resp = Response(target.read_bytes(), status=200, content_type=ctype)
    resp.headers["Cache-Control"] = cache_control
    for k, v in (extra_headers or {}).items():
        resp.headers[k] = v
    return resp


@views_bp.get("/health")
def health():
    return Response(b'{"status":"ok"}', status=200, mimetype="application/json")


@views_bp.get("/sw.js")
def service_worker():
    return _serve_static_file(
        "sw.js",
        cache_control="no-cache",
        extra_headers={"Service-Worker-Allowed": "/"},
    )


@views_bp.get("/static/<path:filename>")
def static_file(filename: str):
    return _serve_static_file(filename)


@views_bp.get("/apple-touch-icon.png")
@views_bp.get("/apple-touch-icon-precomposed.png")
@views_bp.get("/favicon.ico")
def app_icon_aliases():
    return _serve_static_file("apple-touch-icon.jpg")


@views_bp.get("/calendar/<athlete_id>/<token>.ics")
def calendar_ics(athlete_id: str, token: str):
    svc = get_service()
    athlete = svc.db.get_athlete(athlete_id)
    if athlete and hmac.compare_digest(athlete.ics_token or "", token):
        workouts = svc.db.list_planned_workouts(
            athlete_id,
            start_date=date.today() - timedelta(days=7),
            end_date=date.today() + timedelta(days=28),
        )
        ics = generate_ics_feed(athlete, workouts, svc.settings.timezone)
        return Response(ics.encode("utf-8"), status=200, content_type="text/calendar; charset=utf-8")
    return Response("Not found", status=404, mimetype="text/plain")


@views_bp.get("/")
def dashboard():
    user = current_user()
    if not user:
        return see_other("/login")
    svc = get_service()
    requested_aid = request.args.get("athlete") or user["athlete_id"]
    aid = requested_aid if can_access_athlete(user, requested_aid) else user["athlete_id"]
    msg = request.args.get("msg") or ""
    tab = request.args.get("tab") or "plan"
    page = render_dashboard(svc, aid, session_user=user, flash_msg=msg, active_tab=tab)
    resp = Response(page.encode("utf-8"), status=200, content_type="text/html; charset=utf-8")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@views_bp.get("/auth/strava/callback")
def strava_callback():
    user = current_user()
    if not user:
        return see_other("/login")
    svc = get_service()
    state = get_state()

    code = request.args.get("code") or ""
    raw_state = request.args.get("state") or ""
    now_ts = time.time()
    aid = ""
    with state.state_lock:
        for k_st in [k for k, (_, exp) in state.oauth_states.items() if exp < now_ts]:
            state.oauth_states.pop(k_st, None)
        entry = state.oauth_states.pop(raw_state, None)
        if entry and entry[1] >= now_ts:
            aid = entry[0]
    if not aid or not can_access_athlete(user, aid):
        return Response("Invalid OAuth state", status=403, mimetype="text/plain")
    if not code:
        return see_other(f"/?athlete={aid}&tab=settings&msg=Strava+autorisatie+geannuleerd")
    try:
        svc.strava.exchange_code(aid, code)
        svc.sync_athlete(aid)
        return see_other(f"/?athlete={aid}&tab=settings&msg=Strava+gekoppeld+en+runs+gesynchroniseerd!")
    except Exception as exc:
        log.warning("Strava callback error for %s: %s", aid, exc)
        return see_other(f"/?athlete={aid}&tab=settings&msg=Strava+koppelen+mislukt.+Probeer+het+opnieuw.")


@views_bp.get("/auth/strava/<athlete_id>")
def strava_start(athlete_id: str):
    user = current_user()
    if not user:
        return see_other("/login")
    if not can_access_athlete(user, athlete_id):
        return Response("Forbidden", status=403, mimetype="text/plain")
    svc = get_service()
    state = get_state()
    if not svc.strava.configured:
        return see_other(
            f"/?athlete={athlete_id}&tab=settings&msg=Vul+eerst+STRAVA_CLIENT_ID+en+SECRET+in+de+env+config+in."
        )
    redirect_uri = f"{svc.settings.public_base_url}/auth/strava/callback"
    nonce = secrets.token_urlsafe(24)
    with state.state_lock:
        state.oauth_states[nonce] = (athlete_id, time.time() + 600)
    url = svc.strava.build_authorize_url(athlete_id, redirect_uri, state=nonce)
    return see_other(url)
