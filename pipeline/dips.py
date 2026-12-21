#!/usr/bin/env python3
"""The dips review map: elevation dips on the owner's routes, checked against the barometer.

``pipeline.elevation`` lists *dips*, places where a road profile drops more than 2 m below the
road on both sides within 40 m. On a road that is usually a bridge OpenStreetMap does not tag:
3DEP's bare-earth DEM drops under bridge decks, and only tagged bridges are bridged. A dip
matters only where rides go, and the rides themselves can tell a missing bridge from a real dip:

1. Only dips that one of the owner's rides passed within ``ON_ROUTE_M`` are kept (contributors'
   rides are not used: this is the owner's review).
2. For each crossing, the barometric altitude is compared like the profile: the lowest reading
   within ``CENTER_M`` of the dip against the highest within ``DIP_REACH_M`` on each side (at
   least ``MIN_SIDE_RECORDS`` records on each side, or the crossing does not count).
3. Verdict from the median over crossings, ``b`` metres of barometric dip against ``d`` in the
   profile:

   - ``fix``: the barometer shows next to none of it (``b <= FIX_RATIO * d``): the road stays
     level where the DEM drops, so OSM is likely missing a bridge (or a tagged bridge is drawn
     short). Fairly confident with ``CONFIDENT_CROSSINGS`` or more crossings.
   - ``real``: the barometer shows most of it (``b >= REAL_RATIO * d``): leave it.
   - ``unclear``: in between, or no crossing with records on both sides.

   The barometer lags and smooths, so a real dip crossed quickly reads shallower than it is; the
   ratio (no absolute floor) keeps a real 2 m dip seen as 1 m out of ``fix``. Check a ``fix`` on
   the imagery before editing OSM.

The page (``<output>/gold/dips.html``) is private like the roughness map: it draws the owner's
ride tracks over imagery. ``pipeline.gold`` builds it whenever ``elevation.sqlite`` sits beside
the network. Standard library only, so it runs in the cluster's image.
"""

from __future__ import annotations

import csv
import json
import math
import sqlite3
import statistics
from array import array
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pipeline import contrib
from pipeline.network import Network

PAGE_NAME = "dips.html"
ON_ROUTE_M = 15.0
CENTER_M = 15.0
DIP_REACH_M = 40.0
SIDE_GAP_M = 5.0
MIN_SIDE_RECORDS = 2
FIX_RATIO = 0.3
REAL_RATIO = 0.6
CONFIDENT_CROSSINGS = 2
# A tagged bridge this close to a dip suggests the OSM bridge is drawn shorter than the deck.
NEAR_BRIDGE_M = 30.0
PROFILE_REACH_M = 120.0
TRACK_EVERY = 3  # draw every third record of a track
TRACK_GAP_S = 30  # break a track at a longer gap
FLAG_BRIDGE = 1  # as in pipeline.elevation


@dataclass
class Crossing:
    activity_id: str
    depth_m: float | None  # barometric dip, None when a side had too few records
    # (position relative to the dip in the profile's direction, barometric altitude)
    points: list[tuple[float, float]]


@dataclass
class Dip:
    stroke_id: int
    position_m: float
    depth_m: float
    spacing_m: float
    raw: array
    elevation: array
    flags: bytes
    crossings: list[Crossing] = field(default_factory=list)

    def near_tagged_bridge(self) -> bool:
        i = round(self.position_m / self.spacing_m)
        reach = round(NEAR_BRIDGE_M / self.spacing_m)
        return FLAG_BRIDGE in self.flags[max(0, i - reach):i + reach + 1]


def load_dips(elevation_path: Path) -> list[Dip]:
    connection = sqlite3.connect(f"file:{elevation_path}?mode=ro", uri=True)
    try:
        rows = connection.execute(
            "SELECT d.stroke_id, d.position_m, d.depth_m, p.spacing_m, p.raw_elevation, p.elevation, p.flags "
            "FROM dips d JOIN profiles p USING (stroke_id) ORDER BY d.depth_m DESC, d.stroke_id").fetchall()
    finally:
        connection.close()
    dips = []
    for stroke_id, position, depth, spacing, raw_blob, elevation_blob, flags in rows:
        raw, elevation = array("f"), array("f")
        raw.frombytes(raw_blob)
        elevation.frombytes(elevation_blob)
        dips.append(Dip(stroke_id, position, depth, spacing, raw, elevation, bytes(flags)))
    return dips


