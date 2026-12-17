"""RunCoach web server (FastAPI) — wires the upstream web/ components to service + DB."""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from config import BASE_DIR, get_settings
from models import DayOverride, ReadinessCheckin, SportBreak, WEEKDAY_CODES
from service import RunCoachService

logging.basicConfig(level=os.environ.get("RUNCOACH_LOG_LEVEL", "INFO"))
log = logging.getLogger("runcoach.server")
logging.getLogger("httpx").setLevel(logging.WARNING)

settings = get_settings()
service = RunCoachService(settings)
service.ensure_bootstrap_admin()

SYNC_INTERVAL_MIN = int(os.environ.get("RUNCOACH_SYNC_INTERVAL_MIN", "60"))


async def _periodic_sync() -> None:
    loop = asyncio.get_running_loop()
    await asyncio.sleep(30)
    while True:
        try:
            await loop.run_in_executor(None, service.sync_all)
        except Exception as e:  # pragma: no cover
            log.warning("periodic sync crashed: %s", e)
        await asyncio.sleep(SYNC_INTERVAL_MIN * 60)


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(_periodic_sync()) if SYNC_INTERVAL_MIN > 0 else None
    yield
    if task:
        task.cancel()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.session_secret,
    session_cookie="runcoach_session",
    max_age=60 * 60 * 24 * 60,
    same_site="lax",
    https_only=settings.cookie_secure,
)


# ----------------------------------------------------------------- helpers
def _user(request: Request) -> dict[str, Any] | None:
    u = request.session.get("user")
    if not u:
        return None
    # refresh admin flag from DB (role changes take effect immediately)
    db_u = service.db.get_user(u["username"])
    if not db_u:
        return None
    return {"username": db_u["username"], "athlete_id": db_u["athlete_id"], "is_admin": bool(db_u["is_admin"])}


def _allowed(user: dict[str, Any], athlete_id: str) -> bool:
    return bool(user and (user["is_admin"] or user["athlete_id"] == athlete_id))


def _redirect(aid: str, tab: str = "plan", flash: str = "", request: Request | None = None) -> RedirectResponse:
    if request is not None and flash:
        request.session["flash"] = flash
    q = urlencode({"athlete": aid, "tab": tab or "plan"})
    return RedirectResponse(f"/?{q}", status_code=303)


def _d(v: Any) -> date | None:
    try:
        return date.fromisoformat(str(v)[:10]) if v else None
    except ValueError:
        return None


class Denied(Exception):
    pass


@app.exception_handler(Denied)
async def _denied(request: Request, exc: Denied):
    if request.url.path.startswith("/api/"):
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    return RedirectResponse("/login", status_code=303)


async def _form_ctx(request: Request) -> tuple[dict[str, Any], Any, str]:
    user = _user(request)
    form = await request.form()
    aid = str(form.get("athlete_id") or (user or {}).get("athlete_id") or "")
    if not user or not _allowed(user, aid):
        raise Denied()
    return user, form, aid


async def _json_ctx(request: Request) -> tuple[dict[str, Any], dict[str, Any], str]:
    user = _user(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    aid = str(body.get("athlete_id") or (user or {}).get("athlete_id") or "")
    if not user or not _allowed(user, aid):
        raise Denied()
    return user, body, aid


def _recalc(aid: str) -> None:
    service.recalculate_plan(aid, fetch_weather=True)
    partner = service.partner_of(aid)
    if partner:  # joint run changes affect the partner too
        joint = service.db.list_joint_run_days(date.today(), date.today() + timedelta(days=21))
        if any(aid in pair for pair in joint.values()):
            service.recalculate_plan(partner.athlete_id, fetch_weather=True)


# ----------------------------------------------------------------- auth
@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    from web.ui import render_login_page

    return render_login_page(request.session.pop("login_error", ""))


@app.post("/login")
async def login(request: Request):
    form = await request.form()
    u = service.db.authenticate(str(form.get("username", "")), str(form.get("password", "")))
    if not u:
        request.session["login_error"] = "Onjuiste gebruikersnaam of wachtwoord."
        return RedirectResponse("/login", status_code=303)
    request.session["user"] = {"username": u["username"]}
    return RedirectResponse("/", status_code=303)


@app.api_route("/logout", methods=["GET", "POST"])
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@app.get("/healthz")
def healthz():
    return {"ok": True, "athletes": len(service.db.list_athletes())}


# ----------------------------------------------------------------- pages
@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request, athlete: str = "", tab: str = "plan"):
    from web.ui import render_dashboard

    user = _user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    flash = request.session.pop("flash", "")
    return render_dashboard(service, athlete or user["athlete_id"], user, flash_msg=flash, active_tab=tab)


