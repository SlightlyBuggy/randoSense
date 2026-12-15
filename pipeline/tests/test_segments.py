from __future__ import annotations

import csv
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pipeline.map_match import MATCHED_RECORD_COLUMNS  # noqa: E402
from pipeline.network import Network, build_network  # noqa: E402
from pipeline.segments import build_passes, pass_row, place_records, segment_run  # noqa: E402
from pipeline.tests.test_network import DEG_M, osm_xml  # noqa: E402

# Stroke 10 runs east along the equator from lon 0 to lon 0.0025 (~278 m, 4 segments of ~69.5 m).


def record(
    second: int,
    lon: float | None,
    way_id: int | None = 10,
    lat: float = 0.0,
    chunk: int = 0,
    speed: float = 5.0,
    vib_low: float | None = None,
) -> dict[str, str]:
    row = dict.fromkeys(MATCHED_RECORD_COLUMNS, "")
    row.update(
        timestamp=f"2026-11-29T18:41:{second:02d}Z",
        chunk_index=str(chunk),
        speed_m_s=str(speed),
        match_type="unmatched" if lon is None else "matched",
    )
    if lon is not None:
        row.update(
            way_id=str(way_id),
            matched_latitude_deg=str(lat),
            matched_longitude_deg=str(lon),
        )
    if vib_low is not None:
        row["vib_rms_low_g"] = str(vib_low)
    return row


def metres(lon_m: float) -> float:
    """Longitude (degrees) of a point `lon_m` metres east along the equator."""
    return lon_m / DEG_M


def way_at(lon_m: float) -> int:
    """Way of stroke 10 at a distance east: 10 (0-111 m), bridge 11 (111-113 m), 12 after."""
    return 10 if lon_m < 111.2 else (11 if lon_m < 113.4 else 12)


class SegmentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.temp_dir = tempfile.TemporaryDirectory()
        root = Path(cls.temp_dir.name)
        osm_path = root / "test.osm"
        osm_path.write_text(osm_xml(), encoding="utf-8")
        cls.network = Network(build_network(osm_path, root / "network"))

    @classmethod
    def tearDownClass(cls) -> None:
        cls.network.close()
        cls.temp_dir.cleanup()

    def passes(self, records: list[dict[str, str]]):
        placed, _ = place_records(records, self.network)
        return build_passes(placed)

    def test_ride_across_short_bridge_stays_on_one_stroke(self) -> None:
        # 10 m steps from 100 m to 180 m cross way 10 -> bridge 11 -> way 12.
        positions = [100 + 10 * i for i in range(9)]
        positions[1] = 112  # on the bridge
        records = [record(i, metres(m), way_id=way_at(m)) for i, m in enumerate(positions)]
        passes = self.passes(records)
        # Segment boundaries are at ~69.5 m intervals: 139 m separates segments 1 and 2.
        self.assertEqual([p.segment_id for p in passes], ["10:1:f", "10:2:f"])
        self.assertEqual([len(p.points) for p in passes], [4, 5])

    def covered(self, records):
        return [
            (p.segment_id, row["covered_from_m"], row["covered_to_m"], row["segment_coverage"])
            for p in self.passes(records)
            for row in [pass_row("v1", "ride", p)]
        ]

    def test_covered_stretch_reaches_boundaries_the_ride_crossed(self) -> None:
        # Eastbound from 40 m to 100 m: crosses the 69.5 m boundary between segments 0 and 1.
        records = [record(i, metres(40 + 10 * i)) for i in range(7)]
        [(first, f0, t0, c0), (second, f1, t1, c1)] = self.covered(records)
        length = self.network.stroke(10).segment_length_m
        self.assertEqual((first, second), ("10:0:f", "10:1:f"))
        self.assertAlmostEqual(f0, 40, delta=0.1)
        self.assertAlmostEqual(t0, length, delta=0.01)  # left across the boundary
        self.assertEqual(f1, 0.0)                        # entered across it
        self.assertAlmostEqual(t1, 100 - length, delta=0.1)
        self.assertAlmostEqual(c0 + c1, 60 / length, delta=0.01)

    def test_westbound_crossing_reaches_the_boundary_from_the_other_side(self) -> None:
        records = [record(i, metres(100 - 10 * i)) for i in range(7)]
        [(first, f1, t1, _), (second, f0, t0, _)] = self.covered(records)
        length = self.network.stroke(10).segment_length_m
        self.assertEqual((first, second), ("10:1:r", "10:0:r"))
        self.assertEqual(f1, 0.0)                        # left segment 1 across its start
        self.assertAlmostEqual(t1, 100 - length, delta=0.1)
        self.assertAlmostEqual(f0, 40, delta=0.1)
        self.assertAlmostEqual(t0, length, delta=0.01)  # entered segment 0 across its end

    def test_turning_off_partway_covers_only_the_ridden_stretch(self) -> None:
        # Rides 50-90 m, then the trace leaves the network (unplaced): no boundary crossed after.
        records = [record(i, metres(50 + 10 * i)) for i in range(5)] + [record(5, None)]
        rows = self.covered(records)
        length = self.network.stroke(10).segment_length_m
        self.assertEqual(rows[1][0], "10:1:f")
        self.assertEqual(rows[1][1], 0.0)
        self.assertAlmostEqual(rows[1][2], 90 - length, delta=0.1)
        self.assertLess(rows[1][3], 0.5)

    def test_westbound_ride_uses_reverse_segments(self) -> None:
        records = [record(i, metres(60 - 10 * i)) for i in range(4)]
        passes = self.passes(records)
        self.assertEqual([p.segment_id for p in passes], ["10:0:r"])

    def test_stopped_points_take_neighbouring_direction(self) -> None:
        positions = [20, 30, 40, 40, 40, 40, 40, 40, 40, 40, 50]
        records = [
            record(i, metres(m), speed=0.0 if 3 <= i <= 9 else 5.0)
            for i, m in enumerate(positions)
        ]
        passes = self.passes(records)
        self.assertEqual([p.segment_id for p in passes], ["10:0:f"])
        self.assertEqual(len(passes[0].points), len(positions))

    def test_fully_stationary_run_is_not_placed_in_a_segment(self) -> None:
        records = [record(i, metres(40), speed=0.0) for i in range(5)]
        self.assertEqual(self.passes(records), [])

    def test_unplaced_records_and_chunks_end_passes(self) -> None:
        records = [
            record(0, metres(10)), record(1, metres(20)),
            record(2, None),                                  # unmatched
            record(3, metres(30)), record(4, metres(40)),
            record(5, metres(50), way_id=999),               # way not in network
            record(6, metres(55)), record(7, metres(60)),
            record(8, metres(62), lat=0.001),                # 111 m off the way
            record(9, metres(64), chunk=1), record(10, metres(66), chunk=1),
        ]
        placed, counts = place_records(records, self.network)
        self.assertEqual(
            counts,
            {"unmatched": 1, "too_far_from_trace": 0, "way_not_in_network": 1, "too_far_from_way": 1},
        )
        passes = build_passes(placed)
        self.assertEqual([len(p.points) for p in passes], [2, 2, 2, 2])
        self.assertTrue(all(p.segment_id == "10:0:f" for p in passes))

    def test_matches_far_from_the_gps_position_are_not_placed(self) -> None:
        # Valhalla put records 2-3 on this way while the GPS was 20+ m away: a wrong road.
        records = [record(i, metres(10 + 10 * i)) for i in range(6)]
        records[2]["distance_from_trace_m"] = "24.0"
        records[3]["distance_from_trace_m"] = "49.3"
        records[4]["distance_from_trace_m"] = "15.0"  # at the limit: kept
        placed, counts = place_records(records, self.network)
        self.assertEqual(counts["too_far_from_trace"], 2)
        self.assertEqual([p is None for p in placed], [False, False, True, True, False, False])
        self.assertEqual([len(p.points) for p in build_passes(placed)], [2, 2])

    def test_pass_statistics_exclude_stopped_points(self) -> None:
        records = [
            record(0, metres(5), speed=4.0, vib_low=0.5),
            record(1, metres(6), speed=0.2, vib_low=9.0),  # stopped: excluded from stats
            record(2, metres(40), speed=9.0, vib_low=2.0),
        ]
        [segment_pass] = self.passes(records)
        row = pass_row("v1", "ride", segment_pass)
        self.assertEqual(row["segment_id"], "10:0:f")
        self.assertEqual(row["point_count"], 3)
        self.assertEqual(row["moving_point_count"], 2)
        self.assertAlmostEqual(row["mean_log_speed"], (math.log(4.0) + math.log(9.0)) / 2)
        self.assertAlmostEqual(
            row["median_log_vib_rms_low_g"], (math.log(0.5) + math.log(2.0)) / 2
        )
        self.assertIsNone(row["median_log_vib_rms_high_g"])
        self.assertAlmostEqual(row["segment_coverage"], 35 / row["segment_length_m"], places=2)

    def test_pass_statistics_count_each_packet_once(self) -> None:
        def v1(second, lon_m, seq, low, high, peak, clipped="False"):
            row = record(second, metres(lon_m), vib_low=low)
            row.update(
                vib_rms_high_g=str(high), packet_seq=str(seq), peak_accel_g=str(peak),
                imu_clipped=clipped,
            )
            return row

        records = [
            v1(0, 5, 41, 0.3, 0.4, 2.0),
            v1(1, 10, 41, 0.3, 0.4, 2.0),  # the same packet recorded again
            v1(2, 15, 43, 0.6, 0.8, 16.0, clipped="True"),
            v1(3, 20, 44, 0.9, 1.2, 3.0),
        ]
        [segment_pass] = self.passes(records)
        row = pass_row("v1", "ride", segment_pass)
        self.assertEqual(row["moving_point_count"], 4)
        self.assertEqual(row["packet_count"], 3)
        # Totals 0.5, 1.0, 1.5 g: the repeat would have pulled the median down to 0.75.
        self.assertAlmostEqual(row["median_log_vib_rms_g"], math.log(1.0))
        self.assertAlmostEqual(row["max_peak_accel_g"], 16.0)
        self.assertEqual(row["clipped_packet_count"], 1)

    def test_segment_run_writes_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            run = Path(temp_dir)
            (run / "map_match.json").write_text(
                json.dumps({"activity_id": "ride", "content_sha256": "abc"}), encoding="utf-8"
            )
            with (run / "matched_records.csv").open("w", newline="", encoding="utf-8") as out:
                writer = csv.DictWriter(out, fieldnames=MATCHED_RECORD_COLUMNS)
                writer.writeheader()
                writer.writerows([record(i, metres(10 + 20 * i)) for i in range(6)])

            summary = segment_run(run, self.network)
            self.assertEqual(summary["network_version"], self.network.version)
            self.assertEqual(summary["placed_count"], 6)
            self.assertEqual(summary["segment_pass_count"], 2)

            with (run / "segment_passes.csv").open(newline="", encoding="utf-8") as passes_file:
                rows = list(csv.DictReader(passes_file))
            self.assertEqual([r["segment_id"] for r in rows], ["10:0:f", "10:1:f"])
            self.assertEqual({r["network_version"] for r in rows}, {self.network.version})

            # Re-running gives the same result.
            self.assertEqual(segment_run(run, self.network), summary)


if __name__ == "__main__":
    unittest.main()
