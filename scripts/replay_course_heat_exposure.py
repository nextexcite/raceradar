"""Run the Met Office UCanWBGT model for historical marathon runner trajectories."""

import argparse
import csv
from datetime import UTC, datetime, timedelta
import importlib
import json
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

import numpy as np

from prepare_heat_replay_inputs import DISTANCE_KM, RACES, canyons, sample_route

OBSERVATIONS = Path(__file__).with_name("course_heat_observations.csv")


def read_json(raw, filename):
    return json.loads((raw / filename).read_text())


def series(times, data, at):
    times = np.asarray(times)
    values = np.asarray([np.nan if value is None else value for value in data], dtype=float)
    values[values <= -900] = np.nan
    if at < times[0] or at > times[-1]:
        raise ValueError(f"Missing weather coverage at {datetime.fromtimestamp(at, UTC)}")
    value = float(np.interp(at, times, values))
    if not np.isfinite(value):
        raise ValueError(f"Invalid weather sample at {datetime.fromtimestamp(at, UTC)}")
    return value


class Weather:
    def __init__(self, raw, race, variant):
        self.forecast = variant == "day1-hybrid"
        model = "forecast" if self.forecast else "era5"
        payload = read_json(raw, f"{race}-{model}.json")
        self.hourly = payload["hourly"]
        self.times = np.asarray(self.hourly["time"])
        self.grid = [payload["latitude"], payload["longitude"]]
        power = read_json(raw, f"{race}-power.json")
        if power["header"]["time_standard"] != "UTC":
            raise ValueError("Expected NASA POWER timestamps in UTC")
        self.power = power["properties"]["parameter"]
        self.power_keys = sorted(self.power["TS"])
        self.power_times = [datetime.strptime(t, "%Y%m%d%H").replace(tzinfo=UTC).timestamp()
                            for t in self.power_keys]

    def sample(self, at):
        at = at.timestamp()

        def power(name):
            return series(self.power_times, [self.power[name][k] for k in self.power_keys], at)

        def ambient(name):
            suffix = "_previous_day1" if self.forecast else ""
            return series(self.times, self.hourly[name + suffix], at)

        def solar(name):
            if self.forecast:
                # Open-Meteo radiation averages refer to the preceding hour.
                return series(self.times - 1800, self.hourly[name + "_previous_day1"], at)
            return series(self.times, self.hourly[name + "_instant"], at)

        air = ambient("temperature_2m")
        return {"T": air, "T_grnd": power("TS"), "T_wall": air,
                "RH": ambient("relative_humidity_2m"), "P": ambient("surface_pressure") * 100,
                "WS": max(0.1, ambient("wind_speed_10m") * (2 / 10)**0.2),
                "Ld": power("ALLSKY_SFC_LW_DWN"),
                "Id": max(0.0, solar("direct_radiation")),
                "Kd": max(0.0, solar("diffuse_radiation"))}


def solve(model, when, geometry, weather):
    # Run the flat reference on exactly the same coordinates, forcing and timestamp.
    heights = np.r_[geometry["height"], np.zeros_like(geometry["height"])]

    def both(feature):
        return np.tile(geometry[feature], 2)

    result = model.main(
        **weather, q=None, H=heights, W=both("width"), Z=1.5, X=0.0, COA_deg=both("bearing"),
        gamma=1.0, LAI=0.0, tile_number=8, tf=1.0,
        a_SW=0.7, a_LW=0.97, alb_grnd=0.08, alb_wall=0.375,
        emiss_grnd=0.95, emiss_wall=0.875, emiss_g=0.95, a_g=0.95, d=0.15,
        lat=both("lat"), lon=both("lon"), elevation=both("elevation"),
        dateandtime=when.astimezone(UTC).replace(tzinfo=None), tzinfo="UTC",
        WBGT_model_choice="UCanWBGT_outdoor", nref=2, gamma_choice="prescribe",
        WBGT_equation_choice="full", Twb_method="thermo_isobaric",
    )
    result = np.asarray(result[-1], dtype=float)
    canyon, flat = np.split(result, 2)
    if (not np.all(np.isfinite(result))
            or not np.allclose(canyon[geometry["height"] == 0], flat[geometry["height"] == 0])):
        raise ValueError(f"Invalid WBGT model result at {when.isoformat()}")
    return canyon, flat


def local_time(race, clock):
    day, timezone, _, _, _, _ = RACES[race]
    return datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=ZoneInfo(timezone))