@app.get("/static/manifest.json")
def manifest():
    return JSONResponse({
        "name": "RunCoach", "short_name": "RunCoach", "start_url": "/", "display": "standalone",
        "background_color": "#ffffff", "theme_color": "#0f172a",
        "icons": [{"src": "/static/apple-touch-icon.jpg", "sizes": "180x180", "type": "image/jpeg"}],
    })


@app.get("/static/apple-touch-icon.jpg")
def touch_icon():
    p = BASE_DIR / "web" / "static" / "apple-touch-icon.jpg"
    if p.exists():
        return Response(p.read_bytes(), media_type="image/jpeg")
    svg = ("<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 180 180'><rect width='180' height='180' rx='36' fill='#0f172a'/>"
           "<text x='90' y='118' font-size='96' text-anchor='middle' fill='#fff' font-family='sans-serif'>R</text></svg>")
    return Response(svg, media_type="image/svg+xml")


SW_JS = """
self.addEventListener('push', (e) => {
  let d = {}; try { d = e.data.json(); } catch (_) { d = { title: 'RunCoach', body: e.data ? e.data.text() : '' }; }
  e.waitUntil(self.registration.showNotification(d.title || 'RunCoach', { body: d.body || '', data: { url: d.url || '/' } }));
});
self.addEventListener('notificationclick', (e) => {
  e.notification.close();
  e.waitUntil(clients.openWindow((e.notification.data && e.notification.data.url) || '/'));
});
"""


@app.get("/sw.js")
def sw():
    return Response(SW_JS, media_type="application/javascript", headers={"Service-Worker-Allowed": "/"})


@app.get("/api/athletes/{aid}/calendar")
def calendar_window(request: Request, aid: str, start: str = "", weeks: int = 2, selected: str = ""):
    from web.ui import build_calendar_window_json

    user = _user(request)
    if not user or not _allowed(user, aid):
        raise Denied()
    payload = build_calendar_window_json(service, aid, _d(start) or date.today(), weeks, _d(selected))
    if payload is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse(payload)


@app.get("/api/athletes/{aid}/workouts/{d}/intervals.txt")
def workout_export(request: Request, aid: str, d: str):
    from engine.workouts import format_workout_human

    user = _user(request)
    if not user or not _allowed(user, aid):
        raise Denied()
    w = service.db.get_planned_workout_on(aid, _d(d))
    if not w:
        return PlainTextResponse("Geen training op deze dag.", status_code=404)
    return PlainTextResponse(format_workout_human(w))


