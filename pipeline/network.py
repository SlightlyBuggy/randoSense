#!/usr/bin/env python3
"""Build a versioned, map-derived road segmentation from an OpenStreetMap extract.

Segments depend only on the OSM extract and the parameters below, never on rides, so each ride
can be placed on them independently and a location always falls in the same segment.

1. Read every routable ``highway=*`` way.
2. Join ways end to end into *strokes*: at each node, the way ends meeting there are paired by
   smallest deflection angle (at most ``MAX_DEFLECTION_DEG``), best pairs first. Short ways such
   as bridges and crossings join the road or trail they continue. Ways passing through a node,
   T-junction stems, and sharp turns do not join.
3. Cut each stroke into ``round(length / TARGET_SEGMENT_LENGTH_M)`` equal segments. Every segment
   exists in both directions of travel.

The result is a SQLite file at ``<output-root>/<version>/network.sqlite``. The version is a hash
of the extract's bytes and the parameters; segment IDs are only comparable within one version.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sqlite3
from array import array
from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

import osmium

SEGMENTATION_SCHEMA = 1
TARGET_SEGMENT_LENGTH_M = 75.0
MAX_DEFLECTION_DEG = 45.0
# End bearings are measured to the point this far along the way, so tiny node offsets right at
# a junction do not decide the angle.
BEARING_SAMPLE_M = 15.0
EARTH_RADIUS_M = 6371008.8
EXCLUDED_HIGHWAYS = frozenset(
    {
        "abandoned",
        "bus_guideway",
        "construction",
        "corridor",
        "disused",
        "elevator",
        "escape",
        "motorway",
        "motorway_link",
        "no",
        "platform",
        "proposed",
        "raceway",
        "razed",
        "rest_area",
        "services",
        "steps",
    }
)


def parameters() -> dict[str, object]:
    return {
        "segmentation_schema": SEGMENTATION_SCHEMA,
        "target_segment_length_m": TARGET_SEGMENT_LENGTH_M,
        "max_deflection_deg": MAX_DEFLECTION_DEG,
        "bearing_sample_m": BEARING_SAMPLE_M,
        "excluded_highways": sorted(EXCLUDED_HIGHWAYS),
    }


# --- geometry ---------------------------------------------------------------------------------


def step_m(lat1: float, lon1: float, lat2: float, lon2: float) -> tuple[float, float]:
    """East/north offset in metres between two nearby points (equirectangular)."""
    mean_lat = math.radians((lat1 + lat2) / 2)
    east = math.radians(lon2 - lon1) * math.cos(mean_lat) * EARTH_RADIUS_M
    north = math.radians(lat2 - lat1) * EARTH_RADIUS_M
    return east, north


def polyline_lengths(coords: Sequence[float]) -> list[float]:
    """Cumulative distance at each vertex of a flat ``[lat, lon, lat, lon, ...]`` polyline."""
    cumulative = [0.0]
    for i in range(2, len(coords), 2):
        east, north = step_m(coords[i - 2], coords[i - 1], coords[i], coords[i + 1])
        cumulative.append(cumulative[-1] + math.hypot(east, north))
    return cumulative


def end_bearing(coords: Sequence[float], at_end: bool) -> float:
    """Compass bearing (degrees) pointing from one end of a way into the way."""
    count = len(coords) // 2
    order = range(count - 1, -1, -1) if at_end else range(count)
    indices = list(order)
    lat0, lon0 = coords[2 * indices[0]], coords[2 * indices[0] + 1]
    east = north = 0.0
    for index in indices[1:]:
        east, north = step_m(lat0, lon0, coords[2 * index], coords[2 * index + 1])
        if math.hypot(east, north) >= BEARING_SAMPLE_M:
            break
    return math.degrees(math.atan2(east, north)) % 360.0


def deflection(arriving_bearing: float, leaving_bearing: float) -> float:
    difference = abs(arriving_bearing - leaving_bearing) % 360.0
    return min(difference, 360.0 - difference)


def project(coords: Sequence[float], lat: float, lon: float) -> tuple[float, float]:
    """Return (distance along the polyline, distance from it) in metres for a point."""
    lengths = polyline_lengths(coords)
    best = (math.inf, 0.0)
    for i in range(len(lengths) - 1):
        ax, ay = step_m(lat, lon, coords[2 * i], coords[2 * i + 1])
        bx, by = step_m(lat, lon, coords[2 * i + 2], coords[2 * i + 3])
        dx, dy = bx - ax, by - ay
        span = dx * dx + dy * dy
        t = 0.0 if span == 0 else min(1.0, max(0.0, -(ax * dx + ay * dy) / span))
        distance = math.hypot(ax + t * dx, ay + t * dy)
        if distance < best[0]:
            segment_length = lengths[i + 1] - lengths[i]
            best = (distance, lengths[i] + t * segment_length)
    return best[1], best[0]


# --- reading OSM ------------------------------------------------------------------------------


@dataclass
class Way:
    way_id: int
    highway: str
    name: str
    first_node: int
    last_node: int
    coords: array
    length_m: float

    @property
    def closed(self) -> bool:
        return self.first_node == self.last_node


class _WayReader(osmium.SimpleHandler):
    def __init__(self) -> None:
        super().__init__()
        self.ways: dict[int, Way] = {}
        self.skipped_without_locations = 0

    def way(self, way: osmium.osm.Way) -> None:
        highway = way.tags.get("highway")
        if highway is None or highway in EXCLUDED_HIGHWAYS or way.tags.get("area") == "yes":
            return
        if len(way.nodes) < 2:
            return
        coords = array("d")
        try:
            for node in way.nodes:
                coords.append(node.lat)
                coords.append(node.lon)
        except osmium.InvalidLocationError:
            # Ways cut at the extract boundary reference nodes outside it.
            self.skipped_without_locations += 1
            return
        self.ways[way.id] = Way(
            way_id=way.id,
            highway=highway,
            name=way.tags.get("name", ""),
            first_node=way.nodes[0].ref,
            last_node=way.nodes[-1].ref,
            coords=coords,
            length_m=polyline_lengths(coords)[-1],
        )


def read_ways(path: Path) -> tuple[dict[int, Way], int]:
    reader = _WayReader()
    reader.apply_file(str(path), locations=True)
    return reader.ways, reader.skipped_without_locations


# --- strokes ----------------------------------------------------------------------------------

WayEnd = tuple[int, int]  # (way ID, 0 for the first node or 1 for the last node)


def pair_way_ends(ways: dict[int, Way]) -> dict[WayEnd, WayEnd]:
    """Pair way ends meeting at the same node by smallest deflection, best pairs first."""
    ends_at_node: dict[int, list[WayEnd]] = defaultdict(list)
    for way in ways.values():
        if way.closed or way.length_m == 0:
            continue
        ends_at_node[way.first_node].append((way.way_id, 0))
        ends_at_node[way.last_node].append((way.way_id, 1))

    links: dict[WayEnd, WayEnd] = {}
    for node in sorted(ends_at_node):
        ends = sorted(ends_at_node[node])
        if len(ends) < 2:
            continue
        into = {end: end_bearing(ways[end[0]].coords, end[1] == 1) for end in ends}
        candidates = []
        for i, first in enumerate(ends):
            for second in ends[i + 1 :]:
                if first[0] == second[0]:
                    continue
                # Arrive along `first` (opposite of its into-bearing), leave along `second`.
                angle = deflection((into[first] + 180.0) % 360.0, into[second])
                if angle <= MAX_DEFLECTION_DEG:
                    candidates.append((angle, first, second))
        for _, first, second in sorted(candidates):
            if first not in links and second not in links:
                links[first] = second
                links[second] = first
    return links


@dataclass
class Stroke:
    stroke_id: int
    # (way ID, reversed) in travel order along the stroke's forward direction.
    members: list[tuple[int, bool]]
    closed: bool


def build_strokes(ways: dict[int, Way], links: dict[WayEnd, WayEnd]) -> list[Stroke]:
    visited: set[int] = set()
    strokes: list[Stroke] = []

    def walk(way_id: int, exit_end: int) -> Iterator[tuple[int, bool]]:
        """Yield the ways reached by leaving `way_id` through `exit_end`."""
        current, end = way_id, exit_end
        while (current, end) in links:
            next_way, entry_end = links[(current, end)]
            if next_way in visited:
                return
            visited.add(next_way)
            yield next_way, entry_end == 1
            current, end = next_way, 1 - entry_end

    for way_id in sorted(ways):
        if way_id in visited:
            continue
        visited.add(way_id)
        forward = list(walk(way_id, 1))
        backward = list(walk(way_id, 0))
        # Ways found walking backward were entered against stroke direction: flip them.
        members = [(w, not reversed_) for w, reversed_ in reversed(backward)]
        members += [(way_id, False)] + forward
        first_way, first_reversed = members[0]
        last_way, last_reversed = members[-1]
        # Closed only if the last way's exit end is linked back to the first way's entry end.
        if len(members) == 1:
            closed = ways[way_id].closed
        else:
            closed = links.get((last_way, 0 if last_reversed else 1)) == (
                first_way,
                1 if first_reversed else 0,
            )

        # Canonical form: the lowest way ID runs along its own node order and, for a closed
        # stroke, comes first. This makes the result independent of where the walk began.
        lowest = min(range(len(members)), key=lambda i: members[i][0])
        if members[lowest][1]:
            members = [(w, not r) for w, r in reversed(members)]
            lowest = len(members) - 1 - lowest
        if closed:
            members = members[lowest:] + members[:lowest]
        strokes.append(Stroke(min(w for w, _ in members), members, closed))
    return strokes


# --- output -----------------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE strokes (
    stroke_id INTEGER PRIMARY KEY,
    length_m REAL NOT NULL,
    segment_count INTEGER NOT NULL,
    way_count INTEGER NOT NULL,
    closed INTEGER NOT NULL
);
CREATE TABLE ways (
    way_id INTEGER PRIMARY KEY,
    stroke_id INTEGER NOT NULL,
    stroke_offset_m REAL NOT NULL,
    reversed INTEGER NOT NULL,
    length_m REAL NOT NULL,
    highway TEXT NOT NULL,
    name TEXT NOT NULL,
    coords BLOB NOT NULL
);
"""


