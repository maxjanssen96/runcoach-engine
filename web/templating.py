"""Jinja2 template environment for RunCoach Web UI (with automatic HTML escaping)."""

from __future__ import annotations

from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup

from web.components import ASSET_VERSION
from web.icons import icon

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"

_jinja_env = Environment(
    loader=FileSystemLoader(str(TEMPLATES_DIR)),
    autoescape=select_autoescape(enabled_extensions=("html", "xml"), default=True),
    trim_blocks=True,
    lstrip_blocks=True,
)
_jinja_env.globals["asset_version"] = ASSET_VERSION
_jinja_env.globals["icon"] = lambda name: Markup(icon(name))


def render_template_str(template_name: str, **context) -> str:
    """Render a Jinja2 template from `web/templates/` into an HTML string."""
    return _jinja_env.get_template(template_name).render(**context)
