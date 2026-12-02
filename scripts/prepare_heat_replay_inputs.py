"""Fetch race-day inputs and estimate building-canyon geometry along GPX tracks."""

import argparse
import hashlib
import json
import math
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from xml.etree import ElementTree

import mapbox_vector_tile
import numpy as np
from shapely import STRtree, LineString, Point
from shapely.geometry import shape
from shapely.ops import transform

DISTANCE_KM = 42.195
GLOBE_HEIGHT = 1.5
SEARCH_M = 40
RACES = {
    "tokyo-2025": (
        "2025-03-02", "Asia/Tokyo", "09:10", 35.692, 139.759,
        "https://www.goandrace.com/gpx/2025/03/02/gpx_20250302_id10141_race1_20250121235910.gpx",
    ),
    "tokyo-2026": (
        "2026-03-01", "Asia/Tokyo", "09:10", 35.692, 139.759,
        "https://trailsplits.com/races/tokyo-marathon/2026-reference.gpx",
    ),
    "chicago-2024": (
        "2024-10-13", "America/Chicago", "07:30", 41.876, -87.62,
        "https://www.goandrace.com/gpx/2024/10/13/gpx_20241013_id9992_race1_20240819153728.gpx",
    ),
}


def weather_urls(race):
    day, _, _, lat, lon, gpx = RACES[race]
    common = {"latitude": lat, "longitude": lon, "start_date": day, "end_date": day,
              "timezone": "GMT", "wind_speed_unit": "ms", "timeformat": "unixtime"}
    variables = ["temperature_2m", "relative_humidity_2m", "surface_pressure",
                 "wind_speed_10m"]
    solar = ["shortwave_radiation", "direct_radiation", "diffuse_radiation"]
    archive = dict(common, models="era5", hourly=",".join(
        variables + [f"{v}_instant" for v in solar] + ["soil_temperature_0_to_7cm"]
    ))
    forecast = dict(common, models="ecmwf_ifs025", hourly=",".join(
        f"{v}_previous_day1" for v in variables + solar
    ))
    power = {"parameters": "T2M,RH2M,WS2M,PS,TS,ALLSKY_SFC_LW_DWN,ALLSKY_SFC_SW_DWN,"
                           "ALLSKY_SFC_SW_DIFF,ALLSKY_SFC_SW_DNI",
             "community": "RE", "latitude": lat, "longitude": lon,
             "start": day.replace("-", ""), "end": day.replace("-", ""),
             "format": "JSON", "time-standard": "UTC"}
    return {
        f"{race}.gpx": gpx,
        f"{race}-era5.json": "https://archive-api.open-meteo.com/v1/archive?" + urlencode(archive),
        f"{race}-forecast.json": "https://previous-runs-api.open-meteo.com/v1/forecast?" + urlencode(forecast),
        f"{race}-power.json": "https://power.larc.nasa.gov/api/temporal/hourly/point?" + urlencode(power),
    }


def fetch(raw, filename, url):
    path = raw / filename
    if path.exists():
        return True
    for _ in range(2):
        try:
            with urlopen(Request(url, headers={"User-Agent": "RaceRadar course heat replay"}),
                         timeout=18) as response:
                data = response.read()
            path.write_bytes(data)
            receipt = {"url": url, "sha256": hashlib.sha256(data).hexdigest()}
            path.with_name(f"{filename}.source.json").write_text(json.dumps(receipt) + "\n")
            return True
        except OSError:
            continue
    return False


def frame(race):
    _, _, _, lat, lon, _ = RACES[race]
    meters_per_lat = 111_195
    meters_per_lon = meters_per_lat * math.cos(math.radians(lat))

    def project(lons, lats):
        return ((np.asarray(lons) - lon) * meters_per_lon,
                (np.asarray(lats) - lat) * meters_per_lat)

    def unproject(xs, ys):
        return np.asarray(xs) / meters_per_lon + lon, np.asarray(ys) / meters_per_lat + lat

    return project, unproject


def route_points(race, gpx):
    nodes = ElementTree.parse(gpx).getroot().findall(".//{*}trkpt")
    lon = [float(node.attrib["lon"]) for node in nodes]
    lat = [float(node.attrib["lat"]) for node in nodes]
    project, unproject = frame(race)
    x, y = project(lon, lat)
    traveled = np.r_[0, np.cumsum(np.hypot(np.diff(x), np.diff(y)))]
    length = float(traveled[-1])
    if not 40_000 <= length <= 45_000:
        raise ValueError(f"{race} GPX length {length:.0f} m outside replay range")
    elevation = [node.findtext("{*}ele") for node in nodes]
    has_elevation = all(value not in (None, "") for value in elevation)
    return traveled, x, y, (
        np.asarray(elevation, dtype=float) if has_elevation else None
    ), unproject


def sample_route(race, raw, n_segments=423):
    traveled, route_x, route_y, route_elevation, unproject = route_points(race, raw / f"{race}.gpx")
    length = traveled[-1]
    km = np.r_[0, (np.arange(n_segments) + 0.5) * DISTANCE_KM / n_segments, DISTANCE_KM]
    at = km / DISTANCE_KM * length
    x = np.interp(at, traveled, route_x)
    y = np.interp(at, traveled, route_y)
    lon, lat = unproject(x, y)
    dx = np.interp(at + 25, traveled, route_x) - np.interp(at - 25, traveled, route_x)
    dy = np.interp(at + 25, traveled, route_y) - np.interp(at - 25, traveled, route_y)
    bearing = np.degrees(np.arctan2(dx, dy)) % 180
    elevation = np.interp(at, traveled, route_elevation) if route_elevation is not None else (
        np.full_like(at, 181 if race.startswith("chicago") else 25)
    )
    return {"km": km, "x": x, "y": y, "lon": lon, "lat": lat, "bearing": bearing,
            "elevation": elevation, "length": float(length),
            "gpx_elevation": route_elevation is not None}


