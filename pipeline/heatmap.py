#!/usr/bin/env python3
"""Draw a roughness map from segment passes: one line per segment and direction, coloured by
Packet v1 vibration RMS scaled to the axle and normalized to a reference speed (and temperature,
once rides cover enough of a range), with dots where the IMU clipped.

The values come from ``pipeline.roughness_model``: each segment's roughness at the axle, at the
reference speed and temperature, with the corrections fitted from the passes given. Each pass is
weighted by the share of the segment it covered (a ride that turns off halfway still counts, at
half weight). Segments that no pass covered at least half of are drawn dashed: their value rests
on short stretches. Reads ``segment_passes.csv`` from each run directory and the segment
geometry from ``network.sqlite``, and writes one self-contained HTML page. The page embeds ride
locations, so keep it with the other generated output.

With ``--public`` it writes the page meant for the public web instead: segments that touch any
privacy area or zone (from a private file outside the repo) are left out before the page is built,
and segments keep only their geometry, name, and normalized roughness; no timestamps, speeds,
pass counts, activities, or impact markers. Every area and zone applies to every rider, and the
page is refused if a contributor whose rides it shows has no area or zone of their own.

``contributor`` limits a map to one rider's rides while keeping the speed and temperature fit
from everyone's (``pipeline.gold`` builds one per contributor: a private one for the owner, and,
public-style, each contributor's own map of their rides).
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import math
import os
import sqlite3
from array import array
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from pipeline import contrib
from pipeline.calibration import Profiles
from pipeline.network import EARTH_RADIUS_M, Network, polyline_lengths, step_m
from pipeline.ride_setup import read_ride_setup
from pipeline.roughness_model import (
    MIN_TEMPERATURE_ACTIVITIES,
    MIN_TEMPERATURE_SPAN_C,
    REFERENCE_SPEED_M_S,
    REFERENCE_TEMPERATURE_C,
    REFERENCE_PRESSURE_PSI,
    ConditionFit,
    axle_pressure,
    fit_conditions,
    motion_ratio,
    setup_key,
    uncalibrated,
    segment_roughness,
    settle_point,
    weighted_mean,
    weighted_median,
)

# The Packet v1 measure each --band choice maps (segment_passes.csv columns, in g). Rides
# recorded before Packet v1 have none of them and add nothing to the map.
BANDS = {
    "total": ("median_log_vib_rms_g", "Vibration RMS, both bands (2–200 Hz)"),
    "low": ("median_log_vib_rms_low_g", "Low-band vibration RMS (2–25 Hz)"),
    "high": ("median_log_vib_rms_high_g", "High-band vibration RMS (25–200 Hz)"),
}
DEFAULT_BAND = "total"
LOG_G_TO_MG = math.log(1000.0)
# Each pass is weighted by the share of its segment it covered. Passes below MIN_COVERAGE (a few
# metres, typically GPS jitter at a turn) or with fewer than MIN_MOVING_POINTS readings are left
# out; a segment whose passes all covered less than FULL_COVERAGE is marked partial.
MIN_COVERAGE = 0.1
FULL_COVERAGE = 0.5
MIN_MOVING_POINTS = 3
# Class bounds in mg at the axle and reference speed (provisional, fixed so maps stay comparable across
# rides; they spread the first Packet v1 ride's combined-band values over all six classes), and
# one colour per class, cool for smooth and warm for rough. The colours are the stops
# of Garmin's own gradient scale (blue, light blue, green, yellow, orange, red), so the map
# reads like Garmin's ride maps.
# Values are at the axle, so the bounds are the first ride's (650, 750, 900, 1100, 1400 mg at
# its sensor) divided by its mount's motion ratio, 0.813, rounded to 25 mg.
CLASS_BREAKS_MG = (800, 925, 1100, 1350, 1725)
CLASS_COLORS = ("#1976d2", "#3b97f3", "#3fc35d", "#fac746", "#f27617", "#e02c2c")
# The private map's other view: passes per segment and direction. Fixed bounds (1, 2, 3–4, 5–9,
# 10–19, 20+), so maps stay comparable as rides add up, and one purple, light to dark, so it
# can't be mistaken for the roughness scale. The lightest step still shows on the gray basemap.
PASS_BREAKS = (2, 3, 5, 10, 20)
PASS_COLORS = ("#a78bdb", "#8a66cf", "#6d45bd", "#5530a3", "#3d1d82", "#26105c")
# The private map's third view, once pipeline.energy has a fit: the extra power a segment's
# roughness costs over the smooth reference road, in watts at the fit's speed (12 mph). Fixed
# bounds, and one teal, light to dark (even OKLab steps), apart from the other two scales.
POWER_BREAKS_W = (1, 2, 4, 8, 12)
POWER_COLORS = ("#8fd3c7", "#5cbcad", "#2fa192", "#14847a", "#0b665f", "#064a45")
# Each direction is drawn this far to the right of the way, so both stay visible.
DIRECTION_OFFSET_M = 4.0
# The only segment fields a public page carries. A whitelist, so a field added to the private
# map later is not published by accident.
PUBLIC_SEGMENT_FIELDS = ("id", "name", "value_mg", "class", "partial", "pieces")
# Covered stretches of a segment closer than this are drawn as one.
JOIN_GAP_M = 1.0
# Privacy rules for --public, kept outside the repo (treat the repo as if it could be made public):
# {"areas": [{"south": .., "west": .., "north": .., "east": ..}],   lat/lon rectangles
#  "zones": [{"lat": .., "lon": .., "radius_m": ..}]}                circles
# A rectangle covering a whole neighbourhood hides more than a circle around a house, whose
# centre the gaps would eventually give away. Each may carry "contributor": <id>, the contributor
# whose home it protects (default 1, the owner), so it can be removed when they leave; it never
# names them. Every area and zone applies to every rider's rides.
DEFAULT_PRIVACY_PATH = Path("~/.config/randosense/privacy.json")
DEFAULT_PUBLIC_OUTPUT = Path("pipeline/output/public/index.html")


def load_passes(
    run_directories: Sequence[Path],
    network_version: str,
    band: str = DEFAULT_BAND,
    motion_ratios: dict[Path, float | None] | None = None,
    setups: dict[Path, dict[str, Any] | None] | None = None,
) -> list[dict[str, Any]]:
    """Usable passes from every run, in the form ``pipeline.roughness_model`` takes: log
    values in mg as measured, with each run's motion ratio, tire pressure and setup (None when
    not known) alongside."""
    value_column = BANDS[band][0]
    passes = []
    for run_directory in run_directories:
        ratio = (motion_ratios or {}).get(run_directory)
        setup = (setups or {}).get(run_directory)
        pressure, hardware = axle_pressure(setup), setup_key(setup)
        settled_at, settled_value = temperature_settling(run_directory)
        with (run_directory / "segment_passes.csv").open(newline="", encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                if row["network_version"] != network_version:
                    raise ValueError(
                        f"{run_directory} was placed on network {row['network_version']}, "
                        f"not {network_version}; rerun pipeline.segments"
                    )
                if not row.get(value_column) or not row["mean_log_speed"]:
                    continue
                if float(row["segment_coverage"]) < MIN_COVERAGE:
                    continue
                if int(row["moving_point_count"]) < MIN_MOVING_POINTS:
                    continue
                passes.append(
                    {
                        "activity_id": row["activity_id"],
                        "segment_id": row["segment_id"],
                        "stroke_id": int(row["stroke_id"]),
                        "segment_index": int(row["segment_index"]),
                        "direction": row["direction"],
                        "start_timestamp": row["start_timestamp"],
                        "log_speed": float(row["mean_log_speed"]),
                        "temperature_c": (
                            float(row["mean_temperature_c"])
                            if row.get("mean_temperature_c")
                            else None
                        ),
                        "log_value": float(row[value_column]) + LOG_G_TO_MG,
                        "motion_ratio": ratio,
                        "pressure_psi": pressure,
                        "setup_key": hardware,
                        "weight": min(float(row["segment_coverage"]), 1.0),
                        "segment_length_m": float(row["segment_length_m"] or 0) or None,
                        # Passes from before covered stretches were recorded span the segment.
                        "covered": (
                            (float(row["covered_from_m"]), float(row["covered_to_m"]))
                            if row.get("covered_from_m") and row.get("covered_to_m")
                            else None
                        ),
                        "temperature_settled": True,
                    }
                )
                pass_ = passes[-1]
                if pass_["temperature_c"] is not None and timestamp_s(row["start_timestamp"]) < settled_at:
                    # Before the Edge reached the outside air: kept out of the temperature fit,
                    # and corrected with the settled reading instead of its own.
                    pass_["temperature_settled"] = False
                    if settled_value is not None:
                        pass_["temperature_c"] = settled_value
    return passes


def timestamp_s(text: str) -> float:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def temperature_settling(run_directory: Path) -> tuple[float, float | None]:
    """When the ride's temperature settled (seconds since the epoch) and the settled value, from
    its ``silver_records.csv`` (``roughness_model.settle_point``). Without the file, every reading
    counts as settled."""
    path = run_directory / "silver_records.csv"
    if not path.exists():
        return -math.inf, None
    readings = []
    with path.open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            if row.get("temperature_c") not in (None, ""):
                readings.append((timestamp_s(row["timestamp"]), float(row["temperature_c"])))
    return settle_point(readings)


def run_activity_id(run_directory: Path) -> str | None:
    try:
        return json.loads((run_directory / "manifest.json").read_text(encoding="utf-8"))["activity_id"]
    except (OSError, ValueError, KeyError):
        return None


def load_impacts(run_directories: Sequence[Path]) -> list[dict[str, Any]]:
    """Records whose packet saw the IMU clip at ±16 g, once per packet, at the matched position."""
    impacts = []
    for run_directory in run_directories:
        path = run_directory / "matched_records.csv"
        if not path.exists():
            continue
        previous_seq = None
        with path.open(newline="", encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                seq = row.get("packet_seq") or None
                repeat = seq is not None and seq == previous_seq
                previous_seq = seq
                if repeat or row.get("imu_clipped") != "True":
                    continue
                lat = row.get("matched_latitude_deg") or row["latitude_deg"]
                lon = row.get("matched_longitude_deg") or row["longitude_deg"]
                speed = row.get("speed_m_s")
                impacts.append(
                    {
                        "at": [round(float(lat), 6), round(float(lon), 6)],
                        "time": row["timestamp"],
                        "speed_kmh": round(float(speed) * 3.6, 1) if speed else None,
                    }
                )
    return impacts


# --- geometry ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class StrokeGeometry:
    points: list[tuple[float, float]]  # (lat, lon) along the stroke's forward direction
    names: list[tuple[float, float, str]]  # (start m, end m, way name) in stroke order
    segment_count: int


def load_strokes(network_path: Path, stroke_ids: Iterable[int]) -> dict[int, StrokeGeometry]:
    """Stroke polylines, built from their ways in stroke order."""
    wanted = sorted(set(stroke_ids))
    ways: dict[int, list[tuple[float, bool, float, str, array]]] = defaultdict(list)
    counts: dict[int, int] = {}
    connection = sqlite3.connect(f"file:{network_path}?mode=ro", uri=True)
    try:
        for start in range(0, len(wanted), 500):
            chunk = wanted[start : start + 500]
            marks = ",".join("?" * len(chunk))
            for stroke_id, offset, reversed_, length, name, blob in connection.execute(
                "SELECT stroke_id, stroke_offset_m, reversed, length_m, name, coords "
                f"FROM ways WHERE stroke_id IN ({marks})",
                chunk,
            ):
                coords = array("d")
                coords.frombytes(blob)
                ways[stroke_id].append((offset, bool(reversed_), length, name, coords))
            counts.update(
                connection.execute(
                    f"SELECT stroke_id, segment_count FROM strokes WHERE stroke_id IN ({marks})",
                    chunk,
                )
            )
    finally:
        connection.close()

    strokes = {}
    for stroke_id, members in ways.items():
        points: list[tuple[float, float]] = []
        names = []
        for offset, reversed_, length, name, coords in sorted(members, key=lambda m: m[0]):
            pairs = [(coords[i], coords[i + 1]) for i in range(0, len(coords), 2)]
            if reversed_:
                pairs.reverse()
            if points and pairs and points[-1] == pairs[0]:
                pairs = pairs[1:]
            points.extend(pairs)
            names.append((offset, offset + length, name))
        strokes[stroke_id] = StrokeGeometry(points, names, counts[stroke_id])
    return strokes


def slice_polyline(
    points: Sequence[tuple[float, float]], start_m: float, end_m: float
) -> list[tuple[float, float]]:
    """The part of a polyline between two distances along it, with interpolated ends."""
    flat = [value for point in points for value in point]
    lengths = polyline_lengths(flat)

    def at(distance: float) -> tuple[float, float]:
        for i in range(len(lengths) - 1):
            if distance <= lengths[i + 1] or i == len(lengths) - 2:
                span = lengths[i + 1] - lengths[i]
                t = 0.0 if span == 0 else min(1.0, max(0.0, (distance - lengths[i]) / span))
                (lat1, lon1), (lat2, lon2) = points[i], points[i + 1]
                return lat1 + t * (lat2 - lat1), lon1 + t * (lon2 - lon1)
        return points[-1]

    inner = [p for p, d in zip(points, lengths) if start_m < d < end_m]
    return [at(start_m), *inner, at(end_m)]


def offset_right(points: Sequence[tuple[float, float]], metres: float) -> list[tuple[float, float]]:
    """Shift a polyline sideways to the right of its direction of travel."""
    shifted = []
    for i, (lat, lon) in enumerate(points):
        a = points[max(0, i - 1)]
        b = points[min(len(points) - 1, i + 1)]
        east, north = step_m(a[0], a[1], b[0], b[1])
        length = math.hypot(east, north)
        if length == 0:
            shifted.append((lat, lon))
            continue
        right_east, right_north = north / length, -east / length
        dlat = math.degrees(right_north * metres / EARTH_RADIUS_M)
        dlon = math.degrees(right_east * metres / (EARTH_RADIUS_M * math.cos(math.radians(lat))))
        shifted.append((lat + dlat, lon + dlon))
    return shifted


def name_at(geometry: StrokeGeometry, position_m: float) -> str:
    for start, end, name in geometry.names:
        if start <= position_m <= end:
            return name
    return ""


# --- map data ---------------------------------------------------------------------------------


def covered_pieces(ranges: Iterable[tuple[float, float]], scale: float) -> list[tuple[float, float]]:
    """Union of covered stretches (segment metres), scaled to drawn distance and joined across
    small gaps."""
    pieces: list[list[float]] = []
    for start, end in sorted((a * scale, b * scale) for a, b in ranges):
        if pieces and start <= pieces[-1][1] + JOIN_GAP_M:
            pieces[-1][1] = max(pieces[-1][1], end)
        else:
            pieces.append([start, end])
    return [(a, b) for a, b in pieces if b > a]


def roughness_class(value_mg: float) -> int:
    return sum(value_mg >= bound for bound in CLASS_BREAKS_MG)


def build_segments(
    passes: Sequence[dict[str, Any]], fit: ConditionFit, strokes: dict[int, StrokeGeometry]
) -> list[dict[str, Any]]:
    by_segment: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for p in passes:
        by_segment[p["segment_id"]].append(p)
    segments = []
    for segment_id, group in by_segment.items():
        first = group[0]
        geometry = strokes.get(first["stroke_id"])
        if geometry is None or len(geometry.points) < 2:
            continue
        total = polyline_lengths([v for point in geometry.points for v in point])[-1]
        step = total / geometry.segment_count
        start = first["segment_index"] * step
        reverse = first["direction"] == "r"

        def drawn(a: float, b: float) -> list[tuple[float, float]]:
            part = slice_polyline(geometry.points, start + a, start + b)
            if reverse:
                part.reverse()
            return offset_right(part, DIRECTION_OFFSET_M)

        # The whole segment, for privacy checks; and the stretches actually ridden, for drawing.
        # Segment lengths here (from the drawn geometry) and in the network can differ slightly.
        length = float(first.get("segment_length_m") or step)
        ranges = [p.get("covered") or (0.0, length) for p in group]
        pieces = covered_pieces(ranges, step / length if length > 0 else 1.0)
        if reverse:
            pieces.reverse()
        line = drawn(0.0, step)
        value = segment_roughness(group, fit)
        weights = [p.get("weight", 1.0) for p in group]
        segments.append(
            {
                "id": segment_id,
                "name": name_at(geometry, start + step / 2),
                "value_mg": round(value),
                "class": roughness_class(value),
                "partial": max(weights) < FULL_COVERAGE,
                "measured_mg": round(math.exp(weighted_median((p["log_value"], p.get("weight", 1.0)) for p in group))),
                "speed_kmh": round(math.exp(weighted_mean([p["log_speed"] for p in group], weights)) * 3.6, 1),
                "passes": len(group),
                "pass_class": pass_class(len(group)),
                "coverage": round(sum(weights), 2),
                "activities": sorted({p["activity_id"] for p in group}),
                "first_pass": min(p["start_timestamp"] for p in group),
                "line": [[round(lat, 6), round(lon, 6)] for lat, lon in line],
                "pieces": [
                    [[round(lat, 6), round(lon, 6)] for lat, lon in drawn(a, b)] for a, b in pieces
                ],
            }
        )
    segments.sort(key=lambda s: s["value_mg"])
    return segments


def pass_class(passes: int) -> int:
    return sum(passes >= bound for bound in PASS_BREAKS)


def power_class(watts: float) -> int:
    return sum(1 for bound in POWER_BREAKS_W if watts >= bound)


def power_labels() -> list[str]:
    edges = POWER_BREAKS_W
    return ([f"<{edges[0]}"] + [f"{a}–{b}" for a, b in zip(edges, edges[1:])] + [f"{edges[-1]}+"])


def attach_energy(segments: list[dict[str, Any]], energy: dict[str, Any]) -> dict[str, Any] | None:
    """Give each segment its extra power and energy over the reference road (``pipeline.energy``)
    and return the summary the page shows, or None without a fitted bike. Private pages only."""
    from pipeline import energy as energy_model

    chosen = energy_model.primary(energy)
    if chosen is None or energy.get("reference_g") is None:
        return None
    bike, fit = chosen
    reference = energy["reference_g"]
    for s in segments:
        cost = energy_model.extra(fit, reference, s["value_mg"] / 1000)
        s["extra_w"] = round(cost["w"], 1)
        s["extra_kj_km"] = round(cost["n"], 2)
        s["power_class"] = power_class(cost["w"])
    return {
        "bike": fit.get("label") or bike,
        "mass_kg": round(fit["mass_kg"], 1),
        "speed_mph": round(fit["speed_m_s"] * 2.2369363),
        "reference_mg": round(reference * 1000),
        "reference_pct": round(energy["reference_quantile"] * 100),
        "slope_per_g": fit["slope_per_g"],
        "slope_90": fit["slope_90"] or [None, None],
        "rides": fit["rides"],
        "crr_at_reference": fit["crr_at_reference"],
        "per_ride": [
            {"date": (r.get("started") or "")[:10], "km": r["km"], "extra_kj": r["extra_kj"],
             "share_pct": r["extra_share_pct"]}
            for r in fit["per_ride"] if r.get("extra_kj") is not None
        ],
    }


def pass_labels() -> list[str]:
    """1, 2, 3–4, ... 20+: whole passes, so each class names the counts it holds."""
    bounds = (1,) + PASS_BREAKS
    labels = [str(low) if high - low == 1 else f"{low}–{high - 1}" for low, high in zip(bounds, bounds[1:])]
    return labels + [f"{PASS_BREAKS[-1]}+"]


def class_labels() -> list[str]:
    bounds = ("",) + tuple(f"{b:,}" for b in CLASS_BREAKS_MG) + ("",)
    labels = []
    for i in range(len(CLASS_COLORS)):
        low, high = bounds[i], bounds[i + 1]
        labels.append(f"< {high}" if not low else f"≥ {low}" if not high else f"{low}–{high}")
    return labels


# --- privacy ----------------------------------------------------------------------------------

# Contributor 1 is the owner (setup.contributors); privacy rules without a contributor are theirs.
OWNER_CONTRIBUTOR = 1


@dataclass(frozen=True)
class PrivacyZone:
    lat: float
    lon: float
    radius_m: float
    contributor: int = OWNER_CONTRIBUTOR


@dataclass(frozen=True)
class PrivacyArea:
    south: float
    west: float
    north: float
    east: float
    contributor: int = OWNER_CONTRIBUTOR


@dataclass(frozen=True)
class PrivacyRules:
    areas: tuple[PrivacyArea, ...] = ()
    zones: tuple[PrivacyZone, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.areas or self.zones)

    @property
    def contributors(self) -> frozenset[int]:
        """Contributors with at least one area or zone of their own."""
        return frozenset(rule.contributor for rule in (*self.areas, *self.zones))


def rule_contributor(rule: dict[str, Any], label: str) -> int:
    value = rule.get("contributor", OWNER_CONTRIBUTOR)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{label} has a contributor that is not a contributor id")
    return value


def load_privacy_rules(path: Path) -> PrivacyRules:
    """Read privacy areas and zones; refuse a missing, malformed, or empty file (a public map
    must not be built without them)."""
    try:
        data = json.loads(path.expanduser().read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ValueError(f"privacy file {path} not found; a public map needs privacy rules") from None
    except json.JSONDecodeError as error:
        raise ValueError(f"privacy file {path} is not valid JSON: {error.msg}") from None
    if not isinstance(data, dict):
        raise ValueError(f"privacy file {path} must be a JSON object")
    areas = []
    for i, area in enumerate(data.get("areas", [])):
        try:
            south, west = float(area["south"]), float(area["west"])
            north, east = float(area["north"]), float(area["east"])
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"privacy area {i} in {path} needs numeric south, west, north, east") from None
        if not (-90 <= south < north <= 90 and -180 <= west < east <= 180):
            raise ValueError(f"privacy area {i} in {path} is out of range or inverted")
        areas.append(PrivacyArea(south, west, north, east, rule_contributor(area, f"privacy area {i} in {path}")))
    zones = []
    for i, zone in enumerate(data.get("zones", [])):
        try:
            lat, lon, radius = float(zone["lat"]), float(zone["lon"]), float(zone["radius_m"])
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"privacy zone {i} in {path} needs numeric lat, lon, radius_m") from None
        if not (-90 <= lat <= 90 and -180 <= lon <= 180 and radius > 0):
            raise ValueError(f"privacy zone {i} in {path} is out of range")
        zones.append(PrivacyZone(lat, lon, radius, rule_contributor(zone, f"privacy zone {i} in {path}")))
    rules = PrivacyRules(tuple(areas), tuple(zones))
    if not rules:
        raise ValueError(f"privacy file {path} has no areas or zones; a public map needs one")
    return rules


def touches_area(area: PrivacyArea, line: Sequence[Sequence[float]]) -> bool:
    """Whether a polyline has any point inside the rectangle (Liang-Barsky clipping per leg)."""
    def inside(lat: float, lon: float) -> bool:
        return area.south <= lat <= area.north and area.west <= lon <= area.east

    if any(inside(lat, lon) for lat, lon in line):
        return True
    for (lat1, lon1), (lat2, lon2) in zip(line, line[1:]):
        d_lon, d_lat = lon2 - lon1, lat2 - lat1
        t0, t1 = 0.0, 1.0
        for p, q in (
            (-d_lon, lon1 - area.west),
            (d_lon, area.east - lon1),
            (-d_lat, lat1 - area.south),
            (d_lat, area.north - lat1),
        ):
            if p == 0:
                if q < 0:
                    break
            else:
                t = q / p
                if p < 0:
                    t0 = max(t0, t)
                else:
                    t1 = min(t1, t)
        else:
            if t0 <= t1:
                return True
    return False


def distance_to_polyline_m(zone: PrivacyZone, line: Sequence[Sequence[float]]) -> float:
    """Shortest distance from the zone centre to a polyline, in a local flat projection."""
    cos_lat = math.cos(math.radians(zone.lat))

    def xy(lat: float, lon: float) -> tuple[float, float]:
        return (
            math.radians(lon - zone.lon) * cos_lat * EARTH_RADIUS_M,
            math.radians(lat - zone.lat) * EARTH_RADIUS_M,
        )

    points = [xy(lat, lon) for lat, lon in line]
    if len(points) == 1:
        return math.hypot(*points[0])
    best = math.inf
    for (x1, y1), (x2, y2) in zip(points, points[1:]):
        dx, dy = x2 - x1, y2 - y1
        length_sq = dx * dx + dy * dy
        t = 0.0 if length_sq == 0 else max(0.0, min(1.0, -(x1 * dx + y1 * dy) / length_sq))
        best = min(best, math.hypot(x1 + t * dx, y1 + t * dy))
    return best


def is_private(rules: PrivacyRules, line: Sequence[Sequence[float]]) -> bool:
    return any(touches_area(area, line) for area in rules.areas) or any(
        distance_to_polyline_m(zone, line) <= zone.radius_m for zone in rules.zones
    )


def ride_contributor(run_directory: Path, setup: dict[str, Any] | None) -> int:
    """Whose ride it is: from ride_setup.json, else (no database, or written before contributors)
    from the activity ID (``c<n>-…`` is contributor n's, anything else the owner's)."""
    if setup and setup.get("contributor_id"):
        return int(setup["contributor_id"])
    activity_id = run_activity_id(run_directory)
    return contrib.contributor_of(activity_id) if activity_id else OWNER_CONTRIBUTOR


def check_privacy_coverage(rules: PrivacyRules, setups: dict[Path, dict[str, Any] | None]) -> None:
    """Refuse a public map with rides from a contributor who has no privacy area of their own.

    The database holds a contributor's rides until their privacy areas are marked ready; this
    catches the rules file (or the cluster Secret made from it) lagging behind that mark.
    """
    missing = sorted({ride_contributor(run, s) for run, s in setups.items()} - rules.contributors)
    if missing:
        raise ValueError(
            "the privacy rules have no area or zone for contributor(s) "
            f"{', '.join(map(str, missing))}, whose rides would be on the public map"
        )


def public_segments(segments: Sequence[dict[str, Any]], rules: PrivacyRules) -> list[dict[str, Any]]:
    """Segments safe to publish: none touching a privacy area or zone, whitelisted fields only."""
    return [
        {key: segment[key] for key in PUBLIC_SEGMENT_FIELDS}
        for segment in segments
        if not is_private(rules, segment["line"])
    ]


# --- page -------------------------------------------------------------------------------------

PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>__TITLE__</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"
  integrity="sha256-p4NxAoJBhIIN+hmNHrzRCf9tD/miZyoHS5obTRR9BMY=" crossorigin="">
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"
  integrity="sha256-20nQCchB9co0qIjJZRGuk2/Z9VM+kNiyxNV1lvTlZBo=" crossorigin=""></script>
<style>
  html, body { margin: 0; height: 100%; font: 14px/1.4 system-ui, sans-serif; color: #1f1f1f; }
  /* The hidden attribute must win over the display rules below (the view toggle, the partial key). */
  [hidden] { display: none !important; }
  #map { position: absolute; inset: 0; }
  /* The panel floats over the map: a card at the top left on wide screens, a sheet along the
     bottom on phones. Folded, it keeps only its title and the colour scale. */
  #panel { position: absolute; z-index: 1000; top: 10px; left: 10px; width: 290px;
           max-height: calc(100% - 50px); display: flex; flex-direction: column;
           background: rgba(255, 255, 255, 0.96); border-radius: 8px;
           box-shadow: 0 1px 6px rgba(0, 0, 0, 0.25); }
  #panel-head { padding: 8px 12px 6px; }
  h1 { font-size: 15px; margin: 0; }
  #panel-toggle { display: flex; width: 100%; align-items: center; justify-content: space-between;
                  gap: 8px; padding: 4px 0; border: 0; background: none; font: inherit;
                  color: inherit; cursor: pointer; text-align: left; }
  .chevron { width: 18px; height: 18px; flex: none; transition: transform 0.15s; }
  #panel.folded .chevron { transform: rotate(180deg); }
  .view { display: flex; margin: 6px 0 0; border: 1px solid #c8c8c8; border-radius: 6px;
          overflow: hidden; font-size: 12px; }
  .view label { flex: 1; text-align: center; padding: 3px 0; cursor: pointer; }
  .view label + label { border-left: 1px solid #c8c8c8; }
  .view input { position: absolute; opacity: 0; pointer-events: none; }
  .view label:has(input:checked) { background: #1f1f1f; color: #fff; }
  .view label:has(input:focus-visible) { outline: 2px solid #1976d2; outline-offset: -2px; }
  .scale { margin: 10px 0 2px; --thumb: 16px; }
  @media (pointer: coarse) { .scale { --thumb: 24px; } }
  .range { position: relative; }
  .bars { display: flex; height: 8px; border-radius: 4px; overflow: hidden; }
  .bars span { flex: 1; transition: opacity 0.1s; }
  .bars span.out { opacity: 0.2; }
  /* Two range inputs over the bar, one per end. Each reaches half a thumb past the bar on both
     sides, so a thumb's centre sits exactly on a class boundary; only the thumbs take input. */
  .range input { position: absolute; left: calc(var(--thumb) / -2); width: calc(100% + var(--thumb));
                 top: calc(4px - var(--thumb) / 2); height: var(--thumb); margin: 0; padding: 0;
                 background: none; -webkit-appearance: none; appearance: none; pointer-events: none; }
  .range input::-webkit-slider-runnable-track { height: var(--thumb); background: none; }
  .range input::-moz-range-track { background: none; }
  .range input::-webkit-slider-thumb { -webkit-appearance: none; pointer-events: auto; cursor: grab;
    width: var(--thumb); height: var(--thumb); border-radius: 50%; background: #fff;
    border: 2px solid #1f1f1f; box-sizing: border-box; box-shadow: 0 1px 3px rgba(0, 0, 0, 0.3); }
  .range input::-moz-range-thumb { pointer-events: auto; cursor: grab;
    width: var(--thumb); height: var(--thumb); border-radius: 50%; background: #fff;
    border: 2px solid #1f1f1f; box-sizing: border-box; box-shadow: 0 1px 3px rgba(0, 0, 0, 0.3); }
  .range input:focus-visible::-webkit-slider-thumb { outline: 2px solid #1976d2; outline-offset: 1px; }
  .range input:focus-visible::-moz-range-thumb { outline: 2px solid #1976d2; outline-offset: 1px; }
  .ticks { position: relative; height: 14px; margin-top: calc(var(--thumb) / 2 - 3px);
           font-size: 11px; color: #5c5c5c; }
  .range-text { font-size: 12px; color: #5c5c5c; margin: 2px 0 0; min-height: 17px; }
  .ticks span { position: absolute; top: 1px; transform: translateX(-50%); }
  .ticks .unit { right: 0; transform: none; }
  #panel-body { overflow-y: auto; padding: 4px 12px 12px; border-top: 1px solid #ececec; }
  #panel.folded #panel-body { display: none; }
  .sub { color: #5c5c5c; font-size: 12px; margin: 6px 0 8px; }
  .partial-key { display: flex; align-items: center; gap: 8px; font-size: 12px; margin: 0 0 8px; }
  h2 { font-size: 13px; margin: 12px 0 4px; }
  /* Share of all segments in each class; classes filtered out are muted. */
  .bands { display: grid; grid-template-columns: auto 1fr auto; gap: 2px 8px; align-items: center;
           font-size: 12px; }
  .band { display: contents; cursor: pointer; }
  .band > * { transition: opacity 0.1s; }
  .band.out > * { opacity: 0.3; }
  .band:hover .band-label { text-decoration: underline; }
  .band-label { white-space: nowrap; padding: 2px 0; }
  .band-track { height: 8px; }
  .band-bar { height: 100%; border-radius: 0 4px 4px 0; min-width: 2px; }
  .band-pct { text-align: right; }
  .num { font-variant-numeric: tabular-nums; }
  .energy-rides { width: 100%; border-collapse: collapse; font-size: 12px; margin-top: 4px; }
  .energy-rides th, .energy-rides td { text-align: right; padding: 2px 0 2px 8px; }
  .energy-rides th:first-child, .energy-rides td:first-child { text-align: left; padding-left: 0; }
  .energy-rides th { color: #5c5c5c; font-weight: 600; }
  .muted { color: #5c5c5c; }
  .leaflet-tooltip { font: 12px/1.4 system-ui, sans-serif; }
  #impact-toggle { display: flex; align-items: center; gap: 6px; font-size: 13px; cursor: pointer; }
  .impact-dot { width: 10px; height: 10px; border-radius: 50%; background: #fff;
                border: 2px solid #1f1f1f; box-sizing: border-box; }
  @media (max-width: 640px) {
    #panel { top: auto; left: 0; right: 0; bottom: 0; width: auto; max-height: 55%;
             border-radius: 12px 12px 0 0; }
    #panel-head { padding: 6px 14px 4px; }
    #panel-body { padding: 4px 14px 14px; }
    /* Clear of the iPhone's home indicator. */
    #panel { padding-bottom: env(safe-area-inset-bottom, 0px); }
    .band-label { padding: 5px 0; }
    /* Keep the attribution clear of the sheet. */
    .leaflet-bottom { bottom: var(--panel-height, 0px); }
  }
  /* ?embed: just the map, for a preview inside another page. */
  body.embed #panel { display: none; }
</style>
</head>
<body>
<div id="map"></div>
<aside id="panel">
  <div id="panel-head">
    <h1><button id="panel-toggle" type="button" aria-expanded="true" aria-controls="panel-body">
      <span>__HEADING__</span>
      <svg class="chevron" viewBox="0 0 20 20" aria-hidden="true"><path d="M5 12.5l5-5 5 5" fill="none"
        stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>
    </button></h1>
    <div class="view" id="view" role="radiogroup" aria-label="Colour segments by" hidden>
      <label><input type="radio" name="view" value="roughness" checked> Roughness</label>
      <label><input type="radio" name="view" value="passes"> Passes</label>
      <label id="view-power" hidden><input type="radio" name="view" value="power"> Power</label>
    </div>
    <div class="scale" id="scale" aria-label="Colour scale in mg">
      <div class="range">
        <div class="bars" id="bars"></div>
        <input type="range" id="range-low" min="0" step="1" value="0" aria-label="Lowest class shown">
        <input type="range" id="range-high" min="0" step="1" aria-label="Highest class shown">
      </div>
      <div class="ticks" id="ticks"></div>
      <p class="range-text num" id="range-text" aria-live="polite"></p>
    </div>
  </div>
  <div id="panel-body">
    <p class="sub">__MEASURE__ (mg) normalized to __REF__. Each direction is drawn on its
    right-hand side. __SUMMARY__</p>
    <div id="energy" hidden>
      <p class="sub" id="energy-text"></p>
      <table class="energy-rides"><thead><tr><th>Ride</th><th>km</th><th>extra kJ</th><th>of work</th></tr></thead>
      <tbody id="energy-rides"></tbody></table>
    </div>
    <div class="partial-key" id="partial-key" hidden><svg width="22" height="8"><line x1="1" y1="4" x2="21" y2="4"
      stroke="#888" stroke-width="4" stroke-dasharray="4 7" stroke-linecap="round"/></svg>partly ridden segment</div>
    <label id="impact-toggle"><input type="checkbox" checked> <span class="impact-dot"></span>
    IMU clipped at ±16 g (<span id="impact-count"></span>)</label>
    __LINKS__
    <h2 id="bands-heading">Segments by roughness</h2>
    <div class="bands" id="bands" role="list"></div>
  </div>
</aside>
<script>
const DATA = __DATA__;
const EMBED = new URLSearchParams(location.search).has("embed");
if (EMBED) document.body.classList.add("embed");
const PHONE = matchMedia("(max-width: 640px)");
// A wider hit area for fingers: segments are thin lines.
const renderer = L.canvas({ tolerance: matchMedia("(pointer: coarse)").matches ? 10 : 3 });
const map = L.map("map", { renderer, zoomControl: false });
if (!EMBED) L.control.zoom({ position: "topright" }).addTo(map);
L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Light_Gray_Base/MapServer/tile/{z}/{y}/{x}", {
  maxNativeZoom: 16, maxZoom: 19,
  attribution: "Basemap &copy; Esri, HERE, Garmin, &copy; OpenStreetMap contributors · Segments from OpenStreetMap"
}).addTo(map);

const panel = document.getElementById("panel");
const toggle = document.getElementById("panel-toggle");
function setFolded(folded) {
  panel.classList.toggle("folded", folded);
  toggle.setAttribute("aria-expanded", String(!folded));
  toggle.title = folded ? "Show details" : "Hide details";
}
toggle.onclick = () => setFolded(!panel.classList.contains("folded"));
setFolded(PHONE.matches);  // on a phone, the map comes first
new ResizeObserver(() => document.documentElement.style.setProperty(
  "--panel-height", `${EMBED ? 0 : panel.offsetHeight}px`)).observe(panel);
// Room around fitted bounds for whatever the panel covers.
function fitOptions(extra = {}) {
  const r = panel.getBoundingClientRect();
  if (EMBED) return { padding: [20, 20], ...extra };
  return PHONE.matches
    ? { paddingTopLeft: [20, 20], paddingBottomRight: [20, r.height + 20], ...extra }
    : { paddingTopLeft: [r.right + 10, 20], paddingBottomRight: [20, 20], ...extra };
}

// Two ways to colour the segments: roughness (the default, and the only one on a public page,
// which carries no pass counts) or passes per segment and direction.
// Each view keeps its own filter: the classes from low up to (not including) high are shown.
const VIEWS = {
  roughness: { classes: DATA.classes, breaks: DATA.breaks, unit: "mg", classOf: s => s.class,
               heading: "Segments by roughness", key: s => s.value_mg,
               span: (low, high) => low === null ? `below ${high.toLocaleString()} mg`
                 : high === null ? `${low.toLocaleString()} mg and up`
                 : `${low.toLocaleString()}–${high.toLocaleString()} mg` },
  passes: { classes: DATA.pass_classes, breaks: DATA.pass_breaks, unit: "passes", classOf: s => s.pass_class,
            heading: "Segments by passes", key: s => s.passes,
            span: (low, high) => {
              low = low ?? 1;
              if (high === null) return `${low}+ passes`;
              return high - 1 === low ? `${low} pass${low === 1 ? "" : "es"}` : `${low}–${high - 1} passes`;
            } },
  power: { classes: DATA.power_classes, breaks: DATA.power_breaks, unit: "W", classOf: s => s.power_class,
           heading: "Segments by extra power", key: s => s.extra_w,
           span: (low, high) => low === null ? `under ${high} W`
             : high === null ? `${low} W and up` : `${low}–${high} W` },
};
for (const view of Object.values(VIEWS)) if (view.classes) { view.low = 0; view.high = view.classes.length; }
let current = "roughness";
const bars = document.getElementById("bars"), ticks = document.getElementById("ticks");
function drawScale(view) {
  bars.replaceChildren(); ticks.replaceChildren();
  document.getElementById("scale").setAttribute("aria-label", `Colour scale in ${view.unit}`);
  view.classes.forEach((c, i) => {
    const bar = document.createElement("span");
    bar.style.background = c.color;
    bar.title = `${c.label} ${view.unit}`;
    bars.appendChild(bar);
    if (i > 0) {
      const tick = document.createElement("span");
      tick.className = "num";
      tick.style.left = `${(100 * i) / view.classes.length}%`;
      tick.textContent = view.breaks[i - 1].toLocaleString();
      ticks.appendChild(tick);
    }
  });
  const unit = document.createElement("span");
  unit.className = "unit";
  unit.textContent = view.unit;
  ticks.appendChild(unit);
}
const hasPartial = DATA.segments.some(s => s.partial);

const esc = s => String(s).replace(/[&<>"]/g, ch => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[ch]);
const describe = s => `<b>${esc(s.name || "Unnamed way")}</b><br>`
  + `<span class="num">${s.value_mg.toLocaleString()} mg</span> at ${DATA.reference}`
  + (s.partial ? `<br><span class="muted">from partial passes only</span>` : "")
  + (DATA.public ? "" : `<br><span class="muted">measured ${s.measured_mg.toLocaleString()} mg at ${s.speed_kmh} km/h · `
  + `${s.passes} pass${s.passes === 1 ? "" : "es"} (${s.coverage} segment lengths)<br>${esc(s.id)} · ${s.first_pass.replace("T", " ").replace("Z", " UTC")}</span>`)
  + (s.extra_w === undefined ? "" : `<br><span class="num">${s.extra_w > 0 ? "+" : ""}${s.extra_w} W</span> at `
  + `${DATA.energy.speed_mph} mph over the smooth reference road (${s.extra_kj_km > 0 ? "+" : ""}${s.extra_kj_km} kJ/km)`);

const layers = {};
for (const s of DATA.segments) {
  const style = { color: DATA.classes[s.class].color, weight: 4, opacity: 0.95, lineCap: "round",
                  dashArray: s.partial ? "4 7" : null };
  const line = L.polyline(s.pieces, style).addTo(map);
  line.segment = s;
  line.bindTooltip(describe(s), { sticky: true });
  line.on("mouseover", () => line.setStyle({ weight: 8 }));
  line.on("mouseout", () => line.setStyle({ weight: 4 }));
  layers[s.id] = line;
}
const all = L.featureGroup(Object.values(layers));
if (DATA.segments.length) map.fitBounds(all.getBounds(), fitOptions());

const impacts = L.layerGroup(DATA.impacts.map(i =>
  L.circleMarker(i.at, { radius: 5, color: "#1f1f1f", weight: 2, fillColor: "#fff", fillOpacity: 1 })
    .bindTooltip(`<b>IMU clipped (±16 g)</b><br><span class="muted">${i.time.replace("T", " ").replace("Z", " UTC")}`
      + (i.speed_kmh === null ? "" : ` · ${i.speed_kmh} km/h`) + `</span>`)
)).addTo(map);
document.getElementById("impact-count").textContent = DATA.impacts.length;
if (DATA.public) {
  document.getElementById("impact-toggle").remove();
} else {
  document.querySelector("#impact-toggle input").onchange = e =>
    e.target.checked ? impacts.addTo(map) : impacts.remove();
}

const bands = document.getElementById("bands");
// One row per class: its share of all segments (each direction counts once), whatever the filter.
function drawBands(view) {
  bands.replaceChildren();
  const counts = view.classes.map(() => 0);
  for (const s of DATA.segments) counts[view.classOf(s)] += 1;
  const total = DATA.segments.length || 1, most = Math.max(...counts, 1);
  view.classes.forEach((c, i) => {
    const pct = (100 * counts[i]) / total;
    const row = document.createElement("div");
    row.className = "band";
    row.setAttribute("role", "listitem");
    row.title = `${counts[i].toLocaleString()} segments · click to show only these`;
    row.innerHTML = `<span class="band-label num">${esc(c.label)} ${view.unit}</span>`
      + `<span class="band-track"><span class="band-bar" style="display:block;width:${(100 * counts[i]) / most}%;`
      + `background:${c.color}"></span></span>`
      + `<span class="band-pct num">${pct < 0.5 && counts[i] ? "<1" : Math.round(pct)}%</span>`;
    // Click a class to show only it; click it again to show every class.
    row.onclick = () => {
      const only = view.low === i && view.high === i + 1;
      [view.low, view.high] = only ? [0, view.classes.length] : [i, i + 1];
      rangeLow.value = view.low;
      rangeHigh.value = view.high;
      applyFilter();
    };
    bands.appendChild(row);
  });
}
const rangeLow = document.getElementById("range-low"), rangeHigh = document.getElementById("range-high");
function showView(name) {
  current = name;
  const view = VIEWS[name];
  drawScale(view);
  rangeLow.max = rangeHigh.max = view.classes.length;
  rangeLow.value = view.low;
  rangeHigh.value = view.high;
  // Partial passes say how far to trust a roughness value; they don't change a count.
  document.getElementById("partial-key").hidden = !(hasPartial && name === "roughness");
  for (const s of DATA.segments) {
    layers[s.id].setStyle({ color: view.classes[view.classOf(s)].color,
                            dashArray: s.partial && name === "roughness" ? "4 7" : null });
  }
  document.getElementById("bands-heading").textContent = view.heading;
  if (DATA.energy) document.getElementById("energy").hidden = name !== "power";
  drawBands(view);
  applyFilter();
}
function applyFilter() {
  const view = VIEWS[current], n = view.classes.length;
  [...bars.children].forEach((bar, i) => bar.classList.toggle("out", i < view.low || i >= view.high));
  const lowBound = view.low === 0 ? null : view.breaks[view.low - 1];
  const highBound = view.high === n ? null : view.breaks[view.high - 1];
  rangeLow.setAttribute("aria-valuetext", lowBound === null ? "lowest" : view.span(lowBound, null));
  rangeHigh.setAttribute("aria-valuetext", highBound === null ? "highest" : view.span(null, highBound));
  const shown = DATA.segments.filter(s => view.classOf(s) >= view.low && view.classOf(s) < view.high);
  const shownIds = new Set(shown.map(s => s.id));
  for (const s of DATA.segments) {
    const line = layers[s.id];
    if (!shownIds.has(s.id)) line.remove();
    else if (!map.hasLayer(line)) line.addTo(map);
  }
  // Highest values drawn last, so they stay on top where directions overlap.
  const ordered = shown.sort((a, b) => view.key(a) - view.key(b));
  for (const s of ordered) layers[s.id].bringToFront();
  impacts.eachLayer(marker => marker.bringToFront());  // the clipping markers sit on top
  const total = DATA.segments.length.toLocaleString();
  document.getElementById("range-text").textContent = view.low === 0 && view.high === n
    ? `All ${total} segments · drag the ends to filter`
    : `${lowBound === null && highBound === null ? "" : view.span(lowBound, highBound)}: `
      + `${shown.length.toLocaleString()} of ${total} segments`;
  [...bands.children].forEach((row, i) => row.classList.toggle("out", i < view.low || i >= view.high));
}
// The ends can't cross: at least one class always stays shown.
rangeLow.oninput = () => {
  const view = VIEWS[current];
  view.low = Math.min(Number(rangeLow.value), view.high - 1);
  rangeLow.value = view.low;
  applyFilter();
};
rangeHigh.oninput = () => {
  const view = VIEWS[current];
  view.high = Math.max(Number(rangeHigh.value), view.low + 1);
  rangeHigh.value = view.high;
  applyFilter();
};
if (DATA.energy) {
  const e = DATA.energy;
  document.getElementById("view-power").hidden = false;
  document.getElementById("energy-text").textContent = `Extra rolling resistance over the smooth reference road `
    + `(the smoothest ${e.reference_pct}% of segments, ${e.reference_mg.toLocaleString()} mg), for the ${e.bike} at `
    + `${e.mass_kg} kg and ${e.speed_mph} mph: Crr rises ${e.slope_per_g} per g of roughness (90% range `
    + `${e.slope_90[0]}–${e.slope_90[1]}, from ${e.rides} power rides). Crr on the reference road ${e.crr_at_reference}. `
    + `In joules per metre the cost is the same at any speed. Each ride below: the extra energy its roads cost, `
    + `and that as a share of the work it put in.`;
  document.getElementById("energy-rides").innerHTML = e.per_ride.map(r =>
    `<tr><td>${esc(r.date)}</td><td class="num">${r.km}</td><td class="num">${r.extra_kj}</td>`
    + `<td class="num">${r.share_pct}%</td></tr>`).join("");
}
if (!DATA.public && DATA.pass_classes) {
  document.getElementById("view").hidden = false;
  for (const input of document.querySelectorAll("#view input")) input.onchange = () => showView(input.value);
}
showView("roughness");
</script>
</body>
</html>
"""


