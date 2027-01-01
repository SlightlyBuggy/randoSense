#!/usr/bin/env python3
"""Spot a calibration ride: one whose power data can separate rolling resistance from air drag.

Virtual elevation (Chung) balances, over each steady stretch of a power ride, the energy put in
against climbing (from the 3DEP road profiles), speed change, rolling resistance and drag:

    sum(P * eta * dt) - m*g*dz - m*d(v^2)/2 = Crr * m*g*sum(ds) + CdA * sum(rho/2 * v_air^2 * v * dt)

That is linear in Crr and CdA, but a ride at one steady speed cannot tell them apart (drag and
rolling resistance then rise and fall together), and wind changes the air speed. So most rides
pin down only their sum at the speed ridden. A *calibration ride* has a wide spread of speeds
over usable stretches, and either light wind or the same road ridden both ways (which cancels a
steady wind). This module checks each of the owner's power rides for that:

- ``stretches``: 60 s windows with no stop, gap, unmatched record or braking (slowing faster than
  the grade explains with no power).
- the fit of Crr and CdA (still air) with a 90 % bootstrap range over stretches; the CdA range
  is what says whether the ride separates them. Total mass comes from the ride's setup
  (``setup.set_load``, the garage page); without it the ride is checked at ``NOMINAL_KG`` and
  reported as needing the mass.
- the steady wind that best explains the ride, and Garmin's weather report for it (a nearby
  station's observation, ``weather/<activity id>.json`` in bronze).
- air density at every record, from the road's elevation (standard atmosphere) and the Edge's
  temperature once it has settled to the outside air (``settle_temperatures``, the roughness
  model's rule); readings before that take the settled value. The page shows each ride's mean
  density and temperature beside the station's temperature: the Edge has read 2–5 °C warmer,
  which would put CdA about 1.5% high.
- the share of usable distance on roads ridden in both directions during the ride.

A ride is a *candidate* when CdA is pinned within ``MAX_CDA_RANGE``, both values are physical,
the wind is light (Garmin ``MAX_WIND_M_S`` or less) or cancelled (``MIN_BOTH_WAYS`` of the
distance both ways). A ride that is light-wind only by the report must also not depend on which
wind is assumed: CdA fitted in still air, in the ride's own best wind and in the station's wind
stays within ``MAX_WIND_CDA_SPREAD``. The page (``<output>/gold/calibration.html``) is private: it names rides and
dates. Standard library only, so it runs in the cluster's image.
"""

from __future__ import annotations

import csv
import html
import json
import math
import random
import sqlite3
from array import array
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from pipeline import contrib, roughness_model
from pipeline.network import Network, step_m

PAGE_NAME = "calibration.html"
ZONE = ZoneInfo("America/Chicago")  # ride times on the page
G = 9.80665
ETA = 0.975  # drivetrain efficiency past the power meter
R_AIR = 287.05
STRETCH_S = 60
MIN_SPEED_M_S = 2.5
BRAKE_ACCEL = -0.4  # m/s² of slowing beyond the grade with no power: braking
MIN_POWER_SHARE = 0.5  # records with power, for a ride to count as a power ride
NOMINAL_KG = 100.0
BOOTSTRAP = 200
MAX_CDA_RANGE = 0.12  # m², width of the 90 % range
CDA_LIMITS = (0.15, 1.2)
CRR_LIMITS = (0.002, 0.03)
MAX_WIND_M_S = 3.0
# A ride that counts as calm only by the station's report (not ridden both ways) must also have
# a CdA that moves by no more than this between still air, the wind that best fits the ride and
# the station's wind: ridden one way, a 1–2 m/s breeze the station calls calm can move CdA by more
# than the fit's own uncertainty. (Riding both ways cancels the wind, so those rides skip this;
# the station's wind, measured higher up and in the open, would move their fit a lot.)
MAX_WIND_CDA_SPREAD = MAX_CDA_RANGE / 2
MIN_BOTH_WAYS = 0.5
MIN_STRETCHES = 15
MPH_PER_M_S = 2.2369363
REFERENCE_SPEED_M_S = 5.36  # 12 mph, for the total resistance reported


