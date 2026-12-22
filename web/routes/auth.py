"""Authentication & account routes (/login, /logout, /actions/change_password)."""

from __future__ import annotations

import time

from flask import Blueprint, Response, request

from web.state import (
    SESSION_COOKIE,
    client_ip,
    current_user,
    get_service,
    get_session_token,
    get_state,
    is_https,
    resolve_form_athlete,
    see_other,
)
from web.ui import render_login_page

auth_bp = Blueprint("auth", __name__)


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    svc = get_service()
    state = get_state()

    if request.method == "GET":
        if current_user():
            return see_other("/")
        err = (request.args.get("err") or "").strip()
        return Response(render_login_page(err, settings=svc.settings), mimetype="text/html")

    ip = client_ip()
    now = time.time()
    with state.state_lock:
        if len(state.failed_logins) > 500:
            state.failed_logins.clear()
        recent_fails = [t for t in state.failed_logins[ip] if now - t < 600]
        state.failed_logins[ip] = recent_fails
        too_many = len(recent_fails) >= 10
    if too_many:
        return see_other("/login?err=Te+veel+mislukte+pogingen.+Wacht+10+minuten.")

    username = (request.form.get("username") or "").strip().lower()
    password = request.form.get("password") or ""
    user = svc.db.authenticate_user(username, password)
    if not user:
        with state.state_lock:
            state.failed_logins[ip].append(now)
        return see_other("/login?err=Ongeldige+gebruikersnaam+of+wachtwoord.")

    with state.state_lock:
        state.failed_logins[ip] = []
    sess_tok = svc.db.create_session(username, ttl_days=30)
    resp = see_other(f"/?athlete={user['athlete_id']}")
    resp.set_cookie(
        SESSION_COOKIE,
        sess_tok,
        max_age=30 * 86400,
        path="/",
        httponly=True,
        samesite="Lax",
        secure=is_https(),
    )
    return resp


@auth_bp.post("/logout")
def logout():
    svc = get_service()
    tok = get_session_token()
    svc.db.delete_session(tok)
    resp = see_other("/login")
    resp.set_cookie(
        SESSION_COOKIE,
        "",
        max_age=0,
        path="/",
        httponly=True,
        samesite="Lax",
        secure=is_https(),
    )
    return resp


@auth_bp.post("/actions/change_password")
def change_password():
    user = current_user()
    if not user:
        return see_other("/login")
    aid, _tab, err_resp = resolve_form_athlete(user)
    if err_resp is not None:
        return err_resp

    svc = get_service()
    cur_pw = request.form.get("current_password") or ""
    new_pw = request.form.get("new_password") or ""
    if len(new_pw) < 8:
        return see_other(f"/?athlete={aid}&tab=settings&msg=Nieuw+wachtwoord+moet+minimaal+8+tekens+zijn.")
    if not svc.db.authenticate_user(user["username"], cur_pw):
        return see_other(f"/?athlete={aid}&tab=settings&msg=Huidig+wachtwoord+klopt+niet.")
    svc.db.upsert_user(user["username"], user["athlete_id"], new_pw, is_admin=user["is_admin"])
    svc.db.delete_user_sessions(user["username"], except_token=get_session_token())
    return see_other(f"/?athlete={aid}&tab=settings&msg=Wachtwoord+succesvol+gewijzigd!")
