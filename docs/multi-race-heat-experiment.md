# Course heat replay across Tokyo and Chicago

RaceRadar ran the Met Office UCanWBGT solver for Tokyo 2025, Tokyo 2026, and Chicago 2024. This extends the [Paris replay](course-heat-experiment.md) from published model outputs to new calculations driven by race-day weather and building footprints. Each course has 423 equal-distance segments. The replay evaluates WBGT every five minutes, then interpolates to each runner's passage time. [UCanWBGT paper](https://doi.org/10.1002/qj.70082) · [Pinned solver](https://github.com/MetOffice/UCanWBGT/tree/b641df38b582d40fd6269d8654ad020ca3047305)

## Runner exposure

Mean WBGT weights all segments equally at constant pace. Starts 30 minutes after the published race start are hypothetical. The two paces are also scenarios.

| Race | Race start, local | 3:45 mean WBGT | 3:45 peak WBGT | Starting 30 min later changes the 3:45 mean by | 5:00 mean WBGT |
|---|---|---:|---:|---:|---:|
| Tokyo 2025 | 09:10 JST | 15.10°C | 18.42°C at km 31.9 | +0.50°C | 15.22°C |
| Tokyo 2026 | 09:10 JST | 10.63°C | 12.91°C at km 41.8 | +0.57°C | 11.27°C |
| Chicago 2024 | 07:30 CDT | 13.72°C | 14.73°C near the finish | +0.25°C | 14.08°C |

In Tokyo 2025, the opening-wave 3:45 simulation averaged 16.49°C WBGT over the final 10 km. Starting half an hour later raised the full-course mean but lowered that final-10-km mean to 15.88°C. The day-one hybrid replay reproduced that pattern. In Tokyo 2026, both runs placed the warmest stretch for a 3:45 runner near the finish. A single city forecast or whole-race mean cannot convey these timing differences.

## Comparison with measurements

No measurements in the tables below were used to fit the model. WBGT is wet-bulb globe temperature. MAE is mean absolute error.

| Race | Observed targets | ERA5 + POWER WBGT MAE | Day-one hybrid WBGT MAE |
|---|---|---:|---:|
| Tokyo 2025 | 6 readings at start and finish | 1.19°C | 1.71°C |
| Tokyo 2026 | 6 readings at start and finish | 2.31°C | 2.63°C |
| Chicago 2024 | 5 open-site WBGT means, 07:30–11:00 CDT | 1.99°C | 1.59°C |

The Tokyo MAEs include clustered readings at the same two sites. The GPX endpoint proxies had no two-sided canyon in the model, so the building and open references produced the same endpoint results. The comparison tests absolute exposure at the endpoints and leaves Tokyo's interior shade pattern unverified. The organizer sheets give timestamps and general locations. The exact instrument location and exposure are unknown. [Tokyo 2025 official weather sheet](https://www.marathon.tokyo/en/about/past/2025/press-release/pdf/139fb140da32521389503128affa8368.pdf) · [Tokyo 2026 official weather sheet](https://www.marathon.tokyo/media/press-release/pdf/9ebec89f09e3c03f1f5cc2a227529d7a75deda9d.pdf)

| Tokyo checkpoint | Organizer WBGT | ERA5 + POWER WBGT |
|---|---:|---:|
| 2025 start, 09:10 | 10.5°C | 12.40°C |
| 2025 elite finish, 11:13 | 15.7°C | 16.86°C |
| 2026 start, 09:10 | 12.0°C | 8.89°C |
| 2026 elite finish, 11:13 | 9.5°C | 11.13°C |
| 2026 cutoff, 16:10 | 15.8°C | 12.64°C |

