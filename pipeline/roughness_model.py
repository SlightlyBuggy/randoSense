"""The roughness model behind the map: one equation, fitted and then solved per segment.

For each pass p (one ride crossing one segment in one direction):

    ln(measured RMS)  =  roughness[segment]                     what the map shows
                       + ln(motion ratio)                        known: where the sensor is mounted
                       + b · ln(speed / reference speed)         fitted
                       + c · (temperature − reference temp)      fitted, once rides allow it
                       + k[setup] · grade                        fitted, from roads ridden both ways
                       + d · ln(pressure / reference pressure)   fitted, once rides allow it
                       + u[setup]                                fitted, 0 for the reference setup
                       + noise

Terms we know (``known_offset``) are measured on the bike, not fitted. Terms we fit
(``condition_offset``) share one coefficient across all passes; ``fit_conditions`` estimates
them by comparing passes over the same segment, which cancels the segment's roughness so it never
has to be estimated alongside them. With the coefficients known, ``segment_roughness`` solves the
equation for each segment: the measured value minus every offset, combined over the segment's
passes with a coverage-weighted median, which shrugs off the odd pothole or bad map match that
would pull a mean.

The grade term is for effort, not the road: climbing takes more power, and harder pedalling reads
higher on the same road (more chain tension through the drivetrain), so without it every climb
reads rougher than the road it is on. ``grade`` is the segment's rise over run in the direction
ridden, from the elevation profiles. It is constant on a segment, so passes compared within one
segment cannot show it; ``fit_grade`` fits k from roads ridden both ways instead, after b and c.
The effect depends on the bike (its drivetrain, which wheel it drives), so each setup with
MIN_GRADE_SEGMENTS of its own roads ridden both ways gets its own k (``grade_coefs``); the others
use the shared k, fitted over every setup's roads. A road's two directions are compared only
within one setup, so a setup's factor can never pass for grade.

Tires: ``pressure`` is the tire pressure on the sensor's axle, from the ride's setup. Like
temperature it enters the fit only once rides allow (``pressure_usable``: enough rides at each of
two pressures, alternated in time), and d is fitted within segments with b and c. ``setup`` is the
hardware between road and sensor (``setup_key``: bike, sensor mount, wheel and tire on that axle,
not their pressure or the load). Passes are compared only within one setup, so a second bike
riding the same roads at other speeds cannot pass for a speed effect. Each other setup's factor u
is then the median difference between its passes and the reference setup's values over the
segments both have ridden (``fit_setup_factors``); the reference is the setup with the most passes,
and the map shows roughness as that setup reads it at the reference pressure. A setup with too few
shared segments (a contributor riding elsewhere) has no factor yet and is used as measured, as
every setup was before (``uncalibrated``). One d is shared by every setup, though only setups
ridden at several pressures inform it.
This is the provisional stand-in for the gold model in ``docs/DESIGN.md``.

A pass is a dict with ``log_value`` (ln of the measured RMS in mg, as the sensor read it),
``log_speed`` (ln m/s), ``temperature_c`` (or None), ``motion_ratio`` (or None when unknown),
``weight`` (the share of the segment it covered), ``grade`` (or None when there is no elevation
profile), ``pressure_psi`` and ``setup_key`` (or None when not known), and
``stroke_id``/``segment_index``/``direction``/``activity_id``.
"""

from __future__ import annotations

import json
import math
import statistics
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

