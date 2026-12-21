#!/usr/bin/env python3
"""Road elevation profiles from USGS 3DEP, with bridges and tunnels bridged.

The profiles belong to the road network, not to rides: each stroke of ``network.sqlite`` gets an
elevation every ~5 m along it, read from the 3DEP 1 m bare-earth DEM. They are built once on a
computer for one network version, like the network itself, and stored next to it as
``elevation.sqlite``.

1. Tiles. 3DEP 1 m tiles are 10 km squares. The tiles touched by any ridden stroke are
   downloaded whole (cached under ``pipeline/output/dem/``), so the service sees only which
   squares were fetched, never which roads or rides. Where several projects cover a tile, the
   most recently published value wins at each point.
2. Roads. Every stroke inside those tiles is profiled, ridden or not, from its map geometry only.
   At each sample, the DEM is read at five points across the road (``CROSS_OFFSETS_M``) and the
   median taken, so a road line drawn a few metres off into a ditch or a cut bank still reads the
   road surface.
3. Bridges and tunnels. Bare-earth DEMs remove bridge decks: over a creek the surface drops to
   the water. Wherever the OSM way is tagged ``bridge`` or ``tunnel``, the profile is replaced by a
   straight line between the road just beyond each end (``BRIDGE_MARGIN_M`` past the way's end,
   as OSM bridge ways are often drawn shorter than the deck).
4. Smoothing over ``SMOOTHING_M`` along the road, and a review list (``dips``, found before
   smoothing) of places where the road drops more than ``DIP_DEPTH_M`` below the road on both sides within ``DIP_REACH_M``: an
   untagged bridge or a misdrawn road. They are reported, not changed.

Grades for power analysis come from these profiles rather than the Edge's barometer, which lags
and drifts.

    python -m pipeline.elevation build pipeline/output/network/<version>/network.sqlite \\
        --extract pipeline/output/network/<version>/<extract>.osm.pbf pipeline/output
    python -m pipeline.elevation compare pipeline/output/network/<version>/elevation.sqlite \\
        pipeline/output/network/<version>/network.sqlite pipeline/output/<run dir>

Needs ``rasterio`` (``pip install -r pipeline/requirements-elevation.txt``), which the cluster's
pipeline image does not carry: profiles are built here and travel with the network.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import sqlite3
import sys
import urllib.parse
import urllib.request
import warnings
from array import array
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from pipeline.network import EARTH_RADIUS_M, Network, polyline_lengths, sha256_file

PROFILE_SCHEMA = 1
SAMPLE_SPACING_M = 5.0
CROSS_OFFSETS_M = (-3.0, -1.5, 0.0, 1.5, 3.0)
MIN_CROSS_VALUES = 3
BRIDGE_MARGIN_M = 10.0
SMOOTHING_M = 25.0
DIP_DEPTH_M = 3.0
DIP_REACH_M = 40.0

DATASET_1M = "Digital Elevation Model (DEM) 1 meter"
TNM_PRODUCTS_URL = "https://tnmaccess.nationalmap.gov/api/v1/products"
# A tile query covers the ridden area padded by this much, so the request names a wide area
# rather than the outline of the rides.
QUERY_PAD_DEG = 0.15
USER_AGENT = "randosense-pipeline"

FLAG_DEM = 0
FLAG_BRIDGE = 1
FLAG_TUNNEL = 2
FLAG_NO_DATA = 255
# Values below this are a tile's no-data fill (3DEP uses -999999).
MIN_VALID_ELEVATION_M = -500.0

DEFAULT_DEM_DIR = Path("pipeline/output/dem")


def parameters() -> dict[str, Any]:
    return {
        "profile_schema": PROFILE_SCHEMA,
        "sample_spacing_m": SAMPLE_SPACING_M,
        "cross_offsets_m": list(CROSS_OFFSETS_M),
        "min_cross_values": MIN_CROSS_VALUES,
        "bridge_margin_m": BRIDGE_MARGIN_M,
        "smoothing_m": SMOOTHING_M,
        "dip_depth_m": DIP_DEPTH_M,
        "dip_reach_m": DIP_REACH_M,
    }


# --- tiles ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Tile:
    """One DEM GeoTIFF: where it is, and what it is (for the record of what a build used)."""

    path: Path
    title: str
    published: str
    url: str = ""
    bounds: tuple[float, float, float, float] | None = None  # lon/lat min x, min y, max x, max y


Bounds = tuple[float, float, float, float]


def overlaps(a: Bounds, b: Bounds) -> bool:
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def inside_any(box: Bounds, tiles: Sequence[Bounds]) -> bool:
    """Whether all four corners of ``box`` fall inside some tile (not necessarily the same one)."""
    corners = [(box[0], box[1]), (box[0], box[3]), (box[2], box[1]), (box[2], box[3])]
    return all(any(t[0] <= x <= t[2] and t[1] <= y <= t[3] for t in tiles) for x, y in corners)


def query_products(bounds: Bounds, opener: Callable[[urllib.request.Request], Any] = urllib.request.urlopen
                   ) -> list[dict[str, Any]]:
    """The 3DEP 1 m GeoTIFF products intersecting ``bounds`` (lon/lat), from The National Map."""
    items: list[dict[str, Any]] = []
    offset = 0
    while True:
        query = urllib.parse.urlencode({
            "datasets": DATASET_1M, "prodFormats": "GeoTIFF", "outputFormat": "JSON",
            "bbox": ",".join(f"{v:.2f}" for v in bounds), "max": 100, "offset": offset,
        })
        request = urllib.request.Request(f"{TNM_PRODUCTS_URL}?{query}", headers={"User-Agent": USER_AGENT})
        with opener(request) as response:
            page = json.load(response)
        items += page.get("items", [])
        offset += len(page.get("items", []))
        if not page.get("items") or offset >= int(page.get("total", 0)):
            return items


def product_bounds(item: dict[str, Any]) -> Bounds:
    box = item["boundingBox"]
    return (float(box["minX"]), float(box["minY"]), float(box["maxX"]), float(box["maxY"]))


def select_products(items: Sequence[dict[str, Any]], stroke_boxes: Iterable[Bounds]) -> list[dict[str, Any]]:
    """The products whose footprint touches any of ``stroke_boxes``, newest first (ties by title,
    so the choice is repeatable)."""
    boxes = list(stroke_boxes)
    chosen = [item for item in items if any(overlaps(product_bounds(item), box) for box in boxes)]
    return sorted(chosen, key=lambda item: (item.get("publicationDate", ""), item["title"]), reverse=True)


def download(item: dict[str, Any], dem_dir: Path,
             opener: Callable[[urllib.request.Request], Any] = urllib.request.urlopen,
             log: Callable[[str], None] = print) -> Tile:
    """Download a product unless it is already cached complete (by size)."""
    name = item["downloadURL"].rsplit("/", 1)[-1]
    path = dem_dir / name
    size = int(item.get("sizeInBytes") or 0)
    if not (path.exists() and (size == 0 or path.stat().st_size == size)):
        dem_dir.mkdir(parents=True, exist_ok=True)
        partial = path.with_suffix(".partial")
        request = urllib.request.Request(item["downloadURL"], headers={"User-Agent": USER_AGENT})
        log(f"downloading {name} ({size / 1e6:,.0f} MB)")
        with opener(request) as response, partial.open("wb") as target:
            while chunk := response.read(1 << 20):
                target.write(chunk)
        if size and partial.stat().st_size != size:
            raise OSError(f"{name}: downloaded {partial.stat().st_size} bytes, expected {size}")
        partial.rename(path)
    return Tile(path, item["title"], item.get("publicationDate", ""), item["downloadURL"], product_bounds(item))


# --- strokes ----------------------------------------------------------------------------------


def stroke_boxes(network_path: Path) -> dict[int, Bounds]:
    """Every stroke's lon/lat bounding box, from one pass over the ways."""
    boxes: dict[int, list[float]] = {}
    connection = sqlite3.connect(f"file:{network_path}?mode=ro", uri=True)
    try:
        for stroke_id, blob in connection.execute("SELECT stroke_id, coords FROM ways"):
            coords = np.frombuffer(blob, dtype=np.float64)
            lats, lons = coords[0::2], coords[1::2]
            box = [float(lons.min()), float(lats.min()), float(lons.max()), float(lats.max())]
            if stroke_id in boxes:
                old = boxes[stroke_id]
                box = [min(old[0], box[0]), min(old[1], box[1]), max(old[2], box[2]), max(old[3], box[3])]
            boxes[stroke_id] = box
    finally:
        connection.close()
    return {k: (v[0], v[1], v[2], v[3]) for k, v in boxes.items()}


