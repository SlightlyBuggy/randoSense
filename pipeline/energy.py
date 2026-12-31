#!/usr/bin/env python3
"""What road roughness costs in power: rolling resistance as a function of mapped roughness.

The power rides' 60 s stretches (``pipeline.calibration``) balance the energy put in against
climbing, speed change, rolling resistance and drag. Here rolling resistance grows with the
roughness of the road under each stretch:

    sum(P * eta * dt) - m*g*dz - m*d(v^2)/2
        = (Crr_ride + s * R) * m*g*sum(ds) + CdA * sum(rho/2 * v_air^2 * v * dt)

- ``R`` is the stretch's distance-weighted roughness in g at the axle and the map's reference
  conditions (``roughness_model.segment_roughness``), taken from *other* rides' passes over the
  same segments. Pedalling harder raises a ride's own vibration readings, so its own passes would
  make the fit circular. Stretches with less than ``MIN_ROUGHNESS_SHARE`` of their seconds on such
  segments are left out.
- ``Crr_ride`` is one baseline per ride, which absorbs what changes between rides (tire pressure,
  tire temperature), so ``s`` comes from rough and smooth roads within each ride.
- ``CdA`` is shared; each ride's air speed uses the steady wind that best explains that ride
  (``calibration.best_wind``). The split between Crr and CdA is poorly pinned down without a
  calibration ride, but ``s`` barely depends on it.

The cost of a road is then measured against a smooth reference road, not against zero (the sensor
reads well above zero on the smoothest pavement): ``REFERENCE_QUANTILE`` of the map's segments,
by roughness. A segment's extra rolling resistance is ``s * (R - R_ref)``: ``m*g*s*(R - R_ref)``
newtons, which is joules per metre whatever the speed, and that times speed in watts.

Fitted per bike, from the owner's resolved power rides with a total mass (held rides are left out
with the map's other held rides). The range on ``s`` is a 90 % bootstrap over rides. Standard
library only, so it runs in the cluster's image. The result is private: it names rides.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import random
from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from pipeline import calibration, contrib, heatmap
from pipeline.network import Network
from pipeline.roughness_model import _least_squares, fit_conditions, segment_roughness

RESULT_NAME = "energy.json"
MIN_RIDES = 3
MIN_STRETCHES = 100
MIN_ROUGHNESS_SHARE = 0.8
REFERENCE_QUANTILE = 0.1
REFERENCE_SPEED_M_S = calibration.REFERENCE_SPEED_M_S  # 12 mph, for watts on the map
BOOTSTRAP = 200


def _timestamp(text: str) -> float:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def quantile(values: Sequence[float], q: float) -> float:
    ordered = sorted(values)
    k = (len(ordered) - 1) * q
    lo, hi = math.floor(k), math.ceil(k)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo)


class Roughness:
    """Segment roughness (g at the axle and reference conditions) from every ride's passes but one."""

    def __init__(self, passes: Sequence[dict[str, Any]]) -> None:
        self.fit = fit_conditions(passes)
        self._by_segment: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for p in passes:
            self._by_segment[p["segment_id"]].append(p)
        self._cache: dict[tuple[str, str], float | None] = {}

    def without(self, segment_id: str, activity_id: str) -> float | None:
        key = (segment_id, activity_id)
        if key not in self._cache:
            group = [p for p in self._by_segment.get(segment_id, ()) if p["activity_id"] != activity_id]
            self._cache[key] = segment_roughness(group, self.fit) / 1000 if group else None
        return self._cache[key]

    def full(self, segment_id: str) -> float | None:
        """From every ride's passes, as the map shows it."""
        return self.without(segment_id, "")

    def segments_g(self) -> list[float]:
        return [segment_roughness(group, self.fit) / 1000 for group in self._by_segment.values()]


def ride_rows(run: Path, network: Network, profiles: calibration.Profiles, roughness: Roughness,
              mass: float) -> tuple[list[dict[str, float]], dict[str, Any] | None]:
    """One row per usable stretch with its roughness from other rides, and the ride's fitted wind."""
    activity_id = json.loads((run / "manifest.json").read_text(encoding="utf-8"))["activity_id"]
    spans = []
    with (run / "segment_passes.csv").open(encoding="utf-8") as source:
        for row in csv.DictReader(source):
            if row.get("start_timestamp") and row.get("end_timestamp"):
                spans.append((_timestamp(row["start_timestamp"]), _timestamp(row["end_timestamp"]), row["segment_id"]))
    spans.sort()

    def segment_at(t: float) -> str | None:
        for start, end, segment_id in spans:
            if start <= t <= end:
                return segment_id
            if start > t:
                break
        return None

    records = calibration.ride_records(run, network, profiles)
    items, _ = calibration.stretches(records)
    wind = calibration.best_wind(items, mass) if len(items) >= calibration.MIN_STRETCHES else None
    air = (wind["speed_m_s"], math.radians(wind["from_deg"])) if wind else (0.0, 0.0)
    rows = []
    for s in items:
        weighted = []
        for t, v in zip(s.times, s.speeds):
            segment_id = segment_at(t)
            value = roughness.without(segment_id, activity_id) if segment_id else None
            if value is not None:
                weighted.append((value, v))
        if len(weighted) < MIN_ROUGHNESS_SHARE * len(s.speeds):
            continue
        rows.append({
            "ride": activity_id,
            "rolling": mass * calibration.G * s.ds,
            "roughness_g": sum(r * v for r, v in weighted) / sum(v for _, v in weighted),
            "drag": calibration.drag_sum(s, air),
            "work": s.energy - mass * calibration.G * s.dz - 0.5 * mass * s.dv2,
            "speed": s.speed,
        })
    return rows, wind


