#!/usr/bin/env python3
"""The model page: what the current fit says about how vibration scales with speed and
temperature, and what tire pressure data has been collected so far. A gold output, published
next to the map as ``model.html``.

    python -m pipeline.model_page <run-dirs...> --network-version <version> --network <network.sqlite> --output model.html

It reads the same passes the map is fitted from (``pipeline.heatmap.ride_passes``) and shows:

- the data gathered: riders, bikes and setups (counts) and rides that contributed, miles ridden with sensor readings
  (from each ride's ``silver_records.csv``), and miles of road on the map (each segment once, both directions);
- findings in two groups: those shared by every setup (speed, temperature, tire pressure) and those
  fitted per setup (``setup_findings``: the climbing effort term and how the setup reads against the
  most-ridden one). The owner's setups are named by bike; other riders' are not;
- the fitted coefficients, b (speed) and c (temperature), each with the range it moves over when
  any one ride is left out of the fit, which says more about how settled it is than a standard
  error would: passes from one ride share that day's conditions, so they are not independent;
- the evidence behind each: passes at the same spot, binned by how much faster or slower they
  were than the others there, and one point per ride for temperature;
- the tire pressure on the sensor's axle for each ride, until there is enough of a spread to add
  a pressure term to the model.

Only aggregates appear: no locations, timestamps, or activity IDs, so the page is safe to publish
as it is (``pipeline.publish`` checks that it is marked public, like the map). With ``?embed``
it shows only the headline numbers, for the preview on the project page.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import math
from collections import defaultdict
from collections.abc import Iterable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from pipeline import contrib
from pipeline.heatmap import DEFAULT_BAND, OWNER_CONTRIBUTOR, ride_contributor, ride_passes, run_activity_id
from pipeline.roughness_model import (
    MAX_GRADE,
    MIN_GRADE_SEGMENTS,
    MIN_PRESSURE_LEVELS,
    MIN_PRESSURE_SWITCHES,
    MIN_RIDES_PER_PRESSURE,
    MIN_TEMPERATURE_ACTIVITIES,
    MIN_TEMPERATURE_SPAN_C,
    REFERENCE_PRESSURE_PSI,
    REFERENCE_SPEED_M_S,
    REFERENCE_TEMPERATURE_C,
    ConditionFit,
    _least_squares,
    fit_conditions,
    grade_coef_for,
    has_settled_temperature,
    known_offset,
    fit_group,
    segment_key,
    temperature_usable,
    weighted_mean,
    within_segment_deviations,
)

PAGE_NAME = "model.html"
SPEED_BINS = 10
# The temperature chart and rule take one point per hour of each ride, so a long ride whose
# temperature swings counts more than once; a stretch with fewer passes joins the hour before.
TEMPERATURE_BLOCK_S = 3600
# No effect can be a finding too: once leaving out any one ride keeps the temperature effect within
# NEGLIGIBLE_PCT_PER_10C either way (a third of a colour class; chosen before looking), over hours
# spanning NEGLIGIBLE_SPAN_C from at least NEGLIGIBLE_RIDES rides, the page says it is too small to
# matter rather than not clear yet.
NEGLIGIBLE_PCT_PER_10C = 3.0
NEGLIGIBLE_SPAN_C = 15.0
NEGLIGIBLE_RIDES = 5
MIN_BLOCK_PASSES = 20
# A pressure term needs several rides at each of at least two pressures: with one ride at a
# pressure, that ride's day-to-day difference would pass for the pressure's effect. It also needs
# the pressures to alternate in time: with every ride at one pressure before every ride at the
# other, anything else that changed in between (the mount settling, the season) would pass for it.
# Until the effect is clear (``pressure_check``) the page reports what has been collected. The
# model itself fits the term under the same rule (MIN_PRESSURE_LEVELS etc. in roughness_model).
MPH_PER_M_S = 2.236936
METERS_PER_MILE = 1609.344
# Silver columns that carry a Packet v1 reading; a record with either counts as collecting data.
READING_COLUMNS = ("vib_rms_low_g", "vib_rms_high_g")


def rounded(value: float | None, digits: int = 4) -> float | None:
    return None if value is None else round(value, digits) + 0.0  # + 0.0 turns -0.0 into 0.0


def leave_one_out(passes: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """b, c and k fitted with each ride left out in turn (c and k only where they could still be
    fitted), and per setup its own k and its factor."""
    speed, temperature, grade = [], [], []
    setup_grade: dict[str | None, list[float]] = defaultdict(list)
    setup_factor: dict[str | None, list[float]] = defaultdict(list)
    for activity in sorted({p["activity_id"] for p in passes}):
        fit = fit_conditions([p for p in passes if p["activity_id"] != activity])
        if fit.method == "none":
            continue
        speed.append(fit.speed_exponent)
        if fit.temperature_coef is not None:
            temperature.append(fit.temperature_coef)
        if fit.grade_coef is not None:
            grade.append(fit.grade_coef)
        for setup, k in fit.grade_coefs.items():
            setup_grade[setup].append(k)
        for setup, u in fit.setup_factors.items():
            setup_factor[setup].append(u)
    return {"speed": speed, "temperature": temperature, "grade": grade,
            "setup_grade": dict(setup_grade), "setup_factor": dict(setup_factor)}


def deviation_rows(passes: Sequence[dict[str, Any]], fit: ConditionFit) -> list[dict[str, Any]]:
    """The rows the fit was made from: each pass at a spot ridden more than once, as its
    difference from the other passes there (ln speed, °C, ln vibration), with its ride."""
    use_temperature = fit.temperature_coef is not None
    use_pressure = fit.pressure_coef is not None
    if use_temperature:
        passes = [p for p in passes if has_settled_temperature(p)]
    if use_pressure:
        passes = [p for p in passes if p.get("pressure_psi")]
    segments: dict[tuple[str, str | None], list[dict[str, Any]]] = defaultdict(list)
    for p in passes:
        segments[fit_group(p)].append(p)
    rows = []
    for group in segments.values():
        if len(group) < 2:
            continue
        for p, (x, y, weight) in zip(group, within_segment_deviations(group, use_temperature, use_pressure)):
            # The pressure term is taken out of the vibration, so the charts show speed and temperature.
            y -= fit.pressure_coef * x[-1] if use_pressure else 0.0
            rows.append({"activity_id": p["activity_id"], "speed": x[0],
                         "temperature": x[1] if use_temperature else 0.0, "vibration": y,
                         "weight": weight, "temperature_c": p.get("temperature_c"),
                         "log_speed": p["log_speed"], "start_timestamp": p.get("start_timestamp")})
    return rows


def speed_bins(rows: Sequence[dict[str, Any]], fit: ConditionFit) -> list[dict[str, float]]:
    """Rows in equal-count bins of relative speed: mean relative speed and vibration (ln), with
    the temperature term taken out so only speed is left."""
    c = fit.temperature_coef or 0.0
    ordered = sorted(rows, key=lambda r: r["speed"])
    bins = []
    for i in range(SPEED_BINS):
        chunk = ordered[i * len(ordered) // SPEED_BINS:(i + 1) * len(ordered) // SPEED_BINS]
        if not chunk:
            continue
        weights = [r["weight"] for r in chunk]
        bins.append({
            "speed": weighted_mean([r["speed"] for r in chunk], weights),
            "vibration": weighted_mean([r["vibration"] - c * r["temperature"] for r in chunk], weights),
            "passes": len(chunk),
        })
    return bins


def temperature_points(rows: Sequence[dict[str, Any]], fit: ConditionFit, starts: dict[str, str]) -> list[dict[str, float]]:
    """One point per hour of each ride (TEMPERATURE_BLOCK_S from its start; a stretch with fewer
    than MIN_BLOCK_PASSES passes joins the hour before it): its temperature, and how much higher or
    lower it read (ln) than other passes at the same spots once speed is accounted for. Temperature
    changes along a ride as well as between days, so a long ride gives several points. Points
    carry a ride number (in no particular order), never the ride itself: the page is public."""
    by_block: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        start, at = starts.get(r["activity_id"]), r.get("start_timestamp")
        hour = int((timestamp(at) - timestamp(start)) // TEMPERATURE_BLOCK_S) if start and at else 0
        by_block[(r["activity_id"], max(hour, 0))].append(r)
    blocks: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for key in sorted(by_block):
        earlier = [k for k in blocks if k[0] == key[0]]
        if len(by_block[key]) < MIN_BLOCK_PASSES and earlier:
            blocks[earlier[-1]].extend(by_block[key])
        else:
            blocks[key] = list(by_block[key])
    rides = {a: i + 1 for i, a in enumerate(sorted({k[0] for k in blocks}))}
    points = []
    for (activity, _), block_rows in blocks.items():
        temperatures = [r["temperature_c"] for r in block_rows if r["temperature_c"] is not None]
        if not temperatures:
            continue
        weights = [r["weight"] for r in block_rows]
        points.append({
            "ride": rides[activity],
            "temperature_c": sum(temperatures) / len(temperatures),
            "vibration": weighted_mean([r["vibration"] - fit.speed_exponent * r["speed"] for r in block_rows], weights),
            "passes": len(block_rows),
        })
    return sorted(points, key=lambda p: p["temperature_c"])


def timestamp(text: str) -> float:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def axle_pressure(setup: dict[str, Any] | None) -> float | None:
    """Pressure of the tire on the axle the ride's sensor was mounted on (psi), if recorded."""
    if not setup or setup.get("status") != "resolved":
        return None
    resolved = setup.get("setup") or {}
    axle = next((s.get("axle") for s in resolved.get("sensors") or () if s.get("sensor") == setup.get("sensor")), None)
    if not axle:
        return None
    pressures = [float(w["tire"]["pressure_psi"]) for w in resolved.get("wheels") or ()
                 if (w.get("position") or "").startswith(axle) and (w.get("tire") or {}).get("pressure_psi") is not None]
    return pressures[0] if len(set(pressures)) == 1 else None


