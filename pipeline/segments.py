#!/usr/bin/env python3
"""Build shared road segments and segment passes across all map-matched activities.

Valhalla splits roads at every junction, so many edges are only a few metres long: too short to
hold enough 1 Hz samples for a stable per-pass median. This step joins edges into *chains* and
cuts each chain into equal segments near ``TARGET_SEGMENT_LENGTH_M``.

Two directed edges A → B are joined only when, across every activity, A is always followed by B
and B is always preceded by A. Chains are therefore the same for every ride, and a branch seen in
any ride ends a chain. Segment definitions depend on the whole set of activities and on the
Valhalla tileset, so this step re-runs over all map-matched activities and rewrites its output.

Reads every run directory under the output root that has a ``map_match.json`` and writes:

- ``segments.csv``: one row per segment
- ``segment_passes.csv``: one row per pass of an activity through a segment
- ``segments.json``: parameters, inputs, and counts
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import statistics
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pipeline.map_match import VIBRATION_COLUMNS, optional_float

TARGET_SEGMENT_LENGTH_M = 75.0
# Segments shorter than this can still occur on chains between two branches; they are counted.
MIN_SEGMENT_LENGTH_M = 50.0
# Points slower than this are treated as stopped and excluded from pass statistics.
MIN_MOVING_SPEED_M_S = 1.0

SEGMENT_COLUMNS = (
    "segment_id",
    "chain_id",
    "segment_bin",
    "segment_bin_count",
    "length_m",
    "edge_ids",
    "road_classes",
    "surfaces",
    "road_uses",
    "road_names",
)
PASS_COLUMNS = (
    "activity_id",
    "pass_index",
    "segment_id",
    "start_timestamp",
    "end_timestamp",
    "point_count",
    "moving_point_count",
    "segment_coverage",
    "mean_log_speed",
) + tuple(f"median_log_{column}" for column in VIBRATION_COLUMNS)


@dataclass
class EdgeInfo:
    edge_id: int
    length_m: float
    road_class: str
    surface: str
    use: str
    names: str


@dataclass
class Chain:
    edges: list[EdgeInfo]
    offsets: list[float] = field(default_factory=list)

    def __post_init__(self) -> None:
        total = 0.0
        self.offsets = []
        for edge in self.edges:
            self.offsets.append(total)
            total += edge.length_m
        self.length_m = total

    @property
    def chain_id(self) -> int:
        return self.edges[0].edge_id

    @property
    def bin_count(self) -> int:
        return max(1, round(self.length_m / TARGET_SEGMENT_LENGTH_M))

    @property
    def bin_length_m(self) -> float:
        return self.length_m / self.bin_count

    def segment_id(self, segment_bin: int) -> str:
        return f"{self.chain_id}:{segment_bin}"

    def bin_at(self, position_m: float) -> int:
        if self.length_m <= 0:
            return 0
        return min(self.bin_count - 1, max(0, math.floor(position_m / self.bin_length_m)))


@dataclass
class Activity:
    activity_id: str
    content_sha256: str | None
    tileset: Any
    # Edge IDs of the matched path, one list per map-matching chunk.
    edge_paths: list[list[int]]
    records: list[dict[str, str]]


@dataclass
class PassPoint:
    position_m: float
    timestamp: str
    speed_m_s: float | None
    vibration: dict[str, float | None]


@dataclass
class SegmentPass:
    pass_index: int
    segment_id: str
    bin_length_m: float
    points: list[PassPoint] = field(default_factory=list)


def load_activity(run_directory: Path) -> tuple[Activity, list[EdgeInfo]]:
    summary = json.loads((run_directory / "map_match.json").read_text(encoding="utf-8"))
    paths: dict[int, list[tuple[int, int]]] = defaultdict(list)
    edges: list[EdgeInfo] = []
    with (run_directory / "matched_edges.csv").open(newline="", encoding="utf-8") as edge_file:
        for row in csv.DictReader(edge_file):
            edge_id = int(row["edge_id"])
            paths[int(row["chunk_index"])].append((int(row["edge_order"]), edge_id))
            edges.append(
                EdgeInfo(
                    edge_id=edge_id,
                    length_m=float(row["length_m"]),
                    road_class=row["road_class"],
                    surface=row["surface"],
                    use=row["road_use"],
                    names=row["road_names"],
                )
            )
    with (run_directory / "matched_records.csv").open(newline="", encoding="utf-8") as rec_file:
        records = list(csv.DictReader(rec_file))
    activity = Activity(
        activity_id=summary["activity_id"],
        content_sha256=summary.get("content_sha256"),
        tileset=summary.get("valhalla_tileset_last_modified"),
        edge_paths=[[edge_id for _, edge_id in sorted(paths[c])] for c in sorted(paths)],
        records=records,
    )
    return activity, edges


def merge_edge_info(edges: Iterable[EdgeInfo]) -> dict[int, EdgeInfo]:
    """Combine edge rows from all activities.

    The first and last edge of a matched path can be reported with only the traversed part of
    their length, so keep the longest length seen for each edge.
    """
    merged: dict[int, EdgeInfo] = {}
    for edge in edges:
        known = merged.get(edge.edge_id)
        if known is None or edge.length_m > known.length_m:
            merged[edge.edge_id] = edge
    return merged


def build_chains(edge_paths: Iterable[Sequence[int]], edge_info: dict[int, EdgeInfo]) -> list[Chain]:
    """Join edges whose only observed successor/predecessor is each other."""
    successors: dict[int, set[int]] = defaultdict(set)
    predecessors: dict[int, set[int]] = defaultdict(set)
    for path in edge_paths:
        for first, second in zip(path, path[1:]):
            if first != second:
                successors[first].add(second)
                predecessors[second].add(first)

    next_edge: dict[int, int] = {}
    previous_edge: dict[int, int] = {}
    for edge_id, following in successors.items():
        if len(following) == 1:
            (candidate,) = following
            if predecessors[candidate] == {edge_id}:
                next_edge[edge_id] = candidate
                previous_edge[candidate] = edge_id

    chains: list[Chain] = []
    visited: set[int] = set()

    def walk(start: int) -> None:
        members = [start]
        visited.add(start)
        current = start
        while current in next_edge and next_edge[current] not in visited:
            current = next_edge[current]
            members.append(current)
            visited.add(current)
        chains.append(Chain([edge_info[edge_id] for edge_id in members]))

    for edge_id in sorted(edge_info):
        if edge_id not in previous_edge:
            walk(edge_id)
    # Whatever is left forms closed loops; break each at its lowest edge ID.
    for edge_id in sorted(edge_info):
        if edge_id not in visited:
            walk(edge_id)
    return chains


def segment_rows(chains: Sequence[Chain]) -> list[dict[str, Any]]:
    def distinct(values: Iterable[str]) -> str:
        return "; ".join(dict.fromkeys(value for value in values if value))

    rows = []
    for chain in chains:
        for segment_bin in range(chain.bin_count):
            start = segment_bin * chain.bin_length_m
            end = start + chain.bin_length_m
            overlapping = [
                edge
                for edge, offset in zip(chain.edges, chain.offsets)
                if offset < end and offset + edge.length_m > start
            ] or chain.edges[:1]
            rows.append(
                {
                    "segment_id": chain.segment_id(segment_bin),
                    "chain_id": chain.chain_id,
                    "segment_bin": segment_bin,
                    "segment_bin_count": chain.bin_count,
                    "length_m": round(chain.bin_length_m, 2),
                    "edge_ids": "|".join(str(edge.edge_id) for edge in overlapping),
                    "road_classes": distinct(edge.road_class for edge in overlapping),
                    "surfaces": distinct(edge.surface for edge in overlapping),
                    "road_uses": distinct(edge.use for edge in overlapping),
                    "road_names": distinct(edge.names for edge in overlapping),
                }
            )
    return rows


def build_passes(activity: Activity, chains: Sequence[Chain]) -> list[SegmentPass]:
    """Group an activity's matched records into passes over the shared segments.

    A pass ends when the segment changes, at an unmatched record, or at a chunk boundary (a long
    time gap).
    """
    location: dict[int, tuple[Chain, float, float]] = {}
    for chain in chains:
        for edge, offset in zip(chain.edges, chain.offsets):
            location[edge.edge_id] = (chain, offset, edge.length_m)

    passes: list[SegmentPass] = []
    current: SegmentPass | None = None
    current_chunk: str | None = None
    for record in activity.records:
        fraction = optional_float(record["distance_along_edge"])
        edge_id = record["edge_id"]
        if not edge_id or fraction is None or int(edge_id) not in location:
            current = None
            continue
        chain, offset, edge_length = location[int(edge_id)]
        position = offset + min(max(fraction, 0.0), 1.0) * edge_length
        segment_id = chain.segment_id(chain.bin_at(position))
        if (
            current is None
            or current.segment_id != segment_id
            or record["chunk_index"] != current_chunk
        ):
            current = SegmentPass(len(passes), segment_id, chain.bin_length_m)
            passes.append(current)
            current_chunk = record["chunk_index"]
        current.points.append(
            PassPoint(
                position_m=position,
                timestamp=record["timestamp"],
                speed_m_s=optional_float(record["speed_m_s"]),
                vibration={column: optional_float(record.get(column)) for column in VIBRATION_COLUMNS},
            )
        )
    return passes


def median_log(values: Iterable[float | None]) -> float | None:
    logs = [math.log(value) for value in values if value is not None and value > 0]
    return statistics.median(logs) if logs else None


def pass_row(activity_id: str, segment_pass: SegmentPass) -> dict[str, Any]:
    points = segment_pass.points
    moving = [
        point
        for point in points
        if point.speed_m_s is not None and point.speed_m_s >= MIN_MOVING_SPEED_M_S
    ]
    positions = [point.position_m for point in points]
    # Share of the segment between the first and last matched point.
    span = max(positions) - min(positions)
    coverage = span / segment_pass.bin_length_m if segment_pass.bin_length_m > 0 else 1.0
    row: dict[str, Any] = {
        "activity_id": activity_id,
        "pass_index": segment_pass.pass_index,
        "segment_id": segment_pass.segment_id,
        "start_timestamp": points[0].timestamp,
        "end_timestamp": points[-1].timestamp,
        "point_count": len(points),
        "moving_point_count": len(moving),
        "segment_coverage": round(min(coverage, 1.0), 4),
        "mean_log_speed": (
            statistics.fmean(math.log(point.speed_m_s) for point in moving if point.speed_m_s)
            if moving
            else None
        ),
    }
    for column in VIBRATION_COLUMNS:
        row[f"median_log_{column}"] = median_log(point.vibration[column] for point in moving)
    return row


def find_run_directories(output_root: Path) -> list[Path]:
    return sorted(path.parent for path in output_root.glob("*/map_match.json"))


def build_segments(run_directories: Sequence[Path], output_directory: Path) -> dict[str, Any]:
    if not run_directories:
        raise ValueError("no map-matched activities found")

    activities: list[Activity] = []
    all_edges: list[EdgeInfo] = []
    for run_directory in run_directories:
        activity, edges = load_activity(run_directory)
        activities.append(activity)
        all_edges.extend(edges)
    activities.sort(key=lambda activity: activity.activity_id)

    activity_ids = [activity.activity_id for activity in activities]
    if len(set(activity_ids)) != len(activity_ids):
        raise ValueError("more than one run directory for the same activity ID")
    tilesets = {activity.tileset for activity in activities}
    if len(tilesets) != 1:
        raise ValueError(
            "activities were matched against different Valhalla tilesets; re-match them all"
        )

    edge_info = merge_edge_info(all_edges)
    chains = build_chains(
        (path for activity in activities for path in activity.edge_paths), edge_info
    )
    segments = segment_rows(chains)

    output_directory.mkdir(parents=True, exist_ok=True)
    with (output_directory / "segments.csv").open("w", newline="", encoding="utf-8") as out:
        writer = csv.DictWriter(out, fieldnames=SEGMENT_COLUMNS)
        writer.writeheader()
        writer.writerows(segments)

    pass_count = 0
    with (output_directory / "segment_passes.csv").open("w", newline="", encoding="utf-8") as out:
        writer = csv.DictWriter(out, fieldnames=PASS_COLUMNS)
        writer.writeheader()
        for activity in activities:
            for segment_pass in build_passes(activity, chains):
                writer.writerow(pass_row(activity.activity_id, segment_pass))
                pass_count += 1

    inputs_digest = hashlib.sha256(
        json.dumps(
            [[activity.activity_id, activity.content_sha256] for activity in activities]
        ).encode("utf-8")
    ).hexdigest()
    lengths = [segment["length_m"] for segment in segments]
    summary = {
        "schema_version": 1,
        "valhalla_tileset_last_modified": next(iter(tilesets)),
        "activities": {
            activity.activity_id: activity.content_sha256 for activity in activities
        },
        "inputs_sha256": inputs_digest,
        "target_segment_length_m": TARGET_SEGMENT_LENGTH_M,
        "min_moving_speed_m_s": MIN_MOVING_SPEED_M_S,
        "edge_count": len(edge_info),
        "chain_count": len(chains),
        "segment_count": len(segments),
        "short_segment_count": sum(1 for length in lengths if length < MIN_SEGMENT_LENGTH_M),
        "segment_pass_count": pass_count,
    }
    (output_directory / "segments.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return summary


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "output_root",
        type=Path,
        nargs="?",
        default=Path("pipeline/output"),
        help="directory holding map-matched run directories (default: %(default)s)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        help="where to write segments (default: <output_root>/segments)",
    )
    args = parser.parse_args(argv)
    output_directory = args.output_dir or args.output_root / "segments"
    try:
        summary = build_segments(find_run_directories(args.output_root), output_directory)
    except (OSError, ValueError, KeyError) as error:
        parser.error(str(error))

    print(
        f"Built {summary['segment_count']} segments ({summary['short_segment_count']} under "
        f"{MIN_SEGMENT_LENGTH_M:.0f} m) from {summary['edge_count']} edges in "
        f"{summary['chain_count']} chains; {summary['segment_pass_count']} passes across "
        f"{len(summary['activities'])} activities"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
