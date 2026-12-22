"""Backward-compatible re-export — canonical implementation lives in `coach.nl_parser`."""

from coach.nl_parser import (  # noqa: F401
    FULL_DAY_NAMES,
    NL_DAY_MAP,
    SHORT_SAFE_DAYS,
    ParsedIntent,
    parse_dutch_message,
)