def time_grid(first, last, interval):
    count = int((last - first).total_seconds() // (interval * 60)) + 1
    return [first + timedelta(minutes=interval * i) for i in range(count)]


def evaluate(race, model, geometry, weather, rows):
    start = local_time(race, RACES[race][2])
    chicago = race.startswith("chicago")
    first = local_time(race, "07:30" if chicago else "09:00")
    last = local_time(race, "13:30" if chicago else "16:15")
    times = time_grid(first, last, 5)
    if not chicago:
        times = sorted(set(times).union(local_time(race, row["time_or_window"]) for row in rows))
    weather_by_time = [weather.sample(at) for at in times]
    predictions = [solve(model, at, geometry, meteo)
                   for at, meteo in zip(times, weather_by_time, strict=True)]
    canyon, flat = (np.asarray(values) for values in zip(*predictions, strict=True))
    seconds = [(when - start).total_seconds() for when in times]
    km = geometry["km"][1:-1]
    profiles = []
    summaries = []
    for offset in (0, 30):
        for hours in (3.75, 5):
            passage = km / DISTANCE_KM * hours * 3600 + offset * 60
            if passage[0] < seconds[0] or passage[-1] > seconds[-1]:
                raise ValueError(f"{race} runner scenario exceeds forcing coverage")
            profile = np.asarray([np.interp(at, seconds, canyon[:, i])
                                  for i, at in enumerate(passage, start=1)])
            control = np.asarray([np.interp(at, seconds, flat[:, i])
                                  for i, at in enumerate(passage, start=1)])
            peak = int(np.argmax(profile))
            summaries.append({
                "start": (start + timedelta(minutes=offset)).strftime("%H:%M"),
                "finish_hours": hours, "mean_wbgt_c": float(np.mean(profile)),
                "flat_mean_wbgt_c": float(np.mean(control)),
                "peak_wbgt_c": float(profile[peak]), "peak_km": float(km[peak]),
                "cooling_p95_c": float(np.quantile(control - profile, 0.95)),
                "late_10k_mean_wbgt_c": float(np.mean(profile[km >= DISTANCE_KM - 10])),
            })
            profiles.append((offset, hours, profile, control))

    checks = []
    for row in rows:
        if chicago:
            begin, end = row["time_or_window"].split("-")
            mask = np.asarray([local_time(race, begin) <= time <= local_time(race, end)
                               for time in times])
            # The study provides nominal km markers and unobstructed sensor siting.
            # FC is near the finish; the route point is only a location proxy.
            idx = int(np.argmin(np.abs(geometry["km"] - float(row["course_km"]))))
            estimated = float(np.mean(canyon[mask, idx]))
            open_estimated = float(np.mean(flat[mask, idx]))
            air = float(np.mean([weather_by_time[i]["T"] for i in np.flatnonzero(mask)]))
        else:
            at = local_time(race, row["time_or_window"])
            idx = 0 if row["site"] == "start" else len(geometry["km"]) - 1
            time_idx = times.index(at)
            estimated = float(canyon[time_idx, idx])
            open_estimated = float(flat[time_idx, idx])
            air = weather_by_time[time_idx]["T"]
        checks.append(dict(row, model_route_wbgt_c=estimated, model_open_wbgt_c=open_estimated,
                           model_air_c=air, canyon_height_m=float(geometry["height"][idx])))
    return summaries, checks, profiles


def scores(rows):
    return {
        name: float(np.mean([abs(float(row["wbgt_c"]) - row[name]) for row in rows]))
        for name in ("model_route_wbgt_c", "model_open_wbgt_c")
    }


def plot(output, plots):
    import matplotlib.pyplot as plt

    fig, panels = plt.subplots(len(plots), 1, figsize=(10, 9), sharex=True, layout="constrained")
    for panel, (race, km, profiles) in zip(np.atleast_1d(panels), plots, strict=True):
        for offset, hours, route, control in profiles:
            if hours != 3.75:
                continue
            color = "#177b84" if offset == 0 else "#b65c28"
            panel.plot(km, route, color=color, linewidth=1, label="Start +30 min" if offset else "Race start")
            panel.plot(km, control, color=color, linestyle="--", alpha=0.55, linewidth=0.8)
        panel.set_title(race.replace("-", " ").title(), loc="left", fontsize=11, fontweight="bold")
        panel.set_ylabel("WBGT (°C)")
        panel.spines[["top", "right"]].set_visible(False)
        panel.grid(axis="y", alpha=0.2)
    panels = np.atleast_1d(panels)
    panels[0].legend(frameon=False, loc="upper left")
    panels[-1].set_xlabel("Course distance (km)")
    fig.suptitle("Marathon heat exposure at a 3:45 pace\nSolid: building model · Dashed: same weather in open exposure")
    fig.savefig(output, dpi=155)
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upstream", type=Path, required=True)
    parser.add_argument("--raw", type=Path, required=True)
    parser.add_argument("--race", choices=RACES, action="append")
    parser.add_argument("--variant", choices=["era5", "day1-hybrid"], action="append")
    parser.add_argument("--plot", type=Path)
    args = parser.parse_args()
    sys.path.insert(0, str(args.upstream.resolve()))
    model = importlib.import_module("UCanWBGT")
    with OBSERVATIONS.open(newline="") as source:
        observations = list(csv.DictReader(source))
    results = {}
    plots = []
    for race in args.race or RACES:
        geometry = canyons(race, args.raw, sample_route(race, args.raw))
        results[race] = geometry_summary = {
            "gpx_km": geometry["length"] / 1000,
            "gpx_elevation": geometry["gpx_elevation"],
            "route_segments": len(geometry["km"]) - 2,
            "footprint_covered": int(np.count_nonzero(geometry["covered"][1:-1])),
            "paired_buildings": int(np.count_nonzero(geometry["height"][1:-1])),
            "tiles_available": geometry["present_tiles"], "tiles_needed": geometry["total_tiles"],
        }
        rows = [row for row in observations if row["race"] == race]
        for variant in args.variant or ("era5", "day1-hybrid"):
            weather = Weather(args.raw, race, variant)
            runs, checks, profiles = evaluate(race, model, geometry, weather, rows)
            geometry_summary[variant] = {
                "meteorology_grid_latlon": weather.grid,
                "scenarios": runs, "observations": checks, "wbgt_mae_c": scores(checks),
            }
            if variant == "era5":
                plots.append((race, geometry["km"][1:-1], profiles))
    if args.plot:
        if not plots:
            parser.error("--plot requires the era5 variant")
        plot(args.plot, plots)
    print(json.dumps(results, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
