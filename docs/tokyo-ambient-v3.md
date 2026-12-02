# Tokyo ambient temperature calibration v3

RaceRadar now has a Tokyo-specific shadow model. It keeps the v2 09:00 JST estimate, learns the temperature rise in each neighborhood, and evaluates the locally calibrated curve against v2 before selecting it. Organizer temperature, relative humidity and WBGT stay attached as course evidence with undocumented sensor exposure.

## March race-day replay

The comparison uses the 2025 and 2026 Tokyo Marathons, two neighborhood panels and two deterministic forecast models. The table reports mean absolute error in °C, with eight predictions per lead and metric. The observations are shared across models. Checkpoints at 09:00, 11:00 and 13:00 JST approximate the gun and two- and four-hour windows. They are ambient station comparisons at two fixed locations.

| What was scored | +24 h v2 | +24 h v3 selected | +72 h v2 | +72 h v3 selected |
|---|---:|---:|---:|---:|
| 09:00 temperature | 1.004 | 1.004 | 0.751 | 0.751 |
| 11:00 temperature | 1.101 | 1.115 | 0.972 | 0.970 |
| 13:00 temperature | 1.225 | 1.229 | 1.376 | 1.302 |
| Warming from 09:00 to 11:00 | 0.419 | 0.388 | 0.697 | 0.695 |
| Warming from 09:00 to 13:00 | 0.925 | 0.808 | 1.342 | 1.268 |

V3 reduced the error in four-hour warming by **13% at 24 hours** and **6% at 72 hours**. At 24 hours, the 11:00 and 13:00 absolute-temperature scores regressed slightly. The 09:00 estimate is inherited from v2. A pure neighborhood refit, included in the replay as `v3_local`, increased the 2026 start-area temperature MAE from 0.74°C to 1.41°C at 24 hours. These results support continued shadow evaluation. The replay does not model road-level heat exposure or verify a live forecast product.

## Inputs and validation

- The start-area panel uses Shinjuku Gyoen (A104) and Shibuya (A111). The latter station's archived name changes from Udagawacho in 2025 to Honmachi in 2026. The fits use only observations from the corresponding year. The finish-area panel uses JMA Kitanomaru (47662) and Harumi (A102). Both stations must report at the matching hour, and their median is the ambient reference. The municipal hourly bins preserve their archive labels. [Tokyo monthly observations](https://www.kankyo.metro.tokyo.lg.jp/air/air_pollution/torikumi/result_measurement) · [JMA 2025](https://www.data.jma.go.jp/stats/etrn/view/hourly_s1.php?prec_no=44&block_no=47662&year=2025&month=3&day=2&view=) · [JMA 2026](https://www.data.jma.go.jp/stats/etrn/view/hourly_s1.php?prec_no=44&block_no=47662&year=2026&month=3&day=1&view=)
- V3 fits a partially pooled hourly forecast bias at each sector, then uses the difference between that bias and its 09:00 value. It refits separately by edition, sector, lead and weather model. The two tested forecast families are deterministic ECMWF IFS and GFS at nominal 24- and 72-hour offsets. [Previous Runs archive](https://open-meteo.com/en/docs/previous-runs-api)
- Model selection uses a frozen fit and a seven-day validation block ending before the nominal race forecast issue date. V3 is selected only when warming error improves and absolute-temperature error is equal or lower in the validation block. Four of 16 sector, lead, model and edition combinations selected the anchored local curve. The separate race-day scoring came after selection.
- Organizer weather sheets supply on-site evidence, including WBGT. Their readings do not enter either the fits or the score. [2025 weather sheet](https://www.marathon.tokyo/en/media/press-release/pdf/139fb140da32521389503128affa8368.pdf) · [2026 weather sheet](https://www.marathon.tokyo/media/press-release/pdf/9ebec89f09e3c03f1f5cc2a227529d7a75deda9d.pdf)

## Reproduce

From a RaceRadar checkout, extract the Tokyo v3 evidence archive, then run:

```bash
uv run --locked marathon-weather calibration tokyo \
  --day 2026-03-01 \
  --observations /path/to/evidence/2026-stations.csv \
  --forecasts /path/to/evidence/2026-forecasts.csv \
  --organizer /path/to/evidence/2026-organizer.csv
```

Use the 2025 files and `--day 2025-03-02` to replay that edition.
The observations CSV has a station ID, timestamp and temperature in Celsius.
The forecasts CSV adds the sector, forecast model and nominal lead in hours.
Inputs require an explicit UTC offset. The optional organizer CSV supplies
the sector, event, timestamp, reported air temperature, humidity and WBGT.
The output includes every held-out estimate and the historical selection record.
