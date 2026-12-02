"""Ingest verified station records and fixed-lead forecast data for backtesting."""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import hashlib
import io
import json
import math
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from . import store


IEM = "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py"
PREVIOUS_RUNS = "https://previous-runs-api.open-meteo.com/v1/forecast"
ARCHIVE_PRODUCT = "open-meteo-previous-runs-deterministic"
MODELS = ("ecmwf_ifs025", "gfs_seamless")
LEAD_DAYS = (1, 3, 5, 7)
FIELDS = {"temperature_2m": "°C", "dew_point_2m": "°C", "precipitation": "mm"}


@dataclass(frozen=True)
class Site:
    city: str
    station: str
    latitude: float
    longitude: float
    timezone: str
    window_start: int
    window_end: int


SITES = {
    site.city: site for site in (
        Site("guangzhou", "ZGGG", 23.3924, 113.2988, "Asia/Shanghai", 6, 13),
        Site("shenzhen", "ZGSZ", 22.6323, 113.8056, "Asia/Shanghai", 7, 14),
        Site("bangkok", "VTBD", 13.9126, 100.6068, "Asia/Bangkok", 0, 7),
        Site("tokyo", "RJTT", 35.5523, 139.7799, "Asia/Tokyo", 9, 17),
    )
}

SCHEMA = """
CREATE SCHEMA IF NOT EXISTS benchmark;
CREATE TABLE IF NOT EXISTS benchmark.sources (
    id VARCHAR PRIMARY KEY,
    city VARCHAR NOT NULL,
    product VARCHAR NOT NULL,
    model VARCHAR,
    url VARCHAR NOT NULL,
    retrieved_at TIMESTAMPTZ NOT NULL,
    payload_sha256 VARCHAR NOT NULL,
    payload VARCHAR NOT NULL
);
CREATE TABLE IF NOT EXISTS benchmark.observations (
    source_id VARCHAR NOT NULL,
    valid_at TIMESTAMPTZ NOT NULL,
    temperature_c DOUBLE,
    dew_point_c DOUBLE,
    PRIMARY KEY (source_id, valid_at)
);
CREATE TABLE IF NOT EXISTS benchmark.forecasts (
    source_id VARCHAR NOT NULL,
    valid_at TIMESTAMPTZ NOT NULL,
    lead_hours INTEGER NOT NULL,
    grid_latitude DOUBLE NOT NULL,
    grid_longitude DOUBLE NOT NULL,
    temperature_c DOUBLE,
    dew_point_c DOUBLE,
    precipitation_mm DOUBLE,
    PRIMARY KEY (source_id, valid_at, lead_hours)
);
"""


@dataclass(frozen=True)
class Pair:
    city: str
    station: str
    product: str
    model: str
    lead_hours: int
    valid_at: datetime
    local_day: date
    variable: str
    forecast: float
    observed: float
    spread: float | None = None


def iem_request(site: Site, first: date, last: date) -> str:
    start, end = first - timedelta(days=1), last + timedelta(days=2)
    query = dict(
        station=site.station, data=["tmpf", "dwpf", "sknt", "drct", "metar"],
        year1=start.year, month1=start.month, day1=start.day,
        year2=end.year, month2=end.month, day2=end.day,
        tz="Etc/UTC", format="onlycomma", report_type=[3, 4], latlon="yes", elev="yes",
    )
    return IEM + "?" + urlencode(query, doseq=True)


def previous_request(site: Site, model: str, first: date, last: date) -> str:
    hourly = [f"{field}_previous_day{lead}" for field in FIELDS for lead in LEAD_DAYS]
    query = dict(
        latitude=site.latitude, longitude=site.longitude, models=model,
        start_date=(first - timedelta(days=1)).isoformat(), end_date=last.isoformat(),
        hourly=",".join(hourly), timezone="UTC", timeformat="unixtime",
    )
    return PREVIOUS_RUNS + "?" + urlencode(query)


def fetch(url: str) -> tuple[str, datetime]:
    request = Request(url, headers={"User-Agent": "RaceRadar calibration benchmark/0.1"})
    with urlopen(request, timeout=40) as response:
        return response.read().decode("utf-8"), datetime.now(timezone.utc)


