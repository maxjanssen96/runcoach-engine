"""Planning & Agenda view — Authentic 2026 TrainAsONE Calendar Strip + Live Inline Day Inspector."""

from __future__ import annotations

from datetime import date, timedelta

from engine.external_sport import (
    estimate_match_loads,
    get_active_break_name,
    get_match_minutes_for_date,
)
from models import (
    LONG_RUN_WEEKEND,
    WEEKDAY_CODES,
    WEEKDAY_NL,
    WEEKDAY_SHORT_NL,
    Activity,
    Athlete,
    DayOverride,
    PlannedWorkout,
    format_duration,
    long_run_days,
)
from web.components import (
    BUCKET_META,
    MONTH_FULL_NL,
    MONTH_NL,
    esc,
    render_activity_card,
    render_adherence_card,
    render_profile_bar,
    render_steps_list,
    render_workout_actions,
)
from web.components.joint import JointChoices, joint_controls
from web.components.route_card import render_route_box
from web.components.warnings import render_warnings
from web.icons import icon


def _tile_glyph(bucket: str) -> str:
    if bucket == "easy":
        return "<span class='tcal-g is-easy'>•••</span>"
    if bucket == "moderate":
        return "<span class='tcal-g is-mod'>⚡</span>"
    if bucket == "hard":
        return "<span class='tcal-g is-hard'>∿</span>"
    return "<span class='tcal-g is-assess'>★</span>"


def _rest_illustration_svg() -> str:
    """Minimalist TAO-style rest day illustration (inspired by appstore_8.jpg)."""
    return """<svg class="tao-rest-svg" viewBox="0 0 180 78" fill="none" aria-hidden="true">
      <ellipse cx="90" cy="68" rx="68" ry="6" fill="var(--surface-subtle)"/>
      <circle cx="42" cy="36" r="14" fill="#A5D6A7" opacity="0.7"/>
      <circle cx="52" cy="42" r="10" fill="#81C784" opacity="0.75"/>
      <rect x="44" y="48" width="4" height="18" rx="2" fill="#8D6E63"/>
      <circle cx="138" cy="34" r="15" fill="#A5D6A7" opacity="0.7"/>
      <circle cx="127" cy="42" r="11" fill="#66BB6A" opacity="0.65"/>
      <rect x="135" y="48" width="4" height="18" rx="2" fill="#8D6E63"/>
      <rect x="66" y="46" width="48" height="6" rx="2" fill="#94A3B8"/>
      <rect x="66" y="54" width="48" height="4" rx="2" fill="#64748B"/>
      <rect x="72" y="58" width="3.5" height="9" rx="1.5" fill="#475569"/>
      <rect x="104.5" y="58" width="3.5" height="9" rx="1.5" fill="#475569"/>
      <circle cx="90" cy="33" r="5" fill="#E55317"/>
      <path d="M84 46 C84 40, 96 40, 96 46 Z" fill="#2D4A77"/>
    </svg>"""


