"""Turn race-window forecasts into evidence and decisions for runners."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
import re
import tomllib
from zoneinfo import ZoneInfo

from . import store


MARATHON_KM = 42.195
MILESTONES = (("Start", 0), ("Halfway", MARATHON_KM / 2), ("30 km", 30), ("Finish", MARATHON_KM))
HEAT_TEMPERATURE_C = 24
HEAT_DEW_POINT_C = 20
RAIN_SHARE_PCT = 35
GUST_KMH = 35
FRESH_AGE = timedelta(hours=30)
IOC_HEAT = "https://pmc.ncbi.nlm.nih.gov/articles/PMC9811094/"


@dataclass(frozen=True)
class Point:
    valid_at: datetime
    temperature: float | None
    dew_point: float | None
    rain_share: float | None
    gust: float | None
    solar: float | None
    p10: float | None
    p90: float | None
    members: int | None


@dataclass(frozen=True)
class Snapshot:
    source: str
    model: str
    retrieved_at: datetime
    points: dict[datetime, Point]
    grid: tuple[float, float] | None = None


@dataclass(frozen=True)
class CourseCheckpoint:
    km: float
    name: str
    latitude: float
    longitude: float

    @property
    def location(self) -> tuple[float, float, float]:
        return self.km, self.latitude, self.longitude


def course_checkpoints(config: dict) -> dict[float, CourseCheckpoint]:
    checkpoints = {}
    distances = {km for _, km in MILESTONES if km > 0}
    for item in config.get("checkpoints", []):
        point = CourseCheckpoint(float(item["km"]), item["name"], float(item["latitude"]), float(item["longitude"]))
        if point.km not in distances or point.km in checkpoints:
            raise ValueError(f"unknown or duplicate marathon checkpoint distance {point.km}")
        if not point.name.strip() or not -90 <= point.latitude <= 90 or not -180 <= point.longitude <= 180:
            raise ValueError(f"invalid marathon checkpoint at {point.km} km")
        checkpoints[point.km] = point
    return checkpoints


def duration(value: str) -> timedelta:
    if not re.fullmatch(r"[1-9][0-9]?:[0-5][0-9]", value):
        raise ValueError("finish time must use H:MM format")
    hours, minutes = map(int, value.split(":"))
    return timedelta(hours=hours, minutes=minutes)


def load_watchlist(path: Path) -> dict:
    with path.open("rb") as file:
        return {race["id"]: race for race in tomllib.load(file)["races"]}


def snapshots_for(con, race_id: str, race_date: date, checkpoint: CourseCheckpoint | None = None) -> list[Snapshot]:
    has_checkpoints = con.execute("""
        SELECT count(*) FROM information_schema.tables
        WHERE table_schema = 'engine' AND table_name = 'forecast_checkpoints'
    """).fetchone()[0]
    if checkpoint is not None and not has_checkpoints:
        return []
    join = "LEFT JOIN engine.forecast_checkpoints c USING (acquisition_id)" if has_checkpoints else ""
    parameters = [race_id, race_date]
    condition = "AND c.acquisition_id IS NULL" if has_checkpoints else ""
    if checkpoint is not None:
        condition = "AND c.distance_km = ? AND c.latitude = ? AND c.longitude = ?"
        parameters.extend(checkpoint.location)
    acquisitions = con.execute(f"""
        SELECT a.acquisition_id, provider, model, retrieved_at,
               try_cast(json_extract(try_cast(raw_payload AS JSON), '$.latitude') AS DOUBLE),
               try_cast(json_extract(try_cast(raw_payload AS JSON), '$.longitude') AS DOUBLE)
        FROM engine.acquisitions a {join}
        WHERE race_id = ? AND edition_date = ? AND kind = 'forecast' {condition}
        QUALIFY row_number() OVER (
            PARTITION BY provider, model ORDER BY retrieved_at DESC, a.acquisition_id DESC
        ) <= 2
        ORDER BY retrieved_at DESC, a.acquisition_id DESC
    """, parameters).fetchall()
    snapshots = []
    for key, source, model, retrieved_at, latitude, longitude in acquisitions:
        rows = con.execute("""
            SELECT w.valid_at, w.temperature_c, w.dew_point_c,
                   w.precipitation_probability_pct, w.wind_gust_kmh, w.shortwave_radiation_wm2,
                   e.temperature_p10_c, e.temperature_p90_c, e.temperature_member_count
            FROM engine.weather w LEFT JOIN engine.ensemble_ranges e USING (acquisition_id, valid_at)
            WHERE w.acquisition_id = ? ORDER BY w.valid_at
        """, [key]).fetchall()
        points = {row[0]: Point(*row) for row in rows}
        grid = (latitude, longitude) if latitude is not None and longitude is not None else None
        snapshots.append(Snapshot(source, model, retrieved_at, points, grid))
    return snapshots


def instant(points: dict[datetime, Point], target: datetime, field: str) -> float | None:
    """Interpolate instantaneous fields only between two adjacent valid hours."""
    target = target.astimezone(timezone.utc)
    floor = target.replace(minute=0, second=0, microsecond=0)
    left = points.get(floor)
    if left is None:
        return None
    first = getattr(left, field)
    if target == floor:
        return first
    right = points.get(floor + timedelta(hours=1))
    after = getattr(right, field) if right is not None else None
    if first is None or after is None:
        return None
    return first + (after - first) * ((target - floor) / timedelta(hours=1))


def model_values(snapshots: list[Snapshot], target: datetime, field: str) -> list[float]:
    return [value for snap in snapshots if (value := instant(snap.points, target, field)) is not None]


def sample_range(values: list[float]) -> str:
    if not values:
        return "—"
    low, high = min(values), max(values)
    return f"{low:.1f}" if f"{low:.1f}" == f"{high:.1f}" else f"{low:.1f}–{high:.1f}"


def window_points(snap: Snapshot, start: datetime, end: datetime) -> list[Point]:
    return [point for at, point in snap.points.items() if start <= at <= end]


def revision(current: Snapshot, previous: Snapshot, start: datetime, end: datetime) -> tuple[str, bool]:
    """Compare two snapshots of the same product at matched valid hours."""
    fields = (
        ("temperature", "temperature", "°C", 2),
        ("rain_share", "rain share", " pp", 20),
        ("gust", "gusts", " km/h", 15),
    )
    differences = []
    for field, label, unit, threshold in fields:
        matched = (
            (getattr(point, field), getattr(previous.points[point.valid_at], field), point.valid_at)
            for point in window_points(current, start, end) if point.valid_at in previous.points
        )
        pairs = [(value - old, at) for value, old, at in matched if value is not None and old is not None]
        if pairs:
            change, at = max(pairs, key=lambda item: abs(item[0]))
            if abs(change) >= threshold:
                differences.append((change, unit, label, at))
    if differences:
        text = ", ".join(f"{label} {change:+.1f}{unit} at {at.astimezone(start.tzinfo):%H:%M}"
                         for change, unit, label, at in differences)
        return text, True
    overlap = sum(point.valid_at in previous.points for point in window_points(current, start, end))
    if overlap == 0:
        return "No matching race-window hours across the two snapshots", False
    return "No matched hour crossed the change thresholds", False


def first_heat(snap: Snapshot, starts: list[datetime], end: datetime) -> datetime | None:
    start = min(starts)
    checkpoints = sorted(set(starts + [point.valid_at for point in window_points(snap, start, end)]))
    for at in checkpoints:
        temp = instant(snap.points, at, "temperature")
        dew = instant(snap.points, at, "dew_point")
        if temp is not None and dew is not None and temp >= HEAT_TEMPERATURE_C and dew >= HEAT_DEW_POINT_C:
            return at
    return None


def format_duration(value: timedelta) -> str:
    minutes = int(value.total_seconds() / 60)
    return f"{minutes // 60}:{minutes % 60:02}"


def coverage_for(points: list[Point]) -> str:
    values = [p.temperature for p in points if p.temperature is not None]
    if not values:
        return "temperature missing"
    spreads = [p.p90 - p.p10 for p in points if p.p10 is not None and p.p90 is not None]
    member_counts = [p.members for p in points if p.members is not None and p.members > 0]
    text = f"{len(values)} temperature hours, {sample_range(values)}°C"
    if spreads and member_counts:
        text += f", {min(member_counts)}–{max(member_counts)} members, max P10–P90 width {max(spreads):.1f}°C"
    return text


def render(con, race: tuple, config: dict, finishes: list[timedelta],
           selected_wave: time | None, *, now: datetime) -> str:
    race_id, name, _, _, zone_name, race_date, window_start, _ = race
    zone = ZoneInfo(zone_name)
    wave_times = [selected_wave] if selected_wave is not None else [
        time.fromisoformat(value) for value in config.get("waves", [])
    ] or [window_start]
    waves = sorted(datetime.combine(race_date, clock, zone) for clock in wave_times)
    first, last = waves[0], waves[-1]
    end = (last.astimezone(timezone.utc) + max(finishes)).astimezone(zone)
    days = (race_date - now.astimezone(zone).date()).days
    label = f"{first:%H:%M}" if first == last else f"{first:%H:%M}–{last:%H:%M}"
    lines = [f"# {name} weather radar", "", f"{race_date} · Starts {label} {zone_name}", ""]
    if days < 0 or now > end:
        lines.append("The selected running window has ended. Use archived forecast snapshots for review.")
        return "\n".join(lines)
    checkpoints = course_checkpoints(config)
    latest = {}
    previous = {}
    for snap in snapshots_for(con, race_id, race_date):
        key = (snap.source, snap.model)
        if key in latest:
            previous[key] = snap
        else:
            latest[key] = snap
    models = [snap for snap in latest.values() if timedelta(0) <= now - snap.retrieved_at <= FRESH_AGE
              and any(p.temperature is not None for p in window_points(snap, first, end))]
    if not models:
        if days > 14:
            lines.append(f"Daily race-window analysis opens {(race_date - timedelta(days=14)).isoformat()} local time.")
        else:
            lines.append("Fresh race-window forecast coverage is unavailable. Hold weather-driven plan changes until the next verified update.")
        if config.get("weather_authority"):
            lines += ["", f"[Local weather authority]({config['weather_authority']})"]
        return "\n".join(lines)

    heat = [at for snap in models if (at := first_heat(snap, waves, end)) is not None]
    valid_points = [(snap, point) for snap in models for point in window_points(snap, first, end)]
    # Each accumulation or gust value summarizes the hour ending at its valid time.
    overlapping_hours = [
        (snap, point) for snap in models for at, point in snap.points.items()
        if first < at and at - timedelta(hours=1) < end
    ]
    rain = max(((p.rain_share, p.valid_at, s.model) for s, p in overlapping_hours
                if p.rain_share is not None), default=None)
    gust = max(((p.gust, p.valid_at, s.model) for s, p in overlapping_hours
                if p.gust is not None), default=None)
    solar = max(((p.solar, p.valid_at, s.model) for s, p in overlapping_hours
                 if p.solar is not None), default=None)
    if heat:
        first_heat_local = min(heat).astimezone(zone)
        last_heat_local = max(heat).astimezone(zone)
        heat_times = f"{first_heat_local:%H:%M}"
        if first_heat_local != last_heat_local:
            heat_times += f"–{last_heat_local:%H:%M}"
        agreement = f"{len(heat)}/{len(models)} current models"
        lines += [
            f"**Plan for warm, humid effort.** {agreement} first reach the planning trigger at {heat_times} local.",
            "Keep the faster goal conditional on the final forecast and how easy goal effort feels early. "
            "Start controlled, check effort at halfway, and reassess before 30 km. "
            "Locate aid stations in advance and use the hydration and cooling routine you have practiced.",
        ]
    elif rain and rain[0] >= RAIN_SHARE_PCT:
        lines.append("**Prepare for a wet race.** Use kit you have already tested in the rain and check official radar before leaving.")
    elif gust and gust[0] >= GUST_KMH:
        lines.append("**Prepare for gusts.** Hold an even effort through exposed stretches. Local headwind depends on course direction.")
    else:
        lines.append("**Keep the usual race plan for now.** The current coverage is below the warm-humid, rain and gust planning triggers.")
    if rain and rain[0] >= RAIN_SHARE_PCT and heat:
        lines.append("Pack tested wet-weather kit as a backup and check official radar close to the start.")
    if gust and gust[0] >= GUST_KMH and (heat or rain and rain[0] >= RAIN_SHARE_PCT):
        lines.append("On exposed stretches, pace by effort if gusts materialize.")
    site_models = {}
    for km, checkpoint in checkpoints.items():
        by_model = {}
        for snap in snapshots_for(con, race_id, race_date, checkpoint):
            if now - snap.retrieved_at <= FRESH_AGE:
                by_model.setdefault((snap.source, snap.model), snap)
        site_models[km] = list(by_model.values())
    lines += ["", "## What you may encounter", "",
              "Times span the selected waves. Temperatures and dew points are ranges across the sampled waves and available model medians.", "",
              "| Finish goal | Point | Local time | Air °C | Dew point °C |",
              "|---|---|---|---:|---:|"]
    for goal in finishes:
        for point_label, km in MILESTONES:
            elapsed = goal * (km / MARATHON_KM)
            times = [(start.astimezone(timezone.utc) + elapsed).astimezone(zone) for start in waves]
            at = f"{times[0]:%H:%M}" if len(times) == 1 else f"{times[0]:%H:%M}–{times[-1]:%H:%M}"
            point_models = site_models[km] if km in checkpoints else models
            temp = [v for target in times for v in model_values(point_models, target, "temperature")]
            dew = [v for target in times for v in model_values(point_models, target, "dew_point")]
            if km in checkpoints:
                point_label = f"{point_label} · {checkpoints[km].name}"
            lines.append(f"| {format_duration(goal)} | {point_label} | {at} | {sample_range(temp)} | {sample_range(dew)} |")
    if rain:
        lines += ["", f"Highest hourly precip signal was {rain[0]:.0f}% in the hour ending {rain[1].astimezone(zone):%H:%M} "
                  f"({rain[2]}, raw share of available ensemble members for the preceding hour)."]
    if gust:
        lines += ["", f"Largest median hourly gust was {gust[0]:.0f} km/h in the hour ending "
                  f"{gust[1].astimezone(zone):%H:%M} ({gust[2]})."]
    if solar and solar[0] > 0:
        lines += ["", f"Peak median solar irradiance was {solar[0]:.0f} W/m² in the hour ending "
                  f"{solar[1].astimezone(zone):%H:%M} ({solar[2]})."]
    lines += ["", "## Confidence and changes", ""]
    if any(snap.grid is not None and (snap.source, snap.model) in latest
           and snap.grid == latest[(snap.source, snap.model)].grid
           for samples in site_models.values() for snap in samples):
        lines.append("- Some named checkpoints share the start area's forecast grid for at least one model.")
    aligned = []
    for at in sorted({p.valid_at for _, p in valid_points}):
        temperatures = model_values(models, at, "temperature")
        if len(temperatures) >= 2:
            aligned.append((max(temperatures) - min(temperatures), at, temperatures))
    if aligned:
        spread, at, values = max(aligned)
        lines.append(f"- Largest model-median temperature difference {spread:.1f}°C "
                     f"at {at.astimezone(zone):%H:%M} ({sample_range(values)}°C).")
    else:
        lines.append("- Cross-model agreement is unavailable for these race hours.")
    for snap in models:
        earlier = previous.get((snap.source, snap.model))
        trend, _ = revision(snap, earlier, first, end) if earlier else ("First comparable snapshot pending", False)
        evidence = coverage_for(window_points(snap, first, end))
        lines.append(f"- {snap.model}, retrieved {snap.retrieved_at.astimezone(zone):%m-%d %H:%M} local. {evidence}. {trend}.")
    stale = [snap.model for snap in latest.values() if now - snap.retrieved_at > FRESH_AGE]
    if stale:
        lines.append("- Older than 30 hours: " + ", ".join(stale) + ".")
    lines += ["", "## What to check next", "",
              "Use the next model update to see if the same signal persists. In the final hours, "
              "check organizer instructions, local warnings and live rainfall before changing kit or the start plan.",
              "", ("Named checkpoints use separate forecasts for their approximate course coordinates. "
                   "Dashes indicate unavailable or stale checkpoint forecasts. Race-window alerts use the start area. "
                   if checkpoints else "Air and dew point come from one model grid point near the start. ") +
              "Approximate split times assume constant speed. The warm-humid planning trigger is "
              f"air ≥{HEAT_TEMPERATURE_C}°C and dew point ≥{HEAT_DEW_POINT_C}°C at the same time. "
              "Official heat guidance and measured WBGT take precedence."]
    links = [("Race organizer", config.get("source")), ("Course map", config.get("course_source")),
             ("Local weather authority", config.get("weather_authority")),
             ("Official rain radar", config.get("rain_radar")), ("IOC guidance for sport in heat", IOC_HEAT)]
    lines += ["", " · ".join(f"[{title}]({url})" for title, url in links if url)]
    return "\n".join(lines)


def report(db: Path, watchlist: Path, race_id: str, finish_specs: list[str],
           wave: time | None) -> str:
    config = load_watchlist(watchlist).get(race_id, {})
    finishes = [duration(spec) for spec in finish_specs] or [timedelta(hours=4)]
    with store.connect(db, read_only=True) as con:
        race = store.get_race(con, race_id)
        return render(con, race, config, finishes, wave, now=datetime.now(timezone.utc))
