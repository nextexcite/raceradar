"""Fit and replay versioned local probabilistic forecast postprocessing."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date, timedelta
import math
from statistics import NormalDist, fmean, median, pvariance
from zoneinfo import ZoneInfo

from .benchmark import Pair, SITES


Z_10 = NormalDist().inv_cdf(0.10)
Z_90 = -Z_10
MIN_TRAIN_DAYS = 14
SIGMA_FLOOR = 0.25
MODEL_VERSION = "raceradar-gaussian-calibration-v1"


@dataclass(frozen=True)
class Fit:
    method: str
    center: float
    bias: float
    slope_adjustment: float
    base_sigma: float
    spread_weight: float
    spread_scale: float
    training_days: int
    training_samples: int
    training_last_day: str

    def distribution(self, forecast: float, spread: float | None = None) -> tuple[float, float]:
        mean = forecast + self.bias + self.slope_adjustment * (forecast - self.center)
        if self.spread_weight > 0:
            if spread is None or spread < 0 or not math.isfinite(spread):
                raise ValueError("this fit requires a verified ensemble spread")
            sigma = math.hypot(self.base_sigma, math.sqrt(self.spread_weight) * spread / self.spread_scale)
        else:
            sigma = self.base_sigma
        return mean, sigma


def gaussian_crps(mean: float, sigma: float, observed: float) -> float:
    if sigma == 0:
        return abs(mean - observed)
    z = (observed - mean) / sigma
    return sigma * (
        z * math.erf(z / math.sqrt(2)) + math.sqrt(2 / math.pi) * math.exp(-z * z / 2)
        - 1 / math.sqrt(math.pi)
    )


def fit(rows: list[Pair], method: str) -> Fit:
    days = {row.local_day for row in rows}
    if len(days) < MIN_TRAIN_DAYS:
        raise ValueError(f"at least {MIN_TRAIN_DAYS} distinct training weather days are needed")
    if method not in {"median_bias", "gaussian_regression"}:
        raise ValueError("unknown calibration method")
    forecasts = [row.forecast for row in rows]
    errors = [row.observed - row.forecast for row in rows]
    center = fmean(forecasts)
    variance = pvariance(forecasts)
    slope = 0.0
    if method == "gaussian_regression" and variance > 0:
        slope = min(1.0, max(-0.8, fmean(
            (forecast - center) * error for forecast, error in zip(forecasts, errors, strict=True)
        ) / variance))
    spreads = [row.spread for row in rows]
    spread_scale = 1.0
    use_spread = method == "gaussian_regression" and all(
        spread is not None and math.isfinite(spread) and spread >= 0 for spread in spreads
    ) and len(set(spreads)) > 1
    if use_spread:
        spread_scale = max(0.1, math.sqrt(fmean(spread ** 2 for spread in spreads)))

    best = (math.inf, None)
    for slope_factor in ((0.0, 0.5, 1.0) if slope else (0.0,)):
        adjustment = slope * slope_factor
        residuals = [error - adjustment * (forecast - center)
                     for error, forecast in zip(errors, forecasts, strict=True)]
        bias = median(residuals)
        residual_variance = max(SIGMA_FLOOR ** 2, fmean((error - bias) ** 2 for error in residuals))
        for spread_fraction in ((0.0, 0.25, 0.5, 0.75) if use_spread else (0.0,)):
            weight = residual_variance * spread_fraction
            for scale in (0.65, 0.85, 1.0, 1.25):
                sigma = max(SIGMA_FLOOR, math.sqrt(residual_variance - weight) * scale)
                candidate = Fit(method, center, bias, adjustment, sigma, weight, spread_scale,
                                len(days), len(rows), max(days).isoformat())
                score = fmean(gaussian_crps(*candidate.distribution(row.forecast, row.spread), row.observed)
                              for row in rows)
                if score < best[0]:
                    best = score, candidate
    assert best[1] is not None
    return best[1]


def score(rows: list[Pair], points: list[tuple[float, float, float]], probabilistic: bool) -> dict:
    return {
        "samples": len(rows),
        "weather_days": len({row.local_day for row in rows}),
        "mae_c": fmean(abs(mean - observed) for mean, _, observed in points),
        "bias_c": fmean(mean - observed for mean, _, observed in points),
        "crps_c": fmean(gaussian_crps(mean, sigma, observed) for mean, sigma, observed in points),
        "p10_p90_coverage": None if not probabilistic else fmean(
            mean + sigma * Z_10 <= observed <= mean + sigma * Z_90 for mean, sigma, observed in points
        ),
        "p10_p90_width_c": None if not probabilistic else fmean(
            sigma * (Z_90 - Z_10) for _, sigma, _ in points
        ),
    }


def evaluate(rows: list[Pair], candidate: Fit | None) -> dict:
    points = [
        (*((row.forecast, 0.0) if candidate is None else
           candidate.distribution(row.forecast, row.spread)), row.observed)
        for row in rows
    ]
    return score(rows, points, probabilistic=candidate is not None)


def climatology(training: list[Pair], testing: list[Pair], city: str) -> dict:
    zone = ZoneInfo(SITES[city].timezone)
    by_hour = defaultdict(list)
    for row in training:
        by_hour[row.valid_at.astimezone(zone).hour].append(row.observed)
    points = []
    for row in testing:
        values = by_hour.get(row.valid_at.astimezone(zone).hour)
        if not values:
            values = [record.observed for record in training]
        points.append((fmean(values), max(SIGMA_FLOOR, math.sqrt(pvariance(values))), row.observed))
    return score(testing, points, probabilistic=True)


def key(row: Pair) -> tuple:
    return row.city, row.station, row.product, row.model, row.lead_hours, row.variable


def grouped(rows: list[Pair]) -> dict[tuple, list[Pair]]:
    groups = defaultdict(list)
    for row in rows:
        groups[key(row)].append(row)
    return dict(groups)


def train(rows: list[Pair], holdout_days: int = 14, folds: int = 2) -> dict:
    if holdout_days < 1 or folds < 1:
        raise ValueError("holdout days and folds must both be positive")
    if not rows:
        raise ValueError("no paired forecasts and observations are available")

    groups = grouped(rows)
    latest_by_city = {}
    for row in rows:
        latest_by_city[row.city] = max(latest_by_city.get(row.city, row.local_day), row.local_day)
    result = []
    skipped = []
    for group, pairs in sorted(groups.items()):
        city, station, product, model, lead, variable = group
        end = latest_by_city[city] + timedelta(days=1)
        blocks = []
        for step in range(folds, 0, -1):
            start = end - timedelta(days=holdout_days * step)
            stop = start + timedelta(days=holdout_days)
            # Leave a lead-length embargo before the first verifying day. A
            # training observation from inside that embargo would have been
            # unavailable when the earliest held-out forecast was issued.
            cutoff = start - timedelta(hours=lead)
            training = [row for row in pairs if row.local_day < cutoff]
            testing = [row for row in pairs if start <= row.local_day < stop]
            if len({row.local_day for row in training}) < MIN_TRAIN_DAYS or not testing:
                continue
            baseline = fit(training, "median_bias")
            candidate = fit(training, "gaussian_regression")
            blocks.append({
                "test_first_day": start.isoformat(), "test_last_day": (stop - timedelta(days=1)).isoformat(),
                "training_cutoff_exclusive": cutoff.isoformat(),
                "climatology": climatology(training, testing, city),
                "raw": evaluate(testing, None), "bias_only": evaluate(testing, baseline),
                "candidate": evaluate(testing, candidate), "candidate_fit": asdict(candidate),
            })
        group_info = dict(city=city, station=station, product=product, model=model,
                          lead_hours=lead, variable=variable)
        if len(blocks) < folds:
            skipped.append(group_info | {"reason": "insufficient days for all requested temporal folds"})
            continue
        final_fit = fit(pairs, "gaussian_regression")
        baseline_refit = fit(pairs, "median_bias")
        wins = sum(block["candidate"]["crps_c"] + 1e-9 < block["bias_only"]["crps_c"] for block in blocks)
        result.append(group_info | {
            "status": "shadow_only",
            "candidate_wins_over_bias_only": wins,
            "folds": blocks,
            "refit": asdict(final_fit),
            "bias_refit": asdict(baseline_refit),
        })
    return {
        "version": MODEL_VERSION,
        "validation": "expanding-window calendar holdouts with lead-length training embargo, by station/model/field",
        "groups": result,
        "skipped": skipped,
    }


def group_map(model: dict) -> dict[tuple, dict]:
    if model.get("version") != MODEL_VERSION:
        raise ValueError("incompatible calibration model version")
    return {
        (item["city"], item["station"], item["product"], item["model"],
         item["lead_hours"], item["variable"]): item for item in model["groups"]
    }


def replay(rows: list[Pair], model: dict, day: date | None = None) -> list[dict]:
    models = group_map(model)
    replayed = []
    for row in sorted(rows, key=lambda item: (item.city, item.valid_at, item.model, item.lead_hours, item.variable)):
        if day is not None and row.local_day != day:
            continue
        group = models.get(key(row))
        if group is None:
            continue
        block = next((block for block in group["folds"]
                      if block["test_first_day"] <= row.local_day.isoformat() <= block["test_last_day"]), None)
        if block is None:
            continue
        fit_result = Fit(**block["candidate_fit"])
        mean, sigma = fit_result.distribution(row.forecast, row.spread)
        replayed.append({
            "city": row.city, "station": row.station, "product": row.product, "model": row.model,
            "local_day": row.local_day, "valid_at_utc": row.valid_at, "lead_hours": row.lead_hours,
            "variable": row.variable, "observed_c": row.observed, "raw_c": row.forecast,
            "shadow_p10_c": mean + Z_10 * sigma, "shadow_p50_c": mean, "shadow_p90_c": mean + Z_90 * sigma,
            "training_last_day": fit_result.training_last_day,
        })
    return replayed


def condition_bounds(temp: NormalDist, dew: NormalDist, temperature_cut: float, dew_cut: float) -> tuple[float, float]:
    """Bounds for the joint warm-humid event without assuming independent errors."""
    p_temp = 1.0 - temp.cdf(temperature_cut)
    p_dew = 1.0 - dew.cdf(dew_cut)
    return max(0.0, p_temp + p_dew - 1.0), min(p_temp, p_dew)


def action_for_bounds(lower: float, upper: float) -> str:
    if lower >= 0.5:
        return "plan_for_warm_humid"
    return "usual_plan" if upper < 0.5 else "uncertain"


def weather_decisions(rows: list[dict], temperature_cut: float, dew_cut: float) -> list[dict]:
    groups = defaultdict(dict)
    for row in rows:
        group = (row["city"], row["station"], row["product"], row["model"],
                 row["local_day"], row["valid_at_utc"], row["lead_hours"])
        groups[group][row["variable"]] = row
    decisions = []
    for group, fields in sorted(groups.items()):
        if not {"temperature_c", "dew_point_c"} <= fields.keys():
            continue
        temp, dew = fields["temperature_c"], fields["dew_point_c"]
        low, high = condition_bounds(*(
            NormalDist(row["shadow_p50_c"],
                       (row["shadow_p90_c"] - row["shadow_p10_c"]) / (Z_90 - Z_10))
            for row in (temp, dew)
        ), temperature_cut, dew_cut)
        action = action_for_bounds(low, high)
        city, station, product, model, day, at, lead = group
        decisions.append({
            "city": city, "station": station, "product": product, "model": model, "local_day": day,
            "valid_at_utc": at, "lead_hours": lead, "calibration_version": MODEL_VERSION,
            "policy_version": "warm-humid-trigger-v1",
            "action": action, "probability_lower": low, "probability_upper": high,
            "raw_triggered": temp["raw_c"] >= temperature_cut and dew["raw_c"] >= dew_cut,
            "observed_triggered": temp["observed_c"] >= temperature_cut and dew["observed_c"] >= dew_cut,
            "evidence": {field: fields[field] for field in ("temperature_c", "dew_point_c")},
            "recheck": "Latest same-product forecast and a recent representative course observation",
        })
    return decisions
