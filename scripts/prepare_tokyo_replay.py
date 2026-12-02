"""Read the archived Tokyo station and forecast payloads into the replay input schema."""

import argparse
import csv
from datetime import date, datetime, time, timedelta
import json
from pathlib import Path
from zipfile import ZipFile
from zoneinfo import ZoneInfo

from marathon_weather import benchmark, tokyo_calibration as tokyo


def metro_observations(archive, year, month):
    seen = set()
    with ZipFile(archive) as source:
        for station in tokyo.MUNICIPAL_STATIONS:
            name = next(p for p in source.namelist() if p.endswith(station + ".CSV"))
            rows = list(csv.reader(source.read(name).decode("cp932").splitlines()))
            sections = [i for i, r in enumerate(rows)
                        if len(r) >= 9 and r[4].strip() == "項目" and "".join(r[6].split()) == "温度"]
            if len(sections) != 1 or rows[sections[0]][8].strip() != "0.1℃":
                raise ValueError(f"unexpected temperature section at {station}, {archive.name}")
            for row in rows[sections[0] + 2:]:
                label = row[0].strip().removesuffix("日")
                if not row[0].strip().endswith("日") or not label.isdecimal():
                    break
                day = date(year, month, int(label))
                for hour in tokyo.HOURS:
                    token = row[hour].strip()
                    key = (station, day, hour)
                    if key in seen:
                        raise ValueError(f"duplicate observation {key}")
                    seen.add(key)
                    if token.lstrip("-").isdigit():
                        yield station, datetime.combine(day, time(hour), tokyo.ZONE), int(token) / 10


def get_forecast(path, wrapped):
    payload = json.loads(path.read_text())
    if wrapped:
        payload = payload["payload"]
    times = payload["hourly"]["time"]
    if payload["utc_offset_seconds"] != 0 or payload["hourly_units"]["time"] != "unixtime":
        raise ValueError(f"expected UTC Unix timestamps in {path}")
    grid = (float(payload["latitude"]), float(payload["longitude"]), float(payload["elevation"]))
    by_lead = {}
    for lead in tokyo.LEADS:
        key = f"temperature_2m_previous_day{lead // 24}"
        if payload["hourly_units"][key] != "°C":
            raise ValueError(f"expected Celsius in {path}")
        by_lead[lead] = {
            datetime.fromtimestamp(at, tokyo.ZONE): value
            for at, value in zip(times, payload["hourly"][key], strict=True) if value is not None
        }
    return grid, by_lead


def write_csv(path, header, rows):
    with path.open("w", newline="", encoding="utf-8") as file:
        result = csv.writer(file)
        result.writerow(header)
        result.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True, help="Original raw metro and training forecast payloads")
    parser.add_argument("--station-history", type=Path, required=True, help="The v2 JMA training CSV")
    parser.add_argument("--station-race-day", type=Path, required=True, help="The v2 race-day replay JSON")
    parser.add_argument("--reference-forecasts", type=Path, required=True, help="The v2 race-day forecast directory")
    parser.add_argument("--jma-forecasts", type=Path, required=True, help="The v2 JMA training forecast directory")
    parser.add_argument("--organizer", type=Path, required=True, help="The prior Tokyo drift checkpoints CSV")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    output = args.output
    output.mkdir(parents=True, exist_ok=True)
    with args.station_history.open(newline="", encoding="utf-8") as file:
        jma = {datetime.fromisoformat(row["time"]): float(row["temperature_c"])
               for row in csv.DictReader(file)
               if row["race"].startswith("tokyo-") and row["temperature_c"]}
    for row in json.loads(args.station_race_day.read_text()):
        if row["target"] == "station" and row["variable"] == "temperature_c" and row["race"].startswith("tokyo-"):
            jma[datetime.fromisoformat(row["local_time"])] = row["observed"]
    races = (date(2025, 3, 2), date(2026, 3, 1))
    for race in races:
        year = race.year
        first = date(year, 1, 18)
        obs = [("47662", at, temp) for at, temp in sorted(jma.items()) if first <= at.date() <= race]
        for month in (1, 2, 3):
            for station, at, temp in metro_observations(args.data / f"metro-{year}-{month:02d}.zip", year, month):
                if first <= at.date() <= race:
                    obs.append((station, at, temp))
        forecasts = []
        for model in benchmark.MODELS:
            for sector, point in (("jma", "city-station"), ("start", "start"), ("finish", "finish")):
                test = args.reference_forecasts / f"tokyo-{year}-{point}-{model}.forecast.json"
                base = (args.jma_forecasts / f"tokyo-{year}-{model}.forecast.raw" if sector == "jma"
                        else args.data / f"tokyo-{year}-{point}-{model}.json")
                grid, training = get_forecast(base, wrapped=False)
                test_grid, heldout = get_forecast(test, wrapped=True)
                if grid != test_grid:
                    raise ValueError(f"forecast grid or elevation changed at {point} for {year} {model}")
                for lead in tokyo.LEADS:
                    for at, value in sorted((training[lead] | heldout[lead]).items()):
                        if first <= at.date() <= race and at.hour in tokyo.HOURS:
                            forecasts.append((sector, model, lead, at.isoformat(), value))
        write_csv(output / f"{year}-stations.csv", ("station", "time", "temperature_c"), [
            (station, at.isoformat(), temp) for station, at, temp in sorted(obs)])
        write_csv(output / f"{year}-forecasts.csv", ("sector", "model", "lead_h", "time", "temperature_c"), forecasts)
        with args.organizer.open(newline="", encoding="utf-8") as file:
            events = [(row["site"], row["event"], datetime.combine(race, time.fromisoformat(row["time_jst"]), tokyo.ZONE).isoformat(),
                      row["organizer_temperature_c"], row["organizer_rh_pct"], row["organizer_wbgt_c"])
                      for row in csv.DictReader(file) if int(row["year"]) == year]
        write_csv(output / f"{year}-organizer.csv",
                  ("sector", "event", "time", "reported_air_c", "rh_pct", "wbgt_c"), events)


if __name__ == "__main__":
    main()
