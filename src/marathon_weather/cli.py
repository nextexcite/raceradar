from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import duckdb

from . import calibration_cli, metar, provider, radar, store


GUANGZHOU = (
    "guangzhou-2026", "Guangzhou Marathon 2026", 23.1400, 113.3220,
    "Asia/Shanghai", date(2026, 12, 20), time(6), time(13),
)
LEGACY_TABLES = (
    "races", "history_daily", "history_synop", "history_metar",
    "metar_raw", "forecast_snapshots", "observations_2026",
)


def local_time(value: str) -> time:
    if not re.fullmatch(r"[0-9]{2}:[0-9]{2}", value):
        raise argparse.ArgumentTypeError("use a local clock time in HH:MM format")
    try:
        return time.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def result(data: dict | list) -> None:
    print(json.dumps(data, ensure_ascii=False, default=str, indent=2))


def open_race(args) -> tuple:
    with store.connect(args.db, read_only=True) as con:
        return store.get_race(con, args.race_id)


def acquire_weather(args, race: tuple, day: date, kind: str,
                    checkpoint: radar.CourseCheckpoint | None = None) -> dict:
    race_id, _, lat, lon, zone, _, start, end = race
    if checkpoint is not None:
        if kind != "forecast":
            raise ValueError("checkpoint acquisition requires a forecast")
        lat, lon = checkpoint.latitude, checkpoint.longitude
    start_utc, end_utc = store.utc_window(day, start, end, zone)
    now = datetime.now(timezone.utc)
    effective_start = start_utc
    if kind == "forecast":
        if end_utc < now:
            return {"race_id": race_id, "race_date": day, "status": "race_window_ended"}
        effective_start = max(start_utc, now)
        horizon = now.date() + timedelta(days=15)
        if end_utc.date() > horizon:
            return {
                "race_id": race_id, "race_date": day, "status": "outside_forecast_horizon",
                "earliest_api_date_utc": end_utc.date() - timedelta(days=15),
                "latest_available_utc_date": horizon,
            }
    if checkpoint is not None:
        effective_start = effective_start.replace(minute=0, second=0, microsecond=0)
        floor = end_utc.replace(minute=0, second=0, microsecond=0)
        if floor != end_utc and (floor + timedelta(hours=1)).date() <= horizon:
            end_utc = floor + timedelta(hours=1)
    first_hour = effective_start.replace(minute=0, second=0, microsecond=0)
    if first_hour < effective_start:
        first_hour += timedelta(hours=1)
    hours_expected = max(0, (end_utc - first_hour) // timedelta(hours=1) + 1)
    if not hours_expected:
        return {"race_id": race_id, "race_date": day, "status": "no_remaining_hourly_targets"}
    request_kind = kind
    model = args.model
    if kind == "archive":
        model = model or "era5"
    elif not args.deterministic:
        request_kind = "ensemble"
        model = model or "ecmwf_ifs025"
    provider_name = "open-meteo-ensemble" if request_kind == "ensemble" else "open-meteo"
    parse = provider.parse_ensemble if request_kind == "ensemble" else provider.parse_hourly
    url, payload = provider.fetch(
        lat, lon, effective_start.date(), end_utc.date(), kind=request_kind, model=model,
    )
    retrieved_at = datetime.now(timezone.utc)
    rows = [
        row for row in parse(payload)
        if effective_start <= row["valid_at"] <= end_utc
    ]
    if not any(row["temperature_c"] is not None for row in rows):
        raise ValueError("provider returned no usable temperatures in the race window")
    with store.connect(args.db) as con:
        if checkpoint is not None:
            store.initialize(con)
        acquisition_id, count, inserted = store.save_acquisition(
            con, race_id, kind, provider_name, model or "best_match", url,
            payload, rows, retrieved_at, edition_date=day,
            checkpoint=checkpoint.location if checkpoint else None,
        )
        store.checkpoint(con)
    return {
        "race_id": race_id, "date_local": day, "kind": kind,
        "model": model or "best_match", "provider": provider_name, "status": "ingested" if inserted else "already_present",
        "acquisition_id": acquisition_id, "hours_loaded": count, "hours_expected": hours_expected,
        "response_hours_with_temperature": sum(row["temperature_c"] is not None for row in rows),
    }


def acquire_forecasts(args, race: tuple, day: date, config: dict) -> list[dict]:
    points = radar.course_checkpoints(config)
    start = acquire_weather(args, race, day, "forecast")
    entries = [start]
    if start["status"] not in ("ingested", "already_present"):
        return entries
    for checkpoint in points.values():
        try:
            entry = acquire_weather(args, race, day, "forecast", checkpoint)
        except (OSError, ValueError, RuntimeError, duckdb.Error) as exc:
            entry = {"race_id": race[0], "date_local": day, "status": "failed", "error": str(exc)}
        entries.append({**entry, "checkpoint_km": checkpoint.km, "checkpoint_name": checkpoint.name})
    return entries


def acquire_metar(args, race: tuple, day: date) -> dict:
    race_id, _, _, _, zone, *_ = race
    if args.from_dir is None:
        # Fetch on UTC day boundaries, including both sides of any local offset
        # change, then filter normalized samples by the requested local day.
        local = ZoneInfo(zone)
        start = datetime.combine(day, time.min, local).astimezone(timezone.utc).date()
        end = (datetime.combine(day + timedelta(days=1), time.min, local)
               .astimezone(timezone.utc) - timedelta(microseconds=1)).date()
        requests = []
        for index in range((end - start).days + 1):
            utc_day = start + timedelta(days=index)
            url, raw = metar.download(args.station, utc_day, "Etc/UTC")
            requests.append((url, raw, utc_day, "Etc/UTC", datetime.now(timezone.utc)))
    else:
        path = args.from_dir / f"{args.station}_{day}.csv"
        raw_bytes = path.read_bytes()
        metadata = json.loads(path.with_suffix(".json").read_text())
        if not isinstance(metadata, dict) or not all(
            isinstance(metadata.get(key), str) for key in ("sha256", "source_url", "retrieved_at")
        ):
            raise ValueError(f"invalid METAR source manifest for {day}")
        if hashlib.sha256(raw_bytes).hexdigest() != metadata["sha256"]:
            raise ValueError(f"METAR source file checksum differs from manifest for {day}")
        url = metar.request_url(args.station, day, zone)
        if metadata["source_url"] != url:
            raise ValueError(f"METAR source URL differs from manifest for {day}")
        retrieved_at = datetime.fromisoformat(metadata["retrieved_at"])
        if retrieved_at.utcoffset() is None:
            raise ValueError("METAR retrieval time needs a UTC offset")
        requests = [(url, raw_bytes.decode("utf-8"), day, zone, retrieved_at)]
    parsed = []
    for url, raw, source_day, source_zone, retrieved_at in requests:
        rows, raw_count = metar.parse(raw, args.station, source_day, source_zone)
        rows = [
            row for row in rows
            if row["valid_at"].astimezone(ZoneInfo(zone)).date() == day
        ]
        if rows:
            parsed.append((url, raw, rows, raw_count, retrieved_at))
    if not parsed:
        raise ValueError(f"IEM returned no valid observations for {day}")
    by_id = {}
    with store.connect(args.db) as con:
        for url, raw, rows, raw_count, retrieved_at in parsed:
            acquisition_id, count, inserted = store.save_acquisition(
                con, race_id, "station", "iem", args.station, url, raw, rows, retrieved_at,
                edition_date=day,
            )
            by_id[acquisition_id] = dict(
                samples=count, reports_in_raw_response=raw_count, inserted=inserted,
            )
        store.checkpoint(con)
    return {"race_id": race_id, "date_local": day, "station": args.station, "acquisitions": by_id}


def monitor(args) -> int:
    configs = radar.load_watchlist(args.watchlist)
    targets = [
        (entry["id"], entry["name"], entry["latitude"], entry["longitude"],
         entry["timezone"], entry["date"], local_time(entry["window_start"]),
         local_time(entry["window_end"]))
        for entry in configs.values() if entry["monitor"]
    ]
    with store.connect(args.db) as con:
        store.initialize(con)
        for race in targets:
            store.add_race(con, race)
        store.checkpoint(con)
    entries = []
    for race in targets:
        race_id, _, _, _, zone, day, *_ = race
        today = datetime.now(ZoneInfo(zone)).date()
        if not 0 <= (day - today).days <= 14:
            entries.append({"race_id": race_id, "status": "outside_monitoring_window",
                            "first_local_date": day - timedelta(days=14), "race_date": day})
            continue
        try:
            entries.extend(acquire_forecasts(args, race, day, configs[race_id]))
        except (OSError, ValueError, RuntimeError, duckdb.Error) as exc:
            entries.append({"race_id": race_id, "status": "failed", "error": str(exc)})
    result(entries)
    return int(any(entry["status"] == "failed" for entry in entries))


def status(args) -> None:
    with store.connect(args.db, read_only=True) as con:
        races = con.execute("SELECT * FROM engine.races ORDER BY event_date, race_id").fetchall()
        grouped = con.execute("""
            SELECT race_id, kind, provider, model, count(DISTINCT acquisition_id),
                   count(valid_at), max(retrieved_at)
            FROM engine.acquisitions JOIN engine.weather USING (acquisition_id)
            GROUP BY ALL ORDER BY 1, 2, 3, 4
        """).fetchall()
        main_tables = {
            row[0] for row in con.execute("""
                SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'
            """).fetchall()
        }
        legacy = {
            table: con.execute(f"SELECT count(*) FROM main.{table}").fetchone()[0]
            for table in LEGACY_TABLES if table in main_tables
        }
    result({
        "database": str(args.db), "races": races, "recovered_tables": legacy,
        "ingestion": [
            dict(zip(("race_id", "kind", "provider", "model", "acquisitions", "samples",
                      "last_retrieved_at_utc"), row))
            for row in grouped
        ],
    })


def brief(args) -> None:
    race_id, name, _, _, zone, event_date, start, end = open_race(args)
    print(f"# {name}\n\n{event_date} · {start:%H:%M}–{end:%H:%M} {zone}\n")
    with store.connect(args.db, read_only=True) as con:
        forecasts = con.execute("""
            SELECT acquisition_id, provider, model, retrieved_at FROM engine.acquisitions
            WHERE race_id = ? AND kind = 'forecast'
            QUALIFY row_number() OVER (
                PARTITION BY provider, model ORDER BY retrieved_at DESC, acquisition_id DESC
            ) = 1 ORDER BY model
        """, [race_id]).fetchall()
        history = con.execute("""
            WITH latest AS (
                SELECT acquisition_id, edition_date, model
                FROM engine.acquisitions WHERE race_id = ? AND kind = 'archive'
                QUALIFY row_number() OVER (
                    PARTITION BY edition_date, provider, model
                    ORDER BY retrieved_at DESC, acquisition_id DESC
                ) = 1
            )
            SELECT edition_date, model, count(temperature_c), min(temperature_c),
                   max(temperature_c), min(dew_point_c), max(dew_point_c)
            FROM latest JOIN engine.weather USING (acquisition_id)
            GROUP BY edition_date, model ORDER BY edition_date, model
        """, [race_id]).fetchall()
        if not forecasts:
            print("No race-day forecast collected. Historical rows are reanalysis.\n")
        for acquisition_id, source, model, retrieved_at in forecasts:
            print(f"## {source} {model} · retrieved {retrieved_at:%Y-%m-%d %H:%M} UTC\n")
            columns = (
                "Temp °C", "Dew point °C", "RH %", "Wind km/h", "Gust km/h", "Rain %", "Rain mm",
            )
            ensemble = source == "open-meteo-ensemble"
            if ensemble:
                columns += ("Temp P10 °C", "Temp P90 °C", "Temp members", "Rain members")
                print("Weather values are member medians. Rain % is the fraction of available"
                      " members with at least 0.1 mm in the preceding hour.\n")
            print("| Local time | " + " | ".join(columns) + " |")
            print("|---|" + "---:|" * len(columns))
            rows = con.execute("""
                SELECT w.valid_at, w.temperature_c, w.dew_point_c, w.relative_humidity_pct,
                       w.wind_speed_kmh, w.wind_gust_kmh, w.precipitation_probability_pct,
                       w.precipitation_mm, e.temperature_p10_c, e.temperature_p90_c,
                       e.temperature_member_count, e.precipitation_member_count
                FROM engine.weather w
                LEFT JOIN engine.ensemble_ranges e USING (acquisition_id, valid_at)
                WHERE w.acquisition_id = ? ORDER BY w.valid_at
            """, [acquisition_id]).fetchall()
            for valid_at, *values in rows:
                local = valid_at.astimezone(ZoneInfo(zone))
                print(f"| {local:%m-%d %H:%M %z} | "
                      + " | ".join(map(fmt, values[:len(columns)])) + " |")
            print()
    if history:
        print("## Historical race windows · Open-Meteo reanalysis\n")
        print("| Local date | Model | Hours | Min °C | Max °C | Min dew point °C | Max dew point °C |")
        print("|---|---|---:|---:|---:|---:|---:|")
        for day, model, count, *values in history:
            print(f"| {day} | {model} | {count} | " + " | ".join(map(fmt, values)) + " |")
        print()
    print("Hourly values represent the selected grid point. Airport observations are available separately.")
    print("The report has no verified wet-bulb globe temperature (WBGT).")


def fmt(value) -> str:
    return "—" if value is None else str(value) if isinstance(value, int) else f"{value:.1f}"


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(description="Collect weather for a marathon race window")
    cli.add_argument(
        "--db", type=Path,
        default=Path(os.getenv("MARATHON_WEATHER_DB", "data/guangzhou_marathon_weather.duckdb")),
    )
    commands = cli.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="Create engine tables in a new or existing DuckDB")
    init.add_argument("--seed-guangzhou", action="store_true")
    add = commands.add_parser("race-add", help="Register a race using coordinates and an IANA time zone")
    add.add_argument("race_id")
    add.add_argument("--name", required=True)
    add.add_argument("--latitude", type=float, required=True)
    add.add_argument("--longitude", type=float, required=True)
    add.add_argument("--timezone", required=True)
    add.add_argument("--date", type=date.fromisoformat, required=True)
    add.add_argument("--start", type=local_time, required=True)
    add.add_argument("--end", type=local_time, required=True)
    for command in ("forecast", "archive", "metar", "brief"):
        sub = commands.add_parser(command)
        sub.add_argument("race_id")
        if command in ("forecast", "archive"):
            sub.add_argument("--model")
        if command == "forecast":
            sub.add_argument("--watchlist", type=Path, default=Path("data/races.toml"))
            sub.add_argument("--deterministic", action="store_true",
                             help="Use the deterministic endpoint instead of the ensemble")
        if command in ("archive", "metar"):
            sub.add_argument("dates", type=date.fromisoformat, nargs="+")
        if command == "metar":
            sub.add_argument("--station", required=True)
            sub.add_argument("--from-dir", type=Path)
    insight = commands.add_parser("radar", help="Show race decisions, split exposure and forecast changes")
    insight.add_argument("race_id")
    insight.add_argument("--watchlist", type=Path, default=Path("data/races.toml"))
    insight.add_argument("--finish", action="append", default=[], help="Goal as H:MM, repeat to compare")
    insight.add_argument("--wave", type=local_time, help="Override the listed race wave starts")
    watch = commands.add_parser("monitor", help="Collect for races within 14 local days")
    watch.add_argument("--watchlist", type=Path, default=Path("data/races.toml"))
    watch.add_argument("--model", help="Open-Meteo ensemble model")
    watch.set_defaults(deterministic=False)
    calibration_cli.add_parser(commands)
    commands.add_parser("status", help="Show stored races and acquisition counts")
    return cli


