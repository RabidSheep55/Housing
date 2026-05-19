"""Housing aggregator CLI.

Usage examples:

    python -m housing.cli init           # create empty DB
    python -m housing.cli scrape         # scrape all configured sources
    python -m housing.cli enrich         # nearest tube + zone + travel times
    python -m housing.cli run            # scrape + enrich in one go
    python -m housing.cli ui             # launch Streamlit UI
"""
from __future__ import annotations

import logging
import time
from pathlib import Path

import httpx
import typer
import yaml
from rich.console import Console
from rich.progress import Progress

from housing import page_cache
from housing.db import store
from housing.enrichment import tube, travel
from housing.scrapers import rightmove as rightmove_mod
from housing.scrapers.openrent import OpenRentScraper
from housing.scrapers.rightmove import RightmoveScraper
from housing.scrapers.zoopla import ZooplaScraper

app = typer.Typer(add_completion=False, no_args_is_help=True)
console = Console()
log = logging.getLogger("housing")

# Config search order: prefer local/personal copy, then the legacy committed
# `config.yaml`, then the sanitised example. Lets you keep a private
# `config.local.yaml` while sharing `config.example.yaml` on GitHub.
ROOT = Path(__file__).resolve().parents[2]
CONFIG_CANDIDATES: list[Path] = [
    ROOT / "config.local.yaml",
    ROOT / "config.yaml",
    ROOT / "config.example.yaml",
]


def _resolve_config_path(candidates: list[Path] = CONFIG_CANDIDATES) -> Path:
    for p in candidates:
        if p.exists():
            return p
    raise FileNotFoundError(
        "No config file found. Expected one of: "
        + ", ".join(str(c.name) for c in candidates)
    )


CONFIG = _resolve_config_path()


def _load_config(path: Path | None = None) -> dict:
    p = path or _resolve_config_path()
    with p.open(encoding="utf-8") as f:
        return yaml.safe_load(f)


SCRAPERS = {
    "rightmove": (RightmoveScraper, "rightmove_location_id"),
    "zoopla":    (ZooplaScraper, "zoopla_location"),
    "openrent":  (OpenRentScraper, "openrent_location"),
}


@app.command()
def init() -> None:
    """Create the SQLite database with the current schema."""
    store.init_db()
    console.print(f"[green]DB ready at {store.DB_PATH}[/green]")


