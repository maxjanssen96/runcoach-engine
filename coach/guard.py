"""Running-only security scope guard for AI Coach chat and Telegram bot."""

from __future__ import annotations

import re

OFF_TOPIC_SECURITY_RE = re.compile(
    r"\b(docker|kubernetes|systemctl|journalctl|"
    r"sudo|apt(?:-get)?|docker|kubernetes|pct\s+exec|qm\s+guest|ssh\s+|scp\s+|crontab|reboot|shutdown|"
    r"passwd|chmod|chown|iptables|nftables|bash\s+-c|python3?\s+-c|curl\s+|wget\s+|sqlite3|printenv|"
    r"cat\s+/|git\s+(?:push|reset|checkout|status|log)|rm\s+-rf|/etc/|/root/|/mnt/|\.ssh|"
    r"config/env|bot.?token|api.?key|wachtwoord(?:en)?\s+tonen|database\s+wissen)\b",
    re.IGNORECASE,
)

BLOCKED_REQUEST_REPLY = (
    "Ik ben uitsluitend je RunCoach hardloopcoach. Ik kan je alleen helpen met je "
    "hardloopschema, trainingen, tempo's, herstel en horloge-koppeling — niet met "
    "server-, host- of systeemopdrachten."
)


def is_blocked_off_topic_request(user_message: str) -> bool:
    """Reject server/host/system-admin requests before ever invoking an AI backend."""
    return bool(OFF_TOPIC_SECURITY_RE.search(user_message or ""))
