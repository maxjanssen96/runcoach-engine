"""JSON API routes for Web Push, Coach Chat, Calendar AJAX, RPE, Check-ins & Exports."""

from __future__ import annotations

import json
import logging
import time
from datetime import date, timedelta

from flask import Blueprint, Response, request

from coach.guard import BLOCKED_REQUEST_REPLY, is_blocked_off_topic_request
from coach.service import CoachService
from integrations.garmin_export import workout_to_garmin_json
from integrations.intervals_icu import workout_to_intervals_description
from integrations.web_push import is_valid_push_endpoint
from web.state import can_access_athlete, current_user, get_service, get_state
from web.ui import build_calendar_window_json

log = logging.getLogger("runcoach.web.api")
api_bp = Blueprint("api", __name__)


def _json_response(payload: dict, status: int = 200, extra_headers: dict | None = None) -> Response:
    resp = Response(
        json.dumps(payload, default=str).encode("utf-8"),
        status=status,
        content_type="application/json; charset=utf-8",
    )
    for k, v in (extra_headers or {}).items():
        resp.headers[k] = v
    return resp


def _parse_json_post():
    user = current_user()
    if not user:
        return None, None, "", _json_response({"error": "unauthorized"}, 401)
    raw = request.get_data(as_text=True) or ""
    try:
        body = json.loads(raw) if raw.strip() else {}
    except Exception:
        return None, None, "", _json_response({"error": "invalid_json"}, 400)
    if not isinstance(body, dict):
        return None, None, "", _json_response({"error": "invalid_json"}, 400)
    aid = str(body.get("athlete_id") or user["athlete_id"]).strip()
    if not can_access_athlete(user, aid):
        return None, None, "", _json_response({"error": "forbidden"}, 403)
    return user, body, aid, None


# --- GET endpoints ---


@api_bp.get("/api/push/vapid-key")
def vapid_key():
    if not current_user():
        return _json_response({"error": "unauthorized"}, 401)
    wp = get_state().get_web_push()
    return _json_response({"publicKey": wp.public_key_b64url}, extra_headers={"Cache-Control": "no-store"})


@api_bp.get("/api/notifications/latest")
def latest_notification():
    user = current_user()
    if not user:
        return _json_response({"error": "unauthorized"}, 401)
    aid = request.args.get("athlete") or user["athlete_id"]
    if not can_access_athlete(user, aid):
        aid = user["athlete_id"]
    notifs = get_service().db.list_notifications(aid, limit=1)
    if notifs:
        n = notifs[0]
        payload = {"title": n["title"], "body": n["body"], "url": n["url"]}
    else:
        payload = {"title": "RunCoach", "body": "Nieuwe melding in RunCoach.", "url": "/?tab=notifications"}
    return _json_response(payload)


@api_bp.get("/api/athletes/<athlete_id>/calendar")
def athlete_calendar(athlete_id: str):
    user = current_user()
    if not user:
        return _json_response({"error": "unauthorized"}, 401)
    if not can_access_athlete(user, athlete_id):
        return _json_response({"error": "forbidden"}, 403)
    today_d = date.today()
    start_str = request.args.get("start") or ""
    sel_str = request.args.get("selected") or ""
    weeks_str = request.args.get("weeks") or "2"
    try:
        req_start = date.fromisoformat(start_str) if start_str else (today_d - timedelta(days=today_d.weekday()))
    except ValueError:
        req_start = today_d - timedelta(days=today_d.weekday())
    try:
        req_sel = date.fromisoformat(sel_str) if sel_str else None
    except ValueError:
        req_sel = None
    try:
        num_weeks = max(1, min(3, int(weeks_str)))
    except ValueError:
        num_weeks = 2
    payload = build_calendar_window_json(
        get_service(), athlete_id, window_start=req_start, num_weeks=num_weeks, selected_date=req_sel
    )
    if payload is None:
        return _json_response({"error": "not_found"}, 404)
    return _json_response(payload)


@api_bp.get("/api/athletes/<athlete_id>/plan")
def athlete_plan(athlete_id: str):
    user = current_user()
    if not user:
        return _json_response({"error": "unauthorized"}, 401)
    if not can_access_athlete(user, athlete_id):
        return _json_response({"error": "forbidden"}, 403)
    svc = get_service()
    athlete = svc.db.get_athlete(athlete_id)
    if not athlete:
        return _json_response({"error": "not_found"}, 404)
    workouts = svc.db.list_planned_workouts(athlete_id, start_date=date.today())
    snap = svc.get_snapshot(athlete_id)
    payload = {
        "athlete": athlete.athlete_id,
        "vdot": athlete.vdot,
        "snapshot": snap.__dict__,
        "workouts": [w.to_dict() for w in workouts],
    }
    return Response(
        json.dumps(payload, default=str, indent=2).encode("utf-8"),
        status=200,
        mimetype="application/json",
    )


@api_bp.get("/api/athletes/<athlete_id>/workouts/<date_str>/<fmt>")
def athlete_workout_export(athlete_id: str, date_str: str, fmt: str):
    user = current_user()
    if not user:
        return _json_response({"error": "unauthorized"}, 401)
    if not can_access_athlete(user, athlete_id):
        return _json_response({"error": "forbidden"}, 403)
    svc = get_service()
    try:
        w = svc.db.get_workout_for_date(athlete_id, date.fromisoformat(date_str))
    except ValueError:
        w = None
    if not w:
        return Response("Workout not found", status=404, mimetype="text/plain")
    if fmt == "garmin.json":
        return Response(
            json.dumps(workout_to_garmin_json(w), indent=2).encode("utf-8"),
            status=200,
            mimetype="application/json",
        )
    if fmt == "intervals.txt":
        return Response(
            workout_to_intervals_description(w).encode("utf-8"),
            status=200,
            content_type="text/plain; charset=utf-8",
        )
    return Response("Not found", status=404, mimetype="text/plain")