@dataclass
class StrokeLine:
    stroke_id: int
    length_m: float
    # (way ID, start and end position along the stroke)
    members: list[tuple[int, float, float]]
    lats: np.ndarray
    lons: np.ndarray
    along: np.ndarray  # position along the stroke at each vertex


def stroke_lines(network_path: Path, stroke_ids: set[int]) -> dict[int, StrokeLine]:
    """The polyline of each stroke in ``stroke_ids``, its ways in stroke order and direction."""
    parts: dict[int, list[tuple[float, int, bool, float, bytes]]] = {}
    connection = sqlite3.connect(f"file:{network_path}?mode=ro", uri=True)
    try:
        lengths = dict(connection.execute("SELECT stroke_id, length_m FROM strokes"))
        for row in connection.execute("SELECT way_id, stroke_id, stroke_offset_m, reversed, length_m, coords FROM ways"):
            if row[1] in stroke_ids:
                parts.setdefault(row[1], []).append((row[2], row[0], bool(row[3]), row[4], row[5]))
    finally:
        connection.close()
    lines = {}
    for stroke_id, ways in parts.items():
        ways.sort()
        lats: list[float] = []
        lons: list[float] = []
        along: list[float] = []
        members = []
        for offset, way_id, reversed_, length, blob in ways:
            coords = array("d")
            coords.frombytes(blob)
            points = [(coords[i], coords[i + 1]) for i in range(0, len(coords), 2)]
            if reversed_:
                points.reverse()
            flat = [v for p in points for v in p]
            cumulative = polyline_lengths(flat)
            members.append((way_id, offset, offset + length))
            for (lat, lon), distance in zip(points, cumulative):
                if lats and distance == 0.0 and lat == lats[-1] and lon == lons[-1]:
                    continue  # the shared node between consecutive ways
                lats.append(lat)
                lons.append(lon)
                along.append(offset + distance)
        lines[stroke_id] = StrokeLine(stroke_id, float(lengths[stroke_id]), members,
                                      np.array(lats), np.array(lons), np.array(along))
    return lines