def _render_inline_day_panel(
    athlete: Athlete,
    d: date,
    today: date,
    workout: PlannedWorkout | None,
    ov: DayOverride | None,
    missed_dates: set[date],
    is_selected: bool,
    completed_list: list[tuple] | None = None,
    joint: JointChoices | None = None,
    routes: list[dict] | None = None,
    rungo_enabled: bool = False,
    garmin_enabled: bool = False,
    warnings: list[str] | None = None,
) -> str:
    """Render the TrainAsONE inline day detail + quick override editor for a single calendar date."""
    joint = joint or JointChoices()
    is_joint_day, joint_partner_name = d in joint.by_day, joint.name(d)
    aid = esc(athlete.athlete_id)
    d_iso = d.isoformat()
    wd_code = WEEKDAY_CODES[d.weekday()]
    wd_full = WEEKDAY_NL[wd_code].capitalize()
    date_heading = f"{wd_full} {d.day} {MONTH_NL[d.month]} {d.year}"
    is_past = d < today
    is_today = d == today

    ext = athlete.preferences.external_sport
    match_min = get_match_minutes_for_date(athlete.preferences, d)
    brk_name = get_active_break_name(athlete.preferences, d)
    has_match_ov = d_iso in ext.date_overrides
    completed_list = completed_list or []

    # ---- Left Column: Completed Activity Adherence/Details OR TAO Workout / Voetbal / Rest Card ----
    if completed_list:
        cards_html: list[str] = []
        for c_act, c_plan, c_adh in completed_list:
            if c_plan is not None and c_adh is not None:
                cards_html.append(render_adherence_card(c_act, c_plan, c_adh))
            else:
                cards_html.append(render_activity_card(c_act))
        left_html = f"<div class='tao-stage-main tao-stage-acts'>{''.join(cards_html)}</div>"
    elif workout and not is_past:
        _, b_pill, b_lbl = BUCKET_META.get(workout.intensity_bucket, ("#43A047", "pill-green", "Training"))
        km = workout.estimated_distance_m / 1000.0
        dur_m = f"{workout.total_duration_sec // 60}m"
        sub_bits = [esc(b_lbl)]
        if workout.weather_note:
            sub_bits.append(esc(workout.weather_note))
        if workout.rpe_target:
            sub_bits.append(esc(workout.rpe_target))

        left_html = f"""<div class="tao-stage-main">
          <div class="tao-run-head" style="margin-bottom:10px">
            <div class="tao-run-title-wrap">
              {_tile_glyph(workout.intensity_bucket)}
              <div>
                <h3 class="tao-run-title" style="font-size:18px">{esc(workout.title)}</h3>
                <div class="tao-run-sub">{' · '.join(sub_bits)}</div>
              </div>
            </div>
            <div class="tao-run-metrics tnum">
              <strong>{dur_m}</strong>
              <span class="tao-pipe">|</span>
              <span>{km:.2f} km</span>
            </div>
          </div>

          {render_warnings(warnings)}
          {render_profile_bar(workout)}
          {render_steps_list(workout)}

          <div class="coach-box" style="margin-top:12px">
            <div class="coach-box-title">Coach-toelichting</div>
            <p>{esc(workout.reasoning)}</p>
          </div>

          {render_route_box(athlete, workout, routes or [], rungo_enabled=rungo_enabled, garmin_enabled=garmin_enabled, compact=True)}

          {f'<div style="margin-top:12px">{render_workout_actions(athlete.athlete_id, d_iso)}</div>' if not is_past else ''}
        </div>"""
    elif match_min > 0:
        m_cv, m_mech = estimate_match_loads(match_min, "low_amateur")
        left_html = f"""<div class="tao-stage-main">
          <div class="tao-match-stage">
            <span class="pill pill-teal">Voetbal (Amateur)</span>
            <h3>Wedstrijddag · {match_min} minuten</h3>
            <p>Ongetrackte wedstrijd op normaal veld — automatisch verwerkt als <strong>~{m_cv:.0f} Cardio</strong> en <strong>~{m_mech:.0f} Pezen-impact</strong>. De dag ervoor en 24–48 uur erna worden automatisch beschermd tegen overbelasting.</p>
            <div class="tao-match-stats tnum">
              <div><span>Cardio</span><strong>~{m_cv:.0f}</strong></div>
              <div><span>Pezen-impact</span><strong>~{m_mech:.0f}</strong></div>
              <div><span>Herstelvenster</span><strong>24–48u</strong></div>
            </div>
          </div>
        </div>"""
    else:
        if is_past and d in missed_dates:
            rest_title = "Niet gelopen"
            rest_desc = "Deze geplande training is niet uitgevoerd. Het algoritme heeft je komende weken automatisch opnieuw geoptimaliseerd."
        elif ov and ov.blocked:
            rest_title = "Dag vrij gezet"
            rest_desc = "Je hebt deze dag op 'Niet lopen' gezet. Je kunt rechts met één klik weer kiezen voor Standaard of Wel lopen."
        elif warnings:
            rest_title = "Een rustdag"
            rest_desc = esc(warnings[0])
        elif has_match_ov and ext.date_overrides[d_iso] == 0:
            rest_title = "Geen voetbalwedstrijd · Rustdag"
            rest_desc = "Je hebt de wedstrijd voor deze datum uitgezet. Zet deze dag rechts op 'Wel lopen' als je hier wilt trainen."
        elif brk_name and wd_code == ext.match_weekday:
            rest_title = f"Rustdag · {esc(brk_name)}"
            rest_desc = "Tijdens deze seizoenspauze staat er geen voetbalwedstrijd gepland en mag het schema deze dag gebruiken voor hardlopen."
        else:
            rest_title = "Een rustdag"
            rest_desc = "Rustdagen geven je lichaam de kans om te herstellen en blessures te voorkomen. Ze zijn net zo belangrijk als trainingsdagen."

        left_html = f"""<div class="tao-stage-main">
          <div class="tao-rest-card">
            {_rest_illustration_svg()}
            <h3>{rest_title}</h3>
            <p>{rest_desc}</p>
          </div>
        </div>"""

    # ---- Right Column: Instant Per-Day Settings Form (only for today & future; past days span full width!) ----
    if is_past:
        right_html = ""
    else:
        run_status = "default"
        if ov and ov.blocked:
            run_status = "blocked"
        elif ov and ov.preferred:
            run_status = "preferred"

        max_m_val = str(ov.max_minutes) if (ov and ov.max_minutes is not None) else ""
        min_m_val = str(ov.min_minutes) if (ov and ov.min_minutes is not None) else ""
        cur_type = (ov.requested_workout_type if ov else "") or "auto"

        if has_match_ov:
            raw_m = ext.date_overrides[d_iso]
            m_val = "0" if raw_m == 0 else ("45" if raw_m <= 60 else "90")
        else:
            m_val = "auto"

        default_match_min = get_match_minutes_for_date(athlete.preferences, d) if not has_match_ov else (
            ext.default_minutes if (ext.enabled and wd_code == ext.match_weekday and not brk_name) else 0
        )
        default_match_lbl = f"Standaard ({default_match_min}m)" if default_match_min > 0 else "Standaard (geen)"

        type_options = [
            ("auto", "Automatisch (algoritme kiest)"),
            ("FILTER:EASY_ONLY", "Alleen rustige / easy loop"),
            ("FILTER:NO_INTERVALS", "Geen intervallen / tempo"),
            ("FILTER:NO_LONG", "Geen lange duurloop"),
            ("FILTER:INTERVALS", "Wel intervallen / tempo"),
            ("LONG_RUN", "Wel lange duurloop"),
        ]
        type_opts_html = "".join(
            f"<option value='{val}' {'selected' if cur_type == val else ''}>{lbl}</option>"
            for val, lbl in type_options
        )

        match_controls_html = ""
        if ext.enabled:
            match_controls_html = f"""
            <label class="fld">Voetbal (Amateur) op deze dag</label>
            <div class="tao-seg4">
              <label><input type="radio" name="match_setting" value="auto" {'checked' if m_val == 'auto' else ''}><span>{esc(default_match_lbl)}</span></label>
              <label><input type="radio" name="match_setting" value="0" {'checked' if m_val == '0' else ''}><span>Geen</span></label>
              <label><input type="radio" name="match_setting" value="45" {'checked' if m_val == '45' else ''}><span>45m</span></label>
              <label><input type="radio" name="match_setting" value="90" {'checked' if m_val == '90' else ''}><span>90m</span></label>
            </div>"""

        joint_controls_html = joint_controls(joint, d)
        has_any_ov = bool(ov or has_match_ov or is_joint_day)
        reset_day_html = (
            f"""<form method="post" action="/actions/day_quick_edit" style="margin:8px 0 0">
              <input type="hidden" name="athlete_id" value="{aid}">
              <input type="hidden" name="target_date" value="{d_iso}">
              <input type="hidden" name="return_tab" value="schedule">
              <input type="hidden" name="day_op" value="day_reset">
              <button class="btn btn-subtle btn-sm" style="width:100%" type="submit">Herstel deze dag naar standaard</button>
            </form>"""
            if has_any_ov
            else ""
        )

        cancel_joint_html = (
            f"""<form method="post" action="/actions/cancel_joint" style="margin:8px 0 0">
              <input type="hidden" name="athlete_id" value="{aid}">
              <input type="hidden" name="target_date" value="{d_iso}">
              <input type="hidden" name="return_tab" value="schedule">
              <button class="btn btn-danger-soft btn-sm" style="width:100%" type="submit">Samen hardlopen afzeggen</button>
            </form>"""
            if is_joint_day and joint_partner_name
            else ""
        )

        right_html = f"""<div class="tao-stage-edit">
          <div class="tao-edit-title">Aanpassen voor {esc(wd_full.lower())} {d.day} {MONTH_NL[d.month]}</div>
          <form method="post" action="/actions/day_quick_edit" class="tao-edit-form">
            <input type="hidden" name="athlete_id" value="{aid}">
            <input type="hidden" name="target_date" value="{d_iso}">
            <input type="hidden" name="return_tab" value="schedule">
            <input type="hidden" name="day_op" value="save_day_settings">

            <label class="fld" style="margin-top:0">Hardlopen op deze dag</label>
            <div class="tao-seg3">
              <label><input type="radio" name="run_setting" value="default" {'checked' if run_status == 'default' else ''}><span>Standaard</span></label>
              <label><input type="radio" name="run_setting" value="preferred" {'checked' if run_status == 'preferred' else ''}><span class="is-g">✓ Wel lopen</span></label>
              <label><input type="radio" name="run_setting" value="blocked" {'checked' if run_status == 'blocked' else ''}><span class="is-r">✕ Niet lopen</span></label>
            </div>

            <div class="tao-edit-row">
              <div>
                <label class="fld">Min duur</label>
                <input class="tnum" title="Minimale duur in minuten" type="number" name="min_minutes" min="15" max="180" step="1" value="{min_m_val}" placeholder="min.">
              </div>
              <div>
                <label class="fld">Max duur</label>
                <input class="tnum" title="Maximale duur in minuten" type="number" name="max_minutes" min="15" max="180" step="1" value="{max_m_val}" placeholder="min.">
              </div>
              <div>
                <label class="fld">Type training</label>
                <select name="workout_focus">{type_opts_html}</select>
              </div>
            </div>
            {joint_controls_html}
            {match_controls_html}

            <button class="btn btn-navy btn-block" type="submit" style="margin-top:14px">Opslaan &amp; schema herberekenen</button>
          </form>
          {cancel_joint_html}
          {reset_day_html}
        </div>"""

    if is_today:
        rel_heading = "Vandaag"
        rel_sub = f"<span class='tao-stage-subdate'>{esc(date_heading)}</span>"
    elif d == today + timedelta(days=1):
        rel_heading = "Morgen"
        rel_sub = f"<span class='tao-stage-subdate'>{esc(date_heading)}</span>"
    elif d == today - timedelta(days=1):
        rel_heading = "Gisteren"
        rel_sub = f"<span class='tao-stage-subdate'>{esc(date_heading)}</span>"
    else:
        rel_heading = date_heading
        rel_sub = ""
    active_cls = " active" if is_selected else ""
    grid_cls = "tao-stage-grid is-single-col" if is_past else "tao-stage-grid"

    if completed_list:
        stage_pill = (
            f"<span class='pill pill-green'>{len(completed_list)} voltooide runs</span>"
            if len(completed_list) > 1
            else "<span class='pill pill-green'>Voltooide run</span>"
        )
    elif workout and not is_past:
        if is_joint_day:
            stage_pill = f"<span class='pill pill-purple'>Samen met {esc(joint_partner_name)}</span>"
        else:
            stage_pill = "<span class='pill pill-brand'>Geplande run</span>"
    elif match_min > 0:
        stage_pill = "<span class='pill pill-teal'>Voetbalwedstrijd</span>"
    elif is_past and d in missed_dates:
        stage_pill = "<span class='pill pill-neutral'>Niet gelopen</span>"
    else:
        stage_pill = "<span class='pill pill-neutral'>Rustdag</span>"

    return f"""<div class="tao-day-panel{active_cls}" data-day-panel="{d_iso}">
      <div class="tao-stage-head">
        <div class="tao-stage-date"><strong>{esc(rel_heading)}</strong> {rel_sub}</div>
        {stage_pill}
      </div>
      <div class="{grid_cls}">
        {left_html}
        {right_html}
      </div>
    </div>"""


