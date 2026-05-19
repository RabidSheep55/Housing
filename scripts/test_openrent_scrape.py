"""Run OpenRentScraper end-to-end (small N, no DB) and validate output."""
from __future__ import annotations

import json
import sys
from collections import Counter
from dataclasses import asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from housing.scrapers.openrent import OpenRentScraper  # noqa: E402

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36")


def main() -> None:
    scraper = OpenRentScraper(
        user_agent=UA,
        delay_seconds=2.0,
        max_pages=1,
        detail_fetch_limit=3,  # small for the test loop
    )
    listings = list(scraper.scrape(
        location="London",
        max_price=2800,
        min_beds=1,
        max_beds=3,
        limit=12,
    ))

    print(f"got {len(listings)} listings")
    if not listings:
        sys.exit(1)

    counts: dict[str, int] = Counter()
    for l in listings:
        d = asdict(l)
        for k, v in d.items():
            if k == "features":
                continue
            if v is not None and v != "":
                counts[k] += 1
    print("\nfield non-null counts:")
    for k, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        print(f"  {n:3d}/{len(listings)}  {k}")

    print("\nfirst 3 listings (selected fields):")
    for l in listings[:3]:
        print(json.dumps({
            "id": l.id,
            "price_pcm": l.price_pcm,
            "bedrooms": l.bedrooms,
            "bathrooms": l.bathrooms,
            "lat": l.lat,
            "lon": l.lon,
            "available_from": l.available_from,
            "furnished": l.furnished,
            "property_type": l.property_type,
            "title": (l.title or "")[:80],
            "features_true": [k for k, v in l.features.items() if v],
            "url": l.url,
        }, indent=2))

    # Sanity assertions
    assert all(l.lat is not None and l.lon is not None for l in listings), \
        "some listings missing coords"
    assert all(l.price_pcm and l.price_pcm > 0 for l in listings), \
        "some listings missing price"
    assert all(l.bedrooms is not None for l in listings), \
        "some listings missing bedrooms"
    assert all(l.id.startswith("openrent:") for l in listings)
    print("\n✓ all sanity checks passed")


if __name__ == "__main__":
    main()