def sample_points(line: StrokeLine) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Sample positions along the stroke and the lat/lon of each cross-road point:
    (positions, lats[sample, offset], lons[sample, offset], spacing)."""
    count = max(2, round(line.length_m / SAMPLE_SPACING_M) + 1)
    positions = np.linspace(0.0, line.length_m, count)
    along = line.along
    if along[-1] <= 0:
        along = np.linspace(0.0, max(line.length_m, 1e-9), len(along))
    lat = np.interp(positions, along, line.lats)
    lon = np.interp(positions, along, line.lons)
    # Local direction from the vertex segment each sample falls on.
    index = np.clip(np.searchsorted(along, positions, side="right") - 1, 0, len(along) - 2)
    cos_lat = np.cos(np.radians(lat))
    east = np.radians(line.lons[index + 1] - line.lons[index]) * cos_lat * EARTH_RADIUS_M
    north = np.radians(line.lats[index + 1] - line.lats[index]) * EARTH_RADIUS_M
    norm = np.hypot(east, north)
    norm[norm == 0] = 1.0
    # Unit vector to the left of travel: (-north, east).
    left_e, left_n = -north / norm, east / norm
    offsets = np.array(CROSS_OFFSETS_M)
    lats = lat[:, None] + np.degrees(left_n[:, None] * offsets[None, :] / EARTH_RADIUS_M)
    lons = lon[:, None] + np.degrees(left_e[:, None] * offsets[None, :] / (EARTH_RADIUS_M * cos_lat[:, None]))
    return positions, lats, lons, np.array(positions[1] - positions[0])


# --- reading the DEM --------------------------------------------------------------------------


def read_dem(tiles: Sequence[Tile], lats: np.ndarray, lons: np.ndarray, log: Callable[[str], None] = print
             ) -> np.ndarray:
    """Elevation (m) at each point, NaN where no tile has data. ``tiles`` come newest first; a
    point takes the first tile with a value there."""
    import rasterio
    from rasterio.warp import transform

    values = np.full(lats.shape, np.nan)
    flat_lat, flat_lon = lats.ravel(), lons.ravel()
    result = values.ravel()
    for tile in tiles:
        missing = np.flatnonzero(np.isnan(result))
        if not len(missing):
            break
        with rasterio.open(tile.path) as dataset:
            xs, ys = transform("EPSG:4326", dataset.crs, flat_lon[missing].tolist(), flat_lat[missing].tolist())
            inverse = ~dataset.transform
            xs, ys = np.asarray(xs), np.asarray(ys)
            cols = np.floor(inverse.a * xs + inverse.b * ys + inverse.c).astype(np.int64)
            rows = np.floor(inverse.d * xs + inverse.e * ys + inverse.f).astype(np.int64)
            inside = (rows >= 0) & (rows < dataset.height) & (cols >= 0) & (cols < dataset.width)
            if not inside.any():
                continue
            r0, r1 = int(rows[inside].min()), int(rows[inside].max()) + 1
            c0, c1 = int(cols[inside].min()), int(cols[inside].max()) + 1
            window = rasterio.windows.Window(c0, r0, c1 - c0, r1 - r0)
            band = dataset.read(1, window=window)  # float32; a full 1 m tile is ~400 MB
            picked = band[rows[inside] - r0, cols[inside] - c0].astype(np.float64)
            del band
            if dataset.nodata is not None:
                picked[picked == dataset.nodata] = np.nan
            picked[picked < MIN_VALID_ELEVATION_M] = np.nan
            result[missing[inside]] = picked
            log(f"  {tile.path.name}: {int(np.isfinite(picked).sum()):,} points")
    return result.reshape(lats.shape)


# --- profiles ---------------------------------------------------------------------------------


def cross_median(values: np.ndarray) -> np.ndarray:
    """Median across the road at each sample; NaN with fewer than ``MIN_CROSS_VALUES`` values."""
    valid = np.isfinite(values).sum(axis=1)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)  # all-NaN rows: no data there
        median = np.nanmedian(values, axis=1) if values.size else values
    return np.where(valid >= MIN_CROSS_VALUES, median, np.nan)


def spans(members: Sequence[tuple[int, float, float]], tagged: set[int], length_m: float) -> list[tuple[float, float]]:
    """Stroke positions covered by tagged ways, widened by ``BRIDGE_MARGIN_M`` and merged."""
    out: list[list[float]] = []
    for way_id, start, end in members:
        if way_id not in tagged:
            continue
        lo, hi = max(0.0, start - BRIDGE_MARGIN_M), min(length_m, end + BRIDGE_MARGIN_M)
        if out and lo <= out[-1][1]:
            out[-1][1] = max(out[-1][1], hi)
        else:
            out.append([lo, hi])
    return [(a, b) for a, b in out]


def bridge_profile(positions: np.ndarray, raw: np.ndarray, members: Sequence[tuple[int, float, float]],
                   bridges: set[int], tunnels: set[int], length_m: float) -> tuple[np.ndarray, np.ndarray]:
    """Replace bridge and tunnel spans with a straight line between the road beyond each end."""
    elevation = raw.copy()
    flags = np.where(np.isfinite(raw), FLAG_DEM, FLAG_NO_DATA).astype(np.uint8)
    for tagged, flag in ((bridges, FLAG_BRIDGE), (tunnels, FLAG_TUNNEL)):
        for lo, hi in spans(members, tagged, length_m):
            inside = (positions >= lo) & (positions <= hi)
            before = np.flatnonzero((positions < lo) & np.isfinite(raw))
            after = np.flatnonzero((positions > hi) & np.isfinite(raw))
            anchors = ([before[-1]] if len(before) else []) + ([after[0]] if len(after) else [])
            flags[inside] = flag
            if len(anchors) == 2:
                elevation[inside] = np.interp(positions[inside], positions[anchors], raw[anchors])
            elif len(anchors) == 1:
                elevation[inside] = raw[anchors[0]]  # a bridge at the end of the road: level
            else:
                elevation[inside] = np.nan
    return elevation, flags


def smooth(values: np.ndarray, spacing: float) -> np.ndarray:
    """Centred moving average over ``SMOOTHING_M``, ignoring missing samples."""
    half = max(0, int(round(SMOOTHING_M / spacing / 2))) if spacing > 0 else 0
    half = min(half, (len(values) - 1) // 2)  # a road shorter than the window
    if half == 0:
        return values.copy()
    valid = np.isfinite(values)
    filled = np.where(valid, values, 0.0)
    kernel = np.ones(2 * half + 1)
    total = np.convolve(filled, kernel, mode="same")
    count = np.convolve(valid.astype(float), kernel, mode="same")
    with np.errstate(all="ignore"):
        out = total / count
    out[~valid] = np.nan
    return out


def find_dips(positions: np.ndarray, elevation: np.ndarray, flags: np.ndarray) -> list[tuple[float, float]]:
    """(position, depth) of the deepest point of each place where the road sits more than
    ``DIP_DEPTH_M`` below the road on both sides within ``DIP_REACH_M``: likely an untagged
    bridge or a road drawn over a ditch. Bridged spans are skipped."""
    dips: list[tuple[float, float]] = []
    current: tuple[float, float] | None = None
    for i, (position, z) in enumerate(zip(positions, elevation)):
        depth = 0.0
        if np.isfinite(z) and flags[i] == FLAG_DEM:
            left = elevation[(positions >= position - DIP_REACH_M) & (positions < position)]
            right = elevation[(positions > position) & (positions <= position + DIP_REACH_M)]
            left, right = left[np.isfinite(left)], right[np.isfinite(right)]
            if len(left) and len(right):
                depth = min(left.max(), right.max()) - z
        if depth > DIP_DEPTH_M:
            if current is None or depth > current[1]:
                current = (float(position), float(depth))
        elif current is not None:
            dips.append(current)
            current = None
    if current is not None:
        dips.append(current)
    return dips


@dataclass
class Profile:
    stroke_id: int
    spacing_m: float
    raw: np.ndarray        # cross-road median of the DEM, before bridges and smoothing
    elevation: np.ndarray  # bridged and smoothed
    flags: np.ndarray
    dips: list[tuple[float, float]]


def build_profile(line: StrokeLine, values: np.ndarray, positions: np.ndarray, spacing: float,
                  bridges: set[int], tunnels: set[int]) -> Profile:
    raw = cross_median(values)
    bridged, flags = bridge_profile(positions, raw, line.members, bridges, tunnels, line.length_m)
    elevation = smooth(bridged, spacing)
    # Dips are found before smoothing, which would halve a narrow creek crossing.
    return Profile(line.stroke_id, spacing, raw, elevation, flags, find_dips(positions, bridged, flags))


# --- OSM tags ---------------------------------------------------------------------------------


def bridge_and_tunnel_ways(extract: Path) -> tuple[set[int], set[int]]:
    """Highway ways tagged as bridges and as tunnels (any value but ``no``; a building passage
    is at ground level, so it is not a tunnel here)."""
    import osmium

    bridges: set[int] = set()
    tunnels: set[int] = set()

    class Reader(osmium.SimpleHandler):
        def way(self, way: osmium.osm.Way) -> None:
            if way.tags.get("highway") is None:
                return
            if way.tags.get("bridge", "no") != "no":
                bridges.add(way.id)
            if way.tags.get("tunnel", "no") not in ("no", "building_passage"):
                tunnels.add(way.id)

    Reader().apply_file(str(extract))
    return bridges, tunnels


# --- output -----------------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE profiles (
    stroke_id INTEGER PRIMARY KEY,
    spacing_m REAL NOT NULL,
    sample_count INTEGER NOT NULL,
    elevation BLOB NOT NULL,      -- float32 metres (NAVD88), NaN where there is no data
    raw_elevation BLOB NOT NULL,  -- the same before bridges and smoothing, for checks
    flags BLOB NOT NULL           -- uint8 per sample: 0 DEM, 1 bridge, 2 tunnel, 255 no data
);
CREATE TABLE dips (
    stroke_id INTEGER NOT NULL,
    position_m REAL NOT NULL,
    depth_m REAL NOT NULL
);
"""


