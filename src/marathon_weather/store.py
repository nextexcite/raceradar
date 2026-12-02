from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb


WEATHER_FIELDS = (
    "temperature_c", "relative_humidity_pct", "dew_point_c", "precipitation_mm",
    "wind_speed_kmh", "wind_direction_deg", "wind_gust_kmh",
    "shortwave_radiation_wm2", "cloud_cover_pct", "precipitation_probability_pct",
)

ENSEMBLE_FIELDS = (
    "temperature_member_count", "temperature_p10_c", "temperature_p90_c",
    "precipitation_member_count",
)

SCHEMA = """
CREATE SCHEMA IF NOT EXISTS engine;
CREATE TABLE IF NOT EXISTS engine.races (
    race_id VARCHAR PRIMARY KEY,
    name VARCHAR NOT NULL,
    latitude DOUBLE NOT NULL CHECK (latitude BETWEEN -90 AND 90),
    longitude DOUBLE NOT NULL CHECK (longitude BETWEEN -180 AND 180),
    timezone VARCHAR NOT NULL,
    event_date DATE NOT NULL,
    window_start TIME NOT NULL,
    window_end TIME NOT NULL
);
CREATE TABLE IF NOT EXISTS engine.acquisitions (
    acquisition_id VARCHAR PRIMARY KEY,
    race_id VARCHAR NOT NULL REFERENCES engine.races(race_id),
    kind VARCHAR NOT NULL CHECK (kind IN ('forecast', 'archive', 'station')),
    provider VARCHAR NOT NULL,
    model VARCHAR NOT NULL,
    retrieved_at TIMESTAMPTZ NOT NULL,
    request_url VARCHAR NOT NULL,
    payload_sha256 VARCHAR NOT NULL,
    raw_payload VARCHAR NOT NULL,
    edition_date DATE NOT NULL
);
CREATE TABLE IF NOT EXISTS engine.weather (
    acquisition_id VARCHAR NOT NULL REFERENCES engine.acquisitions(acquisition_id),
    valid_at TIMESTAMPTZ NOT NULL,
    temperature_c DOUBLE,
    relative_humidity_pct DOUBLE,
    dew_point_c DOUBLE,
    precipitation_mm DOUBLE,
    wind_speed_kmh DOUBLE,
    wind_direction_deg DOUBLE,
    wind_gust_kmh DOUBLE,
    shortwave_radiation_wm2 DOUBLE,
    cloud_cover_pct DOUBLE,
    precipitation_probability_pct DOUBLE,
    PRIMARY KEY (acquisition_id, valid_at)
);
CREATE TABLE IF NOT EXISTS engine.forecast_checkpoints (
    acquisition_id VARCHAR PRIMARY KEY REFERENCES engine.acquisitions(acquisition_id),
    distance_km DOUBLE NOT NULL,
    latitude DOUBLE NOT NULL CHECK (latitude BETWEEN -90 AND 90),
    longitude DOUBLE NOT NULL CHECK (longitude BETWEEN -180 AND 180)
);
CREATE TABLE IF NOT EXISTS engine.ensemble_ranges (
    acquisition_id VARCHAR NOT NULL,
    valid_at TIMESTAMPTZ NOT NULL,
    temperature_member_count INTEGER NOT NULL,
    temperature_p10_c DOUBLE,
    temperature_p90_c DOUBLE,
    precipitation_member_count INTEGER NOT NULL,
    PRIMARY KEY (acquisition_id, valid_at),
    FOREIGN KEY (acquisition_id, valid_at)
        REFERENCES engine.weather(acquisition_id, valid_at)
);
"""


def connect(path: Path, *, read_only: bool = False) -> duckdb.DuckDBPyConnection:
    if not read_only:
        path.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(path), read_only=read_only)
    con.execute("SET TimeZone = 'UTC'")
    return con


@contextmanager
def transaction(con):
    con.begin()
    try:
        yield
        con.commit()
    except BaseException:
        con.rollback()
        raise


def initialize(con) -> None:
    with transaction(con):
        con.execute(SCHEMA)