def render_page(
    segments: list[dict[str, Any]],
    fit: ConditionFit,
    activity_ids: Sequence[str],
    impacts: Sequence[dict[str, Any]] = (),
    band: str = DEFAULT_BAND,
    public: bool = False,
    uncorrected_count: int = 0,
    title: str = "Road roughness",
    links: Sequence[tuple[str, str]] = (),
    energy: dict[str, Any] | None = None,
) -> str:
    reference = f"the axle at {REFERENCE_SPEED_M_S * 3.6:.0f} km/h (15 mph)"
    if fit.method == "none":
        fit_text = "Speed not corrected (too few passes)."
    else:
        basis = (
            f"{fit.group_count} segments ridden more than once in the same direction"
            if fit.method == "within-segment"
            else f"{fit.pass_count} passes, pooled"
        )
        fit_text = f"Speed exponent {fit.speed_exponent:.2f} ({basis})."
        if fit.temperature_coef is not None:
            reference += f" and {REFERENCE_TEMPERATURE_C:.0f} °C"
            percent = (math.exp(fit.temperature_coef) - 1) * 100
            fit_text += f" Temperature effect {percent:+.1f}% per °C."
        else:
            fit_text += (
                " Temperature not corrected (needs passes from at least "
                f"{MIN_TEMPERATURE_ACTIVITIES} rides spanning {MIN_TEMPERATURE_SPAN_C:.0f} °C)."
            )
        if fit.grade_coef is not None:
            reference += " on the level"
            percent = (math.exp(0.01 * fit.grade_coef) - 1) * 100
            fit_text += f" Climbing effort {percent:+.1f}% per 1% of grade"
            own = [k for setup, k in fit.grade_coefs.items() if setup != fit.reference_setup]
            if own:
                fit_text += " (setups fitted on their own: " + ", ".join(
                    f"{(math.exp(0.01 * k) - 1) * 100:+.1f}%" for k in sorted(own)) + ")"
            fit_text += "."
        if fit.pressure_coef is not None:
            reference += f", tire at {REFERENCE_PRESSURE_PSI:.0f} psi"
            percent = (math.exp(fit.pressure_coef * math.log(1.1)) - 1) * 100
            fit_text += f" Tire pressure {percent:+.1f}% per 10% more pressure."
        if fit.setup_factors:
            reference += ", as the most-ridden setup reads"
            fit_text += " Other setups: " + ", ".join(
                f"{(math.exp(u) - 1) * 100:+.0f}%" for u in sorted(fit.setup_factors.values())) + "."
    if uncorrected_count:
        fit_text += (
            f" {uncorrected_count} ride{'s' if uncorrected_count != 1 else ''} not scaled to the"
            " axle (mount position unknown)."
        )
    if public:
        summary = f"{len(segments)} segments. {fit_text}"
    else:
        summary = (
            f"{len(segments)} segments from {len(activity_ids)} "
            f"activit{'y' if len(activity_ids) == 1 else 'ies'}. {fit_text}"
        )
    data = {
        "public": public,
        "reference": reference,
        "classes": [{"color": c, "label": l} for c, l in zip(CLASS_COLORS, class_labels())],
        "breaks": list(CLASS_BREAKS_MG),
        **({} if public else {
            "pass_classes": [{"color": c, "label": l} for c, l in zip(PASS_COLORS, pass_labels())],
            "pass_breaks": list(PASS_BREAKS),
        }),
        **({} if public or energy is None else {
            "power_classes": [{"color": c, "label": l} for c, l in zip(POWER_COLORS, power_labels())],
            "power_breaks": list(POWER_BREAKS_W),
            "energy": energy,
        }),
        "segments": segments,
        "impacts": [] if public else list(impacts),
    }
    payload = json.dumps(data, separators=(",", ":")).replace("</", "<\\/")
    return (
        PAGE.replace("__TITLE__", html.escape(title))
        .replace("__HEADING__", html.escape(title))
        .replace("__LINKS__", "" if public or not links else
                 '<p class="sub">' + " · ".join(f'<a href="{html.escape(href)}">{html.escape(label)}</a>'
                                               for label, href in links) + "</p>")
        .replace("__MEASURE__", html.escape(BANDS[band][1]))
        .replace("__REF__", html.escape(reference))
        .replace("__SUMMARY__", html.escape(summary))
        .replace("__DATA__", payload)
    )