In 2026, model air temperature at 09:10 was 10.87°C, JMA Kitanomaru measured 12.3°C, and the organizer reported 16.6°C at the start. At 16:10, those readings were 15.87°C, 16.3°C, and 22.4°C at the finish. This comparison leaves both the gridded ambient error and the organizer-to-station gap visible. [JMA 2026 ten-minute observations](https://www.data.jma.go.jp/stats/etrn/view/10min_s1.php?prec_no=44&block_no=47662&year=2026&month=3&day=1&view=)

Chicago's measured WBGT averaged 16.85°C at AS5 on Inner Lake Shore Drive and 14.27°C at AS11 on Adams Street. The same-window model means were both about 13.67°C with ERA5 + POWER. The forecast hybrid raised both to about 14.08°C and reproduced effectively none of the 2.58°C measured spatial difference. The study describes open sensor exposures, so the open reference is the primary match. We used approximate route kilometer markers and the finish for the Grant Park sensor. [Chicago paper](https://link.springer.com/article/10.1007/s00484-026-03361-8) · [Measured site means, Table 2](https://link.springer.com/article/10.1007/s00484-026-03361-8/tables/2)

All required footprint tiles loaded for each race. The two-wall rule classified 213 of 423 Tokyo 2025 segments, 232 of 423 Tokyo 2026 segments, and 75 of 423 Chicago segments as canyons. The building model estimated 0.66°C mean cooling versus open exposure for the 3:45 Tokyo 2025 runner and 0.28°C for Tokyo 2026. The corresponding 95th-percentile segment coolings were 3.03°C and 1.38°C. These are conditional estimates. The Chicago comparison shows why independently varying air temperature, humidity, wind and radiation along the route matters even when shade geometry is available.

## Inputs and assumptions

- **Weather.** For each race, one representative archive point provides uniform ambient forcing along the course. The ERA5 replay uses temperature, humidity, surface pressure, wind and instantaneous direct and diffuse solar radiation. The second run substitutes ECMWF IFS day-one archived values and places one-hour solar averages at the midpoint of their accumulation window. Both runs use retrospective NASA POWER downwelling longwave flux and skin temperature as a road-temperature proxy. The day-one result is a hybrid sensitivity test. Wind is scaled from 10 m to 2 m using an exponent of 0.2, and local canyon wind is unresolved. Wall temperature is set to air temperature. [ERA5 API](https://open-meteo.com/en/docs/historical-weather-api) · [Previous Runs API](https://open-meteo.com/en/docs/previous-runs-api) · [NASA POWER hourly data](https://power.larc.nasa.gov/docs/services/api/temporal/hourly/)
- **Route.** The experiment uses publicly available GPX estimates. The original track lengths are 42.29 km, 42.96 km, and 42.81 km. They are proportionally mapped to 42.195 km. GPX elevation enters the solver's solar-position calculation. Approximate route centerlines, especially in Chicago and Tokyo 2026, limit the precision of any street-level result. [Tokyo 2025 track](https://www.goandrace.com/en/map/2025/tokyo-marathon-2025-tokyo-course-map-1.php) · [Tokyo 2026 track](https://trailsplits.com/races/tokyo-marathon/2026-reference.gpx) · [Chicago track](https://www.goandrace.com/en/map/2024/chicago-marathon-2024-chicago-course-map-1.php)
- **Buildings.** For each course point, two rays look up to 40 m perpendicular to the street. The nearest usable buildings on both sides supply the estimated canyon width and average roof height. A point lacking two usable walls uses open exposure. Tokyo uses 2020 Tokyo 23 wards data from Project PLATEAU, published by Japan's MLIT and transformed into vector tiles by indigo-lab under CC BY 4.0. Chicago derives height from City of Chicago footprints at 3.2 m per reported story. Tree shade, temporary structures, street-level wind shelter and variation in surface materials are unresolved. [PLATEAU vector tiles and attribution](https://github.com/indigo-lab/plateau-lod2-mvt) · [Chicago building footprints](https://data.cityofchicago.org/Buildings/Building-Footprints/syp8-uezg)

## Reproduce

Use the pinned UCanWBGT checkout above. From the RaceRadar checkout, using the Python and uv versions in `mise.toml`:

```bash
uv run --locked --with mapbox-vector-tile==2.2.0 --with shapely==2.1.2 \
  python scripts/prepare_heat_replay_inputs.py --raw /path/to/input-cache

uv run --locked --with mapbox-vector-tile==2.2.0 --with shapely==2.1.2 \
  --with pvlib==0.16.1 --with pytz==2026.2 --with matplotlib==3.11.2 \
  python scripts/replay_course_heat_exposure.py \
  --upstream /path/to/UCanWBGT --raw /path/to/input-cache \
  --plot /path/to/course-heat.png > /path/to/course-heat.json
```

Each download stores its URL and SHA-256 next to the file. The fetch command reports footprint tile coverage and can resume using the same cache. The replay emits actual footprint coverage and modeled canyon counts separately. Use `--race tokyo-2026` or `--variant era5` for a narrower run. The PNG compares the two 3:45 start plans against the same-forcing open reference. The JSON also includes the five-hour scenarios and the individual measurement comparisons.