class Profiles:
    """Elevation along strokes from ``elevation.sqlite`` (``pipeline.elevation``)."""

    def __init__(self, path: Path) -> None:
        self._connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        self._cache: dict[int, tuple[float, array] | None] = {}

    def close(self) -> None:
        self._connection.close()

    def at(self, stroke_id: int, position_m: float) -> float | None:
        if stroke_id not in self._cache:
            row = self._connection.execute(
                "SELECT spacing_m, elevation FROM profiles WHERE stroke_id = ?", (stroke_id,)).fetchone()
            if row is None:
                self._cache[stroke_id] = None
            else:
                values = array("f")
                values.frombytes(row[1])
                self._cache[stroke_id] = (row[0], values)
        entry = self._cache[stroke_id]
        if entry is None:
            return None
        spacing, values = entry
        x = min(max(position_m / spacing, 0.0), len(values) - 1.0)
        i = min(int(x), len(values) - 2)
        t = x - i
        z = values[i] * (1 - t) + values[i + 1] * t
        return z if math.isfinite(z) else None


def number(value: str | None) -> float | None:
    try:
        result = float(value) if value not in (None, "") else None
    except ValueError:
        return None
    return result if result is not None and math.isfinite(result) else None


@dataclass
class Stretch:
    energy: float  # J delivered past the drivetrain
    dz: float
    dv2: float
    ds: float
    stroke_ids: frozenset[int]
    speeds: list[float]
    rho: list[float]
    headings: list[float]
    dts: list[float]
    temps: list[float] = field(default_factory=list)  # °C, settled, where the Edge read one
    times: list[float] = field(default_factory=list)  # POSIX seconds of each record

    @property
    def speed(self) -> float:
        return sum(self.speeds) / len(self.speeds)


def ride_records(run: Path, network: Network, profiles: Profiles) -> list[dict[str, Any]]:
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
            z = stroke = None
            lat, lon = number(row.get("matched_latitude_deg")), number(row.get("matched_longitude_deg"))
            if row.get("way_id") and lat is not None and lon is not None:
                located = network.locate(int(row["way_id"]), lat, lon)
                if located is not None:
                    stroke = located[0].stroke_id
                    z = profiles.at(stroke, located[1])
            records.append({
                "t": datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00")).timestamp(),
                "v": number(base.get("speed_m_s")), "p": number(base.get("power_w")),
                "d": number(base.get("distance_m")), "temp": number(base.get("temperature_c")),
                "lat": number(base.get("latitude_deg")), "lon": number(base.get("longitude_deg")),
                "z": z, "stroke": stroke,
            })
    return records


