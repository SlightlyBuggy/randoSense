"""The roughness model's per-setup terms: the pressure coefficient, the setup factor and the grade term."""

from __future__ import annotations

import math
import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pipeline import roughness_model as rm  # noqa: E402

B, D = 1.0, 0.3


def ride_passes(activity: str, day: int, psi: float, setup: str, factor: float, segments: range,
                speed_of=lambda i, day: 5.0 + 0.3 * ((i + day) % 5), noise: float = 0.0, rng=None) -> list[dict]:
    """One ride over the given segments of a test road, reading roughness · speed^B · psi^D ·
    factor (a setup's own factor)."""
    out = []
    for i in segments:
        speed = speed_of(i, day)
        roughness = 600 + 40 * (i % 7)
        value = roughness * speed ** B * (psi / rm.REFERENCE_PRESSURE_PSI) ** D * factor
        if rng is not None:
            value *= math.exp(rng.gauss(0, noise))
        out.append({"activity_id": activity, "segment_id": f"10:{i}:f", "stroke_id": 10, "segment_index": i,
                    "direction": "f", "start_timestamp": f"2026-12-{10 + day:02d}T15:00:00Z",
                    "log_speed": math.log(speed), "log_value": math.log(value), "temperature_c": None,
                    "pressure_psi": psi, "setup_key": setup})
    return out


def alternating_rides(setup: str = "dumont", factor: float = 1.0, count: int = 6) -> list[dict]:
    passes = []
    for day in range(count):
        passes += ride_passes(f"{setup}{day}", day, (50.0, 60.0)[day % 2], setup, factor, range(40))
    return passes


class PressureTermTests(unittest.TestCase):
    def test_pressure_is_fitted_once_rides_alternate_between_pressures(self) -> None:
        fit = rm.fit_conditions(alternating_rides())
        self.assertAlmostEqual(fit.pressure_coef, D, places=6)
        self.assertAlmostEqual(fit.speed_exponent, B, places=6)

    def test_not_fitted_without_enough_rides_or_changes(self) -> None:
        self.assertIsNone(rm.fit_conditions(alternating_rides(count=4)).pressure_coef)  # 2 rides at each
        passes = []
        for day, psi in enumerate((50, 50, 50, 60, 60, 60)):  # changed once: a drift could pass for it
            passes += ride_passes(f"r{day}", day, psi, "dumont", 1.0, range(40))
        self.assertFalse(rm.pressure_usable(passes))
        self.assertIsNone(rm.fit_conditions(passes).pressure_coef)

    def test_the_pressure_term_normalizes_to_the_reference_pressure(self) -> None:
        passes = alternating_rides()
        fit = rm.fit_conditions(passes)
        at_50 = next(p for p in passes if p["pressure_psi"] == 50.0 and p["segment_index"] == 3)
        at_60 = next(p for p in passes if p["pressure_psi"] == 60.0 and p["segment_index"] == 3)
        self.assertAlmostEqual(rm.pass_roughness_log(at_50, fit), rm.pass_roughness_log(at_60, fit), places=6)


def two_way_rides(setup: str, factor: float, k: float, roads: int, activity: str) -> list[dict]:
    """Rides over roads ridden both ways, climbing one way, reading roughness · speed^B ·
    exp(k · grade) · factor, at two speeds per direction."""
    out = []
    for i in range(roads):
        grade = 0.005 * (1 + i % 8)
        for direction, g in (("f", grade), ("r", -grade)):
            for n, speed in enumerate((4.0, 5.0) if g > 0 else (7.0, 8.0)):
                value = (600 + 40 * (i % 7)) * speed ** B * math.exp(k * g) * factor
                out.append({"activity_id": f"{activity}{n}", "segment_id": f"20:{i}:{direction}", "stroke_id": 20,
                            "segment_index": i, "direction": direction, "grade": g,
                            "start_timestamp": f"2026-12-1{n}T15:00:00Z", "log_speed": math.log(speed),
                            "log_value": math.log(value), "temperature_c": None, "pressure_psi": None,
                            "setup_key": setup})
    return out


class GradeTermTests(unittest.TestCase):
    def test_each_setup_with_enough_roads_gets_its_own_grade_term(self) -> None:
        passes = two_way_rides("dumont", 1.0, 3.8, 64, "d") + two_way_rides("cruz", 0.7, 2.5, 60, "q")
        fit = rm.fit_conditions(passes)
        self.assertAlmostEqual(fit.grade_coefs["dumont"], 3.8, places=6)
        self.assertAlmostEqual(fit.grade_coefs["cruz"], 2.5, places=6)
        self.assertTrue(2.5 < fit.grade_coef < 3.8)  # the shared one lies between
        self.assertAlmostEqual(math.exp(fit.setup_factors["cruz"]), 0.7, places=6)
        # Corrected, each setup's climbing side reads like its descending side.
        for setup in ("dumont", "cruz"):
            up, down = (next(p for p in passes if p["setup_key"] == setup and p["segment_index"] == 3
                             and p["direction"] == d) for d in ("f", "r"))
            self.assertAlmostEqual(rm.pass_roughness_log(up, fit), rm.pass_roughness_log(down, fit), places=6)

    def test_a_setup_with_few_roads_uses_the_shared_grade_term(self) -> None:
        passes = two_way_rides("dumont", 1.0, 3.8, 64, "d") + two_way_rides("cruz", 0.7, 2.5, 30, "q")
        fit = rm.fit_conditions(passes)
        self.assertNotIn("cruz", fit.grade_coefs)
        self.assertIsNotNone(fit.grade_coef)
        self.assertEqual(rm.grade_coef_for("cruz", fit), fit.grade_coef)

    def test_one_setup_has_only_the_shared_term(self) -> None:
        fit = rm.fit_conditions(two_way_rides("dumont", 1.0, 3.8, 64, "d"))
        self.assertAlmostEqual(fit.grade_coef, 3.8, places=6)
        self.assertEqual(fit.grade_coefs, {})

    def test_roads_are_never_paired_across_setups(self) -> None:
        # Each setup rides each road one way only: nothing shows the grade within a setup.
        passes = [p for p in two_way_rides("dumont", 1.0, 3.8, 64, "d") if p["direction"] == "f"]
        passes += [p for p in two_way_rides("cruz", 0.7, 2.5, 64, "q") if p["direction"] == "r"]
        self.assertIsNone(rm.fit_conditions(passes).grade_coef)


