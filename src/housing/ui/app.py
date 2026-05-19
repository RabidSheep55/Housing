"""Streamlit UI: filter & explore aggregated listings."""
from __future__ import annotations

import base64
import json
import sys
from functools import lru_cache
from pathlib import Path

import pandas as pd
import pydeck as pdk
import streamlit as st
import yaml

# Allow running `streamlit run src/housing/ui/app.py` directly.
ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "src"))

from housing.db import store
from housing.enrichment.features import FEATURE_LABELS
from housing.enrichment.tube import LINE_PALETTE, ensure_line_routes, load_stations
from housing.enrichment.travel import normalize_destinations, osrm_route_geometry


st.set_page_config(page_title="London Housing Aggregator", layout="wide")

# Theme-adaptive marker colours. The selected listing uses Streamlit's
# primary colour (the same as sliders/toggle accents) — that follows whatever
# the user has set in `.streamlit/config.toml` or via the in-app theme picker.
# Tube and destination markers use mid-saturation blue/green that hold up
# in both light and dark mode.
ACCENT_FILL = st.get_option("theme.primaryColor") or "#FF4B4B"
SECONDARY_BG = st.get_option("theme.secondaryBackgroundColor") or "#f0f2f6"
TEXT_COLOR = st.get_option("theme.textColor") or "#262730"


def _darken(hex_color: str, factor: float = 0.55) -> str:
    h = hex_color.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return "#{:02x}{:02x}{:02x}".format(int(r * factor), int(g * factor), int(b * factor))


ACCENT_STROKE = _darken(ACCENT_FILL, 0.55)
TUBE_FILL, TUBE_STROKE = "#1D4ED8", "#1E3A8A"   # blue-700 / blue-900
DEST_FILL, DEST_STROKE = "#22C55E", "#166534"   # green-500 / green-800
HOUSE_FILL, HOUSE_STROKE = "#FFFFFF", "#1F2937"  # neutral, dark border

# Full-width content + path-panel typography.
st.markdown(
    """
    <style>
    .block-container {
        max-width: 100% !important;
        padding-left: 1.5rem;
        padding-right: 1.5rem;
        padding-top: 1.5rem;
    }
    .path-metric {
        font-size: 1.45rem;
        font-weight: 300;
        line-height: 1.05;
        white-space: nowrap;
    }
    .path-submetric {
        font-size: 0.78rem;
        font-weight: 300;
        opacity: 0.6;
        margin-top: 1px;
    }
    .path-swatch {
        display: inline-block;
        width: 9px;
        height: 9px;
        border-radius: 2px;
        margin-right: 6px;
        vertical-align: middle;
    }
    </style>
    """,
    unsafe_allow_html=True,
)


# ── Data loading ───────────────────────────────────────────────────────────

@st.cache_data(ttl=60)
def load_data() -> tuple[pd.DataFrame, list[str], list[str]]:
    df = store.fetch_listings_df()
    if df.empty:
        return df, [], []
    df["features"] = df["features_json"].apply(lambda s: json.loads(s) if s else {})
    for key in FEATURE_LABELS:
        df[f"has_{key}"] = df["features"].apply(lambda f, k=key: bool(f.get(k)))

    _station_cols = {"nearest_station_walk_min", "nearest_station_2_walk_min"}
    commute_cols = [c for c in df.columns if c.endswith("_min") and c not in _station_cols]
    destinations = sorted({c.rsplit("_", 2)[0] for c in commute_cols})
    return df, commute_cols, destinations


@st.cache_data(ttl=300)
def load_config() -> dict:
    # Match the CLI: prefer config.local.yaml → config.yaml → config.example.yaml.
    for name in ("config.local.yaml", "config.yaml", "config.example.yaml"):
        p = ROOT / name
        if p.exists():
            with p.open(encoding="utf-8") as f:
                return yaml.safe_load(f)
    raise FileNotFoundError(
        "No config file found in project root (expected config.local.yaml, "
        "config.yaml, or config.example.yaml)."
    )


@lru_cache(maxsize=512)
def emoji_icon(emoji: str, fill: str = "#ffffff", stroke: str = "#222222",
               stroke_width: int = 2, image_size: int = 64) -> dict:
    """Build a deck.gl IconLayer icon spec: a filled circle with the emoji
    centered inside, encoded as an inline SVG data URL.

    The browser renders the emoji using its native colour-emoji font, which
    works reliably across macOS/Windows/Linux Chrome. The circle gives the
    marker a solid, clickable background so the emoji stays legible against
    the basemap.
    """
    r = image_size / 2 - stroke_width
    text_size = int(image_size * 0.62)
    # y baseline = center + a fudge to vertically center most emojis.
    y = image_size / 2 + text_size * 0.36
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" '
        f'width="{image_size}" height="{image_size}" viewBox="0 0 {image_size} {image_size}">'
        f'<circle cx="{image_size/2}" cy="{image_size/2}" r="{r}" '
        f'fill="{fill}" stroke="{stroke}" stroke-width="{stroke_width}"/>'
        f'<text x="{image_size/2}" y="{y}" text-anchor="middle" '
        f'font-size="{text_size}" font-family="Apple Color Emoji,Segoe UI Emoji,'
        f'Noto Color Emoji,sans-serif">{emoji}</text>'
        f'</svg>'
    )
    b64 = base64.b64encode(svg.encode("utf-8")).decode("ascii")
    return {
        "url": f"data:image/svg+xml;base64,{b64}",
        "width": image_size,
        "height": image_size,
        "anchorX": image_size / 2,
        "anchorY": image_size / 2,
    }


@st.cache_data(ttl=86400)
def tube_line_records() -> list[dict]:
    """Each record renders one polyline of one line for a PathLayer."""
    raw = ensure_line_routes()
    out: list[dict] = []
    for lid, polylines in raw.items():
        meta = LINE_PALETTE.get(lid)
        if not meta:
            continue
        hex_color = meta["color"].lstrip("#")
        rgb = [int(hex_color[i:i + 2], 16) for i in (0, 2, 4)]
        for poly in polylines:
            out.append({
                "path": poly,
                "name": meta["name"],
                "color": rgb,
            })
    return out


