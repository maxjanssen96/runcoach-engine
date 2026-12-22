"""Evidence-based Autonomic Wellness & Biometrics Engine v2 (EWMA HRV · RHR · Sleep · Respiration · Steps).

Scientific foundations:
- EWMA HRV-Guided Training (Williams et al. 2017; Nuuttila; Javaloyes; Flatt; Plews 2014; Vesterinen 2016):
  Uses an outlier-resistant Exponentially Weighted Moving Average (EWMA, tau = 3.0d) in ln(HRV) space
  evaluated against a Winsorized 60-day personal baseline & SWC (±0.5 SD), plus 2-day rebound detection.
  Eliminates the flat-7d-SMA lag/eclipse artifact where a weekend alcohol dip or sensor outlier penalizes
  the athlete 4-6 days later after recovery is already complete.
- Apple Watch SDNN vs Garmin rMSSD Noise Calibration (Altini / HRV4Training; Buchheit 2014):
  Accounts for higher day-to-day measurement noise in opportunistic Apple Watch SDNN vs standardized rMSSD
  using multi-marker coherence (HRV + RHR + sleep + respiration).
- Acute 1-Night Sleep Loss vs Chronic Sleep Debt (Craven et al. 2022; Fullagar 2015; Walsh 2021 BJSM;
  Milewski 2014; Saner 2020):
  Separates an isolated short night (<5.5h) or isolated 1-day RHR spike (e.g. alcohol, Pietilä 2018;
  Barnes 2014) -> Day-0-only acute caution (no weekly volume cut!) from multi-day sleep debt (<6.0h/3d)
  or sustained multi-day autonomic suppression -> 2-day (yellow) or week-0 (red) protection.
- Nocturnal Respiratory Rate Illness Detection (Miller et al. 2020):
  Flags >= +1.5 rpm (+2.0 SD) above baseline combined with HR/HRV stress as an early illness warning.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from models import WellnessDay


@dataclass
class WellnessSummary:
    as_of: date
    has_data: bool = False
    days_available: int = 0
    hrv_type: str = ""  # "rMSSD" or "SDNN"

    # HRV (ms)
    hrv_latest: float | None = None
    hrv_7d_avg: float | None = None
    hrv_ewma: float | None = None
    hrv_baseline_60d: float | None = None
    hrv_sd_60d: float | None = None
    hrv_swc_low: float | None = None
    hrv_swc_high: float | None = None
    hrv_z_7d: float | None = None  # EWMA z-score in ln-space (kept name for compatibility)
    hrv_cv_7d_pct: float | None = None  # 7-day ln(HRV) coefficient of variation (Flatt & Esco 2016)

    # Resting HR (bpm)
    rhr_latest: float | None = None
    rhr_7d_avg: float | None = None
    rhr_baseline_60d: float | None = None
    rhr_sd_60d: float | None = None
    rhr_delta: float | None = None  # latest - baseline
    rhr_2d_delta: float | None = None  # sustained 2-day delta vs baseline
    calibrated_hr_rest: int | None = None  # 15th percentile 60d

    # Sleep (hours)
    sleep_latest_h: float | None = None
    sleep_3d_avg_h: float | None = None
    sleep_7d_avg_h: float | None = None
    sleep_baseline_60d_h: float | None = None

    # Respiration (rpm), SpO2 (%), Steps
    resp_latest: float | None = None
    resp_baseline_60d: float | None = None
    resp_delta: float | None = None
    spo2_latest: float | None = None
    steps_yesterday: int | None = None
    steps_7d_avg: int | None = None
    steps_baseline_60d: int | None = None

    # Integrated decision outputs for RunCoach Engine
    recovery_score: float = 84.0  # 0..100
    status_band: str = "green"  # green, yellow, red
    intensity_allowed: bool = True  # False = RED: substitute hard work in week 0 with easy/recovery
    high_intensity_allowed: bool = True  # False = YELLOW/RED: postpone VO2max/Threshold for caution_horizon_days
    acute_today_only: bool = False  # True = isolated 1-night short sleep or 1-day RHR spike -> Day 0 caution only!
    caution_horizon_days: int = 0  # 0 = none, 0 (with acute_today_only) = Day 0, 2 = Yellow (days 0..2), 7 = Red (week 0)
    volume_multiplier: float = 1.0  # 0.75..1.0
    injury_risk_delta: float = 0.0  # 0.0..+0.16
    illness_warning: bool = False
    flags: list[str] = field(default_factory=list)
    acute_flags: list[str] = field(default_factory=list)
    coach_note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat(),
            "has_data": self.has_data,
            "days_available": self.days_available,
            "hrv_type": self.hrv_type,
            "hrv_latest": round(self.hrv_latest, 1) if self.hrv_latest is not None else None,
            "hrv_7d_avg": round(self.hrv_7d_avg, 1) if self.hrv_7d_avg is not None else None,
            "hrv_ewma": round(self.hrv_ewma, 1) if self.hrv_ewma is not None else None,
            "hrv_baseline_60d": round(self.hrv_baseline_60d, 1) if self.hrv_baseline_60d is not None else None,
            "hrv_swc_low": round(self.hrv_swc_low, 1) if self.hrv_swc_low is not None else None,
            "hrv_swc_high": round(self.hrv_swc_high, 1) if self.hrv_swc_high is not None else None,
            "hrv_z_7d": round(self.hrv_z_7d, 2) if self.hrv_z_7d is not None else None,
            "hrv_cv_7d_pct": round(self.hrv_cv_7d_pct, 2) if self.hrv_cv_7d_pct is not None else None,
            "rhr_latest": round(self.rhr_latest, 1) if self.rhr_latest is not None else None,
            "rhr_7d_avg": round(self.rhr_7d_avg, 1) if self.rhr_7d_avg is not None else None,
            "rhr_baseline_60d": round(self.rhr_baseline_60d, 1) if self.rhr_baseline_60d is not None else None,
            "rhr_delta": round(self.rhr_delta, 1) if self.rhr_delta is not None else None,
            "rhr_2d_delta": round(self.rhr_2d_delta, 1) if self.rhr_2d_delta is not None else None,
            "calibrated_hr_rest": self.calibrated_hr_rest,
            "sleep_latest_h": round(self.sleep_latest_h, 2) if self.sleep_latest_h is not None else None,
            "sleep_3d_avg_h": round(self.sleep_3d_avg_h, 2) if self.sleep_3d_avg_h is not None else None,
            "sleep_7d_avg_h": round(self.sleep_7d_avg_h, 2) if self.sleep_7d_avg_h is not None else None,
            "sleep_baseline_60d_h": round(self.sleep_baseline_60d_h, 2) if self.sleep_baseline_60d_h is not None else None,
            "resp_latest": round(self.resp_latest, 1) if self.resp_latest is not None else None,
            "resp_baseline_60d": round(self.resp_baseline_60d, 1) if self.resp_baseline_60d is not None else None,
            "spo2_latest": round(self.spo2_latest, 1) if self.spo2_latest is not None else None,
            "steps_yesterday": self.steps_yesterday,
            "steps_7d_avg": self.steps_7d_avg,
            "recovery_score": round(self.recovery_score, 0),
            "status_band": self.status_band,
            "intensity_allowed": self.intensity_allowed,
            "high_intensity_allowed": self.high_intensity_allowed,
            "acute_today_only": self.acute_today_only,
            "caution_horizon_days": self.caution_horizon_days,
            "volume_multiplier": round(self.volume_multiplier, 2),
            "injury_risk_delta": round(self.injury_risk_delta, 2),
            "illness_warning": self.illness_warning,
            "flags": list(self.flags),
            "acute_flags": list(self.acute_flags),
            "coach_note": self.coach_note,
        }


def _mad_scaled(vals: list[float], floor: float = 1.0) -> float:
    """Outlier-resistant scaled Median Absolute Deviation (1.4826 * MAD ≈ SD under normality)."""
    if len(vals) < 3:
        return floor
    med = statistics.median(vals)
    return max(floor, 1.4826 * statistics.median([abs(x - med) for x in vals]))


def _percentile(vals: list[float], pct: float) -> float:
    s = sorted(vals)
    if not s:
        return 0.0
    idx = max(0, min(len(s) - 1, int(round(pct * (len(s) - 1)))))
    return s[idx]


def analyze_wellness(
    wellness_days: list[WellnessDay],
    as_of: date,
) -> WellnessSummary:
    """Evaluate 60-day autonomic biometrics (EWMA HRV, sustained RHR, Sleep, Respiration) as of `as_of`."""
    summary = WellnessSummary(as_of=as_of)
    valid = sorted(
        (w for w in wellness_days if w.wellness_date <= as_of),
        key=lambda w: w.wellness_date,
    )
    if not valid:
        return summary

    # Require at least one reading within last 14 days to consider biometrics active
    recent_14 = [w for w in valid if (as_of - w.wellness_date).days <= 14]
    if not recent_14:
        return summary

    win_60 = [w for w in valid if 0 <= (as_of - w.wellness_date).days <= 60]
    win_14 = [w for w in valid if 0 <= (as_of - w.wellness_date).days <= 13]
    win_7 = [w for w in valid if 0 <= (as_of - w.wellness_date).days <= 6]
    win_3 = [w for w in valid if 0 <= (as_of - w.wellness_date).days <= 2]
    win_2 = [w for w in valid if 0 <= (as_of - w.wellness_date).days <= 1]

    summary.has_data = True
    summary.days_available = len(win_60)

    # ---- 1. HRV: Winsorized 60d baseline (MAD-robust) + EWMA (tau=3.0d) + Rebound + 7d ln(HRV) CV ----
    hrv_60_items = [(w.wellness_date, w.hrv_ms, w.hrv_type) for w in win_60 if w.hrv_ms and w.hrv_ms > 5]
    is_sdnn = False
    hrv_rebounded = False
    hrv_cv_elevated = False
    if hrv_60_items:
        summary.hrv_type = next((t for _, _, t in reversed(hrv_60_items) if t), "HRV")
        is_sdnn = "sdnn" in summary.hrv_type.lower()
        hrv_vals_60 = [v for _, v, _ in hrv_60_items]
        hrv_7_vals = [w.hrv_ms for w in win_7 if w.hrv_ms and w.hrv_ms > 5]
        hrv_3_vals = [w.hrv_ms for w in win_3 if w.hrv_ms and w.hrv_ms > 5]
        summary.hrv_latest = hrv_3_vals[-1] if hrv_3_vals else (hrv_7_vals[-1] if hrv_7_vals else None)
        summary.hrv_7d_avg = statistics.mean(hrv_7_vals) if hrv_7_vals else summary.hrv_latest

        if len(hrv_vals_60) >= 10:
            ln_60 = [math.log(v) for v in hrv_vals_60]
            med_ln = statistics.median(ln_60)
            raw_sd = _mad_scaled(ln_60, floor=0.08)
            # Winsorize extreme sensor glitches/fever spikes before baseline computation (prevents baseline drift)
            wins_60 = [max(med_ln - 2.5 * raw_sd, min(med_ln + 2.5 * raw_sd, x)) for x in ln_60]
            mu_ln = statistics.mean(wins_60)
            sd_ln = max(0.08, statistics.stdev(wins_60))
            summary.hrv_baseline_60d = math.exp(mu_ln)
            summary.hrv_sd_60d = statistics.stdev(hrv_vals_60)
            # Smallest Worthwhile Change (SWC) = ±0.5 SD in ln-space (Plews et al. 2014)
            swc_low_ln = mu_ln - 0.5 * sd_ln
            summary.hrv_swc_low = math.exp(swc_low_ln)
            summary.hrv_swc_high = math.exp(mu_ln + 0.5 * sd_ln)

            # Outlier-resistant EWMA (tau = 3.0d, half-life ~2.1d; Williams et al. 2017 / Nuuttila)
            hrv_14 = [(w.wellness_date, w.hrv_ms) for w in win_14 if w.hrv_ms and w.hrv_ms > 5]
            if hrv_14:
                tau = 3.0
                num = 0.0
                den = 0.0
                for d_i, v_i in hrv_14:
                    age = (as_of - d_i).days
                    w_decay = math.exp(-age / tau)
                    ln_v = max(mu_ln - 2.5 * sd_ln, min(mu_ln + 2.5 * sd_ln, math.log(v_i)))
                    num += w_decay * ln_v
                    den += w_decay
                ewma_ln = num / den
                summary.hrv_ewma = math.exp(ewma_ln)
                summary.hrv_z_7d = (ewma_ln - mu_ln) / sd_ln

                # Rapid rebound check: if latest reading is already back at/above 60d mean,
                # OR last 2 readings within 3d are both back inside SWC, old dips are resolved.
                recent_ln = [math.log(v) for d_i, v in hrv_14 if (as_of - d_i).days <= 3]
                if len(recent_ln) >= 2 and recent_ln[-1] >= swc_low_ln and recent_ln[-2] >= swc_low_ln:
                    hrv_rebounded = True
                elif len(recent_ln) >= 1 and recent_ln[-1] >= mu_ln:
                    hrv_rebounded = True

            # 7-day ln(HRV) CV autonomic instability marker (Flatt & Esco 2016 / Altini)
            if len(hrv_7_vals) >= 5:
                ln_7 = [math.log(v) for v in hrv_7_vals]
                m7 = statistics.mean(ln_7)
                if m7 > 0:
                    hrv_cv_7d = (statistics.stdev(ln_7) / m7) * 100.0
                    summary.hrv_cv_7d_pct = hrv_cv_7d
                    base_cv = (sd_ln / max(1.0, mu_ln)) * 100.0
                    cv_thresh = max(6.8 if is_sdnn else 5.0, base_cv * 1.45)
                    if hrv_cv_7d >= cv_thresh and (summary.hrv_z_7d or 0.0) < -0.35:
                        hrv_cv_elevated = True

    # ---- 2. Sleep-Validated & MAD-Robust Resting Heart Rate (eliminates daytime pre-run spikes!) ----
    sleep_rhr_60 = [
        w.resting_hr
        for w in win_60
        if w.resting_hr and 35 <= w.resting_hr <= 95 and w.sleep_secs and w.sleep_secs >= 3600
    ]
    all_rhr_60 = [w.resting_hr for w in win_60 if w.resting_hr and 35 <= w.resting_hr <= 95]
    has_sleep_anchor = len(sleep_rhr_60) >= 7
    ref_pool = sleep_rhr_60 if has_sleep_anchor else all_rhr_60
    rhr_anchor_med = statistics.median(ref_pool) if ref_pool else None
    rhr_anchor_mad = _mad_scaled(ref_pool, floor=1.5) if len(ref_pool) >= 5 else 3.0

    def _valid_rhr(w: WellnessDay) -> bool:
        if not w.resting_hr or not (35 <= w.resting_hr <= 95):
            return False
        if not (w.sleep_secs and w.sleep_secs >= 3600):
            # Reject daytime / pre-run watch-only RHR artifacts when watch wasn't worn overnight
            if w.resting_hr >= 76.0 and (
                rhr_anchor_med is None or w.resting_hr > rhr_anchor_med + max(9.0, 3.0 * rhr_anchor_mad)
            ):
                return False
            if has_sleep_anchor and rhr_anchor_med is not None and w.resting_hr > rhr_anchor_med + max(12.0, 3.5 * rhr_anchor_mad):
                return False
        return True

    rhr_60_vals = [w.resting_hr for w in win_60 if _valid_rhr(w)]
    rhr_two_days_elevated = False
    if rhr_60_vals:
        rhr_7_vals = [w.resting_hr for w in win_7 if _valid_rhr(w)]
        rhr_2_items = [(w.wellness_date, w.resting_hr) for w in win_2 if _valid_rhr(w)]
        rhr_3_items = [(w.wellness_date, w.resting_hr) for w in win_3 if _valid_rhr(w)]
        rhr_2_vals = [v for _, v in rhr_2_items]
        rhr_3_vals = [v for _, v in rhr_3_items]
        summary.rhr_latest = rhr_2_vals[-1] if rhr_2_vals else (rhr_3_vals[-1] if rhr_3_vals else (rhr_7_vals[-1] if rhr_7_vals else None))
        summary.rhr_7d_avg = statistics.mean(rhr_7_vals) if rhr_7_vals else summary.rhr_latest
        if len(rhr_60_vals) >= 10:
            base_pool = sleep_rhr_60 if len(sleep_rhr_60) >= 10 else rhr_60_vals
            summary.rhr_baseline_60d = statistics.median(base_pool)
            summary.rhr_sd_60d = _mad_scaled(base_pool, floor=1.5)
            if (rhr_2_vals or rhr_3_vals) and summary.rhr_latest is not None:
                summary.rhr_delta = summary.rhr_latest - summary.rhr_baseline_60d
                # Require 2 consecutive calendar days (gap == 1d) ending within 1 day of as_of for sustained RHR elevation
                if (
                    len(rhr_3_items) >= 2
                    and (rhr_3_items[-1][0] - rhr_3_items[-2][0]).days == 1
                    and (as_of - rhr_3_items[-1][0]).days <= 1
                ):
                    rhr_2d = [rhr_3_items[-2][1], rhr_3_items[-1][1]]
                    summary.rhr_2d_delta = statistics.mean(rhr_2d) - summary.rhr_baseline_60d
                    rhr_two_days_elevated = (min(rhr_2d) - summary.rhr_baseline_60d) >= 2.5
                else:
                    # Single or non-consecutive reading -> treat as acute unless extreme
                    summary.rhr_2d_delta = summary.rhr_delta * 0.6
        if len(rhr_60_vals) >= 14:
            p_pool = sleep_rhr_60 if len(sleep_rhr_60) >= 14 else rhr_60_vals
            cal_rhr = int(round(_percentile(p_pool, 0.15)))
            summary.calibrated_hr_rest = max(38, min(75, cal_rhr))

    # ---- 3. Sleep Duration (hours: today acute vs 3d & 7d chronic debt) ----
    slp_60_h = [w.sleep_secs / 3600.0 for w in win_60 if w.sleep_secs and w.sleep_secs >= 1800]
    sleep_today_h: float | None = None
    if slp_60_h:
        slp_7_h = [w.sleep_secs / 3600.0 for w in win_7 if w.sleep_secs and w.sleep_secs >= 1800]
        slp_3_h = [w.sleep_secs / 3600.0 for w in win_3 if w.sleep_secs and w.sleep_secs >= 1800]
        slp_2_h = [w.sleep_secs / 3600.0 for w in win_2 if w.sleep_secs and w.sleep_secs >= 1800]
        sleep_today_h = next(
            (w.sleep_secs / 3600.0 for w in reversed(valid) if w.wellness_date == as_of and w.sleep_secs and w.sleep_secs >= 1800),
            None,
        )
        summary.sleep_latest_h = sleep_today_h if sleep_today_h is not None else (slp_2_h[-1] if slp_2_h else (slp_7_h[-1] if slp_7_h else None))
        summary.sleep_3d_avg_h = statistics.mean(slp_3_h) if slp_3_h else summary.sleep_latest_h
        summary.sleep_7d_avg_h = statistics.mean(slp_7_h) if slp_7_h else summary.sleep_latest_h
        if len(slp_60_h) >= 7:
            summary.sleep_baseline_60d_h = statistics.median(slp_60_h)

    # ---- 4. Nocturnal Respiration Rate (early illness marker, <=1d recency, MAD-robust) & SpO2 ----
    resp_60 = [w.respiration_rpm for w in win_60 if w.respiration_rpm and 6.0 <= w.respiration_rpm <= 30.0]
    resp_z = 0.0
    resp_2d_elevated = False
    if resp_60:
        resp_2 = [w.respiration_rpm for w in win_2 if w.respiration_rpm and 6.0 <= w.respiration_rpm <= 30.0]
        resp_3 = [w.respiration_rpm for w in win_3 if w.respiration_rpm and 6.0 <= w.respiration_rpm <= 30.0]
        summary.resp_latest = resp_2[-1] if resp_2 else None
        if len(resp_60) >= 10:
            summary.resp_baseline_60d = statistics.median(resp_60)
            resp_sd = _mad_scaled(resp_60, floor=0.45)
            if resp_2:
                summary.resp_delta = resp_2[-1] - summary.resp_baseline_60d
                resp_z = summary.resp_delta / resp_sd
            if len(resp_3) >= 2:
                resp_2d_elevated = (min(resp_3[-2], resp_3[-1]) - summary.resp_baseline_60d) >= 1.2

    spo2_3 = [w.spo2_pct for w in win_3 if w.spo2_pct]
    if spo2_3:
        summary.spo2_latest = spo2_3[-1]

    # ---- 5. Daily Steps (non-exercise leg load context) ----
    steps_60 = [w.steps for w in win_60 if w.steps and w.steps > 200]
    if steps_60:
        steps_7 = [w.steps for w in win_7 if w.steps and w.steps > 200]
        summary.steps_baseline_60d = int(round(statistics.median(steps_60)))
        summary.steps_7d_avg = int(round(statistics.mean(steps_7))) if steps_7 else summary.steps_baseline_60d
        yest = next((w.steps for w in valid if w.wellness_date == as_of - timedelta(days=1) and w.steps), None)
        summary.steps_yesterday = yest

    # ---- 6. Composite Autonomic Recovery Score & Dual-Scope Decision Rules ----
    score = 86.0
    flags: list[str] = []
    acute_flags: list[str] = []
    notes: list[str] = []
    acute_notes: list[str] = []
    hrv_suppressed = False
    rhr_sustained = False
    chronic_sleep_debt = False

    # A. EWMA HRV (noise-adjusted for SDNN vs rMSSD + multi-marker coherence + 7d CV; Buchheit 2014 / Flatt 2016)
    if summary.hrv_z_7d is not None and not hrv_rebounded:
        severe_thr = -1.15 if is_sdnn else -1.00
        mild_thr = -0.85 if is_sdnn else -0.55
        corroborated = (
            (rhr_two_days_elevated and summary.rhr_2d_delta is not None and summary.rhr_2d_delta >= 3.0)
            or (summary.sleep_3d_avg_h is not None and summary.sleep_3d_avg_h < 6.2)
            or (summary.resp_delta is not None and summary.resp_delta >= 1.0)
            or hrv_cv_elevated
        )
        hrv_disp = summary.hrv_ewma if summary.hrv_ewma is not None else (summary.hrv_7d_avg or 0.0)
        if summary.hrv_z_7d >= 0.35:
            score += 6.0
        elif summary.hrv_z_7d < severe_thr:
            score -= 22.0
            hrv_suppressed = True
            flags.append("HRV-trend onder normaalbereik")
            notes.append(
                f"je gewogen HRV-trend ({hrv_disp:.1f} ms) ligt duidelijk onder je 60d-baseline ({summary.hrv_baseline_60d:.1f} ms)"
            )
        elif summary.hrv_z_7d < mild_thr or (summary.hrv_z_7d < -0.55 and corroborated):
            score -= 12.0
            hrv_suppressed = True
            flags.append("HRV-trend licht verlaagd")
            notes.append(
                f"je gewogen HRV-trend ({hrv_disp:.1f} ms) zakt onder je SWC-band ({summary.hrv_swc_low:.1f} ms)"
            )
        if hrv_cv_elevated and summary.hrv_cv_7d_pct is not None:
            score -= 6.0
            flags.append(f"HRV-instabiliteit (CV {summary.hrv_cv_7d_pct:.1f}%)")
    elif summary.hrv_z_7d is not None and summary.hrv_z_7d >= 0.35:
        score += 6.0

    # B. Resting HR: separate multi-day sustained elevation from isolated 1-day spike (e.g. alcohol!)
    if summary.rhr_delta is not None and summary.rhr_2d_delta is not None:
        if summary.rhr_delta <= -2.0:
            score += 4.0
        elif (rhr_two_days_elevated and summary.rhr_2d_delta >= 6.5) or summary.rhr_delta >= 13.0:
            score -= 26.0
            rhr_sustained = True
            flags.append(f"Aanhoudend hoge rust-HR (+{summary.rhr_2d_delta:.0f} bpm)")
            notes.append(
                f"je rusthartslag ligt meerdere dagen duidelijk boven baseline ({summary.rhr_latest:.0f} vs {summary.rhr_baseline_60d:.0f} bpm)"
            )
        elif rhr_two_days_elevated and summary.rhr_2d_delta >= 4.0:
            score -= 14.0
            rhr_sustained = True
            flags.append(f"Rust-HR verhoogd (+{summary.rhr_2d_delta:.0f} bpm)")
            notes.append(
                f"je rusthartslag ({summary.rhr_latest:.0f} bpm) ligt al 2 dagen verhoogd (+{summary.rhr_2d_delta:.0f} bpm)"
            )
        elif summary.rhr_delta >= 6.0:
            # Isolated 1-day spike (classic post-alcohol / late-night spike; Pietilä 2018 / Barnes 2014)
            acute_flags.append(f"Eenmalige RHR-piek (+{summary.rhr_delta:.0f} bpm)")
            acute_notes.append(
                f"eenmalige rusthartslag-piek (+{summary.rhr_delta:.0f} bpm, bijv. alcohol of late avond)"
            )

    # C. Sleep duration: chronic multi-night sleep debt vs isolated 1-night short sleep (Craven 2022 / Walsh 2021)
    if summary.sleep_3d_avg_h is not None and summary.sleep_3d_avg_h < 6.0:
        score -= 16.0
        chronic_sleep_debt = True
        flags.append(f"Slaapschuld ({summary.sleep_3d_avg_h:.1f}u/3d)")
        notes.append(f"je 3-daags slaapgemiddelde ({summary.sleep_3d_avg_h:.1f}u) is laag")
    elif summary.sleep_7d_avg_h is not None and summary.sleep_7d_avg_h < 6.2:
        score -= 10.0
        chronic_sleep_debt = True
        flags.append(f"Slaapschuld ({summary.sleep_7d_avg_h:.1f}u/7d)")
        notes.append(f"je 7-daags slaapgemiddelde ({summary.sleep_7d_avg_h:.1f}u) is structureel laag")
    elif summary.sleep_latest_h is not None and summary.sleep_latest_h >= 7.8:
        score += 3.0

    if sleep_today_h is not None and sleep_today_h < 5.5 and not chronic_sleep_debt:
        # Isolated single short night: impacts ONLY today's RPE / high-intensity tolerance, NOT the rest of the week!
        acute_flags.append(f"Korte nacht ({sleep_today_h:.1f}u)")
        acute_notes.append(f"eenmalige korte nacht ({sleep_today_h:.1f}u slaap)")

    # D. Refined Respiratory Rate Early Illness Warning (Miller et al. 2020)
    # High sensitivity on true febrile/respiratory spikes without 48h false alarms on single-night alcohol spikes
    if summary.resp_delta is not None and summary.resp_delta >= 1.5 and resp_z >= 2.0:
        score -= 16.0
        flags.append(f"Ademhaling +{summary.resp_delta:.1f}/min")
        extreme_resp = summary.resp_delta >= 2.5 and resp_z >= 3.0
        strong_resp = summary.resp_delta >= 2.0 and resp_z >= 2.5
        hr_stress = (
            rhr_sustained
            or (summary.rhr_delta is not None and summary.rhr_delta >= 4.5)
            or hrv_suppressed
        )
        if (
            extreme_resp
            or (strong_resp and hr_stress)
            or (resp_2d_elevated and hr_stress)
            or (rhr_sustained and summary.resp_delta >= 1.5)
        ):
            summary.illness_warning = True
            score -= 18.0
            notes.append(
                f"verhoogde slaap-ademhaling ({summary.resp_latest:.1f}/min) samen met HR-stress wijst op mogelijk beginnend hersteltekort of griepje"
            )

    # E. Double-whammy interaction (multi-day suppressed HRV + sustained elevated RHR)
    if hrv_suppressed and rhr_sustained:
        score -= 10.0

    # F. Very high non-run daily steps yesterday (mild acute leg-load context)
    if (
        summary.steps_yesterday
        and summary.steps_baseline_60d
        and summary.steps_yesterday >= 14000
        and summary.steps_yesterday >= summary.steps_baseline_60d * 1.9
    ):
        score -= 4.0
        flags.append(f"Veel stappen gisteren ({summary.steps_yesterday:,})".replace(",", "."))

    summary.recovery_score = max(10.0, min(100.0, round(score, 0)))
    summary.flags = flags
    summary.acute_flags = acute_flags

    if (
        summary.illness_warning
        or summary.recovery_score < 48.0
        or (rhr_two_days_elevated and summary.rhr_2d_delta is not None and summary.rhr_2d_delta >= 8.0)
        or (summary.rhr_delta is not None and summary.rhr_delta >= 13.0)
    ):
        summary.status_band = "red"
        summary.intensity_allowed = False
        summary.high_intensity_allowed = False
        summary.acute_today_only = False
        summary.caution_horizon_days = 5 if summary.illness_warning else 4
        summary.volume_multiplier = 0.75
        summary.injury_risk_delta = 0.16
    elif summary.recovery_score < 70.0 or hrv_suppressed or chronic_sleep_debt:
        summary.status_band = "yellow"
        summary.intensity_allowed = True
        summary.high_intensity_allowed = False  # Postpone VO2max/Threshold for days 0..2 only!
        summary.acute_today_only = bool(acute_flags)
        summary.caution_horizon_days = 2
        summary.volume_multiplier = 0.92
        summary.injury_risk_delta = 0.05
    else:
        summary.status_band = "green"
        summary.intensity_allowed = True
        summary.high_intensity_allowed = True
        summary.acute_today_only = bool(acute_flags)
        summary.caution_horizon_days = 0
        summary.volume_multiplier = 1.0
        summary.injury_risk_delta = 0.0

    if summary.status_band == "red":
        lead = "; ".join(notes[:2]) or "verhoogde autonome belasting"
        summary.coach_note = (
            f"Biometrie-bescherming actief: {lead}. "
            "Zware intervallen worden deze week vervangen door lichte aerobe arbeid of rust."
        )
    elif summary.status_band == "yellow":
        lead = "; ".join((notes + acute_notes)[:2]) or "licht verlaagd autonoom herstel"
        summary.coach_note = (
            f"Biometrie-let-op: {lead}. "
            "De komende 2 dagen houdt het algoritme de intensiteit iets beheerster; daarna staat je schema weer normaal."
        )
    elif summary.acute_today_only:
        lead = "; ".join(acute_notes[:2])
        summary.coach_note = (
            f"Biometrie groen ({int(summary.recovery_score)}/100), let op vandaag: {lead}. "
            "Alleen vandaag geen zware VO2max/drempelintervallen; na 1 normale nacht herstel blijft de rest van je week ongewijzigd."
        )
    else:
        summary.coach_note = (
            f"Autonoom herstel sterk ({int(summary.recovery_score)}/100): "
            "HRV-trend, rusthartslag en slaap liggen binnen je normale 60-daagse bereik — klaar voor opbouw."
        )
    return summary