class SetupFactorTests(unittest.TestCase):
    def test_a_second_setup_gets_its_factor_from_shared_roads(self) -> None:
        # The second bike reads 0.8 of the first, rides faster, and is always at 35 psi.
        second = ride_passes("q1", 9, 35.0, "cruz", 0.8, range(30), speed_of=lambda i, day: 7.0)
        fit = rm.fit_conditions(alternating_rides() + second)
        self.assertEqual(fit.reference_setup, "dumont")
        self.assertAlmostEqual(math.exp(fit.setup_factors["cruz"]), 0.8, places=6)
        # Compared only within one setup, its faster passes say nothing about speed.
        self.assertAlmostEqual(fit.speed_exponent, B, places=6)
        p = second[5]
        reference = next(r for r in alternating_rides() if r["segment_index"] == 5)
        self.assertAlmostEqual(rm.pass_roughness_log(p, fit), rm.pass_roughness_log(reference, fit), places=6)

    def test_mixing_setups_in_one_group_would_have_biased_speed(self) -> None:
        # The same passes with no setup known: the second bike's lower, faster readings pull b down.
        second = ride_passes("q1", 9, 35.0, "cruz", 0.8, range(30), speed_of=lambda i, day: 7.0)
        unlabelled = [dict(p, setup_key=None, pressure_psi=None) for p in alternating_rides() + second]
        self.assertLess(rm.fit_conditions(unlabelled).speed_exponent, B - 0.1)

    def test_a_setup_with_too_few_shared_segments_is_used_as_measured(self) -> None:
        # A contributor riding elsewhere shares no roads with the reference: no factor, but still mapped.
        second = ride_passes("q1", 9, 35.0, "cruz", 0.8, range(rm.MIN_SETUP_SEGMENTS - 1))
        elsewhere = [dict(p, segment_id=f"99:{p['segment_index']}:f", stroke_id=99)
                     for p in ride_passes("c2-1", 9, 40.0, "friend", 1.0, range(30))]
        fit = rm.fit_conditions(alternating_rides() + second + elsewhere)
        self.assertNotIn("cruz", fit.setup_factors)
        self.assertNotIn("friend", fit.setup_factors)
        self.assertTrue(rm.uncalibrated(second[0], fit) and rm.uncalibrated(elsewhere[0], fit))
        self.assertFalse(rm.uncalibrated(alternating_rides()[0], fit))
        # As measured: no setup factor, the same offsets as a reference pass in the same conditions.
        p = elsewhere[0]
        self.assertEqual(rm.condition_offset(p, fit), rm.condition_offset(dict(p, setup_key="dumont"), fit))

    def test_noise_leaves_the_factor_close(self) -> None:
        rng = random.Random(4)
        second = ride_passes("q1", 9, 35.0, "cruz", 0.7, range(40), noise=0.1, rng=rng)
        fit = rm.fit_conditions(alternating_rides() + second)
        self.assertAlmostEqual(math.exp(fit.setup_factors["cruz"]), 0.7, delta=0.04)


class SetupKeyTests(unittest.TestCase):
    def setup(self, psi: float = 60, kg: float = 116, tire: str = "marathon racer 26 rear") -> dict:
        return {"status": "resolved", "bike": "dumont", "sensor": "xiao-1", "setup": {
            "bike": "dumont", "total_kg": kg,
            "sensors": [{"sensor": "xiao-1", "axle": "rear", "mount_location": "rear swing arm",
                         "mount_method": "removable clamp", "attached_to": "wheel_side", "axle_offset_mm": 95,
                         "sprung": False, "firmware": "packet-v1", "wheel_motion_ratio": 0.813}],
            "wheels": [{"position": "front_left", "wheel": "fl", "tire": {"name": "front", "pressure_psi": 60}},
                       {"position": "rear", "wheel": "r", "etrto_bead_seat_mm": 559,
                        "suspension": {"type": "swing_arm", "pivot_offset_mm": 508},
                        "tire": {"name": tire, "model": "Marathon Racer", "nominal_width_mm": 40,
                                 "casing": "tube", "pressure_psi": psi}}]}}

    def test_pressure_and_load_do_not_make_a_new_setup(self) -> None:
        self.assertEqual(rm.setup_key(self.setup()), rm.setup_key(self.setup(psi=50, kg=120)))
        self.assertNotEqual(rm.setup_key(self.setup()), rm.setup_key(self.setup(tire="another rear")))
        self.assertEqual(rm.axle_pressure(self.setup(psi=70)), 70.0)
        self.assertIsNone(rm.setup_key(None))
        self.assertIsNone(rm.axle_pressure({"status": "held", "setup": None}))


if __name__ == "__main__":
    unittest.main()
