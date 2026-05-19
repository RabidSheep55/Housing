"""Tube station / zone reference data.

Fetched once from TfL's StopPoint API and cached as CSV in data/tube_stations.csv.
Line route geometries are cached at data/tube_lines.json.
"""
from __future__ import annotations

import csv
import json
import logging
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import httpx

log = logging.getLogger(__name__)

CACHE = Path(__file__).resolve().parents[3] / "data" / "tube_stations.csv"
LINES_CACHE = CACHE.parent / "tube_lines.json"
TFL_URL = "https://api.tfl.gov.uk/StopPoint/Mode/tube"


@dataclass(frozen=True)
class Station:
    name: str
    lat: float
    lon: float
    zone: int  # Use the lower zone if a station straddles two zones.
    lines: tuple[str, ...] = ()  # TfL line ids: bakerloo, central, victoria, …


def _parse_zone(zone_str: str | None) -> int | None:
    if not zone_str:
        return None
    # "2" or "2/3" — take the lower number
    head = zone_str.split("/")[0].strip()
    try:
        return int(head)
    except ValueError:
        return None


def fetch_stations(app_key: str = "", timeout: float = 30.0) -> list[Station]:
    params = {}
    if app_key:
        params["app_key"] = app_key
    r = httpx.get(TFL_URL, params=params, timeout=timeout)
    r.raise_for_status()
    data = r.json()
    out: list[Station] = []
    for sp in data.get("stopPoints", []):
        if sp.get("stopType") != "NaptanMetroStation":
            continue
        name = sp.get("commonName", "").replace(" Underground Station", "")
        lat = sp.get("lat")
        lon = sp.get("lon")
        zone = None
        for prop in sp.get("additionalProperties", []) or []:
            if prop.get("key") == "Zone":
                zone = _parse_zone(prop.get("value"))
                break
        lines = tuple(sorted({
            l.get("id") for l in (sp.get("lines") or []) if l.get("id")
        }))
        if lat is None or lon is None or zone is None:
            continue
        out.append(Station(name=name, lat=lat, lon=lon, zone=zone, lines=lines))
    return out


def save_stations(stations: Iterable[Station], path: Path = CACHE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["name", "lat", "lon", "zone", "lines"])
        for s in stations:
            w.writerow([s.name, s.lat, s.lon, s.zone, ";".join(s.lines)])


def load_stations(path: Path = CACHE) -> list[Station]:
    if not path.exists():
        return []
    out = []
    with path.open(encoding="utf-8") as f:
        r = csv.DictReader(f)
        for row in r:
            lines_str = row.get("lines") or ""
            lines = tuple(filter(None, lines_str.split(";")))
            out.append(Station(
                name=row["name"],
                lat=float(row["lat"]),
                lon=float(row["lon"]),
                zone=int(row["zone"]),
                lines=lines,
            ))
    return out


def ensure_stations(app_key: str = "", refresh: bool = False) -> list[Station]:
    """Load the cached station list, refreshing from TfL if the cache is missing
    or stale (e.g. an older format without the lines column)."""
    stations = [] if refresh else load_stations()
    needs_refresh = (
        not stations
        or all(not s.lines for s in stations)   # old CSV without lines column
    )
    if needs_refresh:
        stations = fetch_stations(app_key=app_key)
        save_stations(stations)
    return stations


# --- Line route geometry (for drawing tube lines on the map) ---------------