def read_source(url: str, directory: Path | None, key: str) -> tuple[str, datetime]:
    if directory is None:
        return fetch(url)
    meta = json.loads((directory / f"{key}.json").read_text())
    if meta.get("url") != url:
        raise ValueError(f"source URL differs from the requested benchmark window for {key}")
    retrieved = datetime.fromisoformat(meta["retrieved_at"])
    if retrieved.utcoffset() is None:
        raise ValueError(f"source retrieval time requires a UTC offset for {key}")
    return (directory / f"{key}.source").read_bytes().decode("utf-8"), retrieved


def finite_number(value) -> float | None:
    if value in (None, "", "M", "T"):
        return None
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError("a weather source returned a non-finite value")
    return parsed


def fahrenheit(value: str) -> float | None:
    parsed = finite_number(value)
    return None if parsed is None else round((parsed - 32) * 5 / 9, 3)


def station_rows(raw: str, site: Site) -> list[tuple]:
    rows = csv.DictReader(line for line in io.StringIO(raw) if not line.startswith("#"))
    required = {"station", "valid", "lat", "lon", "tmpf", "dwpf", "metar"}
    if not required <= set(rows.fieldnames or ()):
        raise ValueError("IEM response lacks the required observations or location columns")
    by_time = {}
    for row in rows:
        if row["station"] != site.station:
            raise ValueError("IEM returned a different station")
        lat, lon = finite_number(row["lat"]), finite_number(row["lon"])
        if lat is None or lon is None or abs(lat - site.latitude) > 0.06 or abs(lon - site.longitude) > 0.06:
            raise ValueError(f"station coordinates differ from configured values for {site.station}: {lat}, {lon}")
        at = datetime.fromisoformat(row["valid"]).replace(tzinfo=timezone.utc)
        temp, dew = fahrenheit(row["tmpf"]), fahrenheit(row["dwpf"])
        if temp is None and dew is None:
            continue
        if dew is not None and temp is not None and dew > temp + 0.5:
            dew = None
        current = (at, temp, dew)
        previous = by_time.get(at)
        if previous is None or sum(v is not None for v in current) >= sum(v is not None for v in previous):
            by_time[at] = current
    return list(by_time.values())


def forecast_rows(raw: str) -> list[tuple]:
    payload = json.loads(raw)
    hourly, units = payload["hourly"], payload["hourly_units"]
    times = hourly["time"]
    lat, lon = finite_number(payload["latitude"]), finite_number(payload["longitude"])
    if lat is None or lon is None or units["time"] != "unixtime" or payload["utc_offset_seconds"] != 0:
        raise ValueError("expected UTC Unix times and forecast grid coordinates")
    if len(times) != len(set(times)) or any(type(value) is not int for value in times):
        raise ValueError("forecast times must be unique integer UTC seconds")
    rows = []
    for offset in LEAD_DAYS:
        keys = [f"{field}_previous_day{offset}" for field in FIELDS]
        for (field, unit), key in zip(FIELDS.items(), keys, strict=True):
            if units[key] != unit or len(hourly[key]) != len(times):
                raise ValueError(f"invalid {field} series for historical lead day {offset}")
        for ts, temp, dew, rain in zip(times, *(hourly[key] for key in keys), strict=True):
            if temp is None and dew is None and rain is None:
                continue
            rain_mm = finite_number(rain)
            rows.append((datetime.fromtimestamp(ts, timezone.utc), offset * 24,
                         lat, lon, finite_number(temp), finite_number(dew),
                         rain_mm if rain_mm is not None and rain_mm >= 0 else None))
    return rows


