from datetime import date, datetime, time, timedelta, timezone
from statistics import NormalDist
from unittest import TestCase

from marathon_weather import benchmark, calibration


def training_fixture():
    first = date(2025, 11, 1)
    return [
        benchmark.Pair(
            "shenzhen", "ZGSZ", benchmark.ARCHIVE_PRODUCT, "ecmwf_ifs025", 24,
            datetime.combine(day, time(2), timezone.utc), day, "temperature_c",
            forecast=forecast, observed=forecast - 2,
        )
        for offset in range(45)
        for day, forecast in [(first + timedelta(days=offset), 20 + offset % 5)]
    ]


class CalibrationTests(TestCase):
    def test_crps_reduces_to_absolute_error_for_point_forecasts(self):
        self.assertEqual(calibration.gaussian_crps(21, 0, 25), 4)
        self.assertAlmostEqual(calibration.gaussian_crps(20, 1, 20), 0.23369498)

    def test_fit_and_replay_use_only_preceding_days(self):
        rows = training_fixture()
        model = calibration.train(rows, holdout_days=7, folds=2)
        self.assertEqual(len(model["groups"]), 1)
        group = model["groups"][0]
        self.assertEqual(len(group["folds"]), 2)
        for block in group["folds"]:
            test_first_day = date.fromisoformat(block["test_first_day"])
            self.assertLess(date.fromisoformat(block["candidate_fit"]["training_last_day"]),
                            test_first_day - timedelta(days=1))
            self.assertAlmostEqual(block["candidate"]["mae_c"], 0)
            self.assertEqual(block["raw"]["mae_c"], 2)
        result = calibration.replay(rows, model)
        self.assertEqual(len(result), 14)
        self.assertTrue(all(item["training_last_day"] < item["local_day"].isoformat() for item in result))

    def test_archive_fit_cannot_match_a_live_ensemble_product(self):
        rows = training_fixture()
        model = calibration.train(rows, holdout_days=7, folds=2)
        base = rows[-1]
        live = benchmark.Pair(
            base.city, base.station, "open-meteo-ensemble", base.model, base.lead_hours,
            base.valid_at, base.local_day, base.variable, base.forecast, base.observed, spread=1,
        )
        self.assertEqual(calibration.replay([live], model), [])

    def test_condition_probability_bounds_use_no_independence_assumption(self):
        self.assertEqual(calibration.condition_bounds(NormalDist(24, 1), NormalDist(20, 1), 24, 20), (0, 0.5))

    def test_station_shadow_requires_fit_to_precede_nominal_origin(self):
        from marathon_weather.calibration_cli import station_estimates

        rows = training_fixture()
        model = calibration.train(rows, holdout_days=7, folds=2)
        models = calibration.group_map(model)
        source = rows[-1]
        fixture = (source.valid_at, 24, 22.63, 113.80, 25.0, 18.0, None)
        station = benchmark.SITES["shenzhen"]
        self.assertEqual(station_estimates(models, station, source.model, 24, [fixture]), [])
        future = (source.valid_at + timedelta(days=3), *fixture[1:])
        result = station_estimates(models, station, source.model, 24, [future])
        self.assertAlmostEqual(result[0]["estimate"]["temperature_c"]["p50_c"], 23)
