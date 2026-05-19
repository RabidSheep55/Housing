"""Compute travel time from each listing to a set of destinations.

- Tube (and walking-to-station, change penalties, etc.) → TfL Journey Planner.
- Walking / cycling on real streets → OSRM (public router.project-osrm.org).
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Literal

import httpx
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type

log = logging.getLogger(__name__)

Mode = Literal["walking", "cycling", "tube"]


@dataclass(frozen=True)
class Destination:
    label: str
    address: str
    lat: float
    lon: float
    emoji: str = "📍"


def normalize_destinations(raw: list[dict]) -> list[dict]:
    """Return a copy of `raw` with unique labels.

    Duplicate `label` values get suffixed with " (2)", " (3)", … in order of
    appearance. Labels are the identity key for commute_times rows, toggle
    widgets, and pivoted dataframe columns, so collisions break the UI.
    """
    out: list[dict] = []
    seen: dict[str, int] = {}
    for d in raw:
        item = dict(d)
        label = str(item.get("label", "")).strip() or "Destination"
        seen[label] = seen.get(label, 0) + 1
        if seen[label] > 1:
            item["label"] = f"{label} ({seen[label]})"
        else:
            item["label"] = label
        out.append(item)
    return out


@dataclass(frozen=True)
class JourneyResult:
    duration_min: float | None
    distance_m: float | None


@dataclass(frozen=True)
class Route:
    duration_min: float | None
    distance_m: float | None
    coords: tuple[tuple[float, float], ...]  # (lon, lat) pairs along the route


# --- OSRM (walking / cycling) ----------------------------------------------

OSRM_PROFILES = {"walking": "foot", "cycling": "bike"}

# Default speeds for distance-based duration estimation.
# The public OSRM demo server only has the car profile loaded; foot/bike URLs
# silently fall back to car timings. We use OSRM's distance (still useful — it
# follows actual streets) and compute duration ourselves from these speeds.
DEFAULT_SPEED_KMH: dict[str, float] = {
    "walking": 4.8,   # brisk pavement walk
    "cycling": 17.0,  # average urban cyclist (TfL planning value ~14.5–17 km/h)
}


def estimate_duration_min(distance_m: float | None, mode: str,
                          speed_kmh: float | None = None) -> float | None:
    if distance_m is None:
        return None
    kmh = speed_kmh or DEFAULT_SPEED_KMH.get(mode)
    if not kmh or kmh <= 0:
        return None
    return (distance_m / 1000.0) / kmh * 60.0


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=10),
    retry=retry_if_exception_type(httpx.HTTPError),
    reraise=True,
)
def _osrm_route(client: httpx.Client, base_url: str, profile: str,
                from_lat: float, from_lon: float,
                to_lat: float, to_lon: float) -> JourneyResult:
    # OSRM expects lon,lat
    url = (f"{base_url}/route/v1/{profile}/"
           f"{from_lon},{from_lat};{to_lon},{to_lat}")
    r = client.get(url, params={"overview": "false"}, timeout=30.0)
    if r.status_code == 429:
        time.sleep(2.0)
        r.raise_for_status()
    r.raise_for_status()
    data = r.json()
    if data.get("code") != "Ok" or not data.get("routes"):
        return JourneyResult(None, None)
    route = data["routes"][0]
    return JourneyResult(
        duration_min=route["duration"] / 60.0,
        distance_m=route["distance"],
    )


def osrm_route(base_url: str, mode: Mode, from_lat: float, from_lon: float,
               to_lat: float, to_lon: float,
               speed_kmh: float | None = None,
               trust_osrm_duration: bool = False,
               client: httpx.Client | None = None) -> JourneyResult:
    """Route via OSRM and return distance + duration.

    When `trust_osrm_duration=True` (you have a self-hosted OSRM with the
    correct foot/bike profile loaded), the server's own duration is used.
    Otherwise the duration is recomputed from `distance_m / speed_kmh`
    because the public demo only carries the car profile.
    """
    profile = OSRM_PROFILES.get(mode)
    if profile is None:
        raise ValueError(f"OSRM does not support mode={mode}")
    owns = client is None
    client = client or httpx.Client()
    try:
        raw = _osrm_route(client, base_url, profile, from_lat, from_lon, to_lat, to_lon)
        duration = (
            raw.duration_min if (trust_osrm_duration and raw.duration_min is not None)
            else estimate_duration_min(raw.distance_m, mode, speed_kmh)
        )
        return JourneyResult(
            duration_min=duration,
            distance_m=raw.distance_m,
        )
    finally:
        if owns:
            client.close()


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=10),
    retry=retry_if_exception_type(httpx.HTTPError),
    reraise=True,
)
def osrm_route_geometry(base_url: str, mode: Mode,
                         from_lat: float, from_lon: float,
                         to_lat: float, to_lon: float,
                         speed_kmh: float | None = None,
                         trust_osrm_duration: bool = False,
                         client: httpx.Client | None = None) -> Route:
    """Fetch a full OSRM route including its GeoJSON LineString geometry.

    Duration handling matches `osrm_route`: when `trust_osrm_duration` is
    true, the server's reported duration is used; otherwise it's recomputed
    from `distance × speed`.
    """
    profile = OSRM_PROFILES.get(mode)
    if profile is None:
        raise ValueError(f"OSRM does not support mode={mode}")
    owns = client is None
    client = client or httpx.Client()
    try:
        url = (f"{base_url}/route/v1/{profile}/"
               f"{from_lon},{from_lat};{to_lon},{to_lat}")
        r = client.get(url, params={"overview": "full", "geometries": "geojson"},
                       timeout=30.0)
        r.raise_for_status()
        data = r.json()
        if data.get("code") != "Ok" or not data.get("routes"):
            return Route(None, None, ())
        route = data["routes"][0]
        coords = tuple((float(lon), float(lat))
                       for lon, lat in route["geometry"]["coordinates"])
        distance_m = route["distance"]
        osrm_duration_min = route["duration"] / 60.0
        if trust_osrm_duration:
            duration = osrm_duration_min
        else:
            duration = estimate_duration_min(distance_m, mode, speed_kmh)
        return Route(
            duration_min=duration,
            distance_m=distance_m,
            coords=coords,
        )
    finally:
        if owns:
            client.close()


# --- TfL Journey Planner (tube) --------------------------------------------

@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=10),
    retry=retry_if_exception_type(httpx.HTTPError),
    reraise=True,
)
def tfl_journey(client: httpx.Client, base_url: str,
                from_lat: float, from_lon: float,
                to_lat: float, to_lon: float,
                app_key: str = "") -> JourneyResult:
    # TfL expects "lat,lon"
    frm = f"{from_lat},{from_lon}"
    to = f"{to_lat},{to_lon}"
    url = f"{base_url}/Journey/JourneyResults/{frm}/to/{to}"
    params: dict[str, str | int] = {
        "mode": "tube,walking",
        "alternativeWalking": "false",
        "walkingSpeed": "Average",
        "journeyPreference": "LeastTime",
    }
    if app_key:
        params["app_key"] = app_key
    r = client.get(url, params=params, timeout=30.0)
    if r.status_code == 300:
        # TfL returns 300 when from/to are ambiguous — usually still has journeys in body.
        pass
    elif r.status_code >= 400:
        log.debug("TfL %d for %s → %s: %s", r.status_code, frm, to, r.text[:200])
        return JourneyResult(None, None)
    data = r.json()
    journeys = data.get("journeys") or []
    if not journeys:
        return JourneyResult(None, None)
    best = min(j.get("duration", 1e9) for j in journeys)
    if best == 1e9:
        return JourneyResult(None, None)
    return JourneyResult(duration_min=float(best), distance_m=None)


def compute_journey(mode: Mode, dest: Destination,
                    from_lat: float, from_lon: float,
                    osrm_base: str, tfl_base: str,
                    tfl_app_key: str = "",
                    speeds: dict[str, float] | None = None,
                    osrm_urls: dict[str, str] | None = None,
                    client: httpx.Client | None = None) -> JourneyResult:
    """Compute one (mode, destination) duration.

    `osrm_urls` maps mode → URL for self-hosted OSRM servers. When set for a
    given mode, that URL is used and the server's duration is trusted.
    Otherwise we fall back to `osrm_base` + speed-based duration estimate.
    """
    if mode in ("walking", "cycling"):
        speed = (speeds or {}).get(mode)
        per_mode_url = (osrm_urls or {}).get(mode) or ""
        if per_mode_url:
            base, trust = per_mode_url, True
        else:
            base, trust = osrm_base, False
        return osrm_route(base, mode, from_lat, from_lon, dest.lat, dest.lon,
                          speed_kmh=speed, trust_osrm_duration=trust, client=client)
    if mode == "tube":
        owns = client is None
        client = client or httpx.Client()
        try:
            return tfl_journey(client, tfl_base, from_lat, from_lon, dest.lat, dest.lon, tfl_app_key)
        finally:
            if owns:
                client.close()
    raise ValueError(f"Unknown mode: {mode}")