_FOCUS_LBL = {
    "FILTER:EASY_ONLY": "alleen rustig",
    "FILTER:NO_INTERVALS": "geen intervallen",
    "FILTER:NO_LONG": "geen lange duurloop",
    "FILTER:INTERVALS": "wel intervallen",
    "LONG_RUN": "lange duurloop",
    "RECOVERY_RUN": "herstelloop",
}


def day_choices_text(count: int) -> str:
    return f"{count} dagkeuze{'' if count == 1 else 's'}"


def erasable_day_choices(
    athlete: Athlete, overrides: dict[date, DayOverride], today: date
) -> dict[date, str]:
    """What /actions/clear_overrides erases, per date: the athlete's own choices up to the end of the third week."""
    end = today - timedelta(days=today.weekday()) + timedelta(days=20)
    matches = athlete.preferences.external_sport.date_overrides
    choices: dict[date, str] = {}
    for i in range((end - today).days + 1):
        d = today + timedelta(days=i)
        ov = overrides.get(d)
        if ov and ov.source == "calendar_ics":
            ov = None
        match_min = matches.get(d.isoformat())
        if ov is None and match_min is None:
            continue
        parts: list[str] = []
        if ov:
            if ov.blocked:
                parts.append("niet lopen")
            elif ov.preferred:
                parts.append("wel lopen")
            if ov.min_minutes is not None:
                parts.append(f"minimaal {ov.min_minutes} min")
            if ov.max_minutes is not None:
                parts.append(f"maximaal {ov.max_minutes} min")
            if ov.requested_workout_type:
                parts.append(_FOCUS_LBL.get(ov.requested_workout_type, "eigen type training"))
        if match_min is not None:
            parts.append(f"wedstrijd {match_min} min" if match_min > 0 else "geen wedstrijd")
        choices[d] = ", ".join(parts) or "eigen keuze"
    return choices


def _render_clear_day_choices(aid: str, choices: dict[date, str], joint_dates: set[date]) -> str:
    """Button plus confirmation. A native popover: no script needed, Escape or a tap outside cancels."""
    if not choices:
        return ""
    rows = "".join(
        f"<li><strong>{WEEKDAY_SHORT_NL[WEEKDAY_CODES[d.weekday()]]} {d.day} {MONTH_NL[d.month]}:</strong> {esc(what)}</li>"
        for d, what in choices.items()
    )
    days = f"{len(choices)} {'dag' if len(choices) == 1 else 'dagen'}"
    joint = "<p>Samenloopdagen blijven staan.</p>" if joint_dates & choices.keys() else ""
    return f"""<button type="button" class="btn btn-danger-soft btn-sm" popovertarget="clear-day-choices">Wis mijn dagkeuzes</button>
        <div id="clear-day-choices" class="confirm-pop" popover role="dialog" aria-labelledby="clear-day-choices-title">
          <h3 id="clear-day-choices-title">Je dagkeuzes wissen?</h3>
          <p>Je wist je keuzes voor {days}:</p>
          <ul>{rows}</ul>
          {joint}<p>Daarna geldt je vaste weekrooster weer. Dit kun je niet ongedaan maken.</p>
          <form method="post" action="/actions/clear_overrides" class="confirm-actions">
            <input type="hidden" name="athlete_id" value="{aid}">
            <button type="button" class="btn btn-navy" popovertarget="clear-day-choices" popovertargetaction="hide" autofocus>Annuleren</button>
            <button type="submit" class="btn btn-danger-soft">Ja, wissen</button>
          </form>
        </div>"""