def profile_version(network_version: str, tiles: Sequence[Tile], extract_sha256: str) -> str:
    payload = json.dumps({"network": network_version, "extract": extract_sha256, "parameters": parameters(),
                          "tiles": [[t.title, t.published] for t in tiles]}, sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def build_profiles(network_path: Path, extract: Path, tiles: Sequence[Tile], stroke_ids: set[int],
                   output_path: Path, log: Callable[[str], None] = print) -> dict[str, Any]:
    """Profile ``stroke_ids`` from ``tiles`` (newest first) into ``output_path``. Returns a summary."""
    network = Network(network_path)
    version = network.version
    network.close()
    bridges, tunnels = bridge_and_tunnel_ways(extract)
    lines = stroke_lines(network_path, stroke_ids)
    log(f"{len(lines):,} strokes, {sum(l.length_m for l in lines.values()) / 1000:,.0f} km of road")

    sampled = {sid: sample_points(line) for sid, line in lines.items()}
    order = sorted(sampled)
    all_lats = np.concatenate([sampled[s][1] for s in order]) if order else np.empty((0, len(CROSS_OFFSETS_M)))
    all_lons = np.concatenate([sampled[s][2] for s in order]) if order else np.empty((0, len(CROSS_OFFSETS_M)))
    values = read_dem(tiles, all_lats, all_lons, log) if order else all_lats

    extract_sha256 = sha256_file(extract)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    partial = output_path.with_suffix(".partial")
    partial.unlink(missing_ok=True)
    connection = sqlite3.connect(partial)
    summary = {"strokes": 0, "samples": 0, "no_data": 0, "bridge_samples": 0, "tunnel_samples": 0,
               "bridged_strokes": 0, "dips": 0}
    try:
        connection.executescript(SCHEMA)
        start = 0
        for stroke_id in order:
            positions, lats, _, spacing = sampled[stroke_id]
            chunk = values[start:start + len(lats)]
            start += len(lats)
            profile = build_profile(lines[stroke_id], chunk, positions, float(spacing), bridges, tunnels)
            connection.execute("INSERT INTO profiles VALUES (?, ?, ?, ?, ?, ?)", (
                stroke_id, profile.spacing_m, len(positions), profile.elevation.astype(np.float32).tobytes(),
                profile.raw.astype(np.float32).tobytes(), profile.flags.tobytes()))
            connection.executemany("INSERT INTO dips VALUES (?, ?, ?)",
                                   [(stroke_id, round(p, 1), round(d, 2)) for p, d in profile.dips])
            summary["strokes"] += 1
            summary["samples"] += len(positions)
            summary["no_data"] += int((profile.flags == FLAG_NO_DATA).sum())
            summary["bridge_samples"] += int((profile.flags == FLAG_BRIDGE).sum())
            summary["tunnel_samples"] += int((profile.flags == FLAG_TUNNEL).sum())
            summary["bridged_strokes"] += int(bool((profile.flags == FLAG_BRIDGE).any()))
            summary["dips"] += len(profile.dips)
        meta = {
            "version": profile_version(version, tiles, extract_sha256),
            "network_version": version,
            "extract_sha256": extract_sha256,
            "parameters": json.dumps(parameters(), sort_keys=True),
            "tiles": json.dumps([{"title": t.title, "published": t.published, "url": t.url,
                                  "file": t.path.name, "sha256": sha256_file(t.path)} for t in tiles]),
            "summary": json.dumps(summary, sort_keys=True),
        }
        connection.executemany("INSERT INTO meta VALUES (?, ?)", sorted(meta.items()))
        connection.commit()
    finally:
        connection.close()
    partial.replace(output_path)
    return summary


# --- reading profiles -------------------------------------------------------------------------


class Elevation:
    """Read access to ``elevation.sqlite``: elevation and grade at a position along a stroke."""

    def __init__(self, path: Path) -> None:
        self._connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        self.meta = dict(self._connection.execute("SELECT key, value FROM meta"))
        self.network_version = self.meta["network_version"]
        self._cache: dict[int, tuple[float, np.ndarray, np.ndarray, np.ndarray] | None] = {}

    def close(self) -> None:
        self._connection.close()

    def profile(self, stroke_id: int) -> tuple[float, np.ndarray, np.ndarray, np.ndarray] | None:
        """(spacing, elevation, raw elevation, flags), or None if the stroke has no profile."""
        if stroke_id not in self._cache:
            row = self._connection.execute(
                "SELECT spacing_m, elevation, raw_elevation, flags FROM profiles WHERE stroke_id = ?",
                (stroke_id,)).fetchone()
            self._cache[stroke_id] = None if row is None else (
                row[0], np.frombuffer(row[1], dtype=np.float32).astype(np.float64),
                np.frombuffer(row[2], dtype=np.float32).astype(np.float64), np.frombuffer(row[3], dtype=np.uint8))
        return self._cache[stroke_id]

    def at(self, stroke_id: int, position_m: float, raw: bool = False) -> tuple[float, int] | None:
        """(elevation, flag) at a position along the stroke, linearly interpolated."""
        profile = self.profile(stroke_id)
        if profile is None:
            return None
        spacing, elevation, raw_elevation, flags = profile
        values = raw_elevation if raw else elevation
        x = min(max(position_m / spacing, 0.0), len(values) - 1.0)
        i = min(int(x), len(values) - 2)
        t = x - i
        z = values[i] * (1 - t) + values[i + 1] * t
        flag = int(flags[i if t < 0.5 else i + 1])
        return (float(z), flag) if math.isfinite(z) else None

    def grade(self, stroke_id: int, position_m: float, direction: str, baseline_m: float = 25.0) -> float | None:
        """Rise over run across ``baseline_m`` centred on the position, in the direction of
        travel (``f`` along the stroke, ``r`` against it)."""
        before = self.at(stroke_id, position_m - baseline_m / 2)
        after = self.at(stroke_id, position_m + baseline_m / 2)
        if before is None or after is None:
            return None
        slope = (after[0] - before[0]) / baseline_m
        return slope if direction == "f" else -slope


# --- checking against a ride ------------------------------------------------------------------


def compare_ride(elevation: Elevation, network: Network, run_dir: Path) -> dict[str, Any]:
    """How the profiles agree with the Edge's barometric altitude on one ride. Aggregates only."""
    silver = {r["timestamp"]: r for r in csv.DictReader((run_dir / "silver_records.csv").open())}
    rows = []
    for record in csv.DictReader((run_dir / "matched_records.csv").open()):
        base = silver.get(record["timestamp"])
        if not base or not record.get("way_id") or not record.get("matched_latitude_deg"):
            continue
        try:
            altitude, distance = float(base["altitude_m"]), float(base["distance_m"])
        except (TypeError, ValueError):
            continue
        located = network.locate(int(record["way_id"]), float(record["matched_latitude_deg"]),
                                 float(record["matched_longitude_deg"]))
        if located is None:
            continue
        way, position, _ = located
        smoothed = elevation.at(way.stroke_id, position)
        raw = elevation.at(way.stroke_id, position, raw=True)
        if smoothed is None:
            continue
        rows.append({"baro": altitude, "dem": smoothed[0], "raw": raw[0] if raw else math.nan,
                     "flag": smoothed[1], "distance": distance})
    if len(rows) < 10:
        return {"records": len(rows)}
    baro = np.array([r["baro"] for r in rows])
    dem = np.array([r["dem"] for r in rows])
    raw = np.array([r["raw"] for r in rows])
    distance = np.array([r["distance"] for r in rows])
    flags = np.array([r["flag"] for r in rows])
    offset = float(np.median(baro - dem))
    residual = baro - offset - dem

    def grades(z: np.ndarray, step: float = 50.0) -> np.ndarray:
        marks = np.arange(distance[0], distance[-1], step)
        idx = np.searchsorted(distance, marks)
        idx = idx[idx < len(z)]
        return np.diff(z[idx]) / np.maximum(np.diff(distance[idx]), 1.0)

    g_baro, g_dem = grades(baro), grades(dem)
    on_bridge = flags == FLAG_BRIDGE

    def climb(z: np.ndarray) -> float:
        rises = np.diff(z)
        return float(rises[rises > 0].sum())

    return {
        "records": len(rows),
        "barometer_minus_dem_m": round(offset, 1),
        "residual_rms_m": round(float(np.sqrt(np.mean(residual ** 2))), 2),
        "grade_correlation_50m": round(float(np.corrcoef(g_baro, g_dem)[0, 1]), 3) if len(g_dem) > 2 else None,
        "grade_rms_difference_pct_50m": round(float(np.sqrt(np.mean((g_baro - g_dem) ** 2))) * 100, 2)
        if len(g_dem) > 2 else None,
        "climb_barometer_m": round(climb(baro), 0),
        "climb_dem_m": round(climb(dem), 0),
        "bridge_records": int(on_bridge.sum()),
        "bridge_raw_error_m": round(float(np.nanmean(np.abs(baro[on_bridge] - offset - raw[on_bridge]))), 2)
        if on_bridge.any() else None,
        "bridge_fixed_error_m": round(float(np.mean(np.abs(residual[on_bridge]))), 2) if on_bridge.any() else None,
    }


# --- command line -----------------------------------------------------------------------------


def ridden_strokes(output_dir: Path, network_version: str) -> set[int]:
    strokes: set[int] = set()
    for path in output_dir.glob("*-*/segment_passes.csv"):
        for row in csv.DictReader(path.open()):
            if row.get("network_version") == network_version:
                strokes.add(int(row["stroke_id"]))
    return strokes


def build(network_path: Path, extract: Path, output_dir: Path, dem_dir: Path,
          log: Callable[[str], None] = print) -> Path:
    network = Network(network_path)
    version = network.version
    network.close()
    ridden = ridden_strokes(output_dir, version)
    if not ridden:
        raise ValueError(f"no segment passes on network {version} under {output_dir}")
    boxes = stroke_boxes(network_path)
    ridden_boxes = [boxes[s] for s in ridden if s in boxes]
    area = (min(b[0] for b in ridden_boxes) - QUERY_PAD_DEG, min(b[1] for b in ridden_boxes) - QUERY_PAD_DEG,
            max(b[2] for b in ridden_boxes) + QUERY_PAD_DEG, max(b[3] for b in ridden_boxes) + QUERY_PAD_DEG)
    products = select_products(query_products(area), ridden_boxes)
    log(f"{len(ridden)} ridden strokes touch {len(products)} 3DEP 1 m products")
    tiles = [download(item, dem_dir, log=log) for item in products]
    footprints = [t.bounds for t in tiles if t.bounds]
    region = {s for s, box in boxes.items() if inside_any(box, footprints)} | ridden
    output_path = network_path.parent / "elevation.sqlite"
    summary = build_profiles(network_path, extract, tiles, region, output_path, log)
    log(f"profiles: {summary['strokes']:,} strokes, {summary['samples']:,} samples "
        f"({summary['no_data']:,} without data); bridges on {summary['bridged_strokes']:,} strokes "
        f"({summary['bridge_samples']:,} samples), tunnels {summary['tunnel_samples']:,} samples; "
        f"{summary['dips']:,} dips to review -> {output_path}")
    return output_path


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("build", help="download tiles and profile the roads in them")
    command.add_argument("network", type=Path, help="network.sqlite")
    command.add_argument("output_dir", type=Path, nargs="?", default=Path("pipeline/output"),
                         help="run directories whose passes say which tiles to fetch")
    command.add_argument("--extract", type=Path, required=True, help="the OSM extract the network was built from")
    command.add_argument("--dem-dir", type=Path, default=DEFAULT_DEM_DIR)
    command = commands.add_parser("compare", help="check profiles against a ride's barometric altitude")
    command.add_argument("elevation", type=Path)
    command.add_argument("network", type=Path)
    command.add_argument("run_dirs", type=Path, nargs="+")
    args = parser.parse_args(argv)
    if args.command == "build":
        try:
            build(args.network, args.extract, args.output_dir, args.dem_dir)
        except (OSError, ValueError) as error:
            parser.error(str(error))
    else:
        elevation, network = Elevation(args.elevation), Network(args.network)
        try:
            if elevation.network_version != network.version:
                parser.error(f"profiles are for network {elevation.network_version}, not {network.version}")
            for run_dir in args.run_dirs:
                print(run_dir.name.split("-")[0], json.dumps(compare_ride(elevation, network, run_dir)))
        finally:
            elevation.close()
            network.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
