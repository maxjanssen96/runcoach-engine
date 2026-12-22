"""Backward-compatible re-export — canonical implementation lives in `coach.claude`."""

from coach.claude import (  # noqa: F401
    API_URL,
    API_VERSION,
    HISTORY_MESSAGES,
    MAX_TOOL_ROUNDS,
    TOOLS,
    ClaudeCoach,
    is_configured,
)
