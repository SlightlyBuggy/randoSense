#!/usr/bin/env python3
"""Draw a roughness map from segment passes: one line per segment and direction, coloured by
Packet v1 vibration RMS normalized to a reference speed (and temperature, once rides cover
enough of a range), with dots where the IMU clipped.

A provisional stand-in for the gold model in ``docs/DESIGN.md``: there is one setup so far, so
the setup term is left out, and the speed exponent is fitted from the passes given. Each pass's
median log RMS is moved to the reference speed with that exponent, and a segment's value is the
median over its passes. Reads ``segment_passes.csv`` from each run directory and the segment
geometry from ``network.sqlite``, and writes one self-contained HTML page. The page embeds ride
locations, so keep it with the other generated output.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import math
import os
import sqlite3
import statistics
from array import array
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pipeline.network import EARTH_RADIUS_M, Network, polyline_lengths, step_m

# DESIGN.md's reference conditions for normalized roughness: 15 mph and 20 °C.
REFERENCE_SPEED_M_S = 6.7056
REFERENCE_TEMPERATURE_C = 20.0
# The Packet v1 measure each --band choice maps (segment_passes.csv columns, in g). Rides
# recorded before Packet v1 have none of them and add nothing to the map.
BANDS = {
    "total": ("median_log_vib_rms_g", "Vibration RMS, both bands (2–200 Hz)"),
    "low": ("median_log_vib_rms_low_g", "Low-band vibration RMS (2–25 Hz)"),
    "high": ("median_log_vib_rms_high_g", "High-band vibration RMS (25–200 Hz)"),
}
DEFAULT_BAND = "total"
LOG_G_TO_MG = math.log(1000.0)
# Passes that saw too little of their segment are left out.
MIN_COVERAGE = 0.5
MIN_MOVING_POINTS = 3
# The exponent is fitted within locations ridden more than once (either direction) when there
# are at least this many; otherwise it falls back to a pooled fit across all passes.
MIN_WITHIN_GROUPS = 10
# Temperature (the Edge's reading) enters the fit only once the passes come from enough rides
# over a wide enough range. With fewer, a temperature term would just absorb whatever else
# differed between the days.
MIN_TEMPERATURE_ACTIVITIES = 3
MIN_TEMPERATURE_SPAN_C = 8.0
# Class bounds in mg at the reference speed (provisional, fixed so maps stay comparable across
# rides; they spread the first Packet v1 ride's combined-band values over all six classes), and
# one colour per class, cool for smooth and warm for rough. The colours are the stops
# of Garmin's own gradient scale (blue, light blue, green, yellow, orange, red), so the map
# reads like Garmin's ride maps.
CLASS_BREAKS_MG = (650, 750, 900, 1100, 1400)
CLASS_COLORS = ("#1976d2", "#3b97f3", "#3fc35d", "#fac746", "#f27617", "#e02c2c")
# Each direction is drawn this far to the right of the way, so both stay visible.
DIRECTION_OFFSET_M = 4.0


@dataclass(frozen=True)
class SpeedFit:
    exponent: float
    method: str  # "within-location", "pooled", or "none"
    pass_count: int
    group_count: int
    # Change in ln RMS per °C, or None when temperature was not fitted.
    temperature_coef: float | None = None


def load_passes(
    run_directories: Sequence[Path], network_version: str, band: str = DEFAULT_BAND
) -> list[dict[str, Any]]:
    """Usable passes from every run, as dicts with parsed numbers (log values in mg)."""
    value_column = BANDS[band][0]
    passes = []
    for run_directory in run_directories:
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
                    }
                )
    return passes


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


def _least_squares(rows: Sequence[tuple[Sequence[float], float]]) -> list[float] | None:
    """Coefficients of y on already-centred x columns (no intercept), or None if singular."""
    k = len(rows[0][0])
    xtx = [[sum(x[i] * x[j] for x, _ in rows) for j in range(k)] for i in range(k)]
    xty = [sum(x[i] * y for x, y in rows) for i in range(k)]
    # Gauss-Jordan elimination with partial pivoting; k is 1 or 2.
    m = [row + [b] for row, b in zip(xtx, xty)]
    for col in range(k):
        pivot = max(range(col, k), key=lambda r: abs(m[r][col]))
        if abs(m[pivot][col]) <= 1e-12:
            return None
        m[col], m[pivot] = m[pivot], m[col]
        for r in range(k):
            if r != col:
                factor = m[r][col] / m[col][col]
                m[r] = [a - factor * b for a, b in zip(m[r], m[col])]
    return [m[i][k] / m[i][i] for i in range(k)]


def _centred(group: Sequence[dict[str, Any]], use_temperature: bool):
    def xs(p: dict[str, Any]) -> list[float]:
        return [p["log_speed"], p["temperature_c"]] if use_temperature else [p["log_speed"]]

    means = [statistics.fmean(col) for col in zip(*(xs(p) for p in group))]
    my = statistics.fmean(p["log_value"] for p in group)
    return [([v - m for v, m in zip(xs(p), means)], p["log_value"] - my) for p in group]


def temperature_usable(passes: Sequence[dict[str, Any]]) -> bool:
    with_temperature = [p for p in passes if p.get("temperature_c") is not None]
    if len({p["activity_id"] for p in with_temperature}) < MIN_TEMPERATURE_ACTIVITIES:
        return False
    temperatures = [p["temperature_c"] for p in with_temperature]
    return max(temperatures) - min(temperatures) >= MIN_TEMPERATURE_SPAN_C


def fit_speed_exponent(passes: Sequence[dict[str, Any]]) -> SpeedFit:
    """Fit ln value = location effect + exponent · ln speed [+ coef · temperature].

    A location is a segment regardless of direction, so out-and-back rides pair up. Comparing
    passes at the same place keeps rough roads that happen to be ridden slowly from biasing the
    exponent; with too few repeated locations, it falls back to one pooled regression. The
    temperature term is included only when ``temperature_usable`` allows it, and then only
    passes with a temperature take part in the fit.
    """
    use_temperature = temperature_usable(passes)
    if use_temperature:
        passes = [p for p in passes if p.get("temperature_c") is not None]

    def result(coefs: list[float], method: str, pass_count: int, group_count: int) -> SpeedFit:
        coef = coefs[1] if use_temperature else None
        return SpeedFit(coefs[0], method, pass_count, group_count, coef)

    groups: dict[tuple[int, int], list[dict[str, Any]]] = defaultdict(list)
    for p in passes:
        groups[(p["stroke_id"], p["segment_index"])].append(p)
    repeated = [g for g in groups.values() if len(g) >= 2]
    if len(repeated) >= MIN_WITHIN_GROUPS:
        rows = [row for group in repeated for row in _centred(group, use_temperature)]
        coefs = _least_squares(rows)
        if coefs is not None:
            return result(coefs, "within-location", len(rows), len(repeated))
    if len(passes) >= 2:
        coefs = _least_squares(_centred(passes, use_temperature))
        if coefs is not None:
            return result(coefs, "pooled", len(passes), 0)
    return SpeedFit(0.0, "none", len(passes), 0)


def normalized_log(p: dict[str, Any], fit: SpeedFit) -> float:
    """A pass's log value moved to the reference speed and, if fitted, reference temperature."""
    value = p["log_value"] - fit.exponent * (p["log_speed"] - math.log(REFERENCE_SPEED_M_S))
    if fit.temperature_coef is not None and p.get("temperature_c") is not None:
        value -= fit.temperature_coef * (p["temperature_c"] - REFERENCE_TEMPERATURE_C)
    return value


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


