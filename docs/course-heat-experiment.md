# Course heat exposure experiment

The first experiment replays the simulated wet-bulb globe temperature (WBGT) field for the Paris Olympic marathon on 10 August 2024. It uses the 423 route segments and 49 half-hour times published with the Met Office UCanWBGT paper. In addition to reproducing the paper's distance-by-time plot with its original plotting script, this branch adds a RaceRadar replay for configurable start and finish times. [Paper](https://doi.org/10.1002/qj.70082) · [Pinned upstream code and datasets](https://github.com/MetOffice/UCanWBGT/tree/b641df38b582d40fd6269d8654ad020ca3047305)

## Result

| Start (Paris time) | Finish goal | Mean simulated WBGT | Peak simulated WBGT | Peak location |
|---|---:|---:|---:|---:|
| 08:00 | 3:45 | 20.00°C | 25.34°C | 40.15 km |
| 10:00 | 3:45 | 22.97°C | 28.42°C | 39.15 km |

The replay interpolates the time series at the runner's passage through each segment midpoint. It scales the model's 42.3 km mesh to 42.195 km and assumes a constant pace. The 10:00 start is a hypothetical comparison. Values describe simulated conditions along the runner trajectory.

The original UCanWBGT single-point example also ran end to end and returned 28.543°C WBGT for its synthetic inputs. The Paris replay uses the upstream simulation outputs. The [follow-up experiment](multi-race-heat-experiment.md) runs the solver with race-day weather and street geometry for Tokyo 2025, Tokyo 2026, and Chicago 2024.

## Reproduce

Clone the upstream repository and check out commit `b641df38b582d40fd6269d8654ad020ca3047305`. Use a separate checkout and retain the source data under its [published research-use conditions](https://github.com/MetOffice/UCanWBGT/blob/b641df38b582d40fd6269d8654ad020ca3047305/LICENCE_modeldata).

From the RaceRadar checkout, run:

```bash
uv run --locked --with numpy==2.3.5 --with matplotlib==3.10.8 \
  python scripts/replay_paris_heat_exposure.py --upstream /path/to/UCanWBGT \
  --start 08:00 --start 10:00 --finish 3:45 --plot /path/to/paris-heat.png
```

Omit `--plot` for JSON-only output. Change the start and finish goal to compare runners within the simulation window. The upstream point solver can be run separately:

```bash
uv run --no-project --python 3.12 --with pvlib --with pytz \
  python /path/to/UCanWBGT/run_UCanWBGT_0d_example.py
```