def fetch_line_routes(line_ids: list[str] | None = None,
                      app_key: str = "",
                      timeout: float = 30.0) -> dict[str, list[list[list[float]]]]:
    """For each TfL line id, return the polylines of its route.

    Result shape: `{line_id: [[ [lon, lat], … ], [ [lon, lat], … ], …]}`
    (one line can have several disjoint branches, each a polyline).

    Uses `/Line/{id}/Route/Sequence/outbound?serviceTypes=Regular` which
    returns the geometry directly under `lineStrings` (each a JSON-encoded
    array of [lon, lat] pairs).
    """
    if line_ids is None:
        line_ids = list(LINE_PALETTE.keys())  # see palette below
    out: dict[str, list[list[list[float]]]] = {}
    with httpx.Client(timeout=timeout, headers={"Accept": "application/json"}) as client:
        for lid in line_ids:
            params: dict[str, str] = {"serviceTypes": "Regular"}
            if app_key:
                params["app_key"] = app_key
            try:
                r = client.get(
                    f"https://api.tfl.gov.uk/Line/{lid}/Route/Sequence/outbound",
                    params=params,
                )
                if r.status_code != 200:
                    log.warning("tube line %s: HTTP %s", lid, r.status_code)
                    continue
                data = r.json()
            except (httpx.HTTPError, ValueError) as e:
                log.warning("tube line %s fetch failed: %s", lid, e)
                continue
            polylines: list[list[list[float]]] = []
            for raw in data.get("lineStrings", []) or []:
                try:
                    coords = json.loads(raw) if isinstance(raw, str) else raw
                except json.JSONDecodeError:
                    continue
                if not isinstance(coords, list) or not coords:
                    continue
                # TfL nests lineStrings either as a simple LineString
                # `[[lon,lat], …]` or as a MultiLineString-style
                # `[[[lon,lat], …], [[lon,lat], …]]`. Detect by looking at
                # the depth of the first element.
                first = coords[0]
                if (isinstance(first, list) and first
                        and isinstance(first[0], list)):
                    for sub in coords:
                        if isinstance(sub, list) and sub:
                            polylines.append(sub)
                else:
                    polylines.append(coords)
            if polylines:
                out[lid] = polylines
                log.info("tube line %s: %d polylines (%d pts total)",
                         lid, len(polylines),
                         sum(len(p) for p in polylines))
    return out


def save_line_routes(routes: dict, path: Path = LINES_CACHE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(routes, separators=(",", ":")), encoding="utf-8")


def load_line_routes(path: Path = LINES_CACHE) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def ensure_line_routes(app_key: str = "", refresh: bool = False) -> dict:
    routes = {} if refresh else load_line_routes()
    if not routes:
        routes = fetch_line_routes(app_key=app_key)
        if routes:
            save_line_routes(routes)
    return routes


# TfL Underground / Overground / Elizabeth / DLR line palette.
# Sourced from TfL's official colour guidelines (mode: tube + a few extras).
LINE_PALETTE: dict[str, dict[str, str]] = {
    "bakerloo":              {"name": "Bakerloo",              "color": "#B36305", "text": "#ffffff"},
    "central":               {"name": "Central",               "color": "#E32017", "text": "#ffffff"},
    "circle":                {"name": "Circle",                "color": "#FFD300", "text": "#1c1c1c"},
    "district":              {"name": "District",              "color": "#00782A", "text": "#ffffff"},
    "hammersmith-city":      {"name": "Hammersmith & City",    "color": "#F3A9BB", "text": "#1c1c1c"},
    "jubilee":               {"name": "Jubilee",               "color": "#A0A5A9", "text": "#1c1c1c"},
    "metropolitan":          {"name": "Metropolitan",          "color": "#9B0056", "text": "#ffffff"},
    "northern":              {"name": "Northern",              "color": "#000000", "text": "#ffffff"},
    "piccadilly":            {"name": "Piccadilly",            "color": "#003688", "text": "#ffffff"},
    "victoria":              {"name": "Victoria",              "color": "#0098D4", "text": "#ffffff"},
    "waterloo-city":         {"name": "Waterloo & City",       "color": "#95CDBA", "text": "#1c1c1c"},
    "elizabeth":             {"name": "Elizabeth",             "color": "#6950A1", "text": "#ffffff"},
    "dlr":                   {"name": "DLR",                   "color": "#00A4A7", "text": "#ffffff"},
    "london-overground":     {"name": "Overground",            "color": "#EE7C0E", "text": "#ffffff"},
    "tfl-rail":              {"name": "TfL Rail",              "color": "#0019A8", "text": "#ffffff"},
}


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


def nearest_station(lat: float, lon: float, stations: list[Station]) -> tuple[Station, float]:
    """Return (nearest_station, straight-line distance in metres)."""
    return nearest_stations(lat, lon, stations, n=1)[0]


def nearest_stations(lat: float, lon: float, stations: list[Station],
                     n: int = 2) -> list[tuple[Station, float]]:
    """Return the N closest stations as (station, metres), sorted ascending."""
    assert n >= 1, "n must be >= 1"
    assert stations, "stations list was empty"
    pairs = [(s, haversine_m(lat, lon, s.lat, s.lon)) for s in stations]
    pairs.sort(key=lambda p: p[1])
    return pairs[:n]


def walking_minutes_from_metres(distance_m: float, walking_speed_kmh: float = 4.8) -> float:
    """Rough walking time. 4.8 km/h is a brisk average."""
    return (distance_m / 1000.0) / walking_speed_kmh * 60.0
