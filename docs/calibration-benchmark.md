# RaceRadar calibration v1

2 December 2026

## What shipped

RaceRadar can ingest archived forecasts and station reports, fit a local probabilistic model, replay historical decisions, and calculate prospective estimates in shadow mode. The model predicts temperature and dew-point distributions from deterministic fixed-lead forecasts. It fits a median-bias baseline and a Gaussian regression candidate, with a spread-dependent variance term available when labeled ensemble spreads are present. The fitted weights, comparison metrics, source URLs, and payload digests are in `data/calibration-v1.json`.

The benchmark joined **32,048** temperature or dew-point forecast/observation pairs from 12 source responses. It covers two forecast products, four nominal leads from 24 to 168 hours, two variables, and these station windows.

| Race city | Verifying station | Local date range | Paired field values |
|---|---|---|---:|
| Guangzhou | ZGGG | 2025-11-01 to 2025-12-31 | 7,808 |
| Shenzhen | ZGSZ | 2025-11-01 to 2025-12-31 | 7,808 |
| Bangkok | VTBD | 2025-12-01 to 2026-01-31 | 7,936 |
| Tokyo | RJTT | 2025-02-01 to 2025-03-31 | 8,496 |

The dates are local. Each verifying observation can be paired with several model/lead combinations. Fits score two expanding-window 14-day holdouts with a lead-length embargo so training observations precede the nominal forecast cutoff. Historical leads are provider-defined offsets. Exact issuance and public availability require separate run metadata. [Open-Meteo Previous Runs](https://open-meteo.com/en/docs/previous-runs-api) · [IEM ASOS/METAR](https://mesonet.agron.iastate.edu/request/download.phtml)

## Held-out results

| Variable | Method | MAE °C ↓ | CRPS °C ↓ | P10–P90 coverage | Interval width °C |
|---|---|---:|---:|---:|---:|
| Air temperature | Local-hour climatology | 3.04 | 2.33 | 67.1% | 6.89 |
| Air temperature | Raw deterministic forecast | 1.86 | 1.86 | — | — |
| Air temperature | Median bias + fitted spread | **1.50** | **1.08** | **77.1%** | 4.35 |
| Air temperature | Gaussian regression candidate | 1.58 | 1.18 | 68.6% | 3.73 |
| Dew point | Local-hour climatology | 4.77 | 3.55 | 69.3% | 13.96 |
| Dew point | Raw deterministic forecast | 2.60 | 2.60 | — | — |
| Dew point | Median bias + fitted spread | 2.21 | 1.63 | **77.4%** | 6.56 |
| Dew point | Gaussian regression candidate | **2.20** | **1.61** | 72.3% | 5.95 |

Metrics are sample-weighted over 7,392 held-out predictions per variable. The raw point forecast’s CRPS equals its absolute error. Each forecast/lead pair appears once per test fold. The median-bias model is the preferred temperature shadow fit. The Gaussian regression candidate beat the bias-only model in both folds for 12 of 32 dew-point groups and zero of 32 temperature groups. The station shadow uses the candidate for those 12 dew-point groups. Remaining groups use the median-bias fit.

## Decision replay

The v1 warm-humid screen uses air temperature at least 24°C and dew point at least 20°C at the same time. It bounds the joint probability without assuming independent errors in temperature and dew point. The trigger is for comparing weather decisions and is distinct from an official heat category.

| Decision output on 7,392 station/model/lead cases | Observed threshold met | Observed threshold clear |
|---|---:|---:|
| Raw point forecast flags the condition | 227 | 128 |
| Raw point forecast stays below the condition | 229 | 6,808 |
| Gaussian candidate flags the condition | 307 | 158 |
| Gaussian candidate stays below the condition | 95 | 6,684 |
| Gaussian candidate remains uncertain | 54 | 94 |

The replay checks whether the evidence would trigger a weather alert. A racer’s pacing or hydration response requires separate evaluation. The recorded forecast evidence, probability bounds, model and policy versions, and a recheck condition are available through `calibration replay`.

## Live application

A prospective December 6 Shenzhen shadow run successfully estimated eight race-window hours for each matching deterministic product at a 120-hour nominal offset. At 11:00 local, ECMWF’s raw station-grid temperature was 26.2°C. The fitted model shifted the median to 27.3°C with a P10–P90 range of 24.7–29.9°C. GFS’s adjusted median was 27.9°C with a range of 25.9–29.9°C. Dew-point medians were 24.3°C and 20.4°C respectively, so humidity remains a point of model disagreement.

Those estimates use grid cells requested for Bao'an Airport, about 28 km from the race start. They test the trained model’s live input and output path. The shadow requires each forecast’s nominal origin, plus an eight-hour availability buffer, to precede retrieval. The provider does not supply an actual initialization time for these fixed-lead slices.

The live course products are ECMWF IFS and NOAA GEFS ensemble outputs. The fixed-lead model verification used deterministic products at airports. The live compatibility check keeps those weights in shadow and identifies the product mismatch explicitly. Open-Meteo offers historical ensemble mean and spread for some products, with archive start and permitted use varying by model. The next validation should pair as-issued operational ensemble statistics and observations at matching locations and leads before any course advice uses adjusted probabilities. [Open-Meteo Ensemble Mean API](https://open-meteo.com/en/docs/ensemble-mean-api) · [NOAA GEFS archive](https://registry.opendata.aws/noaa-gefs/)

Precipitation correction awaits verified gauge intervals. The international IEM reports used here provide temperature and dew point for the benchmark. Course-level WBGT requires local reference measurements and validated geometry and exposure inputs. Those quantities do not enter this fitted model. [IEM archive fields](https://mesonet.agron.iastate.edu/request/download.phtml) · [Urban WBGT validation study](https://rmets.onlinelibrary.wiley.com/doi/10.1002/qj.70082)
