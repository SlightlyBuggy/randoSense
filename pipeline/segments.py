#!/usr/bin/env python3
"""Place one map-matched activity on the map-derived segments and aggregate segment passes.

Segments come from ``pipeline.network`` and depend only on the OSM extract, so each activity is
processed on its own and its output never changes when other rides are added. A segment ID is
``<stroke id>:<index>:<f|r>``: the stroke (identified by its lowest OSM way ID), the segment's
index along the stroke, and the direction of travel relative to the stroke (``f`` forward along
the stroke, ``r`` reverse). IDs are only comparable within one network version.

Reads ``matched_records.csv`` from a run directory and writes, next to it:

- ``segment_passes.csv``: one row per pass through a segment
- ``segment_passes.json``: network version, parameters, and counts
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import statistics
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pipeline.map_match import VIBRATION_COLUMNS, optional_float
from pipeline.network import Network, NetworkStroke, sha256_file

# Bump when segment_passes.csv or segment_passes.json change shape.
SUMMARY_SCHEMA_VERSION = 3
# Points slower than this are treated as stopped and excluded from pass statistics.
MIN_MOVING_SPEED_M_S = 1.0
# A matched point farther than this from its OSM way means Valhalla and the network disagree
# (for example, different extracts); the point is left unplaced.
MAX_PROJECTION_DISTANCE_M = 10.0
# Direction of travel at a point is taken from the position change across this many points on
# each side, within the same stroke.
DIRECTION_WINDOW = 3
# Both Packet v1 bands combined (root sum of squares): the all-band vibration RMS.
TOTAL_COLUMN = "vib_rms_g"
MEASURE_COLUMNS = (TOTAL_COLUMN, *VIBRATION_COLUMNS)

PASS_COLUMNS = (
    "network_version",
    "activity_id",
    "pass_index",
    "segment_id",
    "stroke_id",
    "segment_index",
    "direction",
    "segment_length_m",
    "start_timestamp",
    "end_timestamp",
    "point_count",
    "moving_point_count",
    "segment_coverage",
    "mean_log_speed",
    "mean_temperature_c",
    *(f"median_log_{column}" for column in MEASURE_COLUMNS),
    "packet_count",
    "max_peak_accel_g",
    "clipped_packet_count",
)


@dataclass
class PlacedPoint:
    timestamp: str
    chunk_index: str
    stroke: NetworkStroke
    position_m: float
    speed_m_s: float | None
    vibration: dict[str, float | None]
    temperature_c: float | None = None
    peak_accel_g: float | None = None
    clipped: bool = False
    # True when this record repeats the previous record's packet (same sequence number). The
    # Edge records about once a second and the sensor sends once a second, with no shared
    # clock, so some packets land in two records; repeats are left out of the statistics.
    repeat: bool = False
    direction: str | None = None

    @property
    def segment_index(self) -> int:
        return self.stroke.segment_index(self.position_m)

    @property
    def segment_id(self) -> str:
        return f"{self.stroke.stroke_id}:{self.segment_index}:{self.direction}"


@dataclass
class SegmentPass:
    pass_index: int
    segment_id: str
    points: list[PlacedPoint] = field(default_factory=list)


def place_records(
    records: Iterable[dict[str, str]], network: Network
) -> tuple[list[PlacedPoint | None], dict[str, int]]:
    """Locate each matched record on its stroke; None where it cannot be placed."""
    counts = {"unmatched": 0, "way_not_in_network": 0, "too_far_from_way": 0}
    placed: list[PlacedPoint | None] = []
    previous_seq: str | None = None
    for record in records:
        seq = record.get("packet_seq") or None
        repeat = seq is not None and seq == previous_seq
        previous_seq = seq
        way_id = record.get("way_id")
        lat = optional_float(record.get("matched_latitude_deg"))
        lon = optional_float(record.get("matched_longitude_deg"))
        if not way_id or lat is None or lon is None:
            counts["unmatched"] += 1
            placed.append(None)
            continue
        location = network.locate(int(way_id), lat, lon)
        if location is None:
            counts["way_not_in_network"] += 1
            placed.append(None)
            continue
        way, position, distance = location
        if distance > MAX_PROJECTION_DISTANCE_M:
            counts["too_far_from_way"] += 1
            placed.append(None)
            continue
        placed.append(
            PlacedPoint(
                timestamp=record["timestamp"],
                chunk_index=record["chunk_index"],
                stroke=network.stroke(way.stroke_id),
                position_m=position,
                speed_m_s=optional_float(record.get("speed_m_s")),
                vibration=with_total(
                    {column: optional_float(record.get(column)) for column in VIBRATION_COLUMNS}
                ),
                temperature_c=optional_float(record.get("temperature_c")),
                peak_accel_g=optional_float(record.get("peak_accel_g")),
                clipped=record.get("imu_clipped") == "True",
                repeat=repeat,
            )
        )
    return placed, counts


def with_total(vibration: dict[str, float | None]) -> dict[str, float | None]:
    low, high = vibration.get("vib_rms_low_g"), vibration.get("vib_rms_high_g")
    total = math.hypot(low, high) if low is not None and high is not None else None
    return {TOTAL_COLUMN: total, **vibration}


def runs_on_one_stroke(placed: Sequence[PlacedPoint | None]) -> list[list[PlacedPoint]]:
    """Split into maximal runs of consecutive placed points on the same stroke and chunk."""
    runs: list[list[PlacedPoint]] = []
    current: list[PlacedPoint] = []
    for point in placed:
        if point is None:
            if current:
                runs.append(current)
            current = []
            continue
        if current and (
            point.stroke.stroke_id != current[-1].stroke.stroke_id
            or point.chunk_index != current[-1].chunk_index
        ):
            runs.append(current)
            current = []
        current.append(point)
    if current:
        runs.append(current)
    return runs


def signed_change(stroke: NetworkStroke, start: float, end: float) -> float:
    change = end - start
    if stroke.closed and abs(change) > stroke.length_m / 2:
        # Crossed the start of a closed loop.
        change -= math.copysign(stroke.length_m, change)
    return change


def assign_directions(run: list[PlacedPoint]) -> None:
    """Set each point's direction from its movement along the stroke.

    Points with no local movement (stopped) take the direction of the nearest moving point in
    the run; a run with no movement at all gets no direction and is not placed in a segment.
    """
    stroke = run[0].stroke
    local: list[str | None] = []
    for i in range(len(run)):
        before = run[max(0, i - DIRECTION_WINDOW)].position_m
        after = run[min(len(run) - 1, i + DIRECTION_WINDOW)].position_m
        change = signed_change(stroke, before, after)
        local.append(None if abs(change) < 1e-6 else ("f" if change > 0 else "r"))

    known = [i for i, direction in enumerate(local) if direction is not None]
    for i, point in enumerate(run):
        if local[i] is not None:
            point.direction = local[i]
        elif known:
            nearest = min(known, key=lambda k: (abs(k - i), k))
            point.direction = local[nearest]


def build_passes(placed: Sequence[PlacedPoint | None]) -> list[SegmentPass]:
    """Group placed points into passes.

    A pass ends when the segment (including direction) changes, at an unplaced point, or at a
    chunk boundary (a long time gap).
    """
    passes: list[SegmentPass] = []
    for run in runs_on_one_stroke(placed):
        assign_directions(run)
        current: SegmentPass | None = None
        for point in run:
            if point.direction is None:
                current = None
                continue
            if current is None or current.segment_id != point.segment_id:
                current = SegmentPass(len(passes), point.segment_id)
                passes.append(current)
            current.points.append(point)
    return passes


def median_log(values: Iterable[float | None]) -> float | None:
    logs = [math.log(value) for value in values if value is not None and value > 0]
    return statistics.median(logs) if logs else None


def pass_row(network_version: str, activity_id: str, segment_pass: SegmentPass) -> dict[str, Any]:
    points = segment_pass.points
    first = points[0]
    stroke = first.stroke
    moving = [
        point
        for point in points
        if point.speed_m_s is not None and point.speed_m_s >= MIN_MOVING_SPEED_M_S
    ]
    positions = [point.position_m for point in points]
    span = max(positions) - min(positions)
    coverage = span / stroke.segment_length_m if stroke.segment_length_m > 0 else 1.0
    row: dict[str, Any] = {
        "network_version": network_version,
        "activity_id": activity_id,
        "pass_index": segment_pass.pass_index,
        "segment_id": segment_pass.segment_id,
        "stroke_id": stroke.stroke_id,
        "segment_index": first.segment_index,
        "direction": first.direction,
        "segment_length_m": round(stroke.segment_length_m, 2),
        "start_timestamp": first.timestamp,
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
    temperatures = [point.temperature_c for point in moving if point.temperature_c is not None]
    row["mean_temperature_c"] = statistics.fmean(temperatures) if temperatures else None
    packets = [point for point in moving if not point.repeat]
    for column in MEASURE_COLUMNS:
        row[f"median_log_{column}"] = median_log(point.vibration[column] for point in packets)
    peaks = [point.peak_accel_g for point in packets if point.peak_accel_g is not None]
    row["packet_count"] = len(packets)
    row["max_peak_accel_g"] = max(peaks) if peaks else None
    row["clipped_packet_count"] = sum(point.clipped for point in packets)
    return row


def segment_run(run_directory: Path, network: Network) -> dict[str, Any]:
    summary_in = json.loads((run_directory / "map_match.json").read_text(encoding="utf-8"))
    activity_id = summary_in["activity_id"]
    with (run_directory / "matched_records.csv").open(newline="", encoding="utf-8") as records:
        placed, counts = place_records(csv.DictReader(records), network)
    passes = build_passes(placed)

    with (run_directory / "segment_passes.csv").open("w", newline="", encoding="utf-8") as out:
        writer = csv.DictWriter(out, fieldnames=PASS_COLUMNS)
        writer.writeheader()
        for segment_pass in passes:
            writer.writerow(pass_row(network.version, activity_id, segment_pass))

    summary = {
        "schema_version": SUMMARY_SCHEMA_VERSION,
        "activity_id": activity_id,
        "content_sha256": summary_in.get("content_sha256"),
        "matched_records_sha256": sha256_file(run_directory / "matched_records.csv"),
        "network_version": network.version,
        "network_source_sha256": network.meta.get("source_sha256"),
        "min_moving_speed_m_s": MIN_MOVING_SPEED_M_S,
        "max_projection_distance_m": MAX_PROJECTION_DISTANCE_M,
        "direction_window": DIRECTION_WINDOW,
        "record_count": len(placed),
        "placed_count": sum(1 for point in placed if point is not None),
        "unplaced_counts": counts,
        "segment_pass_count": len(passes),
        "distinct_segment_count": len({segment_pass.segment_id for segment_pass in passes}),
    }
    (run_directory / "segment_passes.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return summary


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("network", type=Path, help="network.sqlite built by pipeline.network")
    parser.add_argument("run_directories", type=Path, nargs="+", help="map-matched run directories")
    args = parser.parse_args(argv)
    try:
        network = Network(args.network)
    except Exception as error:  # sqlite3 raises several error types for a bad path
        parser.error(f"cannot open network {args.network}: {error}")
    try:
        for run_directory in args.run_directories:
            summary = segment_run(run_directory, network)
            print(
                f"{summary['activity_id']}: placed {summary['placed_count']}/"
                f"{summary['record_count']} records into {summary['segment_pass_count']} passes "
                f"over {summary['distinct_segment_count']} segments"
            )
    except (OSError, ValueError, KeyError) as error:
        parser.error(str(error))
    finally:
        network.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
