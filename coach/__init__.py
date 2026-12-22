"""RunCoach AI Coaching package (decoupled from Telegram & Web transports)."""

from __future__ import annotations

from coach.claude import ClaudeCoach, is_configured as claude_is_configured
from coach.guard import BLOCKED_REQUEST_REPLY, is_blocked_off_topic_request
from coach.nl_parser import ParsedIntent, parse_dutch_message
from coach.service import CoachReply, CoachService

__all__ = [
    "BLOCKED_REQUEST_REPLY",
    "ClaudeCoach",
    "CoachReply",
    "CoachService",
    "ParsedIntent",
    "claude_is_configured",
    "is_blocked_off_topic_request",
    "parse_dutch_message",
]