@app.command()
def scrape(
    sources: list[str] = typer.Option(None, "--source", "-s",
                                      help="Source(s) to scrape (rightmove|zoopla|openrent). Defaults to all."),
) -> None:
    """Scrape configured sources into the local DB."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = _load_config()
    store.init_db()
    s = cfg["search"]
    sc = cfg["scraping"]
    areas = cfg["areas"]

    targets = sources or list(SCRAPERS.keys())
    for source in targets:
        if source not in SCRAPERS:
            console.print(f"[red]Unknown source: {source}[/red]")
            continue
        cls, area_key = SCRAPERS[source]
        location = areas.get(area_key)
        if not location:
            console.print(f"[yellow]Skipping {source}: no {area_key} configured[/yellow]")
            continue
        scraper = cls(user_agent=sc["user_agent"],
                      delay_seconds=sc["request_delay_seconds"],
                      max_pages=sc["max_pages"])
        console.print(f"[cyan]Scraping {source} for '{location}'…[/cyan]")
        listings = list(scraper.scrape(
            location=location,
            max_price=s["max_price_pcm"],
            min_beds=s["min_bedrooms"],
            max_beds=s["max_bedrooms"],
            limit=s["per_source_limit"],
        ))
        n = store.upsert_listings(listings)
        console.print(f"  [green]{source}: {n} listings saved[/green]")


@app.command()
def enrich() -> None:
    """Compute nearest tube, zone, and commute times for all listings."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = _load_config()
    s = cfg["search"]
    osrm_base = cfg["osrm"]["base_url"]
    osrm_urls = {
        "walking": (cfg["osrm"].get("walking_url") or "").rstrip("/"),
        "cycling": (cfg["osrm"].get("cycling_url") or "").rstrip("/"),
    }
    speeds = {
        "walking": float(cfg["osrm"].get("walking_speed_kmh", 4.8)),
        "cycling": float(cfg["osrm"].get("cycling_speed_kmh", 17.0)),
    }
    for mode_, url_ in osrm_urls.items():
        if url_:
            console.print(f"[cyan]Using self-hosted OSRM for {mode_}: {url_}[/cyan]")
    tfl_base = cfg["tfl"]["base_url"]
    tfl_key = cfg["tfl"].get("app_key", "") or ""

    # Ensure the schema includes the second-nearest columns on older DBs.
    store.init_db()

    console.print("[cyan]Loading tube stations…[/cyan]")
    stations = tube.ensure_stations(app_key=tfl_key)
    console.print(f"  loaded {len(stations)} stations")

    with store.connect() as conn:
        rows = conn.execute(
            "SELECT id, lat, lon FROM listings WHERE lat IS NOT NULL AND lon IS NOT NULL"
        ).fetchall()

    console.print(f"[cyan]Tagging nearest two stations / zones for {len(rows)} listings…[/cyan]")
    for r in rows:
        top = tube.nearest_stations(r["lat"], r["lon"], stations, n=2)
        first_station, first_dist = top[0]
        meta: dict[str, object] = {
            "nearest_station": first_station.name,
            "nearest_station_walk_min": round(
                tube.walking_minutes_from_metres(first_dist), 1
            ),
            "tube_zone": first_station.zone,
            "nearest_station_2": None,
            "nearest_station_2_walk_min": None,
            "tube_zone_2": None,
        }
        if len(top) > 1:
            second_station, second_dist = top[1]
            meta["nearest_station_2"] = second_station.name
            meta["nearest_station_2_walk_min"] = round(
                tube.walking_minutes_from_metres(second_dist), 1
            )
            meta["tube_zone_2"] = second_station.zone
        store.update_listing_meta(r["id"], **meta)

    # Optional: drop listings outside max_tube_zone
    max_zone = s.get("max_tube_zone")
    if max_zone:
        with store.connect() as conn:
            cur = conn.execute("SELECT COUNT(*) FROM listings WHERE tube_zone > ?", (max_zone,))
            n_out = cur.fetchone()[0]
        console.print(f"  {n_out} listings outside zone {max_zone} (kept; filter in UI)")

    destinations = [
        travel.Destination(**d)
        for d in travel.normalize_destinations(cfg["destinations"])
    ]
    modes: list[travel.Mode] = ["walking", "cycling", "tube"]

    # Prune commute_times rows pointing at destinations no longer in config.
    keep_labels = [d.label for d in destinations]
    with store.connect() as conn:
        placeholders = ",".join("?" * len(keep_labels)) or "''"
        cur = conn.execute(
            f"DELETE FROM commute_times WHERE destination NOT IN ({placeholders})",
            keep_labels,
        )
        if cur.rowcount:
            console.print(f"  pruned {cur.rowcount} stale commute_times rows")

    console.print(f"[cyan]Computing commute times for {len(destinations)} destinations × {len(modes)} modes…[/cyan]")
    with httpx.Client(headers={"User-Agent": cfg["scraping"]["user_agent"]}) as client, Progress() as prog:
        for dest in destinations:
            for mode in modes:
                missing = store.listings_missing_commute(dest.label, mode)
                if not missing:
                    continue
                task = prog.add_task(f"{dest.label} ({mode})", total=len(missing))
                for row in missing:
                    try:
                        res = travel.compute_journey(
                            mode=mode,
                            dest=dest,
                            from_lat=row["lat"],
                            from_lon=row["lon"],
                            osrm_base=osrm_base,
                            tfl_base=tfl_base,
                            tfl_app_key=tfl_key,
                            speeds=speeds,
                            osrm_urls=osrm_urls,
                            client=client,
                        )
                        store.upsert_commute(row["id"], dest.label, mode,
                                             res.duration_min, res.distance_m)
                    except Exception as e:
                        log.warning("commute %s/%s failed for %s: %s",
                                    dest.label, mode, row["id"], e)
                    prog.advance(task)


@app.command()
def run() -> None:
    """Scrape all sources then run enrichment."""
    scrape()
    enrich()