# DESIGN.md's reference conditions for normalized roughness: 15 mph and 20 °C.
REFERENCE_SPEED_M_S = 6.7056
REFERENCE_TEMPERATURE_C = 20.0
# The coefficients are fitted within segments ridden more than once in the same direction when
# there are at least this many; otherwise they fall back to a pooled fit across all passes.
MIN_WITHIN_GROUPS = 10
# Temperature (the Edge's reading) enters the fit only once the passes come from enough rides
# over a wide enough range. With fewer, a temperature term would just absorb whatever else
# differed between the days.
MIN_TEMPERATURE_ACTIVITIES = 3
MIN_TEMPERATURE_SPAN_C = 8.0
# The Edge starts a ride at the temperature it was kept at (a shed, a car) and takes several
# minutes to reach the outside air. Its reading counts as settled from the first moment it stays
# within TEMPERATURE_SETTLE_RANGE_C for the next TEMPERATURE_SETTLE_WINDOW_S (it reports whole
# degrees, so 1 °C is one step), and from TEMPERATURE_SETTLE_MAX_S at the latest. On the rides
# through Dec 22 it settled within 10 minutes, to within 1 °C of its reading half an hour in.
TEMPERATURE_SETTLE_WINDOW_S = 900
TEMPERATURE_SETTLE_RANGE_C = 1.0
TEMPERATURE_SETTLE_MAX_S = 1800
# The grade term enters the model once this many segments have been ridden both ways with a known
# grade. Grades beyond MAX_GRADE count as MAX_GRADE: on steep descents power cannot drop below
# coasting, and steep climbs are too few to fit a straight line that far out.
MIN_GRADE_SEGMENTS = 50
MAX_GRADE = 0.06
# Tire pressure on the sensor's axle enters the fit once at least MIN_PRESSURE_LEVELS pressures
# have MIN_RIDES_PER_PRESSURE rides each, with the pressure changed at least MIN_PRESSURE_SWITCHES
# times from one ride to the next among them (so a slow drift over the weeks can't pass for it).
# The model page checks the same rule and how clearly the rides show the effect.
REFERENCE_PRESSURE_PSI = 60.0
MIN_PRESSURE_LEVELS = 2
MIN_RIDES_PER_PRESSURE = 3
MIN_PRESSURE_SWITCHES = 2
# A setup other than the reference gets its factor from at least this many segments (in the same
# direction) that the reference setup has ridden too.
MIN_SETUP_SEGMENTS = 20


@dataclass(frozen=True)
class ConditionFit:
    """The fitted coefficients: b (speed) and c (temperature, or None when not fitted)."""

    speed_exponent: float
    method: str  # "within-segment", "pooled", or "none"
    pass_count: int
    group_count: int
    temperature_coef: float | None = None  # change in ln RMS per °C
    grade_coef: float | None = None  # change in ln RMS per unit grade (rise / run), as ridden
    grade_coefs: dict[str | None, float] = field(default_factory=dict)  # k per setup with enough roads
    pressure_coef: float | None = None  # change in ln RMS per ln psi
    reference_setup: str | None = None
    setup_factors: dict[str | None, float] = field(default_factory=dict)  # ln factor per other setup


# --- known terms --------------------------------------------------------------------------------


def motion_ratio(ride_setup: dict[str, Any] | None) -> float | None:
    """The share of the axle's vertical travel the ride's sensor sees, from its ride_setup.json
    (``setup.resolve_setup`` derives it from the mount position), or None when not known."""
    if not ride_setup or ride_setup.get("status") != "resolved":
        return None
    for sensor in (ride_setup.get("setup") or {}).get("sensors") or ():
        if sensor.get("sensor") == ride_setup.get("sensor"):
            ratio = sensor.get("wheel_motion_ratio")
            return float(ratio) if ratio else None
    return None


def axle_pressure(ride_setup: dict[str, Any] | None) -> float | None:
    """Pressure of the tire on the axle the ride's sensor was mounted on (psi), if recorded (one
    value: two tires on the axle at different pressures count as unknown)."""
    if not ride_setup or ride_setup.get("status") not in ("resolved", "held") or not ride_setup.get("setup"):
        return None
    resolved = ride_setup["setup"]
    axle = next((s.get("axle") for s in resolved.get("sensors") or () if s.get("sensor") == ride_setup.get("sensor")), None)
    if not axle:
        return None
    pressures = [float(w["tire"]["pressure_psi"]) for w in resolved.get("wheels") or ()
                 if (w.get("position") or "").startswith(axle) and (w.get("tire") or {}).get("pressure_psi") is not None]
    return pressures[0] if pressures and len(set(pressures)) == 1 else None


SENSOR_HARDWARE = ("axle", "mount_location", "mount_method", "attached_to", "axle_offset_mm", "sprung")
TIRE_HARDWARE = ("name", "model", "nominal_width_mm", "measured_width_mm", "casing")


