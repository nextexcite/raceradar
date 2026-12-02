"""Open-Meteo forecast and reanalysis ingestion using only the standard library.

Date boundaries in requests are UTC. Unix timestamps are converted to aware UTC
datetimes; callers can then convert them to the event's IANA time zone without
losing an hour or conflating repeated hours at daylight-saving transitions.
Historical archive values are reanalysis estimates, not station observations.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
import json
import math
import re
from statistics import median, quantiles
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


class ProviderError(RuntimeError):
    """An Open-Meteo response could not be obtained or safely interpreted."""


_ENDPOINTS = {
    "forecast": "https://api.open-meteo.com/v1/forecast",
    "archive": "https://archive-api.open-meteo.com/v1/archive",
    "ensemble": "https://ensemble-api.open-meteo.com/v1/ensemble",
}

# API variable, normalized field, expected response unit, minimum, maximum.
_FIELDS = (
    ("temperature_2m", "temperature_c", "°C", None, None),
    ("relative_humidity_2m", "relative_humidity_pct", "%", 0, 100),
    ("dew_point_2m", "dew_point_c", "°C", None, None),
    ("precipitation", "precipitation_mm", "mm", 0, None),
    ("wind_speed_10m", "wind_speed_kmh", "km/h", 0, None),
    ("wind_direction_10m", "wind_direction_deg", "°", 0, 360),
    ("wind_gusts_10m", "wind_gust_kmh", "km/h", 0, None),
    ("shortwave_radiation", "shortwave_radiation_wm2", "W/m²", 0, None),
    ("cloud_cover", "cloud_cover_pct", "%", 0, 100),
)
_FORECAST_FIELDS = (
    ("precipitation_probability", "precipitation_probability_pct", "%", 0, 100),
)


def fetch(
    latitude: float,
    longitude: float,
    start_date: date,
    end_date: date,
    *,
    kind: str,
    model: str | None = None,
) -> tuple[str, dict]:
    """Fetch a single-location inclusive UTC-date interval from Open-Meteo.

    ``kind`` must be ``forecast``, ``archive``, or ``ensemble``. No model parameter is sent
    unless specified, so the provider's best-match model is used. In particular,
    archive callers requiring consistent ERA5 reanalysis should pass
    ``model="era5"``. The URL returned is the exact request URL for provenance.
    There are no automatic retries; callers can decide how to handle rate limits.
    """
    if kind not in _ENDPOINTS:
        raise ValueError("kind must be forecast, archive, or ensemble")
    if kind == "ensemble" and model is None:
        raise ValueError("ensemble requests require a model")
    for value, name, lower, upper in (
        (latitude, "latitude", -90, 90),
        (longitude, "longitude", -180, 180),
    ):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not lower <= value <= upper:
            raise ValueError(f"{name} must be a finite number between {lower} and {upper}")
    if not isinstance(start_date, date) or isinstance(start_date, datetime) or not isinstance(end_date, date) or isinstance(end_date, datetime):
        raise ValueError("start_date and end_date must be dates")
    if end_date < start_date:
        raise ValueError("end_date must not precede start_date")
    if model is not None and (not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", model)):
        raise ValueError("model must be a single Open-Meteo model identifier")

    params = {
        "latitude": latitude,
        "longitude": longitude,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "hourly": ",".join(field[0] for field in (_FIELDS + _FORECAST_FIELDS if kind == "forecast" else _FIELDS)),
        "temperature_unit": "celsius",
        "wind_speed_unit": "kmh",
        "precipitation_unit": "mm",
        "timeformat": "unixtime",
        "timezone": "UTC",
    }
    if model is not None:
        params["models"] = model
    request_url = f"{_ENDPOINTS[kind]}?{urlencode(params)}"
    request = Request(request_url, headers={"User-Agent": "MarathonWeatherIntelligence/1.0", "Accept": "application/json"})
    try:
        with urlopen(request, timeout=30) as response:
            payload = json.load(response, parse_constant=reject_nonfinite)
    except HTTPError as exc:
        # Open-Meteo frequently provides a helpful JSON reason with HTTP 400.
        try:
            body = json.loads(exc.read().decode("utf-8"))
            reason = body.get("reason") if isinstance(body, dict) else None
        except (ValueError, UnicodeError, OSError):
            reason = None
        detail = f": {reason}" if isinstance(reason, str) and reason else ""
        raise ProviderError(f"Open-Meteo HTTP {exc.code}{detail}") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise ProviderError(f"Open-Meteo request failed: {exc}") from exc
    except (ValueError, UnicodeError) as exc:
        raise ProviderError(f"Open-Meteo returned invalid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ProviderError("Open-Meteo returned a non-object response")
    if payload.get("error"):
        raise ProviderError(f"Open-Meteo error: {payload.get('reason', 'unknown error')}")
    return request_url, payload


def parse_hourly(payload: dict) -> list[dict]:
    """Validate units and parallel arrays and normalize an hourly response.

    Every core series must exist and align with ``time``. Forecast-only
    precipitation probability is None when absent (as in archive data).
    Missing values within a series are retained as None rather than zero.
    """
    if not isinstance(payload, dict):
        raise ProviderError("Open-Meteo response must be an object")
    if payload.get("error"):
        raise ProviderError(f"Open-Meteo error: {payload.get('reason', 'unknown error')}")
    hourly = payload.get("hourly")
    units = payload.get("hourly_units")
    if not isinstance(hourly, dict) or not isinstance(units, dict):
        raise ProviderError("Open-Meteo response is missing hourly data or units")
    if units.get("time") != "unixtime":
        raise ProviderError("Open-Meteo time unit must be unixtime")
    times = hourly.get("time")
    if not isinstance(times, list):
        raise ProviderError("Open-Meteo hourly time must be an array")
    for source, _, unit, _, _ in _FIELDS + _FORECAST_FIELDS:
        if source == "precipitation_probability" and source not in hourly and source not in units:
            continue
        if units.get(source) != unit:
            raise ProviderError(f"Open-Meteo unit for {source} must be {unit!r}, got {units.get(source)!r}")
        if not isinstance(hourly.get(source), list) or len(hourly[source]) != len(times):
            raise ProviderError(f"Open-Meteo hourly {source} must be an array aligned with time")

    records = []
    previous = None
    for index, timestamp in enumerate(times):
        if isinstance(timestamp, bool) or not isinstance(timestamp, int):
            raise ProviderError(f"Open-Meteo time at index {index} must be an integer Unix timestamp")
        if previous is not None and timestamp <= previous:
            raise ProviderError("Open-Meteo hourly timestamps must be strictly increasing")
        previous = timestamp
        try:
            valid_at = datetime.fromtimestamp(timestamp, tz=timezone.utc)
        except (ValueError, OSError, OverflowError) as exc:
            raise ProviderError(f"Open-Meteo time at index {index} is out of range") from exc
        record = {"valid_at": valid_at}
        for source, dest, _, minimum, maximum in _FIELDS + _FORECAST_FIELDS:
            value = hourly[source][index] if source in hourly else None
            if value is not None:
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                    raise ProviderError(f"Open-Meteo {source} at index {index} must be a finite number or null")
                if source == "precipitation" and value < 0:
                    # Negative per-hour accumulations are unusable. Keep the raw
                    # response and exclude these members from derived rain statistics.
                    record[dest] = None
                    continue
                if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
                    raise ProviderError(f"Open-Meteo {source} at index {index} is out of range")
            record[dest] = value
        records.append(record)
    return records


def reject_nonfinite(value: str):
    raise ValueError(f"non-finite JSON number {value}")


def parse_ensemble(payload: dict) -> list[dict]:
    """Summarize member data and keep each member's values in the raw payload."""
    hourly, units = payload.get("hourly"), payload.get("hourly_units")
    if not isinstance(hourly, dict) or not isinstance(units, dict):
        raise ProviderError("Open-Meteo ensemble response is missing hourly data or units")
    suffixes = sorted({
        name.removeprefix("temperature_2m") for name in hourly
        if name == "temperature_2m" or re.fullmatch(r"temperature_2m_member[0-9]+", name)
    })
    if len(suffixes) < 2:
        raise ProviderError("Open-Meteo returned fewer than two ensemble members")
    members = []
    for suffix in suffixes:
        member = {
            "hourly": {"time": hourly.get("time")},
            "hourly_units": {"time": units.get("time")},
        }
        for source, *_ in _FIELDS:
            key = source + suffix
            member["hourly"][source] = hourly.get(key)
            member["hourly_units"][source] = units.get(key)
        members.append(parse_hourly(member))
    summaries = []
    for records in zip(*members, strict=True):
        row = {"valid_at": records[0]["valid_at"]}
        for _, field, *_ in _FIELDS:
            values = available(records, field)
            row[field] = median(values) if values and field != "wind_direction_deg" else None
        temperatures = available(records, "temperature_c")
        rain = available(records, "precipitation_mm")
        cuts = quantiles(temperatures, n=10, method="inclusive") if len(temperatures) >= 2 else None
        row.update(
            temperature_member_count=len(temperatures),
            temperature_p10_c=cuts[0] if cuts else None,
            temperature_p90_c=cuts[-1] if cuts else None,
            precipitation_member_count=len(rain),
            precipitation_probability_pct=100 * sum(mm >= 0.1 for mm in rain) / len(rain)
            if rain else None,
        )
        summaries.append(row)
    return summaries


def available(records: tuple[dict, ...], field: str) -> list[float]:
    return [record[field] for record in records if record[field] is not None]
