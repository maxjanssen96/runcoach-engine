"""Meldingen & Coach Chat view (Jinja2 template-backed)."""

from __future__ import annotations

import re

from models import Athlete
from web.components import esc
from web.templating import render_template_str


def _format_chat_html(text: str) -> str:
    """Render simple Markdown (**bold**, newlines) safely into HTML for chat bubbles."""
    safe = esc(text)
    safe = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", safe)
    return safe.replace("\n", "<br>")


def render_notifications_view(
    athlete: Athlete,
    messages: list[dict],
    notifications: list[dict],
    sub_count: int,
    vapid_public_key: str,
) -> str:
    formatted_msgs = [
        {
            "is_user": m.get("role") == "user",
            "html": _format_chat_html(str(m.get("content") or "")),
            "ts": str(m.get("created_at") or "")[11:16],
        }
        for m in messages
    ]

    kind_icons = {"morning": "🏃", "weekly": "📅", "run": "⭐", "test": "🔔", "info": "💬"}
    formatted_notifs = [
        {
            "icon": kind_icons.get(str(n.get("kind") or "info"), "🔔"),
            "title": str(n.get("title") or ""),
            "body_html": _format_chat_html(str(n.get("body") or "")),
            "ts": str(n.get("created_at") or "")[:16].replace("T", " "),
            "unread": not n.get("is_read"),
        }
        for n in notifications
    ]

    return render_template_str(
        "components/notifications_view.html",
        athlete=athlete,
        messages=formatted_msgs,
        notifications=formatted_notifs,
        sub_count=sub_count,
        vapid_public_key=vapid_public_key,
    )