def ride_passes(
    run_directories: Sequence[Path], network_version: str, band: str = DEFAULT_BAND,
    network_path: Path | None = None,
) -> tuple[list[dict[str, Any]], dict[Path, dict[str, Any] | None], list[str]]:
    """The passes the model is fitted from, each run's ride setup, and the rides held back.

    Rides held by pipeline.ride_setup (no sensor installed, the bike disagrees with the
    installation, or the contributor's privacy areas are not marked ready) stay off the map until
    that is fixed. Owner rides with no ride_setup.json (no database configured) are used, with
    their setup unknown; a contributor's ride without one is held, since nothing has checked that
    their privacy areas are ready. The returned setups cover only the runs used. With the network's
    path, each pass gets its grade from the elevation profiles beside it (``attach_grades``).
    """
    setups = {run: read_ride_setup(run) for run in run_directories}

    def is_held(run: Path, setup: dict[str, Any] | None) -> bool:
        if setup is None:
            return ride_contributor(run, None) != OWNER_CONTRIBUTOR
        return setup["status"] == "held"

    held = sorted((s["activity_id"] if s else run_activity_id(run) or run.name) for run, s in setups.items() if is_held(run, s))
    used = {run: s for run, s in setups.items() if not is_held(run, s)}
    ratios = {run: motion_ratio(s) for run, s in used.items()}
    passes = load_passes(list(used), network_version, band, ratios, used)
    if network_path is not None:
        attach_grades(passes, network_path, network_version)
    return passes, used, held


