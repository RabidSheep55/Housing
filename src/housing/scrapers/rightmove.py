"""Rightmove scraper.

Rightmove search result pages embed a JSON blob at `window.jsonModel = {...}`
that contains all listings on the page. We parse that rather than the DOM.

Single-property pages embed a different blob at `window.__PAGE_MODEL` — its
`data` is a serialised dehydrated array (every value lives at an index;
dict-value ints are references). `_rehydrate` walks one ref at a time.

NOTE: Rightmove's ToS forbids automated access. Use only for personal research;
keep request volume polite (default 2.5s delay, max 8 pages = ~200 listings).
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Iterator
from urllib.parse import urlencode

from housing import page_cache
from housing.db.store import Listing
from housing.enrichment.features import extract_features
from housing.scrapers.base import BaseScraper, BlockedError

log = logging.getLogger(__name__)

BASE = "https://www.rightmove.co.uk"
SEARCH_PATH = "/property-to-rent/find.html"
JSON_RE = re.compile(r"window\.jsonModel\s*=\s*(\{.*?\});?\s*</script>", re.DOTALL)

# Single-property pages live at /properties/<id>[#anchor]; the URL also accepts
# query params we strip.
PROPERTY_URL_RE = re.compile(
    r"rightmove\.co\.uk/properties/(\d+)", re.IGNORECASE
)


def is_rightmove_url(url: str) -> bool:
    return bool(PROPERTY_URL_RE.search(url))


def property_id_from_url(url: str) -> str | None:
    m = PROPERTY_URL_RE.search(url)
    return m.group(1) if m else None


def fetch_property_html(url: str, *, force_refresh: bool = False,
                        user_agent: str | None = None) -> page_cache.CachedPage:
    """Fetch a single property's HTML, caching it on disk."""
    import httpx
    headers = {}
    if user_agent:
        headers["User-Agent"] = user_agent
        headers["Accept-Language"] = "en-GB,en;q=0.9"
    client = httpx.Client(timeout=30.0, follow_redirects=True,
                          headers=headers or None)
    try:
        return page_cache.fetch(url, source="rightmove",
                                client=client, force_refresh=force_refresh)
    finally:
        client.close()


_PAGE_MODEL_RE = re.compile(r"window\.__PAGE_MODEL\s*=\s*(\{.*?\});",
                            re.DOTALL)


def _rehydrate(table: list, root_index: int = 0,
               max_depth: int = 30) -> Any:
    """Rebuild Rightmove's dehydrated PAGE_MODEL into a plain nested dict.

    Each dict-value / list-element that's an int is treated as a one-step
    reference into `table`; the referenced value is then walked normally.
    Memoised by index so cycles can't loop forever.
    """
    cache: dict[int, Any] = {}
    stack: set[int] = set()

    def walk(node: Any, depth: int) -> Any:
        if depth > max_depth:
            return None
        if isinstance(node, dict):
            return {k: walk_ref(v, depth + 1) for k, v in node.items()}
        if isinstance(node, list):
            return [walk_ref(v, depth + 1) for v in node]
        return node

    def walk_ref(v: Any, depth: int) -> Any:
        # Only ints inside containers act as refs; primitive ints inside
        # already-resolved cells are returned as-is by `walk`.
        if isinstance(v, int) and not isinstance(v, bool) and 0 <= v < len(table):
            if v in cache:
                return cache[v]
            if v in stack:
                return None
            stack.add(v)
            try:
                resolved = walk(table[v], depth + 1)
            finally:
                stack.discard(v)
            cache[v] = resolved
            return resolved
        return v

    return walk(table[root_index], 0)


def _load_page_model(html: str) -> dict | None:
    m = _PAGE_MODEL_RE.search(html)
    if not m:
        return None
    try:
        outer = json.loads(m.group(1))
        table = json.loads(outer["data"])
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        log.warning("rightmove: PAGE_MODEL parse error: %s", e)
        return None
    if not isinstance(table, list) or not table:
        return None
    return _rehydrate(table)


_PRICE_RE = re.compile(r"£\s*([\d,]+)")