def settle_temperatures(records: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """The records with the Edge's readings from before it settled to the outside air
    (``roughness_model.settle_point``) replaced by the settled value."""
    readings = [(r["t"], r["temp"]) for r in records if r["temp"] is not None]
    settled_at, value = roughness_model.settle_point(readings)
    if value is None:
        return list(records)
    return [{**r, "temp": value} if r["t"] < settled_at and r["temp"] is not None else r for r in records]


def air_density(z_m: float, temperature_c: float) -> float:
    """Dry air at the standard-atmosphere pressure for the elevation, kg/m³."""
    return 101325 * (1 - 2.25577e-5 * z_m) ** 5.25588 / (R_AIR * (temperature_c + 273.15))


def stretches(records: Sequence[dict[str, Any]]) -> tuple[list[Stretch], int]:
    """Usable 60 s stretches, and the number of braking steps seen."""
    records = settle_temperatures(records)
    n = len(records)
    headings = [math.nan] * n
    for i in range(1, n):
        a, b = records[i - 1], records[i]
        if None not in (a["lat"], a["lon"], b["lat"], b["lon"]):
            east, north = step_m(a["lat"], a["lon"], b["lat"], b["lon"])
            if math.hypot(east, north) > 1:
                headings[i] = math.atan2(east, north)

    def rho(r: dict[str, Any]) -> float:
        z = r["z"] if r["z"] is not None else 300.0
        return air_density(z, r["temp"] if r["temp"] is not None else 15.0)

    ok, braking = [False] * n, 0
    for i in range(1, n):
        a, b = records[i - 1], records[i]
        values = (a["v"], b["v"], b["p"], a["z"], b["z"], a["d"], b["d"])
        if any(v is None for v in values) or b["t"] - a["t"] != 1:
            continue
        if a["v"] < MIN_SPEED_M_S or b["v"] < MIN_SPEED_M_S:
            continue
        grade = (b["z"] - a["z"]) / max(b["d"] - a["d"], 0.1)
        if b["p"] == 0 and (b["v"] - a["v"]) + G * grade < BRAKE_ACCEL:
            braking += 1
            continue
        ok[i] = True
    out = []
    i = 0
    while i + STRETCH_S < n:
        j = i + STRETCH_S
        if all(ok[i + 1:j + 1]):
            span = records[i + 1:j + 1]
            out.append(Stretch(
                energy=sum(r["p"] * ETA for r in span),
                dz=records[j]["z"] - records[i]["z"], dv2=records[j]["v"] ** 2 - records[i]["v"] ** 2,
                ds=records[j]["d"] - records[i]["d"],
                stroke_ids=frozenset(r["stroke"] for r in span if r["stroke"] is not None),
                speeds=[r["v"] for r in span], rho=[rho(r) for r in span],
                temps=[r["temp"] for r in span if r["temp"] is not None], times=[r["t"] for r in span],
                headings=[h if math.isfinite(h) else 0.0 for h in headings[i + 1:j + 1]], dts=[1.0] * len(span)))
            i = j
        else:
            i += 10
    return out, braking


def drag_sum(stretch: Stretch, wind: tuple[float, float] = (0.0, 0.0)) -> float:
    """sum(rho/2 * v_air * |v_air| * v * dt); wind (speed, direction it blows from, radians)."""
    speed, source = wind
    total = 0.0
    for v, rho, heading, dt in zip(stretch.speeds, stretch.rho, stretch.headings, stretch.dts):
        v_air = v + (speed * math.cos(heading - source) if speed else 0.0)
        total += 0.5 * rho * v_air * abs(v_air) * v * dt
    return total


def fit(items: Sequence[Stretch], mass: float, wind: tuple[float, float] = (0.0, 0.0),
        drags: Sequence[float] | None = None) -> tuple[float, float, float] | None:
    """(Crr, CdA, residual RMS in J) by least squares, or None if singular."""
    drags = list(drags) if drags is not None else [drag_sum(s, wind) for s in items]
    xs = [(mass * G * s.ds, d) for s, d in zip(items, drags)]
    ys = [s.energy - mass * G * s.dz - 0.5 * mass * s.dv2 for s in items]
    a11 = sum(x[0] * x[0] for x in xs)
    a12 = sum(x[0] * x[1] for x in xs)
    a22 = sum(x[1] * x[1] for x in xs)
    b1 = sum(x[0] * y for x, y in zip(xs, ys))
    b2 = sum(x[1] * y for x, y in zip(xs, ys))
    det = a11 * a22 - a12 * a12
    if abs(det) < 1e-12 * max(a11 * a22, 1e-300):
        return None
    crr = (b1 * a22 - b2 * a12) / det
    cda = (a11 * b2 - a12 * b1) / det
    rms = math.sqrt(sum((y - crr * x[0] - cda * x[1]) ** 2 for x, y in zip(xs, ys)) / len(ys))
    return crr, cda, rms


def percentile(values: Sequence[float], q: float) -> float:
    ordered = sorted(values)
    k = (len(ordered) - 1) * q
    lo, hi = math.floor(k), math.ceil(k)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo)


def bootstrap(items: Sequence[Stretch], mass: float, seed: int = 1) -> tuple[list[float], list[float]]:
    rng = random.Random(seed)
    drags = [drag_sum(s) for s in items]
    crrs, cdas = [], []
    for _ in range(BOOTSTRAP):
        pick = [rng.randrange(len(items)) for _ in items]
        result = fit([items[k] for k in pick], mass, drags=[drags[k] for k in pick])
        if result is not None:
            crrs.append(result[0])
            cdas.append(result[1])
    return crrs, cdas


def best_wind(items: Sequence[Stretch], mass: float) -> dict[str, float] | None:
    """The steady wind (0–8 m/s, every 15°) that best explains the ride, among physical fits."""
    still = fit(items, mass)
    best = None
    for tenths in range(0, 81, 5):
        speed = tenths / 10
        for step in range(0, 24 if speed else 1):
            source = math.radians(step * 15)
            result = fit(items, mass, (speed, source))
            if result is None or result[1] <= 0 or result[0] <= 0:
                continue
            if best is None or result[2] < best[2]:
                best = (speed, source, result[2])
    if best is None or still is None:
        return None
    return {"speed_m_s": best[0], "from_deg": round(math.degrees(best[1])) % 360,
            "improvement": round(1 - best[2] / still[2], 3) if still[2] else 0.0}


def wind_cda(items: Sequence[Stretch], mass: float, wind: dict[str, Any]) -> float | None:
    """CdA fitted in the given wind (speed_m_s, from_deg)."""
    result = fit(items, mass, (wind["speed_m_s"], math.radians(wind.get("from_deg", 0))))
    return result[1] if result else None


