"""Command-line workflow for RaceRadar calibration and held-out replay."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import math
from pathlib import Path
from statistics import NormalDist
import tempfile
from zoneinfo import ZoneInfo

from . import benchmark, calibration, radar, store, tokyo_calibration


DEFAULT_DB = Path("data/calibration.duckdb")
DEFAULT_MODEL = Path("data/calibration-v1.json")
AVAILABILITY_BUFFER = timedelta(hours=8)


def add_parser(commands) -> None:
    root = commands.add_parser("calibration", help="Backtest and shadow a trained weather model")
    root.add_argument("--benchmark-db", type=Path, default=DEFAULT_DB)
    actions = root.add_subparsers(dest="calibration_action", required=True)
    collect = actions.add_parser("collect", help="Archive matched forecasts and station observations")
    collect.add_argument("city", choices=benchmark.SITES)
    collect.add_argument("--first", required=True, type=date.fromisoformat)
    collect.add_argument("--last", required=True, type=date.fromisoformat)
    collect.add_argument("--model", action="append", choices=benchmark.MODELS)
    collect.add_argument("--raw-dir", type=Path, help="Replay previously downloaded responses using their source receipts")
    train = actions.add_parser("train", help="Fit with expanding calendar holdouts")
    train.add_argument("--city", choices=benchmark.SITES, action="append")
    train.add_argument("--holdout-days", default=14, type=int)
    train.add_argument("--folds", default=2, type=int)
    train.add_argument("--output", type=Path, default=DEFAULT_MODEL)
    replay = actions.add_parser("replay", help="Compare a held-out morning with raw forecasts")
    replay.add_argument("city", choices=benchmark.SITES)
    replay.add_argument("--day", type=date.fromisoformat, required=True)
    replay.add_argument("--lead-hours", type=int, choices=[lead * 24 for lead in benchmark.LEAD_DAYS])
    replay.add_argument("--model-file", type=Path, default=DEFAULT_MODEL)
    tokyo = actions.add_parser("tokyo", help="Replay Tokyo's two-station ambient temperature model")
    tokyo.add_argument("--day", type=date.fromisoformat, required=True)
    tokyo.add_argument("--observations", type=Path, required=True)
    tokyo.add_argument("--forecasts", type=Path, required=True)
    tokyo.add_argument("--organizer", type=Path)
    shadow = actions.add_parser("shadow", help="Check trained-model applicability to a live race")
    shadow.add_argument("race_id")
    shadow.add_argument("--model-file", type=Path, default=DEFAULT_MODEL)
    shadow.add_argument("--refresh-station", action="store_true",
                        help="Retrieve a matching deterministic product at the benchmark station")


def output_json(value) -> None:
    print(json.dumps(value, default=str, ensure_ascii=False, indent=2, allow_nan=False))


def write_model(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            json.dump(payload, file, ensure_ascii=False, indent=2, allow_nan=False)
            file.write("\n")
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def run(args) -> int:
    if args.calibration_action == "tokyo":
        output_json(tokyo_calibration.evaluate(args.day, args.observations, args.forecasts, args.organizer))
        return 0
    if args.calibration_action == "collect":
        statuses = benchmark.collect(args.benchmark_db, args.city, args.first, args.last,
                                     args.model or list(benchmark.MODELS), args.raw_dir)
        output_json(statuses)
        return int(any("error" in status for status in statuses))
    if args.calibration_action == "train":
        sites = args.city or list(benchmark.SITES)
        with store.connect(args.benchmark_db, read_only=True) as con:
            rows = benchmark.pairs(con, sites)
            sources = con.execute("""
                SELECT id, city, product, url, payload_sha256
                FROM benchmark.sources WHERE city IN (SELECT unnest(?)) ORDER BY id
            """, [sites]).fetchall()
        model = calibration.train(rows, args.holdout_days, args.folds)
        if not model["groups"]:
            raise ValueError("insufficient temporal coverage across all training groups")
        model["sources"] = [
            dict(zip(("id", "city", "product", "url", "payload_sha256"), row, strict=True))
            for row in sources
        ]
        write_model(args.output, model)
        grouped = model["groups"]
        output_json({"file": str(args.output), "pairs": len(rows), "groups": len(grouped),
                     "skipped_groups": len(model["skipped"]),
                     "groups_beating_bias_baseline_in_all_folds": sum(
                         item["candidate_wins_over_bias_only"] == args.folds for item in grouped
                     )})
        return 0
    model = json.loads(args.model_file.read_text())
    if args.calibration_action == "shadow":
        status = shadow_status(args.db, args.race_id, model)
        if args.refresh_station:
            status["station_shadow"] = station_shadow(args.db, args.benchmark_db, args.race_id, model)
        output_json(status)
        return 0
    source_ids = [source["id"] for source in model["sources"] if source["city"] == args.city]
    with store.connect(args.benchmark_db, read_only=True) as con:
        rows = benchmark.pairs(con, [args.city], source_ids)
    if args.lead_hours is not None:
        rows = [row for row in rows if row.lead_hours == args.lead_hours]
    comparison = calibration.replay(rows, model, args.day)
    decisions = calibration.weather_decisions(
        comparison, radar.HEAT_TEMPERATURE_C, radar.HEAT_DEW_POINT_C,
    )
    output_json({"held_out_day": args.day, "station": benchmark.SITES[args.city].station,
                 "paired_values": len(comparison), "decisions": decisions})
    return int(not comparison)


def shadow_status(race_db: Path, race_id: str, model: dict) -> dict:
    groups = calibration.group_map(model)
    with store.connect(race_db, read_only=True) as con:
        race = store.get_race(con, race_id)
        city = race_id.rsplit("-", 1)[0]
        forecasts = con.execute("""
            SELECT DISTINCT provider, model FROM engine.acquisitions
            WHERE race_id = ? AND edition_date = ? AND kind = 'forecast' ORDER BY 1, 2
        """, [race_id, race[5]]).fetchall()
    trained = sorted({(key[1], key[2], key[3]) for key in groups if key[0] == city})
    matched = [(provider, name) for provider, name in forecasts
               if any((product, candidate) == (provider, name) for _, product, candidate in trained)]
    reason = "no live race forecasts have been collected"
    if forecasts:
        reason = ("live course representativeness and as-issued lead still require verification"
                  if matched else "live product or model is outside the verified benchmark")
    return {
        "race_id": race_id,
        "calibration_version": calibration.MODEL_VERSION,
        "mode": "shadow_only",
        "live_forecast_products": forecasts,
        "trained_station_products": trained,
        "product_matches": matched,
        "calibration_applied": False,
        "reason": reason,
    }


def station_shadow(race_db: Path, benchmark_db: Path, race_id: str, model: dict) -> dict:
    """Replay the learned model on a matching, currently available station product."""
    with store.connect(race_db, read_only=True) as con:
        _, _, race_lat, race_lon, race_zone, day, start, end = store.get_race(con, race_id)
    city = race_id.rsplit("-", 1)[0]
    site = benchmark.SITES.get(city)
    if site is None:
        return {"status": "unsupported_station"}
    start_utc, end_utc = store.utc_window(day, start, end, race_zone)
    now = datetime.now(timezone.utc)
    if end_utc < now:
        return {"status": "race_window_ended"}
    # The API's nominal offset is not a model initialization or public release
    # timestamp. Allow conservative publication lag and require a real response.
    leads = [days * 24 for days in benchmark.LEAD_DAYS
             if end_utc - timedelta(days=days) + AVAILABILITY_BUFFER <= now]
    if not leads:
        return {"status": "no_matching_lead_within_horizon"}
    models = calibration.group_map(model)
    forecasts = []
    for name in benchmark.MODELS:
        url = benchmark.previous_request(site, name, day, day)
        try:
            raw, retrieved_at = benchmark.fetch(url)
            rows = [row for row in benchmark.forecast_rows(raw) if start_utc <= row[0] <= end_utc]
            by_lead = {lead: [row for row in rows if row[1] == lead and
                              row[4] is not None and row[5] is not None] for lead in leads}
            usable = [lead for lead in leads if by_lead[lead]]
            if not usable:
                forecasts.append({"model": name, "status": "no_matching_forecast_values"})
                continue
            lead = max(usable, key=lambda horizon: (len(by_lead[horizon]), -horizon))
            estimates = station_estimates(models, site, name, lead, by_lead[lead])
            if not estimates:
                forecasts.append({"model": name, "status": "no_matching_fit"})
                continue
            with store.connect(benchmark_db) as con:
                con.execute(benchmark.SCHEMA)
                benchmark.ingest(con, site, benchmark.ARCHIVE_PRODUCT, name, url, retrieved_at, raw, rows)
                store.checkpoint(con)
            forecasts.append({"model": name, "status": "shadow_estimate", "nominal_lead_hours": lead,
                              "retrieved_at_utc": retrieved_at, "source_url": url, "estimates": estimates})
        except (OSError, ValueError, KeyError) as exc:
            forecasts.append({"model": name, "status": "unavailable", "error": str(exc)})
    return {
        "station": site.station, "latitude": site.latitude, "longitude": site.longitude,
        "distance_from_start_km": distance_km(race_lat, race_lon, site.latitude, site.longitude),
        "product": benchmark.ARCHIVE_PRODUCT,
        "scope": "station-point experiment using nominal fixed-lead slices",
        "forecasts": forecasts,
    }


def station_estimates(models: dict, site: benchmark.Site, name: str, lead: int,
                      rows: list[tuple]) -> list[dict]:
    zone = ZoneInfo(site.timezone)
    estimates = []
    for at, _, lat, lon, temp, dew, _ in rows:
        nominal_origin = (at - timedelta(hours=lead)).astimezone(zone).date()
        values = {}
        distributions = {}
        for variable, value in (("temperature_c", temp), ("dew_point_c", dew)):
            group = models.get((site.city, site.station, benchmark.ARCHIVE_PRODUCT, name, lead, variable))
            if group is None:
                continue
            fit_key = "refit" if (variable == "dew_point_c" and
                                  group["candidate_wins_over_bias_only"] == len(group["folds"])) else "bias_refit"
            fit = calibration.Fit(**group[fit_key])
            if date.fromisoformat(fit.training_last_day) >= nominal_origin:
                continue
            mean, sigma = fit.distribution(value)
            distributions[variable] = NormalDist(mean, sigma)
            values[variable] = {
                "method": fit.method, "training_last_day": fit.training_last_day, "raw_c": value,
                "p10_c": mean + calibration.Z_10 * sigma, "p50_c": mean,
                "p90_c": mean + calibration.Z_90 * sigma,
            }
        if values:
            row = {"valid_at_utc": at, "station_local_time": at.astimezone(zone).isoformat(),
                   "returned_grid": [lat, lon], "estimate": values}
            air, dew = distributions.get("temperature_c"), distributions.get("dew_point_c")
            if air is not None and dew is not None and dew.mean <= air.mean:
                low, high = calibration.condition_bounds(
                    air, dew, radar.HEAT_TEMPERATURE_C, radar.HEAT_DEW_POINT_C,
                )
                row["warm_humid_screen"] = {
                    "probability_lower": low, "probability_upper": high,
                    "action": calibration.action_for_bounds(low, high),
                }
            estimates.append(row)
    return estimates


def distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    dlat, dlon = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = (math.sin(dlat / 2) ** 2 + math.cos(math.radians(lat1)) *
         math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2)
    return 6371.0 * 2 * math.asin(min(1.0, math.sqrt(a)))
