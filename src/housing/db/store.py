from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

DB_PATH = Path(__file__).resolve().parents[3] / "data" / "housing.sqlite"

SCHEMA = """
CREATE TABLE IF NOT EXISTS listings (
    id              TEXT PRIMARY KEY,
    source          TEXT NOT NULL,
    source_id       TEXT NOT NULL,
    url             TEXT NOT NULL,
    title           TEXT,
    description     TEXT,
    price_pcm       INTEGER,
    bedrooms        INTEGER,
    bathrooms       INTEGER,
    property_type   TEXT,
    furnished       TEXT,
    available_from  TEXT,
    lat             REAL,
    lon             REAL,
    postcode        TEXT,
    features_json   TEXT,
    image_url       TEXT,
    last_updated    TEXT,
    first_seen      TEXT NOT NULL,
    last_seen       TEXT NOT NULL,
    nearest_station TEXT,
    nearest_station_walk_min REAL,
    tube_zone       INTEGER,
    nearest_station_2 TEXT,
    nearest_station_2_walk_min REAL,
    tube_zone_2     INTEGER
);

CREATE INDEX IF NOT EXISTS idx_listings_price ON listings(price_pcm);
CREATE INDEX IF NOT EXISTS idx_listings_bedrooms ON listings(bedrooms);
CREATE INDEX IF NOT EXISTS idx_listings_zone ON listings(tube_zone);
CREATE INDEX IF NOT EXISTS idx_listings_source ON listings(source);

-- Schema migrations for older DBs (no-op on fresh ones).
-- ALTER TABLE ... ADD COLUMN can't IF-NOT-EXISTS in SQLite; we handle
-- those in code via PRAGMA table_info inspection.

CREATE TABLE IF NOT EXISTS commute_times (
    listing_id      TEXT NOT NULL,
    destination     TEXT NOT NULL,
    mode            TEXT NOT NULL,
    duration_min    REAL,
    distance_m      REAL,
    computed_at     TEXT NOT NULL,
    PRIMARY KEY (listing_id, destination, mode),
    FOREIGN KEY (listing_id) REFERENCES listings(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_commute_dest ON commute_times(destination);
"""


@dataclass
class Listing:
    id: str
    source: str
    source_id: str
    url: str
    title: str | None = None
    description: str | None = None
    price_pcm: int | None = None
    bedrooms: int | None = None
    bathrooms: int | None = None
    property_type: str | None = None
    furnished: str | None = None
    available_from: str | None = None
    lat: float | None = None
    lon: float | None = None
    postcode: str | None = None
    image_url: str | None = None
    last_updated: str | None = None
    features: dict[str, bool] = field(default_factory=dict)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def connect(path: Path | str = DB_PATH):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


_OPTIONAL_COLUMNS: list[tuple[str, str, str]] = [
    # (table, column, sqlite_type)
    ("listings", "nearest_station_2", "TEXT"),
    ("listings", "nearest_station_2_walk_min", "REAL"),
    ("listings", "tube_zone_2", "INTEGER"),
    ("listings", "image_url", "TEXT"),
    ("listings", "last_updated", "TEXT"),
]


def _migrate(conn: sqlite3.Connection) -> None:
    """Add columns that may be missing on older DBs. Idempotent."""
    for table, column, typ in _OPTIONAL_COLUMNS:
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {typ}")


def init_db(path: Path | str = DB_PATH) -> None:
    with connect(path) as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)


def upsert_listings(listings: Iterable[Listing], path: Path | str = DB_PATH) -> int:
    now = _now()
    rows = []
    for l in listings:
        d = asdict(l)
        features_json = json.dumps(d.pop("features"))
        rows.append((
            d["id"], d["source"], d["source_id"], d["url"], d["title"], d["description"],
            d["price_pcm"], d["bedrooms"], d["bathrooms"], d["property_type"],
            d["furnished"], d["available_from"], d["lat"], d["lon"], d["postcode"],
            features_json, d.get("image_url"), d.get("last_updated"), now, now,
        ))
    if not rows:
        return 0
    with connect(path) as conn:
        conn.executemany(
            """
            INSERT INTO listings (
                id, source, source_id, url, title, description, price_pcm, bedrooms,
                bathrooms, property_type, furnished, available_from, lat, lon,
                postcode, features_json, image_url, last_updated, first_seen, last_seen
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET
                url=excluded.url,
                title=excluded.title,
                description=excluded.description,
                price_pcm=excluded.price_pcm,
                bedrooms=excluded.bedrooms,
                bathrooms=excluded.bathrooms,
                property_type=excluded.property_type,
                furnished=excluded.furnished,
                available_from=excluded.available_from,
                lat=excluded.lat,
                lon=excluded.lon,
                postcode=excluded.postcode,
                features_json=excluded.features_json,
                image_url=excluded.image_url,
                last_updated=excluded.last_updated,
                last_seen=excluded.last_seen
            """,
            rows,
        )
    return len(rows)


def update_listing_meta(listing_id: str, **fields: Any) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    vals = list(fields.values()) + [listing_id]
    with connect() as conn:
        conn.execute(f"UPDATE listings SET {cols} WHERE id=?", vals)


def upsert_commute(listing_id: str, destination: str, mode: str,
                   duration_min: float | None, distance_m: float | None) -> None:
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO commute_times (listing_id, destination, mode, duration_min, distance_m, computed_at)
            VALUES (?,?,?,?,?,?)
            ON CONFLICT(listing_id, destination, mode) DO UPDATE SET
                duration_min=excluded.duration_min,
                distance_m=excluded.distance_m,
                computed_at=excluded.computed_at
            """,
            (listing_id, destination, mode, duration_min, distance_m, _now()),
        )


def fetch_listings_df():
    """Return a pandas DataFrame of all listings joined with commute times (wide)."""
    import pandas as pd
    with connect() as conn:
        listings = pd.read_sql_query("SELECT * FROM listings", conn)
        commute = pd.read_sql_query("SELECT * FROM commute_times", conn)
    if commute.empty:
        return listings
    commute["key"] = commute["destination"] + "_" + commute["mode"] + "_min"
    pivot = commute.pivot_table(index="listing_id", columns="key",
                                values="duration_min", aggfunc="first")
    pivot.reset_index(inplace=True)
    return listings.merge(pivot, left_on="id", right_on="listing_id", how="left")


def listings_missing_commute(destination: str, mode: str) -> list[sqlite3.Row]:
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT l.* FROM listings l
            LEFT JOIN commute_times c
              ON c.listing_id = l.id AND c.destination = ? AND c.mode = ?
            WHERE c.listing_id IS NULL
              AND l.lat IS NOT NULL AND l.lon IS NOT NULL
            """,
            (destination, mode),
        ).fetchall()
    return rows