def elevation_network_version(elevation_path: Path) -> str:
    connection = sqlite3.connect(f"file:{elevation_path}?mode=ro", uri=True)
    try:
        return dict(connection.execute("SELECT key, value FROM meta"))["network_version"]
    finally:
        connection.close()


def number(value: str | None) -> float | None:
    try:
        result = float(value) if value not in (None, "") else None
    except ValueError:
        return None
    return result if result is not None and math.isfinite(result) else None


def owner_runs(runs: Sequence[Path]) -> list[Path]:
    out = []
    for run in runs:
        activity = json.loads((run / "manifest.json").read_text(encoding="utf-8")).get("activity_id", "")
        if contrib.contributor_of(activity) == contrib.OWNER:
            out.append(run)
    return out


def ride_records(run: Path) -> list[dict[str, Any]]:
    """Each matched record with its barometric altitude, in time order."""
    silver = {}
    with (run / "silver_records.csv").open(encoding="utf-8") as source:
        for row in csv.DictReader(source):
            silver[row["timestamp"]] = row
    records = []
    with (run / "matched_records.csv").open(encoding="utf-8") as source:
        for row in csv.DictReader(source):
            base = silver.get(row["timestamp"])
            if base is None:
                continue
            records.append({"timestamp": row["timestamp"], "way_id": row.get("way_id") or None,
                            "lat": number(row.get("matched_latitude_deg")),
                            "lon": number(row.get("matched_longitude_deg")),
                            "altitude": number(base.get("altitude_m")),
                            "track": (number(base.get("latitude_deg")), number(base.get("longitude_deg")))})
    return records


def crossing_depth(points: Sequence[tuple[float, float]]) -> float | None:
    center = [z for x, z in points if abs(x) <= CENTER_M]
    left = [z for x, z in points if -DIP_REACH_M <= x < -SIDE_GAP_M]
    right = [z for x, z in points if SIDE_GAP_M < x <= DIP_REACH_M]
    if not center or len(left) < MIN_SIDE_RECORDS or len(right) < MIN_SIDE_RECORDS:
        return None
    return max(0.0, min(max(left), max(right)) - min(center))


def find_crossings(dips: Sequence[Dip], runs: Sequence[Path], network: Network) -> None:
    """Attach each owner ride's crossings to each dip: the records on the dip's stroke within
    ``PROFILE_REACH_M`` of it, split where the ride leaves that window. A crossing counts only if
    some record came within ``ON_ROUTE_M`` of the dip."""
    by_stroke: dict[int, list[int]] = {}
    for index, dip in enumerate(dips):
        by_stroke.setdefault(dip.stroke_id, []).append(index)
    for run in owner_runs(runs):
        activity = json.loads((run / "manifest.json").read_text(encoding="utf-8"))["activity_id"]
        open_points: dict[int, list[tuple[float, float]]] = {}

        def close(index: int) -> None:
            points = open_points.pop(index)
            if min(abs(x) for x, _ in points) <= ON_ROUTE_M:
                dips[index].crossings.append(Crossing(activity, crossing_depth(points), points))

        for record in ride_records(run):
            near: dict[int, float] = {}
            if record["way_id"] and record["lat"] is not None and record["altitude"] is not None:
                way = network.way(int(record["way_id"]))
                if way is not None and way.stroke_id in by_stroke:
                    located = network.locate(way.way_id, record["lat"], record["lon"])
                    if located is not None:
                        for index in by_stroke[way.stroke_id]:
                            offset = located[1] - dips[index].position_m
                            if abs(offset) <= PROFILE_REACH_M:
                                near[index] = offset
            for index in [i for i in open_points if i not in near]:
                close(index)
            for index, offset in near.items():
                open_points.setdefault(index, []).append((offset, record["altitude"]))
        for index in list(open_points):
            close(index)


def verdict(dip: Dip) -> tuple[str, int, float | None]:
    """(``fix`` | ``real`` | ``unclear``, conclusive crossings, median barometric dip)."""
    depths = [c.depth_m for c in dip.crossings if c.depth_m is not None]
    if not depths:
        return "unclear", 0, None
    seen = statistics.median(depths)
    if seen <= FIX_RATIO * dip.depth_m:
        return "fix", len(depths), seen
    if seen >= REAL_RATIO * dip.depth_m:
        return "real", len(depths), seen
    return "unclear", len(depths), seen