@st.cache_data(ttl=3600)
def station_lookup() -> dict[str, dict]:
    """Name → {lat, lon, zone, lines}."""
    return {
        s.name: {
            "lat": s.lat, "lon": s.lon, "zone": s.zone, "lines": list(s.lines),
        }
        for s in load_stations()
    }


def _esc(s) -> str:
    """Minimal HTML escape for tooltip strings."""
    if s is None:
        return ""
    s = str(s)
    return (s.replace("&", "&amp;").replace("<", "&lt;")
             .replace(">", "&gt;").replace('"', "&quot;"))


def _line_chips_html(line_ids: list[str]) -> str:
    chips = []
    for lid in line_ids:
        meta = LINE_PALETTE.get(lid)
        if not meta:
            continue
        chips.append(
            f"<span style='display:inline-block; padding:2px 8px; "
            f"margin:3px 4px 0 0; border-radius:10px; "
            f"background:{meta['color']}; color:{meta['text']}; "
            f"font-size:0.72rem; font-weight:600;'>"
            f"{_esc(meta['name'])}</span>"
        )
    return "".join(chips) if chips else "<i style='opacity:0.6'>no line data</i>"


def _line_patches_html(line_ids: list[str], size: int = 9) -> str:
    """Compact row of colour patches, one per line — for use inline next to
    a tube station name (replaces the textual 'z2' / 'Zone 2' label)."""
    patches = []
    for lid in line_ids:
        meta = LINE_PALETTE.get(lid)
        if not meta:
            continue
        patches.append(
            f"<span title='{_esc(meta['name'])}' "
            f"style='display:inline-block; width:{size}px; height:{size}px; "
            f"background:{meta['color']}; margin-right:3px; border-radius:2px; "
            f"vertical-align:middle;'></span>"
        )
    return "".join(patches)


def _station_line(name, _zone_unused, walk) -> str:
    if not name or pd.isna(name):
        return ""
    info = stations_by_name.get(str(name)) or {}
    patches = _line_patches_html(info.get("lines") or [])
    patches_html = f" {patches}" if patches else ""
    wm = f" · 🚶 {walk:.0f} min" if walk and not pd.isna(walk) else ""
    return f"🚇 {_esc(name)}{patches_html}{wm}"


def _listing_tooltip_html(row: pd.Series) -> str:
    title = _esc(row.get("title") or "")
    price = row.get("price_pcm")
    beds = row.get("bedrooms")
    baths = row.get("bathrooms")

    price_str = f"£{int(price):,} pcm" if price and not pd.isna(price) else "£—"
    bb = []
    if beds and not pd.isna(beds):
        bb.append(f"{int(beds)} bed")
    if baths and not pd.isna(baths):
        bb.append(f"{int(baths)} bath")
    line2 = " · ".join([price_str] + bb)

    stations: list[str] = []
    s1 = _station_line(row.get("nearest_station"), row.get("tube_zone"),
                       row.get("nearest_station_walk_min"))
    if s1:
        stations.append(s1)
    s2 = _station_line(row.get("nearest_station_2"), row.get("tube_zone_2"),
                       row.get("nearest_station_2_walk_min"))
    if s2:
        stations.append(s2)
    tube_block = "".join(
        f"<div style='margin-top:4px; font-size:0.78rem; opacity:0.85;'>{s}</div>"
        for s in stations
    )

    return (
        f"<div style='font-weight:600; font-size:0.9rem;'>🏠 {title}</div>"
        f"<div style='font-size:0.85rem; margin-top:2px;'>{line2}</div>"
        f"{tube_block}"
    )


def _station_tooltip_html(name: str, zone: int | None, line_ids: list[str]) -> str:
    z = f" · Zone {int(zone)}" if zone else ""
    return (
        f"<div style='font-weight:600; font-size:0.9rem;'>🚇 {_esc(name)}</div>"
        f"<div style='font-size:0.74rem; opacity:0.7; margin-top:1px;'>"
        f"Tube station{z}</div>"
        f"<div style='margin-top:6px;'>{_line_chips_html(line_ids)}</div>"
    )


def _destination_tooltip_html(dest: dict) -> str:
    emoji = dest.get("emoji") or "📍"
    label = _esc(dest.get("label") or "")
    address = _esc(dest.get("address") or "")
    return (
        f"<div style='font-weight:600; font-size:0.9rem;'>{emoji} {label}</div>"
        + (f"<div style='font-size:0.78rem; opacity:0.8; margin-top:2px;'>{address}</div>"
           if address else "")
    )


@st.cache_data(ttl=3600, show_spinner=False)
def cached_route(mode: str, from_lat: float, from_lon: float,
                 to_lat: float, to_lon: float, osrm_base: str,
                 speed_kmh: float,
                 trust_osrm_duration: bool = False) -> dict | None:
    """Round-trip via OSRM. Returns a JSON-safe dict (st cache requires hashable+serialisable)."""
    try:
        rt = osrm_route_geometry(osrm_base, mode, from_lat, from_lon, to_lat, to_lon,
                                 speed_kmh=speed_kmh,
                                 trust_osrm_duration=trust_osrm_duration)
    except Exception as e:
        return {"error": str(e)}
    if not rt.coords:
        return None
    return {
        "duration_min": rt.duration_min,
        "distance_m": rt.distance_m,
        "coords": [list(c) for c in rt.coords],
    }


df, commute_cols, destinations = load_data()
cfg = load_config()
stations_by_name = station_lookup()

if df.empty:
    st.warning("No listings in the database yet. Run `python -m housing.cli run` first.")
    st.stop()


# ── Sidebar: title + listings info + filters ──────────────────────────────

