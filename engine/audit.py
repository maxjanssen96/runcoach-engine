"""Automated Algorithm Sanity & Weekly AI Coach Auditor.

Runs deterministic physiological/coaching sanity checks on every athlete's 14-day plan
and optionally invokes Antigravity (agy) every Sunday evening to review whether the
generated runs make real-world coaching sense and identify algorithm improvements.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from config import BASE_DIR, DATA_DIR
from models import Athlete, FitnessSnapshot, PlannedWorkout, format_duration
from service import RunCoachService


AUDITS_DIR = DATA_DIR / "audits"
TG_NOTIFY_BIN = Path.home() / ".local" / "bin" / "tg-notify"


@dataclass
class AuditFinding:
    severity: str  # ok, warning, critical
    code: str
    message: str


def run_sanity_checks(
    athlete: Athlete,
    workouts: list[PlannedWorkout],
    snap: FitnessSnapshot,
) -> list[AuditFinding]:
    """Run deterministic coaching & physiological sanity checks on a 14-day plan."""
    findings: list[AuditFinding] = []
    if not workouts:
        findings.append(
            AuditFinding("warning", "EMPTY_PLAN", "Geen trainingen gepland in de komende 14 dagen.")
        )
        return findings

    def _is_quality(w: PlannedWorkout) -> bool:
        return w.intensity_bucket in ("hard", "assessment") or w.workout_type in (
            "SUB_THRESHOLD_CRUISE",
            "PROGRESSION_RUN",
            "LONG_RUN_STEADY",
        )

    # 1. Hard-session 48h spacing check
    hard_dates = [
        w.scheduled_date
        for w in workouts
        if _is_quality(w)
        or (w.workout_type in ("LONG_RUN", "LONG_RUN_STEADY") and w.total_duration_sec >= 65 * 60)
    ]
    for i in range(1, len(hard_dates)):
        gap = (hard_dates[i] - hard_dates[i - 1]).days
        if gap < 2:
            findings.append(
                AuditFinding(
                    "critical",
                    "HARD_CLUSTERING",
                    f"Twee zware trainingen te dicht op elkaar: {hard_dates[i-1]} en {hard_dates[i]}.",
                )
            )

    # 2. Heat-wave intensity protection
    for w in workouts:
        if "Hittewaarschuwing" in w.weather_note and _is_quality(w):
            findings.append(
                AuditFinding(
                    "warning",
                    "HEAT_INTENSITY",
                    f"Intensieve/assessment sessie '{w.title}' gepland op hittedag ({w.scheduled_date}).",
                )
            )

    # 3. Return-from-break protection
    if snap.days_since_last_run >= 10 and snap.recent_runs_count_28d > 0:
        first_w = workouts[0]
        if _is_quality(first_w):
            findings.append(
                AuditFinding(
                    "critical",
                    "DETRAINING_HARD_START",
                    f"Na {snap.days_since_last_run} dagen pauze start het schema te zwaar met '{first_w.title}'.",
                )
            )

    # 4. Title duration vs sum of steps consistency (handles joint-run titles like "(60 min · +22m solo)")
    for w in workouts:
        m_joint = re.search(r"\((\d+)\s*min\s*·\s*\+\d+m\s+solo\)", w.title)
        if m_joint:
            title_min = int(m_joint.group(1))
        else:
            m = re.search(r"\((\d+)\s*min\)", w.title)
            if not m:
                continue
            title_min = int(m.group(1))
            m_solo = re.search(r"\(\+(\d+)m\s+solo\)", w.title)
            if m_solo:
                title_min += int(m_solo.group(1))
        actual_min = int(round(w.total_duration_sec / 60.0))
        if abs(title_min - actual_min) > 2:
            findings.append(
                AuditFinding(
                    "warning",
                    "DURATION_MISMATCH",
                    f"Titel '{w.title}' wijkt af van echte stapduur ({actual_min} min) op {w.scheduled_date}.",
                )
            )

    # 5. True Time-in-Zone 80/20 intensity balance (Seiler 2010: actual non-easy work time <= 24%, not session count!)
    from engine.optimizer import EASY_TIME_FRACTION

    non_race_ws = [w for w in workouts if w.workout_type != "RACE"]
    tot_train_sec = sum(w.total_duration_sec for w in non_race_ws)
    if len(non_race_ws) >= 3 and tot_train_sec > 0:
        non_easy_sec = sum(
            w.total_duration_sec * (1.0 - EASY_TIME_FRACTION.get(w.workout_type, 1.0 if w.intensity_bucket == "easy" else 0.65))
            for w in non_race_ws
        )
        non_easy_pct = (non_easy_sec / tot_train_sec) * 100.0
        if non_easy_pct > 24.0:
            findings.append(
                AuditFinding(
                    "warning",
                    "INTENSITY_BALANCE",
                    f"Relatief veel intensieve werktijd boven Z2 ({non_easy_pct:.0f}% van geplande looptijd; richtlijn ≤24%).",
                )
            )

    # 6. High injury-risk protection
    if snap.risk_band in ("orange", "red"):
        near_hard = [
            w for w in workouts
            if (w.scheduled_date - snap.snapshot_date).days <= 4
            and _is_quality(w)
        ]
        if near_hard:
            findings.append(
                AuditFinding(
                    "critical",
                    "RISK_UNPROTECTED",
                    f"Harde training gepland binnen 4 dagen ondanks risicoband {snap.risk_band}.",
                )
            )

    # 7. Aerobic efficiency / cardiac drift signal
    if snap.efficiency_trend_pct < -5.0:
        findings.append(
            AuditFinding(
                "warning",
                "CARDIAC_DRIFT",
                f"Aerobic efficiency daalde {snap.efficiency_trend_pct:+.1f}% — let op beginnende vermoeidheid of onjuiste HR-zones.",
            )
        )

    # 8. Nielsen et al. (2025, BJSM) 30-day single-session spike guardrail
    rolling_30d = max(28.0, getattr(snap, "recent_longest_min_30d", 0.0) or 0.0, snap.recent_longest_min_21d)
    for w in workouts:
        if w.workout_type == "RACE":
            continue
        dur_m = w.total_duration_sec / 60.0
        if dur_m > rolling_30d * 1.18 + 1.5:
            findings.append(
                AuditFinding(
                    "warning",
                    "SINGLE_SESSION_SPIKE_30D",
                    f"Sessie '{w.title}' ({dur_m:.0f}m op {w.scheduled_date}) overschrijdt 30d-max ({rolling_30d:.0f}m) met >18%.",
                )
            )
        rolling_30d = max(rolling_30d, dur_m)

    # 9. Objective biometric illness warning 48h rest check
    ws_info = snap.wellness_summary or {}
    if ws_info.get("illness_warning"):
        imminent = [w for w in workouts if 0 <= (w.scheduled_date - snap.snapshot_date).days <= 1 and w.workout_type != "RACE"]
        if imminent:
            findings.append(
                AuditFinding(
                    "critical",
                    "ILLNESS_REST_VIOLATION",
                    f"Training gepland op {imminent[0].scheduled_date} ondanks actief biometrisch ziekte-/koortssignaal.",
                )
            )

    if not findings:
        findings.append(
            AuditFinding(
                "ok",
                "ALL_CHECKS_PASSED",
                f"Alle 9 fysiologische en coach-checks geslaagd ({len(workouts)} geplande trainingen, ACWR {snap.acwr:.2f}).",
            )
        )
    return findings


def _run_ai_review(service: RunCoachService, report_summary: str) -> str:
    """Ask Claude (if configured) or Antigravity (agy) to critically review the weekly plans."""
    from coach.claude import ClaudeCoach, is_configured as claude_configured

    agy_path = Path(service.settings.agy_bin)
    use_claude = claude_configured(service.settings)
    if not use_claude and (not service.settings.agy_enabled or not agy_path.exists()):
        return ""

    prompt = (
        "[Wekelijkse RunCoach Algoritme-Audit — alleen voor admin]\n"
        f"Je bewaakt zelf de kwaliteit van het RunCoach hardloopalgoritme op {BASE_DIR}.\n"
        "Bekijk het onderstaande weekoverzicht van de deterministische checks, recente runs en komende 14 dagen.\n"
        "Geef in max 8 korte bulletpoints in het Nederlands:\n"
        "1. Oordeel: zijn de geplande runs fysiologisch logisch en passend bij het niveau/doel?\n"
        "2. Eventuele opvallende zaken (bijv. zones, volume, variatie, belasting).\n"
        "3. Concreet voorstel voor een algoritme-verbetering (of zeg eerlijk 'geen aanpassing nodig' als alles klopt).\n"
        "Pas nu géén code aan — geef alleen een scherp audit-advies.\n\n"
        f"{report_summary}"
    )
    if use_claude:
        try:
            return ClaudeCoach(service).review(prompt)
        except Exception as exc:
            return f"(AI-review tijdelijk niet beschikbaar: {exc})"
    cmd = [
        str(agy_path),
        "-p",
        prompt,
        "--output-format",
        "json",
        "--model",
        service.settings.agy_model,
        "--print-timeout",
        "120s",
    ]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(BASE_DIR),
            capture_output=True,
            text=True,
            timeout=150,
        )
        for line in reversed(proc.stdout.splitlines()):
            s = line.strip()
            if s.startswith("{") and s.endswith("}"):
                data = json.loads(s)
                return (data.get("response") or "").strip()
    except Exception as exc:
        return f"(AI-review tijdelijk niet beschikbaar: {exc})"
    return ""


def run_full_audit(
    service: RunCoachService,
    include_ai: bool = False,
    notify_max: bool = False,
    as_of: date | None = None,
) -> dict[str, Any]:
    """Run audit across all active athletes, persist JSON report and optionally notify Max."""
    today = as_of or date.today()
    AUDITS_DIR.mkdir(parents=True, exist_ok=True)

    athletes_report: list[dict[str, Any]] = []
    summary_lines: list[str] = [f"RunCoach Audit — {today.isoformat()}"]
    has_issues = False

    for athlete in service.db.list_athletes(active_only=True):
        workouts = service.db.list_planned_workouts(
            athlete.athlete_id, start_date=today, end_date=today + timedelta(days=13)
        )
        if not workouts:
            workouts, snap, _ = service.recalculate_plan(
                athlete.athlete_id,
                as_of=today,
                fetch_weather=False,
                sync_external_calendar=False,
                push_to_watch=False,
            )
        else:
            snap = service.get_snapshot(athlete.athlete_id, as_of=today)

        findings = run_sanity_checks(athlete, workouts, snap)
        if any(f.severity in ("warning", "critical") for f in findings):
            has_issues = True

        recent_acts = service.db.list_activities(
            athlete.athlete_id, since=today - timedelta(days=14), running_only=True
        )
        summary_lines.append(
            f"\nAtleet: {athlete.name} ({athlete.watch_model}, shadow={athlete.shadow_mode}, "
            f"{athlete.preferences.runs_per_week}x/wk, doel={athlete.preferences.goal.goal_type})"
        )
        summary_lines.append(
            f"Metrics: CTL={snap.ctl:.1f}, ATL={snap.atl:.1f}, ACWR={snap.acwr:.2f} ({snap.risk_band}), VDOT={athlete.vdot:.1f}"
        )
        summary_lines.append(f"Recente runs (14d): {len(recent_acts)}")
        for a in recent_acts[-4:]:
            summary_lines.append(
                f"  * {a.run_date}: {a.distance_m/1000:.1f}km in {format_duration(a.moving_time_sec)}, HR={a.avg_hr or '-'}"
            )
        summary_lines.append("Komende 14 dagen:")
        for w in workouts:
            summary_lines.append(
                f"  - {w.scheduled_date}: {w.title} ({w.phase}, load {w.estimated_load:.0f})"
            )
        summary_lines.append("Checks:")
        for f in findings:
            summary_lines.append(f"  [{f.severity.upper()}] {f.code}: {f.message}")

        athletes_report.append(
            {
                "athlete_id": athlete.athlete_id,
                "name": athlete.name,
                "shadow_mode": athlete.shadow_mode,
                "ctl": snap.ctl,
                "atl": snap.atl,
                "acwr": snap.acwr,
                "risk_band": snap.risk_band,
                "vdot": athlete.vdot,
                "planned_count": len(workouts),
                "recent_runs_14d": len(recent_acts),
                "findings": [asdict(f) for f in findings],
            }
        )

    summary_text = "\n".join(summary_lines)
    ai_review = _run_ai_review(service, summary_text) if include_ai else ""

    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "as_of": today.isoformat(),
        "has_issues": has_issues,
        "athletes": athletes_report,
        "ai_review": ai_review,
    }

    (AUDITS_DIR / f"{today.isoformat()}.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    (AUDITS_DIR / "latest.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    if notify_max and TG_NOTIFY_BIN.exists():
        status_icon = "⚠️" if has_issues else "✅"
        lines = [f"{status_icon} Wekelijkse RunCoach Algoritme-Audit ({today.isoformat()}):"]
        for ar in athletes_report:
            f_str = "; ".join(f["message"] for f in ar["findings"])
            lines.append(f"• {ar['name']}: ACWR {ar['acwr']:.2f} ({ar['risk_band']}) — {f_str}")
        if ai_review:
            lines.append("\n🧠 Coach-review:\n" + ai_review[:1800])
        try:
            subprocess.run(
                [
                    str(TG_NOTIFY_BIN),
                    "--title",
                    "RunCoach Algoritme-Audit",
                    "\n".join(lines),
                ],
                timeout=20,
                check=False,
            )
        except Exception:
            pass

    return report


def load_latest_audit() -> dict[str, Any] | None:
    p = AUDITS_DIR / "latest.json"
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None