def solve(rows: Sequence[dict[str, Any]], key: str = "ride") -> dict[str, Any] | None:
    """Least squares for the per-ride baselines, the roughness slope and CdA."""
    rides = sorted({r[key] for r in rows})
    index = {ride: i for i, ride in enumerate(rides)}
    design = []
    for r in rows:
        x = [0.0] * (len(rides) + 2)
        x[index[r[key]]] = r["rolling"]
        x[-2] = r["rolling"] * r["roughness_g"]
        x[-1] = r["drag"]
        design.append((x, r["work"], 1.0))
    beta = _least_squares(design)
    if beta is None:
        return None
    return {"baseline": dict(zip(rides, beta[:-2])), "slope": beta[-2], "cda": beta[-1]}


def bootstrap_slopes(rows: Sequence[dict[str, Any]], seed: int = 1) -> list[float]:
    """The slope refitted on rides drawn with replacement (each draw its own baseline)."""
    by_ride: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_ride[r["ride"]].append(r)
    rides = sorted(by_ride)
    rng = random.Random(seed)
    slopes = []
    for _ in range(BOOTSTRAP):
        draw = []
        for n in range(len(rides)):
            ride = rides[rng.randrange(len(rides))]
            draw.extend({**r, "draw": f"{n}"} for r in by_ride[ride])
        if len({r["ride"] for r in draw}) < 2:
            continue
        fitted = solve(draw, key="draw")
        if fitted is not None:
            slopes.append(fitted["slope"])
    return slopes


def ride_cost(ride_passes: Sequence[dict[str, Any]], records: Sequence[dict[str, Any]], roughness: Roughness,
              slope: float, reference_g: float, mass: float) -> dict[str, Any]:
    """What a ride's roads cost over the reference road: the sum over its segment passes of
    m*g*s*(R - R_ref) times the distance covered, against the work it put in past the drivetrain."""
    extra_j = metres = 0.0
    for p in ride_passes:
        value = roughness.full(p["segment_id"])
        if value is None:
            continue
        covered = p.get("covered")
        length = (covered[1] - covered[0]) if covered else float(p.get("segment_length_m") or 0.0)
        metres += length
        extra_j += mass * calibration.G * slope * (value - reference_g) * length
    work_j = 0.0
    for a, b in zip(records, records[1:]):
        dt = b["t"] - a["t"]
        if b["p"] is not None and 0 < dt <= 5:
            work_j += b["p"] * dt * calibration.ETA
    return {"km": round(metres / 1000, 1), "extra_kj": round(extra_j / 1000, 1),
            "work_kj": round(work_j / 1000, 1),
            "extra_share_pct": round(100 * extra_j / work_j, 1) if work_j > 0 else None}


def rear_pressure(setup: dict[str, Any]) -> float | None:
    for wheel in setup.get("wheels", []):
        if wheel.get("position") == "rear":
            return (wheel.get("tire") or {}).get("pressure_psi")
    return None