@app.get("/calendar/{aid}/{token}.ics")
def ics_feed(aid: str, token: str):
    from engine.workouts import format_workout_human

    a = service.db.get_athlete(aid)
    if not a or not a.ics_token or not secrets.compare_digest(a.ics_token, token):
        return PlainTextResponse("not found", status_code=404)
    today = date.today()
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//RunCoach//NL", "X-WR-CALNAME:RunCoach " + a.name]
    stamp = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
    for w in service.db.list_planned_workouts(aid, today - timedelta(days=14), today + timedelta(days=28)):
        hour = a.preferences.weekend_workout_hour if w.scheduled_date.weekday() >= 5 else a.preferences.preferred_workout_hour
        start = datetime.combine(w.scheduled_date, datetime.min.time()).replace(hour=hour)
        end = start + timedelta(seconds=max(900, w.total_duration_sec))
        desc = format_workout_human(w).replace("\\", "\\\\").replace("\n", "\\n").replace(",", "\\,").replace(";", "\\;")
        lines += [
            "BEGIN:VEVENT", f"UID:{w.workout_id}@runcoach", f"DTSTAMP:{stamp}",
            f"DTSTART;TZID=Europe/Amsterdam:{start:%Y%m%dT%H%M%S}", f"DTEND;TZID=Europe/Amsterdam:{end:%Y%m%dT%H%M%S}",
            f"SUMMARY:{w.title}", f"DESCRIPTION:{desc}", "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return Response("\r\n".join(lines) + "\r\n", media_type="text/calendar")


# ----------------------------------------------------------------- Strava OAuth
@app.get("/auth/strava/callback")
def strava_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    user = _user(request)
    expected = request.session.pop("strava_state", None)
    if not user or not expected or state != expected.get("state"):
        return RedirectResponse("/", status_code=303)
    aid = expected["aid"]
    if error or not code:
        return _redirect(aid, "settings", "Strava-koppeling geannuleerd.", request)
    try:
        service.strava.exchange_code(aid, code)
        st = service.sync_athlete(aid)
        service.recalculate_plan(aid)
        msg = f"Strava gekoppeld · {st['activities']} activiteiten geïmporteerd."
    except Exception as e:
        msg = f"Strava-koppeling mislukt: {e}"
    return _redirect(aid, "settings", msg, request)


@app.get("/auth/strava/{aid}")
def strava_start(request: Request, aid: str):
    user = _user(request)
    if not user or not _allowed(user, aid) or not service.strava.configured:
        return RedirectResponse("/", status_code=303)
    state = secrets.token_urlsafe(16)
    request.session["strava_state"] = {"state": state, "aid": aid}
    return RedirectResponse(service.strava.authorize_url(aid, state), status_code=303)


# ----------------------------------------------------------------- form actions
@app.post("/actions/sync")
async def act_sync(request: Request):
    _, form, aid = await _form_ctx(request)
    try:
        st = await asyncio.to_thread(service.sync_athlete, aid)
        await asyncio.to_thread(_recalc, aid)
        msg = f"Gesynchroniseerd: {st['activities']} activiteiten, {st['wellness']} wellness-dagen. Schema herberekend."
    except Exception as e:
        msg = f"Synchronisatie mislukt: {e}"
    return _redirect(aid, str(form.get("return_tab") or "plan"), msg, request)


@app.post("/actions/recalc")
async def act_recalc(request: Request):
    _, form, aid = await _form_ctx(request)
    await asyncio.to_thread(_recalc, aid)
    return _redirect(aid, str(form.get("return_tab") or "plan"), "Schema herberekend.", request)


@app.post("/actions/toggle_shadow")
async def act_shadow(request: Request):
    _, form, aid = await _form_ctx(request)
    a = service.db.get_athlete(aid)
    a.shadow_mode = not a.shadow_mode
    service.db.upsert_athlete(a)
    return _redirect(aid, "plan", f"Schaduwmodus {'aan' if a.shadow_mode else 'uit'}.", request)


def _ov(aid: str, d: date) -> DayOverride:
    return service.db.list_day_overrides(aid, d, d).get(d) or DayOverride(override_date=d, athlete_id=aid)


@app.post("/actions/day_quick_edit")
async def act_day_edit(request: Request):
    _, form, aid = await _form_ctx(request)
    d = _d(form.get("target_date"))
    tab = str(form.get("return_tab") or "plan")
    if not d:
        return _redirect(aid, tab, "Ongeldige datum.", request)
    op = str(form.get("day_op") or "")
    a = service.db.get_athlete(aid)
    ext = a.preferences.external_sport
    if op == "day_reset":
        service.db.delete_day_override(aid, d)
        service.db.delete_joint_run_day(d)
        ext.date_overrides.pop(d.isoformat(), None)
        ext.intensity_overrides.pop(d.isoformat(), None)
        service.db.upsert_athlete(a)
        msg = "Dag hersteld naar standaard."
    else:
        ov = _ov(aid, d)
        rs = str(form.get("run_setting") or "default")
        ov.blocked, ov.preferred = rs == "blocked", rs == "preferred"
        mm = str(form.get("max_minutes") or "").strip()
        if "max_minutes" in form:
            ov.max_minutes = int(mm) if mm.isdigit() else None
        if "workout_focus" in form:
            wf = str(form.get("workout_focus") or "auto")
            ov.requested_workout_type = None if wf == "auto" else wf
        ov.source = "user"
        if not (ov.blocked or ov.preferred or ov.max_minutes or ov.requested_workout_type):
            service.db.delete_day_override(aid, d)
        else:
            service.db.upsert_day_override(ov)
        ms = form.get("match_setting")
        if ms is not None:
            if ms == "auto":
                ext.date_overrides.pop(d.isoformat(), None)
            elif str(ms).isdigit():
                ext.date_overrides[d.isoformat()] = int(ms)
            service.db.upsert_athlete(a)
        partner = service.partner_of(aid)
        if form.get("joint_run") == "1" and partner and not ov.blocked:
            service.db.set_joint_run_day(d, aid, partner.athlete_id)
        elif ov.blocked:
            service.db.delete_joint_run_day(d)
        msg = "Dag opgeslagen & schema herberekend."
    await asyncio.to_thread(_recalc, aid)
    return _redirect(aid, tab, msg, request)


@app.post("/actions/move")
async def act_move(request: Request):
    _, form, aid = await _form_ctx(request)
    d = _d(form.get("from_date"))
    delta = int(form.get("delta_days") or 1)
    if d:
        ov = _ov(aid, d)
        ov.blocked, ov.preferred, ov.reason = True, False, "verplaatst"
        service.db.upsert_day_override(ov)
        nd = d + timedelta(days=delta)
        nov = _ov(aid, nd)
        nov.blocked, nov.preferred = False, True
        service.db.upsert_day_override(nov)
        await asyncio.to_thread(_recalc, aid)
    return _redirect(aid, "plan", "Training verplaatst.", request)


@app.post("/actions/easier")
async def act_easier(request: Request):
    _, form, aid = await _form_ctx(request)
    d = _d(form.get("target_date"))
    if d:
        ov = _ov(aid, d)
        ov.requested_workout_type, ov.blocked = "FILTER:EASY_ONLY", False
        service.db.upsert_day_override(ov)
        await asyncio.to_thread(_recalc, aid)
    return _redirect(aid, "plan", "Training lichter gemaakt.", request)


@app.post("/actions/shorter")
async def act_shorter(request: Request):
    _, form, aid = await _form_ctx(request)
    d = _d(form.get("target_date"))
    if d:
        ov = _ov(aid, d)
        ov.max_minutes, ov.blocked = int(form.get("minutes") or 30), False
        service.db.upsert_day_override(ov)
        await asyncio.to_thread(_recalc, aid)
    return _redirect(aid, "plan", "Training ingekort.", request)


@app.post("/actions/clear_overrides")
async def act_clear(request: Request):
    _, form, aid = await _form_ctx(request)
    service.db.clear_day_overrides(aid, date.today())
    await asyncio.to_thread(_recalc, aid)
    return _redirect(aid, "schedule", "Alle uitzonderingen gewist.", request)


def _int(v: Any, default: int) -> int:
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return default


@app.post("/actions/preferences")
async def act_prefs(request: Request):
    _, form, aid = await _form_ctx(request)
    a = service.db.get_athlete(aid)
    p = a.preferences
    if "goal_type" in form:
        p.goal.goal_type = str(form.get("goal_type") or "general_fitness")
        p.goal.race_name = str(form.get("race_name") or "").strip()
        p.goal.race_date = _d(form.get("race_date"))
    if "runs_per_week" in form:
        p.runs_per_week = max(1, min(7, _int(form.get("runs_per_week"), p.runs_per_week)))
        p.max_runs_per_week = max(p.max_runs_per_week, p.runs_per_week)
    if any(f"day_status_{wd}" in form for wd in WEEKDAY_CODES):
        p.preferred_days = [wd for wd in WEEKDAY_CODES if form.get(f"day_status_{wd}") == "preferred"]
        p.unavailable_weekdays = [wd for wd in WEEKDAY_CODES if form.get(f"day_status_{wd}") == "unavailable"]
    if any(f"max_min_{wd}" in form for wd in WEEKDAY_CODES):
        p.max_minutes_by_day = {
            wd: int(str(form.get(f"max_min_{wd}")))
            for wd in WEEKDAY_CODES
            if str(form.get(f"max_min_{wd}") or "").strip().isdigit()
        }
    if "long_run_day" in form:
        lr = str(form.get("long_run_day") or "").lower()
        p.long_run_day = lr if lr in WEEKDAY_CODES else ""
    if form.get("has_style_toggles"):
        for k in ("allow_economy_micro_runs", "allow_intervals", "allow_long_runs", "enable_assessments"):
            setattr(p, k, bool(form.get(k)))
    for k in ("injury_sensitivity", "intensity_mode"):
        if form.get(k):
            setattr(p, k, str(form.get(k)))
    for k in ("preferred_workout_hour", "weekend_workout_hour"):
        if form.get(k):
            setattr(p, k, max(4, min(22, _int(form.get(k), getattr(p, k)))))
    service.db.upsert_athlete(a)
    await asyncio.to_thread(_recalc, aid)
    return _redirect(aid, str(form.get("return_tab") or "schedule"), "Voorkeuren opgeslagen & schema herberekend.", request)


@app.post("/actions/external_sport")
async def act_ext(request: Request):
    _, form, aid = await _form_ctx(request)
    a = service.db.get_athlete(aid)
    ext = a.preferences.external_sport
    ext.enabled = bool(form.get("ext_enabled"))
    wd = str(form.get("ext_match_weekday") or ext.match_weekday).lower()
    ext.match_weekday = wd if wd in WEEKDAY_CODES else ext.match_weekday
    ext.default_minutes = max(15, min(120, _int(form.get("ext_default_minutes"), ext.default_minutes)))
    service.db.upsert_athlete(a)
    await asyncio.to_thread(_recalc, aid)
    return _redirect(aid, "schedule", "Nevensport opgeslagen.", request)


@app.post("/actions/sport_break_add")
async def act_break_add(request: Request):
    _, form, aid = await _form_ctx(request)
    sb = SportBreak.from_dict({
        "name": form.get("break_name"), "start_date": form.get("break_start"), "end_date": form.get("break_end"),
    })
    if sb:
        a = service.db.get_athlete(aid)
        a.preferences.external_sport.breaks.append(sb)
        service.db.upsert_athlete(a)
        await asyncio.to_thread(_recalc, aid)
    return _redirect(aid, "schedule", "Pauze toegevoegd." if sb else "Ongeldige pauze.", request)


@app.post("/actions/sport_break_delete")
async def act_break_del(request: Request):
    _, form, aid = await _form_ctx(request)
    a = service.db.get_athlete(aid)
    i = _int(form.get("break_index"), -1)
    br = a.preferences.external_sport.breaks
    if 0 <= i < len(br):
        br.pop(i)
        service.db.upsert_athlete(a)
        await asyncio.to_thread(_recalc, aid)
    return _redirect(aid, "schedule", "Pauze verwijderd.", request)


@app.post("/actions/readiness")
async def act_readiness(request: Request):
    _, form, aid = await _form_ctx(request)
    r = ReadinessCheckin(
        checkin_date=date.today(),
        athlete_id=aid,
        energy=max(1, min(5, _int(form.get("energy"), 4))),
        soreness=max(0, min(3, _int(form.get("soreness"), 0))),
        sleep_quality=max(1, min(5, _int(form.get("sleep_quality"), 4))),
        sick=bool(form.get("sick")),
        note=str(form.get("note") or "")[:500],
    )
    service.db.upsert_readiness(r)
    await asyncio.to_thread(_recalc, aid)
    return _redirect(aid, str(form.get("return_tab") or "recovery"), "Check-in opgeslagen & schema aangepast.", request)


@app.post("/actions/activity_rpe")
async def act_rpe(request: Request):
    _, form, aid = await _form_ctx(request)
    _set_rpe(aid, str(form.get("activity_id") or ""), _int(form.get("rpe"), 0))
    return _redirect(aid, "recovery", "RPE opgeslagen.", request)


def _set_rpe(aid: str, activity_id: str, rpe: int, tag: str | None = None) -> bool:
    act = service.db.get_activity(activity_id)
    if not act or act.athlete_id != aid or not 1 <= rpe <= 10:
        return False
    act.perceived_effort = rpe
    if tag:
        act.raw_json["rpe_tag"] = tag
    service.db.upsert_activity(act)
    return True


@app.post("/actions/integrations")
async def act_integrations(request: Request):
    _, form, aid = await _form_ctx(request)
    a = service.db.get_athlete(aid)
    a.intervals_athlete_id = str(form.get("intervals_athlete_id") or "").strip()
    key = str(form.get("intervals_api_key") or "").strip()
    if key:  # empty = keep existing
        a.intervals_api_key = key
    a.external_calendar_ics_url = str(form.get("external_calendar_ics_url") or "").strip()
    a.telegram_chat_id = str(form.get("telegram_chat_id") or "").strip() or None
    service.db.upsert_athlete(a)
    return _redirect(aid, "settings", "Koppelingen opgeslagen.", request)


@app.post("/actions/strava_app")
async def act_strava_app(request: Request):
    user, form, aid = await _form_ctx(request)
    if not user["is_admin"]:
        raise Denied()
    cid = str(form.get("strava_client_id") or "").strip()
    sec = str(form.get("strava_client_secret") or "").strip()
    service.db.set_kv("strava_client_id", cid)
    service.settings.strava_client_id = cid
    if sec:
        service.db.set_kv("strava_client_secret", sec)
        service.settings.strava_client_secret = sec
    return _redirect(aid, "settings", "Strava API-gegevens opgeslagen.", request)


@app.post("/actions/change_password")
async def act_pw(request: Request):
    user, form, aid = await _form_ctx(request)
    cur, new = str(form.get("current_password") or ""), str(form.get("new_password") or "")
    if not service.db.authenticate(user["username"], cur):
        return _redirect(aid, "settings", "Huidig wachtwoord klopt niet.", request)
    if len(new) < 8:
        return _redirect(aid, "settings", "Nieuw wachtwoord moet minimaal 8 tekens zijn.", request)
    service.db.set_password(user["username"], new)
    return _redirect(aid, "settings", "Wachtwoord gewijzigd.", request)


@app.post("/actions/run_audit")
async def act_audit(request: Request):
    _, form, aid = await _form_ctx(request)
    from engine.audit import run_full_audit

    try:
        await asyncio.to_thread(run_full_audit, service, False, False)
        msg = "Audit uitgevoerd."
    except Exception as e:
        msg = f"Audit mislukt: {e}"
    return _redirect(aid, "settings", msg, request)


@app.post("/actions/import_strava_archive")
async def act_import(request: Request):
    _, form, aid = await _form_ctx(request)
    f = form.get("archive_file")
    try:
        data = await f.read() if f is not None and hasattr(f, "read") else b""
        n = await asyncio.to_thread(service.import_strava_archive, aid, data) if data else 0
        await asyncio.to_thread(_recalc, aid)
        msg = f"{n} activiteiten geïmporteerd uit Strava-archief."
    except Exception as e:
        msg = f"Import mislukt: {e}"
    return _redirect(aid, "recovery", msg, request)


# ----------------------------------------------------------------- JSON APIs
@app.post("/api/activities/rpe")
async def api_rpe(request: Request):
    _, body, aid = await _json_ctx(request)
    ok = _set_rpe(aid, str(body.get("activity_id") or ""), _int(body.get("rpe"), 0), body.get("tag"))
    return JSONResponse({"ok": ok}, status_code=200 if ok else 400)


@app.post("/api/external-sport/checkin")
async def api_ext_checkin(request: Request):
    _, body, aid = await _json_ctx(request)
    d = _d(body.get("match_date"))
    if not d:
        return JSONResponse({"ok": False}, status_code=400)
    a = service.db.get_athlete(aid)
    ext = a.preferences.external_sport
    ext.date_overrides[d.isoformat()] = max(0, min(150, _int(body.get("minutes"), 0)))
    try:
        ext.intensity_overrides[d.isoformat()] = round(max(0.65, min(1.35, float(body.get("intensity_scale") or 1.0))), 2)
    except (TypeError, ValueError):
        pass
    service.db.upsert_athlete(a)
    await asyncio.to_thread(_recalc, aid)
    return {"ok": True}


@app.post("/api/notifications/read")
async def api_notif_read(request: Request):
    _, _, aid = await _json_ctx(request)
    service.db.mark_notifications_read(aid)
    return {"ok": True}


@app.post("/api/coach/chat")
async def api_coach(request: Request):
    _, body, aid = await _json_ctx(request)
    msg = str(body.get("message") or "").strip()[:2000]
    if not msg:
        return {"reply": ""}
    try:
        reply = await asyncio.to_thread(service.coach_reply, aid, msg)
    except Exception as e:
        return {"error": f"Coach niet bereikbaar: {e}"}
    service.db.add_coach_message(aid, "user", msg)
    service.db.add_coach_message(aid, "assistant", reply)
    return {"reply": reply}


@app.post("/api/coach/clear")
async def api_coach_clear(request: Request):
    _, _, aid = await _json_ctx(request)
    service.db.clear_coach_messages(aid)
    return {"ok": True}


def _push():
    from integrations.web_push import WebPushManager

    return WebPushManager(service.db, settings.data_dir, settings.vapid_contact)


@app.post("/api/push/subscribe")
async def api_push_sub(request: Request):
    _, body, aid = await _json_ctx(request)
    sub = body.get("subscription") or {}
    if not sub.get("endpoint"):
        return {"ok": False, "error": "geen subscription"}
    service.db.add_push_subscription(aid, sub)
    return {"ok": True, "subscriptions": len(service.db.list_push_subscriptions(aid))}


@app.post("/api/push/test")
async def api_push_test(request: Request):
    _, _, aid = await _json_ctx(request)
    service.db.add_notification(aid, "Testmelding", "Pushmeldingen werken 🎉", kind="test")
    sent = await asyncio.to_thread(_push().send, aid, "RunCoach", "Testmelding: pushmeldingen werken 🎉")
    return {"ok": True, "sent": sent}


# mounted last so the explicit /static/manifest.json + icon routes above take precedence
app.mount("/static", StaticFiles(directory=BASE_DIR / "web" / "static"), name="static")