with st.sidebar:
    st.title("🏠 London Housing Aggregator")
    st.caption(
        f"{len(df)} listings indexed across {df['source'].nunique()} sources  \n"
        f"_last updated {pd.to_datetime(df['last_seen']).max():%Y-%m-%d %H:%M}_"
    )
    st.markdown("---")
    matching_count_slot = st.empty()

    st.header("Filters")

    sources_avail = sorted(df["source"].unique())
    sources_sel = st.multiselect("Sources", sources_avail, default=sources_avail)

    price_min = int(df["price_pcm"].dropna().min() or 0)
    price_max = int(df["price_pcm"].dropna().max() or 5000)
    price_range = st.slider("Price (£/month)", price_min, price_max,
                            (price_min, price_max), step=50)

    bed_min = int(df["bedrooms"].dropna().min() or 0)
    bed_max = int(df["bedrooms"].dropna().max() or 5)
    bed_range = st.slider("Bedrooms", bed_min, bed_max, (max(1, bed_min), min(3, bed_max)))

    zones_avail = sorted(z for z in df["tube_zone"].dropna().unique())
    zones_sel = st.multiselect("Tube zones", zones_avail,
                               default=[z for z in zones_avail if z <= 3])

    max_walk_to_tube = st.slider("Max walk to nearest tube (min)", 0, 30, 30)

    st.markdown("---")
    st.subheader("Required features")
    must_have: list[str] = []
    must_not_have: list[str] = []
    for key, label in FEATURE_LABELS.items():
        choice = st.selectbox(label, ["Any", "Must have", "Must not have"], key=f"feat_{key}")
        if choice == "Must have":
            must_have.append(key)
        elif choice == "Must not have":
            must_not_have.append(key)

    st.markdown("---")
    st.subheader("Max commute time (min)")
    commute_caps: dict[str, int] = {}
    for col in commute_cols:
        label = col.replace("_min", "").replace("_", " · ")
        commute_caps[col] = st.slider(label, 0, 180, 180, step=5)

    keyword = st.text_input("Keyword in description")


# ── Apply filters ──────────────────────────────────────────────────────────

mask = (
    df["source"].isin(sources_sel)
    & df["price_pcm"].between(price_range[0], price_range[1])
    & df["bedrooms"].between(bed_range[0], bed_range[1])
)
if zones_sel:
    mask &= df["tube_zone"].isin(zones_sel)
mask &= (df["nearest_station_walk_min"].fillna(999) <= max_walk_to_tube)
for k in must_have:
    mask &= df[f"has_{k}"]
for k in must_not_have:
    mask &= ~df[f"has_{k}"]
for col, cap in commute_caps.items():
    if cap < 180:
        mask &= df[col].fillna(999) <= cap
if keyword:
    mask &= df["description"].fillna("").str.contains(keyword, case=False)

filtered = df[mask].copy().sort_values("price_pcm").reset_index(drop=True)
matching_count_slot.markdown(
    f"<div style='font-size:1.05rem; font-weight:600; margin:0.25rem 0 0.5rem 0;'>"
    f"{len(filtered)} matching listings</div>",
    unsafe_allow_html=True,
)


# ── Resolve current selection from either the table or the map ────────────
# Both widgets write to session_state on click; we pick whichever changed
# most recently so the user can click on either and the rest of the UI
# (path overlay, info panel) reflects the latest action.

def _read_table_sel() -> int | None:
    state = st.session_state.get("listings_table")
    if state is None:
        return None
    sel = getattr(state, "selection", None) or (
        state.get("selection") if isinstance(state, dict) else None
    )
    if sel is None:
        return None
    rows = getattr(sel, "rows", None) if not isinstance(sel, dict) else sel.get("rows", [])
    rows = list(rows or [])
    return rows[0] if rows else None


def _read_map_sel() -> str | None:
    """Return the picked listing id from the map (or None)."""
    state = st.session_state.get("map_chart")
    if state is None:
        return None
    sel = getattr(state, "selection", None) or (
        state.get("selection") if isinstance(state, dict) else None
    )
    if sel is None:
        return None
    objects = getattr(sel, "objects", None) if not isinstance(sel, dict) else sel.get("objects", {})
    if not objects:
        return None
    picks = objects.get("listings_layer") if isinstance(objects, dict) else None
    if not picks:
        return None
    first = picks[0]
    return first.get("id") if isinstance(first, dict) else getattr(first, "id", None)


_table_row = _read_table_sel()
_table_id = filtered.iloc[_table_row]["id"] if _table_row is not None and _table_row < len(filtered) else None
_map_id = _read_map_sel()

# Detect which one changed since the last rerun and treat that as the "latest"
# action. If neither changed, keep whatever was previously selected.
_prev_table = st.session_state.get("_prev_table_id")
_prev_map = st.session_state.get("_prev_map_id")
if _map_id is not None and _map_id != _prev_map:
    selected_id = _map_id
elif _table_id is not None and _table_id != _prev_table:
    selected_id = _table_id
else:
    selected_id = st.session_state.get("selected_listing_id") or _map_id or _table_id
st.session_state["_prev_table_id"] = _table_id
st.session_state["_prev_map_id"] = _map_id
st.session_state["selected_listing_id"] = selected_id

selected_listing = None
if selected_id is not None:
    match = filtered[filtered["id"] == selected_id]
    if not match.empty:
        selected_listing = match.iloc[0]

# Always have a listing selected. If nothing is selected (first load) or the
# previously-selected id has been filtered out, fall back to a deterministic
# pseudo-random listing so the right-side info panel never disappears.
if selected_listing is None and not filtered.empty:
    import random
    if "default_listing_seed" not in st.session_state:
        st.session_state["default_listing_seed"] = random.randint(0, 2**31 - 1)
    seed = st.session_state["default_listing_seed"]
    idx = seed % len(filtered)
    selected_listing = filtered.iloc[idx]
    selected_id = selected_listing["id"]
    st.session_state["selected_listing_id"] = selected_id


# ── Path controls (only when a row is selected) ────────────────────────────