def _format_window_title(window_start: date, num_weeks: int) -> str:
    w_end = window_start + timedelta(days=num_weeks * 7 - 1)
    if window_start.month == w_end.month and window_start.year == w_end.year:
        return f"{MONTH_FULL_NL[window_start.month].capitalize()} {window_start.year}"
    if window_start.year == w_end.year:
        return f"{MONTH_NL[window_start.month].capitalize()} – {MONTH_NL[w_end.month].capitalize()} {w_end.year}"
    return f"{MONTH_NL[window_start.month].capitalize()} {window_start.year} – {MONTH_NL[w_end.month].capitalize()} {w_end.year}"


def render_calendar_window_payload(
    athlete: Athlete,
    today: date,
    window_start: date,
    num_weeks: int,
    existing_overrides: dict[date, DayOverride],
    workouts: list[PlannedWorkout],
    activities_by_date: dict[date, list[tuple]] | None = None,
    selected_date: date | None = None,
    joint: JointChoices | None = None,
    routes_by_date: dict[date, list[dict]] | None = None,
    rungo_enabled: bool = False,
    garmin_enabled: bool = False,
    warnings: dict[date, list[str]] | None = None,
) -> dict:
    """Render any arbitrary N-week calendar window (past, current, or future) for SSR and AJAX."""
    num_weeks = max(1, min(3, int(num_weeks)))
    window_start = window_start - timedelta(days=window_start.weekday())
    window_end = window_start + timedelta(days=num_weeks * 7 - 1)

    unavail_set = set(athlete.preferences.unavailable_weekdays)
    workouts_by_date = {w.scheduled_date: w for w in workouts if w.status not in ("skipped", "missed")}
    missed_dates = {w.scheduled_date for w in workouts if w.status == "missed"}
    activities_by_date = activities_by_date or {}
    joint = joint or JointChoices()
    joint_dates = set(joint.by_day)
    ext = athlete.preferences.external_sport

    # Smart default selection:
    # 1. Explicit requested selected_date if inside window
    # 2. Today if inside window
    # 3. Most recent completed activity inside window (when browsing past!)
    # 4. First day of window
    if selected_date is not None and window_start <= selected_date <= window_end:
        sel = selected_date
    elif window_start <= today <= window_end:
        sel = today
    else:
        past_act_dates = sorted(
            d for d in activities_by_date if window_start <= d <= window_end and activities_by_date[d]
        )
        sel = past_act_dates[-1] if past_act_dates else window_start

    active_ov_count = 0
    week_rows_html: list[str] = []
    day_panels_html: list[str] = []

    for w_idx in range(num_weeks):
        w_mon = window_start + timedelta(days=w_idx * 7)
        w_dates = [w_mon + timedelta(days=i) for i in range(7)]
        tiles: list[str] = []
        for d in w_dates:
            d_iso = d.isoformat()
            wd_code = WEEKDAY_CODES[d.weekday()]
            is_today = d == today
            is_past = d < today
            is_sel = d == sel
            w = workouts_by_date.get(d)
            m_min = get_match_minutes_for_date(athlete.preferences, d)
            ov = existing_overrides.get(d)
            has_match_ov = d_iso in ext.date_overrides
            has_ov = bool(ov or has_match_ov)
            if has_ov and not is_past:
                active_ov_count += 1

            acts_on_day = activities_by_date.get(d) or []
            extra_corner = f"<span class='tcal-multi' title='{len(acts_on_day)} runs op deze dag'>+{len(acts_on_day)-1}</span>" if len(acts_on_day) > 1 else ""
            if acts_on_day:
                c_act, _, c_adh = acts_on_day[0]
                total_min = sum(a.moving_time_sec for a, _, _ in acts_on_day) // 60
                if c_adh is not None:
                    star_col = (
                        "var(--green)"
                        if c_adh.band in ("green", "lightgreen")
                        else ("var(--amber)" if c_adh.band == "yellow" else "var(--red)")
                    )
                    badge_ch = "★" if c_adh.has_star else "✓"
                    tile_mid = (
                        f"<span class='tcal-runner'>{icon('runner')}</span>"
                        f"<span class='tcal-g' style='color:{star_col}'>{badge_ch}</span>"
                        f"<span class='tcal-dur tnum'>{total_min}m</span>"
                    )
                else:
                    tile_mid = (
                        f"<span class='tcal-runner'>{icon('runner')}</span>"
                        f"<span class='tcal-dur tnum'>{max(1, total_min)}m</span>"
                    )
            elif w and not is_past:
                j_tag = "<span class='tcal-joint-tag' title='Samenloopdag'>2×</span>" if d in joint_dates else ""
                tile_mid = f"{_tile_glyph(w.intensity_bucket)}<span class='tcal-dur tnum'>{w.total_duration_sec//60}m</span>{j_tag}"
            elif m_min > 0:
                tile_mid = f"<span class='tcal-g is-match'>●</span><span class='tcal-dur tnum'>{m_min}m</span>"
            elif ov and ov.blocked and not is_past:
                tile_mid = "<span class='tcal-dur is-off'>Vrij</span>"
            elif is_past and d in missed_dates:
                tile_mid = "<span class='tcal-dur is-off'>—</span>"
            else:
                tile_mid = "<span class='tcal-dur is-empty'>&nbsp;</span>"

            # Availability dot on today & future days (green = allowed, red = blocked/match)
            if is_past:
                avail_dot = ""
            else:
                if (ov and ov.blocked) or m_min > 0:
                    can_run = False
                elif ov and ov.preferred:
                    can_run = True
                elif wd_code in unavail_set:
                    can_run = False
                else:
                    can_run = True
                avail_dot = (
                    "<span class='tcal-avail-dot is-ok' title='Beschikbaar voor hardlopen'></span>"
                    if can_run
                    else "<span class='tcal-avail-dot is-no' title='Geen hardlooptraining op deze dag'></span>"
                )

            tile_cls = ["tcal-tile"]
            if is_sel:
                tile_cls.append("selected")
            if is_today:
                tile_cls.append("is-today")
            if is_past:
                tile_cls.append("is-past")
            if acts_on_day:
                tile_cls.append("has-activity")

            tiles.append(
                f"<button type='button' class='{' '.join(tile_cls)}' data-tcal-date='{d_iso}' data-tcal-week='{w_idx}'>"
                f"<span class='tcal-num-bar tnum'>{d.day}{avail_dot or extra_corner}</span>"
                f"<span class='tcal-mid'>{tile_mid}</span>"
                f"</button>"
            )

            day_panels_html.append(
                _render_inline_day_panel(
                    athlete,
                    d,
                    today,
                    w,
                    ov,
                    missed_dates,
                    is_sel,
                    completed_list=acts_on_day,
                    joint=joint,
                    routes=(routes_by_date or {}).get(d, []),
                    rungo_enabled=rungo_enabled,
                    garmin_enabled=garmin_enabled,
                    warnings=(warnings or {}).get(d),
                )
            )

        week_rows_html.append(
            f"<div class='tcal-week-row active' data-tcal-row='{w_idx}'>"
            f"{''.join(tiles)}"
            f"</div>"
        )

    return {
        "title": _format_window_title(window_start, num_weeks),
        "window_start": window_start.isoformat(),
        "num_weeks": num_weeks,
        "selected_date": sel.isoformat(),
        "contains_today": window_start <= today <= window_end,
        "weeks_html": "".join(week_rows_html),
        "panels_html": "".join(day_panels_html),
        "active_ov_count": active_ov_count,
    }


