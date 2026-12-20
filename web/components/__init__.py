"""Shared UI primitives — Authentic TrainAsONE Visual Components (Step Chart, Pace Range Sliders, Arc Gauge)."""

from __future__ import annotations

import html
import math
from models import WEEKDAY_CODES, WEEKDAY_NL, Activity, PlannedWorkout, format_duration, format_pace
from web.analytics import flatten_workout_segments
from web.icons import icon

ASSET_VERSION = "v6.8"

MONTH_NL = [
    "", "jan", "feb", "mrt", "apr", "mei", "jun",
    "jul", "aug", "sep", "okt", "nov", "dec",
]

MONTH_FULL_NL = [
    "", "januari", "februari", "maart", "april", "mei", "juni",
    "juli", "augustus", "september", "oktober", "november", "december",
]

RISK_META = {
    "green": ("var(--green)", "pill-green", "Laag risico"),
    "yellow": ("var(--amber)", "pill-amber", "Matig risico"),
    "orange": ("var(--brand)", "pill-brand", "Verhoogd"),
    "red": ("var(--red)", "pill-red", "Hoog risico"),
}

# Authentic TrainAsONE workout bucket semantics
BUCKET_META = {
    "easy": ("#43A047", "pill-green", "Economy / Easy"),
    "moderate": ("#E55317", "pill-brand", "Sub-Threshold / Tempo"),
    "hard": ("#E53935", "pill-red", "Interval / Snel"),
    "assessment": ("#2D4A77", "pill-navy", "Assessment"),
}


def esc(val: object) -> str:
    return html.escape(str(val if val is not None else ""))


