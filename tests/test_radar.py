from datetime import datetime, timedelta, timezone
from unittest import TestCase
from zoneinfo import ZoneInfo

import duckdb

from marathon_weather import radar, store


class RadarTests(TestCase):
    def setUp(self):
        self.start = datetime(2026, 12, 5, 23, tzinfo=timezone.utc)

    def point(self, hour, temperature, dew_point=22, rain=10, gust=15):
        return radar.Point(
            self.start + timedelta(hours=hour), temperature, dew_point,
            rain, gust, None, None, None, None,
        )

    def snapshot(self, *points):
        return radar.Snapshot("test", "test", self.start, {point.valid_at: point for point in points})

    def test_split_temperature_requires_two_adjacent_hours(self):
        first, second = self.point(0, 22), self.point(1, 24)
        target = self.start + timedelta(minutes=30)
        self.assertEqual(radar.instant(self.snapshot(first, second).points, target, "temperature"), 23)
        local = target.astimezone(ZoneInfo("Asia/Kolkata"))
        self.assertEqual(radar.instant(self.snapshot(first, second).points, local, "temperature"), 23)
        self.assertIsNone(radar.instant(self.snapshot(first, self.point(2, 26)).points, target, "temperature"))

    def test_forecast_change_uses_same_valid_hour_and_race_timezone(self):
        latest = self.snapshot(self.point(0, 23), self.point(1, 27))
        older = self.snapshot(self.point(1, 24), self.point(2, 18))
        start = self.start.astimezone(ZoneInfo("Asia/Shanghai"))
        text, significant = radar.revision(latest, older, start, start + timedelta(hours=2))
        self.assertTrue(significant)
        self.assertEqual(text, "temperature +3.0°C at 08:00")

    def test_heat_timing_requires_temperature_and_dew_point_together(self):
        latest = self.snapshot(self.point(0, 24, dew_point=18), self.point(1, 25))
        at = radar.first_heat(latest, [self.start], self.start + timedelta(hours=2))
        self.assertEqual(at, self.start + timedelta(hours=1))

    def test_named_splits_keep_separate_weather_and_expose_missing_data(self):
        zone = ZoneInfo("Asia/Tokyo")
        race_start = self.start.astimezone(zone)
        day = race_start.date()
        race = ("sample", "Sample Marathon", 35.69, 139.69, zone.key, day,
                race_start.time(), (race_start + timedelta(hours=6)).time())
        checkpoint = radar.CourseCheckpoint(30.0, "Meijiza", 35.687851, 139.786498)
        config = {"checkpoints": [vars(checkpoint),
                  vars(radar.CourseCheckpoint(42.195, "Finish location", 35.68, 139.76))]}
        seen = self.start - timedelta(hours=6)

        with duckdb.connect() as con:
            store.initialize(con)
            store.add_race(con, race)
            for temp, location in [(12, None), (18, checkpoint.location)]:
                rows = [dict.fromkeys(store.WEATHER_FIELDS) | {
                    "valid_at": self.start + timedelta(hours=index), "temperature_c": temp,
                    "dew_point_c": 7,
                } for index in range(7)]
                payload = {"air": temp, "latitude": 35.75, "longitude": 139.75}
                args = (con, race[0], "forecast", "source", "model", "url", payload, rows, seen)
                _, _, inserted = store.save_acquisition(*args, edition_date=day, checkpoint=location)
                self.assertTrue(inserted)
                _, _, inserted = store.save_acquisition(*args, edition_date=day, checkpoint=location)
                self.assertFalse(inserted)
            report = radar.render(con, race, config, [timedelta(hours=4)], None, now=seen)
            self.assertIn("| Start | 08:00 | 12.0 | 7.0 |", report)
            self.assertIn("| 30 km · Meijiza | 10:50 | 18.0 | 7.0 |", report)
            self.assertIn("| Finish · Finish location | 12:00 | — | — |", report)
            self.assertIn("Some named checkpoints share the start area's forecast grid", report)