def _is_athlete_available_for_joint(
    ath: Athlete,
    d: date,
    ov: DayOverride | None,
) -> tuple[bool, bool]:
    """Return (is_available, is_preferred) for date d without exposing private biometrics."""
    wd = WEEKDAY_CODES[d.weekday()]
    match_min = get_match_minutes_for_date(ath.preferences, d)
    if (ov and ov.blocked) or match_min > 0:
        return False, False
    if ov and ov.preferred:
        return True, True
    if wd in set(ath.preferences.unavailable_weekdays):
        return False, False
    return True, (wd in set(ath.preferences.preferred_days))


def _render_joint_planner_card(
    athlete: Athlete,
    partner: Athlete,
    today: date,
    existing_overrides: dict[date, DayOverride],
    partner_overrides: dict[date, DayOverride] | None,
    joint: JointChoices,
    is_open: bool,
) -> str:
    """Render compact 14-day Samenloop-planner comparing only availability (zero biometrics)."""
    aid = esc(athlete.athlete_id)
    p_name = esc(partner.name)
    p_ovs = partner_overrides or {}

    rows: list[str] = []
    ideal_cnt = 0
    planned_cnt = 0
    for offset in range(14):
        d = today + timedelta(days=offset)
        a_ok, a_pref = _is_athlete_available_for_joint(athlete, d, existing_overrides.get(d))
        p_ok, p_pref = _is_athlete_available_for_joint(partner, d, p_ovs.get(d))
        is_planned = joint.by_day.get(d) == partner.athlete_id
        # A day is for one partner: say who of the two is taken
        taken = ""
        if not is_planned and d in joint.by_day:
            taken = f"Jij loopt al met {esc(joint.name(d))}"
        elif partner.athlete_id in joint.busy.get(d, set()):
            taken = f"{p_name} is al bezet"
        if not (is_planned or (a_ok and p_ok)):
            continue

        is_ideal = a_pref and p_pref
        if is_ideal:
            ideal_cnt += 1
        if is_planned:
            planned_cnt += 1

        d_iso = d.isoformat()
        wd_code = WEEKDAY_CODES[d.weekday()]
        wd_lbl = WEEKDAY_NL[wd_code].capitalize()
        rel = "Vandaag · " if offset == 0 else ("Morgen · " if offset == 1 else "")
        date_lbl = f"{rel}{wd_lbl} {d.day} {MONTH_NL[d.month]}"

        tag_html = (
            "<span class='pill pill-green'>Ideaal</span>"
            if is_ideal
            else "<span class='pill pill-neutral'>Beiden open</span>"
        )
        if is_planned:
            action_html = "<span class='pill pill-purple'>Gepland ✓</span>"
        elif taken:
            action_html = f"<span class='pill pill-neutral'>{taken}</span>"
        else:
            action_html = (
                f"<form method='post' action='/actions/day_quick_edit' style='margin:0'>"
                f"<input type='hidden' name='athlete_id' value='{aid}'>"
                f"<input type='hidden' name='target_date' value='{d_iso}'>"
                f"<input type='hidden' name='return_tab' value='schedule'>"
                f"<input type='hidden' name='day_op' value='save_day_settings'>"
                f"<input type='hidden' name='run_setting' value='preferred'>"
                f"<input type='hidden' name='joint_run' value='1'>"
                f"<input type='hidden' name='joint_with' value='{esc(partner.athlete_id)}'>"
                f"<button type='submit' class='btn btn-pill-outline btn-sm'>Plan samenloop</button>"
                f"</form>"
            )

        rows.append(
            f"<div class='jp-row{' is-ideal' if is_ideal else ''}{' is-planned' if is_planned else ''}'>"
            f"<div class='jp-day'><strong>{esc(date_lbl)}</strong> {tag_html}</div>"
            f"<div class='jp-act'>{action_html}</div>"
            f"</div>"
        )

    if rows:
        body_html = f"<div class='jp-list'>{''.join(rows)}</div>"
    else:
        body_html = (
            f"<p class='card-sub' style='margin:10px 0 0'>"
            f"Geen gezamenlijke vrije dagen gevonden in de komende 14 dagen met {p_name}. "
            f"Pas eventueel een losse dag aan in de kalender hierboven.</p>"
        )

    summary_badge = (
        f"{planned_cnt} gepland · {len(rows)} opties"
        if planned_cnt
        else f"{len(rows)} opties" + (f" ({ideal_cnt} ideaal)" if ideal_cnt else "")
    )
    return f"""
    <details class="tao-card joint-planner-card"{' open' if is_open else ''}>
      <summary class="jp-summary">
        <div class="jp-sum-left">
          <h2 class="card-title">🤝 Samen met {p_name} (komende 14 dagen)</h2>
          <span class="card-sub">Dagen waarop jij en {p_name} beiden beschikbaar zijn — zonder privé-biometrie te delen.</span>
        </div>
        <div class="jp-sum-right">
          <span class="pill {'pill-purple' if planned_cnt else 'pill-neutral'} tnum">{esc(summary_badge)}</span>
          <span class="jp-chev" aria-hidden="true">▾</span>
        </div>
      </summary>
      {body_html}
    </details>"""


