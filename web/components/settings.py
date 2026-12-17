"""Instellingen view: Watch/Intervals.icu, iOS Calendar, Account & Admin Audit."""

from __future__ import annotations

from engine.audit import load_latest_audit
from models import Athlete
from service import RunCoachService
from web.components import esc
from web.icons import icon


def render_settings_view(
    service: RunCoachService,
    athlete: Athlete,
    session_user: dict,
    is_admin: bool,
    intervals_ok: bool,
    ics_url: str,
    webcal_url: str,
) -> str:
    aid = esc(athlete.athlete_id)

    # --- Garmin Connect state ---
    garmin_read = service.garmin.read_configured(athlete)
    garmin_push = service.garmin.push_configured(athlete)
    garmin_read_status = ""
    if garmin_read:
        last_g = service.db.last_sync_log(athlete.athlete_id, "garmin")
        if last_g:
            garmin_read_status = f"{'fout' if last_g.get('status') == 'error' else 'ok'} · {str(last_g.get('message') or '')[:140]} ({str(last_g.get('created_at') or '')[:16]} UTC)"
    if not service.garmin.push_library_available():
        garmin_push_html = "<p class='muted' style='font-size:12.5px'>Niet beschikbaar: de server mist het pakket <code>garminconnect</code> (zie requirements-garmin.txt).</p>"
    elif garmin_push:
        last_p = service.db.last_sync_log(athlete.athlete_id, "watch_push")
        p_status = (
            f"<p class='muted' style='font-size:12.5px;margin:0 0 8px'>Laatste push: <strong>{esc(str(last_p.get('message') or '')[:160])}</strong> ({esc(str(last_p.get('created_at') or '')[:16])} UTC)</p>"
            if last_p
            else ""
        )
        garmin_push_html = f"""{p_status}
          <form method="post" action="/actions/garmin_push" style="display:flex;gap:8px;flex-wrap:wrap">
            <input type="hidden" name="athlete_id" value="{aid}">
            <button class="btn btn-primary btn-sm" type="submit" name="op" value="push_now">Nu naar horloge sturen</button>
            <button class="btn btn-subtle btn-sm" type="submit" name="op" value="logout">Ontkoppelen</button>
          </form>"""
    elif service.garmin.mfa_pending(athlete.athlete_id):
        garmin_push_html = f"""
          <form method="post" action="/actions/garmin_push" autocomplete="off">
            <input type="hidden" name="athlete_id" value="{aid}">
            <input type="hidden" name="op" value="mfa">
            <label class="fld">Verificatiecode (e-mail of authenticator-app)</label>
            <input type="text" name="garmin_mfa" inputmode="numeric" autocomplete="one-time-code" maxlength="10" required>
            <button class="btn btn-primary btn-sm" type="submit" style="margin-top:10px">Bevestigen</button>
          </form>"""
    else:
        garmin_push_html = f"""
          <form method="post" action="/actions/garmin_push" autocomplete="off">
            <input type="hidden" name="athlete_id" value="{aid}">
            <input type="hidden" name="op" value="login">
            <div class="grid-2" style="gap:10px">
              <div><label class="fld">Garmin e-mail</label><input type="email" name="garmin_email" autocomplete="off" required></div>
              <div><label class="fld">Garmin wachtwoord</label><input type="password" name="garmin_password" autocomplete="new-password" required></div>
            </div>
            <button class="btn btn-primary btn-sm" type="submit" style="margin-top:10px">Inloggen bij Garmin</button>
          </form>"""

    # --- Watch profile + platform-specific connection card (generic: integrations/watch_providers.py) ---
    from integrations.watch_providers import WATCH_PLATFORMS

    push_provider = service.watch.push_provider(athlete)
    readers = ", ".join(p.label for p in service.watch.readers(athlete)) or "geen"
    platform_opts = "".join(
        f'<option value="{k}"{" selected" if athlete.watch_platform == k else ""}>{esc(v)}</option>'
        for k, v in WATCH_PLATFORMS.items()
    )
    watch_card_html = f"""
        <div class="card" style="margin-bottom:0">
          <div class="card-head">
            <div>
              <h2 class="card-title">Horloge</h2>
              <p class="card-sub">RunCoach ondersteunt Garmin en Apple Watch. Kies je horloge; daaronder staat hoe je het koppelt.</p>
            </div>
            <span class="pill {'pill-green' if push_provider else 'pill-neutral'}">{esc(push_provider.label) if push_provider else 'Niet gekoppeld'}</span>
          </div>
          <form method="post" action="/actions/watch_profile">
            <input type="hidden" name="athlete_id" value="{aid}">
            <div class="grid-2" style="gap:10px">
              <div><label class="fld">Platform</label><select name="watch_platform">{platform_opts}</select></div>
              <div><label class="fld">Model</label><input type="text" name="watch_model" value="{esc(athlete.watch_model)}" maxlength="60" placeholder="Bijv. Forerunner 265 of Series 9"></div>
            </div>
            <button class="btn btn-primary btn-sm" type="submit" style="margin-top:12px">Opslaan</button>
          </form>
          <p class="muted" style="font-size:12.5px;margin:10px 0 0">Data ophalen via: <strong>{esc(readers)}</strong> · Trainingen naar horloge via: <strong>{esc(push_provider.label) if push_provider else 'nog niets'}</strong></p>
        </div>"""
    if athlete.watch_platform == "apple_watch":
        platform_card_html = """
        <div class="card" style="margin-bottom:0">
          <div class="card-head">
            <div>
              <h2 class="card-title">Apple Watch</h2>
              <p class="card-sub">Apple heeft geen web-API; de koppeling loopt via Intervals.icu en een iPhone-app.</p>
            </div>
          </div>
          <ol class="muted" style="font-size:12.5px;margin:0;padding-left:18px;line-height:1.6">
            <li>Vul links je Intervals.icu Athlete ID en API key in.</li>
            <li>Installeer op je iPhone <strong>Intervals Companion</strong> (of HealthFit) en koppel Intervals.icu: je runs, HRV en slaap gaan dan naar RunCoach.</li>
            <li>Geplande workouts van RunCoach verschijnen in Intervals.icu; de app zet ze via Apple WorkoutKit op je Apple Watch (app Workout → Aangepast).</li>
          </ol>
        </div>"""
    elif athlete.watch_platform == "garmin":
        platform_card_html = f"""        <div class="card" style="margin-bottom:0">
          <div class="card-head">
            <div>
              <h2 class="card-title">Garmin Connect</h2>
              <p class="card-sub">Direct koppelen, zonder Intervals.icu. Twee losse delen: gegevens ophalen (officiële Garmin API) en trainingen naar je horloge sturen.</p>
            </div>
            <span class="pill {'pill-green' if garmin_read and garmin_push else ('pill-amber' if garmin_read or garmin_push else 'pill-neutral')}">{'Gekoppeld' if garmin_read and garmin_push else ('Deels' if garmin_read or garmin_push else 'Niet gekoppeld')}</span>
          </div>

          <h3 style="font-size:13.5px;margin:4px 0 6px">1. Gegevens ophalen <span class="muted" style="font-weight:400">· runs, hartslag, HRV, slaap</span></h3>
          <p class="muted" style="font-size:12.5px;margin:0 0 8px">Maak een <em>Personal API key</em> aan op <a href="https://connect.garmin.com/app/settings/personalApiToken" target="_blank" rel="noopener">Garmin Connect → Instellingen → Personal API key</a> (alleen-lezen; kies een vervaldatum) en plak hem hier.
          {('<br>Status: <strong>' + esc(garmin_read_status) + '</strong>') if garmin_read_status else ''}</p>
          <form method="post" action="/actions/garmin_key" autocomplete="off">
            <input type="hidden" name="athlete_id" value="{aid}">
            <input type="password" name="garmin_api_key" value="" placeholder="{'•••••••• (opgeslagen; plak een nieuwe om te vervangen)' if garmin_read else 'Personal API key'}" autocomplete="new-password">
            <div style="display:flex;gap:8px;margin-top:10px;flex-wrap:wrap">
              <button class="btn btn-primary btn-sm" type="submit" name="op" value="save">Opslaan &amp; testen</button>
              {'<button class="btn btn-subtle btn-sm" type="submit" name="op" value="remove" formnovalidate>Ontkoppelen</button>' if garmin_read else ''}
            </div>
          </form>

          <h3 style="font-size:13.5px;margin:18px 0 6px">2. Trainingen naar je horloge</h3>
          <p class="muted" style="font-size:12.5px;margin:0 0 8px">Gestructureerde workouts (warming-up, intervallen, tempo-doelen) komen in je Garmin-agenda en op je horloge na de volgende sync. Garmin heeft hier geen officiële API voor; RunCoach logt eenmalig in met je Garmin-account en bewaart alleen de inlogsleutel, <strong>nooit je wachtwoord</strong>. Werkt het later niet meer, log dan opnieuw in.</p>
          {garmin_push_html}
        </div>
"""
    else:
        platform_card_html = ""

    admin_cards = ""
    if is_admin:
        latest_audit = load_latest_audit()
        if latest_audit:
            f_lines = "".join(
                f"<div style='padding:10px 12px;background:var(--surface-alt);border:1px solid var(--border);border-radius:10px;margin-bottom:8px;font-size:13.5px'>"
                f"<strong>{esc(ar['name'])}</strong> <span class='tnum' style='color:var(--text-3)'>(ACWR {ar['acwr']:.2f}, {esc(ar['risk_band'])})</span> — "
                f"{esc('; '.join(f['message'] for f in ar.get('findings', [])))}</div>"
                for ar in latest_audit.get("athletes", [])
            )
            ai_rev = (
                f"<div class='coach-box' style='margin-top:12px'><div class='coach-box-title'>AI Review</div>"
                f"<p style='white-space:pre-wrap'>{esc(latest_audit['ai_review'])}</p></div>"
                if latest_audit.get("ai_review")
                else ""
            )
            audit_body = (
                f"<p class='card-sub' style='margin-bottom:12px'>Laatste check: {esc(latest_audit.get('generated_at', '-'))} · Elke zondag 20:00</p>"
                f"{f_lines}{ai_rev}"
            )
        else:
            audit_body = "<p class='card-sub'>Nog geen audit uitgevoerd. Draait automatisch elke zondag om 20:00.</p>"

        admin_cards = f"""
        <div class="grid-2">
          <div class="card">
            <div class="card-head">
              <div>
                <h2 class="card-title">Algoritme-Audit (Beheerder)</h2>
                <p class="card-sub">Automatische fysiologische sanity-checks op de gegenereerde schema's.</p>
              </div>
              <form method="post" action="/actions/run_audit" style="margin:0">
                <input type="hidden" name="athlete_id" value="{aid}">
                <button class="btn btn-secondary btn-sm" type="submit">Draai check nu</button>
              </form>
            </div>
            {audit_body}
          </div>

          <div class="card">
            <div class="card-head">
              <div>
                <h2 class="card-title">Optionele Strava API App</h2>
                <p class="card-sub">Alleen nodig bij een betaald Strava-ontwikkelaarsaccount. Met Intervals.icu is dit overbodig.</p>
              </div>
              <span class="pill {'pill-green' if service.strava.configured else 'pill-neutral'}">{'Ingesteld' if service.strava.configured else 'Optioneel'}</span>
            </div>
            <form method="post" action="/actions/strava_app">
              <input type="hidden" name="athlete_id" value="{aid}">
              <label class="fld">Client ID</label>
              <input type="text" name="strava_client_id" value="{esc(service.settings.strava_client_id)}" placeholder="Strava Client ID">
              <label class="fld">Client Secret</label>
              <input type="password" name="strava_client_secret" value="" placeholder="{'•••••••• (ongewijzigd laten)' if service.settings.strava_client_secret else 'Strava Client Secret'}" autocomplete="new-password">
              <div style="display:flex;gap:8px;margin-top:14px">
                <button class="btn btn-secondary btn-sm" type="submit">Strava API opslaan</button>
                {f'<a class="btn btn-primary btn-sm" href="/auth/strava/{aid}">Koppel Strava</a>' if service.strava.configured else ''}
              </div>
            </form>
          </div>
        </div>"""

    return f"""
    <div class="grid-2">
      <div class="card">
        <div class="card-head">
          <div>
            <h2 class="card-title">Intervals.icu</h2>
            <p class="card-sub">Gratis 2-weg sync voor Garmin én Apple Watch. Apple Watch: via <strong>Intervals Companion</strong> (iOS). Garmin: koppel Garmin Connect in Intervals.icu, of gebruik de directe Garmin-koppeling hiernaast.</p>
          </div>
          <span class="pill {'pill-green' if intervals_ok else 'pill-amber'}">{'Gekoppeld' if intervals_ok else 'Niet gekoppeld'}</span>
        </div>

        <form method="post" action="/actions/integrations">
          <input type="hidden" name="athlete_id" value="{aid}">
          <input type="hidden" name="return_tab" value="settings">

          <div class="grid-2" style="gap:10px">
            <div>
              <label class="fld">Intervals.icu Athlete ID</label>
              <input type="text" name="intervals_athlete_id" value="{esc(athlete.intervals_athlete_id)}" placeholder="Bijv. i840228">
            </div>
            <div>
              <label class="fld">Intervals.icu API Key</label>
              <input type="password" name="intervals_api_key" value="" placeholder="{'•••••••• (ongewijzigd laten)' if athlete.intervals_api_key else 'API Key'}" autocomplete="new-password">
            </div>
          </div>

          <label class="fld">Inkomende iCloud / iOS Agenda .ics URL (optioneel)</label>
          <input type="text" name="external_calendar_ics_url" value="{esc(athlete.external_calendar_ics_url)}" placeholder="webcal://...">

          <label class="fld">Telegram Chat ID (optioneel)</label>
          <input type="text" name="telegram_chat_id" value="{esc(athlete.telegram_chat_id or '')}" placeholder="Wordt gevuld na /koppel in Telegram">

          <button class="btn btn-primary" type="submit" style="margin-top:16px">Koppelingen opslaan</button>
        </form>
      </div>

      <div style="display:flex;flex-direction:column;gap:20px">
{watch_card_html}
{platform_card_html}
        <div class="card" style="margin-bottom:0">
          <div class="card-head">
            <div>
              <h2 class="card-title">Weerlocatie</h2>
              <p class="card-sub">Weersverwachting via Open-Meteo (gratis, geen account). Bij warmte of hoge luchtvochtigheid worden je tempo's automatisch aangepast.</p>
            </div>
            <span class="pill {'pill-green' if athlete.weather_location else 'pill-amber'}">{esc(athlete.weather_location) if athlete.weather_location else 'Standaard'}</span>
          </div>
          <p class="muted" style="font-size:12.5px;margin:0 0 10px">Huidige locatie: <strong>{esc(athlete.weather_location or 'niet ingesteld (standaardlocatie)')}</strong> · <span class="tnum">{athlete.weather_lat:.4f}, {athlete.weather_lon:.4f}</span></p>
          <form method="post" action="/actions/weather_location">
            <input type="hidden" name="athlete_id" value="{aid}">
            <label class="fld">Woonplaats of coördinaten</label>
            <input type="text" name="weather_place" value="" placeholder="Bijv. Amsterdam, of Amsterdam, NL, of 52.37, 4.90" required>
            <button class="btn btn-primary btn-sm" type="submit" style="margin-top:12px">Locatie opslaan</button>
          </form>
        </div>

        <div class="card" style="margin-bottom:0">
          <div class="card-head">
            <div>
              <h2 class="card-title">iOS Agenda-abonnement</h2>
              <p class="card-sub">Zet al je geplande workouts inclusief tempo's automatisch in Apple Agenda.</p>
            </div>
          </div>
          <div class="copy-box">
            <code id="ics-url">{esc(ics_url)}</code>
            <button type="button" class="btn btn-secondary btn-sm" data-copy-target="ics-url" data-copy-msg="iOS Agenda-link gekopieerd">{icon('copy')} Kopieer</button>
          </div>
          <div style="margin-top:12px">
            <a class="btn btn-subtle btn-sm" href="{esc(webcal_url)}">{icon('calendar')} Open direct in iOS Agenda</a>
          </div>
        </div>

        <div class="card" style="margin-bottom:0">
          <div class="card-head">
            <div>
              <h2 class="card-title">Account &amp; Wachtwoord</h2>
              <p class="card-sub">Ingelogd als <strong>{esc(session_user['username'])}</strong> · {esc(athlete.watch_model)}</p>
            </div>
          </div>
          <form method="post" action="/actions/change_password">
            <input type="hidden" name="athlete_id" value="{aid}">
            <input type="hidden" name="return_tab" value="settings">
            <div class="grid-2" style="gap:10px">
              <div><label class="fld">Huidig wachtwoord</label><input type="password" name="current_password" required autocomplete="current-password"></div>
              <div><label class="fld">Nieuw wachtwoord (min. 8)</label><input type="password" name="new_password" required minlength="8" autocomplete="new-password"></div>
            </div>
            <button class="btn btn-secondary" type="submit" style="margin-top:14px">Wachtwoord wijzigen</button>
          </form>
          <div style="display:flex;flex-wrap:wrap;gap:8px;margin-top:16px;padding-top:14px;border-top:1px solid var(--border, #e2e8f0)">
            <button type="button" class="btn btn-subtle btn-sm" data-toggle-theme>{icon('moon')} <span data-theme-label>Donker</span> thema</button>
            <form method="post" action="/logout" style="margin:0">
              <button class="btn btn-subtle btn-sm" type="submit">{icon('logout')} Uitloggen ({esc(session_user['username'])})</button>
            </form>
          </div>
        </div>
      </div>
    </div>
    {admin_cards}"""
