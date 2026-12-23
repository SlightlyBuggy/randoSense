"""The roughness model behind the map: one equation, fitted and then solved per segment.

For each pass p (one ride crossing one segment in one direction):

    ln(measured RMS)  =  roughness[segment]                     what the map shows
                       + ln(motion ratio)                        known: where the sensor is mounted
                       + b · ln(speed / reference speed)         fitted
                       + c · (temperature − reference temp)      fitted, once rides allow it
                       + k · grade                               fitted, from roads ridden both ways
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
The effect is likely to depend on the bike (its drivetrain), so it is one coefficient for now and
should be checked again once rides come from another bike.

A future setup term (tires, pressure, load) is one more offset: known if measured, fitted if not.
This is the provisional stand-in for the gold model in ``docs/DESIGN.md``.

A pass is a dict with ``log_value`` (ln of the measured RMS in mg, as the sensor read it),
``log_speed`` (ln m/s), ``temperature_c`` (or None), ``motion_ratio`` (or None when unknown),
``weight`` (the share of the segment it covered), ``grade`` (or None when there is no elevation
profile), and ``stroke_id``/``segment_index``/``direction``/``activity_id``.
"""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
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


@dataclass(frozen=True)
class ConditionFit:
    """The fitted coefficients: b (speed) and c (temperature, or None when not fitted)."""

    speed_exponent: float
    method: str  # "within-segment", "pooled", or "none"
    pass_count: int
    group_count: int
    temperature_coef: float | None = None  # change in ln RMS per °C
    grade_coef: float | None = None  # change in ln RMS per unit grade (rise / run), as ridden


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


def known_offset(p: dict[str, Any]) -> float:
    """Terms measured on the bike: ln(motion ratio), or 0 when the ratio is unknown (the pass is
    then used as measured)."""
    ratio = p.get("motion_ratio")
    return math.log(ratio) if ratio else 0.0


# --- fitted terms -------------------------------------------------------------------------------


def condition_offset(p: dict[str, Any], fit: ConditionFit) -> float:
    """b · ln(speed / reference) + c · (temperature − reference) + k · grade, for the fitted
    coefficients (a pass without a grade gets no grade term)."""
    offset = fit.speed_exponent * (p["log_speed"] - math.log(REFERENCE_SPEED_M_S))
    if fit.temperature_coef is not None and p.get("temperature_c") is not None:
        offset += fit.temperature_coef * (p["temperature_c"] - REFERENCE_TEMPERATURE_C)
    if fit.grade_coef is not None and p.get("grade") is not None:
        offset += fit.grade_coef * clamped_grade(p["grade"])
    return offset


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


def fit_conditions(passes: Sequence[dict[str, Any]]) -> ConditionFit:
    """Estimate b (and c, when ``temperature_usable``) from the passes, then k (``fit_grade``)."""
    fit = fit_speed_temperature(passes)
    return replace(fit, grade_coef=fit_grade(passes, fit))


def fit_grade(passes: Sequence[dict[str, Any]], fit: ConditionFit) -> float | None:
    """k, from segments ridden both ways: the difference between the two directions' values
    (each the weighted mean of its passes with b and c taken out) against the difference in their
    grades, one line through the origin over all such segments, each weighted by its passes
    (1 / (1/n_forward + 1/n_reverse)). A road's two sides can differ for their own reasons (a
    root on one side), but over many roads those differences average out while the grade's does
    not. None with fewer than MIN_GRADE_SEGMENTS such segments."""
    base = replace(fit, grade_coef=None)
    sides: dict[tuple[int, int, str], list[dict[str, Any]]] = defaultdict(list)
    for p in passes:
        if p.get("grade") is not None and p.get("direction") in ("f", "r"):
            sides[(p["stroke_id"], p["segment_index"], p["direction"])].append(p)
    xx = xy = 0.0
    count = 0
    for (stroke, index, direction), forward in sides.items():
        reverse = sides.get((stroke, index, "r"))
        if direction != "f" or not reverse:
            continue

        def side(group: Sequence[dict[str, Any]]) -> float:
            return weighted_mean([pass_roughness_log(p, base) for p in group], [p.get("weight", 1.0) for p in group])

        x = clamped_grade(reverse[0]["grade"]) - clamped_grade(forward[0]["grade"])
        y = side(reverse) - side(forward)
        w = 1.0 / (1.0 / len(forward) + 1.0 / len(reverse))
        xx += w * x * x
        xy += w * x * y
        count += 1
    if count < MIN_GRADE_SEGMENTS or xx <= 1e-12:
        return None
    return xy / xx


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

    def result(coefs: list[float], method: str, pass_count: int, group_count: int) -> ConditionFit:
        coef = coefs[1] if use_temperature else None
        return ConditionFit(coefs[0], method, pass_count, group_count, coef)

    segments: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for p in passes:
        segments[segment_key(p)].append(p)
    repeated = [group for group in segments.values() if len(group) >= 2]
    if len(repeated) >= MIN_WITHIN_GROUPS:
        rows = [row for group in repeated for row in within_segment_deviations(group, use_temperature)]
        coefs = _least_squares(rows)
        if coefs is not None:
            return result(coefs, "within-segment", len(rows), len(repeated))
    if len(passes) >= 2:
        coefs = _least_squares(within_segment_deviations(passes, use_temperature))
        if coefs is not None:
            return result(coefs, "pooled", len(passes), 0)
    return ConditionFit(0.0, "none", len(passes), 0)


def segment_key(p: dict[str, Any]) -> str:
    """The group passes are compared within: one segment in one direction (its segment ID)."""
    return p.get("segment_id") or f'{p["stroke_id"]}:{p["segment_index"]}:{p.get("direction", "")}'


def within_segment_deviations(group: Sequence[dict[str, Any]], use_temperature: bool):
    """Each pass's difference from its group's weighted average, as (x, y, weight) rows.

    Within one segment the roughness term is the same for every pass, so subtracting the
    average cancels it: what is left says how much faster (or warmer) this pass was than the
    others there, and how much higher it read. The response has the known offsets removed.
    Given all passes at once (the pooled fallback), it only removes the overall mean.
    """

    def xs(p: dict[str, Any]) -> list[float]:
        return [p["log_speed"], p["temperature_c"]] if use_temperature else [p["log_speed"]]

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