# Bright palette tuned to stay legible on dark basemaps (Streamlit pydeck's
# default carto-dark). Each destination is assigned the next colour by index;
# walking gets the same hue lightened so walking and cycling to the same
# destination share an identity but stay distinguishable.
_WALK_TO_STATION_COLOR = [0, 210, 255]    # bright cyan — reserved for tube
_PATH_PALETTE: list[list[int]] = [
    [255, 150, 30],    # bright orange
    [240, 80, 220],    # magenta
    [170, 255, 90],    # lime
    [255, 220, 60],    # gold
    [255, 90, 90],     # coral
    [120, 200, 255],   # azure
]


def _lighten(rgb: list[int], amount: float = 0.45) -> list[int]:
    return [min(255, int(c + (255 - c) * amount)) for c in rgb]


def color_for(key: str) -> list[int]:
    if key == "walk_to_station":
        return _WALK_TO_STATION_COLOR
    for suffix in ("_cycling", "_walking"):
        if key.endswith(suffix):
            dest_label = key[: -len(suffix)]
            idx = next(
                (i for i, d in enumerate(destinations_cfg) if d.get("label") == dest_label),
                0,
            )
            base = _PATH_PALETTE[idx % len(_PATH_PALETTE)]
            return _lighten(base, 0.35) if suffix == "_walking" else base
    return [180, 180, 180]


FEATURE_EMOJI: dict[str, str] = {
    "outdoor_space":   "🌿",
    "garden":          "🌳",
    "balcony":         "🪴",
    "terrace":         "🏞️",
    "living_room":     "🛋️",
    "separate_kitchen":"🍳",
    "dining_room":     "🍽️",
    "open_plan":       "🏛️",
    "ensuite":         "🚿",
    "parking":         "🅿️",
    "lift":            "🛗",
    "porter":          "🛎️",
    "gym":             "🏋️",
    "bills_included":  "💡",
    "furnished":       "🛏️",
    "unfurnished":     "📦",
    "dishwasher":      "🧼",
    "washing_machine": "🧺",
    "pets":            "🐾",
}


osrm_base = cfg["osrm"]["base_url"]
osrm_urls = {
    "walking": (cfg["osrm"].get("walking_url") or "").rstrip("/"),
    "cycling": (cfg["osrm"].get("cycling_url") or "").rstrip("/"),
}
osrm_speeds = {
    "walking": float(cfg["osrm"].get("walking_speed_kmh", 4.8)),
    "cycling": float(cfg["osrm"].get("cycling_speed_kmh", 17.0)),
}
destinations_cfg = normalize_destinations(cfg.get("destinations", []))
path_lines: list[pdk.Layer] = []
path_endpoints: list[pdk.Layer] = []

def _render_metric_cell(route: dict | None, color: list[int]) -> None:
    """Render the time/distance cell to the left of the toggle."""
    swatch = "#{:02x}{:02x}{:02x}".format(*color)
    if not route or route.get("error"):
        st.markdown(
            f"<div class='path-metric' style='opacity:0.4;'>"
            f"<span class='path-swatch' style='background:{swatch};'></span>—</div>"
            f"<div class='path-submetric'>no route</div>",
            unsafe_allow_html=True,
        )
        return
    mins = route.get("duration_min") or 0
    km = (route.get("distance_m") or 0) / 1000.0
    st.markdown(
        f"<div class='path-metric'>"
        f"<span class='path-swatch' style='background:{swatch};'></span>"
        f"{mins:.0f} min</div>"
        f"<div class='path-submetric'>{km:.1f} km</div>",
        unsafe_allow_html=True,
    )


_MODE_GLYPH = {"walking": "🚶 Walk", "cycling": "🚲 Cycle", "tube": "🚇 Tube"}


def _ensure_route_button_css(rgb: list[int], key_suffix: str, *,
                             active: bool, filled_text: str) -> None:
    """Inject CSS for one mode button. The button is full-area but renders
    no label of its own — a sibling markdown div sits on top with the rich
    content (mode label, big-thin time, small km) and passes clicks through
    via `pointer-events: none`."""
    color = "rgb({},{},{})".format(*rgb)
    fill_bg = color if active else "transparent"
    border = color
    label_color = filled_text if active else color
    sub_color = f"rgba(0,0,0,0.7)" if active else f"rgba({rgb[0]},{rgb[1]},{rgb[2]},0.8)"
    swatch_border = "rgba(0,0,0,0.45)" if active else color

    st.markdown(
        f"""
        <style>
        .st-key-route-{key_suffix} .stButton {{
            margin: -64px 0 0 0 !important;
            position: relative;
            z-index: 1;
        }}
        .st-key-route-{key_suffix} .stButton > button {{
            width: 100%;
            min-height: 64px;
            padding: 0;
            border-radius: 10px;
            border: 1.5px solid {border};
            background: {fill_bg};
            color: transparent;
            box-shadow: none;
            transition: filter 120ms ease;
        }}
        .st-key-route-{key_suffix} .stButton > button:hover {{
            filter: brightness(1.08);
        }}
        .st-key-route-{key_suffix} .stMarkdown {{
            position: relative;
            z-index: 2;
            pointer-events: none;
        }}
        .route-content-{key_suffix} {{
            min-height: 64px;
            display: flex;
            flex-direction: column;
            justify-content: center;
            padding: 5px 10px;
            text-align: left;
            box-sizing: border-box;
        }}
        .route-content-{key_suffix} .mode-row {{
            display: flex;
            justify-content: space-between;
            align-items: baseline;
            font-size: 0.78rem;
            font-weight: 500;
            line-height: 1;
            color: {label_color};
            margin-bottom: 2px;
            white-space: nowrap;
        }}
        .route-content-{key_suffix} .mode-row .swatch {{
            display: inline-block;
            width: 9px;
            height: 9px;
            border-radius: 2px;
            background: {color};
            border: 1px solid {swatch_border};
            margin-right: 6px;
            vertical-align: middle;
        }}
        .route-content-{key_suffix} .route-km {{
            font-size: 0.78rem;
            font-weight: 300;
            color: {sub_color};
        }}
        .route-content-{key_suffix} .route-time {{
            font-size: 1.35rem;
            font-weight: 300;
            line-height: 1;
            color: {label_color};
            white-space: nowrap;
        }}
        </style>
        """,
        unsafe_allow_html=True,
    )


