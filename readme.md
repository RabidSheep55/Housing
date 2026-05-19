# Housing — London rental aggregator

A local tool that scrapes Rightmove / Zoopla / OpenRent into a SQLite DB,
enriches each listing with nearest tube, zone, and per-mode commute times to
your destinations, and serves a Streamlit map UI on top.

> ⚠️ Rightmove / Zoopla / OpenRent all forbid automated scraping in their
> terms of service. Use only for personal research at low volume.

---

## Setup

```bash
cd ~/Documents/Personal/Housing
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

All commands below assume `PYTHONPATH=src` and an active venv:

```bash
export PYTHONPATH=src
```

Copy the example config into a local override and edit it:

```bash
cp config.example.yaml config.local.yaml
$EDITOR config.local.yaml
```

`config.local.yaml` is gitignored — keep personal labels, addresses and
URLs there. The committed [`config.example.yaml`](config.example.yaml) is
the template. The CLI and UI both look for `config.local.yaml` first,
then fall back to `config.yaml`, then `config.example.yaml`.

---

## CLI

Every command is invoked through `python -m housing.cli <command>`.

```
init         Create the SQLite database with the current schema.
scrape       Scrape configured sources into the local DB.
add          Add a single listing to the DB by URL (currently Rightmove only).
enrich       Compute nearest tube, zone, and commute times for all listings.
run          Scrape all sources then run enrichment.
cache-clear  Wipe the page cache (or one source's subdir).
ui           Launch the Streamlit filter UI.
```

### `init`

Create an empty SQLite database at `data/housing.sqlite` with the current
schema. Idempotent.

```bash
python -m housing.cli init
# DB ready at /…/Housing/data/housing.sqlite
```

### `scrape`

Scrape every configured source (or a subset). Filters (price / beds / location)
come from `config.yaml → search` and `config.yaml → areas`.

```bash
# All sources
python -m housing.cli scrape

# One or two sources only
python -m housing.cli scrape --source rightmove --source openrent
python -m housing.cli scrape -s openrent
```

**Per-source notes**

- **Rightmove** — usually works. Parses `window.jsonModel` from search-results pages.
- **Zoopla** — often 403s from Cloudflare. The scraper logs `zoopla blocked: …`
  and continues silently. Try again later or skip with `-s rightmove -s openrent`.
- **OpenRent** — search returns 6k+ London listings with all data in inline JS
  arrays. We filter by price / beds client-side, drop shared-room listings
  (so prices are always whole-property monthly rent), then fetch the first 25
  detail pages for richer titles + descriptions.

Re-running is safe: `scrape` upserts on `id`, so existing rows are refreshed
rather than duplicated.

### `add <url>` / `add --file <path>`

Fetch one or many listings by URL, cache the page(s) on disk, parse, and
insert into the DB. Currently supports **Rightmove property pages**
(`rightmove.co.uk/properties/<id>`).

```bash
# Single URL
python -m housing.cli add "https://www.rightmove.co.uk/properties/171730163"
# [1/1] rightmove:171730163 ✓ saved rightmove:171730163  (fetched)

# Batch from a .txt file (one URL per line; blank lines and # comments ignored)
python -m housing.cli add --file urls.txt
# [1/12] rightmove:171730163 ✓ saved rightmove:171730163  (fetched)
# [2/12] rightmove:172004421 ✓ saved rightmove:172004421  (fetched)
# [3/12] rightmove:171889008 ✗ 410 Gone
# ...
# Done.  saved=10  failed=2  (12 URLs)

# Force a re-fetch even if the page is cached
python -m housing.cli add <url> --force-refresh
```

In batch mode, errors per-URL are logged and the run continues so one bad
listing doesn't stop the rest. A `scraping.request_delay_seconds` pause
sits between **network** fetches (cache hits skip the delay).

The fetcher writes raw HTML into `data/page_cache/<source>/<slug>-<hash>.html`,
prefixed with a `<!-- fetched <ISO timestamp> from <url> -->` comment, so you
can replay parsing offline without re-hitting the site:

```bash
grep -l "Surrey Square" data/page_cache/rightmove/*.html
```

The parser reads Rightmove's `window.__PAGE_MODEL` (a dehydrated array where
every value lives at an index and dict-value ints are one-step references)
and pulls out:

| Listing field | Source in `__PAGE_MODEL` |
|---|---|
| `title` | `bedrooms` + `propertySubType` + `address.displayAddress` |
| `description` | `text.description` (HTML stripped) |
| `price_pcm` | `prices.primaryPrice` (e.g. `£4,498 pcm`, weekly auto-converted) |
| `bedrooms`, `bathrooms` | direct fields |
| `property_type` | `propertySubType` (e.g. `Terraced`) |
| `furnished` | `lettings.furnishType` |
| `available_from` | `lettings.letAvailableDate` |
| `lat`, `lon` | `location.{latitude, longitude}` |
| `postcode` | `address.outcode + incode` |
| `image_url` | first of `images[].url` |
| `last_updated` | `listingHistory.listingUpdateReason` (e.g. `Reduced on 12/03/2026`) |
| `features` | regex extractor over title + description + key features |

If a future Rightmove URL parses wrong, the HTML is already on disk — just
update the parser in [`src/housing/scrapers/rightmove.py`](src/housing/scrapers/rightmove.py)
and re-run `add` against the cached file (it'll be a cache hit, no network).

### `enrich`

Tag every listing with its nearest tube station (name, zone, walking time)
and compute commute times from each listing to each destination by walking,
cycling, and tube.

```bash
python -m housing.cli enrich
# Loading tube stations…
#   loaded 250 stations
# Tagging nearest station / zone for 218 listings…
# Computing commute times for 2 destinations × 3 modes…
# Office (walking) ━━━━━━━━━━ 100%
# Office (cycling) ━━━━━━━━━━ 100%
# Office (tube)    ━━━━━━━━━━ 100%
# Imperial (walking) ━━━━━━━━ 100%
# …
```

What it does:

1. **Stations** — first run downloads ~250 tube stations from TfL's
   `StopPoint/Mode/tube` and caches them as
   [`data/tube_stations.csv`](data/tube_stations.csv) (columns:
   `name, lat, lon, zone, lines`). Delete that file to force a refresh.
2. **Nearest tube** — straight-line nearest station per listing, walking
   minutes from straight-line distance at 4.8 km/h.
3. **Commute times** — for each destination × mode:
   - `walking` / `cycling` → OSRM route on `osrm.base_url`. Because the
     public OSRM demo only has the car profile loaded, we **trust OSRM's
     distance but recompute duration from `distance ÷ speed`** with speeds
     configured in `config.yaml → osrm.{walking,cycling}_speed_kmh`. To get
     real OSRM bike/foot timings, self-host `osrm-backend` with the right
     profiles and point `osrm.base_url` at it.
   - `tube` → TfL Journey Planner API.
4. **Incremental** — only computes the (listing, destination, mode) triples
   that are missing in the DB, so re-running after a partial scrape is
   cheap.

Duplicate destination labels in `config.yaml` are auto-suffixed (`Office`,
`Office (2)`, …) before being persisted, since label is the primary key for
commute rows.

### `run`

`scrape` followed by `enrich`, with the same defaults.

```bash
python -m housing.cli run
```

### `cache-clear`

Wipe the page cache used by `add`. Useful when iterating on a parser.

```bash
python -m housing.cli cache-clear                  # all sources
python -m housing.cli cache-clear --source rightmove
```

### `ui`

Launch the Streamlit filter UI at <http://localhost:8501>.

```bash
python -m housing.cli ui

# Equivalent:
PYTHONPATH=src .venv/bin/streamlit run src/housing/ui/app.py \
    --server.headless true --server.port 8501
```

What's in the UI:

- **Sidebar** — title, total listings, price/beds/zones/walk-to-tube sliders,
  per-feature `Must have / Must not have` controls, per-destination-per-mode
  commute caps, keyword search.
- **Main map** — `🏠` listings (selected = `🏡` in your theme's primary
  colour), persistent `🚇` markers for each nearest tube referenced by the
  filtered listings, `🏢`/`💼`/… for each destination in config.
- **Click a listing** (on the map or in the table below) to open a right-side
  panel with: price + beds + features, the listing URL, and per-route toggles
  with inline distance/time and coloured path overlays drawn on the map.
- **Tooltips** — hover any marker to get a card. Tube stations show coloured
  chips for every line they serve.
- **Table** — all filtered listings with one column per destination
  combining `🚶 X │ 🚲 Y │ 🚇 Z` minutes. Sortable, with a link column to
  open the original listing.

---

## `config.yaml` reference

```yaml
search:
  max_price_pcm: 5000        # used by scraper + price slider default cap
  min_bedrooms: 1
  max_bedrooms: 3
  max_tube_zone: 3            # informational; UI defaults zone filter to 1..N
  per_source_limit: 200       # politeness cap per scrape run

areas:
  rightmove_location_id: "REGION^87490"    # find in a Rightmove search URL
  zoopla_location: "london"
  openrent_location: "Brixton-London"

scraping:
  user_agent: "…"
  request_delay_seconds: 2.5
  max_pages: 8

destinations:
  - label: "Office"
    address: "1 Finsbury Avenue, London EC2M 2PF"
    lat: 51.5193
    lon: -0.0855
    emoji: "🏢"                # appears as the map marker; defaults to 📍
  - label: "Imperial"
    address: "Imperial College London"
    lat: 51.498643
    lon: -0.175500
    emoji: "💼"

osrm:
  base_url: "https://router.project-osrm.org"
  walking_url: ""              # e.g. "http://localhost:5001" once self-hosted
  cycling_url: ""              # e.g. "http://localhost:5002"
  walking_speed_kmh: 4.8       # brisk pavement walk
  cycling_speed_kmh: 17.0      # average urban cyclist

tfl:
  base_url: "https://api.tfl.gov.uk"
  app_key: ""                  # optional, raises tube-journey rate limits
```

---

## Typical workflows

**First-time setup**

```bash
python -m housing.cli init
python -m housing.cli run        # scrape + enrich, ~5–10 min
python -m housing.cli ui
```

**Refresh data**

```bash
python -m housing.cli scrape -s rightmove -s openrent
python -m housing.cli enrich     # only fills missing commute rows
```

**Add one specific listing you found manually**

```bash
python -m housing.cli add "https://www.rightmove.co.uk/properties/171730163"
python -m housing.cli enrich     # tag it with tube + commutes
```

**Reset everything**

```bash
rm data/housing.sqlite data/tube_stations.csv
python -m housing.cli cache-clear
python -m housing.cli init
python -m housing.cli run
```

---

## Layout

```
src/housing/
├── cli.py                       # typer commands (init/scrape/add/enrich/run/cache-clear/ui)
├── page_cache.py                # disk-cached HTML fetcher (data/page_cache/)
├── db/store.py                  # SQLite schema + upserts + dataframe join
├── scrapers/
│   ├── base.py                  # BaseScraper, BlockedError, retry/backoff
│   ├── rightmove.py             # search-page scraper + single-URL parser (PAGE_MODEL)
│   ├── zoopla.py                # search-page scraper (__NEXT_DATA__)
│   └── openrent.py              # JS-array scraper + detail-page enrichment
├── enrichment/
│   ├── tube.py                  # TfL StopPoint cache, nearest station, line palette
│   ├── travel.py                # OSRM + TfL journey planner, speed-based estimation
│   └── features.py              # amenity regex extractor (FEATURE_LABELS)
└── ui/app.py                    # Streamlit UI
data/
├── housing.sqlite               # main DB (created by `init`)
├── tube_stations.csv            # TfL station cache (lazy-fetched)
└── page_cache/<source>/…        # raw HTML kept by `add`
```

---

## Self-hosting OSRM (accurate foot + bike routing)

The public demo at `router.project-osrm.org` only carries the **car** profile,
so the `/foot/` and `/bike/` URLs silently return car timings. We work around
this by recomputing duration from `distance × walking_speed_kmh` (or
`cycling_speed_kmh`). For real route differentiation — footpaths, cycle
lanes, one-way streets — run your own OSRM with both profiles loaded.

The repo ships a one-shot setup script and a `docker-compose.yml`. Greater
London only, ~10 min preprocessing, ~2 GB on disk, ~800 MB idle RAM.

### One-time preprocessing

```bash
# Requires Docker Desktop running.
./scripts/osrm_setup.sh
```

The script:

1. Pulls `ghcr.io/project-osrm/osrm-backend:latest`.
2. Downloads `greater-london-latest.osm.pbf` (~200 MB) from Geofabrik.
3. Runs `osrm-extract` + `osrm-partition` + `osrm-customize` twice — once
   with `foot.lua`, once with `bicycle.lua` — leaving the graphs under
   `osrm/foot/` and `osrm/bike/`.
4. Deletes the source PBFs from each subdir (no longer needed for routing).

### Start / stop the routers

```bash
docker compose up -d         # start foot on :5001 and bike on :5002
docker compose logs -f       # tail
docker compose down          # stop

# Quick health check
curl 'http://localhost:5001/route/v1/foot/-0.1,51.5;-0.12,51.51'
curl 'http://localhost:5002/route/v1/bike/-0.1,51.5;-0.12,51.51'
```

### Wire into the app

Set the URLs in `config.yaml`:

```yaml
osrm:
  walking_url: "http://localhost:5001"
  cycling_url: "http://localhost:5002"
```

When a per-mode URL is set, the app uses that server's reported duration
directly (no more `distance × speed` math). Empty URLs fall back to the
demo behaviour automatically — switching is a one-line config change.

Then re-enrich to populate the new commute times:

```bash
# Clear stale walking / cycling rows so they get recomputed
PYTHONPATH=src python -c "
import sqlite3
c = sqlite3.connect('data/housing.sqlite')
c.execute(\"DELETE FROM commute_times WHERE mode IN ('walking','cycling')\")
c.commit()
"
python -m housing.cli enrich
```

The UI's `Routes` panel also re-fetches via the new URL on its next render
(the `cached_route` cache key includes the URL, so old demo-server results
are invalidated).

### Updating the map data

OSM evolves. Re-running `./scripts/osrm_setup.sh` redownloads the latest
PBF and re-preprocesses both profiles. Stop containers first
(`docker compose down`).

---

## Known caveats

- **OSRM walking ≈ cycling on the demo server**: the public demo only has
  the `car` profile loaded, so `/foot/` and `/bike/` URLs return car timings.
  We work around it by recomputing duration from distance × the speeds in
  `config.yaml`. For accurate routes, run your own OSRM — see
  [Self-hosting OSRM](#self-hosting-osrm-accurate-foot--bike-routing).
- **Zoopla** is gated behind Cloudflare and often returns 403; the scraper
  logs and moves on.
- **OpenRent** lists shared-room rentals where `bedrooms` reflects the host
  flat's total beds. We filter those out (`isshared=1` or `propertyType=Room`)
  so prices in the DB are always whole-property monthly rent.
- **Feature flags** are regex-driven and only as good as listing copy. Tune
  patterns in [`src/housing/enrichment/features.py`](src/housing/enrichment/features.py).