def both_ways_share(items: Sequence[Stretch], run: Path) -> float:
    """Share of usable distance on strokes this ride covered in both directions."""
    directions: dict[int, set[str]] = {}
    with (run / "segment_passes.csv").open(encoding="utf-8") as source:
        for row in csv.DictReader(source):
            directions.setdefault(int(row["stroke_id"]), set()).add(row["direction"])
    both = {s for s, d in directions.items() if {"f", "r"} <= d}
    total = sum(s.ds for s in items)
    covered = sum(s.ds for s in items if s.stroke_ids and s.stroke_ids <= both)
    return covered / total if total else 0.0


def garmin_wind(weather: dict[str, Any] | None) -> dict[str, Any] | None:
    """Wind from Garmin's weather report, in m/s. The report carries no units: they follow the
    Garmin account's unit setting, which is statute (temperatures in °F, wind in mph), so mph is
    assumed unless ``windSpeedUnit`` says otherwise; gusts likewise."""
    if not weather or weather.get("windSpeed") is None:
        return None
    unit = str(weather.get("windSpeedUnit") or "mph").lower()
    factor = {"mph": 0.44704, "m/s": 1.0, "mps": 1.0, "kph": 1 / 3.6, "km/h": 1 / 3.6, "kmh": 1 / 3.6}.get(unit, 0.44704)
    out = {"speed_m_s": round(float(weather["windSpeed"]) * factor, 1)}
    if weather.get("windDirection") is not None:
        out["from_deg"] = int(weather["windDirection"])
    if weather.get("windGust") is not None:
        out["gust_m_s"] = round(float(weather["windGust"]) * factor, 1)
    if weather.get("issueDate"):
        out["observed"] = weather["issueDate"]
    return out


def garmin_temperature_c(weather: dict[str, Any] | None) -> float | None:
    """The station's temperature in °C. Like the wind it follows the account's units: °F unless
    ``tempUnit`` says Celsius."""
    if not weather or weather.get("temp") is None:
        return None
    unit = str(weather.get("tempUnit") or "f").lower()
    value = float(weather["temp"])
    return round(value if unit.startswith("c") else (value - 32) / 1.8, 1)