def _render_mode_button(c: dict, route: dict | None,
                        default_on: set[str],
                        toggles: dict[str, bool]) -> None:
    """One column of a location card: a clickable button styled with the
    path colour. Inactive = outline; active = filled. The rich label
    (mode glyph, large thin time, small km) overlays a full-area button."""
    key = c["key"]
    color = color_for(key)
    state_key = f"path_active_{key}"
    if state_key not in st.session_state:
        st.session_state[state_key] = key in default_on
    active = bool(st.session_state[state_key])

    # Determine label colour when filled — keep readable on bright hues.
    filled_text = "#0a0a0a"
    _ensure_route_button_css(color, key, active=active, filled_text=filled_text)

    if not route or route.get("error"):
        time_str = "—"
        km_str = "no route"
        clickable = False
    else:
        mins = route.get("duration_min") or 0
        km = (route.get("distance_m") or 0) / 1000.0
        time_str = f"{mins:.0f} min"
        km_str = f"{km:.1f} km"
        clickable = True

    mode_label = _MODE_GLYPH.get(c["mode"], c["mode"].title())

    with st.container(key=f"route-{key}"):
        st.markdown(
            f"<div class='route-content-{key}'>"
            f"<div class='mode-row'>"
            f"<span><span class='swatch'></span>{mode_label}</span>"
            f"<span class='route-km'>{km_str}</span>"
            f"</div>"
            f"<div class='route-time'>{time_str}</div>"
            f"</div>",
            unsafe_allow_html=True,
        )
        clicked = st.button(
            " ",  # invisible spacer label — content is rendered above
            key=f"path_btn_{key}",
            use_container_width=True,
            disabled=not clickable,
        )
    if clicked:
        st.session_state[state_key] = not active
        st.rerun()
    toggles[key] = bool(st.session_state[state_key])


def _render_location_card(location_key: str, location_candidates: list[dict],
                          routes: dict[str, dict | None],
                          default_on: set[str],
                          toggles: dict[str, bool]) -> None:
    if not location_candidates:
        return
    head = location_candidates[0]
    emoji = head.get("location_emoji", "📍")
    label = head.get("location_label", "Destination")
    subtitle = head.get("location_subtitle")
    subtitle_html = head.get("location_subtitle_html")
    is_tube = location_key.startswith("tube_")

    # Tube cards: replace the 🚇 emoji with the line patches and drop the
    # subtitle row entirely (patches already convey what zone/line info we'd
    # otherwise show).
    if is_tube:
        prefix = (subtitle_html + " ") if subtitle_html else ""
        sub_html = ""
    else:
        prefix = f"{emoji} "
        if subtitle_html:
            sub_html = (
                f"<div class='path-submetric' style='margin:0 0 4px 0;'>{subtitle_html}</div>"
            )
        elif subtitle:
            sub_html = (
                f"<div class='path-submetric' style='margin:0 0 4px 0;'>{_esc(subtitle)}</div>"
            )
        else:
            sub_html = ""

    st.markdown(
        f"<div style='font-weight:600; font-size:0.9rem; margin:6px 0 2px 0;'>"
        f"{prefix}{_esc(label)}</div>"
        f"{sub_html}",
        unsafe_allow_html=True,
    )

    cols = st.columns(len(location_candidates), gap="small")
    for col, c in zip(cols, location_candidates):
        with col:
            _render_mode_button(c, routes.get(c["key"]), default_on, toggles)


# ── Prepare path candidates (no rendering yet) ─────────────────────────────

candidates: list[dict] = []
routes: dict[str, dict | None] = {}
default_on: set[str] = set()

if selected_listing is not None:
    sl_lat = float(selected_listing["lat"])
    sl_lon = float(selected_listing["lon"])

    # Two nearest stations — each becomes a "location" with one walk mode.
    for rank, (name_col, walk_col, zone_col) in enumerate(
        [
            ("nearest_station", "nearest_station_walk_min", "tube_zone"),
            ("nearest_station_2", "nearest_station_2_walk_min", "tube_zone_2"),
        ],
        start=1,
    ):
        name = selected_listing.get(name_col)
        if not name or pd.isna(name) or name not in stations_by_name:
            continue
        st_info = stations_by_name[name]
        subtitle_html = _line_patches_html(st_info.get("lines") or []) or None
        key = f"walk_to_station_{rank}" if rank > 1 else "walk_to_station"
        loc_key = f"tube_{rank}"
        candidates.append({
            "key": key,
            "label": f"→ {name}",
            "mode": "walking",
            "to_lat": st_info["lat"],
            "to_lon": st_info["lon"],
            "endpoint_label": f"🚇 {name}",
            "station_name": name,
            "station_zone": st_info.get("zone"),
            "station_lines": st_info.get("lines", []),
            "location_key": loc_key,
            "location_emoji": "🚇",
            "location_subtitle_html": subtitle_html,
            "location_label": name,
        })

    # Commute destinations — each location offers walking AND cycling.
    for dest in destinations_cfg:
        emoji = dest.get("emoji") or "📍"
        for mode in ("walking", "cycling"):
            candidates.append({
                "key": f"{dest['label']}_{mode}",
                "label": f"→ {dest['label']}",
                "mode": mode,
                "to_lat": float(dest["lat"]),
                "to_lon": float(dest["lon"]),
                "endpoint_label": f"{emoji} {dest['label']}",
                "emoji": emoji,
                "location_key": f"dest_{dest['label']}",
                "location_emoji": emoji,
                "location_label": dest["label"],
                "location_subtitle": dest.get("address") or None,
            })

    # Defaults-on: both walk-to-station candidates + cycling to each destination.
    default_on = (
        {c["key"] for c in candidates if c["key"].startswith("walk_to_station")}
        | {f"{d['label']}_cycling" for d in destinations_cfg}
    )

    for c in candidates:
        per_mode_url = osrm_urls.get(c["mode"]) or ""
        base_url = per_mode_url or osrm_base
        routes[c["key"]] = cached_route(
            c["mode"], sl_lat, sl_lon, c["to_lat"], c["to_lon"], base_url,
            osrm_speeds.get(c["mode"], 5.0),
            trust_osrm_duration=bool(per_mode_url),
        )


