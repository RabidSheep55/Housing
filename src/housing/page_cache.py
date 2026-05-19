"""Disk cache for fetched HTML pages.

Useful when iterating on a parser: once a URL is fetched, the HTML is saved to
`data/page_cache/<source>/<slug>.html` and reused on subsequent runs so we
don't re-hit the site during debugging. The cache is content-addressed by URL
hash + a human-readable slug for easy file inspection.

Cache files are plain HTML — open them in a browser or `less` to inspect.
"""
from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import httpx

log = logging.getLogger(__name__)

CACHE_ROOT = Path(__file__).resolve().parents[2] / "data" / "page_cache"

_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")


def _slugify(s: str, max_len: int = 80) -> str:
    s = _SLUG_RE.sub("-", s).strip("-")
    return s[:max_len] or "index"


def _path_for(url: str, source: str) -> Path:
    parsed = urlparse(url)
    # Last meaningful path segment(s) + 8-char hash for uniqueness.
    parts = [p for p in parsed.path.split("/") if p]
    slug = _slugify("-".join(parts[-3:])) if parts else "index"
    h = hashlib.sha1(url.encode("utf-8")).hexdigest()[:8]
    return CACHE_ROOT / source / f"{slug}-{h}.html"


@dataclass(frozen=True)
class CachedPage:
    url: str
    html: str
    path: Path
    from_cache: bool


def fetch(url: str, source: str, *,
          client: httpx.Client | None = None,
          force_refresh: bool = False) -> CachedPage:
    """Fetch `url`, returning HTML + path. Uses the disk cache unless
    `force_refresh=True` or no cache exists yet."""
    path = _path_for(url, source)
    if path.exists() and not force_refresh:
        log.info("page_cache hit: %s -> %s", url, path.name)
        return CachedPage(url=url, html=path.read_text(encoding="utf-8"),
                          path=path, from_cache=True)

    log.info("page_cache miss: fetching %s", url)
    owns = client is None
    client = client or httpx.Client(timeout=30.0, follow_redirects=True,
                                    headers={
                                        "User-Agent": "Mozilla/5.0 (Macintosh; "
                                        "Intel Mac OS X 10_15_7) "
                                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                                        "Chrome/124.0 Safari/537.36",
                                        "Accept-Language": "en-GB,en;q=0.9",
                                    })
    try:
        r = client.get(url)
        r.raise_for_status()
        html = r.text
    finally:
        if owns:
            client.close()

    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = f"<!-- fetched {datetime.now(timezone.utc).isoformat()} from {url} -->\n"
    path.write_text(stamp + html, encoding="utf-8")
    log.info("page_cache stored: %s (%d bytes)", path.name, len(html))
    return CachedPage(url=url, html=html, path=path, from_cache=False)


def clear(source: str | None = None) -> int:
    """Remove cached pages (all sources or one). Returns count deleted."""
    target = CACHE_ROOT if source is None else CACHE_ROOT / source
    if not target.exists():
        return 0
    n = 0
    for p in target.rglob("*.html"):
        p.unlink()
        n += 1
    return n