def pressure_counts(passes: Sequence[dict[str, Any]], setups: dict[Path, dict[str, Any] | None]) -> list[dict[str, Any]]:
    """Rides and passes at each tire pressure on the sensor's axle."""
    pressure_of = {s["activity_id"]: axle_pressure(s) for s in setups.values() if s}
    rides: dict[float | None, set[str]] = defaultdict(set)
    counts: dict[float | None, int] = defaultdict(int)
    for p in passes:
        psi = pressure_of.get(p["activity_id"])
        rides[psi].add(p["activity_id"])
        counts[psi] += 1
    return [{"psi": psi, "rides": len(rides[psi]), "passes": counts[psi]}
            for psi in sorted(rides, key=lambda v: (v is None, v or 0))]


def ride_starts(passes: Sequence[dict[str, Any]], setups: dict[Path, dict[str, Any] | None]) -> dict[str, str]:
    """Each ride's start (ISO, UTC): the ride start in ``ride_setup.json``, else its earliest pass."""
    earliest: dict[str, str] = {}
    for p in passes:
        if p.get("start_timestamp"):
            a, t = p["activity_id"], str(p["start_timestamp"])
            earliest[a] = min(earliest.get(a, t), t)
    return {**earliest, **{s["activity_id"]: str(s["ride_start"]) for s in setups.values() if s and s.get("ride_start")}}


def ride_order(passes: Sequence[dict[str, Any]], setups: dict[Path, dict[str, Any] | None]) -> list[str]:
    """Activities in the order they were ridden: by start (``ride_starts``), else the activity ID."""
    start = ride_starts(passes, setups)
    return sorted({p["activity_id"] for p in passes}, key=lambda a: (start.get(a, ""), a))


def ride_days(passes: Sequence[dict[str, Any]], setups: dict[Path, dict[str, Any] | None]) -> dict[str, float]:
    """Days from the first ride to each ride's start, for rides whose start is known."""
    starts = {a: datetime.fromisoformat(s.replace("Z", "+00:00")) for a, s in ride_starts(passes, setups).items()}
    if not starts:
        return {}
    first = min(starts.values())
    return {a: (s - first).total_seconds() / 86400 for a, s in starts.items()}


def pressure_fit(passes: Sequence[dict[str, Any]], pressure_of: dict[str, float],
                 day_of: dict[str, float] | None = None) -> tuple[float, dict[str, float]] | None:
    """The pressure coefficient e (ln vibration per ln psi), fitted alongside speed (and temperature,
    when usable) from passes over the same segments, and each ride's average residual: how far it
    sits from the fit, which is what is left of the day-to-day differences. With ``day_of`` (days
    since the first ride), a steady drift over time is fitted too, so it can't pass for pressure."""
    use_temperature = temperature_usable(passes)
    passes = [p for p in passes if p["activity_id"] in pressure_of
              and (not use_temperature or has_settled_temperature(p))
              and (day_of is None or p["activity_id"] in day_of)]

    def xs(p: dict[str, Any]) -> list[float]:
        columns = [p["log_speed"]] + ([p["temperature_c"]] if use_temperature else [])
        if day_of is not None:
            columns.append(day_of[p["activity_id"]])
        return columns + [math.log(pressure_of[p["activity_id"]])]  # pressure last: coefs[-1]

    segments: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for p in passes:
        segments[fit_group(p)].append(p)  # one direction and one setup at a time, like the speed fit
    rows, owners = [], []
    for group in segments.values():
        if len({pressure_of[p["activity_id"]] for p in group}) < 2:
            continue  # only places ridden at more than one pressure say anything about pressure
        weights = [p.get("weight", 1.0) for p in group]
        x_means = [weighted_mean(column, weights) for column in zip(*(xs(p) for p in group))]
        y_mean = weighted_mean([p["log_value"] - known_offset(p) for p in group], weights)
        for p, w in zip(group, weights):
            rows.append(([v - m for v, m in zip(xs(p), x_means)], p["log_value"] - known_offset(p) - y_mean, w))
            owners.append(p["activity_id"])
    if len(rows) < 3:
        return None
    coefs = _least_squares(rows)
    if coefs is None:
        return None
    residuals: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for (x, y, w), activity in zip(rows, owners):
        residuals[activity].append((y - sum(c * v for c, v in zip(coefs, x)), w))
    by_ride = {a: weighted_mean([r for r, _ in rs], [w for _, w in rs]) for a, rs in residuals.items()}
    return coefs[-1], by_ride