def render_planning_view(
    athlete: Athlete,
    today: date,
    week_start: date,
    existing_overrides: dict[date, DayOverride],
    workouts: list[PlannedWorkout],
    activities_by_date: dict[date, list[tuple]] | None = None,
    earliest_date: date | None = None,
    joint: JointChoices | None = None,
    partner_overrides: dict[str, dict[date, DayOverride]] | None = None,
    routes_by_date: dict[date, list[dict]] | None = None,
    rungo_enabled: bool = False,
    garmin_enabled: bool = False,
    warnings: dict[date, list[str]] | None = None,
) -> str:
    pref_set = set(athlete.preferences.preferred_days)
    unavail_set = set(athlete.preferences.unavailable_weekdays)
    ext = athlete.preferences.external_sport
    aid = esc(athlete.athlete_id)
    joint = joint or JointChoices()
    # One planner per possible partner; with more than one they start closed
    joint_planner_html = "".join(
        _render_joint_planner_card(
            athlete=athlete,
            partner=p,
            today=today,
            existing_overrides=existing_overrides,
            partner_overrides=(partner_overrides or {}).get(p.athlete_id),
            joint=joint,
            is_open=len(joint.partners) == 1,
        )
        for p in joint.partners
    )

    # Initial 2-week TrainAsONE calendar starting on current week with Today highlighted & selected
    cal_payload = render_calendar_window_payload(
        athlete=athlete,
        today=today,
        window_start=week_start,
        num_weeks=2,
        existing_overrides=existing_overrides,
        workouts=workouts,
        activities_by_date=activities_by_date,
        selected_date=today,
        joint=joint,
        routes_by_date=routes_by_date,
        rungo_enabled=rungo_enabled,
        garmin_enabled=garmin_enabled,
        warnings=warnings,
    )

    plan_end = week_start + timedelta(days=20)
    day_choices = erasable_day_choices(athlete, existing_overrides, today)

    # Navigation bounds: back to earliest activity (or at least 1 year back), forward to end of 3-week horizon
    min_d = min(earliest_date, today - timedelta(days=365)) if earliest_date else (today - timedelta(days=365))
    min_week_start = min_d - timedelta(days=min_d.weekday())
    max_week_end = plan_end

    dow_headers = "".join(
        f"<div class='tcal-dow'>{WEEKDAY_SHORT_NL[wd].capitalize()}</div>"
        for wd in WEEKDAY_CODES
    )
    ov_badge_txt = day_choices_text(len(day_choices))

    return f"""
    <!-- Authentic TrainAsONE 2-Week Calendar Strip (Unlimited History + Live Inline Day View) -->
    <div class="tao-card tao-cal-card" id="tao-calendar-widget"
         data-athlete-id="{aid}"
         data-today="{today.isoformat()}"
         data-window-start="{cal_payload['window_start']}"
         data-current-week="{week_start.isoformat()}"
         data-min-week="{min_week_start.isoformat()}"
         data-max-end="{max_week_end.isoformat()}"
         data-mode="2weeks">
      <div class="tcal-header">
        <button type="button" class="tcal-nav-btn" id="tcal-prev" aria-label="Vorige periode" title="Terug in de tijd">‹</button>
        <h2 id="tcal-month-title" class="tcal-month-title">{esc(cal_payload['title'])}</h2>
        <div class="tcal-right-tools">
          <button type="button" class="tcal-mode-btn" id="tcal-mode-toggle" title="Wissel tussen 2 weken, 3 weken en 1 week">2 Weken</button>
          <button type="button" class="tcal-nav-btn" id="tcal-next" aria-label="Volgende periode" title="Vooruit in de tijd">›</button>
        </div>
      </div>
      <div class="tcal-subtools">
        <button type="button" class="tcal-today-btn" id="tcal-today-btn" style="display:none" title="Spring direct terug naar vandaag">↩ Vandaag</button>
        <span class="pill {'pill-brand' if day_choices else 'pill-neutral'} tnum">{ov_badge_txt}</span>
        {_render_clear_day_choices(aid, day_choices, set(joint.by_day))}
      </div>

      <div class="tcal-dow-row">{dow_headers}</div>
      <div class="tcal-weeks-wrap" id="tcal-weeks-wrap">{cal_payload['weeks_html']}</div>
      <div class="tcal-legend">
        <span><i class="tcal-leg-today"></i> Vandaag</span>
        <span><i class="tcal-leg-dot is-ok"></i> Beschikbaar</span>
        <span><i class="tcal-leg-dot is-no"></i> Geen loop</span>
        <span><i class="tcal-leg-run">{icon('runner')}</i> Gelopen</span>
      </div>

      <!-- Instant Selected Day Stage (Completed Runs / Adherence / Workout Steps / Per-Day Controls) -->
      <div class="tao-day-stage" id="tao-day-stage">
        {cal_payload['panels_html']}
      </div>
    </div>

    {joint_planner_html}

    <p class="cal-prefs-link"><a href="/?athlete={aid}&amp;tab=settings&amp;section=training">{icon('settings')} Vast weekrooster, doel en trainingsstijl aanpassen</a></p>"""


def _hour_options(current: int, first: int) -> str:
    return "".join(
        f"<option value='{h}'{' selected' if h == current else ''}>{h:02d}:00</option>" for h in range(first, 23)
    )


