from __future__ import annotations

import csv
import json
import math
import random
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pipeline import calibration  # noqa: E402
from pipeline.network import Network, build_network  # noqa: E402
from pipeline.tests.test_dips import DEG_M, SPACING_M, TRAIL_DEG, dipped, osm_xml, write_elevation  # noqa: E402

CRR, CDA, MASS = 0.008, 0.40, 100.0
RHO_15C = 101325 * (1 - 2.25577e-5 * 100.0) ** 5.25588 / (287.05 * 288.15)


def write_power_ride(root: Path, activity_id: str, speed_at, *, mass: float | None = MASS, power_noise: float = 0.0,
                     seconds: int = 1800, seed: int = 3, temperature_at=lambda t: 15, headwind: float = 0.0) -> Path:
    """Back and forth along the level test trail at ``speed_at(t)`` m/s, with the power the model
    needs (plus optional noise), one record a second; ``headwind`` m/s blows against the rider
    going east and with them going west."""
    rng = random.Random(seed)
    run = root / f"{activity_id}-{'0' * 64}"
    run.mkdir(parents=True)
    (run / "manifest.json").write_text(json.dumps({"activity_id": activity_id}))
    setup = {"status": "resolved", "setup": {"total_kg": mass, "wheels": []}}
    (run / "ride_setup.json").write_text(json.dumps(setup))
    length = TRAIL_DEG * DEG_M - 2.0
    start = datetime(2026, 12, 22, 15, tzinfo=timezone.utc)
    x, direction, distance = 1.0, 1, 0.0
    silver, matched = [], []
    previous = speed_at(0)
    for t in range(seconds):
        v = speed_at(t)
        kinetic = 0.5 * mass_or(mass) * (v * v - previous * previous)  # energy-exact speed change over the second
        previous = v
        air = v + headwind * direction
        power = ((CRR * mass_or(mass) * 9.80665 + 0.5 * RHO_15C * CDA * air * abs(air)) * v + kinetic) / calibration.ETA
        power = max(0.0, power * (1 + rng.gauss(0, power_noise)))
        stamp = (start + timedelta(seconds=t)).strftime("%Y-%m-%dT%H:%M:%SZ")
        silver.append({"timestamp": stamp, "latitude_deg": 0.0, "longitude_deg": x / DEG_M, "speed_m_s": v,
                       "power_w": round(power, 2), "distance_m": round(distance, 3),
                       "temperature_c": temperature_at(t)})
        matched.append({"timestamp": stamp, "way_id": 10, "matched_latitude_deg": 0.0, "matched_longitude_deg": x / DEG_M})
        x += direction * v
        distance += v
        if not 1.0 <= x <= length:  # turn around at the end of the trail without slowing (a test ride)
            x = min(max(x, 1.0), length)
            direction = -direction
    for name, rows in (("silver_records.csv", silver), ("matched_records.csv", matched)):
        with (run / name).open("w", newline="") as target:
            writer = csv.DictWriter(target, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    with (run / "segment_passes.csv").open("w", newline="") as target:
        writer = csv.DictWriter(target, fieldnames=["stroke_id", "direction"])
        writer.writeheader()
        writer.writerows([{"stroke_id": 10, "direction": "f"}, {"stroke_id": 10, "direction": "r"}])
    return run


def mass_or(mass: float | None) -> float:
    return MASS if mass is None else mass


class CalibrationTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        osm = self.root / "test.osm"
        osm.write_text(osm_xml())
        self.network_path = build_network(osm, self.root / "network")
        network = Network(self.network_path)
        version = network.version
        self.assertEqual(network.way(10).stroke_id, 10)
        network.close()
        length = TRAIL_DEG * DEG_M
        level = dipped(length, [])  # a level road, no dips
        self.elevation = self.network_path.parent / "elevation.sqlite"
        write_elevation(self.elevation, version, {10: (level, [0] * len(level)), 20: (level, [0] * len(level))}, [])
        self.calm = {"windSpeed": 5, "windDirection": 200, "issueDate": "2026-12-22T15:00:00"}

    def check(self, run: Path, weather=None) -> dict:
        page = self.root / "gold" / calibration.PAGE_NAME
        results = calibration.build_page(self.network_path, self.elevation, [run], page, lambda _: weather)
        self.assertTrue(page.read_text().startswith("<!DOCTYPE html>"))
        network, profiles = Network(self.network_path), calibration.Profiles(self.elevation)
        try:
            return results, calibration.assess(run, network, profiles, weather)
        finally:
            network.close()
            profiles.close()

    def test_two_speeds_out_and_back_is_a_calibration_ride(self) -> None:
        run = write_power_ride(self.root, "201", lambda t: 3.5 if (t // 120) % 2 == 0 else 7.5, power_noise=0.02)
        results, ride = self.check(run, self.calm)
        self.assertEqual((results["candidates"], results["ready"]), (["201"], ["201"]))
        self.assertAlmostEqual(ride["crr"], CRR, delta=0.0015)
        self.assertAlmostEqual(ride["cda"], CDA, delta=0.05)
        self.assertLessEqual(ride["cda_90"][1] - ride["cda_90"][0], calibration.MAX_CDA_RANGE)
        self.assertEqual(ride["both_ways"], 1.0)
        self.assertEqual(ride["reasons"], [])
        self.assertAlmostEqual(ride["garmin_wind"]["speed_m_s"], 2.2, delta=0.05)  # 5 mph

    def test_one_steady_speed_cannot_separate_drag_from_rolling(self) -> None:
        rng = random.Random(5)
        speeds = [5.0 + rng.uniform(-0.15, 0.15) for _ in range(1800)]
        run = write_power_ride(self.root, "202", lambda t: speeds[t], power_noise=0.05)
        results, ride = self.check(run, self.calm)
        self.assertEqual(results["candidates"], [])
        self.assertTrue(any("CdA not pinned down" in r for r in ride["reasons"]))

    def test_without_mass_a_good_ride_is_a_candidate_not_ready(self) -> None:
        run = write_power_ride(self.root, "203", lambda t: 3.5 if (t // 120) % 2 == 0 else 7.5, mass=None)
        results, ride = self.check(run, self.calm)
        self.assertEqual((results["candidates"], results["ready"]), (["203"], []))
        self.assertTrue(any(r.startswith("no total mass") for r in ride["reasons"]))
        self.assertIn("Candidate: record the mass", (self.root / "gold" / calibration.PAGE_NAME).read_text())

    def test_windy_one_way_rides_need_the_wind_ruled_out(self) -> None:
        run = write_power_ride(self.root, "204", lambda t: 3.5 if (t // 120) % 2 == 0 else 7.5)
        (run / "segment_passes.csv").write_text("stroke_id,direction\n10,f\n")
        _, ride = self.check(run, {"windSpeed": 30, "windDirection": 270})
        self.assertFalse(ride["candidate"])
        self.assertTrue(any(r.startswith("wind not ruled out") for r in ride["reasons"]))
        _, ride = self.check(run, None)  # no report at all
        self.assertTrue(any("no weather report" in r for r in ride["reasons"]))

    def test_a_calm_report_does_not_vouch_for_a_one_way_ride_the_wind_moved(self) -> None:
        # The station calls it calm, but the ride had a 2 m/s wind along the road: counted as
        # ridden one way, nothing cancels it, and CdA depends on which wind is assumed.
        run = write_power_ride(self.root, "205", lambda t: 3.5 if (t // 120) % 2 == 0 else 7.5, headwind=2.0)
        (run / "segment_passes.csv").write_text("stroke_id,direction\n10,f\n")
        _, ride = self.check(run, self.calm)
        self.assertFalse(ride["candidate"])
        self.assertTrue(any(r.startswith("wind not ruled out (CdA") for r in ride["reasons"]), ride["reasons"])
        self.assertGreater(max(ride["cda_by_wind"].values()) - min(ride["cda_by_wind"].values()),
                           calibration.MAX_WIND_CDA_SPREAD)

    def test_a_calm_one_way_ride_in_still_air_is_a_candidate(self) -> None:
        run = write_power_ride(self.root, "206", lambda t: 3.5 if (t // 120) % 2 == 0 else 7.5, power_noise=0.02)
        (run / "segment_passes.csv").write_text("stroke_id,direction\n10,f\n")
        _, ride = self.check(run, {"windSpeed": 2, "windDirection": 90})
        self.assertTrue(ride["candidate"], ride["reasons"])

    def test_rides_without_power_and_contributors_are_skipped(self) -> None:
        run = write_power_ride(self.root, "c2-20261222T150000Z", lambda t: 5.0)
        results, _ = self.check(run)
        self.assertEqual(results["power_rides"], 0)

    def test_air_density_uses_the_settled_temperature(self) -> None:
        # The Edge starts 10 °C warm (kept indoors) and reaches the 15 °C outside air after 5 minutes.
        run = write_power_ride(self.root, "205", lambda t: 3.5 if (t // 120) % 2 == 0 else 7.5, power_noise=0.02,
                               temperature_at=lambda t: 25 if t < 300 else 15)
        _, ride = self.check(run, {**self.calm, "temp": 50})
        self.assertEqual(ride["air"]["temperature_c"], 15.0)
        self.assertAlmostEqual(ride["air"]["density_kg_m3"], RHO_15C, delta=0.002)
        self.assertEqual(ride["air"]["garmin_temperature_c"], 10.0)  # 50 °F
        self.assertAlmostEqual(ride["cda"], CDA, delta=0.05)
        page = (self.root / "gold" / calibration.PAGE_NAME).read_text()
        self.assertIn("at 15.0 °C (Edge; station 10.0 °C)", page)

    def test_air_density_follows_the_temperature(self) -> None:
        cold, warm = calibration.air_density(300, -5), calibration.air_density(300, 25)
        self.assertAlmostEqual(cold / warm, 298.15 / 268.15, places=6)
        self.assertGreater(calibration.air_density(0, 15), calibration.air_density(1000, 15))
        self.assertIsNone(calibration.garmin_temperature_c({}))
        self.assertEqual(calibration.garmin_temperature_c({"temp": 20, "tempUnit": "C"}), 20.0)

    def test_garmin_wind_units(self) -> None:
        self.assertEqual(calibration.garmin_wind({"windSpeed": 10, "windDirection": 90, "windGust": 20}),
                         {"speed_m_s": 4.5, "from_deg": 90, "gust_m_s": 8.9})  # mph, as the account is set
        self.assertEqual(calibration.garmin_wind({"windSpeed": 36, "windSpeedUnit": "km/h"})["speed_m_s"], 10.0)
        self.assertIsNone(calibration.garmin_wind({}))


if __name__ == "__main__":
    unittest.main()