def pressure_check(passes: Sequence[dict[str, Any]], setups: dict[Path, dict[str, Any] | None]) -> dict[str, Any]:
    """Whether the rides show a pressure effect clearly enough to become a model term, and why not
    if they do not. Like temperature, it is clear only when leaving out any one ride keeps its sign
    and it changes readings across the pressures ridden by more than rides typically differ from
    each other anyway; on top of that the pressures must have alternated in time, and the effect
    must hold with a steady drift over time fitted alongside it: leaving out any one ride, it keeps
    its sign and still exceeds the ride-to-ride spread. (Readings drifting down while the later
    rides happen to be at the lower pressure would otherwise pass for a pressure effect.)
    Aggregates only: the page is public."""
    pressure_of = {s["activity_id"]: p for s in setups.values() if s and (p := axle_pressure(s)) is not None}
    known = [p for p in passes if p["activity_id"] in pressure_of]
    rides_at: dict[float, set[str]] = defaultdict(set)
    for p in known:
        rides_at[pressure_of[p["activity_id"]]].add(p["activity_id"])
    levels = sorted(psi for psi, rides in rides_at.items() if len(rides) >= MIN_RIDES_PER_PRESSURE)
    # Changes of pressure count only between the pressures compared: a single ride at some other
    # pressure between two stretches would otherwise pass for alternating.
    order = [psi for a in ride_order(known, setups) if (psi := pressure_of[a]) in levels]
    switches = sum(1 for a, b in zip(order, order[1:]) if a != b)
    out: dict[str, Any] = {"levels": levels, "switches": switches, "effect": None, "effect_range": None,
                           "drift_effect": None, "drift_range": None, "ride_spread": None, "clear": False,
                           "reason": "rides"}
    if len(levels) < MIN_PRESSURE_LEVELS:
        return out
    out["reason"] = "order" if switches < MIN_PRESSURE_SWITCHES else "fit"
    fitted = pressure_fit(known, pressure_of)
    if fitted is None:
        return out
    span = math.log(min(levels) / max(levels))  # lowest pressure compared with the highest
    e, by_ride = fitted
    out["effect"] = rounded(e * span)
    effects = []
    for activity in sorted(by_ride):
        rest = [p for p in known if p["activity_id"] != activity]
        if len({pressure_of[p["activity_id"]] for p in rest}) >= 2 and (refit := pressure_fit(rest, pressure_of)):
            effects.append(refit[0] * span)
    if effects:
        out["effect_range"] = [rounded(min(effects)), rounded(max(effects))]
    if len(by_ride) >= 3:
        values = list(by_ride.values())
        mean = sum(values) / len(values)
        out["ride_spread"] = rounded(math.sqrt(sum((v - mean) ** 2 for v in values) / (len(values) - 1)))
    if out["reason"] == "order":
        return out
    steady = bool(effects) and len(effects) == len(by_ride) and (min(effects) > 0 or max(effects) < 0)
    if not steady:
        out["reason"] = "sign"
    elif out["ride_spread"] is None or abs(e * span) <= out["ride_spread"]:
        out["reason"] = "spread"
    else:
        out["reason"] = "drift" if not drift_holds(out, known, pressure_of, ride_days(known, setups), span, e) else None
        out["clear"] = out["reason"] is None
    return out


def drift_holds(out: dict[str, Any], known: Sequence[dict[str, Any]], pressure_of: dict[str, float],
                day_of: dict[str, float], span: float, e: float) -> bool:
    """Whether the pressure effect survives a steady drift over time fitted alongside it: with the
    drift in the fit and any one ride left out, the same sign as ``e`` and more than the ride spread.
    Fills in ``drift_effect`` and ``drift_range``."""
    with_drift = pressure_fit(known, pressure_of, day_of)
    if with_drift is None:
        return False
    out["drift_effect"] = rounded(with_drift[0] * span)
    effects = []
    for activity in sorted(with_drift[1]):
        rest = [p for p in known if p["activity_id"] != activity]
        refit = pressure_fit(rest, pressure_of, day_of) if len({pressure_of[p["activity_id"]] for p in rest}) >= 2 else None
        if refit is None:
            return False  # without this ride, pressure and time can't be told apart
        effects.append(refit[0] * span)
    out["drift_range"] = [rounded(min(effects)), rounded(max(effects))]
    sign = 1 if e * span > 0 else -1
    return all(sign * effect > out["ride_spread"] for effect in effects)


def sensor_distance_m(run_directory: Path) -> float:
    """Distance ridden between consecutive records that both carry a sensor reading."""
    path = run_directory / "silver_records.csv"
    if not path.exists():
        return 0.0
    total, previous = 0.0, None
    with path.open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            reading = any(row.get(column) for column in READING_COLUMNS)
            distance = float(row["distance_m"]) if row.get("distance_m") else None
            if reading and distance is not None and previous is not None and distance > previous:
                total += distance - previous
            previous = distance if reading else None
    return total


def data_gathered(passes: Sequence[dict[str, Any]], setups: dict[Path, dict[str, Any] | None]) -> dict[str, Any]:
    """Riders and rides that put passes on the map, miles ridden with readings, and miles of unique
    surface mapped (each segment once, whichever way and however often it was ridden). Riders is
    a count only: the page never names or numbers them."""
    contributing = {p["activity_id"] for p in passes}
    runs = [run for run in setups if run_activity_id(run) in contributing]
    ridden = sum(sensor_distance_m(run) for run in runs)
    lengths = {(p["stroke_id"], p["segment_index"]): p.get("segment_length_m") or 0.0 for p in passes}
    bikes = {(pass_contributor(p), setup_bike(p.get("setup_key"))) for p in passes if p.get("setup_key")}
    return {"riders": len({ride_contributor(run, setups[run]) for run in runs}),
            "bikes": len(bikes), "setups": len({p["setup_key"] for p in passes if p.get("setup_key")}),
            "rides": len(contributing), "ridden_miles": round(ridden / METERS_PER_MILE, 1),
            "mapped_miles": round(sum(lengths.values()) / METERS_PER_MILE, 1)}


def pass_contributor(p: dict[str, Any]) -> int:
    return contrib.contributor_of(p["activity_id"]) if p.get("activity_id") else OWNER_CONTRIBUTOR


def setup_bike(setup: str | None) -> str | None:
    try:
        return json.loads(setup)["bike"] if setup else None
    except (ValueError, KeyError, TypeError):
        return None


def display_bike(name: str) -> str:
    return name[:1].upper() + name[1:] if name.islower() else name