# ── Map + right-side path panel ───────────────────────────────────────────

# A listing is always selected (we auto-pick one above), so the right panel
# is always present. If filtered is empty there's nothing to show at all.
panel_available = selected_listing is not None and bool(candidates)
col_map, col_panel = st.columns([4, 1], gap="medium")

def _render_info_panel(listing: pd.Series) -> None:
    """Per-listing info card: title, price/beds/baths, nearest tube, feature chips."""
    title = listing.get("title") or listing["id"]
    price = listing.get("price_pcm")
    beds = listing.get("bedrooms")
    baths = listing.get("bathrooms")
    ptype = listing.get("property_type") or ""
    furn = listing.get("furnished") or ""
    url = listing.get("url")

    price_str = f"£{int(price):,} pcm" if price and not pd.isna(price) else "£—"
    beds_str = f"{int(beds)} bed" if beds and not pd.isna(beds) else "— bed"
    baths_str = f"{int(baths)} bath" if baths and not pd.isna(baths) else ""

    sub_bits = [beds_str, baths_str, ptype, furn]
    subline = " · ".join(b for b in sub_bits if b)

    def _fmt(name, _zone_unused, walk) -> str:
        if not name or pd.isna(name):
            return ""
        info = stations_by_name.get(str(name)) or {}
        patches = _line_patches_html(info.get("lines") or [])
        patches_html = f" {patches}" if patches else ""
        wm = f" · 🚶 {walk:.0f} min" if walk and not pd.isna(walk) else ""
        return f"🚇 <b>{name}</b>{patches_html}{wm}"

    tube_lines = "".join(
        f"<div style='margin-top:4px; font-size:0.85rem;'>{s}</div>"
        for s in (
            _fmt(listing.get("nearest_station"),
                 listing.get("tube_zone"),
                 listing.get("nearest_station_walk_min")),
            _fmt(listing.get("nearest_station_2"),
                 listing.get("tube_zone_2"),
                 listing.get("nearest_station_2_walk_min")),
        ) if s
    )

    link = f"<a href='{url}' target='_blank' style='font-size:0.78rem;'>open listing ↗</a>" if url else ""

    st.markdown(
        f"<div style='font-size:0.78rem; opacity:0.7; margin-bottom:2px;'>SELECTED</div>"
        f"<div style='font-weight:600; font-size:0.95rem; line-height:1.2;'>{title}</div>"
        f"<div style='font-size:1.55rem; font-weight:300; margin-top:6px;'>{price_str}</div>"
        f"<div class='path-submetric'>{subline}</div>"
        f"{tube_lines}"
        f"<div style='margin-top:2px;'>{link}</div>",
        unsafe_allow_html=True,
    )

    # Feature chips (active features only)
    active = [(k, lbl) for k, lbl in FEATURE_LABELS.items()
              if listing.get(f"has_{k}") and k in FEATURE_EMOJI]
    if active:
        chips_html = "".join(
            f"<span title='{lbl}' style='display:inline-block; padding:3px 8px; "
            f"margin:3px 4px 0 0; border-radius:14px; "
            f"background:{SECONDARY_BG}; color:{TEXT_COLOR}; "
            f"font-size:0.85rem; line-height:1.2;'>"
            f"{FEATURE_EMOJI[k]} <span style='font-size:0.72rem; opacity:0.75;'>{lbl}</span>"
            f"</span>"
            for k, lbl in active
        )
        st.markdown(
            f"<div style='margin-top:10px;'>{chips_html}</div>",
            unsafe_allow_html=True,
        )

    st.markdown("<hr style='margin:14px 0 10px 0; border:none; border-top:1px solid #e5e5e5;'>",
                unsafe_allow_html=True)


# Render panel FIRST so its toggle state is available when the map renders.
toggles: dict[str, bool] = {}
with col_panel:
    # Spacer that aligns the panel content with the top of the map. The
    # pydeck chart has its own ~40 px top toolbar (with the fullscreen
    # button), so we offset the panel by the same amount.
    st.markdown("<div style='height:40px;'></div>", unsafe_allow_html=True)
    _render_info_panel(selected_listing)

    # Group candidates by location_key, preserving first-seen order.
    order: list[str] = []
    groups: dict[str, list[dict]] = {}
    for c in candidates:
        loc = c.get("location_key", c["key"])
        if loc not in groups:
            order.append(loc)
            groups[loc] = []
        groups[loc].append(c)

    tube_keys = [k for k in order if k.startswith("tube_")]
    dest_keys = [k for k in order if k.startswith("dest_")]
    other_keys = [k for k in order if k not in tube_keys and k not in dest_keys]

    def _section_header(text: str) -> None:
        st.markdown(
            f"<div style='font-weight:600; opacity:0.85; "
            f"margin:8px 0 2px 0; font-size:0.92rem;'>{text}</div>",
            unsafe_allow_html=True,
        )

    # Public Transport — tube stations paired into a 2-column row.
    if tube_keys:
        _section_header("🚇 Public Transport")
        i = 0
        while i < len(tube_keys):
            if i + 1 < len(tube_keys):
                c_left, c_right = st.columns(2, gap="small")
                with c_left:
                    _render_location_card(tube_keys[i], groups[tube_keys[i]],
                                          routes, default_on, toggles)
                with c_right:
                    _render_location_card(tube_keys[i + 1],
                                          groups[tube_keys[i + 1]],
                                          routes, default_on, toggles)
                i += 2
            else:
                _render_location_card(tube_keys[i], groups[tube_keys[i]],
                                      routes, default_on, toggles)
                i += 1

    # Destinations — each custom location, full width.
    if dest_keys:
        _section_header("📍 Destinations")
        for loc_key in dest_keys:
            _render_location_card(loc_key, groups[loc_key], routes,
                                  default_on, toggles)

    # Any other location types (future-proofing) — render as-is.
    for loc_key in other_keys:
        _render_location_card(loc_key, groups[loc_key], routes,
                              default_on, toggles)