def setup_key(ride_setup: dict[str, Any] | None) -> str | None:
    """The hardware between the road and the ride's sensor, as a compact string: the bike, the
    sensor's mount, and each wheel on its axle with its tire and suspension. Pressure and load are
    left out (pressure is its own term), as are the sensor's name and firmware. None when the
    ride's setup is not known."""
    if not ride_setup or ride_setup.get("status") not in ("resolved", "held") or not ride_setup.get("setup"):
        return None
    resolved = ride_setup["setup"]
    sensor = next((s for s in resolved.get("sensors") or () if s.get("sensor") == ride_setup.get("sensor")), None)
    if sensor is None:
        return None
    axle = sensor.get("axle") or ""
    wheels = sorted(
        ({"position": w.get("position"), "wheel": w.get("wheel"), "etrto": w.get("etrto_bead_seat_mm"),
          "rim": w.get("rim_internal_mm"), "suspension": w.get("suspension"),
          "tire": {k: (w.get("tire") or {}).get(k) for k in TIRE_HARDWARE}}
         for w in resolved.get("wheels") or () if (w.get("position") or "").startswith(axle)),
        key=lambda w: str(w["position"]))
    hardware = {"bike": resolved.get("bike") or ride_setup.get("bike"),
                "sensor": {k: sensor.get(k) for k in SENSOR_HARDWARE}, "wheels": wheels}
    return json.dumps(hardware, sort_keys=True, separators=(",", ":"))


def known_offset(p: dict[str, Any]) -> float:
    """Terms measured on the bike: ln(motion ratio), or 0 when the ratio is unknown (the pass is
    then used as measured)."""
    ratio = p.get("motion_ratio")
    return math.log(ratio) if ratio else 0.0


# --- fitted terms -------------------------------------------------------------------------------


def condition_offset(p: dict[str, Any], fit: ConditionFit) -> float:
    """b · ln(speed / reference) + c · (temperature − reference) + k · grade + d · ln(pressure /
    reference) + u[setup], for the fitted coefficients (a pass without a grade or pressure gets no
    such term)."""
    offset = fit.speed_exponent * (p["log_speed"] - math.log(REFERENCE_SPEED_M_S))
    if fit.pressure_coef is not None and p.get("pressure_psi"):
        offset += fit.pressure_coef * math.log(p["pressure_psi"] / REFERENCE_PRESSURE_PSI)
    offset += fit.setup_factors.get(p.get("setup_key"), 0.0)
    if fit.temperature_coef is not None and p.get("temperature_c") is not None:
        offset += fit.temperature_coef * (p["temperature_c"] - REFERENCE_TEMPERATURE_C)
    k = grade_coef_for(p.get("setup_key"), fit)
    if k is not None and p.get("grade") is not None:
        offset += k * clamped_grade(p["grade"])
    return offset


def grade_coef_for(setup: str | None, fit: ConditionFit) -> float | None:
    """The setup's own k when it has one, else the shared k."""
    return fit.grade_coefs.get(setup, fit.grade_coef)


def clamped_grade(grade: float) -> float:
    return max(-MAX_GRADE, min(MAX_GRADE, grade))


def settle_point(readings: Sequence[tuple[float, float]]) -> tuple[float, float | None]:
    """When a ride's temperature readings ((seconds, °C), in time order) settle, and the settled
    value (their median over the settling window). Passes that start earlier get that value in
    place of their own. A ride that never settles settles at TEMPERATURE_SETTLE_MAX_S, with the
    median of the window after it; one too short to tell settles never (infinity, no value)."""
    if not readings:
        return math.inf, None
    t0, end = readings[0][0], readings[-1][0]
    for i, (t, _) in enumerate(readings):
        if t - t0 > TEMPERATURE_SETTLE_MAX_S or end < t + TEMPERATURE_SETTLE_WINDOW_S:
            break
        window = [v for when, v in readings[i:] if when <= t + TEMPERATURE_SETTLE_WINDOW_S]
        if max(window) - min(window) <= TEMPERATURE_SETTLE_RANGE_C:
            return t, statistics.median(window)
    cap = t0 + TEMPERATURE_SETTLE_MAX_S
    after = [v for when, v in readings if cap <= when <= cap + TEMPERATURE_SETTLE_WINDOW_S]
    return (cap, statistics.median(after)) if after else (math.inf, None)