def format_race_time(sec: int) -> str:
    if not sec or sec <= 0:
        return "—"
    h, rem = divmod(int(sec), 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def format_race_pace(sec: int, dist_km: float) -> str:
    if not sec or sec <= 0 or dist_km <= 0:
        return ""
    return f"{format_pace(sec / dist_km)}"


def _fmt_mmss(sec: int) -> str:
    m, s = divmod(max(0, int(sec)), 60)
    return f"{m:02d}:{s:02d}"


def _step_count_label(w: PlannedWorkout) -> str:
    top_n = len(w.steps)
    flat_n = sum(max(1, s.repeat) * len(s.substeps) if s.substeps else 1 for s in w.steps)
    if flat_n != top_n:
        return f"{top_n} ({flat_n}) Stappen"
    return f"{top_n} Stappen"


def render_profile_bar(workout: PlannedWorkout, small: bool = False, show_count: bool = True) -> str:
    """Render authentic TrainAsONE grey-backed proportional workout step chart (like web_4.jpg)."""
    segs = flatten_workout_segments(workout)
    bars = []
    for seg in segs:
        dur = format_duration(seg["duration_sec"])
        title = esc(f"{seg['label']} ({dur})")
        bars.append(
            f"<div class='tao-seg' title='{title}' "
            f"style='width:{seg['width_pct']}%;height:{seg['height_pct']}%;background:{seg['color']}'></div>"
        )
    if small:
        return f"<div class='tao-pbar-sm'>{''.join(bars)}</div>"

    count_html = f"<span class='tao-steps-cnt tnum'>{_step_count_label(workout)}</span>" if show_count else ""
    return (
        f"<div class='tao-chart-strip'>"
        f"{count_html}"
        f"<div class='tao-pbar'>{''.join(bars)}</div>"
        f"</div>"
    )


def _step_square_color(s) -> str:
    lbl = (s.label or "").lower()
    if s.step_type in ("warmup", "cooldown", "recovery"):
        return "#6DC26F"
    if "stride" in lbl or "snel" in lbl or "maximaal" in lbl or "drempel" in lbl:
        return "#E53935"
    if "sub-threshold" in lbl or "cruise" in lbl:
        return "#E55317"
    if "steady" in lbl:
        return "#F59E0B"
    return "#43A047"


def _render_tao_pace_slider(s, col: str) -> str:
    """Render TrainAsONE's iconic target pace + mini horizontal pace-range slider (slow ---|--- fast)."""
    if s.target_type == "hr_zone" and s.hr_low and s.hr_high:
        mid = (s.hr_low + s.hr_high) // 2
        return (
            f"<div class='tao-step-target'>"
            f"<span class='tao-pace-main tnum'>{mid} bpm</span>"
            f"<div class='tao-slider-wrap'>"
            f"<div class='tao-slider-track'><span class='tao-slider-band' style='left:28%;width:44%;background:{col}'></span><span class='tao-slider-dot' style='left:50%;background:{col}'></span></div>"
            f"<div class='tao-slider-ends tnum'><span>{s.hr_low}</span><span>{s.hr_high}</span></div>"
            f"</div></div>"
        )
    if s.pace_fast_sec and s.pace_slow_sec:
        fast = min(s.pace_fast_sec, s.pace_slow_sec)
        slow = max(s.pace_fast_sec, s.pace_slow_sec)
        mid = int(round((fast + slow) / 2.0))
        # Position indicator on a 4:00 (240s) to 7:30 (450s) visual pace rail (left=slow, right=fast like TAO!)
        def _pos(p_sec: int) -> float:
            frac = (455.0 - float(p_sec)) / (455.0 - 235.0)
            return max(6.0, min(94.0, frac * 100.0))

        p_left = _pos(slow)
        p_right = _pos(fast)
        p_mid = _pos(mid)
        band_w = max(8.0, p_right - p_left)
        return (
            f"<div class='tao-step-target'>"
            f"<span class='tao-pace-main tnum'>{format_pace(mid)}</span>"
            f"<div class='tao-slider-wrap'>"
            f"<div class='tao-slider-track'>"
            f"<span class='tao-slider-band' style='left:{p_left:.1f}%;width:{band_w:.1f}%;background:{col}'></span>"
            f"<span class='tao-slider-dot' style='left:{p_mid:.1f}%;background:{col}'></span>"
            f"</div>"
            f"<div class='tao-slider-ends tnum'><span>{format_pace(slow).replace('/km','')}</span><span>{format_pace(fast).replace('/km','')}</span></div>"
            f"</div></div>"
        )
    return (
        "<div class='tao-step-target'>"
        "<span class='tao-pace-main'>Vrij tempo</span>"
        "</div>"
    )


def _render_single_tao_step(num_txt: str, s) -> str:
    col = _step_square_color(s)
    note_h = f"<div class='tao-step-note'>{esc(s.notes)}</div>" if s.notes else ""
    return (
        f"<div class='tao-step-row'>"
        f"<span class='tao-step-sq tnum' style='background:{col}'>{num_txt}</span>"
        f"<div class='tao-step-mid'>"
        f"<div class='tao-step-dur tnum'>{_fmt_mmss(s.duration_sec)}</div>"
        f"<div class='tao-step-lbl'>{esc(s.label)}</div>"
        f"{note_h}"
        f"</div>"
        f"{_render_tao_pace_slider(s, col)}"
        f"</div>"
    )


def render_steps_list(w: PlannedWorkout) -> str:
    """Render TrainAsONE's iconic step list: colored square numbers, xN repeat bracket & pace sliders."""
    parts = ["<div class='tao-steps'>"]
    for idx, s in enumerate(w.steps, 1):
        if s.substeps:
            sub_html = "".join(
                _render_single_tao_step(f"{idx}.{sub_i}", sub)
                for sub_i, sub in enumerate(s.substeps, 1)
            )
            parts.append(
                f"<div class='tao-repeat-group'>"
                f"<div class='tao-repeat-rail'><span class='tao-repeat-tag tnum'>×{s.repeat}</span></div>"
                f"<div class='tao-repeat-rows'>{sub_html}</div>"
                f"</div>"
            )
        else:
            parts.append(_render_single_tao_step(str(idx), s))
    parts.append("</div>")
    return "".join(parts)


def render_tao_arc_gauge(pct_value: float, label: str, sub_text: str) -> str:
    """Render TrainAsONE-style semi-circular segmented risk/safety gauge (inspired by appstore_6.jpg)."""
    # pct_value is safety 0..100 (higher = greener)
    clamped = max(0.0, min(100.0, pct_value))
    angle_deg = -180.0 + (clamped / 100.0) * 180.0
    # Convert angle to needle tip (cx=90, cy=88, r=58)
    import math
    rad = math.radians(angle_deg)
    nx = 90.0 + 54.0 * math.cos(rad)
    ny = 88.0 + 54.0 * math.sin(rad)

    return f"""<div class="tao-arc-wrap">
      <svg viewBox="0 0 180 102" class="tao-arc-svg" aria-hidden="true">
        <!-- Segmented TAO gauge arc: Red -> Orange -> Yellow -> LightGreen -> Green -->
        <path d="M 18 88 A 72 72 0 0 1 36 41" fill="none" stroke="#E53935" stroke-width="14" stroke-linecap="butt"/>
        <path d="M 38 39 A 72 72 0 0 1 68 19" fill="none" stroke="#F97316" stroke-width="14" stroke-linecap="butt"/>
        <path d="M 71 18 A 72 72 0 0 1 109 18" fill="none" stroke="#FACC15" stroke-width="14" stroke-linecap="butt"/>
        <path d="M 112 19 A 72 72 0 0 1 142 39" fill="none" stroke="#8BC34A" stroke-width="14" stroke-linecap="butt"/>
        <path d="M 144 41 A 72 72 0 0 1 162 88" fill="none" stroke="#43A047" stroke-width="14" stroke-linecap="butt"/>
        <line x1="90" y1="88" x2="{nx:.1f}" y2="{ny:.1f}" stroke="var(--text)" stroke-width="3.2" stroke-linecap="round"/>
        <circle cx="90" cy="88" r="5" fill="var(--text)"/>
      </svg>
      <div class="tao-arc-val tnum">{clamped:.0f}%</div>
      <div class="tao-arc-lbl">{esc(label)}</div>
      <div class="tao-arc-sub">{esc(sub_text)}</div>
    </div>"""


def _arc_path(cx: float, cy: float, r: float, a1_deg: float, a2_deg: float) -> str:
    r1 = math.radians(a1_deg)
    r2 = math.radians(a2_deg)
    x1, y1 = cx + r * math.cos(r1), cy + r * math.sin(r1)
    x2, y2 = cx + r * math.cos(r2), cy + r * math.sin(r2)
    large = 1 if (a2_deg - a1_deg) > 180 else 0
    return f"M {x1:.1f} {y1:.1f} A {r:.1f} {r:.1f} 0 {large} 1 {x2:.1f} {y2:.1f}"


def render_tao_adherence_gauge(pct: float, label: str, large: bool = False) -> str:
    """Render authentic TrainAsONE 9-segment symmetric adherence gauge centered on 100%."""
    # Map 50%..150% onto 144deg..396deg (252-degree sweep, 100% straight up at 270deg!)
    clamped = max(50.0, min(150.0, float(pct)))
    needle_deg = 144.0 + ((clamped - 50.0) / 100.0) * 252.0
    dev = abs(pct - 100.0)
    has_star = dev <= 15.0

    cx, cy = 100.0, 102.0
    r = 74.0
    sw = 22.0 if large else 24.0

    # 9 symmetric segments matching TrainAsOne's exact color arc (red->orange->yellow->lightgreen->green->...)
    segs = [
        (144.0, 169.5, "#E53935"),
        (171.5, 197.5, "#F97316"),
        (199.5, 224.5, "#FACC15"),
        (226.5, 249.5, "#8BC34A"),
        (251.5, 288.5, "#43A047"),  # 100% green top sweet spot
        (290.5, 313.5, "#8BC34A"),
        (315.5, 340.5, "#FACC15"),
        (342.5, 368.5, "#F97316"),
        (370.5, 396.0, "#E53935"),
    ]
    paths = "".join(
        f"<path d='{_arc_path(cx, cy, r, a1, a2)}' fill='none' stroke='{col}' stroke-width='{sw}' stroke-linecap='butt'/>"
        for a1, a2, col in segs
    )

    # Tapered pointer needle (like TrainAsONE screenshot)
    rad = math.radians(needle_deg)
    perp = rad + math.pi / 2.0
    tip_r = r + (sw * 0.45)
    base_r = r - (sw * 0.65)
    tx, ty = cx + tip_r * math.cos(rad), cy + tip_r * math.sin(rad)
    b1x, b1y = cx + base_r * math.cos(rad) + 5.0 * math.cos(perp), cy + base_r * math.sin(rad) + 5.0 * math.sin(perp)
    b2x, b2y = cx + base_r * math.cos(rad) - 5.0 * math.cos(perp), cy + base_r * math.sin(rad) - 5.0 * math.sin(perp)

    star_svg = (
        "<polygon points='100,52 111,83 144,83 117,102 127,133 100,114 73,133 83,102 56,83 89,83' "
        "fill='#43A047' opacity='0.18'/>"
        if has_star
        else ""
    )

    size_cls = "is-lg" if large else "is-sm"
    val_fs = "28" if large else "31"
    lbl_y = "166" if large else "170"
    lbl_fs = "17" if large else "22"

    return f"""<div class="tao-adh-gauge {size_cls}">
      <svg viewBox="0 0 200 184" class="tao-adh-svg" role="img" aria-label="{esc(label)} {pct:.1f}%">
        {star_svg}
        {paths}
        <polygon points="{tx:.1f},{ty:.1f} {b1x:.1f},{b1y:.1f} {b2x:.1f},{b2y:.1f}" fill="#4b5563" stroke="var(--surface)" stroke-width="1"/>
        <text x="100" y="109" text-anchor="middle" fill="var(--text)" font-size="{val_fs}" font-weight="800" class="tnum">{pct:.1f}%</text>
        <text x="100" y="{lbl_y}" text-anchor="middle" fill="var(--text-2)" font-size="{lbl_fs}" font-weight="700">{esc(label)}</text>
      </svg>
    </div>"""


def render_adherence_card(
    activity: Activity,
    planned: PlannedWorkout,
    adherence,
    title_override: str = "",
) -> str:
    """Render authentic TrainAsONE post-workout adherence card (4-stat strip + 3 gauges + planned vs actual)."""
    wd_nl = WEEKDAY_NL[WEEKDAY_CODES[activity.run_date.weekday()]].capitalize()
    time_str = activity.start_time.strftime("%H:%M") if activity.start_time else ""
    date_line = f"{wd_nl} {activity.run_date.day} {MONTH_NL[activity.run_date.month]} {activity.run_date.year}" + (f" om {time_str}" if time_str else "")
    band_pill = {
        "green": "pill-green",
        "lightgreen": "pill-green",
        "yellow": "pill-amber",
        "orange": "pill-brand",
        "red": "pill-red",
    }.get(adherence.band, "pill-neutral")
    rpe_badge = (
        f"<span class='tao-rpe-sq tnum' title='Gevoel (RPE)'>{activity.perceived_effort}</span>"
        if activity.perceived_effort
        else ""
    )

    plan_pace = format_pace(planned.total_duration_sec / max(0.1, planned.estimated_distance_m / 1000.0))
    act_pace = format_pace(activity.avg_pace_sec_per_km)
    hr_txt = f"{activity.avg_hr:.0f} bpm" if activity.avg_hr else "—"

    return f"""<div class="tao-adh-card">
      <div class="tao-adh-head">
        <div class="tao-adh-title-row">
          <span class="tao-adh-ic">{icon('runner')}</span>
          <div>
            <div class="tao-adh-date">{esc(title_override or date_line)}</div>
            <div class="tao-adh-name">{esc(activity.name or planned.title)}</div>
          </div>
        </div>
        <span class="pill {band_pill} tnum">{esc(adherence.label_nl)} · {adherence.adherence_pct:.1f}%</span>
      </div>

      <div class="tao-adh-meta-row">
        {rpe_badge}
        <span class="pill pill-neutral">{esc(planned.title)}</span>
        <span class="pill pill-teal tnum">CV {activity.training_load:.0f} · Impact {activity.mech_load:.0f}</span>
      </div>

      <div class="tao-adh-stats tnum">
        <div><span class="tao-adh-sk">Duur</span><strong>{format_duration(activity.moving_time_sec)}</strong></div>
        <div><span class="tao-adh-sk">Afstand</span><strong>{activity.distance_m/1000:.2f} km</strong></div>
        <div><span class="tao-adh-sk">Tempo</span><strong>{act_pace}</strong></div>
        <div><span class="tao-adh-sk">Hartslag</span><strong>{hr_txt}</strong></div>
      </div>

      <div class="tao-adh-gauges">
        <div class="tao-adh-main">
          {render_tao_adherence_gauge(adherence.adherence_pct, "Adherence", large=True)}
        </div>
        <div class="tao-adh-side">
          {render_tao_adherence_gauge(adherence.duration_pct, "Duur", large=False)}
          {render_tao_adherence_gauge(adherence.distance_pct, "Afstand", large=False)}
        </div>
      </div>

      <div class="tao-adh-compare tnum">
        <div><span>Gepland</span><strong>{format_duration(planned.total_duration_sec)} · {planned.estimated_distance_m/1000:.2f} km · {plan_pace}</strong></div>
        <div><span>Uitgevoerd</span><strong>{format_duration(activity.moving_time_sec)} · {activity.distance_m/1000:.2f} km · {act_pace}</strong></div>
      </div>

      {render_stream_breakdown(activity, adherence)}

      <div class="coach-box" style="margin-top:10px">
        <div class="coach-box-title">Uitvoeringsanalyse</div>
        <p>{esc(adherence.feedback_nl)}</p>
      </div>
    </div>"""


def render_activity_card(activity: Activity, title_override: str = "") -> str:
    """Render an authentic TrainAsONE completed-activity card for historical or unplanned runs."""
    wd_nl = WEEKDAY_NL[WEEKDAY_CODES[activity.run_date.weekday()]].capitalize()
    time_str = activity.start_time.strftime("%H:%M") if activity.start_time else ""
    date_line = f"{wd_nl} {activity.run_date.day} {MONTH_NL[activity.run_date.month]} {activity.run_date.year}" + (
        f" om {time_str}" if time_str else ""
    )
    act_pace = format_pace(activity.avg_pace_sec_per_km)
    hr_txt = f"{activity.avg_hr:.0f} bpm" if activity.avg_hr else "—"
    rpe_badge = (
        f"<span class='tao-rpe-sq tnum' title='Gevoel (RPE)'>{activity.perceived_effort}</span>"
        if activity.perceived_effort
        else ""
    )
    src_labels = {
        "intervals": "Intervals.icu",
        "strava": "Strava",
        "strava_archive": "Strava",
        "garmin": "Garmin",
        "manual": "Handmatig",
    }
    src_lbl = src_labels.get((activity.source or "").lower(), activity.source or "Sync")

    chips: list[str] = [f"<span class='pill pill-teal tnum'>CV {activity.training_load:.0f} · Impact {activity.mech_load:.0f}</span>"]
    if activity.max_hr:
        chips.append(f"<span class='pill pill-neutral tnum'>Max HR {activity.max_hr:.0f} bpm</span>")
    if activity.elevation_gain_m and activity.elevation_gain_m >= 5:
        chips.append(f"<span class='pill pill-neutral tnum'>+{activity.elevation_gain_m:.0f} m hoogte</span>")
    if activity.avg_cadence:
        cad = activity.avg_cadence * 2 if activity.avg_cadence < 120 else activity.avg_cadence
        chips.append(f"<span class='pill pill-neutral tnum'>{cad:.0f} spm</span>")

    return f"""<div class="tao-adh-card">
      <div class="tao-adh-head">
        <div class="tao-adh-title-row">
          <span class="tao-adh-ic">{icon('runner')}</span>
          <div>
            <div class="tao-adh-date">{esc(title_override or date_line)}</div>
            <div class="tao-adh-name">{esc(activity.name or 'Hardloopsessie')}</div>
          </div>
        </div>
        <span class="pill pill-green">{esc(src_lbl)}</span>
      </div>

      <div class="tao-adh-meta-row">
        {rpe_badge}
        {''.join(chips)}
      </div>

      <div class="tao-adh-stats tnum">
        <div><span class="tao-adh-sk">Duur</span><strong>{format_duration(activity.moving_time_sec)}</strong></div>
        <div><span class="tao-adh-sk">Afstand</span><strong>{activity.distance_m/1000:.2f} km</strong></div>
        <div><span class="tao-adh-sk">Tempo</span><strong>{act_pace}</strong></div>
        <div><span class="tao-adh-sk">Hartslag</span><strong>{hr_txt}</strong></div>
      </div>
      {render_stream_breakdown(activity)}
    </div>"""


def render_stream_breakdown(activity: Activity, adherence=None) -> str:
    """Render compact step-by-step sub-pace execution & 5-zone HR Time-in-Zone bar from stream metrics."""
    raw = activity.raw_json if isinstance(activity.raw_json, dict) else {}
    steps = (
        adherence.step_execution
        if (adherence is not None and getattr(adherence, "step_execution", None))
        else (raw.get("step_execution") if isinstance(raw.get("step_execution"), list) else [])
    )
    step_adh = (
        adherence.step_adherence_pct
        if (adherence is not None and getattr(adherence, "step_adherence_pct", None) is not None)
        else raw.get("step_adherence_pct")
    )
    hz = (
        adherence.hr_zone_pct
        if (adherence is not None and getattr(adherence, "hr_zone_pct", None))
        else (raw.get("hr_zone_pct") if isinstance(raw.get("hr_zone_pct"), dict) else {})
    )
    if not steps and not hz:
        return ""

    parts: list[str] = []

    if steps:
        rows_html: list[str] = []
        for s in steps:
            lbl = esc(str(s.get("label") or "Stap"))
            act_p = format_pace(s.get("actual_pace_sec")) if s.get("actual_pace_sec") else "—"
            pf = s.get("target_pace_fast")
            ps = s.get("target_pace_slow")
            tgt_p = f"{format_pace(pf)}–{format_pace(ps)}" if (pf and ps) else "vrij"
            hr_s = f"{int(round(float(s['avg_hr'])))} bpm" if s.get("avg_hr") else "—"
            in_pct = s.get("in_target_pct")
            delta_s = s.get("pace_delta_sec")
            st = str(s.get("status") or "open")
            if st == "on_target":
                badge = f"<span class='pill pill-green tnum' title='{in_pct:.0f}% van de tijd binnen doeltempo'>✓ Op tempo</span>" if in_pct is not None else "<span class='pill pill-green'>✓ Op tempo</span>"
            elif st == "too_fast":
                d_lbl = f"{abs(int(delta_s))}s/km te snel" if (delta_s is not None and int(delta_s) < 0) else "Iets te snel"
                badge = f"<span class='pill pill-amber tnum' title='{in_pct:.0f}% binnen doeltempo'>{d_lbl}</span>" if in_pct is not None else f"<span class='pill pill-amber'>{d_lbl}</span>"
            elif st == "too_slow":
                d_lbl = f"{abs(int(delta_s))}s/km te rustig" if (delta_s is not None and int(delta_s) > 0) else "Iets te rustig"
                badge = f"<span class='pill pill-amber tnum' title='{in_pct:.0f}% binnen doeltempo'>{d_lbl}</span>" if in_pct is not None else f"<span class='pill pill-amber'>{d_lbl}</span>"
            elif st == "short":
                badge = "<span class='pill pill-red tnum'>Korter gelopen</span>"
            else:
                badge = "<span class='pill pill-neutral tnum'>Vrij</span>"
            rows_html.append(
                f"<div class='sb-step-row'>"
                f"<div class='sb-step-main'><span class='sb-step-lbl'>{lbl}</span>"
                f"<span class='sb-step-sub tnum'>Doel {esc(tgt_p)}</span></div>"
                f"<div class='sb-step-vals tnum'><strong>{esc(act_p)}</strong><span>{esc(hr_s)}</span>{badge}</div>"
                f"</div>"
            )
        hdr_pill = (
            f"<span class='pill {'pill-green' if float(step_adh) >= 75 else 'pill-amber'} tnum'>{float(step_adh):.0f}% op doel</span>"
            if step_adh is not None
            else ""
        )
        parts.append(
            f"<div class='sb-box'>"
            f"<div class='sb-head'><span>Stap-voor-stap uitvoering</span>{hdr_pill}</div>"
            f"<div class='sb-steps'>{''.join(rows_html)}</div>"
            f"</div>"
        )

    if hz:
        z_meta = [
            ("z1", "Z1", "#60a5fa"),
            ("z2", "Z2", "#22c55e"),
            ("z3", "Z3", "#f59e0b"),
            ("z4", "Z4", "#f97316"),
            ("z5", "Z5", "#ef4444"),
        ]
        segs = []
        leg = []
        for zk, zlbl, zcol in z_meta:
            pct = float(hz.get(zk) or 0.0)
            if pct >= 1.5:
                segs.append(f"<div style='width:{pct:.1f}%;background:{zcol}' title='{zlbl}: {pct:.0f}%'></div>")
            if pct >= 1.0:
                leg.append(f"<span><i style='background:{zcol}'></i>{zlbl} {pct:.0f}%</span>")
        if segs:
            parts.append(
                f"<div class='sb-box'>"
                f"<div class='sb-head'><span>Hartslag Tijd-in-Zone</span><span class='tnum' style='font-size:11.5px;color:var(--text-3)'>Schone stream</span></div>"
                f"<div class='sb-zbar'>{''.join(segs)}</div>"
                f"<div class='sb-zleg tnum'>{''.join(leg)}</div>"
                f"</div>"
            )

    return "".join(parts)


def render_workout_actions(athlete_id: str, d_iso: str) -> str:
    aid = esc(athlete_id)
    return f"""<div class="action-grid">
      <form method="post" action="/actions/move">
        <input type="hidden" name="athlete_id" value="{aid}">
        <input type="hidden" name="from_date" value="{d_iso}">
        <input type="hidden" name="delta_days" value="1">
        <button class="btn btn-pill-outline btn-sm">{icon('arrow_right')} Verplaats +1d</button>
      </form>
      <form method="post" action="/actions/easier">
        <input type="hidden" name="athlete_id" value="{aid}">
        <input type="hidden" name="target_date" value="{d_iso}">
        <button class="btn btn-pill-outline btn-sm">{icon('feather')} Maak lichter</button>
      </form>
      <form method="post" action="/actions/shorter">
        <input type="hidden" name="athlete_id" value="{aid}">
        <input type="hidden" name="target_date" value="{d_iso}">
        <input type="hidden" name="minutes" value="30">
        <button class="btn btn-pill-outline btn-sm">{icon('clock')} Max 30 min</button>
      </form>
      <a class="btn btn-navy btn-sm" href="/api/athletes/{aid}/workouts/{d_iso}/intervals.txt" target="_blank">{icon('download')} Horloge-export</a>
    </div>"""