# Build path layers from current toggle values.
for c in candidates:
    if not toggles.get(c["key"]):
        continue
    route = routes.get(c["key"])
    if not route or "error" in route:
        continue
    color = color_for(c["key"])
    path_lines.append(pdk.Layer(
        "PathLayer",
        data=[{"path": route["coords"], "name": c["label"]}],
        get_path="path",
        get_color=color + [220],
        get_width=4,
        width_min_pixels=3,
        pickable=True,
    ))
    if c["key"].startswith("walk_to_station"):
        endpoint_emoji = "🚇"
        ep_fill, ep_stroke = TUBE_FILL, TUBE_STROKE
        ep_tooltip = _station_tooltip_html(
            c.get("station_name") or "", c.get("station_zone"),
            c.get("station_lines") or [],
        )
    else:
        endpoint_emoji = c.get("emoji", "📍")
        ep_fill, ep_stroke = DEST_FILL, DEST_STROKE
        dest_cfg = next(
            (d for d in destinations_cfg if d.get("label") == c["label"].lstrip("→ ").strip()),
            None,
        )
        ep_tooltip = _destination_tooltip_html(dest_cfg or {"label": c.get("endpoint_label", ""),
                                                            "emoji": endpoint_emoji})
    path_endpoints.append(pdk.Layer(
        "IconLayer",
        data=[{
            "lat": c["to_lat"], "lon": c["to_lon"],
            "label": c["endpoint_label"],
            "icon": emoji_icon(endpoint_emoji, fill=ep_fill,
                               stroke=ep_stroke, stroke_width=3, image_size=64),
            "tooltip_html": ep_tooltip,
        }],
        get_icon="icon",
        get_position="[lon, lat]",
        get_size=26,
        size_units="pixels",
        size_min_pixels=26,
        size_max_pixels=26,
        pickable=True,
    ))

# Render map last (in its column).
with col_map:
    map_df = filtered.dropna(subset=["lat", "lon"]).copy()
    if map_df.empty:
        st.info("No listings with coordinates to display.")
    else:
        selected_id = selected_listing["id"] if selected_listing is not None else None

        # Selected listing: theme primary-colour background (matches sliders).
        # Unselected: neutral white with dark border. Same size for both.
        def _listing_icon(row: pd.Series) -> dict:
            if row["id"] == selected_id:
                return emoji_icon("🏡", fill=ACCENT_FILL, stroke=ACCENT_STROKE,
                                  stroke_width=3, image_size=64)
            return emoji_icon("🏠", fill=HOUSE_FILL, stroke=HOUSE_STROKE,
                              stroke_width=2, image_size=64)

        map_df["icon"] = map_df.apply(_listing_icon, axis=1)
        map_df["icon_size"] = 26
        map_df["tooltip_html"] = map_df.apply(_listing_tooltip_html, axis=1)

        base_layers: list[pdk.Layer] = []

        # Both top-2 nearest tube stations across all filtered listings —
        # show them always so the user can see commute context without
        # clicking a listing first. De-duplicated, since the same station
        # is often the nearest for many properties.
        station_names = set()
        for col in ("nearest_station", "nearest_station_2"):
            if col in map_df.columns:
                station_names.update(
                    map_df[col].dropna().astype(str).tolist()
                )
        station_names = sorted(station_names)
        tube_records: list[dict] = []
        for name in station_names:
            info = stations_by_name.get(name)
            if not info:
                continue
            tube_records.append({
                "lat": info["lat"],
                "lon": info["lon"],
                "name": name,
                "icon": emoji_icon("🚇", fill=TUBE_FILL, stroke=TUBE_STROKE,
                                   stroke_width=3, image_size=64),
                "icon_size": 22,
                "tooltip_html": _station_tooltip_html(
                    name, info.get("zone"), info.get("lines", []),
                ),
            })
        if tube_records:
            base_layers.append(pdk.Layer(
                "IconLayer",
                data=tube_records,
                get_icon="icon",
                get_position="[lon, lat]",
                get_size="icon_size",
                size_units="pixels",
                size_scale=1,
                size_min_pixels=22,
                size_max_pixels=22,
                pickable=True,
            ))

        base_layers.append(pdk.Layer(
            "IconLayer",
            id="listings_layer",
            data=map_df,
            get_icon="icon",
            get_position="[lon, lat]",
            get_size="icon_size",
            size_units="pixels",
            size_scale=1,
            size_min_pixels=26,
            size_max_pixels=26,
            pickable=True,
            auto_highlight=True,
        ))

        # Destinations as emoji + coloured circle.
        # Build as list-of-dicts (not DataFrame) — when destinations are a
        # 2-row DataFrame, pydeck sometimes drops `size_units="pixels"` on the
        # IconLayer and the icon gets rendered in geographic units instead,
        # showing up the size of a small country.
        dest_records = [
            {
                "lat": float(d["lat"]),
                "lon": float(d["lon"]),
                "label": d["label"],
                "icon": emoji_icon(d.get("emoji") or "📍",
                                   fill=DEST_FILL, stroke=DEST_STROKE,
                                   stroke_width=3, image_size=64),
                "icon_size": 26,
                "tooltip_html": _destination_tooltip_html(d),
            }
            for d in destinations_cfg
        ]
        if dest_records:
            base_layers.append(pdk.Layer(
                "IconLayer",
                data=dest_records,
                get_icon="icon",
                get_position="[lon, lat]",
                get_size="icon_size",
                size_units="pixels",
                size_scale=1,
                size_min_pixels=26,
                size_max_pixels=26,
                pickable=True,
            ))

        if selected_listing is not None:
            view = pdk.ViewState(
                latitude=float(selected_listing["lat"]),
                longitude=float(selected_listing["lon"]),
                zoom=12.5,
            )
        else:
            view = pdk.ViewState(latitude=map_df["lat"].mean(),
                                 longitude=map_df["lon"].mean(),
                                 zoom=11)

        # Layer order (bottom → top): tube line geometry, commute path lines,
        # listings + halo, destinations, path endpoint emojis on top.
        # Each layer's data carries its own `tooltip_html`, so a single
        # HTML template renders the right card whatever you hover over.
        # The tube-line overlay is gated by the Map Settings toggle below.
        show_tube_lines = st.session_state.get("show_tube_lines", False)
        tube_line_layers: list[pdk.Layer] = []
        tube_records = tube_line_records() if show_tube_lines else []
        if tube_records:
            # Streamlit's bundled deck.gl doesn't ship PathStyleExtension,
            # so we can't draw dashed lines server-side. Fall back to thin
            # semi-transparent solid lines — still reads as a background
            # overlay rather than a primary route.
            tube_line_layers.append(pdk.Layer(
                "PathLayer",
                data=tube_records,
                get_path="path",
                get_color="color",
                get_width=2,
                width_min_pixels=1.5,
                width_max_pixels=3,
                opacity=0.55,
                pickable=False,
            ))
        with st.container(key="map-wrapper"):
            st.pydeck_chart(
                pdk.Deck(
                    layers=tube_line_layers + path_lines + base_layers + path_endpoints,
                    initial_view_state=view,
                    tooltip={
                        "html": "{tooltip_html}",
                        "style": {
                            "backgroundColor": "rgba(28, 28, 28, 0.95)",
                            "color": "#f5f5f5",
                            "padding": "10px 12px",
                            "borderRadius": "8px",
                            "boxShadow": "0 4px 16px rgba(0,0,0,0.35)",
                            "fontFamily": "-apple-system, system-ui, sans-serif",
                            "maxWidth": "300px",
                        },
                    },
                ),
                height=820,
                on_select="rerun",
                selection_mode="single-object",
                key="map_chart",
            )

            # Floating settings overlay — popover anchored to bottom-left of
            # the map via CSS (see `.st-key-map-settings` below).
            with st.container(key="map-settings"):
                with st.popover("⚙", use_container_width=False,
                                help="Map settings"):
                    st.markdown("**Map settings**")
                    st.toggle(
                        "Show tube lines",
                        value=st.session_state.get("show_tube_lines", False),
                        key="show_tube_lines",
                        help="Faint coloured paths showing the TfL network.",
                    )

        st.markdown(
            """
            <style>
            .st-key-map-wrapper { position: relative; }
            .st-key-map-settings {
                position: absolute;
                left: 10px;
                bottom: 30px;          /* clear the deck.gl attribution row */
                z-index: 1000;
            }
            .st-key-map-settings .stPopover > div > button {
                width: 34px; height: 34px;
                min-height: 34px; min-width: 34px;
                padding: 0;
                border-radius: 50%;
                background: rgba(28, 28, 28, 0.85);
                color: #f5f5f5;
                border: 1px solid rgba(255,255,255,0.15);
                box-shadow: 0 2px 8px rgba(0,0,0,0.4);
                font-size: 1.1rem;
                line-height: 1;
            }
            .st-key-map-settings .stPopover > div > button:hover {
                background: rgba(50, 50, 50, 0.95);
            }
            </style>
            """,
            unsafe_allow_html=True,
        )



