"""Course-area forecast correction and a time-gated station update."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import math
from statistics import median, quantiles
from zoneinfo import ZoneInfo

from .benchmark import Pair
from .calibration import MIN_TRAIN_DAYS


MODEL_VERSION = "course-local-hourly-v2"
HOUR_SHRINKAGE_DAYS = 14
MIN_HOUR_DAYS = 10
PUBLICATION_BUFFER = timedelta(minutes=30)
UPDATE_HALF_LIFE = timedelta(hours=3)
UPDATE_MAX_AGE = timedelta(hours=4)


@dataclass(frozen=True)
class HourFit:
    bias: float
    weather_days: int


@dataclass(frozen=True)
class LocalFit:
    city: str
    station: str
    product: str
    model: str
    lead_hours: int
    variable: str
    zone: str
    pooled_bias: float
    by_hour: dict[int, HourFit]
    residual_p10: float
    residual_p90: float
    training_days: int
    training_pairs: int
    training_last_day: date

    def bias_at(self, valid_at: datetime) -> float:
        local = valid_at.astimezone(ZoneInfo(self.zone))
        left = self.by_hour.get(local.hour)
        if left is None:
            return self.pooled_bias
        if local.minute == 0 and local.second == 0 and local.microsecond == 0:
            return left.bias
        right = self.by_hour.get((local.hour + 1) % 24)
        if right is None:
            return self.pooled_bias
        part = (local.minute * 60 + local.second + local.microsecond / 1e6) / 3600
        return left.bias + (right.bias - left.bias) * part

    def predict(self, raw: float, valid_at: datetime) -> tuple[float, float, float]:
        center = raw + self.bias_at(valid_at)
        return center + self.residual_p10, center, center + self.residual_p90


@dataclass(frozen=True)
class StationUpdate:
    observed_at: datetime
    observed: float
    forecast_at_station: float


def fit_local(rows: list[Pair], race_day: date, zone_name: str) -> LocalFit:
    groups = {(r.city, r.station, r.product, r.model, r.lead_hours, r.variable) for r in rows}
    if len(groups) != 1:
        raise ValueError("fit a single station, forecast product, lead and field at a time")
    city, station, product, model, lead_hours, variable = groups.pop()
    if lead_hours < 0 or lead_hours % 24:
        raise ValueError("local benchmark requires a nonnegative whole-day lead")
    zone = ZoneInfo(zone_name)
    cutoff = race_day - timedelta(days=lead_hours // 24)
    training = [row for row in rows if row.valid_at.astimezone(zone).date() < cutoff]
    days = {row.valid_at.astimezone(zone).date() for row in training}
    if len(days) < MIN_TRAIN_DAYS:
        raise ValueError(f"expected at least {MIN_TRAIN_DAYS} pre-cutoff observation days")
    errors = [row.observed - row.forecast for row in training]
    pooled = median(errors)
    by_hour = defaultdict(list)
    for row in training:
        local = row.valid_at.astimezone(zone)
        by_hour[local.hour].append((local.date(), row.observed - row.forecast))
    hour_fits = {}
    for hour, samples in by_hour.items():
        count = len({day for day, _ in samples})
        if count >= MIN_HOUR_DAYS:
            shrink = count / (count + HOUR_SHRINKAGE_DAYS)
            bias = pooled + shrink * (median(value for _, value in samples) - pooled)
            hour_fits[hour] = HourFit(bias, count)
    residuals = []
    for row in training:
        available = hour_fits.get(row.valid_at.astimezone(zone).hour)
        bias = available.bias if available is not None else pooled
        residuals.append(row.observed - row.forecast - bias)
    cut_points = quantiles(residuals, n=10, method="inclusive")
    return LocalFit(
        city, station, product, model, lead_hours, variable, zone_name, pooled, hour_fits,
        min(0.0, cut_points[0]), max(0.0, cut_points[-1]), len(days), len(training), max(days),
    )


def latest_update(updates: list[StationUpdate], valid_at: datetime) -> StationUpdate | None:
    target = valid_at.astimezone(timezone.utc)
    usable = [update for update in updates
              if PUBLICATION_BUFFER <= target - update.observed_at.astimezone(timezone.utc)
              <= UPDATE_MAX_AGE]
    return max(usable, key=lambda update: update.observed_at, default=None)


def adjust_with_observation(estimate: float, valid_at: datetime, update: StationUpdate) -> float:
    age = valid_at.astimezone(timezone.utc) - update.observed_at.astimezone(timezone.utc)
    if not PUBLICATION_BUFFER <= age <= UPDATE_MAX_AGE:
        raise ValueError("the station observation is not timely enough for this update")
    innovation = update.observed - update.forecast_at_station
    if not math.isfinite(innovation):
        raise ValueError("the station innovation must be finite")
    return estimate + 2 ** (-age / UPDATE_HALF_LIFE) * innovation