def segment_count(length_m: float) -> int:
    return max(1, round(length_m / TARGET_SEGMENT_LENGTH_M))


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def network_version(source_sha256: str) -> str:
    payload = json.dumps({"source": source_sha256, "parameters": parameters()}, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def build_network(osm_path: Path, output_root: Path) -> Path:
    source_sha256 = sha256_file(osm_path)
    version = network_version(source_sha256)
    output_directory = output_root / version
    database_path = output_directory / "network.sqlite"
    if database_path.exists():
        return database_path

    ways, skipped = read_ways(osm_path)
    strokes = build_strokes(ways, pair_way_ends(ways))

    output_directory.mkdir(parents=True, exist_ok=True)
    partial_path = database_path.with_suffix(".partial")
    partial_path.unlink(missing_ok=True)
    connection = sqlite3.connect(partial_path)
    try:
        connection.executescript(SCHEMA)
        way_rows = []
        stroke_rows = []
        for stroke in strokes:
            offset = 0.0
            for way_id, reversed_ in stroke.members:
                way = ways[way_id]
                way_rows.append(
                    (way_id, stroke.stroke_id, offset, int(reversed_), way.length_m,
                     way.highway, way.name, way.coords.tobytes())
                )
                offset += way.length_m
            stroke_rows.append(
                (stroke.stroke_id, offset, segment_count(offset), len(stroke.members),
                 int(stroke.closed))
            )
        connection.executemany("INSERT INTO ways VALUES (?, ?, ?, ?, ?, ?, ?, ?)", way_rows)
        connection.executemany("INSERT INTO strokes VALUES (?, ?, ?, ?, ?)", stroke_rows)
        meta = {
            "version": version,
            "source_file": osm_path.name,
            "source_sha256": source_sha256,
            "parameters": json.dumps(parameters(), sort_keys=True),
            "way_count": str(len(ways)),
            "stroke_count": str(len(strokes)),
            "segment_count_per_direction": str(sum(row[2] for row in stroke_rows)),
            "ways_skipped_without_locations": str(skipped),
        }
        connection.executemany("INSERT INTO meta VALUES (?, ?)", sorted(meta.items()))
        connection.commit()
    finally:
        connection.close()
    partial_path.rename(database_path)
    return database_path


# --- reading the network ----------------------------------------------------------------------


@dataclass(frozen=True)
class NetworkWay:
    way_id: int
    stroke_id: int
    stroke_offset_m: float
    reversed: bool
    length_m: float
    coords: array


@dataclass(frozen=True)
class NetworkStroke:
    stroke_id: int
    length_m: float
    segment_count: int
    closed: bool

    @property
    def segment_length_m(self) -> float:
        return self.length_m / self.segment_count

    def segment_index(self, position_m: float) -> int:
        if self.segment_length_m <= 0:
            return 0
        return min(self.segment_count - 1, max(0, math.floor(position_m / self.segment_length_m)))


class Network:
    """Read access to a built ``network.sqlite``, with per-way and per-stroke caches."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        self.meta = dict(self._connection.execute("SELECT key, value FROM meta"))
        self.version = self.meta["version"]
        self._ways: dict[int, NetworkWay | None] = {}
        self._strokes: dict[int, NetworkStroke] = {}

    def close(self) -> None:
        self._connection.close()

    def way(self, way_id: int) -> NetworkWay | None:
        if way_id not in self._ways:
            row = self._connection.execute(
                "SELECT way_id, stroke_id, stroke_offset_m, reversed, length_m, coords "
                "FROM ways WHERE way_id = ?",
                (way_id,),
            ).fetchone()
            if row is None:
                self._ways[way_id] = None
            else:
                coords = array("d")
                coords.frombytes(row[5])
                self._ways[way_id] = NetworkWay(row[0], row[1], row[2], bool(row[3]), row[4], coords)
        return self._ways[way_id]

    def stroke(self, stroke_id: int) -> NetworkStroke:
        if stroke_id not in self._strokes:
            row = self._connection.execute(
                "SELECT stroke_id, length_m, segment_count, closed FROM strokes WHERE stroke_id = ?",
                (stroke_id,),
            ).fetchone()
            self._strokes[stroke_id] = NetworkStroke(row[0], row[1], row[2], bool(row[3]))
        return self._strokes[stroke_id]

    def locate(self, way_id: int, lat: float, lon: float) -> tuple[NetworkWay, float, float] | None:
        """Return (way, position along its stroke, distance from the way) for a point."""
        way = self.way(way_id)
        if way is None:
            return None
        along, distance = project(way.coords, lat, lon)
        along = min(max(along, 0.0), way.length_m)
        position = way.stroke_offset_m + (way.length_m - along if way.reversed else along)
        return way, position, distance


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("osm_file", type=Path, help="OSM extract (.osm.pbf), the one Valhalla uses")
    parser.add_argument("--output-root", type=Path, default=Path("pipeline/output/network"))
    args = parser.parse_args(argv)
    try:
        database_path = build_network(args.osm_file, args.output_root)
    except (OSError, RuntimeError) as error:
        parser.error(str(error))
    network = Network(database_path)
    meta = network.meta
    network.close()
    print(
        f"Network {meta['version']}: {meta['way_count']} ways in {meta['stroke_count']} strokes, "
        f"{meta['segment_count_per_direction']} segments per direction -> {database_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
