from __future__ import annotations

import json
import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pipeline import energy, heatmap  # noqa: E402
from pipeline.roughness_model import ConditionFit  # noqa: E402

G = 9.80665
MASS, CDA, SLOPE = 110.0, 0.40, 0.003
BASELINES = {"r1": 0.008, "r2": 0.010, "r3": 0.009, "r4": 0.011}


def synthetic_rows(noise: float = 0.0, seed: int = 2) -> list[dict]:
    """60 s stretches whose work is exactly rolling (baseline + slope * roughness) plus drag."""
    rng = random.Random(seed)
    rows = []
    for ride, baseline in BASELINES.items():
        for _ in range(60):
            v = rng.uniform(3.5, 6.5)
            roughness = rng.uniform(0.6, 1.6)
            rolling = MASS * G * v * 60
            drag = 0.5 * 1.2 * v ** 3 * 60
            work = (baseline + SLOPE * roughness) * rolling + CDA * drag
            rows.append({"ride": ride, "rolling": rolling, "roughness_g": roughness, "drag": drag,
                         "work": work * (1 + rng.gauss(0, noise)), "speed": v})
    return rows


FIT = {"fitted": True, "label": "Test Trike", "rides": 4, "stretches": 240, "slope_per_g": SLOPE,
       "slope_90": [0.002, 0.004], "crr_at_reference": 0.0105, "cda_m2": CDA, "mass_kg": MASS,
       "speed_m_s": 5.36, "per_ride": [{"started": "2026-12-20T15:00:00Z", "km": 20.0, "extra_kj": 12.5,
                                        "extra_share_pct": 2.1}]}
RESULT = {"reference_quantile": 0.1, "reference_g": 0.7, "bikes": {"trike": FIT, "other": {"fitted": False}}}


class EnergyFitTests(unittest.TestCase):
    def test_recovers_the_roughness_slope_and_baselines(self) -> None:
        fitted = energy.solve(synthetic_rows())
        self.assertAlmostEqual(fitted["slope"], SLOPE, places=6)
        self.assertAlmostEqual(fitted["cda"], CDA, places=4)
        for ride, baseline in BASELINES.items():
            self.assertAlmostEqual(fitted["baseline"][ride], baseline, places=6)

    def test_bootstrap_over_rides_brackets_the_slope(self) -> None:
        slopes = energy.bootstrap_slopes(synthetic_rows(noise=0.03))
        self.assertGreater(len(slopes), energy.BOOTSTRAP // 2)
        self.assertLess(energy.quantile(slopes, 0.05), SLOPE)
        self.assertGreater(energy.quantile(slopes, 0.95), SLOPE)

    def test_extra_cost_is_against_the_reference_road(self) -> None:
        cost = energy.extra(FIT, 0.7, 1.2)
        newtons = MASS * G * SLOPE * 0.5
        self.assertAlmostEqual(cost["n"], newtons)
        self.assertAlmostEqual(cost["w"], newtons * 5.36)
        self.assertLess(energy.extra(FIT, 0.7, 0.6)["w"], 0)  # smoother than the reference

    def test_the_primary_bike_is_the_fitted_one_with_most_stretches(self) -> None:
        self.assertEqual(energy.primary(RESULT)[0], "trike")
        self.assertIsNone(energy.primary({"bikes": {"other": {"fitted": False}}}))
        self.assertIsNone(energy.primary(None))

    def test_a_rides_cost_sums_its_passes_against_its_work(self) -> None:
        class Rough:
            def full(self, segment_id):
                return {"a": 1.2, "b": 0.7}.get(segment_id)

        passes = [{"segment_id": "a", "covered": (0.0, 100.0)}, {"segment_id": "b", "segment_length_m": 50.0},
                  {"segment_id": "unknown", "segment_length_m": 75.0}]
        records = [{"t": float(t), "p": 100.0} for t in range(101)]
        cost = energy.ride_cost(passes, records, Rough(), SLOPE, 0.7, MASS)
        self.assertEqual(cost["km"], 0.1)
        self.assertEqual(cost["extra_kj"], round(MASS * G * SLOPE * 0.5 * 100 / 1000, 1))
        self.assertEqual(cost["work_kj"], round(100 * 100 * 0.975 / 1000, 1))


class PowerViewTests(unittest.TestCase):
    def segments(self) -> list[dict]:
        return [{"id": "1:0:f", "name": "Smooth", "value_mg": 700, "class": 0, "partial": False, "pieces": [],
                 "measured_mg": 700, "speed_kmh": 20, "passes": 1, "pass_class": 0, "coverage": 1,
                 "activities": [], "first_pass": "2026-12-20T15:00:00Z", "line": []},
                {"id": "2:0:f", "name": "Rough", "value_mg": 1700, "class": 4, "partial": False, "pieces": [],
                 "measured_mg": 1700, "speed_kmh": 20, "passes": 1, "pass_class": 0, "coverage": 1,
                 "activities": [], "first_pass": "2026-12-20T15:00:00Z", "line": []}]

    def test_segments_get_their_extra_power_and_class(self) -> None:
        segments = self.segments()
        summary = heatmap.attach_energy(segments, RESULT)
        self.assertEqual(segments[0]["extra_w"], 0.0)
        self.assertEqual(segments[0]["power_class"], 0)
        watts = MASS * G * SLOPE * 1.0 * 5.36
        self.assertAlmostEqual(segments[1]["extra_w"], round(watts, 1))
        self.assertEqual(segments[1]["power_class"], heatmap.power_class(watts))
        self.assertEqual(summary["bike"], "Test Trike")
        self.assertEqual(summary["speed_mph"], 12)
        self.assertEqual(summary["per_ride"], [{"date": "2026-12-20", "km": 20.0, "extra_kj": 12.5, "share_pct": 2.1}])
        self.assertIsNone(heatmap.attach_energy(self.segments(), {"reference_g": 0.7, "bikes": {}}))

    def test_power_classes(self) -> None:
        self.assertEqual([heatmap.power_class(w) for w in (-1, 0.5, 1, 3.9, 8, 50)], [0, 0, 1, 2, 4, 5])
        self.assertEqual(len(heatmap.power_labels()), len(heatmap.POWER_COLORS))

    def page_data(self, page: str) -> dict:
        start = page.index("const DATA = ") + len("const DATA = ")
        return json.loads(page[start:page.index(";\nconst EMBED")])

    def test_only_a_private_page_carries_the_power_view(self) -> None:
        fit = ConditionFit(speed_exponent=1.0, method="none", group_count=0, pass_count=0)
        segments = self.segments()
        summary = heatmap.attach_energy(segments, RESULT)
        private = self.page_data(heatmap.render_page(segments, fit, ["1"], energy=summary))
        self.assertIn("power_classes", private)
        self.assertEqual(private["energy"]["bike"], "Test Trike")
        public = self.page_data(heatmap.render_page(segments, fit, ["1"], public=True, energy=summary))
        self.assertNotIn("energy", public)
        self.assertNotIn("power_classes", public)
        # The public page's segments are whitelisted before rendering: no power fields.
        self.assertNotIn("extra_w", heatmap.PUBLIC_SEGMENT_FIELDS)


if __name__ == "__main__":
    unittest.main()
