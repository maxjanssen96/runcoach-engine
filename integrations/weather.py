"""Open-Meteo weather integration with running heat-stress pace adjustment."""

from __future__ import annotations

import logging
import threading
import time
from datetime import date, datetime

import requests

from models import WeatherDay


logger = logging.getLogger(__name__)

_WEATHER_CACHE_TTL_SEC = 3600.0
_WEATHER_CACHE_LOCK = threading.Lock()
_WEATHER_CACHE: dict[tuple[float, float, int], tuple[float, dict[date, WeatherDay]]] = {}
_HIST_WEATHER_CACHE: dict[tuple[float, float, str], dict[int, tuple[float | None, float | None]]] = {}


def fetch_historical_weather(
    lat: float, lon: float, start_dt: datetime, timeout: int = 5
) -> tuple[float | None, float | None]:
    """Fetch historical hourly (temp_c, dewpoint_c) from Open-Meteo Archive for an activity.

    Fills missing weather metadata on Apple Watch / Intervals Companion activities so
    heat & dewpoint speed correction works reliably during warm months. Gracefully
    returns (None, None) when offline or out of range.
    """
    d_iso = start_dt.date().isoformat()
    cache_key = (round(lat, 2), round(lon, 2), d_iso)
    with _WEATHER_CACHE_LOCK:
        cached_day = _HIST_WEATHER_CACHE.get(cache_key)
    if cached_day is not None:
        return cached_day.get(start_dt.hour, (None, None))

    # Open-Meteo archive has ~2-5 day lag; use forecast past_days for very recent dates
    days_ago = (date.today() - start_dt.date()).days
    if days_ago < 0:
        return (None, None)
    if days_ago <= 5:
        url = "https://api.open-meteo.com/v1/forecast"
        params = {
            "latitude": lat,
            "longitude": lon,
            "hourly": "temperature_2m,dew_point_2m",
            "past_days": max(2, days_ago + 1),
            "forecast_days": 1,
            "timezone": "Europe/Amsterdam",
        }
    else:
        url = "https://archive-api.open-meteo.com/v1/archive"
        params = {
            "latitude": lat,
            "longitude": lon,
            "start_date": d_iso,
            "end_date": d_iso,
            "hourly": "temperature_2m,dew_point_2m",
            "timezone": "Europe/Amsterdam",
        }
    try:
        resp = requests.get(url, params=params, timeout=timeout)
        resp.raise_for_status()
        hourly = resp.json().get("hourly") or {}
        times = hourly.get("time") or []
        temps = hourly.get("temperature_2m") or []
        dews = hourly.get("dew_point_2m") or []
        day_map: dict[int, tuple[float | None, float | None]] = {}
        for i, t_str in enumerate(times):
            if not str(t_str).startswith(d_iso):
                continue
            try:
                hr_i = int(str(t_str)[11:13])
            except Exception:
                continue
            tc = float(temps[i]) if i < len(temps) and temps[i] is not None else None
            dc = float(dews[i]) if i < len(dews) and dews[i] is not None else None
            day_map[hr_i] = (round(tc, 1) if tc is not None else None, round(dc, 1) if dc is not None else None)
        if day_map:
            with _WEATHER_CACHE_LOCK:
                _HIST_WEATHER_CACHE[cache_key] = day_map
            return day_map.get(start_dt.hour, (None, None))
    except Exception as exc:
        logger.debug("Open-Meteo historical weather lookup failed for %s: %s", d_iso, exc)
    return (None, None)


def compute_heat_pace_factor(temp_c: float, humidity_pct: float) -> tuple[float, str]:
    """Compute pace slowdown factor (>1.0) and Dutch advisory for temperature + humidity.

    Based on endurance running heat-stress curves (Ely et al. / dew-point load).
    Ideal cool running temp is <= 14C. Above ~16C with humidity, cardiovascular drift increases.
    """
    # Approximate dew point (Magnus-like linear approximation, accurate enough for 5-40C)
    dew_point = temp_c - ((100.0 - humidity_pct) / 5.0)
    combined_index = temp_c + max(0.0, dew_point - 10.0) * 0.55

    advisory = ""
    if temp_c <= 0.5:
        advisory = "Kans op gladheid/vorst — pas op in bochten"
        return (1.0, advisory)
    if combined_index <= 16.0:
        return (1.0, "")
    if combined_index <= 21.0:
        factor = 1.0 + (combined_index - 16.0) * 0.004  # up to +2.0%
        return (round(factor, 4), "")
    if combined_index <= 27.0:
        factor = 1.02 + (combined_index - 21.0) * 0.0065  # up to ~+5.9%
        advisory = "Warm loopweer — drink extra, streeftempo is rustiger gezet"
        return (round(factor, 4), advisory)
    factor = min(1.10, 1.059 + (combined_index - 27.0) * 0.008)
    advisory = "Hittewaarschuwing — loop vroeg/laat en houd het streeftempo rustig"
    return (round(factor, 4), advisory)