def setup_findings(passes: Sequence[dict[str, Any]], fit: ConditionFit, spread: dict[str, Any]) -> list[dict[str, Any]]:
    """One entry per setup on the map, the most-ridden first: its name (the bike, for the owner's
    setups; other riders' are not named), rides and pressures ridden, its climbing term (its own
    when it has enough roads ridden both ways, else the shared one) and its factor against the
    reference setup, each with its leave-one-ride-out range."""
    by_setup: dict[str | None, list[dict[str, Any]]] = defaultdict(list)
    for p in passes:
        by_setup[p.get("setup_key")].append(p)
    order = sorted(by_setup, key=lambda s: (s != fit.reference_setup, -len(by_setup[s]), s or ""))
    names: dict[str | None, str] = {}
    others = 0
    for setup in order:
        owner = all(pass_contributor(p) == OWNER_CONTRIBUTOR for p in by_setup[setup])
        bike = setup_bike(setup)
        if setup is None:
            names[setup] = "Setup not recorded"
        elif owner and bike:
            names[setup] = display_bike(bike)
        else:
            others += 1
            names[setup] = "Another rider's bike" + (f" {others}" if others > 1 else "")
    counts: dict[str, int] = defaultdict(int)
    for name in names.values():
        counts[name] += 1
    seen: dict[str, int] = defaultdict(int)
    out = []
    for setup in order:
        group = by_setup[setup]
        name = names[setup]
        if counts[name] > 1:
            seen[name] += 1
            name = f"{name}, setup {seen[name]}"
        own = setup in fit.grade_coefs
        k = grade_coef_for(setup, fit)
        k_range = spread["setup_grade"].get(setup, []) if own else []
        u_range = spread["setup_factor"].get(setup, [])
        pressures = sorted({p["pressure_psi"] for p in group if p.get("pressure_psi")})
        out.append({
            "name": name,
            "reference": setup == fit.reference_setup,
            "rides": len({p["activity_id"] for p in group}),
            "passes": len(group),
            "pressures_psi": pressures,
            "grade_coef": rounded(k, 5),
            "grade_own": own,
            "grade_coef_range": [rounded(min(k_range), 5), rounded(max(k_range), 5)] if k_range else None,
            "factor": rounded(fit.setup_factors.get(setup), 5) if setup != fit.reference_setup else 0.0,
            "factor_range": [rounded(min(u_range), 5), rounded(max(u_range), 5)] if u_range else None,
        })
    return out


def summarize(passes: Sequence[dict[str, Any]], setups: dict[Path, dict[str, Any] | None]) -> dict[str, Any]:
    """Everything the page shows, as plain numbers (embedded in the page as DATA)."""
    fit = fit_conditions(passes)
    rows = deviation_rows(passes, fit) if fit.method == "within-segment" else []
    starts = ride_starts(passes, setups)
    spread = leave_one_out(passes)
    temperatures = [p["temperature_c"] for p in passes if has_settled_temperature(p)]
    pressures = pressure_counts(passes, setups)
    pressure = pressure_check(passes, setups)
    return {
        "public": True,
        "page": "model",
        "data": data_gathered(passes, setups),
        "setups": setup_findings(passes, fit, spread),
        "rides": len({p["activity_id"] for p in passes}),
        "passes": len(passes),
        "fit": {
            "method": fit.method,
            "rows": fit.pass_count,
            "segments": fit.group_count,
            "speed_exponent": rounded(fit.speed_exponent),
            "speed_exponent_range": [rounded(min(spread["speed"])), rounded(max(spread["speed"]))] if spread["speed"] else None,
            "temperature_coef": rounded(fit.temperature_coef, 6),
            "temperature_coef_range": ([rounded(min(spread["temperature"]), 6), rounded(max(spread["temperature"]), 6)]
                                       if spread["temperature"] else None),
            "grade_coef": rounded(fit.grade_coef, 5),
            "grade_coef_range": ([rounded(min(spread["grade"]), 5), rounded(max(spread["grade"]), 5)]
                                 if spread["grade"] else None),
            "pressure_coef": rounded(fit.pressure_coef, 5),
            "setups": 1 + len(fit.setup_factors),
            "grade_setups": len(fit.grade_coefs),
        },
        "reference": {"speed_m_s": REFERENCE_SPEED_M_S, "speed_mph": round(REFERENCE_SPEED_M_S * MPH_PER_M_S, 1),
                      "temperature_c": REFERENCE_TEMPERATURE_C, "pressure_psi": REFERENCE_PRESSURE_PSI},
        "grade_rule": {"segments": MIN_GRADE_SEGMENTS, "max_grade": MAX_GRADE},
        "temperature_rule": {"rides": MIN_TEMPERATURE_ACTIVITIES, "span_c": MIN_TEMPERATURE_SPAN_C,
                             "negligible_pct_per_10c": NEGLIGIBLE_PCT_PER_10C, "negligible_span_c": NEGLIGIBLE_SPAN_C,
                             "negligible_rides": NEGLIGIBLE_RIDES,
                             "observed_span_c": round(max(temperatures) - min(temperatures), 1) if temperatures else None},
        "speed_bins": [{k: rounded(v) if isinstance(v, float) else v for k, v in b.items()} for b in speed_bins(rows, fit)] if rows else [],
        "temperature_points": [{k: rounded(v) if isinstance(v, float) else v for k, v in p.items()}
                               for p in temperature_points(rows, fit, starts)],
        "pressures": pressures,
        "pressure_check": pressure,
        "pressure_ready": pressure["clear"],
        "pressure_rule": {"levels": MIN_PRESSURE_LEVELS, "rides": MIN_RIDES_PER_PRESSURE,
                          "switches": MIN_PRESSURE_SWITCHES},
    }


# --- rendering ----------------------------------------------------------------------------------


def pct(ln_ratio: float, digits: int = 1) -> str:
    value = (math.exp(ln_ratio) - 1) * 100
    if round(value, digits) == 0:
        return "0%"
    return f"{'+' if value > 0 else '−'}{abs(value):.{digits}f}%"


def speed_effect(b: float) -> str:
    return pct(b * math.log(1.1))


def temperature_effect(c: float) -> str:
    """Change in vibration for a ride 10 °C colder."""
    return pct(-10 * c, 1)


PLOT = {"width": 560, "height": 300, "left": 66, "right": 16, "top": 16, "bottom": 44}
RATIO_TICKS = (0.25, 0.33, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0, 1.1, 1.25, 1.5, 2.0, 3.0, 4.0)


def ratio_ticks(low: float, high: float) -> list[float]:
    """Nice ratios (as ln values) inside [low, high]; at least the 1.0 line."""
    ticks = [math.log(t) for t in RATIO_TICKS if low <= math.log(t) <= high]
    if len(ticks) > 7:
        ticks = ticks[::2] if 0.0 in ticks[::2] else ticks[1::2]
    return ticks or [0.0]


def ratio_label(ln_value: float) -> str:
    value = math.exp(ln_value)
    return "same" if abs(value - 1) < 1e-9 else pct(ln_value, 0)