def has_settled_temperature(p: dict[str, Any]) -> bool:
    """Whether a pass's temperature can take part in the temperature fit: it has one, and it was
    read after the Edge had settled (passes before that carry the settled value, for the
    correction only)."""
    return p.get("temperature_c") is not None and p.get("temperature_settled", True)


def temperature_usable(passes: Sequence[dict[str, Any]]) -> bool:
    with_temperature = [p for p in passes if has_settled_temperature(p)]
    if len({p["activity_id"] for p in with_temperature}) < MIN_TEMPERATURE_ACTIVITIES:
        return False
    temperatures = [p["temperature_c"] for p in with_temperature]
    return max(temperatures) - min(temperatures) >= MIN_TEMPERATURE_SPAN_C


def uncalibrated(p: dict[str, Any], fit: ConditionFit) -> bool:
    """Whether a pass's setup has no factor yet (too few roads shared with the reference setup), so
    it is used as measured, scaled only by its motion ratio."""
    return p.get("setup_key") != fit.reference_setup and p.get("setup_key") not in fit.setup_factors


def pressure_usable(passes: Sequence[dict[str, Any]]) -> bool:
    """The pressure rule (see MIN_PRESSURE_LEVELS): enough rides at each of two pressures, with
    the pressure changed from ride to ride often enough among them."""
    rides_at: dict[float, set[str]] = defaultdict(set)
    starts: dict[str, str] = {}
    for p in passes:
        if p.get("pressure_psi"):
            rides_at[p["pressure_psi"]].add(p["activity_id"])
            t = str(p.get("start_timestamp") or "")
            starts[p["activity_id"]] = min(starts.get(p["activity_id"], t), t)
    levels = {psi for psi, rides in rides_at.items() if len(rides) >= MIN_RIDES_PER_PRESSURE}
    if len(levels) < MIN_PRESSURE_LEVELS:
        return False
    psi_of = {a: psi for psi, rides in rides_at.items() for a in rides}
    order = [psi_of[a] for a in sorted(starts, key=lambda a: (starts[a], a)) if psi_of[a] in levels]
    return sum(1 for a, b in zip(order, order[1:]) if a != b) >= MIN_PRESSURE_SWITCHES


def reference_setup(passes: Sequence[dict[str, Any]]) -> str | None:
    """The setup with the most passes (ties: the first in sorted order, None last)."""
    counts: dict[str | None, int] = defaultdict(int)
    for p in passes:
        counts[p.get("setup_key")] += 1
    if not counts:
        return None
    return max(sorted(counts, key=lambda k: (k is None, k or "")), key=lambda k: counts[k])


def fit_setup_factors(passes: Sequence[dict[str, Any]], fit: ConditionFit) -> dict[str | None, float]:
    """Each other setup's u: the weighted median, over its passes on segments the reference setup
    has ridden in the same direction, of the pass's estimate (with b, c and d taken out) minus the
    reference setup's value there. The same segment and direction means the same grade, so k is
    not needed. Setups with fewer than MIN_SETUP_SEGMENTS such segments get none."""
    reference = fit.reference_setup
    base = replace(fit, setup_factors={}, grade_coef=None, grade_coefs={})
    by_segment: dict[str, list[dict[str, Any]]] = defaultdict(list)
    others: dict[str | None, list[dict[str, Any]]] = defaultdict(list)
    for p in passes:
        if p.get("setup_key") == reference:
            by_segment[segment_key(p)].append(p)
        else:
            others[p.get("setup_key")].append(p)
    reference_value = {key: math.log(segment_roughness(group, base)) for key, group in by_segment.items()}
    factors = {}
    for setup, group in others.items():
        shared = [p for p in group if segment_key(p) in reference_value]
        if len({segment_key(p) for p in shared}) < MIN_SETUP_SEGMENTS:
            continue
        factors[setup] = weighted_median(
            (pass_roughness_log(p, base) - reference_value[segment_key(p)], p.get("weight", 1.0)) for p in shared)
    return factors