def stroke_point(network_path: Path, stroke_id: int, position_m: float) -> tuple[float, float, int, str, str]:
    """(lat, lon, way ID, highway, name) at a position along a stroke."""
    connection = sqlite3.connect(f"file:{network_path}?mode=ro", uri=True)
    try:
        ways = connection.execute(
            "SELECT way_id, stroke_offset_m, reversed, length_m, highway, name, coords FROM ways "
            "WHERE stroke_id = ? ORDER BY stroke_offset_m", (stroke_id,)).fetchall()
    finally:
        connection.close()
    for k, (way_id, offset, reversed_, length, highway, name, blob) in enumerate(ways):
        if position_m <= offset + length or k == len(ways) - 1:
            coords = array("d")
            coords.frombytes(blob)
            along = min(max(position_m - offset, 0.0), length)
            lat, lon = point_along(coords, length - along if reversed_ else along)
            return lat, lon, way_id, highway, name
    raise ValueError(f"stroke {stroke_id} has no ways")


def point_along(coords: array, distance: float) -> tuple[float, float]:
    from pipeline.network import step_m

    walked = 0.0
    for i in range(0, len(coords) - 2, 2):
        east, north = step_m(coords[i], coords[i + 1], coords[i + 2], coords[i + 3])
        step = math.hypot(east, north)
        if walked + step >= distance and step > 0:
            t = (distance - walked) / step
            return (coords[i] + t * (coords[i + 2] - coords[i]), coords[i + 1] + t * (coords[i + 3] - coords[i + 1]))
        walked += step
    return coords[-2], coords[-1]


def tracks(runs: Sequence[Path]) -> list[list[list[float]]]:
    """The owner's ride tracks as polylines (every ``TRACK_EVERY``th GPS record)."""
    from datetime import datetime

    lines = []
    for run in owner_runs(runs):
        current: list[list[float]] = []
        last = None
        for k, record in enumerate(ride_records(run)):
            lat, lon = record["track"]
            if lat is None or lon is None:
                continue
            moment = datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00"))
            if last is not None and (moment - last).total_seconds() > TRACK_GAP_S and len(current) > 1:
                lines.append(current)
                current = []
            last = moment
            if k % TRACK_EVERY == 0:
                current.append([round(lat, 5), round(lon, 5)])
        if len(current) > 1:
            lines.append(current)
    return lines


def profile_excerpt(dip: Dip) -> dict[str, list]:
    i = round(dip.position_m / dip.spacing_m)
    reach = round(PROFILE_REACH_M / dip.spacing_m)
    lo, hi = max(0, i - reach), min(len(dip.raw), i + reach + 1)

    def clean(values: array) -> list[float | None]:
        return [round(v, 2) if math.isfinite(v) else None for v in values[lo:hi]]

    return {"x": [round(k * dip.spacing_m - dip.position_m, 1) for k in range(lo, hi)],
            "raw": clean(dip.raw), "smooth": clean(dip.elevation)}


def aligned_barometer(dip: Dip, crossing: Crossing) -> list[list[float]]:
    """A crossing's barometric altitude shifted to sit on the profile where the road is level
    with both sides (the median offset outside the dip), so the two can be drawn together."""
    outside = [(x, z) for x, z in crossing.points if abs(x) > DIP_REACH_M / 2]
    if not outside:
        outside = crossing.points
    offsets = []
    for x, z in outside:
        k = round((x + dip.position_m) / dip.spacing_m)
        if 0 <= k < len(dip.raw) and math.isfinite(dip.raw[k]):
            offsets.append(dip.raw[k] - z)
    shift = statistics.median(offsets) if offsets else 0.0
    return [[round(x, 1), round(z + shift, 2)] for x, z in sorted(crossing.points)]


def build_page(network_path: Path, elevation_path: Path, runs: Sequence[Path], output_path: Path) -> dict[str, int]:
    """Write the review map. Returns counts by verdict."""
    network = Network(network_path)
    try:
        if elevation_network_version(elevation_path) != network.version:
            raise ValueError("elevation profiles were built for another network version")
        dips = load_dips(elevation_path)
        find_crossings(dips, runs, network)
    finally:
        network.close()
    on_route = [d for d in dips if d.crossings]
    items = []
    counts = {"fix": 0, "fix_confident": 0, "real": 0, "unclear": 0}
    for dip in on_route:
        label, conclusive, seen = verdict(dip)
        confident = label == "fix" and conclusive >= CONFIDENT_CROSSINGS
        counts[label] += 1
        counts["fix_confident"] += int(confident)
        lat, lon, way_id, highway, name = stroke_point(network_path, dip.stroke_id, dip.position_m)
        items.append({
            "lat": round(lat, 6), "lon": round(lon, 6), "depth": round(dip.depth_m, 1), "verdict": label,
            "confident": confident, "crossings": len(dip.crossings), "conclusive": conclusive,
            "barometer_depth": None if seen is None else round(seen, 1), "way": way_id, "highway": highway,
            "name": name, "near_bridge": dip.near_tagged_bridge(), "profile": profile_excerpt(dip),
            "barometer": [aligned_barometer(dip, c) for c in dip.crossings],
        })
    order = {"fix": 0, "unclear": 1, "real": 2}
    items.sort(key=lambda d: (order[d["verdict"]], not d["confident"], -d["depth"]))
    data = {"dips": items, "tracks": tracks(runs), "counts": counts,
            "rules": {"fix": f"barometer dip ≤ {FIX_RATIO:.0%} of the DEM dip",
                      "real": f"barometer dip ≥ {REAL_RATIO:.0%} of the DEM dip",
                      "confident": f"{CONFIDENT_CROSSINGS}+ crossings agree"}}
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(PAGE.replace("__DATA__", json.dumps(data, separators=(",", ":"))), encoding="utf-8")
    counts["on_route"] = len(on_route)
    counts["all"] = len(dips)
    return counts


PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>randoSense: dips to review (private)</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"
  integrity="sha256-p4NxAoJBhIIN+hmNHrzRCf9tD/miZyoHS5obTRR9BMY=" crossorigin="">
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"
  integrity="sha256-20nQCchB9co0qIjJZRGuk2/Z9VM+kNiyxNV1lvTlZBo=" crossorigin=""></script>
<style>
  :root { --text: #1f1f1f; --muted: #5c5c5c; --grid: #e6e6e6; --fix: #d03b3b; --fix-maybe: #f08c3a;
          --unclear: #8a8a8a; --real: #2f9e6e; --track: #257de0; }
  html, body { margin: 0; height: 100%; font: 14px/1.4 system-ui, sans-serif; color: var(--text); }
  #wrap { display: flex; height: 100%; }
  #map { flex: 1; }
  #side { width: 380px; overflow-y: auto; border-left: 1px solid var(--grid); background: #fff; }
  header { padding: 12px 14px; border-bottom: 1px solid var(--grid); }
  h1 { font-size: 1rem; margin: 0 0 6px; }
  .muted { color: var(--muted); font-size: 0.85rem; }
  .legend div { display: flex; align-items: center; gap: 6px; margin-top: 3px; font-size: 0.85rem; }
  .swatch { width: 12px; height: 12px; border-radius: 50%; border: 2px solid #fff; box-shadow: 0 0 0 1px #bbb; }
  .row { padding: 8px 14px; border-bottom: 1px solid #f0f0f0; cursor: pointer; }
  .row:hover, .row.on { background: #f3f6fb; }
  .title { font-weight: 600; }
  .empty { padding: 14px; }
  .leaflet-popup-content { margin: 10px 12px; font: 13px/1.4 system-ui, sans-serif; }
  @media (max-width: 700px) { #wrap { flex-direction: column; } #side { width: auto; height: 45%; border-left: 0; } }
</style></head><body>
<div id="wrap"><div id="map"></div><div id="side"><header>
  <h1>Dips to review</h1>
  <div class="muted" id="summary"></div>
  <div class="legend">
    <div><span class="swatch" style="background:var(--fix)"></span>Fix in OSM: the barometer shows no dip (fairly confident)</div>
    <div><span class="swatch" style="background:var(--fix-maybe)"></span>Probably fix: one crossing so far</div>
    <div><span class="swatch" style="background:var(--unclear)"></span>Unclear</div>
    <div><span class="swatch" style="background:var(--real)"></span>Real dip: the barometer shows it too</div>
  </div>
  <p class="muted">A dip is where the 3DEP road profile drops 2+ m below the road on both sides: usually a bridge
  OSM does not tag (bare-earth elevation drops under bridge decks). To fix: tag the way <code>bridge=yes</code> and
  <code>layer=1</code> (or extend a tagged bridge drawn short), then rebuild the network and profiles from a newer
  extract. Check the imagery first: the barometer lags, so a real dip crossed fast reads shallow.</p>
</header><div id="list"></div></div></div>
<script>
const DATA = __DATA__;
const css = name => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const color = d => d.verdict === "fix" ? css(d.confident ? "--fix" : "--fix-maybe") : css("--" + d.verdict);
const esc = s => String(s).replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
const map = L.map("map");
L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
  {maxZoom: 20, maxNativeZoom: 19, attribution: "Imagery &copy; Esri"}).addTo(map);
const trackLayer = L.layerGroup(DATA.tracks.map(t => L.polyline(t, {color: css("--track"), weight: 2, opacity: 0.6}))).addTo(map);
const c = DATA.counts;
document.getElementById("summary").textContent =
  `${DATA.dips.length} dips on your routes: ${c.fix} to fix in OSM (${c.fix_confident} fairly confident), ` +
  `${c.unclear} unclear, ${c.real} real.`;
function verdictText(d) {
  if (d.verdict === "fix") return d.confident ? "Fix in OSM (fairly confident)" : "Probably fix in OSM (one crossing)";
  return d.verdict === "real" ? "Real dip" : "Unclear";
}
function chart(d) {
  const W = 320, H = 130, P = 26, p = d.profile;
  const values = p.raw.concat(p.smooth).concat(d.barometer.flat().map(v => v[1])).filter(v => v !== null);
  const y0 = Math.min(...values) - 0.5, y1 = Math.max(...values) + 0.5, x0 = p.x[0], x1 = p.x[p.x.length - 1];
  const sx = x => P + (x - x0) / (x1 - x0) * (W - 2 * P), sy = y => 8 + (y1 - y) / (y1 - y0) * (H - P - 8);
  const line = pts => pts.filter(q => q[1] !== null).map(q => `${sx(q[0]).toFixed(1)},${sy(q[1]).toFixed(1)}`).join(" ");
  const series = vs => line(p.x.map((x, k) => [x, vs[k]]));
  const baro = d.barometer.map(b => `<polyline points="${line(b)}" fill="none" stroke="${css("--fix-maybe")}" stroke-width="1.5"/>`).join("");
  return `<svg width="${W}" height="${H}" role="img" aria-label="Elevation profile around the dip">
    <line x1="${sx(0)}" x2="${sx(0)}" y1="8" y2="${H - P}" stroke="${css("--grid")}"/>
    <polyline points="${series(p.raw)}" fill="none" stroke="#9a9a9a" stroke-width="1.5"/>
    <polyline points="${series(p.smooth)}" fill="none" stroke="${css("--track")}" stroke-width="2"/>${baro}
    <text x="${P}" y="${H - 8}" font-size="10" fill="${css("--muted")}">${x0} m</text>
    <text x="${W - P}" y="${H - 8}" font-size="10" fill="${css("--muted")}" text-anchor="end">+${x1} m</text>
    <text x="${W / 2}" y="${H - 8}" font-size="10" fill="${css("--muted")}" text-anchor="middle">grey DEM · blue model · orange barometer</text>
  </svg>`;
}
function summary(d) {
  const baro = d.barometer_depth === null ? "no crossing with readings on both sides"
    : `barometer ${d.barometer_depth} m over ${d.conclusive} crossing${d.conclusive === 1 ? "" : "s"}`;
  return `<div class="title" style="color:${color(d)}">${verdictText(d)}</div>
    ${d.depth} m in the DEM, ${baro}<br>${esc(d.highway)}${d.name ? " · " + esc(d.name) : ""}
    ${d.near_bridge ? "<br>A tagged bridge is within 30 m: it may be drawn short." : ""}`;
}
const markers = DATA.dips.map((d, k) => {
  const m = L.circleMarker([d.lat, d.lon], {radius: 6 + Math.min(d.depth, 8), color: "#fff", weight: 2,
    fillColor: color(d), fillOpacity: 0.95});
  m.bindPopup(`${summary(d)}<br>${chart(d)}<a href="https://www.openstreetmap.org/way/${d.way}" target="_blank" rel="noopener">OSM way ${d.way}</a>`,
    {maxWidth: 360});
  m.on("click", () => select(k, false));
  return m;
});
const group = L.featureGroup(markers).addTo(map);
const bounds = DATA.dips.length ? group.getBounds() : L.featureGroup(trackLayer.getLayers()).getBounds();
if (bounds.isValid()) map.fitBounds(bounds.pad(0.1)); else map.setView([39, -95], 9);
function select(k, fly) {
  document.querySelectorAll(".row").forEach(r => r.classList.toggle("on", +r.dataset.k === k));
  if (fly) { map.setView([DATA.dips[k].lat, DATA.dips[k].lon], 18); markers[k].openPopup(); }
}
document.getElementById("list").innerHTML = DATA.dips.length
  ? DATA.dips.map((d, k) => `<div class="row" data-k="${k}">${summary(d)}</div>`).join("")
  : '<div class="empty muted">No dips on your routes.</div>';
document.querySelectorAll(".row").forEach(r => r.onclick = () => select(+r.dataset.k, true));
</script></body></html>
"""