def svg_chart(points: list[dict[str, Any]], line: tuple[float, float], x_label: str, y_label: str,
              x_ticks: list[tuple[float, str]], y_ticks: list[tuple[float, str]],
              x_range: tuple[float, float], y_range: tuple[float, float], line_label: str, title: str) -> str:
    """A scatter of points with a fitted line through them. ``points`` carry x, y, and tip (the
    hover and focus text); ``line`` is (slope, intercept) in data units."""
    w, h, left, right, top, bottom = (PLOT[k] for k in ("width", "height", "left", "right", "top", "bottom"))
    x0, x1 = x_range
    y0, y1 = y_range

    def sx(x: float) -> float:
        return left + (x - x0) / (x1 - x0) * (w - left - right)

    def sy(y: float) -> float:
        return top + (y1 - y) / (y1 - y0) * (h - top - bottom)

    parts = [f'<svg viewBox="0 0 {w} {h}" role="img" aria-label="{html.escape(title)}">']
    for y, label in y_ticks:
        parts.append(f'<line class="grid" x1="{left}" x2="{w - right}" y1="{sy(y):.1f}" y2="{sy(y):.1f}"/>'
                     f'<text class="tick" x="{left - 8}" y="{sy(y) + 4:.1f}" text-anchor="end">{html.escape(label)}</text>')
    for x, label in x_ticks:
        parts.append(f'<text class="tick" x="{sx(x):.1f}" y="{h - bottom + 18}" text-anchor="middle">{html.escape(label)}</text>')
    parts.append(f'<line class="axis" x1="{left}" x2="{w - right}" y1="{h - bottom}" y2="{h - bottom}"/>')
    parts.append(f'<text class="axis-label" x="{(left + w - right) / 2:.1f}" y="{h - 6}" text-anchor="middle">{html.escape(x_label)}</text>')
    parts.append(f'<text class="axis-label" transform="translate(14 {(top + h - bottom) / 2:.1f}) rotate(-90)" '
                 f'text-anchor="middle">{html.escape(y_label)}</text>')
    slope, intercept = line
    ya, yb = slope * x0 + intercept, slope * x1 + intercept
    parts.append(f'<line class="fit" x1="{sx(x0):.1f}" y1="{sy(ya):.1f}" x2="{sx(x1):.1f}" y2="{sy(yb):.1f}"/>')
    # The top-left corner: clear of a rising line and its points.
    parts.append(f'<text class="fit-label" x="{left + 8}" y="{top + 14}">{html.escape(line_label)}</text>')
    for p in points:
        tip = html.escape(p["tip"])
        parts.append(f'<g class="pt" tabindex="0" aria-label="{tip}" data-tip="{tip}">'
                     f'<circle class="hit" cx="{sx(p["x"]):.1f}" cy="{sy(p["y"]):.1f}" r="12"/>'
                     f'<circle class="dot" cx="{sx(p["x"]):.1f}" cy="{sy(p["y"]):.1f}" r="5"/></g>')
    parts.append("</svg>")
    return "".join(parts)


def padded(values: Iterable[float], minimum_span: float) -> tuple[float, float]:
    values = list(values)
    low, high = min(values), max(values)
    middle, span = (low + high) / 2, max(high - low, minimum_span)
    return middle - span * 0.6, middle + span * 0.6


def speed_chart(data: dict[str, Any]) -> str:
    bins, b = data["speed_bins"], data["fit"]["speed_exponent"]
    if not bins:
        return '<p class="muted">Not enough segments ridden more than once to show this yet.</p>'
    x_range = padded([p["speed"] for p in bins], 0.2)
    y_range = padded([p["vibration"] for p in bins] + [b * x for x in x_range], 0.2)
    points = [{"x": p["speed"], "y": p["vibration"],
               "tip": f"{ratio_label(p['speed'])} speed: {ratio_label(p['vibration'])} vibration ({p['passes']} passes)"}
              for p in bins]
    return svg_chart(points, (b, 0.0), "Speed compared with other passes at the same spot, same direction",
                     "Vibration compared",
                     [(t, ratio_label(t)) for t in ratio_ticks(*x_range)],
                     [(t, ratio_label(t)) for t in ratio_ticks(*y_range)],
                     x_range, y_range, f"fitted: speed^{b:.2f}",
                     "How vibration changes with speed, from passes over the same segments")


def ride_spread(points: Sequence[dict[str, Any]], c: float) -> float | None:
    """How far rides typically sit from the fitted temperature line (ln, root mean square): the
    day-to-day differences that temperature does not explain. Measured between whole rides (each
    the pass-weighted mean of its hours), since hours of one ride share that day's offset and
    would make the spread look smaller than it is."""
    by_ride: dict[Any, list[dict[str, Any]]] = defaultdict(list)
    for point in points:
        by_ride[point.get("ride")].append(point)
    rides = [{"temperature_c": weighted_mean([q["temperature_c"] for q in hours], [q["passes"] for q in hours]),
              "vibration": weighted_mean([q["vibration"] for q in hours], [q["passes"] for q in hours])}
             for hours in by_ride.values()]
    if len(rides) < 3:
        return None
    mean_t = sum(r["temperature_c"] for r in rides) / len(rides)
    residuals = [r["vibration"] - c * (r["temperature_c"] - mean_t) for r in rides]
    mean_r = sum(residuals) / len(residuals)
    return math.sqrt(sum((r - mean_r) ** 2 for r in residuals) / (len(residuals) - 1))


def temperature_is_clear(data: dict[str, Any]) -> bool:
    """A temperature effect is reported as a finding only when leaving out any one ride keeps its
    sign (whole rides: the hours of one ride share its day), and it changes readings across the
    temperatures ridden (every hour's, so a long ride's own swing counts) by more than whole rides
    typically differ from the line anyway. Otherwise it is too small to tell from day-to-day
    differences."""
    c, c_range, rides = data["fit"]["temperature_coef"], data["fit"]["temperature_coef_range"], data["temperature_points"]
    if c is None or not c_range or min(c_range) <= 0 <= max(c_range):
        return False
    spread = ride_spread(rides, c)
    if spread is None:
        return False
    span = max(r["temperature_c"] for r in rides) - min(r["temperature_c"] for r in rides)
    return abs(c) * span > spread


def temperature_is_negligible(data: dict[str, Any]) -> bool:
    """No meaningful temperature effect, as a finding: not a clear effect (``temperature_is_clear``),
    and leaving out any one ride keeps it within ±NEGLIGIBLE_PCT_PER_10C per 10 °C, over hourly
    points spanning NEGLIGIBLE_SPAN_C from NEGLIGIBLE_RIDES or more rides. With a narrower span or
    fewer rides even a range this tight could hide an effect, so it stays "not clear yet"."""
    c_range, points, rule = data["fit"]["temperature_coef_range"], data["temperature_points"], data["temperature_rule"]
    if data["fit"]["temperature_coef"] is None or not c_range or not points or temperature_is_clear(data):
        return False
    limit = math.log(1 + rule["negligible_pct_per_10c"] / 100) / 10
    span = max(q["temperature_c"] for q in points) - min(q["temperature_c"] for q in points)
    return (max(abs(v) for v in c_range) <= limit and span >= rule["negligible_span_c"]
            and len({q.get("ride") for q in points}) >= rule["negligible_rides"])


