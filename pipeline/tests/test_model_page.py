from __future__ import annotations

import math
import random
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pipeline import model_page  # noqa: E402
from pipeline.publish import check_public_page  # noqa: E402


def synthetic_passes(b: float, c: float, rides: dict[str, float], segments: int = 40, seed: int = 7) -> list[dict]:
    """Passes generated from the model with known b and c: each ride at its own temperature, over
    the same segments, at varying speeds, with a little noise."""
    rng = random.Random(seed)
    roughness = [rng.uniform(5.5, 7.5) for _ in range(segments)]
    passes = []
    for activity, temperature in rides.items():
        for index, base in enumerate(roughness):
            log_speed = math.log(rng.uniform(4.0, 9.0))
            passes.append({
                "activity_id": activity, "stroke_id": 1, "segment_index": index,
                "log_speed": log_speed, "temperature_c": temperature,
                "log_value": base + b * log_speed + c * temperature + rng.gauss(0, 0.01),
                "motion_ratio": None, "weight": 1.0,
            })
    return passes


def setup_for(activity: str, psi: float) -> dict:
    return {"activity_id": activity, "status": "resolved", "sensor": "s1",
            "setup": {"sensors": [{"sensor": "s1", "axle": "rear"}],
                      "wheels": [{"position": "front_left", "tire": {"pressure_psi": 40}},
                                 {"position": "rear", "tire": {"pressure_psi": psi}}]}}


class ModelPageTests(unittest.TestCase):
    rides = {"r1": 2.0, "r2": 9.0, "r3": 15.0, "r4": 22.0}

    def test_recovers_known_factors_with_a_leave_one_out_range(self) -> None:
        passes = synthetic_passes(0.8, -0.01, self.rides)
        data = model_page.summarize(passes, {})
        self.assertAlmostEqual(data["fit"]["speed_exponent"], 0.8, delta=0.02)
        self.assertAlmostEqual(data["fit"]["temperature_coef"], -0.01, delta=0.002)
        low, high = data["fit"]["speed_exponent_range"]
        self.assertLessEqual(low, data["fit"]["speed_exponent"])
        self.assertGreaterEqual(high, data["fit"]["speed_exponent"])
        self.assertEqual(len(data["speed_bins"]), model_page.SPEED_BINS)
        self.assertEqual(len(data["ride_points"]), 4)
        # Bins follow the fitted line: vibration ≈ b · speed, relative to the same spot.
        for point in data["speed_bins"]:
            self.assertAlmostEqual(point["vibration"], 0.8 * point["speed"], delta=0.02)

    def test_pressure_is_ready_only_with_several_rides_at_two_pressures(self) -> None:
        passes = synthetic_passes(0.8, 0.0, {"a": 10, "b": 10, "c": 10, "d": 10, "e": 10, "f": 10})
        setups = {Path(a): setup_for(a, psi) for a, psi in [("a", 60), ("b", 60), ("c", 60), ("d", 50), ("e", 50)]}
        data = model_page.summarize(passes, setups)
        self.assertEqual([(p["psi"], p["rides"]) for p in data["pressures"]], [(50.0, 2), (60.0, 3), (None, 1)])
        self.assertFalse(data["pressure_ready"])
        setups[Path("f")] = setup_for("f", 50)
        self.assertTrue(model_page.summarize(passes, setups)["pressure_ready"])

    def test_temperature_not_fitted_until_rides_span_enough(self) -> None:
        passes = synthetic_passes(0.8, 0.0, {"r1": 10.0, "r2": 11.0, "r3": 12.0})
        data = model_page.summarize(passes, {})
        self.assertIsNone(data["fit"]["temperature_coef"])
        self.assertIn("Not fitted yet", model_page.render_page(data))

    def test_clear_temperature_effect_is_reported_as_a_finding(self) -> None:
        data = model_page.summarize(synthetic_passes(0.8, -0.01, self.rides), {})
        self.assertTrue(model_page.temperature_is_clear(data))
        page = model_page.render_page(data)
        self.assertIn("per 10 °C colder</div>", page)
        self.assertNotIn("No clear effect yet", page)

    def test_temperature_smaller_than_day_to_day_differences_is_not_a_finding(self) -> None:
        # A small true effect (1% per 10 °C), with rides differing by several percent for other
        # reasons: every leave-one-out fit keeps the sign, but the effect is lost in the spread.
        rides = {"r1": 5.0, "r2": 9.0, "r3": 10.0, "r4": 11.0, "r5": 17.0}
        offsets = {"r1": 0.0, "r2": 0.01, "r3": -0.08, "r4": 0.06, "r5": 0.0}
        passes = synthetic_passes(0.8, 0.001, rides)
        for p in passes:
            p["log_value"] += offsets[p["activity_id"]]
        data = model_page.summarize(passes, {})
        self.assertIsNotNone(data["fit"]["temperature_coef"])
        self.assertFalse(model_page.temperature_is_clear(data))
        self.assertIn("No clear effect yet", model_page.render_page(data))

    def test_data_gathered_counts_sensor_miles_and_each_road_once(self) -> None:
        passes = synthetic_passes(0.8, 0.0, {"111": 10.0, "222": 12.0}, segments=3)
        for p in passes:
            p["segment_length_m"] = 100.0
        passes.append({**passes[0], "activity_id": "111"})  # the reverse direction of a mapped road
        with tempfile.TemporaryDirectory() as temp:
            runs = []
            for activity in ("111", "222", "333"):
                run = Path(temp) / f"{activity}-abc"
                run.mkdir()
                (run / "manifest.json").write_text(f'{{"activity_id": "{activity}"}}')
                # 0 → 1000 m with readings, a gap without (not counted), then 1000 m more with them.
                rows = [("0", "0.1"), ("1000", "0.1"), ("1500", ""), ("2000", "0.1"), ("3000", "0.1")]
                (run / "silver_records.csv").write_text(
                    "distance_m,vib_rms_low_g,vib_rms_high_g\n" + "".join(f"{d},{v},\n" for d, v in rows))
                runs.append(run)
            data = model_page.data_gathered(passes, dict.fromkeys(runs))
            self.assertEqual(data["riders"], 1)  # all the owner's
            friend = {"contributor_id": 2, "status": "resolved"}
            setups = {runs[0]: None, runs[1]: friend, runs[2]: {"contributor_id": 3, "status": "resolved"}}
            self.assertEqual(model_page.data_gathered(passes, setups)["riders"], 2)  # 3 put nothing on the map
        self.assertEqual(data["rides"], 2)  # 333 put no passes on the map
        self.assertEqual(data["ridden_miles"], round(4000 / model_page.METERS_PER_MILE, 1))
        self.assertEqual(data["mapped_miles"], round(300 / model_page.METERS_PER_MILE, 1))

    def test_page_is_publishable_and_has_no_ride_identifiers(self) -> None:
        passes = synthetic_passes(0.8, -0.01, {"activity-123": 2.0, "activity-456": 12.0, "activity-789": 20.0})
        page = model_page.render_page(model_page.summarize(passes, {}))
        self.assertNotIn("activity-", page)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "model.html"
            path.write_text(page, encoding="utf-8")
            check_public_page(path)


if __name__ == "__main__":
    unittest.main()