def attach_grades(passes: Sequence[dict[str, Any]], network_path: Path, network_version: str) -> None:
    """Set each pass's ``grade``: its segment's rise over run in the direction ridden, from
    ``elevation.sqlite`` beside the network (end to end over the segment; bridges and tunnels are
    already straight lines there). Without profiles, or for a stroke without one, it stays None."""
    elevation_path = network_path.parent / "elevation.sqlite"  # pipeline.elevation
    if not elevation_path.exists():
        return
    connection = sqlite3.connect(f"file:{elevation_path}?mode=ro", uri=True)
    try:
        version = dict(connection.execute("SELECT key, value FROM meta"))["network_version"]
    finally:
        connection.close()
    connection = sqlite3.connect(f"file:{network_path}?mode=ro", uri=True)
    try:
        strokes = {sid: (length, count) for sid, length, count in
                   connection.execute("SELECT stroke_id, length_m, segment_count FROM strokes")}
    finally:
        connection.close()
    if version != network_version:
        raise ValueError("elevation profiles were built for another network version")
    profiles = Profiles(elevation_path)
    try:
        for p in passes:
            p["grade"] = None
            length, count = strokes.get(p["stroke_id"], (None, None))
            if not length or not count:
                continue
            step = length / count
            a = profiles.at(p["stroke_id"], p["segment_index"] * step)
            b = profiles.at(p["stroke_id"], (p["segment_index"] + 1) * step)
            if a is not None and b is not None and step > 0:
                grade = (b - a) / step
                p["grade"] = grade if p["direction"] == "f" else -grade
    finally:
        profiles.close()


