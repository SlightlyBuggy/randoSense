#!/usr/bin/env python3
"""Map-match one processed activity to the road network with Valhalla.

Reads ``silver_records.csv`` from a ``process_activity`` run directory and writes, next to it:

- ``matched_records.csv``: one row per GPS record with its matched Valhalla edge, speed,
  vibration values, Edge temperature, packet sequence number, peak acceleration, and clipped
  flag
- ``matched_edges.csv``: the ordered Valhalla edges of the matched path, including edges that
  no GPS record landed on
- ``map_match.json``: parameters, Valhalla version/tileset, and counts

``pipeline.segments`` then places the matched records on the map-derived segments built by
``pipeline.network``, using each record's OSM way ID and matched position. Valhalla edge IDs are
only stable for one Valhalla tileset; the OSM way IDs used downstream come from the extract.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from pipeline.process_activity import format_utc_timestamp, parse_utc_timestamp

DEFAULT_VALHALLA_URL = "http://localhost:8002"
# Bump when matched_records.csv, matched_edges.csv, or map_match.json change shape.
SUMMARY_SCHEMA_VERSION = 5
# A time gap longer than this ends a map-matching chunk; passes never span chunks.
MAX_GAP_S = 30.0
# Valhalla's default trace limit is 16000 points; stay well below it.
MAX_CHUNK_POINTS = 10000
VIBRATION_COLUMNS = (
    "vib_rms_low_g",
    "vib_rms_high_g",
    "randoSense_vibration_rms_mg",
)
# Other columns copied from silver unchanged, so later steps can drop repeated packets, mark
# impacts, and correct for temperature.
PASSTHROUGH_COLUMNS = (
    "temperature_c",
    "packet_seq",
    "peak_accel_g",
    "imu_clipped",
)
EDGE_ATTRIBUTES = (
    "edge.id",
    "edge.way_id",
    "edge.length",
    "edge.road_class",
    "edge.surface",
    "edge.use",
    "edge.names",
)
MATCHED_ATTRIBUTES = (
    "matched.point",
    "matched.type",
    "matched.edge_index",
    "matched.distance_along_edge",
    "matched.distance_from_trace_point",
)
MATCHED_RECORD_COLUMNS = (
    "timestamp",
    "chunk_index",
    "latitude_deg",
    "longitude_deg",
    "speed_m_s",
    *VIBRATION_COLUMNS,
    *PASSTHROUGH_COLUMNS,
    "match_type",
    "matched_latitude_deg",
    "matched_longitude_deg",
    "distance_from_trace_m",
    "edge_id",
    "way_id",
    "distance_along_edge",
)
MATCHED_EDGE_COLUMNS = (
    "chunk_index",
    "edge_order",
    "edge_id",
    "way_id",
    "length_m",
    "road_class",
    "surface",
    "road_use",
    "road_names",
)

PostJson = Callable[[str, dict[str, Any]], dict[str, Any]]


class ValhallaError(RuntimeError):
    """Valhalla rejected a request, for example because no road was near the trace."""


@dataclass
class TracePoint:
    timestamp: datetime
    latitude: float
    longitude: float
    speed_m_s: float | None
    vibration: dict[str, float | None]
    passthrough: dict[str, str | None] = field(default_factory=dict)


@dataclass(frozen=True)
class Edge:
    edge_id: int
    way_id: int | None
    length_m: float
    road_class: str | None
    surface: str | None
    use: str | None
    names: str


@dataclass
class Match:
    match_type: str
    matched_latitude: float | None = None
    matched_longitude: float | None = None
    distance_from_trace_m: float | None = None
    edge: Edge | None = None
    distance_along_edge: float | None = None


@dataclass
class ChunkResult:
    edges: list[Edge]
    matches: list[Match]


def http_post_json(url: str, payload: dict[str, Any]) -> dict[str, Any]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8", errors="replace")
        raise ValhallaError(f"Valhalla HTTP {error.code}: {body}") from error


def http_get_json(url: str) -> dict[str, Any]:
    with urllib.request.urlopen(url, timeout=30) as response:
        return json.load(response)


def optional_float(value: str | None) -> float | None:
    if value is None or value.strip() == "":
        return None
    return float(value)


def load_trace_points(silver_path: Path) -> tuple[int, list[TracePoint]]:
    """Return the silver row count and the rows that have a GPS position."""
    points: list[TracePoint] = []
    row_count = 0
    with silver_path.open(newline="", encoding="utf-8") as silver_file:
        for row in csv.DictReader(silver_file):
            row_count += 1
            latitude = optional_float(row.get("latitude_deg"))
            longitude = optional_float(row.get("longitude_deg"))
            if latitude is None or longitude is None:
                continue
            points.append(
                TracePoint(
                    timestamp=parse_utc_timestamp(row["timestamp"]),
                    latitude=latitude,
                    longitude=longitude,
                    speed_m_s=optional_float(row.get("speed_m_s")),
                    vibration={
                        column: optional_float(row.get(column)) for column in VIBRATION_COLUMNS
                    },
                    passthrough={column: row.get(column) for column in PASSTHROUGH_COLUMNS},
                )
            )
    return row_count, points


def split_chunks(points: Sequence[TracePoint]) -> list[list[TracePoint]]:
    """Split a trace at long time gaps so Valhalla never bridges a stop or GPS outage."""
    chunks: list[list[TracePoint]] = []
    current: list[TracePoint] = []
    for point in points:
        if current and (
            (point.timestamp - current[-1].timestamp).total_seconds() > MAX_GAP_S
            or len(current) >= MAX_CHUNK_POINTS
        ):
            chunks.append(current)
            current = []
        current.append(point)
    if current:
        chunks.append(current)
    return chunks


def trace_attributes_request(chunk: Sequence[TracePoint]) -> dict[str, Any]:
    return {
        "shape": [
            {
                "lat": point.latitude,
                "lon": point.longitude,
                "time": int(point.timestamp.timestamp()),
            }
            for point in chunk
        ],
        "costing": "bicycle",
        "shape_match": "map_snap",
        "use_timestamps": True,
        "units": "kilometers",
        "filters": {
            "attributes": list(EDGE_ATTRIBUTES + MATCHED_ATTRIBUTES),
            "action": "include",
        },
    }


def parse_edge(raw: dict[str, Any]) -> Edge:
    names = raw.get("names") or []
    return Edge(
        edge_id=int(raw["id"]),
        way_id=int(raw["way_id"]) if raw.get("way_id") is not None else None,
        length_m=float(raw["length"]) * 1000.0,
        road_class=raw.get("road_class"),
        surface=raw.get("surface"),
        use=raw.get("use"),
        names="; ".join(names),
    )


def parse_trace_attributes(response: dict[str, Any], point_count: int) -> ChunkResult:
    edges = [parse_edge(raw) for raw in response.get("edges", [])]
    raw_points = response.get("matched_points", [])
    if len(raw_points) != point_count:
        raise ValhallaError(
            f"Valhalla returned {len(raw_points)} matched points for {point_count} inputs"
        )

    matches: list[Match] = []
    for raw in raw_points:
        match_type = raw.get("type", "unmatched")
        edge_index = raw.get("edge_index")
        edge = None
        # Valhalla marks a point without an edge with a sentinel index past the edge list.
        if match_type != "unmatched" and edge_index is not None and 0 <= edge_index < len(edges):
            edge = edges[edge_index]
        matches.append(
            Match(
                match_type=match_type if edge is not None else "unmatched",
                matched_latitude=raw.get("lat"),
                matched_longitude=raw.get("lon"),
                distance_from_trace_m=raw.get("distance_from_trace_point"),
                edge=edge,
                distance_along_edge=raw.get("distance_along_edge") if edge is not None else None,
            )
        )
    return ChunkResult(edges, matches)


def match_chunks(
    chunks: Sequence[Sequence[TracePoint]],
    valhalla_url: str,
    post_json: PostJson,
) -> tuple[list[ChunkResult], int]:
    """Match each chunk; a chunk Valhalla cannot match is kept with every point unmatched."""
    results: list[ChunkResult] = []
    failed_chunks = 0
    for chunk in chunks:
        unmatched = ChunkResult([], [Match("unmatched") for _ in chunk])
        if len(chunk) < 2:
            results.append(unmatched)
            continue
        try:
            response = post_json(
                f"{valhalla_url.rstrip('/')}/trace_attributes",
                trace_attributes_request(chunk),
            )
            results.append(parse_trace_attributes(response, len(chunk)))
        except ValhallaError:
            failed_chunks += 1
            results.append(unmatched)
    return results, failed_chunks


def valhalla_status(valhalla_url: str) -> dict[str, Any]:
    try:
        return http_get_json(f"{valhalla_url.rstrip('/')}/status")
    except (OSError, ValueError) as error:
        raise ValhallaError(f"Valhalla is not reachable at {valhalla_url}: {error}") from error


def map_match_run(
    run_directory: Path,
    valhalla_url: str,
    post_json: PostJson = http_post_json,
    status: dict[str, Any] | None = None,
) -> dict[str, Any]:
    manifest = json.loads((run_directory / "manifest.json").read_text(encoding="utf-8"))
    if status is None:
        status = valhalla_status(valhalla_url)

    row_count, points = load_trace_points(run_directory / "silver_records.csv")
    chunks = split_chunks(points)
    results, failed_chunks = match_chunks(chunks, valhalla_url, post_json)

    with (run_directory / "matched_records.csv").open("w", newline="", encoding="utf-8") as out:
        writer = csv.DictWriter(out, fieldnames=MATCHED_RECORD_COLUMNS)
        writer.writeheader()
        for chunk_index, (chunk, result) in enumerate(zip(chunks, results, strict=True)):
            for point, match in zip(chunk, result.matches, strict=True):
                writer.writerow(
                    {
                        "timestamp": format_utc_timestamp(point.timestamp),
                        "chunk_index": chunk_index,
                        "latitude_deg": point.latitude,
                        "longitude_deg": point.longitude,
                        "speed_m_s": point.speed_m_s,
                        **point.vibration,
                        **point.passthrough,
                        "match_type": match.match_type,
                        "matched_latitude_deg": match.matched_latitude,
                        "matched_longitude_deg": match.matched_longitude,
                        "distance_from_trace_m": match.distance_from_trace_m,
                        "edge_id": match.edge.edge_id if match.edge else None,
                        "way_id": match.edge.way_id if match.edge else None,
                        "distance_along_edge": match.distance_along_edge,
                    }
                )

    with (run_directory / "matched_edges.csv").open("w", newline="", encoding="utf-8") as out:
        writer = csv.DictWriter(out, fieldnames=MATCHED_EDGE_COLUMNS)
        writer.writeheader()
        for chunk_index, result in enumerate(results):
            for edge_order, edge in enumerate(result.edges):
                writer.writerow(
                    {
                        "chunk_index": chunk_index,
                        "edge_order": edge_order,
                        "edge_id": edge.edge_id,
                        "way_id": edge.way_id,
                        "length_m": edge.length_m,
                        "road_class": edge.road_class,
                        "surface": edge.surface,
                        "road_use": edge.use,
                        "road_names": edge.names,
                    }
                )

    summary = {
        "schema_version": SUMMARY_SCHEMA_VERSION,
        "activity_id": manifest["activity_id"],
        "content_sha256": manifest.get("content_sha256"),
        "valhalla_version": status.get("version"),
        "valhalla_tileset_last_modified": status.get("tileset_last_modified"),
        "costing": "bicycle",
        "max_gap_s": MAX_GAP_S,
        "silver_record_count": row_count,
        "gps_point_count": len(points),
        "chunk_count": len(chunks),
        "failed_chunk_count": failed_chunks,
        "matched_point_count": sum(
            1 for result in results for match in result.matches if match.edge is not None
        ),
        "matched_edge_count": sum(len(result.edges) for result in results),
    }
    (run_directory / "map_match.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return summary


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("run_directory", type=Path, help="process_activity output directory")
    parser.add_argument(
        "--valhalla-url",
        default=os.environ.get("VALHALLA_URL", DEFAULT_VALHALLA_URL),
        help="Valhalla base URL (default: $VALHALLA_URL or %(default)s)",
    )
    args = parser.parse_args(argv)
    try:
        summary = map_match_run(args.run_directory, args.valhalla_url)
    except (OSError, ValueError, KeyError, ValhallaError) as error:
        parser.error(str(error))

    print(
        f"Matched {summary['matched_point_count']}/{summary['gps_point_count']} GPS points "
        f"onto {summary['matched_edge_count']} edges"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
