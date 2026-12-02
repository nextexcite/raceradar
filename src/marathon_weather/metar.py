"""Iowa Environmental Mesonet airport station observations."""

import csv
import io
import re
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from .store import WEATHER_FIELDS


def request_url(station: str, day: date, zone: str) -> str:
    if not re.fullmatch(r"[A-Z0-9]{3,5}", station):
        raise ValueError("station must be an uppercase IEM station identifier")
    end = day + timedelta(days=1)
    params = dict(
        station=station, data=["tmpf", "dwpf", "relh", "sknt", "drct", "gust", "metar"],
        year1=day.year, month1=day.month, day1=day.day,
        year2=end.year, month2=end.month, day2=end.day,
        tz=zone, format="onlycomma", report_type=[3, 4],
    )
    return "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py?" + urlencode(
        params, doseq=True,
    )


def download(station: str, day: date, zone: str) -> tuple[str, str]:
    url = request_url(station, day, zone)
    req = Request(url, headers={"User-Agent": "MarathonWeatherEngine/0.1"})
    with urlopen(req, timeout=40) as response:
        return url, response.read().decode("utf-8")


def parse(raw: str, station: str, day: date, zone: str) -> tuple[list[dict], int]:
    lines = (line for line in io.StringIO(raw, newline="") if not line.startswith("#"))
    reader = csv.DictReader(lines)
    required = {"station", "valid", "tmpf", "dwpf", "relh", "sknt", "drct", "gust", "metar"}
    if not required <= set(reader.fieldnames or ()):
        raise ValueError("IEM response is missing expected METAR columns")
    timezone_local = ZoneInfo(zone)
    by_time = {}
    count = 0
    for source in reader:
        if not source["metar"] or source["metar"] == "M":
            continue
        if source["station"] != station:
            raise ValueError("IEM returned a different station")
        local = datetime.fromisoformat(source["valid"])
        if local.date() != day:
            raise ValueError("IEM returned a time outside the requested local date")
        aware = local.replace(tzinfo=timezone_local)
        if aware.replace(fold=1).utcoffset() != aware.utcoffset():
            raise ValueError("IEM returned a local time ambiguous under daylight saving")
        valid_at = aware.astimezone(timezone.utc)
        row = dict.fromkeys(WEATHER_FIELDS)
        row["valid_at"] = valid_at
        row.update(
            temperature_c=number(source["tmpf"], fahrenheit=True),
            dew_point_c=number(source["dwpf"], fahrenheit=True),
            relative_humidity_pct=number(source["relh"]),
            wind_direction_deg=number(source["drct"]),
            wind_speed_kmh=number(source["sknt"], factor=1.852),
            wind_gust_kmh=number(source["gust"], factor=1.852),
        )
        # Keep each report in the raw CSV. The last report wins for duplicate minutes.
        by_time[valid_at] = row
        count += 1
    return list(by_time.values()), count


def number(value: str | None, *, factor: float = 1.0, fahrenheit: bool = False):
    if value in (None, "", "M", "T"):
        return None
    measured = float(value)
    if fahrenheit:
        return round((measured - 32) * 5 / 9, 2)
    return round(measured * factor, 2)
