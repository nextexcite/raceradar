"""Reproduce the published Paris WBGT distance–time simulation for runner passage times."""

from argparse import ArgumentParser
from datetime import time, timedelta
import json
from pathlib import Path

import numpy as np

from marathon_weather import radar


DATASET = "Paris_marathonroute_10Aug2024.npz"
UTC_OFFSET_HOURS = 2  # Paris on 10 August 2024


def read_route(path):
    with np.load(path, allow_pickle=False) as record:
        hours = record["timeaxis_hour"].copy()
        lengths = record["dist_site"]
        heat = record["WBGT_site"]
    # The last archived 00:00 label belongs to the following day (upstream Figure 13).
    if hours[-1] == 0 and hours[-2] == 23.5:
        hours[-1] = 24
    if heat.shape != (len(lengths), len(hours)) or not np.isfinite(heat).all():
        raise ValueError("unexpected route WBGT sample shape or missing values")
    if np.any(np.diff(hours) <= 0) or np.any(lengths <= 0) or not np.isfinite(lengths).all():
        raise ValueError("archive time and course distance must increase")
    distance_edges = radar.MARATHON_KM * np.insert(np.cumsum(lengths), 0, 0) / lengths.sum()
    kilometers = (distance_edges[:-1] + distance_edges[1:]) / 2
    return hours + UTC_OFFSET_HOURS, kilometers, distance_edges, lengths, heat


def replay(hours, kilometers, lengths, heat, wave, finish):
    start_hour = wave.hour + wave.minute / 60 + wave.second / 3600
    finish_hours = finish / timedelta(hours=1)
    if start_hour < hours[0] or start_hour + finish_hours > hours[-1]:
        raise ValueError("the full runner window must fall within the archived Paris simulation")
    passage = start_hour + finish_hours * kilometers / radar.MARATHON_KM
    values = np.array([np.interp(at, hours, row) for at, row in zip(passage, heat, strict=True)])
    peak = int(np.argmax(values))
    return {
        "start_cest": wave.isoformat(timespec="minutes"),
        "finish_goal": radar.format_duration(finish),
        "mean_wbgt_c": round(float(np.average(values, weights=lengths)), 2),
        "peak_wbgt_c": round(float(values[peak]), 2),
        "peak_km": round(float(kilometers[peak]), 2),
    }


def plot(path, hours, distance_edges, heat, waves, finish):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.ticker import FuncFormatter, MultipleLocator

    fig, axis = plt.subplots(figsize=(10.4, 5.4), layout="constrained")
    time_edges = np.r_[hours[0] - (hours[1] - hours[0]) / 2,
                       (hours[:-1] + hours[1:]) / 2,
                       hours[-1] + (hours[-1] - hours[-2]) / 2]
    colors = axis.pcolormesh(time_edges, distance_edges, heat, cmap="cividis")
    fig.colorbar(colors, ax=axis, label="Simulated WBGT (°C)")
    finish_hours = finish / timedelta(hours=1)
    for index, wave in enumerate(waves):
        start_hour = wave.hour + wave.minute / 60 + wave.second / 3600
        axis.plot([start_hour, start_hour + finish_hours], [0, radar.MARATHON_KM],
                  color="white", linestyle="-" if index % 2 == 0 else "--", linewidth=1.9,
                  label=f"{wave:%H:%M} start · {radar.format_duration(finish)} finish")
    axis.set(xlabel="Local time in Paris (CEST)", ylabel="Course distance (km)",
             ylim=(0, radar.MARATHON_KM))
    axis.set_xlim(min(w.hour + w.minute / 60 for w in waves) - .5,
                  max(w.hour + w.minute / 60 for w in waves) + finish_hours + .5)
    axis.xaxis.set_major_locator(MultipleLocator(1))
    axis.xaxis.set_major_formatter(FuncFormatter(lambda hour, _: f"{int(hour) % 24:02}:00"))
    axis.legend(loc="upper left", facecolor="#202833", labelcolor="white")
    fig.suptitle("Heat exposure along the course", fontsize=16, weight="bold")
    axis.set_title("Paris Olympic marathon · 10 August 2024\nResearch replay of Met Office UCanWBGT (Shonk et al., 2026)")
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=175)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--upstream", type=Path, required=True, help="Local checkout of MetOffice/UCanWBGT")
    parser.add_argument("--start", type=time.fromisoformat, action="append", help="Local Paris time, repeatable")
    parser.add_argument("--finish", type=radar.duration, default=timedelta(hours=3, minutes=45))
    parser.add_argument("--plot", type=Path)
    args = parser.parse_args()
    hours, kilometers, edges, lengths, heat = read_route(args.upstream / DATASET)
    waves = args.start or [time(8), time(10)]
    if any(wave.tzinfo is not None for wave in waves):
        parser.error("--start expects local Paris clock time without a UTC offset")
    runners = [replay(hours, kilometers, lengths, heat, wave, args.finish) for wave in waves]
    if args.plot:
        plot(args.plot, hours, edges, heat, waves, args.finish)
    print(json.dumps({
        "dataset": DATASET, "basis": "published model simulation", "distance_km": radar.MARATHON_KM,
        "segments": len(kilometers), "time_samples": len(hours), "runner_windows": runners,
    }, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
