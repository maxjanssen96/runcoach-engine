"""Flask application factory for RunCoach Web UI & JSON API."""

from __future__ import annotations

from flask import Flask, Response, request

from service import RunCoachService
from web.routes.api import api_bp
from web.routes.auth import auth_bp
from web.routes.integrations import integrations_bp
from web.routes.plan import plan_bp
from web.routes.views import views_bp
from web.state import WebAppState, check_csrf_origin, is_https


def create_app(service: RunCoachService | None = None) -> Flask:
    """Create and configure the RunCoach Flask WSGI application."""
    svc = service or RunCoachService()
    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024  # 50 MB Strava archive uploads
    app.extensions["runcoach_state"] = WebAppState(svc)

    @app.before_request
    def _enforce_csrf_origin():
        if request.method == "POST":
            if not check_csrf_origin():
                return Response("CSRF origin mismatch", status=403, mimetype="text/plain")
        return None

    @app.after_request
    def _apply_security_headers(resp: Response) -> Response:
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        if is_https():
            resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return resp

    @app.errorhandler(404)
    def _not_found(_err):
        if request.path.startswith("/api/"):
            return Response(b'{"error":"not_found"}', status=404, mimetype="application/json")
        if request.path.startswith("/actions/"):
            return Response("Unknown action", status=404, mimetype="text/plain")
        return Response("Not found", status=404, mimetype="text/plain")

    @app.errorhandler(413)
    def _payload_too_large(_err):
        if request.path == "/actions/import_strava_archive":
            from web.state import see_other

            return see_other(
                "/?tab=recovery&msg=Bestand+is+leeg+of+groter+dan+50+MB+(tip:+upload+alleen+activities.csv+uit+de+zip)."
            )
        return Response("Payload too large", status=413, mimetype="text/plain")

    app.register_blueprint(views_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(plan_bp)
    app.register_blueprint(integrations_bp)
    app.register_blueprint(api_bp)
    return app
