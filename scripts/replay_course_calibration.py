"""Replay the course-local calibration against historical station and course observations."""

from __future__ import annotations

import argparse
from collections import defaultdict
import csv
from dataclasses import asdict
from datetime import date, datetime, time, timedelta
import json
from pathlib import Path
from statistics import fmean
from zoneinfo import ZoneInfo

from marathon_weather import benchmark, course_calibration as model


EDITIONS = {
    "shenzhen-2024": ("59493", date(2024, 12, 1), "Asia/Shanghai", time(7, 30)),
    "shenzhen-2025": ("59493", date(2025, 12, 7), "Asia/Shanghai", time(7, 30)),
    "tokyo-2025": ("47662", date(2025, 3, 2), "Asia/Tokyo", time(9, 10)),
    "tokyo-2026": ("47662", date(2026, 3, 1), "Asia/Tokyo", time(9, 10)),
}
LEADS = (24, 72)
FIELDS = ("temperature_c", "dew_point_c")
METHODS = ("raw", "median_bias", "course_local", "station_update")
PHASES = {"start": 0, "midrace": 2, "finish": 4}


def training_pairs(archive, observations, edition, name, station, zone):
    path = archive / f"{edition}-{name}.forecast.raw"
    forecasts = benchmark.forecast_rows(path.read_text())
    if not forecasts:
        raise ValueError(f"empty forecast archive for {edition} {name}")
    by_field = defaultdict(list)
    for at, lead, _, _, temp, dew, _ in forecasts:
        if lead not in LEADS or at not in observations:
            continue
        for field, forecast in zip(FIELDS, (temp, dew), strict=True):
            actual = observations[at][field]
            if actual is None or forecast is None:
                continue
            by_field[(lead, field)].append(benchmark.Pair(
                edition.split("-")[0], station, benchmark.ARCHIVE_PRODUCT, name, lead,
                at, at.astimezone(zone).date(), field, forecast, actual,
            ))
    return by_field, list(forecasts[0][2:4])


def phase_times(rows, gun):
    times = sorted({datetime.fromisoformat(row["local_time"]) for row in rows if row["target"] == "station"})
    result = {}
    for phase, hour in PHASES.items():
        target = gun + timedelta(hours=hour)
        closest = min(times, key=lambda at: abs(at - target), default=None)
        if closest is not None and abs(closest - target) <= timedelta(minutes=45):
            result[closest] = phase
    return result


def replay(archive, observations_path, reference_path):
    observed = defaultdict(dict)
    with observations_path.open(newline="") as file:
        for row in csv.DictReader(file):
            at = datetime.fromisoformat(row["time"])
            key = row["race"]
            if at in observed[key]:
                raise ValueError(f"duplicate observation for {key} {at}")
            observed[key][at] = {field: benchmark.finite_number(row[field]) for field in FIELDS}
    references = json.loads(reference_path.read_text())
    predictions = []
    fits = []
    for edition, (station, day, zone_name, clock) in EDITIONS.items():
        zone = ZoneInfo(zone_name)
        phases = phase_times([r for r in references if r["race"] == edition], datetime.combine(day, clock, zone))
        for name in benchmark.MODELS:
            groups, grid = training_pairs(archive, observed[edition], edition, name, station, zone)
            for lead in LEADS:
                for field in FIELDS:
                    fit = model.fit_local(groups[(lead, field)], day, zone_name)
                    fits.append({"race": edition, **asdict(fit), "version": model.MODEL_VERSION})
                    selected = [
                        (datetime.fromisoformat(r["local_time"]), r) for r in references
                        if (r["race"], r["model"], r["lead"], r["variable"]) == (edition, name, lead, field)
                        and r["target"] in ("station", "course")
                    ]
                    if any(r["grid"] != grid for _, r in selected if r["target"] == "station"):
                        raise ValueError(f"training and verification grids differ for {edition} {name}")
                    updates = [model.StationUpdate(at, r["observed"], fit.predict(r["raw"], at)[1])
                               for at, r in selected if r["target"] == "station"]
                    for at, row in selected:
                        lo, center, hi = fit.predict(row["raw"], at)
                        update = model.latest_update(updates, at)
                        nowcast = center if update is None else model.adjust_with_observation(center, at, update)
                        phase = (phases.get(at, "context") if row["target"] == "station"
                                 else "course_start" if row["point"] == "start" else "elite_finish")
                        predictions.append({
                            **row, "phase": phase, "course_local": center, "course_local_p10": lo,
                            "course_local_p90": hi, "station_update": nowcast,
                            "station_update_at": update.observed_at.isoformat() if update else None,
                        })
    return predictions, fits


def summarize(rows, group_fields):
    groups = defaultdict(list)
    for row in rows:
        key = tuple(row[field] for field in group_fields)
        groups[key].append(row)
    results = []
    for key, points in sorted(groups.items()):
        stats = dict(zip(group_fields, key, strict=True))
        stats["locations_times"] = len({(r["race"], r["point"], r["local_time"]) for r in points})
        stats["forecasts"] = len(points)
        stats["station_updates"] = sum(bool(r["station_update_at"]) for r in points)
        stats["absolute_error"] = {
            name: fmean(abs(r[name] - r["observed"]) for r in points) for name in METHODS
        }
        if "course_local_p10" in points[0]:
            stats["course_local_coverage_80"] = fmean(
                r["course_local_p10"] <= r["observed"] <= r["course_local_p90"] for r in points)
        results.append(stats)
    return results


def warming_changes(predictions):
    groups = defaultdict(dict)
    for row in predictions:
        if row["target"] == "station" and row["phase"] in PHASES:
            groups[row["race"], row["model"], row["lead"], row["variable"]][row["phase"]] = row
    results = []
    for points in groups.values():
        if "start" not in points:
            continue
        start = points["start"]
        for phase in ("midrace", "finish"):
            if phase not in points:
                continue
            end = points[phase]
            result = {key: end[key] for key in
                      ("race", "point", "local_time", "lead", "model", "variable", "phase", "station_update_at")}
            result.update({name: end[name] - start[name] for name in (*METHODS, "observed")})
            results.append(result)
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--observations", type=Path, required=True)
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    predictions, fits = replay(args.archive, args.observations, args.reference)
    stations = [r for r in predictions if r["target"] == "station"]
    course = [r for r in predictions if r["target"] == "course"]
    changes = warming_changes(stations)
    result = {
        "model_version": model.MODEL_VERSION, "fits": fits, "predictions": predictions,
        "station_by_edition": summarize(stations, ("race", "lead", "variable")),
        "station_checkpoints": summarize([r for r in stations if r["phase"] in PHASES],
                                         ("lead", "variable", "phase")),
        "station_checkpoints_by_edition": summarize(stations, ("race", "lead", "variable", "phase")),
        "station_changes": summarize(changes, ("lead", "variable", "phase")),
        "station_changes_by_edition": summarize(changes, ("race", "lead", "variable", "phase")),
        "course": summarize(course, ("race", "lead", "variable", "phase")),
        "changes": changes,
    }
    args.output.write_text(json.dumps(result, indent=2, default=str, allow_nan=False) + "\n")
    print(f"Scored {len(predictions)} predictions using {len(fits)} fits and {len(changes)} start-to-phase comparisons")


if __name__ == "__main__":
    main()
