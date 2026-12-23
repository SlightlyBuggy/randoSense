from __future__ import annotations

import csv
import json
import math
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pipeline.heatmap import (  # noqa: E402
    attach_grades,
    build_map,
    load_passes,
    PUBLIC_SEGMENT_FIELDS,
    PrivacyArea,
    PrivacyRules,
    PrivacyZone,
    distance_to_polyline_m,
    load_privacy_rules,
    touches_area,
    offset_right,
    pass_class,
    pass_labels,
    roughness_class,
    slice_polyline,
)
from pipeline.map_match import MATCHED_RECORD_COLUMNS  # noqa: E402
from pipeline.roughness_model import (  # noqa: E402
    REFERENCE_SPEED_M_S,
    REFERENCE_TEMPERATURE_C,
    MAX_GRADE,
    MIN_GRADE_SEGMENTS,
    ConditionFit,
    fit_conditions,
    motion_ratio,
    pass_roughness_log,
    settle_point,
    weighted_median,
)
from pipeline.network import Network, build_network  # noqa: E402
from pipeline.segments import PASS_COLUMNS  # noqa: E402
from pipeline.tests.test_network import DEG_M, osm_xml  # noqa: E402


def make_pass(
    stroke: int,
    index: int,
    direction: str,
    speed: float,
    value_mg: float,
    temperature: float | None = None,
    activity: str = "ride",
) -> dict:
    return {
        "activity_id": activity,
        "temperature_c": temperature,
        "segment_id": f"{stroke}:{index}:{direction}",
        "stroke_id": stroke,
        "segment_index": index,
        "direction": direction,
        "start_timestamp": "2026-12-10T20:00:00Z",
        "log_speed": math.log(speed),
        "log_value": math.log(value_mg),
    }