def fit_conditions(passes: Sequence[dict[str, Any]]) -> ConditionFit:
    """Estimate b (and c and d, when usable) from the passes, then each setup's factor, then k
    (``fit_grade``)."""
    fit = fit_speed_temperature(passes)
    fit = replace(fit, reference_setup=reference_setup(passes))
    fit = replace(fit, setup_factors=fit_setup_factors(passes, fit))
    shared, per_setup = fit_grade(passes, fit)
    return replace(fit, grade_coef=shared, grade_coefs=per_setup)


def fit_grade(passes: Sequence[dict[str, Any]], fit: ConditionFit) -> tuple[float | None, dict[str | None, float]]:
    """k, from segments one setup has ridden both ways: the difference between the two
    directions' values (each the weighted mean of that setup's passes with b, c and d taken out)
    against the difference in their grades, one line through the origin, each road weighted by
    its passes (1 / (1/n_forward + 1/n_reverse)). A road's two sides can differ for their own
    reasons (a root on one side), but over many roads those differences average out while the
    grade's does not. Returns the shared k over every setup's roads (None with fewer than
    MIN_GRADE_SEGMENTS) and each setup's own k, for the setups with that many roads themselves."""
    base = replace(fit, grade_coef=None, grade_coefs={})
    sides: dict[tuple[str | None, int, int, str], list[dict[str, Any]]] = defaultdict(list)
    for p in passes:
        if p.get("grade") is not None and p.get("direction") in ("f", "r"):
            sides[(p.get("setup_key"), p["stroke_id"], p["segment_index"], p["direction"])].append(p)

    def side(group: Sequence[dict[str, Any]]) -> float:
        return weighted_mean([pass_roughness_log(p, base) for p in group], [p.get("weight", 1.0) for p in group])

    sums: dict[str | None, list[float]] = defaultdict(lambda: [0.0, 0.0, 0])  # xx, xy, roads
    for (setup, stroke, index, direction), forward in sides.items():
        reverse = sides.get((setup, stroke, index, "r"))
        if direction != "f" or not reverse:
            continue
        x = clamped_grade(reverse[0]["grade"]) - clamped_grade(forward[0]["grade"])
        y = side(reverse) - side(forward)
        w = 1.0 / (1.0 / len(forward) + 1.0 / len(reverse))
        totals = sums[setup]
        totals[0] += w * x * x
        totals[1] += w * x * y
        totals[2] += 1

    def slope(xx: float, xy: float, count: float) -> float | None:
        return xy / xx if count >= MIN_GRADE_SEGMENTS and xx > 1e-12 else None

    shared = slope(*(sum(t[i] for t in sums.values()) for i in range(3)))
    per_setup = {setup: k for setup, t in sums.items() if (k := slope(*t)) is not None}
    if len(sums) <= 1:
        per_setup = {}  # one setup: its k is the shared one
    return shared, per_setup


def fit_speed_temperature(passes: Sequence[dict[str, Any]]) -> ConditionFit:
    """Estimate b (and c, when ``temperature_usable``) from the passes.

    Passes are compared within one segment in one direction (``segment_key``): comparing passes
    at the same place keeps rough roads that happen to be ridden slowly from biasing b. The two
    directions of a road are kept apart: each is ridden on its own side, which can be rougher or
    smoother than the other (roots or potholes on one side of a trail), and on a hill they are
    ridden at very different speeds for reasons beyond speed (the climb reads higher than its
    speed explains), which would otherwise flatten b. With too few repeated segments, it falls
    back to one pooled regression. When temperature is fitted, only passes with a settled
    temperature take part (``has_settled_temperature``).
    """
    use_temperature = temperature_usable(passes)
    if use_temperature:
        passes = [p for p in passes if has_settled_temperature(p)]
    use_pressure = pressure_usable(passes)
    if use_pressure:
        passes = [p for p in passes if p.get("pressure_psi")]

    def result(coefs: list[float], method: str, pass_count: int, group_count: int) -> ConditionFit:
        coef = coefs[1] if use_temperature else None
        return ConditionFit(coefs[0], method, pass_count, group_count, coef,
                            pressure_coef=coefs[-1] if use_pressure else None)

    segments: dict[tuple[str, str | None], list[dict[str, Any]]] = defaultdict(list)
    for p in passes:
        segments[fit_group(p)].append(p)
    repeated = [group for group in segments.values() if len(group) >= 2]
    if len(repeated) >= MIN_WITHIN_GROUPS:
        rows = [row for group in repeated for row in within_segment_deviations(group, use_temperature, use_pressure)]
        coefs = _least_squares(rows)
        if coefs is not None:
            return result(coefs, "within-segment", len(rows), len(repeated))
    if len(passes) >= 2:
        coefs = _least_squares(within_segment_deviations(passes, use_temperature, use_pressure))
        if coefs is not None:
            return result(coefs, "pooled", len(passes), 0)
    return ConditionFit(0.0, "none", len(passes), 0)