def ingest(con, site: Site, product: str, model: str | None, url: str,
           retrieved_at: datetime, raw: str, rows: list[tuple]) -> tuple[int, bool]:
    if not rows:
        raise ValueError(f"source contains no usable rows for {site.city} {model or site.station}")
    digest = hashlib.sha256(raw.encode()).hexdigest()
    identity = hashlib.sha256(json.dumps([url, digest]).encode()).hexdigest()
    with store.transaction(con):
        exists = con.execute("SELECT 1 FROM benchmark.sources WHERE id = ?", [identity]).fetchone()
        if exists:
            return len(rows), False
        con.execute("INSERT INTO benchmark.sources VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [identity, site.city, product, model, url, retrieved_at, digest, raw])
        if model is None:
            con.executemany("INSERT INTO benchmark.observations VALUES (?, ?, ?, ?)",
                            [(identity, *row) for row in rows])
        else:
            con.executemany("INSERT INTO benchmark.forecasts VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                            [(identity, *row) for row in rows])
    return len(rows), True


def collect(path: Path, city: str, first: date, last: date,
            models: list[str], directory: Path | None = None) -> list[dict]:
    if first > last:
        raise ValueError("first benchmark date must be on or before last date")
    site = SITES[city]
    sources = [(None, iem_request(site, first, last), f"{city}-iem")]
    sources += [(model, previous_request(site, model, first, last), f"{city}-{model}") for model in models]
    statuses = []
    zone = ZoneInfo(site.timezone)
    for model, url, key in sources:
        try:
            raw, retrieved = read_source(url, directory, key)
            rows = station_rows(raw, site) if model is None else forecast_rows(raw)
            rows = [row for row in rows if first <= row[0].astimezone(zone).date() <= last]
            with store.connect(path) as con:
                con.execute(SCHEMA)
                count, inserted = ingest(con, site, "iem-metar" if model is None else ARCHIVE_PRODUCT,
                                         model, url, retrieved, raw, rows)
                store.checkpoint(con)
            statuses.append(dict(source=key, rows=count, inserted=inserted))
        except (OSError, ValueError, KeyError) as exc:
            statuses.append(dict(source=key, error=str(exc)))
    return statuses


PAIR_QUERY = """
WITH obs AS (
    SELECT o.valid_at, o.temperature_c, o.dew_point_c
    FROM benchmark.observations o JOIN benchmark.sources s ON s.id = o.source_id
    WHERE s.city = ? AND (?::VARCHAR[] IS NULL OR s.id IN (SELECT unnest(?::VARCHAR[])))
        AND date_part('minute', o.valid_at) = 0
        AND date_part('second', o.valid_at) = 0
    QUALIFY row_number() OVER (
        PARTITION BY o.valid_at ORDER BY s.retrieved_at DESC, s.id DESC
    ) = 1
), fc AS (
    SELECT f.valid_at, f.lead_hours, s.product, s.model, f.temperature_c, f.dew_point_c
    FROM benchmark.forecasts f JOIN benchmark.sources s ON s.id = f.source_id
    WHERE s.city = ? AND (?::VARCHAR[] IS NULL OR s.id IN (SELECT unnest(?::VARCHAR[])))
    QUALIFY row_number() OVER (
        PARTITION BY f.valid_at, f.lead_hours, s.product, s.model
        ORDER BY s.retrieved_at DESC, s.id DESC
    ) = 1
)
SELECT fc.*, obs.temperature_c, obs.dew_point_c FROM fc JOIN obs USING (valid_at)
ORDER BY fc.valid_at, fc.product, fc.model, fc.lead_hours
"""


def pairs(con, cities: list[str], source_ids: list[str] | None = None) -> list[Pair]:
    joined = []
    for city in cities:
        site = SITES[city]
        zone = ZoneInfo(site.timezone)
        for at, lead, product, model, temp, dew, obs_temp, obs_dew in con.execute(
            PAIR_QUERY, [city, source_ids, source_ids, city, source_ids, source_ids],
        ).fetchall():
            local = at.astimezone(zone)
            if not site.window_start <= local.hour <= site.window_end:
                continue
            for variable, forecast, obs in (("temperature_c", temp, obs_temp), ("dew_point_c", dew, obs_dew)):
                if forecast is not None and obs is not None:
                    joined.append(Pair(city, site.station, product, model, lead, at,
                                       local.date(), variable, forecast, obs))
    return joined