def _coerce_price_pcm(prices: dict | None) -> int | None:
    """Rightmove gives `primaryPrice` like '£4,498 pcm' (or sometimes pw)."""
    if not prices:
        return None
    raw = prices.get("primaryPrice") or prices.get("secondaryPrice") or ""
    if not isinstance(raw, str):
        return None
    m = _PRICE_RE.search(raw)
    if not m:
        return None
    val = int(m.group(1).replace(",", ""))
    lower = raw.lower()
    if "pw" in lower or "per week" in lower:
        val = int(val * 52 / 12)
    return val


_POSTCODE_RE = re.compile(
    r"\b([A-Z]{1,2}\d[A-Z\d]?\s*\d?[A-Z]{0,2})\b", re.IGNORECASE,
)


def _strip_html(s: str) -> str:
    return re.sub(r"<[^>]+>", " ", s or "").replace("\xa0", " ").strip()


def parse_property_html(html: str, url: str) -> Listing | None:
    """Parse a single Rightmove property page into a Listing."""
    pid = property_id_from_url(url)
    if not pid:
        log.warning("rightmove parse: no pid in url=%s", url)
        return None

    root = _load_page_model(html)
    if not root or not isinstance(root, dict):
        log.warning("rightmove parse: PAGE_MODEL missing for pid=%s", pid)
        return None
    pd = root.get("propertyData") or {}
    if not pd:
        log.warning("rightmove parse: no propertyData for pid=%s", pid)
        return None

    addr = pd.get("address") or {}
    loc = pd.get("location") or {}
    text = pd.get("text") or {}
    prices = pd.get("prices") or {}
    lettings = pd.get("lettings") or {}
    images = pd.get("images") or []
    key_features = pd.get("keyFeatures") or []
    sub_type = pd.get("propertySubType")

    display_address = addr.get("displayAddress") or ""
    outcode = (addr.get("outcode") or "").strip()
    incode = (addr.get("incode") or "").strip()
    postcode = f"{outcode} {incode}".strip() or None
    if not postcode:
        m = _POSTCODE_RE.search(display_address.upper())
        if m:
            postcode = m.group(1).strip()

    title_parts = []
    beds = pd.get("bedrooms")
    if isinstance(beds, int) and beds > 0:
        title_parts.append(f"{beds} Bed")
    if sub_type:
        title_parts.append(str(sub_type))
    title = " ".join(title_parts) or "Property"
    if display_address:
        title = f"{title} — {display_address}"

    description_html = text.get("description") or ""
    description = _strip_html(description_html)

    lat = loc.get("latitude")
    lon = loc.get("longitude")
    # Some `location.zoomLevel` keys end up holding the SEO meta phrase
    # because of dehydration aliasing; lat/lon are always numbers though.
    try:
        lat = float(lat) if lat is not None else None
        lon = float(lon) if lon is not None else None
    except (TypeError, ValueError):
        lat = lon = None

    furnished = lettings.get("furnishType") or None
    available_from = lettings.get("letAvailableDate") or None

    image_url: str | None = None
    if images:
        first = images[0]
        if isinstance(first, dict):
            image_url = first.get("url")

    listing_history = pd.get("listingHistory") or {}
    last_updated = (
        listing_history.get("listingUpdateReason")
        or listing_history.get("listingUpdateDate")
    )

    features = extract_features(title, description, *key_features)
    # Trust Rightmove's "furnishType" field over text extraction.
    if isinstance(furnished, str):
        f_lower = furnished.lower()
        features["furnished"] = "unfurnished" not in f_lower
        features["unfurnished"] = "unfurnished" in f_lower

    log.info("rightmove parse: pid=%s £%s %s beds=%s baths=%s",
             pid, prices.get("primaryPrice"), sub_type, beds, pd.get("bathrooms"))

    return Listing(
        id=f"rightmove:{pid}",
        source="rightmove",
        source_id=str(pid),
        url=url.split("#")[0],
        title=title,
        description=description,
        price_pcm=_coerce_price_pcm(prices),
        bedrooms=int(beds) if isinstance(beds, int) and beds >= 0 else None,
        bathrooms=int(pd["bathrooms"]) if isinstance(pd.get("bathrooms"), int) else None,
        property_type=str(sub_type) if sub_type else None,
        furnished=furnished if isinstance(furnished, str) else None,
        available_from=str(available_from) if available_from else None,
        lat=lat,
        lon=lon,
        postcode=postcode,
        image_url=image_url,
        last_updated=str(last_updated) if last_updated else None,
        features=features,
    )


