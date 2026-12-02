"""Tokyo ambient-temperature calibration against neighborhood station panels."""

from __future__ import annotations

from collections import defaultdict
import csv
from datetime import date, datetime, time, timedelta
from statistics import fmean, median
from zoneinfo import ZoneInfo

from . import benchmark, course_calibration


MODEL_VERSION = "tokyo-ambient-v3"
ZONE = ZoneInfo("Asia/Tokyo")
HOURS = range(9, 17)
LEADS = (24, 72)
JMA = "47662"
MUNICIPAL_STATIONS = ("A104", "A111", "A102")
PANELS = {"start": ("A104", "A111"), "finish": (JMA, "A102")}
PHASES = {9: "start", 11: "two_hour", 13: "four_hour"}
METHODS = ("raw", "v2", "v3_local", "v3_anchored", "selected")
VALIDATION_DAYS = 7
MIN_VALIDATION_DAYS = 5


def read_series(path, key_fields):
    series = defaultdict(dict)
    with path.open(newline="", encoding="utf-8") as file:
        for row in csv.DictReader(file):
            at = local_time(row["time"])
            key = tuple(row[field] for field in key_fields)
            level = benchmark.finite_number(row["temperature_c"])
            if level is None or not -40 <= level <= 60:
                raise ValueError(f"invalid ambient temperature for {key} at {at}")
            if at in series[key]:
                raise ValueError(f"duplicate series timestamp for {key} at {at}")
            series[key][at] = level
    return series


def local_time(value):
    at = datetime.fromisoformat(value)
    if at.utcoffset() is None:
        raise ValueError("Tokyo inputs require explicit timestamp offsets")
    return at.astimezone(ZONE)


def panel_reference(observations, stations):
    times = set.intersection(*(set(observations[(station,)]) for station in stations))
    return {
        at: tuple(observations[(station,)][at] for station in stations)
        for at in sorted(times) if at.hour in HOURS and at.time() == time(at.hour)
    }


def train(name, lead, race_day, forecasts, observations, station):
    rows = [
        benchmark.Pair("tokyo", station, benchmark.ARCHIVE_PRODUCT, name, lead, at, at.date(),
                       "temperature_c", forecasts[at], median(values))
        for at, values in observations.items() if at in forecasts
    ]
    return course_calibration.fit_local(rows, race_day, ZONE.key)


def score_day(day, sector, stations, name, lead, observations, forecasts, v2, v3, selected="v2"):
    anchor = datetime.combine(day, time(min(HOURS)), ZONE)
    level_shift = v2.bias_at(anchor) - v3.bias_at(anchor)
    points = []
    for at, values in observations.items():
        if at.date() != day or at not in forecasts:
            continue
        raw = forecasts[at]
        prior = v2.predict(raw, at)[1]
        local = v3.predict(raw, at)[1]
        anchored = local + level_shift
        points.append({
            "time": at.isoformat(), "sector": sector, "model": name, "lead_h": lead,
            "phase": PHASES.get(at.hour, "context"),
            "station_values_c": dict(zip(stations, values, strict=True)),
            "reference_c": median(values), "raw": raw, "v2": prior,
            "v3_local": local, "v3_anchored": anchored,
            "selected": anchored if selected == "v3_anchored" else prior,
        })
    return points