def tile_key(lon, lat, chicago):
    if chicago:
        return math.floor(lon * 100), math.floor(lat * 100)
    return (math.floor((lon + 180) / 360 * 2**16),
            math.floor((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * 2**16))


def footprint_tiles(lons, lats, chicago):
    return {tile_key(lon + dx, lat + dy, chicago) for lon, lat in zip(lons, lats, strict=True)
            for dx in (-0.00065, 0, 0.00065) for dy in (-0.0005, 0, 0.0005)}


def tile_source(x, y, chicago):
    if not chicago:
        return f"plateau-16-{x}-{y}.pbf", f"https://indigo-lab.github.io/plateau-lod2-mvt/16/{x}/{y}.pbf"
    w, s, e, n = x / 100, y / 100, (x + 1) / 100, (y + 1) / 100
    polygon = f"POLYGON (({w} {s},{e} {s},{e} {n},{w} {n},{w} {s}))"
    params = {"$select": "the_geom,stories,bldg_id", "$limit": 7000,
              "$where": f"intersects(the_geom, '{polygon}') AND stories > 0"}
    return (f"chicago-bldg-{x}-{y}.json",
            "https://data.cityofchicago.org/resource/syp8-uezg.json?" + urlencode(params))


def tokyo_buildings(path, x, y, project):
    tile = mapbox_vector_tile.decode(path.read_bytes(), default_options={"y_coord_down": True})
    for layer in tile.values():
        extent = layer["extent"]

        def to_local(xs, ys):
            lon = (x + np.asarray(xs) / extent) / 2**16 * 360 - 180
            lat = np.degrees(np.arctan(np.sinh(np.pi * (1 - 2 * (y + np.asarray(ys) / extent) / 2**16))))
            return project(lon, lat)

        for feature in layer["features"]:
            z = feature["properties"].get("z")
            if z and z >= GLOBE_HEIGHT:
                yield transform(to_local, shape(feature["geometry"])), float(z)


def chicago_buildings(path, project):
    for feature in json.loads(path.read_text()):
        if feature.get("the_geom") and feature.get("stories"):
            yield transform(project, shape(feature["the_geom"])), float(feature["stories"]) * 3.2


def canyons(race, raw, segments, download=False):
    chicago = race.startswith("chicago")
    project, _ = frame(race)
    tiles = sorted(footprint_tiles(segments["lon"], segments["lat"], chicago))
    sources = {tile: tile_source(*tile, chicago) for tile in tiles}
    if download:
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda source: fetch(raw, *source), sources.values()))
    present = {key for key, (name, _) in sources.items() if (raw / name).exists()}
    loaded = []
    for x, y in sorted(present):
        path = raw / sources[x, y][0]
        buildings = chicago_buildings(path, project) if chicago else tokyo_buildings(path, x, y, project)
        loaded.extend((geometry, height) for geometry, height in buildings
                      if not geometry.is_empty and geometry.is_valid)
    polygons = [geometry for geometry, _ in loaded]
    tree = STRtree(polygons)
    widths = np.full_like(segments["km"], 20.0)
    heights = np.zeros_like(widths)
    covered = np.zeros_like(widths, dtype=bool)
    for i, (x, y, lon, lat, bearing) in enumerate(zip(
        *(segments[name] for name in ("x", "y", "lon", "lat", "bearing")), strict=True
    )):
        covered[i] = footprint_tiles([lon], [lat], chicago) <= present
        if not covered[i]:
            continue
        origin = Point(x, y)
        angle = math.radians(bearing)
        nx, ny = math.cos(angle), -math.sin(angle)
        sides = []
        for direction in (-1, 1):
            line = LineString([(x, y), (x + direction * SEARCH_M * nx, y + direction * SEARCH_M * ny)])
            hits = []
            for index in tree.query(line, predicate="intersects"):
                distance = origin.distance(line.intersection(polygons[index]))
                hits.append((distance, loaded[index][1]))
            if hits and min(hits)[0] >= 2:
                sides.append(min(hits))
        if len(sides) == 2:
            widths[i] = sides[0][0] + sides[1][0]
            heights[i] = (sides[0][1] + sides[1][1]) / 2
    return dict(segments, height=heights, width=widths, covered=covered,
                present_tiles=len(present), total_tiles=len(tiles))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw", type=Path, required=True)
    parser.add_argument("--race", choices=RACES, action="append")
    args = parser.parse_args()
    args.raw.mkdir(parents=True, exist_ok=True)
    for race in args.race or RACES:
        with ThreadPoolExecutor(max_workers=4) as pool:
            sources = weather_urls(race)
            results = list(pool.map(lambda source: fetch(args.raw, *source), sources.items()))
        if not all(results):
            raise RuntimeError(f"Weather/route fetch failed: {[name for name, ok in zip(sources, results, strict=True) if not ok]}")
        geometry = canyons(race, args.raw, sample_route(race, args.raw), download=True)
        print(f"{race}: {geometry['present_tiles']}/{geometry['total_tiles']} footprint tiles")


if __name__ == "__main__":
    main()