def utc_window(
    day: date, start: time, end: time, tz: str,
) -> tuple[datetime, datetime]:
    zone = ZoneInfo(tz)
    end_day = day + timedelta(days=(end < start))
    bounds = []
    for local in (datetime.combine(day, start), datetime.combine(end_day, end)):
        aware = local.replace(tzinfo=zone)
        utc = aware.astimezone(timezone.utc)
        if utc.astimezone(zone).replace(tzinfo=None) != local:
            raise ValueError(f"{local} does not exist in {tz} due to a UTC offset change")
        if aware.utcoffset() != aware.replace(fold=1).utcoffset():
            raise ValueError(f"{local} is ambiguous in {tz} due to a UTC offset change")
        bounds.append(utc)
    return bounds[0], bounds[1]


def add_race(con, race: tuple) -> bool:
    race_id, _, _, _, tz, day, start, end = race
    if start == end:
        raise ValueError("race window start and end must differ")
    utc_window(day, start, end, tz)
    with transaction(con):
        existing = con.execute(
            "SELECT * FROM engine.races WHERE race_id = ?", [race_id]
        ).fetchone()
        if existing is not None:
            if existing != race:
                raise ValueError(f"race {race_id!r} already exists with different settings")
            return False
        con.execute("INSERT INTO engine.races VALUES (?, ?, ?, ?, ?, ?, ?, ?)", race)
    return True


def get_race(con, race_id: str) -> tuple:
    race = con.execute("SELECT * FROM engine.races WHERE race_id = ?", [race_id]).fetchone()
    if race is None:
        raise ValueError(f"unknown race {race_id!r}. Register it with race-add.")
    return race


def save_acquisition(
    con, race_id: str, kind: str, provider: str, model: str, request_url: str,
    payload: dict | str, rows: list[dict], retrieved_at: datetime, *, edition_date: date,
    checkpoint: tuple[float, float, float] | None = None,
) -> tuple[str, int, bool]:
    if not rows:
        raise ValueError("refusing to save an acquisition with no weather samples")
    raw = payload if isinstance(payload, str) else json.dumps(
        payload, sort_keys=True, separators=(",", ":"), allow_nan=False,
    )
    digest = hashlib.sha256(raw.encode()).hexdigest()
    identity_digest = digest
    if isinstance(payload, dict):
        stable = {key: value for key, value in payload.items() if key != "generationtime_ms"}
        canonical = json.dumps(stable, sort_keys=True, separators=(",", ":"), allow_nan=False)
        identity_digest = hashlib.sha256(canonical.encode()).hexdigest()
    day = retrieved_at.date().isoformat() if kind == "forecast" else ""
    identity = [
        race_id, kind, provider, model, request_url, identity_digest, day, edition_date.isoformat(),
    ]
    if checkpoint is not None:
        if kind != "forecast":
            raise ValueError("checkpoint acquisitions require a forecast")
        identity.append(checkpoint)
    acquisition_id = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    with transaction(con):
        existing = con.execute(
            "SELECT 1 FROM engine.acquisitions WHERE acquisition_id = ?", [acquisition_id]
        ).fetchone()
        if existing is None:
            con.execute(
                "INSERT INTO engine.acquisitions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [acquisition_id, race_id, kind, provider, model, retrieved_at,
                 request_url, digest, raw, edition_date],
            )
            if checkpoint is not None:
                con.execute("INSERT INTO engine.forecast_checkpoints VALUES (?, ?, ?, ?)",
                            [acquisition_id, *checkpoint])
            con.executemany(
                "INSERT INTO engine.weather VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(acquisition_id, row["valid_at"], *(row[key] for key in WEATHER_FIELDS))
                 for row in rows],
            )
            ensemble = [
                (acquisition_id, row["valid_at"], *(row[key] for key in ENSEMBLE_FIELDS))
                for row in rows if "temperature_member_count" in row
            ]
            if ensemble:
                con.executemany(
                    "INSERT INTO engine.ensemble_ranges VALUES (?, ?, ?, ?, ?, ?)", ensemble,
                )
        count = len(rows) if existing is None else con.execute(
            "SELECT count(*) FROM engine.weather WHERE acquisition_id = ?", [acquisition_id],
        ).fetchone()[0]
    return acquisition_id, count, existing is None


def checkpoint(con) -> None:
    con.execute("CHECKPOINT")