def select_curve(day, sector, stations, name, lead, station_fc, course_fc, jma, reference):
    end = day - timedelta(days=lead // 24)
    first = end - timedelta(days=VALIDATION_DAYS)
    latest = end - timedelta(days=1)
    selection = {"sector": sector, "model": name, "lead_h": lead, "curve": "v2",
                 "validation_first_day": str(first), "validation_last_day": str(latest)}
    fit_cutoff = first - timedelta(days=lead // 24)
    coverage = (
        {at.date() for at in records if at.date() < fit_cutoff and at in forecasts}
        for records, forecasts in ((jma, station_fc), (reference, course_fc))
    )
    if any(len(days) < course_calibration.MIN_TRAIN_DAYS for days in coverage):
        return {**selection, "reason": "insufficient earlier training days"}
    prior = train(name, lead, first, station_fc, jma, JMA)
    local = train(name, lead, first, course_fc, reference, "+".join(stations))
    selection["validation_fit_last_day"] = str(max(prior.training_last_day, local.training_last_day))
    points = []
    for offset in range(VALIDATION_DAYS):
        valid_day = first + timedelta(days=offset)
        checks = score_day(valid_day, sector, stations, name, lead, reference, course_fc, prior, local)
        checkpoints = [point for point in checks if point["phase"] != "context"]
        if len(checkpoints) == len(PHASES):
            points.extend(checkpoints)
    days = len(points) // len(PHASES)
    if days < MIN_VALIDATION_DAYS:
        return {**selection, "validation_days": days, "reason": "insufficient complete holdout mornings"}
    base, candidate = "v2", "v3_anchored"
    change_points = warming_points(points)
    level = {col: fmean(abs(row[col] - row["reference_c"]) for row in points) for col in (base, candidate)}
    warming = {col: fmean(abs(row[col] - row["reference_c"]) for row in change_points) for col in (base, candidate)}
    improved = level[candidate] <= level[base] and warming[candidate] < warming[base]
    return {**selection, "validation_days": days, "level_mae_c": level, "warming_mae_c": warming,
            "curve": candidate if improved else base,
            "reason": "improved warming with equal or lower level error" if improved else "baseline won validation"}


def organizer_evidence(path, day):
    if path is None:
        return []
    with path.open(newline="", encoding="utf-8") as file:
        events = []
        for row in csv.DictReader(file):
            at = local_time(row["time"])
            if at.date() != day or row["sector"] not in PANELS:
                raise ValueError(f"unexpected organizer checkpoint at {at}")
            values = {field: benchmark.finite_number(row[field])
                      for field in ("reported_air_c", "rh_pct", "wbgt_c")}
            events.append({"sector": row["sector"], "event": row["event"], "time": at.isoformat(),
                           **values, "sensor_exposure": "undocumented"})
        return events


def evaluate(day, observations_path, forecasts_path, evidence_path=None):
    observations = read_series(observations_path, ("station",))
    forecasts = read_series(forecasts_path, ("sector", "model", "lead_h"))
    jma = panel_reference(observations, (JMA,))
    scored, fits, selection = [], [], []
    for sector, stations in PANELS.items():
        reference = panel_reference(observations, stations)
        for name in benchmark.MODELS:
            for lead in LEADS:
                station_fc = forecasts[("jma", name, str(lead))]
                course_fc = forecasts[(sector, name, str(lead))]
                v2 = train(name, lead, day, station_fc, jma, JMA)
                v3 = train(name, lead, day, course_fc, reference, "+".join(stations))
                choice = select_curve(day, sector, stations, name, lead, station_fc, course_fc, jma, reference)
                selection.append(choice)
                outcomes = score_day(day, sector, stations, name, lead, reference, course_fc, v2, v3, choice["curve"])
                if not outcomes:
                    raise ValueError(f"no held-out station pairs for {sector} {name} +{lead}h {day}")
                scored.extend(outcomes)
                fits.append({"sector": sector, "model": name, "lead_h": lead,
                             "stations": stations, "training_days": v3.training_days,
                             "last_training_day": v3.training_last_day.isoformat()})
    return {
        "model_version": MODEL_VERSION, "mode": "shadow", "date_jst": day.isoformat(),
        "reference": "Neighborhood ambient temperature from two station series; municipal times retain their hourly archive labels.",
        "fits": fits, "validation_selection": selection, "points": scored, "phase_error": phase_errors(scored),
        "warming_error": phase_errors(warming_points(scored)),
        "organizer_course_evidence": organizer_evidence(evidence_path, day),
    }


def warming_points(points):
    groups = defaultdict(dict)
    for row in points:
        groups[(row["sector"], row["model"], row["lead_h"], row["time"][:10])][row["phase"]] = row
    changes = []
    for checkpoints in groups.values():
        start = checkpoints.get("start")
        if not start:
            continue
        for phase in ("two_hour", "four_hour"):
            later = checkpoints.get(phase)
            if not later:
                continue
            changes.append({**later, **{key: later[key] - start[key] for key in (*METHODS, "reference_c")}})
    return changes


def phase_errors(points):
    groups = defaultdict(list)
    for row in points:
        if row["phase"] != "context":
            groups[(row["sector"], row["lead_h"], row["phase"])].append(row)
    return [
        {"sector": site, "lead_h": lead, "phase": phase, "forecasts": len(rows),
         "mae_c": {col: fmean(abs(row[col] - row["reference_c"]) for row in rows) for col in METHODS}}
        for (site, lead, phase), rows in sorted(groups.items())
    ]
