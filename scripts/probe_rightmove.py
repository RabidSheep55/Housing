"""Probe one cached Rightmove property page.

Rightmove pages embed a JSON blob at `window.__PAGE_MODEL`. The `data` field
is itself a JSON string of a *dehydrated* array: every value lives in the
array, and dict-value integers are references into the array (booleans,
nulls, numbers all get hoisted into entries).

We resolve one ref-chain at a time (with memoisation) rather than walking
the whole tree, so cycles can't blow up.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

PAGE = Path(__file__).resolve().parents[1] / (
    "data/page_cache/rightmove/properties-171730163-77cc272c.html"
)


def load_table(html: str) -> list:
    m = re.search(r"window\.__PAGE_MODEL\s*=\s*(\{.*?\});", html, re.DOTALL)
    if not m:
        raise SystemExit("PAGE_MODEL not found")
    outer = json.loads(m.group(1))
    return json.loads(outer["data"])


class Resolver:
    """Lazy ref resolver with memoisation + cycle detection."""

    def __init__(self, table: list) -> None:
        self.table = table
        self._cache: dict[int, object] = {}
        self._stack: set[int] = set()

    def deref(self, value, depth: int = 0):
        if depth > 30:
            return None
        if isinstance(value, int) and 0 <= value < len(self.table):
            if value in self._stack:
                return None  # cycle
            if value in self._cache:
                return self._cache[value]
            self._stack.add(value)
            try:
                result = self.deref(self.table[value], depth + 1)
            finally:
                self._stack.discard(value)
            self._cache[value] = result
            return result
        if isinstance(value, dict):
            return {k: self.deref(v, depth + 1) for k, v in value.items()}
        if isinstance(value, list):
            return [self.deref(v, depth + 1) for v in value]
        return value


def main() -> None:
    html = PAGE.read_text(encoding="utf-8")
    table = load_table(html)
    r = Resolver(table)
    root = r.deref(table[0])
    pd = root["propertyData"]

    def show(label, val, n=300):
        s = json.dumps(val, default=str)
        if len(s) > n:
            s = s[:n] + "..."
        print(f"{label}: {s}")

    print("KEYS:", list(pd.keys()))
    show("id", pd.get("id"))
    show("bedrooms", pd.get("bedrooms"))
    show("bathrooms", pd.get("bathrooms"))
    show("propertySubType", pd.get("propertySubType"))
    show("channel", pd.get("channel"))
    show("status", pd.get("status"))
    show("address", pd.get("address"))
    show("location", pd.get("location"))
    show("prices", pd.get("prices"))
    show("lettings", pd.get("lettings"))
    show("sizings", pd.get("sizings"))
    show("keyFeatures", pd.get("keyFeatures"))
    show("tags", pd.get("tags"))
    show("text", pd.get("text"), n=400)
    show("nearestStations", (pd.get("nearestStations") or [])[:2], n=400)
    images = pd.get("images") or []
    print(f"images: {len(images)} total")
    show("first image", images[0] if images else None)
    show("propertyUrls", pd.get("propertyUrls"))
    show("misInfo", pd.get("misInfo"))
    show("livingCosts", pd.get("livingCosts"))


if __name__ == "__main__":
    main()
