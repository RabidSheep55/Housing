"""Inspect what OpenRent's search page actually contains.

We fetch a single search page, dump:
  - status / size / headers we care about
  - all `var FOO = ...` names found
  - sample of a few key arrays / objects

Output is written next to the script so it can be diffed across runs.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from housing.scrapers.openrent import parse_js_arrays  # noqa: E402

URL = ("https://www.openrent.co.uk/properties-to-rent/london"
       "?term=London&prices_min=0&prices_max=2800"
       "&bedrooms_min=1&bedrooms_max=3&isLive=true")

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36")


def main() -> None:
    out_dir = ROOT / "data" / "probe"
    out_dir.mkdir(parents=True, exist_ok=True)
    html_path = out_dir / "openrent_search.html"

    with httpx.Client(headers={
        "User-Agent": UA,
        "Accept-Language": "en-GB,en;q=0.9",
        "Accept": "text/html,application/xhtml+xml",
    }, timeout=30.0, follow_redirects=True) as client:
        r = client.get(URL)
        print(f"status={r.status_code} bytes={len(r.text)} content-type={r.headers.get('content-type')}")
        html_path.write_text(r.text, encoding="utf-8")
        print(f"saved → {html_path}")

    html = html_path.read_text(encoding="utf-8")

    # 1. List every `var NAME` declared
    var_names = sorted(set(re.findall(r"\bvar\s+([A-Za-z_][A-Za-z0-9_]*)\s*=", html)))
    print(f"\n{len(var_names)} var declarations:")
    for n in var_names:
        print(f"  {n}")

    # 2. Try our parser
    print("\n--- parse_js_arrays output ---")
    arrays = parse_js_arrays(html)
    print(f"parsed {len(arrays)} arrays/objects")
    for name in sorted(arrays):
        v = arrays[name]
        if isinstance(v, list):
            print(f"  {name}: list[{len(v)}]  sample={v[:3]}")
        elif isinstance(v, dict):
            print(f"  {name}: dict[{len(v)}]  keys={list(v)[:5]}")
        else:
            print(f"  {name}: {type(v).__name__}  {str(v)[:80]}")

    # 3. Look for common candidates by string match in raw HTML
    candidates = ["PROPERTYIDS", "PROPERTYBYID", "PROPERTYLISTLATITUDES",
                  "PROPERTYLISTLONGITUDES", "prices", "bedrooms",
                  "bathrooms", "titles", "furnished", "availableFrom",
                  "images", "hoursLive"]
    print("\n--- raw HTML occurrence counts ---")
    for c in candidates:
        print(f"  {c}: {html.count(c)}")

    # 4. Save raw arrays to JSON for inspection
    arrays_serialisable = {k: v for k, v in arrays.items()
                           if isinstance(v, (list, dict))}
    (out_dir / "openrent_arrays.json").write_text(
        json.dumps(arrays_serialisable, indent=2)[:400_000], encoding="utf-8")


if __name__ == "__main__":
    main()