def pressure_finding(data: dict[str, Any]) -> tuple[str, str]:
    """The tire pressure tile: its headline and the note saying what it rests on, or what is
    still missing."""
    check, need = data["pressure_check"], data["pressure_rule"]
    levels = check["levels"]
    if check["reason"] == "rides":
        return "Being evaluated", (f"Tested once there are {need['rides']}+ rides at each of "
                                   f"{need['levels']}+ pressures.")
    low, high = f"{min(levels):g}", f"{max(levels):g} psi"
    estimate = f"best estimate {pct(check['effect'])} at {low} vs {high}" if check["effect"] is not None else ""
    loo = check["effect_range"]
    spread = f"leaving out any one ride, {pct(min(loo))} to {pct(max(loo))}" if loo else ""
    if check["reason"] == "order":
        return "Being evaluated", (f"Each pressure was ridden in one stretch, so its effect can't yet be told from "
                                   f"other changes over time; needs rides that switch back and forth"
                                   + (f" ({estimate} so far)." if estimate else "."))
    if check["reason"] in ("sign", "fit"):
        return "No clear effect yet", (f"{estimate[:1].upper() + estimate[1:]}, but leaving out one ride changes "
                                       f"its direction; {spread}." if estimate else "Not enough overlap to fit yet.")
    if check["reason"] == "spread":
        return "No clear effect yet", (f"{estimate[:1].upper() + estimate[1:]}, smaller than the differences "
                                       f"between rides; {spread}.")
    if check["reason"] == "drift":
        drift = check["drift_range"]
        allowing = (f"allowing for a steady drift over time, leaving out one ride gives {pct(min(drift))} to "
                    f"{pct(max(drift))}" if drift else "allowing for a steady drift over time, it can't be told apart")
        return "Being evaluated", (f"{estimate[:1].upper() + estimate[1:]}, but {allowing}, not always more than "
                                   f"rides differ anyway; needs more rides switching back and forth.")
    drift = check["drift_range"]
    return f"{pct(check['effect'])} at {low} vs {high}", ((spread[:1].upper() + spread[1:] + "." if spread else "")
                                                           + (f" Allowing for a drift over time, {pct(min(drift))} to "
                                                              f"{pct(max(drift))}." if drift else "")
                                                           + (" In the model." if data["fit"].get("pressure_coef") is not None
                                                              else " Clear enough to add to the model next."))


def setup_tile(entry: dict[str, Any], data: dict[str, Any]) -> str:
    """A setup's findings: its climbing term and how it reads against the reference setup."""
    reference = next((s["name"] for s in data.get("setups", []) if s["reference"]), "the reference setup")
    pressures = entry["pressures_psi"]
    ridden = f"{entry['rides']} ride{'s' if entry['rides'] != 1 else ''}" + (
        f" at {', '.join(f'{p:g}' for p in pressures)} psi" if pressures else "")
    k = entry["grade_coef"]
    value = f"{pct(0.01 * k)} per 1% of climb" if k is not None else "Climbing not fitted yet"
    if k is None:
        climb = ""
    elif entry["grade_own"]:
        r = entry["grade_coef_range"]
        climb = (f"Climbing fitted on its own; leaving out any one ride, {pct(0.01 * min(r))} to "
                 f"{pct(0.01 * max(r))}." if r else "Climbing fitted on its own.")
    else:
        climb = f"Uses the value over all setups until it has {data['grade_rule']['segments']} roads of its own ridden both ways."
    if entry["reference"]:
        reads = "The reference: the map shows roughness as this setup reads it."
    elif entry["factor"] is None:
        reads = f"Too few roads shared with the {reference} to compare yet, so used as measured."
    else:
        r = entry["factor_range"]
        reads = (f"Reads {pct(entry['factor'], 0)} against the {reference} on the same roads"
                 + (f" (leaving out any one ride, {pct(min(r), 0)} to {pct(max(r), 0)})." if r else "."))
    return (f'<div class="tile"><div class="label">{html.escape(entry["name"])} · {html.escape(ridden)}</div>'
            f'<div class="value">{html.escape(value)}</div>'
            f'<div class="note">{html.escape(reads)} {html.escape(climb)}</div></div>')


def temperature_chart(data: dict[str, Any]) -> str:
    rides, c = data["temperature_points"], data["fit"]["temperature_coef"]
    if len(rides) < 2:
        return '<p class="muted">Not enough rides with a temperature reading to show this yet.</p>'
    x_range = padded([p["temperature_c"] for p in rides], 6.0)
    y_range = padded([p["vibration"] for p in rides], 0.1)
    mean_t = sum(p["temperature_c"] for p in rides) / len(rides)
    slope = c or 0.0
    points = [{"x": p["temperature_c"], "y": p["vibration"],
               "tip": f"{p['temperature_c']:.1f} °C, ride {p['ride']}: {ratio_label(p['vibration'])} vibration ({p['passes']} passes)"}
              for p in rides]
    step = 5 if x_range[1] - x_range[0] > 12 else 2
    x_ticks = [(t, f"{t:.0f} °C") for t in range(math.ceil(x_range[0] / step) * step, math.floor(x_range[1]) + 1, step)]
    y_ticks = [(t, ratio_label(t)) for t in ratio_ticks(*y_range)] if y_range[1] - y_range[0] > 0.15 else \
        [(math.log(1 + v / 100), ("+" if v > 0 else "−" if v < 0 else "") + (f"{abs(v)}%" if v else "same"))
         for v in (-10, -5, 0, 5, 10) if y_range[0] <= math.log(1 + v / 100) <= y_range[1]]
    label = f"fitted: {temperature_effect(c)} per 10 °C colder" if c is not None else "not fitted yet"
    return svg_chart(points, (slope, -slope * mean_t), "Average temperature over an hour of riding",
                     "Vibration compared", x_ticks, y_ticks, x_range, y_range, label,
                     "Each hour of riding: its vibration compared with other passes at the same spots, against its temperature")