class ConditionFitTests(unittest.TestCase):
    def test_within_segment_fit_ignores_rough_slow_confounding(self) -> None:
        # Each segment's roughness differs, and rougher ones are ridden slower; within a segment
        # the value follows speed^0.7. A pooled fit would be pulled well below 0.7.
        passes = []
        for i in range(12):
            roughness = 300 * (1 + i)
            base_speed = 8.0 - 0.4 * i
            for factor in (1.0, 1.3):
                speed = base_speed * factor
                passes.append(make_pass(10, i, "f", speed, roughness * speed**0.7))
        fit = fit_conditions(passes)
        self.assertEqual(fit.method, "within-segment")
        self.assertEqual(fit.group_count, 12)
        self.assertAlmostEqual(fit.speed_exponent, 0.7, places=6)

    def test_directions_are_not_compared_with_each_other(self) -> None:
        # A hill: each direction follows speed^0.9 within itself, but the climb (f) is ridden at
        # half the descent's speed and reads 1.3 times higher than speed alone explains. Pairing
        # the directions would blame that on speed and flatten the exponent.
        passes = []
        for i in range(12):
            for direction, base, extra in (("f", 3.0, 1.3), ("r", 6.0, 1.0)):
                for factor in (1.0, 1.2):
                    speed = base * factor
                    passes.append(make_pass(10, i, direction, speed, 500 * (1 + i) * extra * speed**0.9))
        fit = fit_conditions(passes)
        self.assertEqual(fit.group_count, 24)
        self.assertAlmostEqual(fit.speed_exponent, 0.9, places=6)

    def test_known_offsets_come_out_before_the_fit(self) -> None:
        # Two mounts on the same 12 locations: the second sees 0.8 of the axle's travel and is
        # ridden faster. Without removing the ratio first, the fit would blame the lower readings
        # on speed and land well below 0.7.
        passes = []
        for i in range(12):
            roughness = 300 * (1 + i)
            for ride, speed, ratio in (("a", 5.0 + 0.1 * i, 1.0), ("b", 8.0 + 0.1 * i, 0.8)):
                p = make_pass(10, i, "f", speed, roughness * speed**0.7 * ratio, activity=ride)
                passes.append(dict(p, motion_ratio=ratio))
        fit = fit_conditions(passes)
        self.assertAlmostEqual(fit.speed_exponent, 0.7, places=6)
        for p in passes:  # both mounts solve to the same roughness
            self.assertAlmostEqual(
                pass_roughness_log(p, fit), math.log(300 * (1 + p["segment_index"]) * REFERENCE_SPEED_M_S**0.7)
            )

    def test_fits_temperature_alongside_speed(self) -> None:
        # Three rides at 5, 12 and 20 °C over the same 12 locations; value follows speed^0.8 and
        # falls 1% per °C. Speeds vary independently of temperature.
        passes = []
        for ride, temperature in (("a", 5.0), ("b", 12.0), ("c", 20.0)):
            for i in range(12):
                speed = 5.0 + ((i * 7 + len(ride) + int(temperature)) % 5)
                value = 400 * (1 + i) * speed**0.8 * math.exp(-0.01 * temperature)
                passes.append(make_pass(10, i, "f", speed, value, temperature, ride))
        fit = fit_conditions(passes)
        self.assertEqual(fit.method, "within-segment")
        self.assertAlmostEqual(fit.speed_exponent, 0.8, places=6)
        self.assertAlmostEqual(fit.temperature_coef, -0.01, places=6)
        moved = pass_roughness_log(passes[0], fit)
        expected = math.log(400 * REFERENCE_SPEED_M_S**0.8 * math.exp(-0.01 * REFERENCE_TEMPERATURE_C))
        self.assertAlmostEqual(moved, expected, places=6)

    def test_leaves_temperature_out_with_too_few_rides(self) -> None:
        # Two rides 6 °C apart: any day-to-day difference would be blamed on temperature.
        passes = []
        for ride, temperature in (("a", 11.0), ("b", 17.0)):
            for i in range(12):
                speed = 5.0 + (i % 3) + (1.5 if ride == "b" else 0.0)
                passes.append(make_pass(10, i, "f", speed, 300 * (1 + i) * speed**0.7, temperature, ride))
        fit = fit_conditions(passes)
        self.assertIsNone(fit.temperature_coef)
        self.assertAlmostEqual(fit.speed_exponent, 0.7, places=6)

    def test_falls_back_to_pooled_without_repeats(self) -> None:
        passes = [make_pass(10, i, "f", 4.0 + i, 100 * (4.0 + i) ** 0.5) for i in range(5)]
        fit = fit_conditions(passes)
        self.assertEqual(fit.method, "pooled")
        self.assertAlmostEqual(fit.speed_exponent, 0.5, places=6)

    def test_weights_passes_by_coverage(self) -> None:
        # Every location agrees on exponent 1 except one sliver pass, which would pull an
        # unweighted fit well away from it.
        passes = []
        for i in range(12):
            for speed in (4.0, 8.0):
                passes.append(make_pass(10, i, "f", speed, 600 * speed))
        sliver = make_pass(10, 0, "f", 8.0, 600 * 4.0 / 20)
        passes.append(dict(sliver, weight=0.01))
        self.assertAlmostEqual(fit_conditions(passes).speed_exponent, 1.0, delta=0.02)
        self.assertLess(fit_conditions([dict(p, weight=1.0) for p in passes]).speed_exponent, 0.9)

    def test_weighted_median(self) -> None:
        self.assertEqual(weighted_median([(1, 1), (2, 1), (3, 1)]), 2)
        self.assertEqual(weighted_median([(1, 1), (2, 1), (3, 1), (4, 1)]), 2.5)
        self.assertEqual(weighted_median([(1, 0.9), (100, 0.2)]), 1)
        self.assertEqual(weighted_median([(1, 0.2), (100, 0.9)]), 100)
        self.assertEqual(weighted_median([(5, 0.3)]), 5)

    def test_grade_term_comes_from_roads_ridden_both_ways(self) -> None:
        # Each road's two sides differ for their own reasons (10% either way), the climbing
        # side reads 3% higher per 1% of grade, and speed follows ^0.9 within each side.
        k, passes = 3.0, []
        for i in range(64):  # every grade once with each kind of side
            grade = 0.005 * (1 + i % 8)
            side = 1.1 if (i // 8) % 2 else 1 / 1.1
            for direction, g, own in (("f", grade, side), ("r", -grade, 1.0)):
                for factor in (1.0, 1.2):
                    speed = (4.0 if g > 0 else 7.0) * factor
                    value = 500 * (1 + i % 5) * own * math.exp(k * g) * speed**0.9
                    passes.append(dict(make_pass(10, i, direction, speed, value), grade=g))
        fit = fit_conditions(passes)
        self.assertAlmostEqual(fit.speed_exponent, 0.9, places=6)
        self.assertAlmostEqual(fit.grade_coef, k, places=6)
        # Corrected, a road's two directions differ only by their own sides again.
        up, down = (pass_roughness_log(p, fit) for p in passes[:3:2])
        self.assertAlmostEqual(up - down, -math.log(1.1), places=6)

    def test_no_grade_term_with_few_roads_ridden_both_ways(self) -> None:
        passes = []
        for i in range(MIN_GRADE_SEGMENTS - 1):
            for direction, g in (("f", 0.02), ("r", -0.02)):
                for speed in (4.0, 5.0):
                    passes.append(dict(make_pass(10, i, direction, speed, 500 * speed * math.exp(3 * g)), grade=g))
        self.assertIsNone(fit_conditions(passes).grade_coef)

    def test_steep_grades_count_as_the_limit(self) -> None:
        fit = ConditionFit(0.0, "within-segment", 0, 0, None, 3.0)
        steep = dict(make_pass(10, 0, "f", REFERENCE_SPEED_M_S, 500), grade=0.15)
        self.assertAlmostEqual(pass_roughness_log(steep, fit), math.log(500) - 3.0 * MAX_GRADE)

    def test_no_fit_from_a_single_pass(self) -> None:
        fit = fit_conditions([make_pass(10, 0, "f", 5.0, 500)])
        self.assertEqual((fit.method, fit.speed_exponent), ("none", 0.0))


class GradeTests(unittest.TestCase):
    def test_grades_come_from_the_profiles_in_the_direction_ridden(self) -> None:
        import sqlite3
        from array import array

        with tempfile.TemporaryDirectory() as tmp:
            network = Path(tmp) / "network.sqlite"
            con = sqlite3.connect(network)
            con.execute("CREATE TABLE strokes (stroke_id INTEGER, length_m REAL, segment_count INTEGER)")
            con.execute("INSERT INTO strokes VALUES (7, 200, 2)")
            con.commit(); con.close()
            con = sqlite3.connect(Path(tmp) / "elevation.sqlite")
            con.execute("CREATE TABLE meta (key TEXT, value TEXT)")
            con.execute("INSERT INTO meta VALUES ('network_version', 'v1')")
            con.execute("CREATE TABLE profiles (stroke_id INTEGER, spacing_m REAL, elevation BLOB)")
            # 0 m to 100 m climbs 3 m; 100 m to 200 m is level.
            con.execute("INSERT INTO profiles VALUES (7, 50, ?)", (array("f", [0, 1.5, 3, 3, 3]).tobytes(),))
            con.commit(); con.close()
            passes = [make_pass(7, 0, "f", 5, 500), make_pass(7, 0, "r", 5, 500),
                      make_pass(7, 1, "f", 5, 500), make_pass(8, 0, "f", 5, 500)]
            attach_grades(passes, network, "v1")
            self.assertAlmostEqual(passes[0]["grade"], 0.03, places=6)
            self.assertAlmostEqual(passes[1]["grade"], -0.03, places=6)
            self.assertAlmostEqual(passes[2]["grade"], 0.0, places=6)
            self.assertIsNone(passes[3]["grade"])
            with self.assertRaises(ValueError):
                attach_grades(passes, network, "v2")


class GeometryTests(unittest.TestCase):
    def test_slice_interpolates_ends_and_keeps_inner_vertices(self) -> None:
        points = [(0.0, 0.0), (0.0, 100 / DEG_M), (0.0, 200 / DEG_M)]
        sliced = slice_polyline(points, 50, 150)
        self.assertEqual(len(sliced), 3)
        self.assertAlmostEqual(sliced[0][1] * DEG_M, 50, places=3)
        self.assertEqual(sliced[1], points[1])
        self.assertAlmostEqual(sliced[2][1] * DEG_M, 150, places=3)

    def test_offset_moves_to_the_right_of_travel(self) -> None:
        east = [(0.0, 0.0), (0.0, 100 / DEG_M)]
        self.assertLess(offset_right(east, 4.0)[0][0] * DEG_M, -3.9)  # eastbound: right is south
        west = list(reversed(east))
        self.assertGreater(offset_right(west, 4.0)[0][0] * DEG_M, 3.9)

    def test_classes_follow_breaks(self) -> None:
        self.assertEqual(
            [roughness_class(v) for v in (100, 800, 1099, 1100, 1724, 5000)], [0, 1, 2, 3, 4, 5]
        )


    def test_pass_classes_follow_breaks(self) -> None:
        self.assertEqual([pass_class(n) for n in (1, 2, 3, 4, 5, 9, 10, 19, 20, 50)],
                         [0, 1, 2, 2, 3, 3, 4, 4, 5, 5])
        self.assertEqual(pass_labels(), ["1", "2", "3–4", "5–9", "10–19", "20+"])


class TemperatureSettlingTests(unittest.TestCase):
    @staticmethod
    def minutes(*pairs: tuple[float, float]) -> list[tuple[float, float]]:
        """Readings every 10 s from (minute, °C) breakpoints, holding each value until the next."""
        readings, t = [], 0.0
        for (start, value), (end, _) in zip(pairs, pairs[1:]):
            while t < end * 60:
                readings.append((t, value))
                t += 10
        return readings

    def test_a_warm_start_settles_once_the_reading_holds(self) -> None:
        # Out of a warm shed: 22 °C falling a degree every 2 minutes, then 18 for the rest.
        readings = self.minutes((0, 22), (2, 21), (4, 20), (6, 19), (8, 18), (90, 18))
        at, value = settle_point(readings)
        # 19 then 18 stays within 1 °C, so it settles as the reading reaches 19.
        self.assertEqual(at, 6 * 60)
        self.assertEqual(value, 18)

    def test_a_steady_ride_is_settled_from_the_start(self) -> None:
        self.assertEqual(settle_point(self.minutes((0, 6), (60, 6))), (0.0, 6))

    def test_a_reading_that_never_holds_settles_at_the_cap(self) -> None:
        # Falling a degree every 4 minutes for an hour: never 1 °C over 15 minutes.
        steps = [(4 * i, 30 - i) for i in range(16)] + [(70, 14)]
        at, value = settle_point(self.minutes(*steps))
        self.assertEqual(at, 1800)
        self.assertEqual(value, 21)  # the median of minutes 30-45

    def test_a_ride_too_short_to_tell_never_settles(self) -> None:
        self.assertEqual(settle_point(self.minutes((0, 22), (5, 18), (10, 18))), (math.inf, None))
        self.assertEqual(settle_point([]), (math.inf, None))

    def test_passes_before_the_edge_settles_carry_the_settled_reading(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            run = Path(temp_dir)
            base = dict.fromkeys(PASS_COLUMNS, "")
            rows = []
            for minute, temperature in ((1, 21.5), (20, 18.0)):
                rows.append(dict(base, network_version="v", activity_id="ride", segment_id=f"1:{minute}:f",
                                 stroke_id=1, segment_index=minute, direction="f",
                                 start_timestamp=f"2026-12-10T20:{minute:02d}:00Z", moving_point_count=8,
                                 segment_coverage=1.0, mean_log_speed=1.6, mean_temperature_c=temperature,
                                 median_log_vib_rms_g=-0.5))
            with (run / "segment_passes.csv").open("w", newline="", encoding="utf-8") as out:
                writer = csv.DictWriter(out, fieldnames=PASS_COLUMNS)
                writer.writeheader()
                writer.writerows(rows)
            with (run / "silver_records.csv").open("w", newline="", encoding="utf-8") as out:
                out.write("timestamp,temperature_c\n")
                for second in range(0, 40 * 60, 10):
                    value = 22 - second // 120 if second < 8 * 60 else 18
                    out.write(f"2026-12-10T20:{second // 60:02d}:{second % 60:02d}Z,{value}\n")
            warm, settled = load_passes([run], "v")
            self.assertEqual((warm["temperature_c"], warm["temperature_settled"]), (18, False))
            self.assertEqual((settled["temperature_c"], settled["temperature_settled"]), (18.0, True))


class BuildMapTests(unittest.TestCase):
    def test_writes_page_with_normalized_segments(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            osm_path = root / "test.osm"
            osm_path.write_text(osm_xml(), encoding="utf-8")
            network_path = build_network(osm_path, root / "network")
            network = Network(network_path)
            version = network.version
            network.close()

            run = root / "run"
            run.mkdir()
            base = dict.fromkeys(PASS_COLUMNS, "")
            rows = []
            # Stroke 10 has 4 segments. Ridden at the reference speed, so values are unchanged.
            for index, direction, value in ((0, "f", 600), (0, "r", 900), (1, "f", 2000)):
                row = dict(base)
                row.update(
                    network_version=version, activity_id="ride", segment_id=f"10:{index}:{direction}",
                    stroke_id=10, segment_index=index, direction=direction,
                    start_timestamp="2026-12-10T20:00:00Z", moving_point_count=8,
                    segment_coverage=0.9, mean_log_speed=math.log(REFERENCE_SPEED_M_S),
                    median_log_vib_rms_g=math.log(value / 1000),
                )
                rows.append(row)
            short = dict(rows[0], segment_id="10:2:f", segment_index=2, segment_coverage=0.05)
            rows.append(short)  # a few metres of a segment: left out
            # A ride turning off partway: counts, weighted by how much it saw.
            rows.append(dict(rows[0], segment_coverage=0.2, median_log_vib_rms_g=math.log(5.0)))
            rows.append(dict(rows[0], segment_id="10:3:r", segment_index=3, direction="r",
                             segment_coverage=0.3, median_log_vib_rms_g=math.log(0.8),
                             covered_from_m=10, covered_to_m=30))
            with (run / "segment_passes.csv").open("w", newline="", encoding="utf-8") as out:
                writer = csv.DictWriter(out, fieldnames=PASS_COLUMNS)
                writer.writeheader()
                writer.writerows(rows)

            # One clipped packet recorded twice (same sequence number), and an unclipped one.
            with (run / "matched_records.csv").open("w", newline="", encoding="utf-8") as out:
                writer = csv.DictWriter(out, fieldnames=MATCHED_RECORD_COLUMNS)
                writer.writeheader()
                for second, seq, clipped in ((0, 7, "True"), (1, 7, "True"), (2, 8, "False")):
                    record = dict.fromkeys(MATCHED_RECORD_COLUMNS, "")
                    record.update(
                        timestamp=f"2026-12-10T20:00:0{second}Z", latitude_deg=0.0001,
                        longitude_deg=0.0002, matched_latitude_deg=0.0, matched_longitude_deg=0.0002,
                        speed_m_s=5.0, packet_seq=seq, imu_clipped=clipped,
                    )
                    writer.writerow(record)

            output = root / "map.html"
            summary = build_map(network_path, [run], output)
            self.assertEqual(summary["segment_count"], 4)
            self.assertEqual(summary["partial_segment_count"], 1)
            self.assertEqual(summary["impact_count"], 1)
            page = output.read_text(encoding="utf-8")
            data = json.loads(re.search(r"const DATA = (.*);\n", page).group(1))
            by_id = {s["id"]: s for s in data["segments"]}
            self.assertEqual(set(by_id), {"10:0:f", "10:0:r", "10:1:f", "10:3:r"})
            self.assertEqual(by_id["10:1:f"]["value_mg"], 2000)
            # The 20% pass at 5000 mg is outweighed by the 90% pass at 600 mg.
            self.assertEqual(by_id["10:0:f"]["value_mg"], 600)
            self.assertEqual((by_id["10:0:f"]["passes"], by_id["10:0:f"]["coverage"]), (2, 1.1))
            # The private map can also colour segments by passes.
            self.assertEqual(by_id["10:0:f"]["pass_class"], 1)
            self.assertEqual([c["label"] for c in data["pass_classes"]], pass_labels())
            self.assertFalse(by_id["10:0:f"]["partial"])
            # Only a partial pass: still on the map, marked partial.
            self.assertEqual(by_id["10:3:r"]["value_mg"], 800)
            self.assertTrue(by_id["10:3:r"]["partial"])
            # Drawn only where ridden: 10-30 m into segment 3 (which starts ~208.5 m east).
            [piece] = by_id["10:3:r"]["pieces"]
            piece_m = sorted(lon * DEG_M for _, lon in piece)
            self.assertAlmostEqual(piece_m[0], 208.5 + 10, delta=1.0)
            self.assertAlmostEqual(piece_m[-1], 208.5 + 30, delta=1.0)
            # Passes without a recorded stretch draw the whole segment.
            [whole] = by_id["10:1:f"]["pieces"]
            self.assertAlmostEqual(max(lon * DEG_M for _, lon in whole) - min(lon * DEG_M for _, lon in whole),
                                   69.5, delta=1.0)
            self.assertEqual(data["impacts"], [
                {"at": [0.0, 0.0002], "time": "2026-12-10T20:00:00Z", "speed_kmh": 18.0}
            ])
            self.assertEqual(by_id["10:0:f"]["name"], "Trail")
            # Forward is drawn south of the eastbound way, reverse north of it.
            self.assertLess(by_id["10:0:f"]["line"][0][0], 0)
            self.assertGreater(by_id["10:0:r"]["line"][0][0], 0)
            # Segment 0 spans ~0-69.5 m east.
            lons_m = [lon * DEG_M for _, lon in by_id["10:0:f"]["line"]]
            self.assertAlmostEqual(min(lons_m), 0, delta=0.5)
            self.assertAlmostEqual(max(lons_m), 69.5, delta=1.0)

            # The public page: a 30 m zone at the west end of the way withholds segment 0 (both
            # directions) and keeps segment 1, which starts ~69.5 m away.
            public_output = root / "public" / "index.html"
            rules = PrivacyRules(zones=(PrivacyZone(0.0, 0.0, 30.0),))
            summary = build_map(network_path, [run], public_output, privacy=rules)
            self.assertTrue(summary["public"])
            self.assertEqual(summary["segment_count"], 2)
            self.assertEqual(summary["withheld_segment_count"], 2)
            page = public_output.read_text(encoding="utf-8")
            data = json.loads(re.search(r"const DATA = (.*);\n", page).group(1))
            self.assertTrue(data["public"])
            self.assertEqual(data["impacts"], [])
            # No pass counts in public, so no passes view either.
            self.assertNotIn("pass_classes", data)
            # The toggle is in the page but hidden, and its display rule must not override that.
            self.assertIn('id="view" role="radiogroup" aria-label="Colour segments by" hidden', page)
            self.assertIn("[hidden] { display: none !important; }", page)
            self.assertEqual({seg["id"] for seg in data["segments"]}, {"10:1:f", "10:3:r"})
            for segment in data["segments"]:
                self.assertEqual(set(segment), set(PUBLIC_SEGMENT_FIELDS))
            self.assertNotIn("2026-12-10", page)
            self.assertNotIn("activit", page.split("const DATA")[0].split("<aside")[1])

    def test_held_rides_are_left_out(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            osm_path = root / "test.osm"
            osm_path.write_text(osm_xml(), encoding="utf-8")
            network_path = build_network(osm_path, root / "network")
            network = Network(network_path)
            version = network.version
            network.close()
            runs = []
            for activity, status in (("kept", "resolved"), ("held", "held"), ("unknown", "resolved")):
                run = root / activity
                run.mkdir()
                row = dict.fromkeys(PASS_COLUMNS, "")
                row.update(
                    network_version=version, activity_id=activity, segment_id="10:0:f", stroke_id=10,
                    segment_index=0, direction="f", start_timestamp="2026-12-10T20:00:00Z",
                    moving_point_count=8, segment_coverage=0.9,
                    mean_log_speed=math.log(REFERENCE_SPEED_M_S), median_log_vib_rms_g=math.log(0.5),
                )
                with (run / "segment_passes.csv").open("w", newline="", encoding="utf-8") as out:
                    writer = csv.DictWriter(out, fieldnames=PASS_COLUMNS)
                    writer.writeheader()
                    writer.writerow(row)
                ratio = 0.5 if activity == "kept" else None
                # A friend's ride is kept; another friend's is held; "unknown" predates contributors.
                contributor = {"kept": 2, "held": 3}.get(activity)
                (run / "ride_setup.json").write_text(json.dumps({
                    "activity_id": activity, "status": status, "sensor": "xiao-1",
                    **({"contributor_id": contributor} if contributor else {}),
                    "setup": {"sensors": [{"sensor": "xiao-1", "wheel_motion_ratio": ratio}]},
                    "setup_fingerprint": "f1" if status == "resolved" else None,
                }), encoding="utf-8")
                runs.append(run)
            summary = build_map(network_path, runs, root / "map.html")
            self.assertEqual(summary["pass_count"], 2)
            self.assertEqual(summary["held_activity_ids"], ["held"])
            self.assertEqual((summary["setup_count"], summary["unknown_setup_count"]), (1, 0))
            self.assertEqual(summary["uncorrected_activity_ids"], ["unknown"])
            self.assertIn("1 ride not scaled to the axle", (root / "map.html").read_text(encoding="utf-8"))
            # The sensor moved half as much as the axle: 500 mg measured is 1,000 mg at the axle.
            # The value stays as measured; the ratio travels with the pass.
            [p] = load_passes(runs[:1], version, motion_ratios={runs[0]: 0.5})
            self.assertAlmostEqual(math.exp(p["log_value"]), 500.0)
            self.assertEqual(p["motion_ratio"], 0.5)
            self.assertAlmostEqual(math.exp(pass_roughness_log(p, ConditionFit(0.0, "none", 1, 0))), 1000.0)
            [p] = load_passes(runs[:1], version)
            self.assertAlmostEqual(math.exp(pass_roughness_log(p, ConditionFit(0.0, "none", 1, 0))), 500.0)

            # The public page needs an area of their own for every contributor it shows: the
            # owner (the ride without a contributor) and contributor 2, not the held contributor 3.
            far = PrivacyArea(50.0, 50.0, 51.0, 51.0)
            with self.assertRaisesRegex(ValueError, r"contributor\(s\) 2,"):
                build_map(network_path, runs, root / "public.html", privacy=PrivacyRules((far,)))
            with self.assertRaisesRegex(ValueError, r"contributor\(s\) 1,"):
                build_map(network_path, runs, root / "public.html",
                          privacy=PrivacyRules((PrivacyArea(50.0, 50.0, 51.0, 51.0, contributor=2),)))
            summary = build_map(network_path, runs, root / "public.html", privacy=PrivacyRules(
                (far,), (PrivacyZone(-50.0, -50.0, 100.0, contributor=2),)))
            self.assertEqual(summary["pass_count"], 2)

    def test_motion_ratio_comes_from_the_rides_own_sensor(self) -> None:
        setup = {"status": "resolved", "sensor": "b", "setup": {"sensors": [
            {"sensor": "a", "wheel_motion_ratio": 0.5}, {"sensor": "b", "wheel_motion_ratio": 0.813}]}}
        self.assertEqual(motion_ratio(setup), 0.813)
        self.assertIsNone(motion_ratio({**setup, "status": "held"}))
        self.assertIsNone(motion_ratio(None))

    def test_public_map_refuses_empty_privacy_zones(self) -> None:
        with self.assertRaises(ValueError):
            build_map(Path("unused.sqlite"), [], Path("unused.html"), privacy=PrivacyRules())

    def test_rejects_passes_from_another_network_version(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            osm_path = root / "test.osm"
            osm_path.write_text(osm_xml(), encoding="utf-8")
            network_path = build_network(osm_path, root / "network")
            run = root / "run"
            run.mkdir()
            row = dict.fromkeys(PASS_COLUMNS, "")
            row.update(network_version="other", segment_id="10:0:f")
            with (run / "segment_passes.csv").open("w", newline="", encoding="utf-8") as out:
                writer = csv.DictWriter(out, fieldnames=PASS_COLUMNS)
                writer.writeheader()
                writer.writerow(row)
            with self.assertRaisesRegex(ValueError, "network other"):
                build_map(network_path, [run], root / "map.html")


if __name__ == "__main__":
    unittest.main()


class PrivacyTests(unittest.TestCase):
    def test_distance_to_polyline_uses_closest_point_on_a_leg(self) -> None:
        zone = PrivacyZone(0.0, 0.0, 10.0)
        # A leg running east 100 m north of the zone centre, from 500 m west to 500 m east.
        north = 100 / DEG_M
        line = [[north, -500 / DEG_M], [north, 500 / DEG_M]]
        self.assertAlmostEqual(distance_to_polyline_m(zone, line), 100.0, delta=0.5)

    def test_area_catches_vertices_and_legs_that_cross_it(self) -> None:
        area = PrivacyArea(south=1.0, west=1.0, north=2.0, east=2.0)
        self.assertTrue(touches_area(area, [[1.5, 1.5], [3.0, 3.0]]))  # starts inside
        self.assertTrue(touches_area(area, [[1.5, 0.0], [1.5, 3.0]]))  # passes straight through
        self.assertTrue(touches_area(area, [[0.0, 0.5], [2.5, 3.0]]))  # cuts a corner region
        self.assertFalse(touches_area(area, [[0.0, 0.0], [0.5, 3.0]]))  # passes south of it
        self.assertFalse(touches_area(area, [[0.0, 2.5], [3.0, 5.5]]))  # diagonal, misses the corner

    def test_load_privacy_rules_validates_and_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "privacy.json"
            with self.assertRaises(ValueError):
                load_privacy_rules(path)  # missing
            for bad in ("not json", "[]", "{}", '{"zones": [], "areas": []}',
                        '{"zones": [{"lat": 1, "lon": 2}]}',
                        '{"zones": [{"lat": 91, "lon": 2, "radius_m": 500}]}',
                        '{"areas": [{"south": 2, "west": 1, "north": 1, "east": 2}]}'):
                path.write_text(bad, encoding="utf-8")
                with self.assertRaises(ValueError, msg=bad):
                    load_privacy_rules(path)
            path.write_text(
                '{"areas": [{"south": 1, "west": -3, "north": 2, "east": -2}],'
                ' "zones": [{"lat": 1.5, "lon": -2.5, "radius_m": 800}]}',
                encoding="utf-8",
            )
            self.assertEqual(
                load_privacy_rules(path),
                PrivacyRules((PrivacyArea(1.0, -3.0, 2.0, -2.0),), (PrivacyZone(1.5, -2.5, 800.0),)),
            )
            # Tagged with the contributor whose home each protects; untagged ones are the owner's.
            path.write_text(
                '{"areas": [{"south": 1, "west": -3, "north": 2, "east": -2},'
                ' {"south": 5, "west": 5, "north": 6, "east": 6, "contributor": 4}],'
                ' "zones": [{"lat": 1.5, "lon": -2.5, "radius_m": 800, "contributor": 7}]}',
                encoding="utf-8",
            )
            rules = load_privacy_rules(path)
            self.assertEqual(rules.areas[1], PrivacyArea(5.0, 5.0, 6.0, 6.0, contributor=4))
            self.assertEqual(rules.contributors, {1, 4, 7})
            for tag in ('0', '-1', '"2"', '1.5', 'true', 'null'):
                path.write_text('{"areas": [{"south": 1, "west": 1, "north": 2, "east": 2, "contributor": %s}]}' % tag,
                                encoding="utf-8")
                with self.assertRaises(ValueError, msg=tag):
                    load_privacy_rules(path)
