import asyncio
import calendar as cal_mod
from datetime import date, timedelta

import httpx

GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
ARCHIVE_URL  = "https://archive-api.open-meteo.com/v1/archive"

DAILY_VARS = ["temperature_2m_max", "temperature_2m_min", "precipitation_sum"]
FORECAST_DAYS = 15  # the API offers 16, but the destination may be a day behind this server
ARCHIVE_LAG_DAYS = 7  # the archive trails real time by a few days
ARCHIVE_YEARS = 3

_MONTHS = {
    name.lower(): i
    for names in (cal_mod.month_abbr, cal_mod.month_name)
    for i, name in enumerate(names) if name
}


def _month_range(month: str, today: date) -> tuple[date, date] | None:
    """First and last day of the month. Any year given is ignored: averages do not depend on it."""
    parts = month.split()
    number = _MONTHS.get(parts[0].lower()) if parts else None
    if number is None:
        return None
    last_day = cal_mod.monthrange(today.year, number)[1]
    return date(today.year, number, 1), date(today.year, number, last_day)


def _in_forecast_range(start: date, end: date, today: date) -> bool:
    return today <= start and end < today + timedelta(days=FORECAST_DAYS)


def _years_back(d: date, years: int) -> date:
    try:
        return d.replace(year=d.year - years)
    except ValueError:  # 29 February in a non-leap year
        return d.replace(year=d.year - years, day=28)


def _archive_periods(start: date, end: date, today: date) -> list[tuple[date, date]]:
    """The same dates in the 3 most recent years for which the archive is complete."""
    latest_end = today - timedelta(days=ARCHIVE_LAG_DAYS)
    skip = 0
    while _years_back(end, skip) > latest_end:
        skip += 1
    return [(_years_back(start, n), _years_back(end, n)) for n in range(skip, skip + ARCHIVE_YEARS)]


async def _geocode(client: httpx.AsyncClient, location: str) -> tuple[float, float, str] | None:
    resp = await client.get(GEOCODE_URL, params={"name": location, "count": 1, "language": "en"})
    resp.raise_for_status()
    results = resp.json().get("results")
    if not results:
        return None
    r = results[0]
    return r["latitude"], r["longitude"], f"{r.get('name')}, {r.get('country', '')}"


async def _fetch_daily(client: httpx.AsyncClient, url: str, lat: float, lon: float, start: date, end: date) -> dict:
    resp = await client.get(
        url,
        params={
            "latitude": lat, "longitude": lon,
            "daily": ",".join(DAILY_VARS),
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "timezone": "auto",
        },
    )
    resp.raise_for_status()
    return resp.json().get("daily", {})


def _fmt(heading: str, periods: list[dict]) -> str:
    """Average the temperatures over all periods, and the rain total per period."""
    def values(key: str) -> list[float]:
        return [v for p in periods for v in p.get(key, []) if v is not None]

    highs, lows, rain = (values(key) for key in DAILY_VARS)
    if not (highs and lows and rain):
        return f"No climate data available. ({heading})"
    return (
        f"{heading}:\n"
        f"  Avg high: {sum(highs) / len(highs):.1f}°C  |  Avg low: {sum(lows) / len(lows):.1f}°C\n"
        f"  Total precipitation: {sum(rain) / len(periods):.1f} mm"
    )


async def get_climate_data(location: str, month: str = "", start_date: str = "", end_date: str = "") -> str:
    """
    Return temperature range and precipitation for a location, for a month or exact dates.
    month: month name or 'Month YYYY' (e.g. 'April', 'April 2027'). Always a 3-year average.
    start_date, end_date: YYYY-MM-DD. Live forecast if the forecast covers every date;
    otherwise the 3-year average for the same dates. Takes priority over month.
    """
    today = date.today()
    if start_date or end_date:
        try:
            start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
        except ValueError:
            return f"start_date and end_date must both be YYYY-MM-DD, got '{start_date}' and '{end_date}'"
        if end < start:
            return f"end_date {end} is before start_date {start}"
        when = f"{start} to {end}"
        use_forecast = _in_forecast_range(start, end, today)
    else:
        month_range = _month_range(month, today)
        if month_range is None:
            return f"Could not parse month: '{month}'"
        start, end = month_range
        when = month.strip()
        use_forecast = False

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            geo = await _geocode(client, location)
            if geo is None:
                return f"Could not geocode location: {location}"
            lat, lon, label = geo

            if use_forecast:
                daily = await _fetch_daily(client, FORECAST_URL, lat, lon, start, end)
                return _fmt(f"Forecast for {label}, {when}", [daily])

            periods = _archive_periods(start, end, today)
            results = await asyncio.gather(
                *[_fetch_daily(client, ARCHIVE_URL, lat, lon, s, e) for s, e in periods]
            )
            years = f"{periods[-1][0].year}-{periods[0][0].year}"
            return _fmt(f"Typical climate for {label}, {when} (average of {years}, not a forecast)", results)

    except Exception as e:
        return f"Climate data fetch failed for {location}: {e}"
