"""WSGI server entrypoint for RunCoach (Flask + Waitress).

Replaces the legacy stdlib BaseHTTPRequestHandler monolith with a production-ready
WSGI server while preserving `run_server()` and a lightweight `RunCoachHTTPServer`
compatibility wrapper for live-socket tests.
"""

from __future__ import annotations

import logging
from typing import Any

from waitress import serve
from werkzeug.serving import make_server

from config import Settings, configure_logging, get_settings
from service import RunCoachService
from web.app import create_app
from web.state import SESSION_COOKIE

log = logging.getLogger("runcoach.web.server")

# Kept as a sentinel for backward-compatible test signatures `RunCoachHTTPServer(addr, RunCoachHandler, svc)`
RunCoachHandler = None


class RunCoachHTTPServer:
    """Thin WSGI socket wrapper (powered by Werkzeug) for live HTTP integration tests."""

    def __init__(self, server_address: tuple[str, int], _handler_cls: Any, service: RunCoachService):
        self.service = service
        self.app = create_app(service)
        host, port = server_address
        self._srv = make_server(host, port, self.app, threaded=True)
        self.server_address = (self._srv.server_address[0], self._srv.server_port)

    @property
    def server_port(self) -> int:
        return int(self._srv.server_port)

    def serve_forever(self) -> None:
        self._srv.serve_forever()

    def shutdown(self) -> None:
        self._srv.shutdown()

    def server_close(self) -> None:
        self._srv.server_close()


def run_server(settings: Settings | None = None) -> None:
    configure_logging()
    cfg = settings or get_settings()
    svc = RunCoachService(settings=cfg)
    app = create_app(svc)
    log.info("RunCoach web server listening on http://%s:%s", cfg.web_host, cfg.web_port)
    serve(app, host=cfg.web_host, port=cfg.web_port, threads=8)


__all__ = [
    "SESSION_COOKIE",
    "RunCoachHandler",
    "RunCoachHTTPServer",
    "create_app",
    "run_server",
]


if __name__ == "__main__":
    run_server()