# --- POST endpoints ---


@api_bp.post("/api/push/subscribe")
def push_subscribe():
    _user, body, aid, err = _parse_json_post()
    if err is not None:
        return err
    sub = body.get("subscription") or {}
    endpoint = str(sub.get("endpoint") or "").strip()
    keys = sub.get("keys") or {}
    if not endpoint or not is_valid_push_endpoint(endpoint):
        return _json_response({"error": "invalid_endpoint"}, 400)
    svc = get_service()
    ua = request.headers.get("User-Agent", "")
    svc.db.upsert_push_subscription(
        aid, endpoint, str(keys.get("p256dh") or ""), str(keys.get("auth") or ""), ua
    )
    cnt = len(svc.db.list_push_subscriptions(aid))
    return _json_response({"ok": True, "subscriptions": cnt})


@api_bp.post("/api/push/test")
def push_test():
    _user, _body, aid, err = _parse_json_post()
    if err is not None:
        return err
    svc = get_service()
    ath = svc.db.get_athlete(aid)
    name = ath.name if ath else aid
    wp = get_state().get_web_push()
    res = wp.send_to_athlete(
        aid,
        title=f"RunCoach Test · {name}",
        body="Pushmeldingen werken op dit apparaat! Tik om de Coach-chat te openen.",
        kind="test",
        url=f"/?athlete={aid}&tab=notifications",
    )
    return _json_response({"ok": True, **res})


@api_bp.post("/api/notifications/read")
def notifications_read():
    _user, _body, aid, err = _parse_json_post()
    if err is not None:
        return err
    get_service().db.mark_notifications_read(aid)
    return _json_response({"ok": True})


@api_bp.post("/api/activities/rpe")
def api_activity_rpe():
    _user, body, aid, err = _parse_json_post()
    if err is not None:
        return err
    act_id = str(body.get("activity_id") or "").strip()
    try:
        rpe_val = max(1, min(10, int(body.get("rpe", 5))))
    except (TypeError, ValueError):
        return _json_response({"error": "invalid_rpe"}, 400)
    tag = str(body.get("tag") or "").strip().lower()
    if not act_id:
        return _json_response({"error": "missing_activity_id"}, 400)
    svc = get_service()
    svc.log_activity_rpe(aid, act_id, rpe_val)
    if tag in ("kuit", "knie", "pijntje") or rpe_val >= 8:
        sore = 2 if tag in ("kuit", "knie", "pijntje") else 1
        svc.log_readiness(
            aid,
            energy=3 if rpe_val < 9 else 2,
            soreness=sore,
            sleep_quality=3,
            note=f"Post-run feedback: RPE {rpe_val}/10" + (f" ({tag})" if tag else ""),
        )
    return _json_response({"ok": True, "rpe": rpe_val, "tag": tag})


@api_bp.post("/api/external-sport/checkin")
def external_sport_checkin():
    _user, body, aid, err = _parse_json_post()
    if err is not None:
        return err
    raw_date = str(body.get("match_date") or "").strip()
    try:
        m_date = date.fromisoformat(raw_date)
        m_mins = max(0, min(150, int(body.get("minutes", 90))))
        m_scale = max(0.65, min(1.35, float(body.get("intensity_scale", 1.0))))
    except (TypeError, ValueError):
        return _json_response({"error": "invalid_params"}, 400)
    get_service().log_football_match_checkin(aid, m_date, m_mins, m_scale)
    return _json_response({"ok": True, "minutes": m_mins, "intensity_scale": m_scale})


@api_bp.post("/api/coach/clear")
def coach_clear():
    _user, _body, aid, err = _parse_json_post()
    if err is not None:
        return err
    svc = get_service()
    svc.db.clear_coach_messages(aid)
    ath_c = svc.db.get_athlete(aid)
    if ath_c and ath_c.telegram_conversation_id:
        ath_c.telegram_conversation_id = None
        svc.db.upsert_athlete(ath_c)
    return _json_response({"ok": True})


@api_bp.post("/api/coach/chat")
def coach_chat():
    _user, body, aid, err = _parse_json_post()
    if err is not None:
        return err
    msg_text = str(body.get("message") or "").strip()
    if not msg_text:
        return _json_response({"error": "empty_message"}, 400)
    if len(msg_text) > 1000:
        return _json_response({"error": "message_too_long"}, 400)

    state = get_state()
    now_ts = time.time()
    with state.state_lock:
        hist = [t for t in state.chat_rate_limits[aid] if now_ts - t < 60.0]
        if len(hist) >= 10:
            state.chat_rate_limits[aid] = hist
            return _json_response({"error": "rate_limited"}, 429)
        hist.append(now_ts)
        state.chat_rate_limits[aid] = hist

    svc = get_service()
    svc.db.add_coach_message(aid, "user", msg_text)
    try:
        if is_blocked_off_topic_request(msg_text):
            reply_text = BLOCKED_REQUEST_REPLY
        else:
            athlete = svc.db.get_athlete(aid)
            if not athlete:
                return _json_response({"error": "not_found"}, 404)
            coach = CoachService(svc, svc.settings)
            reply_text = coach.handle_message(athlete, msg_text, use_agy=svc.settings.agy_enabled).text
    except Exception as exc:
        log.warning("Coach chat error for %s: %s", aid, exc)
        reply_text = "Sorry, er ging iets mis bij het verwerken van je vraag. Probeer het zo opnieuw."

    svc.db.add_coach_message(aid, "coach", reply_text)
    return _json_response({"ok": True, "reply": reply_text})