def fetch_weather_forecast(
    lat: float, lon: float, days: int = 14, timeout: int = 8
) -> dict[date, WeatherDay]:
    """Fetch 14-day daily forecast from Open-Meteo (free, no API key required)."""
    forecast_days = min(16, max(1, days))
    cache_key = (round(lat, 2), round(lon, 2), forecast_days)
    now_ts = time.monotonic()
    with _WEATHER_CACHE_LOCK:
        cached = _WEATHER_CACHE.get(cache_key)
        if cached and (now_ts - cached[0]) < _WEATHER_CACHE_TTL_SEC:
            return dict(cached[1])

    url = "https://api.open-meteo.com/v1/forecast"
    params = {
        "latitude": lat,
        "longitude": lon,
        "daily": (
            "weather_code,temperature_2m_max,temperature_2m_mean,"
            "relative_humidity_2m_mean,precipitation_sum,wind_speed_10m_max"
        ),
        "forecast_days": forecast_days,
        "timezone": "Europe/Amsterdam",
    }
    try:
        resp = requests.get(url, params=params, timeout=timeout)
        resp.raise_for_status()
        data = resp.json().get("daily", {})
    except Exception as exc:
        logger.warning("Open-Meteo weather fetch failed (lat=%.2f, lon=%.2f): %s", lat, lon, exc)
        return {}

    dates = data.get("time") or []
    t_max = data.get("temperature_2m_max") or []
    t_mean = data.get("temperature_2m_mean") or []
    hum = data.get("relative_humidity_2m_mean") or []
    precip = data.get("precipitation_sum") or []
    wind = data.get("wind_speed_10m_max") or []
    codes = data.get("weather_code") or []

    result: dict[date, WeatherDay] = {}
    for i, d_str in enumerate(dates):
        try:
            d = date.fromisoformat(d_str)
            tm = float(t_max[i]) if i < len(t_max) and t_max[i] is not None else 15.0
            tavg = float(t_mean[i]) if i < len(t_mean) and t_mean[i] is not None else tm - 2.0
            rh = float(hum[i]) if i < len(hum) and hum[i] is not None else 65.0
            pr = float(precip[i]) if i < len(precip) and precip[i] is not None else 0.0
            wd = float(wind[i]) if i < len(wind) and wind[i] is not None else 10.0
            wc = int(codes[i]) if i < len(codes) and codes[i] is not None else 0
        except Exception as exc:
            logger.warning("Failed to parse Open-Meteo day entry %s: %s", d_str, exc)
            continue

        # Weighted blend of daily mean & max temp avoids over-penalizing morning/evening runs
        effective_temp = 0.65 * tavg + 0.35 * tm
        factor, advisory = compute_heat_pace_factor(effective_temp, rh)
        if wd >= 45 and not advisory:
            advisory = "Hard waaiend — focus op inspanning/hartslag i.p.v. tempo"
        elif pr >= 10 and not advisory:
            advisory = "Veel regen verwacht"

        result[d] = WeatherDay(
            forecast_date=d,
            temp_max_c=tm,
            temp_mean_c=tavg,
            humidity_pct=rh,
            wind_kmh=wd,
            precip_mm=pr,
            weather_code=wc,
            heat_pace_factor=factor,
            advisory=advisory,
        )

    if result:
        with _WEATHER_CACHE_LOCK:
            _WEATHER_CACHE[cache_key] = (time.monotonic(), dict(result))
    return result


GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"


def _place_label(r: dict) -> str:
    parts = [str(r.get("name") or "").strip()]
    admin1 = str(r.get("admin1") or "").strip()
    if admin1 and admin1 not in parts:
        parts.append(admin1)
    cc = str(r.get("country_code") or "").strip().upper()
    if cc:
        parts.append(cc)
    return ", ".join(p for p in parts if p)


def resolve_location(query: str, timeout: float = 8.0) -> tuple[float, float, str] | None:
    """Turn a place name ("Amsterdam", "Amsterdam, NL") or "lat, lon" into (lat, lon, label).

    Uses the free Open-Meteo geocoding API (same provider as the forecast, no API key).
    Returns None when nothing matches.
    """
    q = (query or "").strip()
    if not q:
        return None
    # 1. Plain coordinates: "51.59, 4.78"
    nums = [x.strip() for x in q.replace(";", ",").split(",")]
    if len(nums) == 2:
        try:
            lat, lon = float(nums[0]), float(nums[1])
            if -90 <= lat <= 90 and -180 <= lon <= 180:
                return (round(lat, 4), round(lon, 4), f"{lat:.4f}, {lon:.4f}")
        except ValueError:
            pass
    # 2. Place name, optional ", CC" country code suffix
    name, country = q, ""
    if "," in q:
        head, tail = q.rsplit(",", 1)
        if len(tail.strip()) == 2 and tail.strip().isalpha():
            name, country = head.strip(), tail.strip().upper()
    params = {"name": name, "count": 10, "language": "nl", "format": "json"}
    if country:
        params["countryCode"] = country
    try:
        resp = requests.get(GEOCODING_URL, params=params, timeout=timeout)
        resp.raise_for_status()
        results = (resp.json() or {}).get("results") or []
    except Exception as exc:
        logger.warning("Geocoding failed for %r: %s", q, exc)
        raise
    if not results:
        return None
    # Prefer a Dutch match when no country was given (most users), else the most populated result
    if not country:
        nl = [r for r in results if str(r.get("country_code") or "").upper() == "NL"]
        results = nl or results
    best = max(results, key=lambda r: int(r.get("population") or 0)) if len(results) > 1 else results[0]
    return (round(float(best["latitude"]), 4), round(float(best["longitude"]), 4), _place_label(best))
