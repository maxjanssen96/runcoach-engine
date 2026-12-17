"""End-to-end smoke test: log in and exercise every page, form action and JSON API.

usage: python tests/smoke.py BASE_URL USER PASSWORD [OTHER_ATHLETE_ID]

USER should be a NON-admin when OTHER_ATHLETE_ID is given (admins may view everyone).
Writes test data (overrides, check-ins, prefs): run it against a dev database only.
"""

import sys
from datetime import date, timedelta

import httpx

base, user, pw = sys.argv[1], sys.argv[2], sys.argv[3]
other = sys.argv[4] if len(sys.argv) > 4 else None
c = httpx.Client(base_url=base, follow_redirects=False, timeout=120, verify=False)
fails = []


def check(name, r, ok=(200, 303)):
    good = r.status_code in ok
    if not good:
        fails.append(name)
    print(f"{'OK ' if good else 'FAIL'} {r.status_code} {name}" + ("" if good else f"  {r.text[:300]}"))
    return r


check("GET / anon -> login redirect", c.get("/"), (303,))
check("GET /login", c.get("/login"), (200,))
check("POST /login bad", c.post("/login", data={"username": user, "password": "nope"}), (303,))
check("POST /login", c.post("/login", data={"username": user, "password": pw}), (303,))
aid = user.lower()
t = date.today()
d1, d2 = (t + timedelta(days=2)).isoformat(), (t + timedelta(days=3)).isoformat()

for tab in ("plan", "schedule", "analytics", "recovery", "notifications", "settings"):
    r = check(f"GET /?tab={tab}", c.get(f"/?tab={tab}"), (200,))
    if r.status_code == 200 and ("Traceback" in r.text or len(r.text) < 2000):
        fails.append(f"tab {tab} content")
for path in ("/static/app.css", "/static/app.js", "/static/manifest.json", "/sw.js",
             f"/api/athletes/{aid}/calendar?start={t}&weeks=2", f"/api/athletes/{aid}/workouts/{d1}/intervals.txt"):
    check(f"GET {path}", c.get(path), (200, 404) if "intervals.txt" in path else (200,))

A = {"athlete_id": aid}
actions = [
    ("recalc", {}),
    ("day_quick_edit", {"target_date": d1, "day_op": "save_day_settings", "run_setting": "preferred",
                        "max_minutes": "40", "workout_focus": "FILTER:EASY_ONLY", "return_tab": "schedule"}),
    ("day_quick_edit", {"target_date": d2, "day_op": "save_day_settings", "run_setting": "preferred", "joint_run": "1",
                        "return_tab": "schedule"}),
    ("day_quick_edit", {"target_date": d1, "day_op": "day_reset", "return_tab": "plan"}),
    ("move", {"from_date": d1, "delta_days": "1"}),
    ("easier", {"target_date": d2}),
    ("shorter", {"target_date": d2, "minutes": "30"}),
    ("preferences", {"return_tab": "schedule", "runs_per_week": "3", "day_status_tue": "preferred",
                     "day_status_thu": "preferred", "day_status_sun": "preferred", "day_status_mon": "unavailable",
                     "max_min_sun": "75", "long_run_day": "sun", "has_style_toggles": "1", "allow_intervals": "1",
                     "allow_long_runs": "1", "injury_sensitivity": "balanced", "intensity_mode": "pace",
                     "preferred_workout_hour": "18", "weekend_workout_hour": "9", "goal_type": "10k",
                     "race_name": "Singelloop", "race_date": (t + timedelta(days=70)).isoformat()}),
    ("external_sport", {"ext_enabled": "1", "ext_match_weekday": "sat", "ext_default_minutes": "90"}),
    ("sport_break_add", {"break_name": "Winterstop", "break_start": (t + timedelta(days=5)).isoformat(),
                         "break_end": (t + timedelta(days=20)).isoformat()}),
    ("sport_break_delete", {"break_index": "0"}),
    ("readiness", {"energy": "4", "soreness": "1", "sleep_quality": "3", "note": "ok", "return_tab": "recovery"}),
    ("clear_overrides", {}),
    ("toggle_shadow", {}),
    ("toggle_shadow", {}),
    ("integrations", {"intervals_athlete_id": "", "intervals_api_key": "", "external_calendar_ics_url": "",
                      "telegram_chat_id": "", "return_tab": "settings"}),
    ("sync", {}),
    ("run_audit", {}),
    ("change_password", {"current_password": "wrong", "new_password": "x" * 10, "return_tab": "settings"}),
]
for name, data in actions:
    check(f"POST /actions/{name}", c.post(f"/actions/{name}", data={**A, **data}), (303,))
    r = c.get("/")
    if r.status_code != 200:
        check(f"  dashboard after {name}", r, (200,))

acts = c.get(f"/api/athletes/{aid}/calendar?start={t - timedelta(days=14)}&weeks=3")
check("GET calendar 3 weeks back", acts, (200,))
for path, body in [
    ("/api/notifications/read", {}),
    ("/api/coach/chat", {"message": "Hoe gaat het?"}),
    ("/api/coach/clear", {}),
    ("/api/external-sport/checkin", {"match_date": t.isoformat(), "minutes": 45, "intensity_scale": 1.1}),
    ("/api/push/subscribe", {"subscription": {"endpoint": "https://example.invalid/x", "keys": {"p256dh": "x", "auth": "y"}}}),
    ("/api/push/test", {}),
]:
    check(f"POST {path}", c.post(path, json={**A, **body}), (200,))

if other:
    check("authz: other athlete calendar denied", c.get(f"/api/athletes/{other}/calendar?start={t}"), (401, 303))
    check("authz: other athlete action denied", c.post("/actions/recalc", data={"athlete_id": other}), (303,))

check("GET /logout", c.get("/logout"), (303,))
print("\nFAILED:", fails if fails else "none")
sys.exit(1 if fails else 0)