def assess(run: Path, network: Network, profiles: Profiles, weather: dict[str, Any] | None) -> dict[str, Any] | None:
    """The calibration check for one run, or None if it is not a power ride."""
    manifest = json.loads((run / "manifest.json").read_text(encoding="utf-8"))
    records = ride_records(run, network, profiles)
    if not records or sum(r["p"] is not None for r in records) < MIN_POWER_SHARE * len(records):
        return None
    setup_path = run / "ride_setup.json"
    setup = json.loads(setup_path.read_text(encoding="utf-8")) if setup_path.exists() else {}
    mass = ((setup.get("setup") or {}).get("total_kg"))
    items, braking = stretches(records)
    result: dict[str, Any] = {
        "activity_id": manifest["activity_id"],
        "started": datetime.fromtimestamp(records[0]["t"], ZONE).strftime("%Y-%m-%d %H:%M"),
        "mass_kg": float(mass) if mass is not None else None,
        "stretches": len(items), "usable_km": round(sum(s.ds for s in items) / 1000, 1),
        "braking_steps": braking, "garmin_wind": garmin_wind(weather),
    }
    if len(items) < MIN_STRETCHES:
        return {**result, "candidate": False, "ready": False, "reasons": [f"only {len(items)} usable stretches"]}
    used_mass = float(mass) if mass is not None else NOMINAL_KG
    fitted = fit(items, used_mass)
    crrs, cdas = bootstrap(items, used_mass)
    if fitted is None or len(cdas) < BOOTSTRAP // 2:
        return {**result, "candidate": False, "ready": False,
                "reasons": ["CdA not pinned down (one steady speed: drag and rolling resistance inseparable)"]}
    crr, cda, _ = fitted
    rho = sum(sum(s.rho) for s in items) / sum(len(s.rho) for s in items)
    temps = [t for s in items for t in s.temps]
    speeds = [s.speed for s in items]
    result.update({
        "air": {"density_kg_m3": round(rho, 3),
                "temperature_c": round(sum(temps) / len(temps), 1) if temps else None,
                "garmin_temperature_c": garmin_temperature_c(weather)},
        "speed_mph_10_90": [round(percentile(speeds, 0.1) * MPH_PER_M_S, 1), round(percentile(speeds, 0.9) * MPH_PER_M_S, 1)],
        "crr": round(crr, 4), "crr_90": [round(percentile(crrs, 0.05), 4), round(percentile(crrs, 0.95), 4)],
        "cda": round(cda, 3), "cda_90": [round(percentile(cdas, 0.05), 3), round(percentile(cdas, 0.95), 3)],
        "resistance_n_at_12mph": round(crr * used_mass * G + 0.5 * rho * cda * REFERENCE_SPEED_M_S ** 2, 1),
        "ride_wind": best_wind(items, used_mass), "both_ways": round(both_ways_share(items, run), 2),
    })
    reasons = []
    width = result["cda_90"][1] - result["cda_90"][0]
    if width > MAX_CDA_RANGE:
        reasons.append(f"CdA not pinned down (90% range {width:.2f} m²; speeds "
                       f"{result['speed_mph_10_90'][0]}–{result['speed_mph_10_90'][1]} mph)")
    if not (CDA_LIMITS[0] <= cda <= CDA_LIMITS[1] and CRR_LIMITS[0] <= crr <= CRR_LIMITS[1]):
        reasons.append("fit not physical")
    garmin = result["garmin_wind"]
    calm = garmin is not None and garmin["speed_m_s"] <= MAX_WIND_M_S
    winds = {"still air": cda}
    ride_wind = result["ride_wind"]
    if ride_wind:
        winds["the ride's own wind"] = wind_cda(items, used_mass, ride_wind)
    if garmin and "from_deg" in garmin:
        winds["the station's wind"] = wind_cda(items, used_mass, garmin)
    result["cda_by_wind"] = {name: round(value, 3) for name, value in winds.items() if value is not None}
    spread = max(result["cda_by_wind"].values()) - min(result["cda_by_wind"].values())
    if not calm and result["both_ways"] < MIN_BOTH_WAYS:
        wind_text = f"{garmin['speed_m_s']} m/s at the station" if garmin else "no weather report"
        reasons.append(f"wind not ruled out ({wind_text}; {result['both_ways']:.0%} of the distance both ways)")
    elif result["both_ways"] < MIN_BOTH_WAYS and spread > MAX_WIND_CDA_SPREAD:
        low, high = min(result["cda_by_wind"].values()), max(result["cda_by_wind"].values())
        reasons.append(f"wind not ruled out (CdA {low:.2f}–{high:.2f} m² between "
                       f"{', '.join(result['cda_by_wind'])}; {result['both_ways']:.0%} of the distance both ways)")
    if mass is None:
        reasons.append("no total mass recorded for the ride (checked at 100 kg)")
    result["reasons"] = reasons
    result["candidate"] = not [r for r in reasons if not r.startswith("no total mass")]
    result["ready"] = result["candidate"] and mass is not None
    return result


def owner_runs(runs: Sequence[Path]) -> list[Path]:
    out = []
    for run in runs:
        activity = json.loads((run / "manifest.json").read_text(encoding="utf-8")).get("activity_id", "")
        if contrib.contributor_of(activity) == contrib.OWNER:
            out.append(run)
    return out


def build_page(network_path: Path, elevation_path: Path, runs: Sequence[Path], output_path: Path,
               weather_for: Callable[[str], dict[str, Any] | None]) -> dict[str, Any]:
    """Check every owner power ride and write the page. Returns the results."""
    network, profiles = Network(network_path), Profiles(elevation_path)
    try:
        rides = []
        for run in owner_runs(runs):
            activity = json.loads((run / "manifest.json").read_text(encoding="utf-8"))["activity_id"]
            checked = assess(run, network, profiles, weather_for(activity))
            if checked is not None:
                rides.append(checked)
    finally:
        network.close()
        profiles.close()
    rides.sort(key=lambda r: r["started"], reverse=True)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(render(rides), encoding="utf-8")
    return {"power_rides": len(rides), "candidates": [r["activity_id"] for r in rides if r.get("candidate")],
            "ready": [r["activity_id"] for r in rides if r.get("ready")]}


