from datetime import datetime, timedelta, timezone
from unittest import TestCase
from zoneinfo import ZoneInfo

from marathon_weather import radar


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