def render_page(data: dict[str, Any]) -> str:
    fit, ref = data["fit"], data["reference"]
    b, c = fit["speed_exponent"], fit["temperature_coef"]
    b_range = fit["speed_exponent_range"]
    c_range = fit["temperature_coef_range"]
    rule = data["temperature_rule"]
    if c is None:
        temp_value = "Not fitted yet"
        temp_note = (f"Needs passes from at least {rule['rides']} rides spanning {rule['span_c']:.0f} °C; "
                     f"so far {rule['observed_span_c']} °C.") if rule["observed_span_c"] is not None else ""
    else:
        effects = sorted([-10 * v for v in c_range]) if c_range else []
        spread = f"leaving out any one ride, {pct(effects[0])} to {pct(effects[-1])}." if effects else ""
        if temperature_is_negligible(data):
            temp_value = "No meaningful effect"
            temp_note = (f"Under ±{rule['negligible_pct_per_10c']:g}% per 10 °C over the temperatures ridden "
                         f"(best estimate {temperature_effect(c)} per 10 °C colder); {spread}")
        elif not temperature_is_clear(data):
            temp_value = "No clear effect yet"
            temp_note = (f"Best estimate {temperature_effect(c)} per 10 °C colder, smaller than the "
                         f"differences between rides; {spread}")
        else:
            temp_value = f"{temperature_effect(c)} per 10 °C colder"
            temp_note = spread[:1].upper() + spread[1:]
    k = fit.get("grade_coef")
    segments_needed = data["grade_rule"]["segments"]
    if k is None:
        grade_note = f"Climbing is not fitted yet: it needs at least {segments_needed} roads ridden both ways."
    else:
        grade_note = (f"Climbing reads higher from effort, not the road, and is corrected on the map. A setup with "
                      f"{segments_needed} roads of its own ridden both ways gets its own value; the others use the "
                      f"value over all setups, {pct(0.01 * k)} per 1% of grade.")
    speed_note = (f"Exponent b = {b:.2f}; leaving out any one ride, {min(b_range):.2f} to {max(b_range):.2f}."
                  if b_range else f"Exponent b = {b:.2f}.")
    known = [p for p in data["pressures"] if p["psi"] is not None]
    pressure_value = ", ".join(f"{p['rides']} at {p['psi']:g} psi" for p in known) or "none recorded"
    pressure_value_tile, pressure_note = pressure_finding(data)
    in_model = fit.get("pressure_coef") is not None
    if in_model:
        pressure_note = pressure_note.removesuffix(" In the model.").rstrip()
        pressure_note += f" In the model: corrected on the map to {ref['pressure_psi']:g} psi."
    pressure_term = (f'<span>+ <i>d</i> · ln(<i>pressure</i> / {ref["pressure_psi"]:g} psi)</span> ' if in_model else "")
    setup_term = '<span>+ <i>u</i><sub>setup</sub></span> ' if fit.get("setups", 1) > 1 else ""
    grade_sub = "<sub>setup</sub>" if fit.get("grade_setups", 0) > 1 else ""
    reference_text = (f"{ref['speed_mph']:g} mph and {ref['temperature_c']:g} °C on the level"
                      + (f", tire at {ref['pressure_psi']:g} psi" if in_model else ""))
    pressure_text = (f" Tire pressure on the sensor's axle is a term too, once rides cover several pressures"
                     f" (at least {data['pressure_rule']['rides']} rides at each of {data['pressure_rule']['levels']},"
                     f" switched back and forth): a firmer tire passes more of the road through." if in_model else "")
    pressure_rows = "".join(
        f"<tr><td>{'%g psi' % p['psi'] if p['psi'] is not None else 'not recorded'}</td>"
        f"<td>{p['rides']}</td><td>{p['passes']:,}</td></tr>" for p in data["pressures"])
    speed_rows = "".join(f"<tr><td>{ratio_label(p['speed'])}</td><td>{ratio_label(p['vibration'])}</td><td>{p['passes']}</td></tr>"
                         for p in data["speed_bins"])
    ride_rows = "".join(f"<tr><td>{p['temperature_c']:.1f} °C</td><td>{p['ride']}</td><td>{ratio_label(p['vibration'])}</td>"
                        f"<td>{p['passes']}</td></tr>" for p in data["temperature_points"])
    pressure_status = ("It is a term in the model, shared by every setup: each is corrected to "
                       f"{ref['pressure_psi']:g} psi on the map, though only setups ridden at several pressures inform it."
                       if in_model else
                       "It will become a term in the model once there are enough rides at different pressures over "
                       "the same roads to tell its effect from the day-to-day spread.")
    gathered = data["data"]
    setup_tiles = "".join(setup_tile(entry, data) for entry in data.get("setups", []))
    data_json = json.dumps(data, sort_keys=True, separators=(",", ":"))
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>RandoSense: how vibration scales with speed and temperature</title>
<style>
  :root {{ --surface: #ffffff; --text: #1f1f1f; --muted: #5c5c5c; --grid: #e6e6e6; --series: #257de0; --fit: #5c5c5c; }}
  html, body {{ margin: 0; background: var(--surface); color: var(--text); font: 15px/1.5 system-ui, sans-serif; }}
  main {{ max-width: 760px; margin: 0 auto; padding: 24px 20px 48px; }}
  h1 {{ font-size: 1.4rem; margin: 0 0 4px; }}
  h2 {{ font-size: 1.1rem; margin: 32px 0 8px; }}
  p {{ margin: 8px 0; }}
  .muted {{ color: var(--muted); font-size: 0.9rem; }}
  .tiles {{ display: grid; grid-template-columns: repeat(2, 1fr); gap: 12px; margin: 16px 0; }}
  .tile {{ border: 1px solid var(--grid); border-radius: 8px; padding: 12px 14px; }}
  .tile .label {{ color: var(--muted); font-size: 0.85rem; }}
  .tile .value {{ font-size: 1.35rem; font-weight: 600; margin: 2px 0; }}
  .tile .note {{ color: var(--muted); font-size: 0.8rem; }}
  .equation {{ font: 1.05rem/1.6 ui-serif, Georgia, serif; background: #f6f7f9; border-radius: 8px; padding: 12px 16px; }}
  .equation span {{ white-space: nowrap; }}
  dl {{ margin: 8px 0; }} dt {{ font-weight: 600; margin-top: 8px; }} dd {{ margin: 0 0 0 16px; color: var(--muted); }}
  figure {{ margin: 12px 0; }}
  svg {{ width: 100%; height: auto; display: block; }}
  .grid, .axis {{ stroke: var(--grid); stroke-width: 1; }}
  .tick {{ font-size: 11px; fill: var(--muted); font-variant-numeric: tabular-nums; }}
  .axis-label {{ font-size: 12px; fill: var(--muted); }}
  .fit {{ stroke: var(--fit); stroke-width: 2; stroke-linecap: round; }}
  .fit-label {{ font-size: 12px; fill: var(--text); }}
  .dot {{ fill: var(--series); stroke: var(--surface); stroke-width: 2; }}
  .hit {{ fill: transparent; }}
  .pt {{ cursor: default; outline: none; }}
  .pt:hover .dot, .pt:focus .dot {{ stroke: var(--text); }}
  #tip {{ position: fixed; pointer-events: none; background: var(--text); color: #fff; font-size: 12px; padding: 4px 8px;
          border-radius: 4px; display: none; white-space: nowrap; }}
  details {{ margin: 4px 0 0; font-size: 0.85rem; color: var(--muted); }}
  table {{ border-collapse: collapse; margin: 6px 0; font-variant-numeric: tabular-nums; }}
  th, td {{ text-align: left; padding: 2px 16px 2px 0; border-bottom: 1px solid var(--grid); font-size: 0.85rem; }}
  body.embed main {{ padding: 16px; }}
  body.embed .full {{ display: none; }}
  .tiles.stats {{ grid-template-columns: repeat(3, 1fr); }}
  .tiles.three {{ grid-template-columns: repeat(3, 1fr); }}
  .group-note {{ margin: -4px 0 8px; }}
  body.embed .group-note {{ display: none; }}
  .stats .tile {{ display: flex; flex-direction: column; }}
  .stats .tile .value {{ order: -1; margin: 0 0 2px; }}
  h2.group {{ font-size: 0.8rem; text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted); margin: 20px 0 8px; }}
  .tiles {{ margin-top: 0; }}
  body.embed h2.group:first-of-type {{ margin-top: 0; }}
  body.embed .tiles {{ margin-bottom: 0; }}
  @media (max-width: 600px) {{
    .tiles, .tiles.three {{ grid-template-columns: 1fr; gap: 8px; }} .tile {{ padding: 10px 12px; }}
    .tiles.stats {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
    .stats .tile {{ padding: 8px; overflow-wrap: anywhere; }}
    .stats .tile .value {{ font-size: 1.15rem; }}
  }}
</style>
</head>
<body>
<script>if (new URLSearchParams(location.search).has("embed")) document.body.classList.add("embed");</script>
<main>
  <div class="full">
    <h1>How vibration scales with speed and temperature</h1>
    <p class="muted">The current fit, from {data['passes']:,} segment passes on {data['rides']} rides. Rebuilt whenever a ride is added.</p>
  </div>
  <h2 class="group">Data gathered</h2>
  <div class="tiles stats">
    <div class="tile"><div class="label">Riders</div><div class="value">{gathered['riders']:,}</div>
      <div class="note">contributing rides</div></div>
    <div class="tile"><div class="label">Bikes</div><div class="value">{gathered.get('bikes', 0):,}</div>
      <div class="note">carrying a sensor</div></div>
    <div class="tile"><div class="label">Setups</div><div class="value">{gathered.get('setups', 0):,}</div>
      <div class="note">bike, sensor mount, wheel and tire</div></div>
    <div class="tile"><div class="label">Rides</div><div class="value">{gathered['rides']:,}</div>
      <div class="note">with sensor data</div></div>
    <div class="tile"><div class="label">Miles ridden</div><div class="value">{gathered['ridden_miles']:,.1f}</div>
      <div class="note">with the sensor recording</div></div>
    <div class="tile"><div class="label">Miles of unique surface mapped</div><div class="value">{gathered['mapped_miles']:,.1f}</div></div>
  </div>
  <h2 class="group">Findings for every setup</h2>
  <div class="tiles three">
    <div class="tile"><div class="label">10% faster</div><div class="value">{speed_effect(b)} vibration amplitude</div>
      <div class="note">{html.escape(speed_note)}</div></div>
    <div class="tile"><div class="label">Temperature</div><div class="value">{html.escape(temp_value)}</div>
      <div class="note">{html.escape(temp_note)}</div></div>
    <div class="tile"><div class="label">Tire pressure</div><div class="value">{html.escape(pressure_value_tile)}</div>
      <div class="note">Rides so far: {html.escape(pressure_value)}. {html.escape(pressure_note)}</div></div>
  </div>
  <h2 class="group">Findings by setup</h2>
  <p class="muted group-note">{html.escape(grade_note)}</p>
  <div class="tiles">{setup_tiles}</div>
  <div class="full">
    <h2>The model</h2>
    <div class="equation"><span>ln(<i>RMS</i>) =</span> <span>ln(<i>roughness</i><sub>segment</sub>)</span>
      <span>+ ln(<i>motion ratio</i>)</span> <span>+ <i>b</i> · ln(<i>speed</i> / {ref['speed_mph']:g} mph)</span>
      <span>+ <i>c</i> · (<i>temperature</i> − {ref['temperature_c']:g} °C)</span> <span>+ <i>k</i>{grade_sub} · <i>grade</i></span>
      {pressure_term}{setup_term}<span>+ <i>noise</i></span></div>
    <p class="muted">Vibration multiplies rather than adds: going faster or riding in the cold scales the reading by a
      percentage, whatever the road. In logarithms those factors become terms that add, so one linear fit finds
      them all, and a segment's roughness is what is left after the others are taken out.{pressure_text} The map shows
      roughness at {reference_text}.</p>

    <h2>Speed</h2>
    <p>Each pass is compared with the other passes over the same segment, so the road itself cancels out. Passes are
      grouped into {SPEED_BINS} bins of equal size by how much faster or slower they were.</p>
    <figure>{speed_chart(data)}</figure>
    <details><summary>Table</summary><table><tr><th>Speed</th><th>Vibration</th><th>Passes</th></tr>{speed_rows}</table></details>

    <h2>Temperature</h2>
    <p>Temperature changes along a ride as well as from day to day, so each hour of riding is one point: how much
      higher or lower it read than other passes at the same spots, after the speed correction. The Edge needs a few
      minutes at the start of a ride to reach the outside air, so readings before it settles are left out of the
      fit (those passes are corrected with its first settled reading). With few rides, differences between days
      (mounting, tires, weather) are hard to tell apart from temperature, so the term enters the model only once
      rides span at least {rule['span_c']:.0f} °C. Colder rubber is said to ride harsher; if leaving out any one ride
      keeps the effect under {rule['negligible_pct_per_10c']:g}% per 10 °C either way, over at least
      {rule['negligible_span_c']:.0f} °C from {rule['negligible_rides']} or more rides, the page reports no meaningful
      effect.</p>
    <figure>{temperature_chart(data)}</figure>
    <details><summary>Table</summary><table><tr><th>Temperature</th><th>Ride</th><th>Vibration</th><th>Passes</th></tr>{ride_rows}</table></details>

    <h2>Climbing</h2>
    <p>Pedalling harder reads higher on the same road, likely the drivetrain under more chain tension, and climbs
      take more power, so a climb reads higher than the road it is on. The grade term takes that out. Grade is the
      same on every pass of a segment, so it shows only between the two directions of a road: over many roads ridden
      both ways, the climbing direction reads higher by an amount that grows with the grade. Grades beyond
      {100 * data['grade_rule']['max_grade']:g}% count as {100 * data['grade_rule']['max_grade']:g}%. The effect
      depends on the bike (how hard the drivetrain pulls on the part the sensor sits on), so a road's two directions
      are compared only within one setup, and each setup with {data['grade_rule']['segments']} such roads gets its
      own value.</p>

    <h2>Tire pressure</h2>
    <p>Pressure is recorded for every ride, from a phone page at the bike. {pressure_status} Pressure on the tire
      next to the sensor:</p>
    <table><tr><th>Pressure</th><th>Rides</th><th>Passes</th></tr>{pressure_rows}</table>
  </div>
</main>
<div id="tip" role="tooltip"></div>
<script>
const DATA = {data_json};
const tip = document.getElementById("tip");
function show(e, el) {{
  tip.textContent = el.dataset.tip;
  tip.style.display = "block";
  const r = el.getBoundingClientRect();
  const x = e && e.clientX !== undefined ? e.clientX : r.left + r.width / 2;
  const y = e && e.clientY !== undefined ? e.clientY : r.top;
  tip.style.left = Math.max(4, Math.min(x + 12, innerWidth - tip.offsetWidth - 4)) + "px";
  tip.style.top = Math.max(4, y - 32) + "px";
}}
for (const el of document.querySelectorAll(".pt")) {{
  el.addEventListener("pointermove", (e) => show(e, el));
  el.addEventListener("focus", () => show(null, el));
  el.addEventListener("pointerleave", () => (tip.style.display = "none"));
  el.addEventListener("blur", () => (tip.style.display = "none"));
}}
</script>
</body>
</html>
"""


def build_model_page(run_directories: Sequence[Path], network_version: str, output: Path,
                     band: str = DEFAULT_BAND, network_path: Path | None = None) -> dict[str, Any]:
    passes, setups, _held = ride_passes(run_directories, network_version, band, network_path)
    data = summarize(passes, setups)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(render_page(data), encoding="utf-8")
    return data


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("run_directories", type=Path, nargs="+")
    parser.add_argument("--network-version", required=True)
    parser.add_argument("--output", type=Path, default=Path("pipeline/output/public") / PAGE_NAME)
    parser.add_argument("--network", type=Path, help="network.sqlite, for grades (elevation.sqlite beside it)")
    args = parser.parse_args(argv)
    data = build_model_page(args.run_directories, args.network_version, args.output, network_path=args.network)
    print(f"wrote {args.output}: b = {data['fit']['speed_exponent']}, c = {data['fit']['temperature_coef']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
