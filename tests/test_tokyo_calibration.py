from datetime import date, datetime, time, timedelta
from unittest import TestCase

from marathon_weather import tokyo_calibration as tokyo


class TokyoCalibrationTests(TestCase):
    def series(self, race):
        raw, jma, panel = {}, {}, {}
        for offset in range(-40, 1):
            for hour in tokyo.HOURS:
                at = datetime.combine(race + timedelta(days=offset), time(hour), tokyo.ZONE)
                raw[at] = 10.0
                jma[at] = (11.0,)
                warming = (hour - 9) * 0.5
                panel[at] = (11 + warming, 11 + warming)
        return raw, jma, panel

    def test_anchor_preserves_start_and_uses_local_warming(self):
        day = date(2026, 3, 1)
        name, lead = "ecmwf_ifs025", 24
        raw, jma, panel = self.series(day)
        prior = tokyo.train(name, lead, day, raw, jma, tokyo.JMA)
        local = tokyo.train(name, lead, day, raw, panel, "A104+A111")
        result = tokyo.score_day(day, "start", tokyo.PANELS["start"], name, lead,
                                 panel, raw, prior, local, "v3_anchored")
        self.assertAlmostEqual(result[0]["v2"], result[0]["selected"])
        self.assertGreater(result[2]["selected"], result[0]["selected"])
        self.assertEqual(result[2]["selected"], result[2]["v3_anchored"])

    def test_curve_selection_ignores_the_race_and_embargo_observations(self):
        day = date(2026, 3, 1)
        name, lead = "gfs_seamless", 72
        raw, jma, panel = self.series(day)
        first = tokyo.select_curve(day, "start", tokyo.PANELS["start"], name, lead, raw, raw, jma, panel)
        for at in panel:
            if at.date() >= day - timedelta(days=lead // 24):
                panel[at] = (60.0, 60.0)
        second = tokyo.select_curve(day, "start", tokyo.PANELS["start"], name, lead, raw, raw, jma, panel)
        self.assertEqual(first, second)
        self.assertLess(first["validation_fit_last_day"], first["validation_first_day"])
        self.assertLess(first["validation_last_day"], str(day - timedelta(days=3)))
