"""OpenRent scraper.

OpenRent's search page embeds the entire result set as a set of parallel
JavaScript arrays inside one big <script> block:

    var PROPERTYIDS = [ 2884586, 2898832, ... ];
    var prices = [ 1395, 4200, ... ];
    var bedrooms = [ 2, 1, ... ];
    var PROPERTYLISTLATITUDES = [ ... ];
    var gardens = [ 1, 0, ... ];   # 1 = has garden
    ... (many more)

Index `i` is the same across every array. We extract them, then turn each row
into a `Listing`. Titles aren't in the JS — they come from the detail page;
we fetch up to `detail_fetch_limit` details with the configured delay.

The page uses non-strict JSON: trailing commas and unquoted integer dict keys.
We normalise those before `json.loads`.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import date, timedelta
from typing import Any, Iterator
from urllib.parse import urlencode

from bs4 import BeautifulSoup

from housing.db.store import Listing
from housing.enrichment.features import extract_features
from housing.scrapers.base import BaseScraper, BlockedError

log = logging.getLogger(__name__)
BASE = "https://www.openrent.co.uk"


# --- JS-array parsing -----------------------------------------------------

_VAR_RE = re.compile(r"\bvar\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*")
_TRAILING_COMMA_RE = re.compile(r",\s*([\]}])")
_UNQUOTED_INT_KEY_RE = re.compile(r"([{,]\s*)(\d+)(\s*:)")


def _normalise_js_literal(s: str) -> str:
    """Coerce an OpenRent JS array/object literal into strict JSON."""
    s = s.replace("'", '"')
    s = _TRAILING_COMMA_RE.sub(r"\1", s)
    s = _UNQUOTED_INT_KEY_RE.sub(r'\1"\2"\3', s)
    return s


def _slice_literal(content: str, start: int) -> tuple[str, int] | None:
    """Starting at content[start] which must be `[` or `{`, find the matching
    closing bracket while respecting double-quoted strings and escapes.
    Returns (literal, end_pos_exclusive) or None."""
    if start >= len(content):
        return None
    opener = content[start]
    if opener == "[":
        closer = "]"
    elif opener == "{":
        closer = "}"
    else:
        return None
    depth = 0
    in_str = False
    i = start
    while i < len(content):
        ch = content[i]
        if in_str:
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == opener:
                depth += 1
            elif ch == closer:
                depth -= 1
                if depth == 0:
                    return content[start:i + 1], i + 1
        i += 1
    return None


def parse_js_arrays(html: str) -> dict[str, Any]:
    """Extract every `var NAME = [...]` / `{...}` from inline <script> blocks."""
    out: dict[str, Any] = {}
    soup = BeautifulSoup(html, "lxml")
    for script in soup.find_all("script"):
        if script.get("src"):
            continue
        content = script.string
        if not content:
            continue
        for m in _VAR_RE.finditer(content):
            name = m.group(1)
            start = m.end()
            if start >= len(content):
                continue
            ch = content[start]
            if ch not in "[{":
                continue
            sliced = _slice_literal(content, start)
            if sliced is None:
                continue
            raw, _ = sliced
            try:
                out[name] = json.loads(_normalise_js_literal(raw))
            except json.JSONDecodeError as e:
                log.debug("openrent: failed to parse %s: %s", name, e)
    return out


# --- Scraper -------------------------------------------------------------

# Feature-key → list of OpenRent array names whose elements are 1/0 / truthy.
_PROPERTY_TYPE_MAP: dict[int, str] = {
    1: "House",
    2: "Flat",
    3: "Room",
    4: "Studio",
    5: "Bungalow",
    6: "Other",
}


_BOOL_FEATURE_ARRAYS: dict[str, list[str]] = {
    "garden":         ["gardens"],
    "outdoor_space":  ["gardens"],
    "parking":        ["parkings"],
    "pets":           ["pets"],
    "bills_included": ["bills"],
    "fireplace":      ["fireplaces"],
    "video_viewing":  ["hasVideo", "videoViewingsAccepted"],
    "studio":         ["isstudio"],
    "shared":         ["isshared"],
    "students":       ["students"],
    "families":       ["families"],
}


class OpenRentScraper(BaseScraper):
    name = "openrent"

    def __init__(self, *args, detail_fetch_limit: int = 25, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.detail_fetch_limit = detail_fetch_limit

    def scrape(self, location: str, max_price: int, min_beds: int, max_beds: int,
               limit: int) -> Iterator[Listing]:
        params = {
            "term": location,
            "prices_min": 0,
            "prices_max": max_price,
            "bedrooms_min": min_beds,
            "bedrooms_max": max_beds,
            "isLive": "true",
        }
        url = f"{BASE}/properties-to-rent/{location.lower()}?{urlencode(params)}"
        log.info("openrent search: %s", url)

        with self._client() as client:
            try:
                r = self._get(client, url)
            except BlockedError as e:
                log.warning("openrent blocked: %s", e)
                return
            arrays = parse_js_arrays(r.text)
            ids: list[Any] = arrays.get("PROPERTYIDS") or []
            if not ids:
                log.warning("openrent: PROPERTYIDS not found (keys=%s)",
                            sorted(arrays.keys())[:20])
                return

            # OpenRent's URL params don't always filter server-side
            # (see `clientSideFilteringNeeded` var). Filter here.
            # Also reject shared-room listings: we want whole-property rentals
            # so that `price` is total monthly rent, not per-tenant.
            prices_arr = arrays.get("prices") or []
            bedrooms_arr = arrays.get("bedrooms") or []
            isshared_arr = arrays.get("isshared") or []
            ptype_arr = arrays.get("propertyTypes") or []
            qualifying: list[int] = []
            n_shared_skipped = 0
            for i in range(len(ids)):
                p = _coerce_int(_at(prices_arr, i))
                b = _coerce_int(_at(bedrooms_arr, i))
                if p is None or b is None:
                    continue
                if p > max_price:
                    continue
                if b < min_beds or b > max_beds:
                    continue
                # Whole-property only: skip shared flats / shared houses / rooms.
                if _truthy(_at(isshared_arr, i)) or _coerce_int(_at(ptype_arr, i)) == 3:
                    n_shared_skipped += 1
                    continue
                qualifying.append(i)
                if len(qualifying) >= limit:
                    break

            log.info("openrent: %d/%d match filters (skipped %d shared/room listings)",
                     len(qualifying), len(ids), n_shared_skipped)

            n_details = min(self.detail_fetch_limit, len(qualifying))

            today = date.today()
            for n, i in enumerate(qualifying):
                pid = str(ids[i])
                price = _coerce_int(_at(arrays.get("prices"), i))
                beds = _coerce_int(_at(arrays.get("bedrooms"), i))
                baths = _coerce_int(_at(arrays.get("bathrooms"), i))
                lat = _at(arrays.get("PROPERTYLISTLATITUDES"), i)
                lon = _at(arrays.get("PROPERTYLISTLONGITUDES"), i)
                avail_days = _coerce_int(_at(arrays.get("availableFrom"), i))
                furnished_v = _at(arrays.get("furnished"), i)
                unfurnished_v = _at(arrays.get("unfurnished"), i)
                property_type_v = _at(arrays.get("propertyTypes"), i)
                hours_live = _at(arrays.get("hoursLive"), i)
                min_tenancy = _coerce_int(_at(arrays.get("minimumTenancy"), i))

                # Feature flags from array data
                features: dict[str, bool] = {}
                for feat, arr_names in _BOOL_FEATURE_ARRAYS.items():
                    val = False
                    for an in arr_names:
                        if _truthy(_at(arrays.get(an), i)):
                            val = True
                            break
                    features[feat] = val
                features["furnished"] = _truthy(furnished_v)
                features["unfurnished"] = _truthy(unfurnished_v)

                # Available-from is days-offset from today; clamp negatives to today.
                available_from: str | None = None
                if avail_days is not None:
                    available_from = (today + timedelta(days=max(0, avail_days))).isoformat()

                title: str | None = None
                description = ""
                listing_url = f"{BASE}/{pid}"

                if n < n_details:
                    try:
                        detail = self._get(client, listing_url)
                        title, description = _extract_title_and_description(detail.text)
                        # Merge description-driven features (living/dining/etc.)
                        text_feats = extract_features(title or "", description)
                        for k, v in text_feats.items():
                            features[k] = features.get(k) or v
                        self._sleep()
                    except Exception as e:
                        log.debug("openrent: detail fetch failed for %s: %s", pid, e)

                if not title:
                    title = _fallback_title(beds, property_type_v)

                yield Listing(
                    id=f"openrent:{pid}",
                    source=self.name,
                    source_id=pid,
                    url=listing_url,
                    title=title,
                    description=description,
                    price_pcm=price,
                    bedrooms=beds,
                    bathrooms=baths,
                    property_type=_property_type_label(property_type_v),
                    furnished=_furnished_label(furnished_v, unfurnished_v),
                    available_from=available_from,
                    lat=float(lat) if isinstance(lat, (int, float)) else None,
                    lon=float(lon) if isinstance(lon, (int, float)) else None,
                    postcode=None,
                    image_url=None,
                    last_updated=(
                        f"{hours_live}h ago" if isinstance(hours_live, (int, float)) else None
                    ),
                    features=features,
                )


# --- helpers -------------------------------------------------------------

def _at(arr, i):
    if arr is None:
        return None
    if isinstance(arr, list) and 0 <= i < len(arr):
        return arr[i]
    return None


def _coerce_int(v) -> int | None:
    try:
        if isinstance(v, bool):
            return int(v)
        return int(v)
    except (TypeError, ValueError):
        return None


def _truthy(v) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    if isinstance(v, str):
        return v.strip().lower() in {"1", "true", "yes"}
    return False


def _furnished_label(furn, unfurn) -> str | None:
    f, u = _truthy(furn), _truthy(unfurn)
    if f and u:
        return "Furnished or unfurnished"
    if f:
        return "Furnished"
    if u:
        return "Unfurnished"
    return None


def _fallback_title(beds: int | None, ptype) -> str:
    bed_part = f"{beds}-bed" if beds else "Property"
    label = _property_type_label(ptype)
    if label:
        return f"{bed_part} {label}"
    return bed_part


def _property_type_label(v) -> str | None:
    code = _coerce_int(v)
    if code is None:
        return None
    return _PROPERTY_TYPE_MAP.get(code, f"Type {code}")


# Detail-page extractors — OpenRent's templates are stable around these classes.
_TITLE_SELECTORS = [
    ("h1", {"class_": "property-title"}),
    ("h1", {"class_": "listing-title"}),
    ("h1", {}),
]
_DESC_SELECTORS = [
    ("div", {"class_": "description"}),
    ("div", {"id": "description"}),
    ("section", {"class_": "description"}),
]


def _extract_title_and_description(html: str) -> tuple[str, str]:
    soup = BeautifulSoup(html, "lxml")
    title = ""
    for tag, kw in _TITLE_SELECTORS:
        el = soup.find(tag, **kw) if kw else soup.find(tag)
        if el and el.get_text(strip=True):
            title = el.get_text(" ", strip=True)
            break
    desc = ""
    for tag, kw in _DESC_SELECTORS:
        el = soup.find(tag, **kw) if kw else soup.find(tag)
        if el and el.get_text(strip=True):
            desc = el.get_text(" ", strip=True)
            break
    if not desc:
        meta = soup.find("meta", attrs={"name": "description"})
        if meta and meta.get("content"):
            desc = meta["content"]
    return title, desc
