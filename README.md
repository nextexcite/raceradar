# RaceRadar

Collects hourly race-window forecasts and reanalysis for any race registered
with coordinates, an IANA time zone, a date, and a local time window. The
Guangzhou checkpoint also carries the original station and race-history tables
and the newly downloaded airport observations.

## Run the project

Install [mise](https://mise.jdx.dev/getting-started.html). The monitor command
initializes a fresh DuckDB if necessary. To resume the original Guangzhou
history and captured forecasts, place the saved checkpoint at
`data/guangzhou_marathon_weather.duckdb`. DuckDB 2.0 is required for this
file's storage format.

```bash
mise trust
mise install
mise run sync
mise run weather monitor
mise run weather status
```

The current workspace also supports `uv run --locked marathon-weather ...`.
Use the global `--db PATH` option or `MARATHON_WEATHER_DB` to select another
database. For an empty database, run `mise run weather init`; add
`--seed-guangzhou` to register the Guangzhou race window.

## Watchlist

`data/races.toml` defines active race editions and source links. `mise run
weather monitor` is one collection pass. It registers watchlist races and
collects forecasts from 14 local days out through race day.

| Race | Local race date | Local weather window |
|---|---|---|
| Shenzhen | 2026-12-06 | 07:00–14:00 |
| Guangzhou | 2026-12-20 | 06:00–13:00 |
| Bangkok | 2027-01-10 | 00:00–07:00 |
| Tokyo | 2027-03-07 | 09:00–17:00 |

## Runner intelligence

```bash
mise run weather radar shenzhen-2026 --finish 3:45 --finish 4:00
mise run weather radar guangzhou-2026 --wave 07:20 --finish 4:00
```

The radar follows the start waves through halfway, 30 km and the finish.
It compares current ensemble results and matching forecast hours in the last
two snapshots of each product. Archived comparisons flag a 2°C median
temperature shift, 20 percentage point change in hourly rain share or
15 km/h gust shift. Temperature and dew point at split times use linear
interpolation between adjacent hours. Rain and gusts keep their preceding
hour semantics. The automated model uses these facts with official advisories
to explain which race decisions to revisit.

The warm-humid planning trigger is air temperature at least 24°C and dew
point at least 20°C. This is an editorial trigger for reviewing pacing and
kit. Official flags and locally measured WBGT take precedence. See the
[IOC heat consensus](https://pmc.ncbi.nlm.nih.gov/articles/PMC9811094/).

## Train and replay the calibration model

```bash
mise run weather calibration collect guangzhou --first 2025-11-01 --last 2025-12-31
mise run weather calibration train --city guangzhou --output data/guangzhou-experiment.json
mise run weather calibration replay guangzhou --day 2025-12-21 --lead-hours 24
mise run weather calibration shadow shenzhen-2026 --refresh-station
```

The checked-in `data/calibration-v1.json` contains the initial four-city model
and its evaluation. The separate `data/calibration.duckdb` checkpoint supplies
the replay data. The explicit training output above preserves the bundled model.
Replay uses only the source versions recorded by the selected model. Collection
retains original receipts and raw bodies, with matched hourly data isolated from
the operational forecast database.

The historical benchmark uses deterministic fixed-lead ECMWF and GFS forecasts
verified at airport stations. The shadow command can draw a prospective
station estimate from a matching product. RaceRadar's current course brief
continues to use its live ensemble evidence. See the
[benchmark results](docs/calibration-benchmark.md) for the model comparison and
coverage limits.

The course-local v2 experiment adds a partially pooled hourly bias fit and
evaluates a separate race-morning station update. Its replay reports errors
at the start, midrace and finish of a four-hour race, changes from the start,
and errors at available organizer checkpoints. To reproduce the replay,
extract the course-calibration evidence archive and run the command below.

```bash
uv run --locked python scripts/replay_course_calibration.py \
  --archive /path/to/evidence/raw \
  --observations /path/to/evidence/station-history.csv \
  --reference /path/to/evidence/reference.json \
  --output /path/to/replay.json
```

V2 is a shadow model. Lower errors at the city stations did not translate to
reliable estimates at the Tokyo start and finish reported by the organizer.

Tokyo's v3 shadow replay uses neighborhood station panels to estimate the
temperature rise while preserving the v2 temperature at 09:00 local time.
The [Tokyo v3 report](docs/tokyo-ambient-v3.md) describes the historical
validation and includes the CLI command and input schema.

## Capture weather

The Tokyo 2027 watchlist includes the halfway, 30 km and finish checkpoints.
The normal `monitor` and `forecast` commands collect forecasts for those
locations when the race is within range. `radar --finish 3:45` samples them at
the runner's estimated passage times. Each checkpoint acquisition retains its
requested coordinates and raw provider response. Forecasts that are missing or
stale appear as dashes. Race-window alerts continue to use the start area.

Checkpoint coordinates are approximate. They match landmarks on the
[official course map](https://www.marathon.tokyo/en/about/course/) using the
[TrailSplits reconstruction](https://trailsplits.com/races/tokyo-marathon).
Several checkpoints can share one weather-model grid cell. The radar flags
that condition when the provider reports matching grid coordinates. This
is a checkpoint forecast, with local shade and street-level wind still to be modeled.

```bash
mise run weather forecast guangzhou-2026
mise run weather archive guangzhou-2026 2019-12-08 2020-12-13 2023-12-10 2024-12-08 2025-12-21
mise run weather metar guangzhou-2026 --station ZGGG 2025-12-21
mise run weather brief guangzhou-2026
```

The forecast command defaults to the ECMWF IFS 0.25° ensemble via
Open-Meteo. Use `--model` to select another ensemble product or
`--deterministic` to use the single-forecast endpoint. The brief shows
hourly medians, temperature P10–P90, and the share of available members
with at least 0.1 mm of precipitation in the preceding hour. This fraction
is a raw ensemble estimate. Member counts appear alongside the estimate.

Guangzhou uses a point near the Tianhe Sports Center and a 06:00–13:00
Asia/Shanghai window on 2026-12-20. The recovered race record lists 07:00,
07:10, 07:20, and 07:30 as wave starts. This engine requests race-day forecasts within 16 UTC dates including
today. Individual models may have shorter usable ranges. The Guangzhou handoff calls for daily collection from
2026-12-06. The engine exits successfully with an explicit horizon status
when contacted too early.

To add a city, choose a point representative of the start or course.
For example, Honolulu starts at Ala Moana Boulevard at 05:00 local time.

```bash
mise run weather race-add honolulu-2026 --name "Honolulu Marathon 2026" \
  --latitude 21.2939 --longitude=-157.8548 --timezone Pacific/Honolulu \
  --date 2026-12-13 --start 05:00 --end 11:00
mise run weather forecast honolulu-2026
```

## Data and continuity

| Table | Contents |
|---|---|
| `main.*` | Recovered Guangzhou schema, including official race links, the legacy comparison view, and the original station samples |
| `engine.races` | Race points and windows |
| `engine.acquisitions` | Provider, model or airport, retrieval time in UTC, request URL, SHA-256, and original payload content |
| `engine.weather` | Normalized UTC observations or estimates, joined through acquisition ID |
| `engine.ensemble_ranges` | Per-hour temperature P10/P90 and available temperature and precipitation member counts |

The acquisition kind distinguishes [Open-Meteo forecast](https://open-meteo.com/en/docs) and [ensemble](https://open-meteo.com/en/docs/ensemble-api),
[ERA5 reanalysis](https://open-meteo.com/en/docs/historical-weather-api), and
[IEM airport observations](https://mesonet.agron.iastate.edu/request/download.phtml).
Forecast snapshots record retrieval time. The endpoints used here lack an
explicit model initialization or issue timestamp. ERA5 values are
gridded estimates. ZGGG observations describe airport conditions. The source archive
includes full-day IEM CSV responses and SHA-256 manifests for all five
Guangzhou historical editions. Raw payloads
remain available inside DuckDB for all acquisitions.

Ingestion writes the payload and normalized samples in one transaction. It preserves
new forecast content while deduplicating an identical forecast from the same UTC
retrieval day. Archives retain distinct payload revisions. Keep the newest database
checkpoint as the working state. After a run, close DuckDB before publishing the
next database version and use a version guard for writeback. Use a single writer.

This implementation uses one weather point per race. Hourly data, valid times,
and units are retained. Course-segment wind exposure, station-validated WBGT,
and forecast error scoring require additional data and methods.

Run the regression checks with `mise exec -- uv run --locked python -m unittest discover -s tests -v`.
