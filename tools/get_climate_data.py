import asyncio
import calendar as cal_mod
from datetime import date, timedelta

import httpx

GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
ARCHIVE_URL  = "https://archive-api.open-meteo.com/v1/archive"

DAILY_VARS = ["temperature_2m_max", "temperature_2m_min", "precipitation_sum"]
FORECAST_HORIZON_DAYS = 16
ARCHIVE_LAG_DAYS = 7  # the archive trails real time by a few days


def _month_range(year: int, month: int) -> tuple[date, date]:
    return date(year, month, 1), date(year, month, cal_mod.monthrange(year, month)[1])


def _resolve_year(month: int, year: int | None, today: date) -> int:
    """Without a year, use the next occurrence of the month (this month counts)."""
    if year is not None:
        return year
    return today.year if month >= today.month else today.year + 1


def _use_forecast(start: date, end: date, today: date) -> bool:
    """Only when the forecast covers the whole month, so totals are never partial."""
    return start <= today <= end and end < today + timedelta(days=FORECAST_HORIZON_DAYS)


def _archive_years(month: int, year: int, today: date) -> list[int]:
    """The 3 most recent complete instances of the month before the target year."""
    latest = min(year - 1, today.year)
    if _month_range(latest, month)[1] > today - timedelta(days=ARCHIVE_LAG_DAYS):
        latest -= 1
    return [latest - i for i in range(3)]


async def _geocode(client: httpx.AsyncClient, location: str) -> tuple[float, float, str] | None:
    resp = await client.get(GEOCODE_URL, params={"name": location, "count": 1, "language": "en"})
    resp.raise_for_status()
    results = resp.json().get("results")
    if not results:
        return None
    r = results[0]
    return r["latitude"], r["longitude"], f"{r.get('name')}, {r.get('country', '')}"


def _summarise(daily: dict) -> dict:
    max_t  = [t for t in daily.get("temperature_2m_max", []) if t is not None]
    min_t  = [t for t in daily.get("temperature_2m_min", []) if t is not None]
    precip = [p for p in daily.get("precipitation_sum", []) if p is not None]
    return {
        "avg_max":    round(sum(max_t)  / len(max_t),  1) if max_t  else None,
        "avg_min":    round(sum(min_t)  / len(min_t),  1) if min_t  else None,
        "total_precip": round(sum(precip), 1)              if precip else None,
    }


def _fmt(label: str, month_str: str, s: dict) -> str:
    if s["avg_max"] is None:
        return f"No climate data available for {label}."
    return (
        f"Climate for {label} in {month_str}:\n"
        f"  Avg high: {s['avg_max']}°C  |  Avg low: {s['avg_min']}°C\n"
        f"  Total precipitation: {s['total_precip']} mm"
    )


async def get_climate_data(location: str, month: str) -> str:
    """
    Return temperature range and precipitation for a location and month.
    month: month name or 'Month YYYY' (e.g. 'April', 'April 2027').
    Uses the live forecast when it covers the rest of the current month;
    otherwise averages the 3 most recent complete years from the ERA5 archive.
    """
    month_names = {m.lower(): i for i, m in enumerate(cal_mod.month_abbr) if m}
    month_names.update({m.lower(): i for i, m in enumerate(cal_mod.month_name) if m})

    parts = month.strip().split()
    target_month = month_names.get(parts[0].lower())
    if target_month is None:
        return f"Could not parse month: {month}"

    today = date.today()
    target_year = _resolve_year(target_month, int(parts[1]) if len(parts) > 1 else None, today)
    start, end = _month_range(target_year, target_month)

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            geo = await _geocode(client, location)
            if geo is None:
                return f"Could not geocode location: {location}"
            lat, lon, label = geo

            if _use_forecast(start, end, today):
                resp = await client.get(
                    FORECAST_URL,
                    params={
                        "latitude": lat, "longitude": lon,
                        "daily": ",".join(DAILY_VARS),
                        "start_date": start.isoformat(),
                        "end_date": end.isoformat(),
                        "timezone": "auto",
                    },
                )
                resp.raise_for_status()
                return _fmt(label, month, _summarise(resp.json().get("daily", {})))

            else:
                # Fetch the 3 years concurrently
                async def _fetch_year(yr: int) -> dict:
                    s, e = _month_range(yr, target_month)
                    r = await client.get(
                        ARCHIVE_URL,
                        params={
                            "latitude": lat, "longitude": lon,
                            "daily": ",".join(DAILY_VARS),
                            "start_date": s.isoformat(),
                            "end_date": e.isoformat(),
                            "timezone": "auto",
                        },
                    )
                    r.raise_for_status()
                    return r.json().get("daily", {})

                years_data = await asyncio.gather(*[_fetch_year(y) for y in _archive_years(target_month, target_year, today)])

                all_max, all_min, all_precip = [], [], []
                for d in years_data:
                    all_max    += [t for t in d.get("temperature_2m_max", []) if t is not None]
                    all_min    += [t for t in d.get("temperature_2m_min", []) if t is not None]
                    all_precip += [p for p in d.get("precipitation_sum", []) if p is not None]

                summary = {
                    "avg_max":      round(sum(all_max)    / len(all_max),    1) if all_max    else None,
                    "avg_min":      round(sum(all_min)    / len(all_min),    1) if all_min    else None,
                    "total_precip": round(sum(all_precip) / 3,               1) if all_precip else None,
                }
                return _fmt(label, month, summary)

    except Exception as e:
        return f"Climate data fetch failed for {location}: {e}"
