"""Lightweight zero-dependency HTTP server for RunCoach:
- Authenticated mobile-first Dutch dashboard with login for Runner A and Runner B
- Per-user isolation (Runner B sees Runner B; Runner A is admin and can also configure Runner B)
- Mon-Sun availability matrix (Preferred / Open / Unavailable + per-day max minutes)
- iOS Calendar (.ics) subscription feed (secured via secret per-athlete token)
- Strava OAuth2 authorization & callback endpoints
- JSON API + Garmin JSON / Intervals.icu workout export endpoints
"""

from __future__ import annotations

import hmac
import json
import logging
import secrets
import threading
import time
from collections import defaultdict
from datetime import date, timedelta
from email.parser import BytesParser
from email.policy import default as email_default_policy
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote_plus, urlparse

from config import Settings, get_settings, save_env_values
from engine.audit import run_full_audit
from integrations.calendar_ics import generate_ics_feed
from integrations.garmin_export import workout_to_garmin_json
from integrations.intervals_icu import workout_to_intervals_description
from integrations.strava import StravaClient
from integrations.strava_archive import import_strava_upload
from models import WEEKDAY_CODES, DayOverride, Goal, SportBreak
from service import RunCoachService
from web.ui import build_calendar_window_json, render_dashboard, render_login_page


SESSION_COOKIE = "rc_session"
STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_FILES: dict[str, str] = {
    "app.css": "text/css; charset=utf-8",
    "app.js": "application/javascript; charset=utf-8",
    "sw.js": "application/javascript; charset=utf-8",
    "apple-touch-icon.jpg": "image/jpeg",
    "icon-192.png": "image/png",
    "icon-512.png": "image/png",
    "icon-maskable-512.png": "image/png",
    "badge-96.png": "image/png",
    "manifest.json": "application/manifest+json; charset=utf-8",
}


class RunCoachHTTPServer(ThreadingHTTPServer):
    def __init__(self, server_address, handler_cls, service: RunCoachService):
        super().__init__(server_address, handler_cls)
        self.service = service
        self._state_lock = threading.Lock()
        self.failed_logins: dict[str, list[float]] = defaultdict(list)
        self.chat_rate_limits: dict[str, list[float]] = defaultdict(list)
        self.oauth_states: dict[str, tuple[str, float]] = {}  # nonce -> (athlete_id, expires_ts)
        self._web_push = None

    def get_web_push(self):
        if self._web_push is None:
            from integrations.web_push import WebPushManager
            self._web_push = WebPushManager(self.service.db, self.service.settings.db_path.parent)
        return self._web_push