def main() -> int:
    args = parser().parse_args()
    try:
        if args.command in ("init", "race-add"):
            with store.connect(args.db) as con:
                store.initialize(con)
                race = GUANGZHOU if args.command == "init" and args.seed_guangzhou else None
                if args.command == "race-add":
                    race = (
                        args.race_id, args.name, args.latitude, args.longitude,
                        args.timezone, args.date, args.start, args.end,
                    )
                inserted = store.add_race(con, race) if race is not None else None
                store.checkpoint(con)
            result({"database": str(args.db), "race_inserted": inserted})
        elif args.command == "monitor":
            return monitor(args)
        elif args.command == "calibration":
            return calibration_cli.run(args)
        elif args.command == "status":
            status(args)
        elif args.command == "brief":
            brief(args)
        elif args.command == "radar":
            print(radar.report(args.db, args.watchlist, args.race_id, args.finish, args.wave))
        elif args.command == "forecast":
            race = open_race(args)
            configs = radar.load_watchlist(args.watchlist) if args.watchlist.exists() else {}
            acquisitions = acquire_forecasts(args, race, race[5], configs.get(args.race_id, {}))
            result(acquisitions)
            return int(any(entry["status"] == "failed" for entry in acquisitions))
        else:
            race = open_race(args)
            acquisitions = []
            for day in args.dates:
                try:
                    entry = (
                        acquire_metar(args, race, day) if args.command == "metar"
                        else acquire_weather(args, race, day, args.command)
                    )
                except (OSError, ValueError, RuntimeError, duckdb.Error) as exc:
                    entry = {"date": day, "status": "failed", "error": str(exc)}
                acquisitions.append(entry)
            result(acquisitions)
            return int(any(entry.get("status") == "failed" for entry in acquisitions))
    except (OSError, ValueError, RuntimeError, ZoneInfoNotFoundError, duckdb.Error) as exc:
        print(f"marathon-weather: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