def build(network_path: Path, elevation_path: Path, runs: Sequence[Path]) -> dict[str, Any]:
    """The fit for each bike with enough power rides: ``{"bikes": {name: fit}, "reference_g": ...}``."""
    network = Network(network_path)
    version = network.version
    network.close()
    passes, setups, _ = heatmap.ride_passes(runs, version, network_path=network_path)
    roughness = Roughness(passes)
    segments = roughness.segments_g()
    result: dict[str, Any] = {"reference_quantile": REFERENCE_QUANTILE, "bikes": {},
                              "reference_g": round(quantile(segments, REFERENCE_QUANTILE), 4) if segments else None}
    if result["reference_g"] is None:
        return result
    reference = result["reference_g"]
    network, profiles = Network(network_path), calibration.Profiles(elevation_path)
    try:
        by_bike: dict[str, list[tuple[Path, dict[str, Any]]]] = defaultdict(list)
        for run, setup in setups.items():
            if (setup is None or setup.get("status") != "resolved"
                    or contrib.contributor_of(setup["activity_id"]) != contrib.OWNER):
                continue
            if (setup.get("setup") or {}).get("total_kg") is None:
                continue
            by_bike[setup["bike"]].append((run, setup))
        for bike, rides in sorted(by_bike.items()):
            rows, details = [], []
            for run, setup in rides:
                records = calibration.ride_records(run, network, profiles)
                if not records or sum(r["p"] is not None for r in records) < calibration.MIN_POWER_SHARE * len(records):
                    continue
                mass = float(setup["setup"]["total_kg"])
                ride, wind = ride_rows(run, network, profiles, roughness, mass)
                if not ride:
                    continue
                rows.extend(ride)
                details.append({"activity_id": setup["activity_id"], "started": setup.get("ride_start"),
                                "stretches": len(ride), "mass_kg": mass,
                                "rear_psi": rear_pressure(setup["setup"]), "wind": wind,
                                "_records": records, "_label": (setup.get("garmin_gear") or {}).get("name")})
            if len(details) < MIN_RIDES or len(rows) < MIN_STRETCHES:
                result["bikes"][bike] = {"fitted": False, "rides": len(details), "stretches": len(rows),
                                         "reason": f"needs {MIN_RIDES} power rides and {MIN_STRETCHES} stretches"}
                continue
            fitted = solve(rows)
            if fitted is None:
                result["bikes"][bike] = {"fitted": False, "rides": len(details), "stretches": len(rows),
                                         "reason": "singular fit"}
                continue
            slopes = bootstrap_slopes(rows)
            mass = sum(d["mass_kg"] * d["stretches"] for d in details) / len(rows)
            by_activity: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for p in passes:
                by_activity[p["activity_id"]].append(p)
            labels = [d["_label"] for d in details if d["_label"]]
            for d in details:
                d["crr_at_reference"] = round(fitted["baseline"][d["activity_id"]] + fitted["slope"] * reference, 5)
                d.update(ride_cost(by_activity[d["activity_id"]], d.pop("_records"), roughness, fitted["slope"],
                                   reference, d["mass_kg"]))
                d.pop("_label")
            stretch_roughness = [r["roughness_g"] for r in rows]
            result["bikes"][bike] = {
                "fitted": True, "label": labels[-1] if labels else bike,
                "rides": len(details), "stretches": len(rows),
                "slope_per_g": round(fitted["slope"], 5),
                "slope_90": [round(quantile(slopes, 0.05), 5), round(quantile(slopes, 0.95), 5)] if slopes else None,
                "crr_at_reference": round(sum(d["crr_at_reference"] * d["stretches"] for d in details) / len(rows), 5),
                "cda_m2": round(fitted["cda"], 3),
                "mass_kg": round(mass, 2),
                "speed_m_s": REFERENCE_SPEED_M_S,
                "stretch_roughness_g_10_50_90": [round(quantile(stretch_roughness, q), 3) for q in (0.1, 0.5, 0.9)],
                "per_ride": sorted(details, key=lambda d: d["started"] or ""),
            }
    finally:
        network.close()
        profiles.close()
    return result


def primary(result: dict[str, Any] | None) -> tuple[str, dict[str, Any]] | None:
    """The fitted bike with the most stretches: the one the map's power view is drawn for."""
    if not result:
        return None
    fitted = [(name, fit) for name, fit in result["bikes"].items() if fit.get("fitted")]
    return max(fitted, key=lambda item: item[1]["stretches"]) if fitted else None


def extra(fit: dict[str, Any], reference_g: float, roughness_g: float) -> dict[str, float]:
    """A road's extra rolling resistance over the reference road: N (= J/m) and W at the speed."""
    newtons = fit["mass_kg"] * calibration.G * fit["slope_per_g"] * (roughness_g - reference_g)
    return {"n": newtons, "w": newtons * fit["speed_m_s"]}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("run_directories", type=Path, nargs="+")
    parser.add_argument("--network", type=Path, default=None,
                        help="network.sqlite (default: pipeline/output/network's current one); "
                             "elevation.sqlite must sit beside it")
    parser.add_argument("-o", "--output", type=Path, default=Path("pipeline/output/gold") / RESULT_NAME)
    args = parser.parse_args(argv)
    from pipeline.ingest import find_network

    network_path = args.network or find_network(Path("pipeline/output/network"))
    result = build(network_path, network_path.parent / "elevation.sqlite", args.run_directories)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8")
    print(f"reference road: {result['reference_g']} g (the smoothest {REFERENCE_QUANTILE:.0%} of segments)")
    for bike, fit in result["bikes"].items():
        if not fit["fitted"]:
            print(f"{bike}: not fitted ({fit['reason']}; {fit['rides']} rides, {fit['stretches']} stretches)")
            continue
        lo, hi = fit["slope_90"] or (math.nan, math.nan)
        print(f"{bike}: Crr +{fit['slope_per_g']:.4f} per g ({lo:.4f}–{hi:.4f}) from {fit['rides']} rides, "
              f"{fit['stretches']} stretches; Crr {fit['crr_at_reference']:.4f} on the reference road, "
              f"CdA {fit['cda_m2']:.2f} m²")
    print(f"wrote {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