class RightmoveScraper(BaseScraper):
    name = "rightmove"

    def scrape(self, location: str, max_price: int, min_beds: int, max_beds: int,
               limit: int) -> Iterator[Listing]:
        emitted = 0
        with self._client() as client:
            for page in range(self.max_pages):
                if emitted >= limit:
                    return
                index = page * 24
                params = {
                    "locationIdentifier": location,
                    "minBedrooms": min_beds,
                    "maxBedrooms": max_beds,
                    "maxPrice": max_price,
                    "index": index,
                    "sortType": 6,  # newest first
                    "propertyTypes": "",
                    "includeLetAgreed": "false",
                    "mustHave": "",
                    "dontShow": "",
                    "furnishTypes": "",
                    "keywords": "",
                }
                url = f"{BASE}{SEARCH_PATH}?{urlencode(params)}"
                log.info("rightmove page %d: %s", page, url)
                try:
                    r = self._get(client, url)
                except BlockedError as e:
                    log.warning("rightmove blocked: %s", e)
                    return

                m = JSON_RE.search(r.text)
                if not m:
                    log.warning("rightmove: no jsonModel found on page %d", page)
                    return
                try:
                    data = json.loads(m.group(1))
                except json.JSONDecodeError as e:
                    log.warning("rightmove: JSON parse error: %s", e)
                    return

                properties = data.get("properties", [])
                if not properties:
                    return

                for p in properties:
                    listing = self._parse(p)
                    if listing is None:
                        continue
                    yield listing
                    emitted += 1
                    if emitted >= limit:
                        return

                pagination = data.get("pagination", {})
                if pagination.get("next") is None and index + 24 >= pagination.get("total", 0):
                    return
                self._sleep()

    def _parse(self, p: dict) -> Listing | None:
        try:
            pid = str(p["id"])
        except KeyError:
            return None

        price_obj = p.get("price") or {}
        # Rightmove gives price as "£X per month" / "per week". Convert weekly→monthly.
        amount = price_obj.get("amount")
        frequency = (price_obj.get("frequency") or "").lower()
        price_pcm: int | None = None
        if isinstance(amount, (int, float)):
            if frequency.startswith("week"):
                price_pcm = int(amount * 52 / 12)
            else:
                price_pcm = int(amount)

        loc = p.get("location") or {}
        lat = loc.get("latitude")
        lon = loc.get("longitude")

        summary = p.get("summary") or ""
        display_address = p.get("displayAddress") or ""
        title = p.get("propertyTypeFullDescription") or p.get("propertySubType") or "Property"
        title = f"{title} — {display_address}".strip(" —")

        bedrooms = p.get("bedrooms")
        bathrooms = p.get("bathrooms")
        property_type = p.get("propertySubType")

        url_path = p.get("propertyUrl") or f"/properties/{pid}"
        url = url_path if url_path.startswith("http") else f"{BASE}{url_path}"

        # Extract main image URL (first image from the array)
        image_url: str | None = None
        images = p.get("propertyImages") or []
        if isinstance(images, list) and len(images) > 0:
            # Images typically have 'url' or 'srcUrl' fields
            first_img = images[0]
            if isinstance(first_img, dict):
                image_url = first_img.get("url") or first_img.get("srcUrl")

        # Extract last updated timestamp (e.g., "2024-12-15T10:30:00")
        last_updated: str | None = p.get("listingUpdate") or p.get("lastUpdated")

        features = extract_features(title, summary, display_address)

        return Listing(
            id=f"rightmove:{pid}",
            source=self.name,
            source_id=pid,
            url=url,
            title=title,
            description=summary,
            price_pcm=price_pcm,
            bedrooms=bedrooms,
            bathrooms=bathrooms,
            property_type=property_type,
            furnished=None,
            available_from=None,
            lat=lat,
            lon=lon,
            postcode=_postcode_from(display_address),
            image_url=image_url,
            last_updated=last_updated,
            features=features,
        )


_POSTCODE_RE = re.compile(r"\b([A-Z]{1,2}\d[A-Z\d]?\s*\d?[A-Z]{0,2})\b")


def _postcode_from(s: str) -> str | None:
    m = _POSTCODE_RE.search(s.upper())
    return m.group(1).strip() if m else None