def roughness_class(value_mg: float) -> int:
    return sum(value_mg >= bound for bound in CLASS_BREAKS_MG)


def build_segments(
    passes: Sequence[dict[str, Any]], fit: SpeedFit, strokes: dict[int, StrokeGeometry]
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
        line = slice_polyline(geometry.points, start, start + step)
        if first["direction"] == "r":
            line.reverse()
        line = offset_right(line, DIRECTION_OFFSET_M)
        value = math.exp(statistics.median(normalized_log(p, fit) for p in group))
        segments.append(
            {
                "id": segment_id,
                "name": name_at(geometry, start + step / 2),
                "value_mg": round(value),
                "class": roughness_class(value),
                "measured_mg": round(math.exp(statistics.median(p["log_value"] for p in group))),
                "speed_kmh": round(math.exp(statistics.fmean(p["log_speed"] for p in group)) * 3.6, 1),
                "passes": len(group),
                "activities": sorted({p["activity_id"] for p in group}),
                "first_pass": min(p["start_timestamp"] for p in group),
                "line": [[round(lat, 6), round(lon, 6)] for lat, lon in line],
            }
        )
    segments.sort(key=lambda s: s["value_mg"])
    return segments


def class_labels() -> list[str]:
    bounds = ("",) + tuple(f"{b:,}" for b in CLASS_BREAKS_MG) + ("",)
    labels = []
    for i in range(len(CLASS_COLORS)):
        low, high = bounds[i], bounds[i + 1]
        labels.append(f"< {high}" if not low else f"≥ {low}" if not high else f"{low}–{high}")
    return labels


# --- page -------------------------------------------------------------------------------------

PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"
  integrity="sha256-p4NxAoJBhIIN+hmNHrzRCf9tD/miZyoHS5obTRR9BMY=" crossorigin="">
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"
  integrity="sha256-20nQCchB9co0qIjJZRGuk2/Z9VM+kNiyxNV1lvTlZBo=" crossorigin=""></script>
<style>
  html, body { margin: 0; height: 100%; font: 14px/1.4 system-ui, sans-serif; color: #1f1f1f; }
  body { display: flex; }
  #map { flex: 1; }
  aside { width: 300px; overflow-y: auto; padding: 16px; box-sizing: border-box;
          border-right: 1px solid #e3e3e3; background: #fff; }
  h1 { font-size: 16px; margin: 0 0 4px; }
  .sub { color: #5c5c5c; font-size: 12px; margin: 0 0 12px; }
  .legend { margin: 12px 0 16px; }
  .legend div { display: flex; align-items: center; gap: 8px; margin: 3px 0; }
  .swatch { width: 28px; height: 6px; border-radius: 3px; }
  h2 { font-size: 13px; margin: 16px 0 6px; }
  ol { padding-left: 20px; margin: 0; }
  li { margin: 2px 0; cursor: pointer; }
  li:hover { text-decoration: underline; }
  .num { font-variant-numeric: tabular-nums; }
  .muted { color: #5c5c5c; }
  .leaflet-tooltip { font: 12px/1.4 system-ui, sans-serif; }
  #impact-toggle { display: flex; align-items: center; gap: 6px; font-size: 13px; cursor: pointer; }
  .impact-dot { width: 10px; height: 10px; border-radius: 50%; background: #fff;
                border: 2px solid #1f1f1f; box-sizing: border-box; }
</style>
</head>
<body>
<aside>
  <h1>Road roughness</h1>
  <p class="sub">__MEASURE__ (mg) normalized to __REF__. Each direction is drawn on its
  right-hand side. __SUMMARY__</p>
  <div class="legend" id="legend"></div>
  <label id="impact-toggle"><input type="checkbox" checked> <span class="impact-dot"></span>
  IMU clipped at ±16 g (<span id="impact-count"></span>)</label>
  <h2>Roughest segments</h2>
  <ol id="roughest"></ol>
</aside>
<div id="map"></div>
<script>
const DATA = __DATA__;
const map = L.map("map", { preferCanvas: true });
L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Light_Gray_Base/MapServer/tile/{z}/{y}/{x}", {
  maxNativeZoom: 16, maxZoom: 19,
  attribution: "Basemap &copy; Esri, HERE, Garmin, &copy; OpenStreetMap contributors · Segments from OpenStreetMap"
}).addTo(map);

const legend = document.getElementById("legend");
DATA.classes.forEach((c, i) => {
  const row = document.createElement("div");
  row.innerHTML = `<span class="swatch" style="background:${c.color}"></span><span class="num">${c.label} mg</span>`;
  legend.appendChild(row);
});

const esc = s => String(s).replace(/[&<>"]/g, ch => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[ch]);
const describe = s => `<b>${esc(s.name || "Unnamed way")}</b><br>`
  + `<span class="num">${s.value_mg.toLocaleString()} mg</span> at ${DATA.reference}<br>`
  + `<span class="muted">measured ${s.measured_mg.toLocaleString()} mg at ${s.speed_kmh} km/h · `
  + `${s.passes} pass${s.passes === 1 ? "" : "es"}<br>${esc(s.id)} · ${s.first_pass.replace("T", " ").replace("Z", " UTC")}</span>`;

const layers = {};
for (const s of DATA.segments) {
  const style = { color: DATA.classes[s.class].color, weight: 4, opacity: 0.95, lineCap: "round" };
  const line = L.polyline(s.line, style).addTo(map);
  line.bindTooltip(describe(s), { sticky: true });
  line.on("mouseover", () => line.setStyle({ weight: 8 }));
  line.on("mouseout", () => line.setStyle({ weight: 4 }));
  layers[s.id] = line;
}
const all = L.featureGroup(Object.values(layers));
if (DATA.segments.length) map.fitBounds(all.getBounds(), { padding: [20, 20] });

const impacts = L.layerGroup(DATA.impacts.map(i =>
  L.circleMarker(i.at, { radius: 5, color: "#1f1f1f", weight: 2, fillColor: "#fff", fillOpacity: 1 })
    .bindTooltip(`<b>IMU clipped (±16 g)</b><br><span class="muted">${i.time.replace("T", " ").replace("Z", " UTC")}`
      + (i.speed_kmh === null ? "" : ` · ${i.speed_kmh} km/h`) + `</span>`)
)).addTo(map);
document.getElementById("impact-count").textContent = DATA.impacts.length;
document.querySelector("#impact-toggle input").onchange = e =>
  e.target.checked ? impacts.addTo(map) : impacts.remove();

const list = document.getElementById("roughest");
for (const s of DATA.segments.slice(-15).reverse()) {
  const li = document.createElement("li");
  li.innerHTML = `<span class="num">${s.value_mg.toLocaleString()} mg</span> <span class="muted">${esc(s.name || s.id)}</span>`;
  li.onclick = () => { map.fitBounds(layers[s.id].getBounds(), { maxZoom: 18 }); layers[s.id].openTooltip(); };
  list.appendChild(li);
}
</script>
</body>
</html>
"""


def render_page(
    segments: list[dict[str, Any]],
    fit: SpeedFit,
    activity_ids: Sequence[str],
    impacts: Sequence[dict[str, Any]] = (),
    band: str = DEFAULT_BAND,
) -> str:
    reference = f"{REFERENCE_SPEED_M_S * 3.6:.0f} km/h (15 mph)"
    if fit.method == "none":
        fit_text = "Speed not corrected (too few passes)."
    else:
        basis = (
            f"{fit.group_count} locations ridden more than once"
            if fit.method == "within-location"
            else f"{fit.pass_count} passes, pooled"
        )
        fit_text = f"Speed exponent {fit.exponent:.2f} ({basis})."
        if fit.temperature_coef is not None:
            reference += f" and {REFERENCE_TEMPERATURE_C:.0f} °C"
            percent = (math.exp(fit.temperature_coef) - 1) * 100
            fit_text += f" Temperature effect {percent:+.1f}% per °C."
        else:
            fit_text += (
                " Temperature not corrected (needs passes from at least "
                f"{MIN_TEMPERATURE_ACTIVITIES} rides spanning {MIN_TEMPERATURE_SPAN_C:.0f} °C)."
            )
    summary = (
        f"{len(segments)} segments from {len(activity_ids)} "
        f"activit{'y' if len(activity_ids) == 1 else 'ies'}. {fit_text}"
    )
    data = {
        "reference": reference,
        "classes": [{"color": c, "label": l} for c, l in zip(CLASS_COLORS, class_labels())],
        "segments": segments,
        "impacts": list(impacts),
    }
    payload = json.dumps(data, separators=(",", ":")).replace("</", "<\\/")
    return (
        PAGE.replace("__TITLE__", "Road roughness")
        .replace("__MEASURE__", html.escape(BANDS[band][1]))
        .replace("__REF__", html.escape(reference))
        .replace("__SUMMARY__", html.escape(summary))
        .replace("__DATA__", payload)
    )


def build_map(
    network_path: Path, run_directories: Sequence[Path], output: Path, band: str = DEFAULT_BAND
) -> dict[str, Any]:
    network = Network(network_path)
    try:
        version = network.version
    finally:
        network.close()
    passes = load_passes(run_directories, version, band)
    fit = fit_speed_exponent(passes)
    strokes = load_strokes(network_path, (p["stroke_id"] for p in passes))
    segments = build_segments(passes, fit, strokes)
    activity_ids = sorted({p["activity_id"] for p in passes})
    impacts = load_impacts(run_directories)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(render_page(segments, fit, activity_ids, impacts, band), encoding="utf-8")
    return {
        "network_version": version,
        "pass_count": len(passes),
        "segment_count": len(segments),
        "activity_ids": activity_ids,
        "speed_exponent": fit.exponent,
        "speed_fit": fit.method,
        "temperature_coef": fit.temperature_coef,
        "impact_count": len(impacts),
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
    parser.add_argument("-o", "--output", type=Path, default=Path("pipeline/output/heatmap.html"))
    args = parser.parse_args(argv)
    from pipeline.ingest import find_network

    try:
        network_path = args.network or find_network(Path("pipeline/output/network"))
        summary = build_map(network_path, args.run_directories, args.output, args.band)
    except (OSError, ValueError, KeyError) as error:
        parser.error(str(error))
    coef = summary["temperature_coef"]
    temperature = "not fitted" if coef is None else f"{(math.exp(coef) - 1) * 100:+.1f}% per °C"
    print(
        f"{args.output}: {summary['segment_count']} segments from {summary['pass_count']} passes, "
        f"speed exponent {summary['speed_exponent']:.2f} ({summary['speed_fit']}), "
        f"temperature {temperature}, {summary['impact_count']} clipped impacts"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