def segment_key(p: dict[str, Any]) -> str:
    """The group passes are compared within: one segment in one direction (its segment ID)."""
    return p.get("segment_id") or f'{p["stroke_id"]}:{p["segment_index"]}:{p.get("direction", "")}'


def fit_group(p: dict[str, Any]) -> tuple[str, str | None]:
    """The group b, c and d are fitted within: one segment in one direction, one setup."""
    return segment_key(p), p.get("setup_key")


def within_segment_deviations(group: Sequence[dict[str, Any]], use_temperature: bool, use_pressure: bool = False):
    """Each pass's difference from its group's weighted average, as (x, y, weight) rows.

    Within one segment the roughness term is the same for every pass, so subtracting the
    average cancels it: what is left says how much faster (or warmer) this pass was than the
    others there, and how much higher it read. The response has the known offsets removed.
    Given all passes at once (the pooled fallback), it only removes the overall mean.
    """

    def xs(p: dict[str, Any]) -> list[float]:
        columns = [p["log_speed"], p["temperature_c"]] if use_temperature else [p["log_speed"]]
        return columns + [math.log(p["pressure_psi"])] if use_pressure else columns  # pressure last

    def y(p: dict[str, Any]) -> float:
        return p["log_value"] - known_offset(p)

    weights = [p.get("weight", 1.0) for p in group]
    x_means = [weighted_mean(column, weights) for column in zip(*(xs(p) for p in group))]
    y_mean = weighted_mean([y(p) for p in group], weights)
    return [
        ([v - m for v, m in zip(xs(p), x_means)], y(p) - y_mean, p.get("weight", 1.0)) for p in group
    ]


def _least_squares(rows: Sequence[tuple[Sequence[float], float, float]]) -> list[float] | None:
    """Weighted coefficients of y on already-centred x columns (no intercept), or None if
    singular. Rows are (x, y, weight)."""
    k = len(rows[0][0])
    xtx = [[sum(w * x[i] * x[j] for x, _, w in rows) for j in range(k)] for i in range(k)]
    xty = [sum(w * x[i] * y for x, y, w in rows) for i in range(k)]
    # Gauss-Jordan elimination with partial pivoting; k is small (speed, temperature, pressure).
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


# --- solving for each segment -------------------------------------------------------------------


def pass_roughness_log(p: dict[str, Any], fit: ConditionFit) -> float:
    """One pass's estimate of its segment's ln roughness: the equation solved for that term."""
    return p["log_value"] - known_offset(p) - condition_offset(p, fit)


def segment_roughness(passes: Sequence[dict[str, Any]], fit: ConditionFit) -> float:
    """A segment's roughness in mg at the axle and reference conditions."""
    return math.exp(weighted_median((pass_roughness_log(p, fit), p.get("weight", 1.0)) for p in passes))


# --- weighted statistics ------------------------------------------------------------------------


def weighted_mean(values: Sequence[float], weights: Sequence[float]) -> float:
    return sum(v * w for v, w in zip(values, weights)) / sum(weights)


def weighted_median(pairs: Iterable[tuple[float, float]]) -> float:
    """Median of (value, weight) pairs; with equal weights, the ordinary median."""
    items = sorted(pairs)
    half = sum(w for _, w in items) / 2
    cumulative = 0.0
    for i, (value, weight) in enumerate(items):
        cumulative += weight
        if math.isclose(cumulative, half, rel_tol=1e-9, abs_tol=1e-12) and i + 1 < len(items):
            return (value + items[i + 1][0]) / 2
        if cumulative > half:
            return value
    return items[-1][0]