def build_map(
    network_path: Path,
    run_directories: Sequence[Path],
    output: Path,
    band: str = DEFAULT_BAND,
    privacy: PrivacyRules | None = None,
    contributor: int | None = None,
    title: str = "Road roughness",
    links: Sequence[tuple[str, str]] = (),
    energy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Write the map. With privacy rules it is the public page (see the module docstring); with
    ``contributor``, only that rider's rides (the fit still comes from everyone's)."""
    public = privacy is not None
    if public and not privacy:
        raise ValueError("a public map needs at least one privacy area or zone")
    network = Network(network_path)
    try:
        version = network.version
    finally:
        network.close()
    passes, setups, held = ride_passes(run_directories, version, band, network_path)
    run_directories = list(setups)
    # Setups of the rides that actually put passes on the map.
    contributing = {p["activity_id"] for p in passes}
    if public:
        # Every ride not held, whether or not it put passes on the map: stricter, never looser.
        check_privacy_coverage(privacy, setups)
    fingerprints = {
        s["setup_fingerprint"]
        for s in setups.values()
        if s and s["status"] == "resolved" and s["activity_id"] in contributing
    }
    unknown_setup = sum(
        1 for run in run_directories if setups[run] is None and run_activity_id(run) in contributing
    )
    fit = fit_conditions(passes)
    # A setup without a factor yet (too few roads in common with the reference) is used as measured.
    uncalibrated_rides = sorted({p["activity_id"] for p in passes if uncalibrated(p, fit)})
    rider_of = {run_activity_id(run) or run.name: ride_contributor(run, s) for run, s in setups.items()}
    riders = sorted({rider_of.get(p["activity_id"], OWNER_CONTRIBUTOR) for p in passes})
    if contributor is not None:
        passes = [p for p in passes if rider_of.get(p["activity_id"]) == contributor]
        run_directories = [run for run in run_directories if rider_of.get(run_activity_id(run) or run.name) == contributor]
    uncorrected = sorted({p["activity_id"] for p in passes if p["motion_ratio"] is None})
    strokes = load_strokes(network_path, (p["stroke_id"] for p in passes))
    segments = build_segments(passes, fit, strokes)
    activity_ids = sorted({p["activity_id"] for p in passes})
    all_segment_count = len(segments)
    if public:
        segments = public_segments(segments, privacy)
        impacts: list[dict[str, Any]] = []
    else:
        impacts = load_impacts(run_directories)
    output.parent.mkdir(parents=True, exist_ok=True)
    # The power view (pipeline.energy's fit) is private, like the pass counts.
    power = attach_energy(segments, energy) if energy and not public and contributor is None else None
    page = render_page(segments, fit, activity_ids, impacts, band, public, len(uncorrected), title, links, power)
    output.write_text(page, encoding="utf-8")
    return {
        "public": public,
        "network_version": version,
        "pass_count": len(passes),
        "segment_count": len(segments),
        "partial_segment_count": sum(1 for s in segments if s["partial"]),
        "withheld_segment_count": all_segment_count - len(segments),
        "held_activity_ids": held,
        "setup_count": len(fingerprints),
        "unknown_setup_count": unknown_setup,
        "uncorrected_activity_ids": uncorrected,
        "activity_ids": activity_ids,
        "speed_exponent": fit.speed_exponent,
        "speed_fit": fit.method,
        "temperature_coef": fit.temperature_coef,
        "grade_coef": fit.grade_coef,
        "grade_coefs": {key: round(value, 4) for key, value in fit.grade_coefs.items()},
        "impact_count": len(impacts),
        "riders": riders,
        "pressure_coef": fit.pressure_coef,
        "setup_factors": {key: round(value, 4) for key, value in fit.setup_factors.items()},
        "uncalibrated_activity_ids": uncalibrated_rides,
    }


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("run_directories", type=Path, nargs="+", help="run directories with segment passes")
    parser.add_argument(
        "--network",
        type=Path,
        default=Path(os.environ["RANDOSENSE_NETWORK"]) if os.environ.get("RANDOSENSE_NETWORK") else None,
        help="network.sqlite (default: $RANDOSENSE_NETWORK, or the only one under pipeline/output/network)",
    )
    parser.add_argument(
        "--band",
        choices=sorted(BANDS),
        default=DEFAULT_BAND,
        help="vibration measure to map (default: total, both bands combined)",
    )
    parser.add_argument(
        "--public",
        action="store_true",
        help=f"write the public page: private areas removed, private details stripped "
        f"(default output {DEFAULT_PUBLIC_OUTPUT})",
    )
    parser.add_argument(
        "--privacy",
        type=Path,
        default=Path(os.environ.get("RANDOSENSE_PRIVACY", DEFAULT_PRIVACY_PATH)),
        help=f"privacy areas and zones for --public (default: $RANDOSENSE_PRIVACY or {DEFAULT_PRIVACY_PATH})",
    )
    parser.add_argument("--energy", type=Path, default=None,
                        help="pipeline.energy's energy.json, for the private map's power view")
    parser.add_argument("-o", "--output", type=Path, default=None)
    args = parser.parse_args(argv)
    from pipeline.ingest import find_network

    try:
        network_path = args.network or find_network(Path("pipeline/output/network"))
        privacy = load_privacy_rules(args.privacy) if args.public else None
        if args.output is None:
            args.output = DEFAULT_PUBLIC_OUTPUT if args.public else Path("pipeline/output/heatmap.html")
        power = json.loads(args.energy.read_text(encoding="utf-8")) if args.energy else None
        summary = build_map(network_path, args.run_directories, args.output, args.band, privacy, energy=power)
    except (OSError, ValueError, KeyError) as error:
        parser.error(str(error))
    if summary["held_activity_ids"]:
        print(f"left out, held by ride_setup: {', '.join(summary['held_activity_ids'])}")
    if summary["unknown_setup_count"]:
        print(f"{summary['unknown_setup_count']} run(s) have no ride_setup.json; their setup is unknown")
    if summary["uncorrected_activity_ids"]:
        print(
            "not scaled to the axle (no wheel motion ratio): "
            + ", ".join(summary["uncorrected_activity_ids"])
        )
    if summary["setup_count"] > 1:
        print(
            f"note: {summary['setup_count']} different setups are mixed; values are scaled to the "
            "axle by each mount's motion ratio, but other setup differences (tires, pressure) are "
            "not corrected yet"
        )
    coef = summary["temperature_coef"]
    temperature = "not fitted" if coef is None else f"{(math.exp(coef) - 1) * 100:+.1f}% per °C"
    print(
        f"{args.output}: {summary['segment_count']} segments "
        f"({summary['partial_segment_count']} partly ridden) from {summary['pass_count']} passes, "
        f"speed exponent {summary['speed_exponent']:.2f} ({summary['speed_fit']}), "
        f"temperature {temperature}, "
        + (
            f"{summary['withheld_segment_count']} segments withheld for privacy (public page)"
            if summary["public"]
            else f"{summary['impact_count']} clipped impacts"
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