def render(rides: Sequence[dict[str, Any]]) -> str:
    def wind_text(w: dict[str, Any] | None, label: str) -> str:
        if not w:
            return f"{label}: none"
        mph = w["speed_m_s"] * MPH_PER_M_S
        text = f"{label}: {mph:.0f} mph"
        if "from_deg" in w:
            text += f" from {w['from_deg']}°"
        if w.get("gust_m_s"):
            text += f", gusts {w['gust_m_s'] * MPH_PER_M_S:.0f}"
        if "improvement" in w:
            text += f" (fits {w['improvement']:.0%} better than still air)"
        return text

    rows = []
    for r in rides:
        status = ("Calibration ride" if r.get("ready") else "Candidate: record the mass" if r.get("candidate")
                  else "Not a calibration ride")
        cls = "ready" if r.get("ready") else "candidate" if r.get("candidate") else "no"
        fitted = (f"Crr {r['crr']:.4f} ({r['crr_90'][0]:.4f}–{r['crr_90'][1]:.4f}), "
                  f"CdA {r['cda']:.2f} m² ({r['cda_90'][0]:.2f}–{r['cda_90'][1]:.2f}); "
                  f"{r['resistance_n_at_12mph']} N at 12 mph" if "crr" in r else "")
        other_winds = {k: v for k, v in (r.get("cda_by_wind") or {}).items() if k != "still air"}
        if other_winds:
            fitted += "; CdA " + ", ".join(f"{v:.2f} in {k}" for k, v in other_winds.items())
        detail = [f"{r['usable_km']} km usable in {r['stretches']} stretches",
                  f"speeds {r['speed_mph_10_90'][0]}–{r['speed_mph_10_90'][1]} mph" if "speed_mph_10_90" in r else "",
                  f"{r['both_ways']:.0%} of it both ways" if "both_ways" in r else "",
                  f"mass {r['mass_kg']:.1f} kg" if r["mass_kg"] is not None else "no mass recorded"]
        air = r.get("air")
        air_text = ""
        if air:
            air_text = f"air {air['density_kg_m3']:.3f} kg/m³"
            if air["temperature_c"] is not None:
                air_text += f" at {air['temperature_c']:.1f} °C (Edge"
                if air["garmin_temperature_c"] is not None:
                    air_text += f"; station {air['garmin_temperature_c']:.1f} °C"
                air_text += ")"
        rows.append(f"""<tr class="{cls}"><td><strong>{html.escape(r['started'])}</strong><br>
          <small>{html.escape(r['activity_id'])}</small></td>
          <td><span class="status">{status}</span><br><small>{html.escape('; '.join(r['reasons']) or 'all checks pass')}</small></td>
          <td>{html.escape(', '.join(d for d in detail if d))}<br><small>{html.escape(fitted)}</small></td>
          <td><small>{html.escape(wind_text(r['garmin_wind'], 'Garmin'))}<br>
          {html.escape(wind_text(r.get('ride_wind'), 'From the ride'))}</small></td>
          <td><small>{html.escape(air_text)}</small></td></tr>""")
    body = "\n".join(rows) or '<tr><td colspan="5">No power rides yet.</td></tr>'
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex"><title>randoSense: calibration rides (private)</title>
<style>
  body {{ margin: 0; font: 14px/1.45 system-ui, sans-serif; color: #1f1f1f; }}
  main {{ max-width: 1100px; margin: 0 auto; padding: 20px; }}
  h1 {{ font-size: 1.3rem; margin: 0 0 6px; }}
  p {{ color: #5c5c5c; max-width: 820px; }}
  table {{ border-collapse: collapse; width: 100%; margin-top: 12px; }}
  th, td {{ text-align: left; vertical-align: top; padding: 8px 12px 8px 0; border-bottom: 1px solid #e6e6e6; }}
  th {{ font-size: 0.8rem; color: #5c5c5c; font-weight: 600; }}
  small {{ color: #5c5c5c; }}
  .status {{ font-weight: 600; }}
  tr.ready .status {{ color: #2f9e6e; }} tr.candidate .status {{ color: #c77a1a; }} tr.no .status {{ color: #5c5c5c; }}
</style></head><body><main>
<h1>Calibration rides</h1>
<p>Most power rides fix only the total resistance at the speed ridden: rolling resistance and air drag rise
together at one speed. A calibration ride separates them: a wide spread of steady speeds, and light wind or the
same road ridden both ways. CdA counts as pinned down when its 90% range is {MAX_CDA_RANGE} m² or less; wind
counts as light at {MAX_WIND_M_S * MPH_PER_M_S:.0f} mph or less at Garmin's station, or as cancelled when
{MIN_BOTH_WAYS:.0%} of the distance is on roads ridden both ways. Air density comes from each record's road
elevation and the Edge's temperature once it has settled to the outside air.</p>
<table><thead><tr><th>Ride</th><th>Verdict</th><th>Data</th><th>Wind</th><th>Air</th></tr></thead>
<tbody>{body}</tbody></table>
</main></body></html>
"""