def render_training_settings(athlete: Athlete, races_html: str = "") -> str:
    """Settings page "Training": fixed week, goal, style, usual running time and football."""
    pref_set = set(athlete.preferences.preferred_days)
    unavail_set = set(athlete.preferences.unavailable_weekdays)
    ext = athlete.preferences.external_sport
    aid = esc(athlete.athlete_id)

    # ---- Fixed Mon-Sun Matrix & Preferences (below TAO Calendar) ----
    day_rows_html: list[str] = []
    open_count = 0
    pref_count = 0
    for wd in WEEKDAY_CODES:
        if wd in unavail_set:
            st = "unavailable"
        elif wd in pref_set:
            st = "preferred"
            pref_count += 1
            open_count += 1
        else:
            st = "available"
            open_count += 1

        max_m = athlete.preferences.max_minutes_by_day.get(wd)
        max_val = str(max_m) if max_m is not None else ""
        lr_pill = (
            "<span class='pill pill-brand'>Duurloop</span>"
            if wd in long_run_days(athlete.preferences.long_run_day)
            else ""
        )

        day_rows_html.append(
            f"<div class='day-row'>"
            f"<div class='day-name-col'>{WEEKDAY_NL[wd].capitalize()} {lr_pill}</div>"
            f"<div class='seg'>"
            f"<label><input type='radio' name='day_status_{wd}' value='preferred' {'checked' if st == 'preferred' else ''}><span class='s-pref'>Voorkeur</span></label>"
            f"<label><input type='radio' name='day_status_{wd}' value='available' {'checked' if st == 'available' else ''}><span class='s-open'>Open</span></label>"
            f"<label><input type='radio' name='day_status_{wd}' value='unavailable' {'checked' if st == 'unavailable' else ''}><span class='s-off'>Vrij</span></label>"
            f"</div>"
            f"<div class='min-field'>"
            f"<span>Min</span>"
            f"<input class='tnum' type='number' name='min_min_{wd}' min='15' max='180' step='1' value='{athlete.preferences.min_minutes_by_day.get(wd, '')}' placeholder='Auto' title='Minimale duur in minuten'>"
            f"<span>Max</span>"
            f"<input class='tnum' type='number' name='max_min_{wd}' min='15' max='180' step='1' title='Maximale duur in minuten' value='{max_val}' placeholder='Auto'>"
            f"<span>minuten</span>"
            f"</div>"
            f"</div>"
        )

    runs_pills = "".join(
        f"<label><input type='radio' name='runs_per_week' value='{n}' "
        f"{'checked' if athlete.preferences.runs_per_week == n else ''}><span>{n}×</span></label>"
        for n in range(1, 8)
    )
    long_day_opts = (
        f"<option value='' {'selected' if not athlete.preferences.long_run_day else ''}>Geen voorkeur (algoritme kiest)</option>"
        + "".join(
            f"<option value='{wd}' {'selected' if athlete.preferences.long_run_day == wd else ''}>{WEEKDAY_NL[wd].capitalize()}</option>"
            for wd in WEEKDAY_CODES
        )
        + f"<option value='{LONG_RUN_WEEKEND}' {'selected' if athlete.preferences.long_run_day == LONG_RUN_WEEKEND else ''}>"
        "Weekend (zaterdag of zondag)</option>"
    )
    sens_opts = "".join(
        f"<option value='{s}' {'selected' if athlete.preferences.injury_sensitivity == s else ''}>{lbl}</option>"
        for s, lbl in [
            ("conservative", "Voorzichtig"),
            ("balanced", "Gebalanceerd"),
            ("ambitious", "Ambitieus"),
        ]
    )
    rest_hint = "Na elke run komt een rustdag. Wedstrijden, samenlopen en dagen die je zelf kiest blijven staan."
    if athlete.preferences.no_consecutive_days and athlete.preferences.runs_per_week >= 4:
        rest_hint += f" Je koos {athlete.preferences.runs_per_week}× per week, maar de app plant nu hooguit om de dag. Sommige weken zijn dat er minder."
    elif athlete.preferences.rest_between_runs is None:
        rest_hint += " Staat vanzelf aan bij 3× per week of minder."
    mode_opts = "".join(
        f"<option value='{m}' {'selected' if athlete.preferences.intensity_mode == m else ''}>{lbl}</option>"
        for m, lbl in [
            ("pace", "Tempo op horloge (algoritme gebruikt HR op achtergrond)"),
            ("hybrid", "Hybride (Easy op HR, Intervallen op tempo)"),
            ("heart_rate", "Alleen hartslagzones"),
        ]
    )

    ext_day_opts = "".join(
        f"<option value='{wd}' {'selected' if ext.match_weekday == wd else ''}>{WEEKDAY_NL[wd].capitalize()}</option>"
        for wd in WEEKDAY_CODES
    )
    ext_cv, ext_mech = estimate_match_loads(ext.default_minutes, "low_amateur")
    breaks_rows = "".join(
        f"<div class='break-item'>"
        f"<div><strong>{esc(b.name)}</strong> · <span class='tnum' style='color:var(--text-3)'>{b.start_date.strftime('%d-%m-%Y')} t/m {b.end_date.strftime('%d-%m-%Y')}</span></div>"
        f"<form method='post' action='/actions/sport_break_delete' style='margin:0'>"
        f"<input type='hidden' name='athlete_id' value='{aid}'>"
        f"<input type='hidden' name='break_index' value='{bi}'>"
        f"<button class='btn btn-danger-soft btn-sm' type='submit'>Verwijder</button>"
        f"</form></div>"
        for bi, b in enumerate(ext.breaks)
    )
    breaks_list_html = (
        f"<div class='break-list'>{breaks_rows}</div>"
        if breaks_rows
        else "<p class='card-sub' style='margin:10px 0 12px'>Nog geen seizoenspauzes (zoals winterstop of zomerstop) ingesteld.</p>"
    )
    ext_status_pill = (
        f"<span class='pill pill-teal'>Voetbal (Amateur) · {WEEKDAY_NL[ext.match_weekday].capitalize()} {ext.default_minutes}m</span>"
        if ext.enabled
        else "<span class='pill pill-neutral'>Uitgeschakeld</span>"
    )

    external_sport_card = f"""
    <div class="tao-card">
      <div class="card-head">
        <div>
          <h2 class="card-title">Voetbal (Amateur)</h2>
          <p class="card-sub">Rekent ongetrackte wedstrijden op een normaal veld automatisch mee in je Cardio- &amp; Pezenbelasting en beschermt de dag ervoor en 24–48 uur erna.</p>
        </div>
        {ext_status_pill}
      </div>

      <form method="post" action="/actions/external_sport">
        <input type="hidden" name="athlete_id" value="{aid}">
        <label class="check-row" style="margin-top:0;font-weight:700;color:var(--text)">
          <input id="ext-sport-enabled" type="checkbox" name="ext_enabled" value="1" {'checked' if ext.enabled else ''}>
          Houd standaard rekening met Voetbal (Amateur) wedstrijden in mijn hardloopschema
        </label>

        <div id="ext-sport-fields" style="margin-top:14px">
          <div class="grid-2" style="gap:12px">
            <div>
              <label class="fld">Vaste wedstrijddag</label>
              <select name="ext_match_weekday">{ext_day_opts}</select>
            </div>
            <div>
              <label class="fld">Standaard speelduur</label>
              <div class="pill-radios">
                <label><input type="radio" name="ext_default_minutes" value="45" {'checked' if ext.default_minutes == 45 else ''}><span>45 min (1 helft)</span></label>
                <label><input type="radio" name="ext_default_minutes" value="90" {'checked' if ext.default_minutes != 45 else ''}><span>90 min (hele wedstrijd)</span></label>
              </div>
            </div>
          </div>

          <div class="sport-summary-bar tnum">
            <span>Voetbal (Amateur · {ext.default_minutes} min): <strong>~{ext_cv:.0f} CV · {ext_mech:.0f} Pezen-impact</strong></span>
            <span>Beschermd: dag vóór &amp; 24–48u ná wedstrijd</span>
          </div>
        </div>

        <button class="btn btn-navy" type="submit" style="margin-top:14px">Wedstrijdinstellingen opslaan &amp; herberekenen</button>
      </form>

      {f'''<div style="margin-top:20px;padding-top:16px;border-top:1px solid var(--border)">
        <h3 style="margin:0 0 4px;font-size:15px;font-weight:700">Winterstop, zomerstop &amp; vrije periodes</h3>
        <p class="card-sub">Tijdens deze periodes plant RunCoach geen wedstrijden in en komt de speeldag automatisch weer vrij om hard te lopen.</p>
        {breaks_list_html}
        <form method="post" action="/actions/sport_break_add" class="break-add-grid">
          <input type="hidden" name="athlete_id" value="{aid}">
          <div><label class="fld">Naam pauze</label><input type="text" name="break_name" required placeholder="Bijv. Winterstop of Zomerstop"></div>
          <div><label class="fld">Startdatum</label><input type="date" name="break_start" required></div>
          <div><label class="fld">Einddatum</label><input type="date" name="break_end" required></div>
          <button class="btn btn-pill-outline" type="submit" style="height:38px">+ Pauze toevoegen</button>
        </form>
      </div>''' if ext.enabled else ''}
    </div>"""

    return f"""
    <form method="post" action="/actions/preferences">
      <input type="hidden" name="athlete_id" value="{aid}">
      <input type="hidden" name="return_tab" value="schedule">

      <div class="tao-card">
        <div class="card-head">
          <div>
            <h2 class="card-title">Vast weekrooster (Maandag t/m Zondag)</h2>
            <p class="card-sub">Wanneer kun je lopen, en hoe lang? Leeg = RunCoach kiest de duur. Een minimum geldt alleen als er die dag een training staat, en vervalt als je lichaam rust nodig heeft.</p>
          </div>
          <span id="avail-counter" class="pill pill-neutral tnum">{open_count} open · {pref_count} voorkeur</span>
        </div>
        <div class="day-matrix">{''.join(day_rows_html)}</div>
      </div>

      <div class="grid-2">
        <div class="tao-card">
          <h2 class="card-title" style="margin-bottom:14px">Frequentie &amp; Trainingsstijl</h2>

          <label class="fld">Aantal keer hardlopen per week</label>
          <div class="pill-radios">{runs_pills}</div>

          <label class="fld">Voorkeursdag lange duurloop</label>
          <select name="long_run_day">{long_day_opts}</select>

          <label class="fld">Blessuregevoeligheid</label>
          <select name="injury_sensitivity">{sens_opts}</select>

          <input type="hidden" name="rest_between_runs_shown" value="{int(athlete.preferences.no_consecutive_days)}">
          <label class="check-row" style="font-weight:700;color:var(--text)"><input type="checkbox" name="rest_between_runs" value="1" {'checked' if athlete.preferences.no_consecutive_days else ''}> Nooit 2 dagen achter elkaar rennen</label>
          <p class="card-sub">{rest_hint}</p>

          <label class="fld">Doelsturing op horloge</label>
          <select name="intensity_mode">{mode_opts}</select>

          <input type="hidden" name="has_style_toggles" value="1">
          <label class="check-row"><input type="checkbox" name="allow_intervals" value="1" {'checked' if athlete.preferences.allow_intervals else ''}> Intervallen &amp; tempotrainingen (Sub-Threshold / Drempel) toestaan</label>
          <label class="check-row"><input type="checkbox" name="allow_long_runs" value="1" {'checked' if athlete.preferences.allow_long_runs else ''}> Wekelijkse lange duurlopen toestaan</label>
          <label class="check-row"><input type="checkbox" name="enable_assessments" value="1" {'checked' if athlete.preferences.enable_assessments else ''}> Periodieke kalibratie-assessments (alleen indien &gt;8 weken geleden)</label>
          <label class="check-row"><input type="checkbox" name="allow_economy_micro_runs" value="1" {'checked' if athlete.preferences.allow_economy_micro_runs else ''}> Korte Economy Runs toestaan op dagen met tijdslimiet</label>
        </div>

        <div class="tao-card" style="display:flex;flex-direction:column;justify-content:space-between">
          <div>
            <h2 class="card-title" style="margin-bottom:14px">Doel &amp; tijden</h2>

            {races_html}

            <label class="fld">Hoe laat loop je meestal?</label>
            <div class="grid-2" style="gap:10px">
              <div><span class="muted" style="font-size:12.5px">Doordeweeks</span><select name="preferred_workout_hour">{_hour_options(athlete.preferences.preferred_workout_hour, 5)}</select></div>
              <div><span class="muted" style="font-size:12.5px">Weekend</span><select name="weekend_workout_hour">{_hour_options(athlete.preferences.weekend_workout_hour, 6)}</select></div>
            </div>
            <p class="muted" style="font-size:12.5px;margin:6px 0 0">Op dit tijdstip komt de training in je agenda, welke app je ook gebruikt. Is het dan donker, dan kiest de route verlichte wegen.</p>
          </div>

          <button class="btn btn-navy btn-block" type="submit" style="margin-top:22px">Vast weekrooster &amp; voorkeuren opslaan</button>
        </div>
      </div>
    </form>

    {external_sport_card}"""
