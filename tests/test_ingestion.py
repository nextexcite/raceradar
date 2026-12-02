from datetime import date, datetime, time, timedelta, timezone
from unittest import TestCase

import duckdb

from marathon_weather import store


class AcquisitionTests(TestCase):
    def setUp(self):
        self.con = duckdb.connect(":memory:")
        self.addCleanup(self.con.close)
        store.initialize(self.con)
        store.add_race(self.con, (
            "ny", "Example marathon", 40.7, -74.0, "America/New_York",
            date(2026, 3, 8), time(19), time(19, 30),
        ))

    def save(self, edition, rows, generation=1):
        return store.save_acquisition(
            self.con, "ny", "archive", "open-meteo", "era5", "provider-url",
            {"hourly": {}, "generationtime_ms": generation}, rows,
            datetime(2026, 12, 2, tzinfo=timezone.utc), edition_date=edition,
        )

    def row(self, valid_at):
        return dict.fromkeys(store.WEATHER_FIELDS) | {"valid_at": valid_at}

    def test_shared_utc_request_does_not_merge_local_editions(self):
        for edition in (date(2026, 3, 7), date(2026, 3, 8)):
            utc_start, _ = store.utc_window(
                edition, time(19), time(19, 30), "America/New_York",
            )
            self.assertEqual(utc_start.date(), date(2026, 3, 8))
            self.assertTrue(self.save(edition, [self.row(utc_start)])[2])
            self.assertFalse(self.save(edition, [self.row(utc_start)], generation=2)[2])
        self.assertEqual(self.con.execute("SELECT count(*) FROM engine.weather").fetchone()[0], 2)

    def test_duplicate_points_roll_back_the_whole_acquisition(self):
        edition = date(2026, 3, 8)
        at = datetime(2026, 3, 8, 23, tzinfo=timezone.utc)
        with self.assertRaises(duckdb.ConstraintException):
            self.save(edition, [self.row(at), self.row(at)])
        self.assertEqual(self.con.execute(
            "SELECT count(*) FROM engine.acquisitions"
        ).fetchone()[0], 0)

    def test_overnight_window_is_one_edition(self):
        edition = date(2026, 3, 8)
        start, end = store.utc_window(edition, time(22), time(2), "America/New_York")
        self.assertEqual(end - start, timedelta(hours=4))
        self.save(edition, [self.row(start), self.row(end)])
        self.assertEqual(self.con.execute(
            "SELECT edition_date FROM engine.acquisitions"
        ).fetchone()[0], edition)


class EnsembleTests(TestCase):
    def test_missing_and_invalid_members_do_not_count_as_dry(self):
        from marathon_weather import provider

        payload = {"hourly": {"time": [1796173200]}, "hourly_units": {"time": "unixtime"}}
        for suffix, temperature, precipitation in (
            ("", 20, 0), ("_member01", 24, 0.2), ("_member02", None, -0.07),
        ):
            for source, _, unit, *_ in provider._FIELDS:
                value = temperature if source == "temperature_2m" else None
                if source == "precipitation":
                    value = precipitation
                payload["hourly"][source + suffix] = [value]
                payload["hourly_units"][source + suffix] = unit
        row, = provider.parse_ensemble(payload)
        self.assertEqual(row["temperature_c"], 22)
        self.assertAlmostEqual(row["temperature_p10_c"], 20.4)
        self.assertAlmostEqual(row["temperature_p90_c"], 23.6)
        self.assertEqual(row["temperature_member_count"], 2)
        self.assertEqual(row["precipitation_member_count"], 2)
        self.assertEqual(row["precipitation_probability_pct"], 50)
