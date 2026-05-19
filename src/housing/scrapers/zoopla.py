"""Zoopla scraper.

Zoopla is a Next.js app — listings are embedded in <script id="__NEXT_DATA__">.
We walk that JSON looking for listing arrays. Note: Zoopla is behind Cloudflare
and frequently returns 403 to unauthenticated clients; consider running through
a residential proxy if you see repeated blocks.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Iterator
from urllib.parse import urlencode

from bs4 import BeautifulSoup

from housing.db.store import Listing
from housing.enrichment.features import extract_features
from housing.scrapers.base import BaseScraper, BlockedError

log = logging.getLogger(__name__)
BASE = "https://www.zoopla.co.uk"


class ZooplaScraper(BaseScraper):
    name = "zoopla"

    def scrape(self, location: str, max_price: int, min_beds: int, max_beds: int,
               limit: int) -> Iterator[Listing]:
        emitted = 0
        with self._client() as client:
            for page in range(1, self.max_pages + 1):
                if emitted >= limit:
                    return
                params = {
                    "price_frequency": "per_month",
                    "price_max": max_price,
                    "beds_min": min_beds,
                    "beds_max": max_beds,
                    "page_size": 25,
                    "pn": page,
                    "view_type": "list",
                }
                url = f"{BASE}/to-rent/property/{location}/?{urlencode(params)}"
                log.info("zoopla page %d: %s", page, url)
                try:
                    r = self._get(client, url)
                except BlockedError as e:
                    log.warning("zoopla blocked: %s", e)
                    return

                soup = BeautifulSoup(r.text, "lxml")
                tag = soup.find("script", id="__NEXT_DATA__")
                if not tag or not tag.string:
                    log.warning("zoopla: no __NEXT_DATA__ on page %d", page)
                    return
                try:
                    data = json.loads(tag.string)
                except json.JSONDecodeError:
                    log.warning("zoopla: bad JSON")
                    return

                listings_data = _find_listings(data)
                if not listings_data:
                    log.info("zoopla: no listings found on page %d", page)
                    return

                page_count = 0
                for raw in listings_data:
                    listing = self._parse(raw)
                    if listing is None:
                        continue
                    yield listing
                    emitted += 1
                    page_count += 1
                    if emitted >= limit:
                        return
                if page_count == 0:
                    return
                self._sleep()

    def _parse(self, p: dict[str, Any]) -> Listing | None:
        pid = str(p.get("listingId") or p.get("id") or "")
        if not pid:
            return None

        price_pcm = _coerce_price_pcm(p)

        addr = p.get("address") or p.get("displayAddress") or ""
        title = p.get("title") or p.get("propertyType") or "Property"
        desc = (p.get("description") or p.get("summaryDescription")
                or p.get("summary") or "")

        bedrooms = p.get("numBedrooms") or p.get("bedrooms")
        bathrooms = p.get("numBathrooms") or p.get("bathrooms")

        lat = lon = None
        loc = p.get("location") or p.get("point") or {}
        if isinstance(loc, dict):
            coords = loc.get("coordinates") or loc
            lat = coords.get("latitude") or coords.get("lat")
            lon = coords.get("longitude") or coords.get("lng") or coords.get("lon")

        path = p.get("listingUris", {}).get("detail") if isinstance(p.get("listingUris"), dict) else None
        path = path or p.get("propertyUrl") or f"/to-rent/details/{pid}/"
        url = path if path.startswith("http") else f"{BASE}{path}"

        features = extract_features(title, desc, addr,
                                    *(p.get("features") or []) if isinstance(p.get("features"), list) else ())

        # Extract main image URL
        image_url: str | None = None
        images = p.get("images") or p.get("propertyImages") or []
        if isinstance(images, list) and len(images) > 0:
            first_img = images[0]
            if isinstance(first_img, dict):
                image_url = first_img.get("url") or first_img.get("src")
            elif isinstance(first_img, str):
                image_url = first_img

        # Extract last updated timestamp
        last_updated: str | None = p.get("updatedOn") or p.get("lastUpdated")

        return Listing(
            id=f"zoopla:{pid}",
            source=self.name,
            source_id=pid,
            url=url,
            title=f"{title} — {addr}".strip(" —"),
            description=desc,
            price_pcm=price_pcm,
            bedrooms=int(bedrooms) if isinstance(bedrooms, (int, float)) else None,
            bathrooms=int(bathrooms) if isinstance(bathrooms, (int, float)) else None,
            property_type=p.get("propertyType"),
            furnished=p.get("furnishedState") or p.get("furnished"),
            available_from=p.get("availableFromDate"),
            lat=lat,
            lon=lon,
            postcode=p.get("outcode") or p.get("postcode"),
            image_url=image_url,
            last_updated=last_updated,
            features=features,
        )


_PRICE_RE = re.compile(r"£\s*([\d,]+)")


def _coerce_price_pcm(p: dict) -> int | None:
    # Zoopla sometimes returns rental price as int pence-per-month, sometimes as a string.
    for key in ("rentalPrice", "priceActual", "price"):
        v = p.get(key)
        if isinstance(v, dict):
            v = v.get("amount") or v.get("perMonth")
        if isinstance(v, (int, float)):
            return int(v)
        if isinstance(v, str):
            m = _PRICE_RE.search(v)
            if m:
                price = int(m.group(1).replace(",", ""))
                if "week" in v.lower() or "pw" in v.lower():
                    price = int(price * 52 / 12)
                return price
    return None


def _find_listings(data: Any) -> list[dict] | None:
    """Walk the Next.js JSON tree looking for arrays of listing dicts."""
    found: list[dict] = []

    def visit(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if k in ("regularListings", "regularListingsFormatted", "listings",
                         "featuredListings") and isinstance(v, list):
                    for it in v:
                        if isinstance(it, dict):
                            found.append(it)
                else:
                    visit(v)
        elif isinstance(node, list):
            for it in node:
                visit(it)

    visit(data)
    seen = set()
    unique = []
    for it in found:
        pid = it.get("listingId") or it.get("id")
        if pid and pid not in seen:
            seen.add(pid)
            unique.append(it)
    return unique or None
