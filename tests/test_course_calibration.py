from datetime import date, datetime, time, timedelta, timezone
from unittest import TestCase

from marathon_weather.benchmark import ARCHIVE_PRODUCT, Pair
from marathon_weather.course_calibration import (
    StationUpdate,
    adjust_with_observation,
    fit_local,
    latest_update,
)


class CourseCalibrationTests(TestCase):
    def test_fitting_uses_local_days_and_excludes_forecast_embargo(self):
        race_day = date(2025, 12, 7)
        first = date(2025, 11, 1)
        data = []
        for index in range(40):
            day = first + timedelta(days=index)
            for hour, observed in ((0, 18), (3, 22)):
                data.append(Pair(
                    "shenzhen", "59493", ARCHIVE_PRODUCT, "gfs_seamless", 72,
                    datetime.combine(day, time(hour), timezone.utc), day,
                    "temperature_c", 20, observed if day < date(2025, 12, 4) else 70,
                ))
        trained = fit_local(data, race_day, "Asia/Shanghai")
        self.assertEqual(trained.training_last_day, date(2025, 12, 3))
        self.assertLess(trained.by_hour[8].bias, 0)
        self.assertGreater(trained.by_hour[11].bias, 0)
        self.assertEqual(trained.pooled_bias, 0)

    def test_local_dates_use_station_timezone_even_for_previous_utc_day(self):
        race_day = date(2025, 3, 2)
        rows = [
            Pair("tokyo", "47662", ARCHIVE_PRODUCT, "gfs_seamless", 24,
                 datetime.combine(date(2025, 2, 1) + timedelta(days=index), time(23), timezone.utc),
                 date(2025, 2, 1), "temperature_c", 10, 10)
            for index in range(29)
        ]
        trained = fit_local(rows, race_day, "Asia/Tokyo")
        self.assertEqual(trained.training_last_day, date(2025, 2, 28))
        self.assertIn(8, trained.by_hour)

    def test_station_updates_exclude_unpublished_and_stale_observations(self):
        target = datetime(2025, 12, 7, 3, tzinfo=timezone.utc)
        earlier = StationUpdate(target - timedelta(hours=3), 18, 16)
        recent = StationUpdate(target - timedelta(minutes=10), 22, 18)
        old = StationUpdate(target - timedelta(hours=5), 13, 12)
        self.assertEqual(latest_update([old, recent, earlier], target), earlier)
        self.assertEqual(adjust_with_observation(20, target, earlier), 21)
        with self.assertRaises(ValueError):
            adjust_with_observation(20, target, recent)