class RunCoachHandler(BaseHTTPRequestHandler):
    server: RunCoachHTTPServer

    def log_message(self, format: str, *args) -> None:
        return

    def _client_ip(self) -> str:
        cf_ip = self.headers.get("CF-Connecting-IP") or self.headers.get("X-Forwarded-For")
        if cf_ip:
            return cf_ip.split(",")[0].strip()
        return self.client_address[0]

    def _is_https(self) -> bool:
        proto = (self.headers.get("X-Forwarded-Proto") or "").lower()
        return proto == "https" or self.server.service.settings.public_base_url.startswith("https://")

    def _get_session_token(self) -> str:
        raw_cookie = self.headers.get("Cookie", "")
        if not raw_cookie:
            return ""
        c = SimpleCookie()
        try:
            c.load(raw_cookie)
        except Exception:
            return ""
        morsel = c.get(SESSION_COOKIE)
        return morsel.value if morsel else ""

    def _current_user(self) -> dict | None:
        tok = self._get_session_token()
        return self.server.service.db.get_session_user(tok)

    def _can_access_athlete(self, user: dict, athlete_id: str) -> bool:
        return bool(user["is_admin"] or user["athlete_id"] == athlete_id)

    def _send_security_headers(self, no_store: bool = False) -> None:
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        if self._is_https():
            self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        if no_store:
            self.send_header("Cache-Control", "no-store")

    def _check_csrf_origin(self) -> bool:
        """Verify Origin/Referer on state-changing POST requests against Host / public_base_url."""
        origin = (self.headers.get("Origin") or "").strip()
        referer = (self.headers.get("Referer") or "").strip()
        if not origin and not referer:
            return True  # Non-browser / direct API client
        allowed_hosts = set()
        host_hdr = (self.headers.get("Host") or "").strip().lower()
        if host_hdr:
            allowed_hosts.add(host_hdr)
            allowed_hosts.add(host_hdr.split(":")[0])
        pub = urlparse(self.server.service.settings.public_base_url)
        if pub.netloc:
            allowed_hosts.add(pub.netloc.lower())
        if pub.hostname:
            allowed_hosts.add(pub.hostname.lower())
        for hdr_val in (origin, referer):
            if not hdr_val:
                continue
            parsed = urlparse(hdr_val)
            h_netloc = (parsed.netloc or "").lower()
            h_host = (parsed.hostname or "").lower()
            if h_netloc in allowed_hosts or h_host in allowed_hosts:
                return True
        return False

    def _send_bytes(
        self,
        body: bytes,
        content_type: str,
        status: int = 200,
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self._send_security_headers()
        for k, v in extra_headers or []:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _redirect(
        self, location: str, extra_headers: list[tuple[str, str]] | None = None
    ) -> None:
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", location)
        self._send_security_headers()
        for k, v in extra_headers or []:
            self.send_header(k, v)
        self.end_headers()

    def _serve_static(self, path: str, head_only: bool = False) -> None:
        rel = path[len("/static/"):]
        ctype = STATIC_FILES.get(rel)
        target = (STATIC_DIR / rel) if ctype else None
        if not ctype or not target or not target.is_file():
            if head_only:
                self.send_response(404)
                self._send_security_headers()
                self.end_headers()
            else:
                self._send_bytes(b"Not found", "text/plain", status=404)
            return
        body = target.read_bytes()
        if head_only:
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=3600")
            self._send_security_headers()
            self.end_headers()
            return
        self._send_bytes(
            body,
            ctype,
            extra_headers=[("Cache-Control", "public, max-age=3600")],
        )

    def do_HEAD(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/sw.js":
            self._serve_static("/static/sw.js", head_only=True)
            return
        if parsed.path.startswith("/static/"):
            self._serve_static(parsed.path, head_only=True)
            return
        if parsed.path in ("/apple-touch-icon.png", "/apple-touch-icon-precomposed.png", "/favicon.ico"):
            self._serve_static("/static/apple-touch-icon.jpg", head_only=True)
            return
        if parsed.path in ("/health", "/login"):
            self.send_response(200)
            self._send_security_headers()
            self.end_headers()
            return
        if parsed.path.startswith("/calendar/") and parsed.path.endswith(".ics"):
            self.send_response(200)
            self.send_header("Content-Type", "text/calendar; charset=utf-8")
            self._send_security_headers()
            self.end_headers()
            return
        if not self._current_user():
            self._redirect("/login")
            return
        self.send_response(200)
        self._send_security_headers()
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        svc = self.server.service

        if path == "/health":
            self._send_bytes(b'{"status":"ok"}', "application/json")
            return

        if path == "/sw.js":
            sw_path = STATIC_DIR / "sw.js"
            if sw_path.is_file():
                data = sw_path.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript; charset=utf-8")
                self.send_header("Service-Worker-Allowed", "/")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Content-Length", str(len(data)))
                self._send_security_headers()
                self.end_headers()
                self.wfile.write(data)
                return
            self._send_bytes(b"Not found", "text/plain", 404)
            return

        if path.startswith("/static/"):
            self._serve_static(path, head_only=False)
            return

        if path in ("/apple-touch-icon.png", "/apple-touch-icon-precomposed.png", "/favicon.ico"):
            self._serve_static("/static/apple-touch-icon.jpg", head_only=False)
            return

        if path == "/login":
            if self._current_user():
                self._redirect("/")
                return
            err = (qs.get("err") or [""])[0]
            self._send_bytes(render_login_page(err).encode("utf-8"), "text/html; charset=utf-8")
            return

        # Public token-authenticated iOS Calendar ICS feed
        if path.startswith("/calendar/") and path.endswith(".ics"):
            parts = path.strip("/").split("/")
            if len(parts) == 3:
                aid = parts[1]
                token = parts[2][:-4]
                athlete = svc.db.get_athlete(aid)
                if athlete and hmac.compare_digest(athlete.ics_token or "", token):
                    workouts = svc.db.list_planned_workouts(
                        aid,
                        start_date=date.today() - timedelta(days=7),
                        end_date=date.today() + timedelta(days=28),
                    )
                    ics = generate_ics_feed(athlete, workouts, svc.settings.timezone)
                    self._send_bytes(ics.encode("utf-8"), "text/calendar; charset=utf-8")
                    return
            self._send_bytes(b"Not found", "text/plain", status=404)
            return

        user = self._current_user()
        if not user:
            if path.startswith("/api/"):
                self._send_bytes(b'{"error":"unauthorized"}', "application/json", status=401)
            else:
                self._redirect("/login")
            return

        if path == "/" or path == "":
            requested_aid = (qs.get("athlete") or [user["athlete_id"]])[0]
            aid = requested_aid if self._can_access_athlete(user, requested_aid) else user["athlete_id"]
            msg = (qs.get("msg") or [""])[0]
            tab = (qs.get("tab") or ["plan"])[0]
            page = render_dashboard(svc, aid, session_user=user, flash_msg=msg, active_tab=tab)
            self._send_bytes(
                page.encode("utf-8"),
                "text/html; charset=utf-8",
                extra_headers=[("Cache-Control", "no-store")],
            )
            return

        if path.startswith("/auth/strava/callback"):
            code = (qs.get("code") or [""])[0]
            raw_state = (qs.get("state") or [""])[0]
            now_ts = time.time()
            aid = ""
            with self.server._state_lock:
                # Prune expired states
                for k_st in [k for k, (_, exp) in self.server.oauth_states.items() if exp < now_ts]:
                    self.server.oauth_states.pop(k_st, None)
                entry = self.server.oauth_states.pop(raw_state, None)
                if entry and entry[1] >= now_ts:
                    aid = entry[0]
            if not aid or not self._can_access_athlete(user, aid):
                self._send_bytes(b"Invalid OAuth state", "text/plain", 403)
                return
            if not code:
                self._redirect(f"/?athlete={aid}&tab=settings&msg=Strava+autorisatie+geannuleerd")
                return
            try:
                svc.strava.exchange_code(aid, code)
                svc.sync_athlete(aid)
                self._redirect(f"/?athlete={aid}&tab=settings&msg=Strava+gekoppeld+en+runs+gesynchroniseerd!")
            except Exception as exc:
                logging.warning("Strava callback error for %s: %s", aid, exc)
                self._redirect(f"/?athlete={aid}&tab=settings&msg=Strava+koppelen+mislukt.+Probeer+het+opnieuw.")
            return

        if path.startswith("/auth/strava/"):
            aid = path.split("/")[-1]
            if not self._can_access_athlete(user, aid):
                self._send_bytes(b"Forbidden", "text/plain", 403)
                return
            if not svc.strava.configured:
                self._redirect(
                    f"/?athlete={aid}&tab=settings&msg=Vul+eerst+STRAVA_CLIENT_ID+en+SECRET+in+de+env+config+in."
                )
                return
            redirect_uri = f"{svc.settings.public_base_url}/auth/strava/callback"
            nonce = secrets.token_urlsafe(24)
            with self.server._state_lock:
                self.server.oauth_states[nonce] = (aid, time.time() + 600)
            url = svc.strava.build_authorize_url(aid, redirect_uri, state=nonce)
            self._redirect(url)
            return

        if path == "/api/push/vapid-key":
            wp = self.server.get_web_push()
            self._send_bytes(
                json.dumps({"publicKey": wp.public_key_b64url}).encode("utf-8"),
                "application/json; charset=utf-8",
                extra_headers=[("Cache-Control", "no-store")],
            )
            return

        if path == "/api/notifications/latest":
            aid = (qs.get("athlete") or [user["athlete_id"]])[0]
            if not self._can_access_athlete(user, aid):
                aid = user["athlete_id"]
            notifs = svc.db.list_notifications(aid, limit=1)
            if notifs:
                n = notifs[0]
                payload = {"title": n["title"], "body": n["body"], "url": n["url"]}
            else:
                payload = {"title": "RunCoach", "body": "Nieuwe melding in RunCoach.", "url": "/?tab=notifications"}
            self._send_bytes(json.dumps(payload).encode("utf-8"), "application/json; charset=utf-8")
            return

        if path.startswith("/api/athletes/"):
            parts = path.strip("/").split("/")
            if len(parts) >= 3:
                aid = parts[2]
                if not self._can_access_athlete(user, aid):
                    self._send_bytes(b'{"error":"forbidden"}', "application/json", 403)
                    return
            if len(parts) == 4 and parts[3] == "calendar":
                aid = parts[2]
                start_str = (qs.get("start") or [""])[0]
                sel_str = (qs.get("selected") or [""])[0]
                weeks_str = (qs.get("weeks") or ["2"])[0]
                today_d = date.today()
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
                    svc, aid, window_start=req_start, num_weeks=num_weeks, selected_date=req_sel
                )
                if payload is None:
                    self._send_bytes(b'{"error":"not_found"}', "application/json", 404)
                    return
                self._send_bytes(
                    json.dumps(payload).encode("utf-8"),
                    "application/json; charset=utf-8",
                )
                return
            if len(parts) == 4 and parts[3] == "plan":
                aid = parts[2]
                athlete = svc.db.get_athlete(aid)
                if not athlete:
                    self._send_bytes(b'{"error":"not_found"}', "application/json", 404)
                    return
                workouts = svc.db.list_planned_workouts(aid, start_date=date.today())
                snap = svc.get_snapshot(aid)
                payload = {
                    "athlete": athlete.athlete_id,
                    "vdot": athlete.vdot,
                    "snapshot": snap.__dict__,
                    "workouts": [w.to_dict() for w in workouts],
                }
                self._send_bytes(
                    json.dumps(payload, default=str, indent=2).encode("utf-8"),
                    "application/json",
                )
                return
            if len(parts) == 6 and parts[3] == "workouts":
                aid, d_str, fmt = parts[2], parts[4], parts[5]
                try:
                    w = svc.db.get_workout_for_date(aid, date.fromisoformat(d_str))
                except ValueError:
                    w = None
                if not w:
                    self._send_bytes(b"Workout not found", "text/plain", 404)
                    return
                if fmt == "garmin.json":
                    body = json.dumps(workout_to_garmin_json(w), indent=2).encode("utf-8")
                    self._send_bytes(body, "application/json")
                    return
                if fmt == "intervals.txt":
                    body = workout_to_intervals_description(w).encode("utf-8")
                    self._send_bytes(body, "text/plain; charset=utf-8")
                    return

        self._send_bytes(b"Not found", "text/plain", status=404)

    def _parse_multipart(self, content_type: str, body: bytes) -> tuple[dict[str, str], dict[str, tuple[str, bytes]]]:
        """Parse multipart/form-data without external dependencies (Python 3.13 compatible)."""
        header = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8")
        msg = BytesParser(policy=email_default_policy).parsebytes(header + body)
        fields: dict[str, str] = {}
        files: dict[str, tuple[str, bytes]] = {}
        if msg.is_multipart():
            for part in msg.iter_parts():
                name = part.get_param("name", header="content-disposition")
                if not name:
                    continue
                filename = part.get_filename()
                payload = part.get_payload(decode=True) or b""
                if filename:
                    files[name] = (filename, payload)
                else:
                    fields[name] = payload.decode("utf-8", errors="replace")
        return fields, files

    def do_POST(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except (TypeError, ValueError):
            self._send_bytes(b"Invalid Content-Length", "text/plain", 400)
            return
        if length < 0:
            self._send_bytes(b"Invalid Content-Length", "text/plain", 400)
            return
        content_type = self.headers.get("Content-Type", "")
        svc = self.server.service

        # Handle multipart file upload (Strava activities.csv or .zip archive, up to 50 MB)
        if self.path == "/actions/import_strava_archive" and content_type.startswith("multipart/form-data"):
            user = self._current_user()
            if not user:
                self._redirect("/login")
                return
            if length <= 0 or length > 50 * 1024 * 1024:
                self._redirect("/?tab=recovery&msg=Bestand+is+leeg+of+groter+dan+50+MB+(tip:+upload+alleen+activities.csv+uit+de+zip).")
                return
            raw_bytes = self.rfile.read(length)
            fields, files = self._parse_multipart(content_type, raw_bytes)
            aid = fields.get("athlete_id") or user["athlete_id"]
            if not self._can_access_athlete(user, aid):
                self._send_bytes(b"Forbidden", "text/plain", 403)
                return
            up = files.get("archive_file")
            if not up:
                self._redirect(f"/?athlete={aid}&tab=recovery&msg=Geen+bestand+geselecteerd.")
                return
            filename, file_bytes = up
            try:
                athlete = svc.db.get_athlete(aid)
                if not athlete:
                    raise ValueError("Onbekende atleet")
                inserted, total = import_strava_upload(svc.db, athlete, filename, file_bytes)
                svc.recalculate_plan(aid, fetch_weather=True, sync_external_calendar=False, push_to_watch=False)
                self._redirect(
                    f"/?athlete={aid}&tab=plan&msg=Strava-archief+geïmporteerd:+{inserted}+nieuwe+runs+({total}+totaal)!+Schema+en+zones+zijn+gekalibreerd."
                )
            except Exception as exc:
                self._redirect(f"/?athlete={aid}&tab=recovery&msg={quote_plus('Import fout: ' + str(exc))}")
            return

        if not self._check_csrf_origin():
            self._send_bytes(b"CSRF origin mismatch", "text/plain", 403)
            return

        raw = self.rfile.read(min(max(0, length), 65536)).decode("utf-8", errors="replace")

        # JSON API endpoints for Web Push, Coach Chat, RPE, Football Check-in & Notifications
        if self.path.startswith("/api/"):
            user = self._current_user()
            if not user:
                self._send_bytes(b'{"error":"unauthorized"}', "application/json", 401)
                return
            try:
                body = json.loads(raw) if raw.strip() else {}
            except Exception:
                self._send_bytes(b'{"error":"invalid_json"}', "application/json", 400)
                return
            aid = str(body.get("athlete_id") or user["athlete_id"]).strip()
            if not self._can_access_athlete(user, aid):
                self._send_bytes(b'{"error":"forbidden"}', "application/json", 403)
                return

            if self.path == "/api/push/subscribe":
                from integrations.web_push import is_valid_push_endpoint
                sub = body.get("subscription") or {}
                endpoint = str(sub.get("endpoint") or "").strip()
                keys = sub.get("keys") or {}
                if not endpoint or not is_valid_push_endpoint(endpoint):
                    self._send_bytes(b'{"error":"invalid_endpoint"}', "application/json", 400)
                    return
                ua = self.headers.get("User-Agent", "")
                svc.db.upsert_push_subscription(
                    aid, endpoint, str(keys.get("p256dh") or ""), str(keys.get("auth") or ""), ua
                )
                cnt = len(svc.db.list_push_subscriptions(aid))
                self._send_bytes(
                    json.dumps({"ok": True, "subscriptions": cnt}).encode("utf-8"),
                    "application/json; charset=utf-8",
                )
                return

            if self.path == "/api/push/test":
                ath = svc.db.get_athlete(aid)
                name = ath.name if ath else aid
                wp = self.server.get_web_push()
                res = wp.send_to_athlete(
                    aid,
                    title=f"RunCoach Test · {name}",
                    body="Pushmeldingen werken op dit apparaat! Tik om de Coach-chat te openen.",
                    kind="test",
                    url=f"/?athlete={aid}&tab=notifications",
                )
                self._send_bytes(
                    json.dumps({"ok": True, **res}).encode("utf-8"),
                    "application/json; charset=utf-8",
                )
                return

            if self.path == "/api/notifications/read":
                svc.db.mark_notifications_read(aid)
                self._send_bytes(b'{"ok":true}', "application/json; charset=utf-8")
                return

            if self.path == "/api/activities/rpe":
                act_id = str(body.get("activity_id") or "").strip()
                try:
                    rpe_val = max(1, min(10, int(body.get("rpe", 5))))
                except (TypeError, ValueError):
                    self._send_bytes(b'{"error":"invalid_rpe"}', "application/json", 400)
                    return
                tag = str(body.get("tag") or "").strip().lower()
                if not act_id:
                    self._send_bytes(b'{"error":"missing_activity_id"}', "application/json", 400)
                    return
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
                self._send_bytes(
                    json.dumps({"ok": True, "rpe": rpe_val, "tag": tag}).encode("utf-8"),
                    "application/json; charset=utf-8",
                )
                return

            if self.path == "/api/external-sport/checkin":
                raw_date = str(body.get("match_date") or "").strip()
                try:
                    m_date = date.fromisoformat(raw_date)
                    m_mins = max(0, min(150, int(body.get("minutes", 90))))
                    m_scale = max(0.65, min(1.35, float(body.get("intensity_scale", 1.0))))
                except (TypeError, ValueError):
                    self._send_bytes(b'{"error":"invalid_params"}', "application/json", 400)
                    return
                svc.log_football_match_checkin(aid, m_date, m_mins, m_scale)
                self._send_bytes(
                    json.dumps({"ok": True, "minutes": m_mins, "intensity_scale": m_scale}).encode("utf-8"),
                    "application/json; charset=utf-8",
                )
                return

            if self.path == "/api/coach/clear":
                svc.db.clear_coach_messages(aid)
                ath_c = svc.db.get_athlete(aid)
                if ath_c and ath_c.telegram_conversation_id:
                    ath_c.telegram_conversation_id = None
                    svc.db.upsert_athlete(ath_c)
                self._send_bytes(b'{"ok":true}', "application/json; charset=utf-8")
                return

            if self.path == "/api/coach/chat":
                msg_text = str(body.get("message") or "").strip()
                if not msg_text:
                    self._send_bytes(b'{"error":"empty_message"}', "application/json", 400)
                    return
                if len(msg_text) > 1000:
                    self._send_bytes(b'{"error":"message_too_long"}', "application/json", 400)
                    return
                now_ts = time.time()
                with self.server._state_lock:
                    hist = [t for t in self.server.chat_rate_limits[aid] if now_ts - t < 60.0]
                    if len(hist) >= 10:
                        self.server.chat_rate_limits[aid] = hist
                        self._send_bytes(b'{"error":"rate_limited"}', "application/json", 429)
                        return
                    hist.append(now_ts)
                    self.server.chat_rate_limits[aid] = hist
                svc.db.add_coach_message(aid, "user", msg_text)
                try:
                    from bot.telegram_coach import TelegramCoachBot
                    if TelegramCoachBot.is_blocked_off_topic_request(msg_text):
                        reply_text = (
                            "Ik ben uitsluitend je RunCoach hardloopcoach. Ik kan je alleen helpen met je "
                            "hardloopschema, trainingen, tempo's, herstel en horloge-koppeling — niet met "
                            "server-, host- of systeemopdrachten."
                        )
                    else:
                        bot = TelegramCoachBot(svc, svc.settings, bound_athlete_id=aid)
                        reply_text, _, _ = bot.handle_text_message(
                            f"web-{aid}", msg_text, use_agy=svc.settings.agy_enabled, source="web"
                        )
                except Exception as exc:
                    logging.warning("Coach chat error for %s: %s", aid, exc)
                    reply_text = "Sorry, er ging iets mis bij het verwerken van je vraag. Probeer het zo opnieuw."
                svc.db.add_coach_message(aid, "coach", reply_text)
                self._send_bytes(
                    json.dumps({"ok": True, "reply": reply_text}).encode("utf-8"),
                    "application/json; charset=utf-8",
                )
                return

            self._send_bytes(b'{"error":"not_found"}', "application/json", 404)
            return

        form = parse_qs(raw)

        if self.path == "/login":
            ip = self._client_ip()
            now = time.time()
            with self.server._state_lock:
                if len(self.server.failed_logins) > 500:
                    self.server.failed_logins.clear()
                recent_fails = [t for t in self.server.failed_logins[ip] if now - t < 600]
                self.server.failed_logins[ip] = recent_fails
                too_many = len(recent_fails) >= 10
            if too_many:
                self._redirect("/login?err=Te+veel+mislukte+pogingen.+Wacht+10+minuten.")
                return

            username = (form.get("username") or [""])[0].strip().lower()
            password = (form.get("password") or [""])[0]
            user = svc.db.authenticate_user(username, password)
            if not user:
                with self.server._state_lock:
                    self.server.failed_logins[ip].append(now)
                self._redirect("/login?err=Ongeldige+gebruikersnaam+of+wachtwoord.")
                return

            with self.server._state_lock:
                self.server.failed_logins[ip] = []
            sess_tok = svc.db.create_session(username, ttl_days=30)
            cookie_flags = f"{SESSION_COOKIE}={sess_tok}; Path=/; HttpOnly; SameSite=Lax; Max-Age={30*86400}"
            if self._is_https():
                cookie_flags += "; Secure"
            self._redirect(
                f"/?athlete={user['athlete_id']}",
                extra_headers=[("Set-Cookie", cookie_flags)],
            )
            return

        if self.path == "/logout":
            tok = self._get_session_token()
            svc.db.delete_session(tok)
            clear_cookie = f"{SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"
            if self._is_https():
                clear_cookie += "; Secure"
            self._redirect(
                "/login",
                extra_headers=[("Set-Cookie", clear_cookie)],
            )
            return

        user = self._current_user()
        if not user:
            self._redirect("/login")
            return

        aid = (form.get("athlete_id") or [user["athlete_id"]])[0]
        tab = (form.get("return_tab") or ["plan"])[0]
        if not self._can_access_athlete(user, aid):
            self._send_bytes(b"Forbidden", "text/plain", 403)
            return

        try:
            if self.path == "/actions/change_password":
                cur_pw = (form.get("current_password") or [""])[0]
                new_pw = (form.get("new_password") or [""])[0]
                if len(new_pw) < 8:
                    self._redirect(f"/?athlete={aid}&tab=settings&msg=Nieuw+wachtwoord+moet+minimaal+8+tekens+zijn.")
                    return
                if not svc.db.authenticate_user(user["username"], cur_pw):
                    self._redirect(f"/?athlete={aid}&tab=settings&msg=Huidig+wachtwoord+klopt+niet.")
                    return
                svc.db.upsert_user(user["username"], user["athlete_id"], new_pw, is_admin=user["is_admin"])
                # Revoke all other sessions on password change
                svc.db.delete_user_sessions(user["username"], except_token=self._get_session_token())
                self._redirect(f"/?athlete={aid}&tab=settings&msg=Wachtwoord+succesvol+gewijzigd!")
                return

            if self.path == "/actions/strava_app":
                if not user["is_admin"]:
                    self._send_bytes(b"Forbidden", "text/plain", 403)
                    return
                cid = (form.get("strava_client_id") or [""])[0].strip()
                csec = (form.get("strava_client_secret") or [""])[0].strip() or svc.settings.strava_client_secret
                if not cid or not csec:
                    self._redirect(f"/?athlete={aid}&tab=settings&msg=Vul+zowel+Client+ID+als+Client+Secret+in.")
                    return
                save_env_values({"STRAVA_CLIENT_ID": cid, "STRAVA_CLIENT_SECRET": csec})
                with self.server._state_lock:
                    svc.settings = get_settings()
                    svc.strava = StravaClient(svc.db, svc.settings)
                self._redirect(f"/?athlete={aid}&tab=settings&msg=Strava+API+opgeslagen!+Klik+nu+op+Koppel+Strava.")
                return

            if self.path == "/actions/run_audit":
                if not user["is_admin"]:
                    self._send_bytes(b"Forbidden", "text/plain", 403)
                    return
                rep = run_full_audit(svc, include_ai=False, notify_max=False)
                st = "waarschuwingen+gevonden" if rep["has_issues"] else "alle+checks+groen!"
                self._redirect(f"/?athlete={aid}&tab=settings&msg=Algoritme-audit+voltooid:+{st}")
                return

            if self.path == "/actions/recalc":
                svc.recalculate_plan(aid)
                self._redirect(f"/?athlete={aid}&tab=plan&msg=14-daags+schema+herberekend!")
                return

            if self.path == "/actions/sync":
                res = svc.sync_athlete(aid)
                n_new = len(res["new_activities"])
                if n_new > 0:
                    try:
                        from bot.telegram_coach import TelegramCoachBot

                        fresh_a = svc.db.get_athlete(aid)
                        if fresh_a:
                            TelegramCoachBot(svc).notify_new_runs(fresh_a, res["new_activities"])
                    except Exception:
                        pass
                self._redirect(f"/?athlete={aid}&tab=plan&msg=Sync+klaar+({n_new}+nieuwe+runs).")
                return

            if self.path == "/actions/toggle_shadow":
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
                self._redirect(f"/?athlete={aid}&tab=plan&msg={quote_plus(msg_txt)}")
                return

            if self.path == "/actions/move":
                from_d = date.fromisoformat(form["from_date"][0])
                delta = int(form.get("delta_days", ["1"])[0])
                svc.move_workout(aid, from_d, from_d + timedelta(days=delta))
                self._redirect(f"/?athlete={aid}&tab=plan&msg=Workout+verplaatst+en+schema+aangepast.")
                return

            if self.path == "/actions/easier":
                td = date.fromisoformat(form["target_date"][0])
                svc.make_day_easier(aid, td)
                self._redirect(f"/?athlete={aid}&tab=plan&msg=Training+omgezet+naar+rustige+herstelloop.")
                return

            if self.path == "/actions/shorter":
                td = date.fromisoformat(form["target_date"][0])
                mins = int(form.get("minutes", ["30"])[0])
                svc.set_day_max_minutes(aid, td, mins)
                self._redirect(f"/?athlete={aid}&tab=plan&msg=Tijdslimiet+op+{mins}+min+gezet.")
                return

            if self.path == "/actions/preferences":
                athlete = svc.db.get_athlete(aid)
                if athlete:
                    pref_days: list[str] = []
                    unavail_days: list[str] = []
                    has_matrix = any(f"day_status_{wd}" in form for wd in WEEKDAY_CODES)

                    if has_matrix:
                        new_caps: dict[str, int] = {}
                        for wd in WEEKDAY_CODES:
                            st = (form.get(f"day_status_{wd}") or ["available"])[0]
                            if st == "preferred":
                                pref_days.append(wd)
                            elif st == "unavailable":
                                unavail_days.append(wd)
                            raw_m = (form.get(f"max_min_{wd}") or [""])[0].strip()
                            if raw_m.isdigit():
                                new_caps[wd] = max(15, min(180, int(raw_m)))
                        # Ensure at least 1 day remains open
                        if len(unavail_days) >= 7:
                            unavail_days.pop()
                        athlete.preferences.preferred_days = pref_days
                        athlete.preferences.unavailable_weekdays = unavail_days
                        athlete.preferences.max_minutes_by_day = new_caps
                    else:
                        days = form.get("preferred_days") or athlete.preferences.preferred_days
                        athlete.preferences.preferred_days = [d for d in days if d in WEEKDAY_CODES]

                    athlete.preferences.runs_per_week = max(
                        1, min(7, int(form.get("runs_per_week", [str(athlete.preferences.runs_per_week)])[0]))
                    )
                    athlete.preferences.max_runs_per_week = max(
                        athlete.preferences.max_runs_per_week, athlete.preferences.runs_per_week
                    )
                    raw_lr_day = form.get("long_run_day", [athlete.preferences.long_run_day])[0].strip().lower()
                    athlete.preferences.long_run_day = raw_lr_day if raw_lr_day in WEEKDAY_CODES else ""
                    athlete.preferences.injury_sensitivity = form.get(
                        "injury_sensitivity", [athlete.preferences.injury_sensitivity]
                    )[0]
                    athlete.preferences.intensity_mode = form.get(
                        "intensity_mode", [athlete.preferences.intensity_mode]
                    )[0]
                    athlete.preferences.enable_assessments = "enable_assessments" in form
                    athlete.preferences.allow_economy_micro_runs = "allow_economy_micro_runs" in form
                    if "has_style_toggles" in form:
                        athlete.preferences.allow_intervals = "allow_intervals" in form
                        athlete.preferences.allow_long_runs = "allow_long_runs" in form

                    pw_hr = (form.get("preferred_workout_hour") or [""])[0].strip()
                    we_hr = (form.get("weekend_workout_hour") or [""])[0].strip()
                    if pw_hr.isdigit():
                        athlete.preferences.preferred_workout_hour = max(5, min(22, int(pw_hr)))
                    if we_hr.isdigit():
                        athlete.preferences.weekend_workout_hour = max(6, min(22, int(we_hr)))

                    rd_str = (form.get("race_date") or [""])[0].strip()
                    race_name = (form.get("race_name") or [""])[0].strip()
                    athlete.preferences.goal = Goal(
                        goal_type=form.get("goal_type", ["general_fitness"])[0],
                        race_date=date.fromisoformat(rd_str) if rd_str else None,
                        race_name=race_name,
                    )
                    svc.db.upsert_athlete(athlete)
                    svc.recalculate_plan(aid, fetch_weather=False, sync_external_calendar=False)
                self._redirect(f"/?athlete={aid}&tab=plan&msg=Weekrooster+en+wensen+opgeslagen;+schema+direct+bijgewerkt!")
                return

            if self.path == "/actions/calendar_overrides":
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
                        st = (form.get(status_key) or ["default"])[0].strip()
                        if max_key in form:
                            raw_m = (form.get(max_key) or [""])[0].strip()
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
                                        else ("Eenmalig wel lopen" if st == "preferred" else (prev_ov.reason if prev_ov else f"Eenmalig max {max_m} min"))
                                    ),
                                    source="user",
                                )
                            )
                            changed += 1
                    if athlete and match_key in form:
                        raw_mo = (form.get(match_key) or ["auto"])[0].strip()
                        if raw_mo == "auto":
                            athlete.preferences.external_sport.date_overrides.pop(d_iso, None)
                        elif raw_mo.isdigit():
                            athlete.preferences.external_sport.date_overrides[d_iso] = max(0, min(120, int(raw_mo)))
                            changed += 1
                    cur_d += timedelta(days=1)
                if athlete:
                    svc.db.upsert_athlete(athlete)
                svc.recalculate_plan(aid, fetch_weather=False, sync_external_calendar=False)
                self._redirect(
                    f"/?athlete={aid}&tab=plan&msg=3-weekse+eenmalige+agenda+opgeslagen+({changed}+uitzonderingen);+schema+herberekend!"
                )
                return

            if self.path == "/actions/clear_overrides":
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
                self._redirect(f"/?athlete={aid}&tab=schedule&msg=Alle+eenmalige+wijzigingen+gewist;+standaard+weekrooster+hersteld.")
                return

            if self.path == "/actions/external_sport":
                athlete = svc.db.get_athlete(aid)
                if athlete:
                    ext = athlete.preferences.external_sport
                    ext.enabled = "ext_enabled" in form
                    ext.sport_name = "Voetbal (Amateur)"
                    ext.intensity_level = "low_amateur"
                    wd = (form.get("ext_match_weekday") or [ext.match_weekday])[0].strip().lower()
                    if wd in WEEKDAY_CODES:
                        ext.match_weekday = wd
                    dm = (form.get("ext_default_minutes") or [str(ext.default_minutes)])[0].strip()
                    if dm.isdigit():
                        ext.default_minutes = max(15, min(120, int(dm)))
                    svc.db.upsert_athlete(athlete)
                    svc.recalculate_plan(aid, fetch_weather=False, sync_external_calendar=False)
                self._redirect(f"/?athlete={aid}&tab=schedule&msg=Wedstrijdinstellingen+opgeslagen+en+schema+herberekend!")
                return

            if self.path == "/actions/day_quick_edit":
                td = date.fromisoformat(form["target_date"][0])
                d_iso = td.isoformat()
                op = (form.get("day_op") or [""])[0].strip()
                ret_tab = (form.get("return_tab") or ["plan"])[0].strip()
                if ret_tab not in ("plan", "schedule", "analytics", "recovery", "settings"):
                    ret_tab = "plan"
                athlete = svc.db.get_athlete(aid)
                flash = "Dag aangepast en schema herberekend."
                if athlete:
                    ext = athlete.preferences.external_sport
                    if op == "save_day_settings":
                        run_st = (form.get("run_setting") or ["default"])[0].strip()
                        raw_m = (form.get("max_minutes") or [""])[0].strip()
                        max_m = max(15, min(180, int(raw_m))) if raw_m.isdigit() else None
                        match_st = (form.get("match_setting") or ["auto"])[0].strip()
                        raw_focus = (form.get("workout_focus") or ["auto"])[0].strip()
                        valid_focus = {
                            "FILTER:EASY_ONLY",
                            "FILTER:NO_INTERVALS",
                            "FILTER:NO_LONG",
                            "FILTER:INTERVALS",
                            "LONG_RUN",
                        }
                        req_wt = raw_focus if raw_focus in valid_focus else None

                        # 1. Save external match override for this exact date (any weekday!)
                        if ext.enabled:
                            if match_st == "auto":
                                ext.date_overrides.pop(d_iso, None)
                            elif match_st in ("0", "45", "90"):
                                ext.date_overrides[d_iso] = int(match_st)
                            svc.db.upsert_athlete(athlete)

                        # 2. Save running override for this exact date
                        want_joint = "joint_run" in form and run_st != "blocked" and match_st not in ("45", "90")
                        cur_joint_partner = svc.db.get_joint_partner_for_date(aid, td)
                        other_athletes = [a for a in svc.db.list_athletes(active_only=True) if a.athlete_id != aid]
                        partner_obj = other_athletes[0] if other_athletes else None

                        if match_st in ("45", "90") and run_st == "preferred":
                            run_st = "default"
                        if want_joint and partner_obj is not None:
                            # Persist any custom max_minutes/focus before synchronizing Joint Run for both athletes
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
                            self._redirect(f"/?athlete={aid}&tab={ret_tab}&msg={quote_plus(flash)}")
                            return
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
                        raw_m = (form.get("max_minutes") or [""])[0].strip()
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
                        raw_m = (form.get("max_minutes") or [""])[0].strip()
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
                            self._redirect(f"/?athlete={aid}&tab={ret_tab}&msg={quote_plus(flash)}")
                            return
                        flash = f"Uitzonderingen op {td.strftime('%d-%m')} hersteld naar standaard!"
                    svc.recalculate_plan(aid, fetch_weather=False, sync_external_calendar=False)
                self._redirect(f"/?athlete={aid}&tab={ret_tab}&msg={quote_plus(flash)}")
                return

            if self.path == "/actions/sport_break_add":
                athlete = svc.db.get_athlete(aid)
                if athlete:
                    b_name = (form.get("break_name") or ["Seizoenspauze"])[0].strip() or "Seizoenspauze"
                    s_raw = (form.get("break_start") or [""])[0].strip()
                    e_raw = (form.get("break_end") or [""])[0].strip()
                    if s_raw and e_raw:
                        s_d = date.fromisoformat(s_raw)
                        e_d = date.fromisoformat(e_raw)
                        if e_d < s_d:
                            s_d, e_d = e_d, s_d
                        athlete.preferences.external_sport.breaks.append(SportBreak(b_name, s_d, e_d))
                        athlete.preferences.external_sport.breaks.sort(key=lambda b: b.start_date)
                        svc.db.upsert_athlete(athlete)
                        svc.recalculate_plan(aid, fetch_weather=False, sync_external_calendar=False)
                self._redirect(f"/?athlete={aid}&tab=schedule&msg=Seizoenspauze+toegevoegd+en+schema+herberekend!")
                return

            if self.path == "/actions/sport_break_delete":
                athlete = svc.db.get_athlete(aid)
                idx_raw = (form.get("break_index") or [""])[0].strip()
                if athlete and idx_raw.isdigit():
                    idx = int(idx_raw)
                    if 0 <= idx < len(athlete.preferences.external_sport.breaks):
                        athlete.preferences.external_sport.breaks.pop(idx)
                        svc.db.upsert_athlete(athlete)
                        svc.recalculate_plan(aid, fetch_weather=False, sync_external_calendar=False)
                self._redirect(f"/?athlete={aid}&tab=schedule&msg=Seizoenspauze+verwijderd+en+schema+herberekend!")
                return

            if self.path == "/actions/activity_rpe":
                act_id = (form.get("activity_id") or [""])[0].strip()
                rpe_raw = (form.get("rpe") or [""])[0].strip()
                if act_id and rpe_raw.isdigit():
                    svc.log_activity_rpe(aid, act_id, int(rpe_raw))
                    self._redirect(
                        f"/?athlete={aid}&tab=recovery&msg=RPE+{rpe_raw}/10+opgeslagen;+Digital+Twin+en+schema+zijn+direct+bijgesteld!"
                    )
                    return
                self._redirect(f"/?athlete={aid}&tab=recovery&msg=Kies+eerst+een+RPE-waarde+(1-10).")
                return

            if self.path == "/actions/readiness":
                svc.log_readiness(
                    athlete_id=aid,
                    energy=int(form.get("energy", ["4"])[0]),
                    soreness=int(form.get("soreness", ["0"])[0]),
                    sleep_quality=int(form.get("sleep_quality", ["4"])[0]),
                    sick=("sick" in form),
                    note=(form.get("note") or [""])[0],
                )
                self._redirect(f"/?athlete={aid}&tab=plan&msg=Readiness+verwerkt+en+schema+aangepast.")
                return

            if self.path == "/actions/weather_location":
                from integrations.weather import resolve_location

                place = (form.get("weather_place") or [""])[0].strip()[:120]
                athlete = svc.db.get_athlete(aid)
                if not athlete or not place:
                    self._redirect(f"/?athlete={aid}&tab=settings&msg=Vul+een+woonplaats+of+co%C3%B6rdinaten+in.")
                    return
                try:
                    found = resolve_location(place)
                except Exception:
                    self._redirect(f"/?athlete={aid}&tab=settings&msg=Weerdienst+niet+bereikbaar.+Probeer+het+later+opnieuw.")
                    return
                if not found:
                    self._redirect(
                        f"/?athlete={aid}&tab=settings&msg=Locatie+%27{quote_plus(place)}%27+niet+gevonden.+Probeer+bijv.+%27Amsterdam%2C+NL%27."
                    )
                    return
                athlete.weather_lat, athlete.weather_lon, athlete.weather_location = found
                svc.db.upsert_athlete(athlete)
                svc.recalculate_plan(aid, fetch_weather=True, sync_external_calendar=False)
                self._redirect(
                    f"/?athlete={aid}&tab=settings&msg=Weerlocatie+ingesteld+op+{quote_plus(found[2])}+en+schema+herberekend."
                )
                return

            if self.path == "/actions/watch_profile":
                from integrations.watch_providers import WATCH_PLATFORMS

                athlete = svc.db.get_athlete(aid)
                platform = (form.get("watch_platform") or [""])[0]
                if athlete and platform in WATCH_PLATFORMS:
                    athlete.watch_platform = platform
                    model = (form.get("watch_model") or [""])[0].strip()[:60]
                    athlete.watch_model = model or WATCH_PLATFORMS[platform]
                    svc.db.upsert_athlete(athlete)
                    self._redirect(f"/?athlete={aid}&tab=settings&msg=Horloge+opgeslagen.")
                else:
                    self._redirect(f"/?athlete={aid}&tab=settings&msg=Onbekend+horloge-platform.")
                return

            if self.path == "/actions/garmin_key":
                import requests

                from integrations.garmin import GarminError

                athlete = svc.db.get_athlete(aid)
                op = (form.get("op") or ["save"])[0]
                if not athlete:
                    self._redirect(f"/?athlete={aid}&tab=settings")
                    return
                if op == "remove":
                    athlete.garmin_api_key = ""
                    svc.db.upsert_athlete(athlete)
                    self._redirect(f"/?athlete={aid}&tab=settings&msg=Garmin+API-key+verwijderd.")
                    return
                new_key = (form.get("garmin_api_key") or [""])[0].strip()
                if new_key:
                    athlete.garmin_api_key = new_key[:512]
                if not athlete.garmin_api_key:
                    self._redirect(f"/?athlete={aid}&tab=settings&msg=Plak+eerst+je+Garmin+Personal+API+key.")
                    return
                try:
                    info = svc.garmin.test_read(athlete)
                except (GarminError, requests.RequestException) as exc:
                    msg = str(exc) if isinstance(exc, GarminError) else "Garmin niet bereikbaar of key ongeldig."
                    self._redirect(f"/?athlete={aid}&tab=settings&msg={quote_plus(msg)}")
                    return
                svc.db.upsert_athlete(athlete)
                svc.db.log_sync("garmin", "ok", f"API-key gekoppeld: {info}", aid)
                res = svc.sync_athlete(aid)
                msg = f"Garmin gekoppeld ({info}). {len(res['new_activities'])} nieuwe activiteiten ingeladen."
                self._redirect(f"/?athlete={aid}&tab=settings&msg={quote_plus(msg)}")
                return

            if self.path == "/actions/garmin_push":
                op = (form.get("op") or [""])[0]
                athlete = svc.db.get_athlete(aid)
                if not athlete:
                    self._redirect(f"/?athlete={aid}&tab=settings")
                    return
                if op == "logout":
                    svc.garmin.disconnect_push(aid)
                    self._redirect(f"/?athlete={aid}&tab=settings&msg=Garmin+workout-push+ontkoppeld.")
                    return
                try:
                    if op == "login":
                        email = (form.get("garmin_email") or [""])[0].strip()
                        password = (form.get("garmin_password") or [""])[0]
                        if not email or not password:
                            self._redirect(f"/?athlete={aid}&tab=settings&msg=Vul+je+Garmin+e-mail+en+wachtwoord+in.")
                            return
                        status = svc.garmin.connect_push(athlete, email, password)
                        del password
                        if status == "needs_mfa":
                            self._redirect(f"/?athlete={aid}&tab=settings&msg=Garmin+stuurde+een+verificatiecode.+Vul+die+hieronder+in.")
                            return
                    elif op == "mfa":
                        svc.garmin.finish_mfa(athlete, (form.get("garmin_mfa") or [""])[0])
                    elif op == "push_now":
                        if not svc.garmin.push_configured(athlete):
                            self._redirect(f"/?athlete={aid}&tab=settings&msg=Log+eerst+in+bij+Garmin+om+trainingen+te+sturen.")
                            return
                    else:
                        self._send_bytes(b"Unknown op", "text/plain", 400)
                        return
                except Exception as exc:
                    logging.warning("Garmin %s failed for %s: %s", op, aid, type(exc).__name__)
                    name = type(exc).__name__
                    hint = (
                        "Inloggen+bij+Garmin+mislukt+(e-mail%2Fwachtwoord+of+code+onjuist)."
                        if "Authentication" in name or "MFA" in name.upper()
                        else "Garmin+weigert+de+login+tijdelijk+(te+veel+pogingen%3F).+Probeer+het+over+een+uur+opnieuw."
                        if "TooManyRequests" in name or "429" in str(exc)
                        else quote_plus(f"Garmin-koppeling mislukt: {str(exc)[:160]}")
                    )
                    self._redirect(f"/?athlete={aid}&tab=settings&msg={hint}")
                    return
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
                self._redirect(f"/?athlete={aid}&tab=settings&msg={quote_plus(msg)}")
                return

            if self.path == "/actions/integrations":
                athlete = svc.db.get_athlete(aid)
                if athlete:
                    athlete.intervals_athlete_id = (form.get("intervals_athlete_id") or [""])[0].strip()
                    new_icu_key = (form.get("intervals_api_key") or [""])[0].strip()
                    if new_icu_key:
                        athlete.intervals_api_key = new_icu_key
                    athlete.external_calendar_ics_url = (form.get("external_calendar_ics_url") or [""])[0].strip()
                    tg_id = (form.get("telegram_chat_id") or [""])[0].strip()
                    athlete.telegram_chat_id = tg_id or None
                    svc.db.upsert_athlete(athlete)
                    if svc.intervals.is_configured(athlete):
                        res = svc.sync_athlete(aid)
                        n_new = len(res["new_activities"])
                        self._redirect(
                            f"/?athlete={aid}&tab=plan&msg=Intervals.icu+gekoppeld!+{n_new}+runs+ingeladen+en+schema+gekalibreerd."
                        )
                        return
                self._redirect(f"/?athlete={aid}&tab=settings&msg=Koppelingen+opgeslagen!")
                return

        except Exception as exc:
            logging.warning("Action %s failed for %s: %s", self.path, aid, exc)
            self._redirect(f"/?athlete={aid}&tab={tab}&msg=Er+ging+iets+mis+bij+het+opslaan.+Probeer+het+opnieuw.")
            return

        self._send_bytes(b"Unknown action", "text/plain", 404)


def run_server(settings: Settings | None = None) -> None:
    cfg = settings or get_settings()
    svc = RunCoachService(settings=cfg)
    httpd = RunCoachHTTPServer((cfg.web_host, cfg.web_port), RunCoachHandler, svc)
    print(f"RunCoach web server listening on http://{cfg.web_host}:{cfg.web_port}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    run_server()