def _add_one_rightmove(url: str, *, user_agent: str | None,
                       force_refresh: bool) -> tuple[bool, str]:
    """Fetch + parse + upsert a single Rightmove URL.
    Returns (ok, message). Never raises — callers can keep iterating."""
    try:
        cached = rightmove_mod.fetch_property_html(
            url, user_agent=user_agent, force_refresh=force_refresh,
        )
    except httpx.HTTPStatusError as e:
        return False, (
            f"{e.response.status_code} {e.response.reason_phrase}"
        )
    except (httpx.HTTPError, Exception) as e:  # noqa: BLE001
        return False, f"fetch error: {e}"
    listing = rightmove_mod.parse_property_html(cached.html, url)
    if listing is None:
        return False, f"parser returned None (html at {cached.path})"
    store.upsert_listings([listing])
    cache_state = "hit" if cached.from_cache else "fetched"
    return True, f"saved {listing.id}  ({cache_state})"


def _read_url_file(path: Path) -> list[str]:
    """One URL per line. Blank lines and '#' comments are ignored."""
    urls: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        urls.append(line)
    return urls


@app.command()
def add(
    url: str = typer.Argument(None, help="Listing URL to add (use --file for a batch)."),
    file: Path = typer.Option(None, "--file", "-f", exists=True, dir_okay=False,
                              help="Path to a .txt file with one listing URL per line. "
                                   "Blank lines and '#' comments are ignored."),
    force_refresh: bool = typer.Option(False, "--force-refresh",
                                       help="Re-fetch even if the page is cached."),
) -> None:
    """Add one or many listings to the DB by URL.

    Fetches each page (caching it under `data/page_cache/`) and runs the
    appropriate source-specific parser. Currently supports Rightmove
    property pages. In batch mode, errors per-URL are logged and the run
    continues so one bad listing doesn't stop the rest.
    """
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not url and not file:
        console.print("[red]Pass either a URL or --file <path>[/red]")
        raise typer.Exit(code=2)
    if url and file:
        console.print("[red]Pass either a URL or --file, not both[/red]")
        raise typer.Exit(code=2)

    cfg = _load_config()
    ua = cfg.get("scraping", {}).get("user_agent")
    delay = float(cfg.get("scraping", {}).get("request_delay_seconds", 2.5))

    urls = _read_url_file(file) if file else [url]
    if not urls:
        console.print(f"[yellow]{file}: no URLs found[/yellow]")
        raise typer.Exit(code=2)

    store.init_db()
    ok = fail = 0
    for i, u in enumerate(urls, start=1):
        if not rightmove_mod.is_rightmove_url(u):
            fail += 1
            console.print(f"[{i}/{len(urls)}] [red]skip[/red] {u} (unsupported)")
            continue
        pid = rightmove_mod.property_id_from_url(u)
        prefix = f"[{i}/{len(urls)}] rightmove:{pid}"
        success, msg = _add_one_rightmove(u, user_agent=ua,
                                          force_refresh=force_refresh)
        if success:
            ok += 1
            console.print(f"{prefix} [green]✓[/green] {msg}")
        else:
            fail += 1
            console.print(f"{prefix} [red]✗[/red] {msg}")
        # Polite delay between *network* fetches only (cache hits skip it).
        if i < len(urls) and (force_refresh or "fetched" in (msg or "")):
            time.sleep(delay)

    console.print(f"\n[bold]Done.[/bold]  saved=[green]{ok}[/green]  "
                  f"failed=[red]{fail}[/red]  ({len(urls)} URLs)")
    if fail and not ok:
        raise typer.Exit(code=2)


@app.command("cache-clear")
def cache_clear(
    source: str = typer.Option(None, "--source", "-s",
                               help="Only clear one source (rightmove|zoopla|openrent)."),
) -> None:
    """Wipe the page cache (or one source's subdir)."""
    n = page_cache.clear(source)
    where = source or "all sources"
    console.print(f"[green]cleared {n} cached pages ({where})[/green]")


@app.command()
def ui() -> None:
    """Launch the Streamlit filter UI."""
    import subprocess
    app_path = Path(__file__).parent / "ui" / "app.py"
    subprocess.run(["streamlit", "run", str(app_path)], check=False)


if __name__ == "__main__":
    app()
