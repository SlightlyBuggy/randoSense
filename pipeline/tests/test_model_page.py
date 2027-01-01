from __future__ import annotations

import json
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
        self.assertEqual(len(data["temperature_points"]), 4)  # no start times: one point per ride
        # Bins follow the fitted line: vibration ≈ b · speed, relative to the same spot.
        for point in data["speed_bins"]:
            self.assertAlmostEqual(point["vibration"], 0.8 * point["speed"], delta=0.02)

    @staticmethod
    def pressure_rides(order: list[tuple[str, float]], e: float, offsets: dict[str, float] | None = None,
                       days: Sequence[int] | None = None):
        """Passes over the same segments, one ride per (activity, psi) in ride order, with
        vibration scaling as psi^e and each ride shifted by its own day-to-day offset. Rides are a
        day apart, or on the given days of December."""
        passes = synthetic_passes(0.8, 0.0, {a: 10.0 for a, _ in order})
        psi = dict(order)
        for p in passes:
            p["log_value"] += e * math.log(psi[p["activity_id"]]) + (offsets or {}).get(p["activity_id"], 0.0)
        days = days or [10 + i for i in range(len(order))]
        setups = {Path(a): {**setup_for(a, v), "ride_start": f"2026-12-{day:02d}T15:00:00Z"}
                  for day, (a, v) in zip(days, order)}
        return passes, setups

    def test_pressure_needs_several_rides_at_two_pressures(self) -> None:
        passes = synthetic_passes(0.8, 0.0, {"a": 10, "b": 10, "c": 10, "d": 10, "e": 10, "f": 10})
        setups = {Path(a): setup_for(a, psi) for a, psi in [("a", 60), ("b", 60), ("c", 60), ("d", 50), ("e", 50)]}
        data = model_page.summarize(passes, setups)
        self.assertEqual([(p["psi"], p["rides"]) for p in data["pressures"]], [(50.0, 2), (60.0, 3), (None, 1)])
        self.assertEqual(data["pressure_check"]["reason"], "rides")
        self.assertFalse(data["pressure_ready"])

    def test_pressure_ridden_in_one_stretch_each_is_not_yet_testable(self) -> None:
        # A real effect, but every 60 psi ride came before every 50 psi ride: pressure is
        # indistinguishable from anything else that changed between the two stretches.
        order = [("a", 60), ("b", 60), ("c", 60), ("d", 50), ("e", 50), ("f", 50)]
        data = model_page.summarize(*self.pressure_rides(order, 0.4))
        self.assertEqual(data["pressure_check"]["switches"], 1)
        self.assertEqual(data["pressure_check"]["reason"], "order")
        self.assertFalse(data["pressure_ready"])
        self.assertIn("switch back and forth", model_page.render_page(data))

    def test_a_lone_ride_at_another_pressure_does_not_count_as_alternating(self) -> None:
        # 60 → 55 → 50 changes pressure twice, but 60 and 50 were each still ridden in one stretch.
        order = [("a", 60), ("b", 60), ("c", 60), ("g", 55), ("d", 50), ("e", 50), ("f", 50)]
        data = model_page.summarize(*self.pressure_rides(order, 0.4))
        self.assertEqual(data["pressure_check"]["switches"], 1)
        self.assertEqual(data["pressure_check"]["reason"], "order")
        self.assertFalse(data["pressure_ready"])

    def test_clear_pressure_effect_once_pressures_alternate(self) -> None:
        order = [("a", 60), ("b", 50), ("c", 60), ("d", 50), ("e", 60), ("f", 50)]
        offsets = {"a": 0.0, "b": 0.01, "c": -0.01, "d": 0.0, "e": 0.01, "f": -0.01}
        data = model_page.summarize(*self.pressure_rides(order, 0.4, offsets))
        check = data["pressure_check"]
        self.assertTrue(check["clear"], check)
        self.assertAlmostEqual(check["effect"], 0.4 * math.log(50 / 60), delta=0.01)  # about −7%
        self.assertTrue(data["pressure_ready"])
        self.assertIn(f"{model_page.pct(check['effect'])} at 50 vs 60 psi</div>", model_page.render_page(data))

    def test_a_drift_over_time_does_not_pass_for_pressure(self) -> None:
        # No pressure effect: readings sink 1% a day, the 50 psi rides happen to come later, and
        # the last ride, back at 60, reads a little high by chance. On pressure alone that looks
        # clear; with the drift fitted too, leaving out one ride leaves no effect.
        order = [("a", 60), ("b", 60), ("c", 60), ("d", 50), ("e", 50), ("f", 50), ("g", 50), ("h", 60)]
        days = (11, 12, 14, 15, 18, 20, 21, 22)
        noise = (0.0, 0.01, -0.01, 0.005, -0.012, 0.01, -0.004, 0.02)
        offsets = {a: -0.01 * (day - days[0]) + n for (a, _), day, n in zip(order, days, noise)}
        data = model_page.summarize(*self.pressure_rides(order, 0.0, offsets, days=days))
        check = data["pressure_check"]
        self.assertEqual(check["switches"], 2)
        self.assertEqual(check["reason"], "drift", check)
        self.assertFalse(data["pressure_ready"])
        self.assertIn("steady drift over time", model_page.render_page(data))

    def test_clear_effect_holds_with_a_drift_fitted_alongside(self) -> None:
        # A real effect plus a drift: alternating rides still separate the two.
        order = [("a", 60), ("b", 50), ("c", 60), ("d", 50), ("e", 60), ("f", 50), ("g", 60), ("h", 50)]
        offsets = {a: -0.005 * i for i, (a, _) in enumerate(order)}
        data = model_page.summarize(*self.pressure_rides(order, 0.4, offsets))
        check = data["pressure_check"]
        self.assertTrue(check["clear"], check)
        self.assertAlmostEqual(check["drift_effect"], 0.4 * math.log(50 / 60), delta=0.01)

    def test_pressure_effect_smaller_than_day_to_day_differences_is_not_a_finding(self) -> None:
        order = [("a", 60), ("b", 50), ("c", 60), ("d", 50), ("e", 60), ("f", 50)]
        offsets = {"a": 0.0, "b": 0.06, "c": -0.08, "d": -0.02, "e": 0.07, "f": 0.05}
        data = model_page.summarize(*self.pressure_rides(order, 0.1, offsets))
        self.assertFalse(data["pressure_ready"])
        self.assertIn(data["pressure_check"]["reason"], ("sign", "spread"))
        self.assertIn("No clear effect yet", model_page.render_page(data))

    def test_a_long_ride_gives_a_point_per_hour(self) -> None:
        # Ride r4 lasts three hours and cools from 22 to 12 °C; the others are an hour each.
        passes = synthetic_passes(0.8, -0.01, self.rides, segments=120)
        for p in passes:
            minute = p["segment_index"] % 60 if p["activity_id"] != "r4" else p["segment_index"] * 1.5
            p["start_timestamp"] = f"2026-12-1{int(p['activity_id'][1])}T{10 + int(minute // 60):02d}:{int(minute % 60):02d}:00Z"
            if p["activity_id"] == "r4":
                p["temperature_c"] = 22.0 - 10.0 * minute / 180
        setups = {Path(a): {"activity_id": a, "ride_start": f"2026-12-1{a[1]}T10:00:00Z"} for a in self.rides}
        data = model_page.summarize(passes, setups)
        points = data["temperature_points"]
        self.assertEqual(sorted(p["ride"] for p in points), [1, 2, 3, 4, 4, 4])
        long_ride = sorted((p["temperature_c"] for p in points if p["ride"] == 4), reverse=True)
        self.assertGreater(long_ride[0] - long_ride[-1], 5)
        self.assertNotIn("r4", json.dumps(points))

    def test_hours_of_one_ride_do_not_shrink_the_spread_between_rides(self) -> None:
        rides = [{"ride": 1, "temperature_c": 5.0, "vibration": 0.05, "passes": 100},
                 {"ride": 2, "temperature_c": 10.0, "vibration": -0.05, "passes": 100},
                 {"ride": 3, "temperature_c": 15.0, "vibration": 0.05, "passes": 100}]
        # Ride 3 split into ten hours that agree with each other: the same three days.
        hours = rides[:2] + [dict(rides[2], passes=10) for _ in range(10)]
        self.assertAlmostEqual(model_page.ride_spread(hours, 0.0), model_page.ride_spread(rides, 0.0))

    def test_readings_before_the_edge_settles_stay_out_of_the_temperature_fit(self) -> None:
        passes = synthetic_passes(0.8, -0.01, self.rides)
        # Warm-up passes with a reading 15 °C off: left out, so c is unchanged.
        for p in passes[:12]:
            p.update(temperature_c=p["temperature_c"] + 15, temperature_settled=False)
        data = model_page.summarize(passes, {})
        self.assertAlmostEqual(data["fit"]["temperature_coef"], -0.01, delta=0.002)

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

    def negligible_case(self, offsets: dict[str, float], rides: dict[str, float] | None = None) -> dict:
        rides = rides or {"r1": 2.0, "r2": 6.0, "r3": 10.0, "r4": 14.0, "r5": 19.0}
        passes = synthetic_passes(0.8, -0.0005, rides)
        for p in passes:
            p["log_value"] += offsets[p["activity_id"]]
        return model_page.summarize(passes, {})

    def test_no_meaningful_temperature_effect_is_a_finding(self) -> None:
        # 0.5% per 10 °C over 17 °C and five rides, days differing by a few percent (more than the
        # effect, so it is not a clear one), not in step with temperature.
        data = self.negligible_case({"r1": 0.0, "r2": -0.03, "r3": 0.03, "r4": 0.02, "r5": -0.02})
        self.assertTrue(model_page.temperature_is_negligible(data))
        page = model_page.render_page(data)
        self.assertIn("No meaningful effect</div>", page)
        self.assertIn("Under ±3% per 10 °C", page)

    def test_a_wide_range_is_not_no_effect(self) -> None:
        # The same small effect, but days differ enough that leaving one out swings it past 3%.
        data = self.negligible_case({"r1": 0.0, "r2": 0.12, "r3": -0.12, "r4": -0.10, "r5": 0.10})
        self.assertGreater(max(abs(v) for v in data["fit"]["temperature_coef_range"]), math.log(1.03) / 10)
        self.assertFalse(model_page.temperature_is_negligible(data))
        self.assertIn("No clear effect yet", model_page.render_page(data))

    def test_no_effect_needs_a_wide_span_and_enough_rides(self) -> None:
        data = self.negligible_case({"r1": 0.0, "r2": -0.03, "r3": 0.03, "r4": 0.02, "r5": -0.02})
        self.assertTrue(model_page.temperature_is_negligible(data))
        # The same fit, with the hours squeezed into 12 °C.
        narrow = json.loads(json.dumps(data))
        for q in narrow["temperature_points"]:
            q["temperature_c"] = 5.0 + 12.0 * (q["temperature_c"] - 2.0) / 17.0
        self.assertFalse(model_page.temperature_is_negligible(narrow))
        few = self.negligible_case({"r1": 0.0, "r2": -0.03, "r3": 0.03, "r4": -0.02},
                                   {"r1": 2.0, "r2": 8.0, "r3": 14.0, "r4": 19.0})
        self.assertFalse(model_page.temperature_is_negligible(few))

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

    def test_findings_by_setup_name_the_owners_bikes_only(self) -> None:
        passes = synthetic_passes(0.8, 0.0, {"r1": 10.0, "r2": 12.0, "r3": 14.0})
        key = lambda bike, tire: json.dumps({"bike": bike, "wheels": [{"tire": {"name": tire}}]}, sort_keys=True)
        for p in passes:
            p["setup_key"] = key("dumont", "a")
        second = [dict(p, activity_id=f"q{p['activity_id']}", setup_key=key("Cruz Q45", "b"),
                       log_value=p["log_value"] + math.log(0.75)) for p in passes]
        friend = [dict(p, activity_id=f"c2-{p['activity_id']}", setup_key=key("Friend's Bike Name", "c"),
                       log_value=p["log_value"] + math.log(1.2)) for p in passes]
        extra = [dict(p, activity_id="r4") for p in passes if p["activity_id"] == "r1"]  # the Dumont rides most
        data = model_page.summarize(passes + extra + second + friend, {})
        names = [s["name"] for s in data["setups"]]
        self.assertEqual(names[:2], ["Dumont", "Cruz Q45"])  # the reference (most passes) first
        self.assertEqual(names[2], "Another rider's bike")
        by_name = {s["name"]: s for s in data["setups"]}
        self.assertTrue(by_name["Dumont"]["reference"])
        self.assertAlmostEqual(by_name["Cruz Q45"]["factor"], math.log(0.75), delta=0.01)
        self.assertAlmostEqual(by_name["Another rider's bike"]["factor"], math.log(1.2), delta=0.01)
        page = model_page.render_page(data)
        self.assertIn("Findings by setup", page)
        self.assertIn("Reads −25% against the Dumont", page)
        self.assertNotIn("Friend", page)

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
