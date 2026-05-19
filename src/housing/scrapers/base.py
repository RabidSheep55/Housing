from __future__ import annotations

import logging
import time
from typing import Iterator

import httpx
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type

from housing.db.store import Listing

log = logging.getLogger(__name__)


class ScraperError(Exception):
    pass


class BlockedError(ScraperError):
    """Raised when a source returns 403/429 or similar anti-bot response."""


class BaseScraper:
    name: str = "base"

    def __init__(self, user_agent: str, delay_seconds: float = 2.5, max_pages: int = 8) -> None:
        self.user_agent = user_agent
        self.delay = delay_seconds
        self.max_pages = max_pages

    def _client(self) -> httpx.Client:
        headers = {
            "User-Agent": self.user_agent,
            "Accept-Language": "en-GB,en;q=0.9",
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        }
        return httpx.Client(headers=headers, timeout=30.0, follow_redirects=True)

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=2, min=2, max=30),
        retry=retry_if_exception_type(httpx.HTTPError),
        reraise=True,
    )
    def _get(self, client: httpx.Client, url: str, **kwargs) -> httpx.Response:
        r = client.get(url, **kwargs)
        if r.status_code in (403, 429):
            raise BlockedError(f"{self.name} returned {r.status_code} for {url}")
        r.raise_for_status()
        return r

    def scrape(self, location: str, max_price: int, min_beds: int, max_beds: int,
               limit: int) -> Iterator[Listing]:
        raise NotImplementedError

    def _sleep(self) -> None:
        time.sleep(self.delay)