# ── Table (rendered last so its selection drives the next rerun) ───────────

# Combine each destination's three modes into a single display column:
#   "🚶 24  │  🚲 12  │  🚇 18"
# Missing values render as "—".
_MODE_ICONS = [("walking", "🚶"), ("cycling", "🚲"), ("tube", "🚇")]


def _fmt_commute_cell(row: pd.Series, dest: str) -> str:
    parts: list[str] = []
    for mode, icon in _MODE_ICONS:
        col = f"{dest}_{mode}_min"
        v = row.get(col)
        if v is None or (isinstance(v, float) and pd.isna(v)):
            parts.append(f"{icon} —")
        else:
            parts.append(f"{icon} {v:>3.0f}")
    return "  │  ".join(parts)


for dest in destinations:
    filtered[f"commute_{dest}"] = filtered.apply(
        lambda r, d=dest: _fmt_commute_cell(r, d), axis=1
    )

dest_display_cols = [f"commute_{d}" for d in destinations]
display_cols = [
    "source", "price_pcm", "bedrooms", "bathrooms", "title",
    "nearest_station", "tube_zone", "nearest_station_walk_min",
    "image_url", "last_updated",
] + dest_display_cols + ["url"]
present_cols = [c for c in display_cols if c in filtered.columns]

# Pull each destination's emoji from config so the column header shows it.
_emoji_by_label = {d["label"]: d.get("emoji", "📍") for d in destinations_cfg}


def _commute_header(dest: str) -> str:
    return f"{_emoji_by_label.get(dest, '📍')} {dest}"


st.dataframe(
    filtered[present_cols],
    use_container_width=True,
    column_config={
        "url": st.column_config.LinkColumn("Listing"),
        "image_url": st.column_config.ImageColumn("Image"),
        "price_pcm": st.column_config.NumberColumn("£ / mo", format="£%d"),
        "nearest_station_walk_min": st.column_config.NumberColumn(
            "🚇 Walk to tube", format="%.0f min"
        ),
        "last_updated": st.column_config.TextColumn("Updated"),
        **{
            f"commute_{d}": st.column_config.TextColumn(
                _commute_header(d),
                help="Minutes via walking 🚶 │ cycling 🚲 │ tube 🚇",
                width="medium",
            )
            for d in destinations
        },
    },
    hide_index=True,
    height=380,
    selection_mode="single-row",
    on_select="rerun",
    key="listings_table",
)
