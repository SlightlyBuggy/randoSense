from __future__ import annotations

import csv
import json
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pipeline.map_match import (  # noqa: E402
    MAX_GAP_S,
    VIBRATION_COLUMNS,
    TracePoint,
    ValhallaError,
    map_match_run,
    parse_trace_attributes,
    split_chunks,
)
from pipeline.process_activity import parse_utc_timestamp  # noqa: E402

START = parse_utc_timestamp("2026-11-29T18:41:01Z")


def point(second: float) -> TracePoint:
    return TracePoint(
        timestamp=START + timedelta(seconds=second),
        latitude=37.4,
        longitude=-99.75,
        speed_m_s=5.0,
        vibration=dict.fromkeys(VIBRATION_COLUMNS),
    )


class ChunkTests(unittest.TestCase):
    def test_splits_only_on_gaps_longer_than_limit(self) -> None:
        points = [point(0), point(1), point(1 + MAX_GAP_S), point(2 + 2 * MAX_GAP_S)]
        chunks = split_chunks(points)
        self.assertEqual([len(chunk) for chunk in chunks], [3, 1])


class ParseTests(unittest.TestCase):
    def test_parses_edges_and_unmatched_points(self) -> None:
        response: dict[str, Any] = {
            "edges": [
                {"id": 42, "way_id": 9, "length": 0.15, "road_class": "residential",
                 "names": ["Main St", "KS 7"]},
                {"id": 43, "way_id": 9, "length": 0.002},
            ],
            "matched_points": [
                {"type": "matched", "lat": 37.4, "lon": -99.7, "edge_index": 0,
                 "distance_along_edge": 0.7, "distance_from_trace_point": 2.5},
                {"type": "unmatched", "lat": 37.4, "lon": -99.7, "edge_index": 4294967295},
            ],
        }
        result = parse_trace_attributes(response, 2)
        self.assertEqual([edge.edge_id for edge in result.edges], [42, 43])
        self.assertEqual(result.edges[0].length_m, 150.0)
        self.assertEqual(result.edges[0].names, "Main St; KS 7")
        self.assertEqual(result.matches[0].edge.edge_id, 42)
        self.assertEqual(result.matches[0].distance_along_edge, 0.7)
        self.assertEqual(result.matches[1].match_type, "unmatched")
        self.assertIsNone(result.matches[1].edge)

    def test_rejects_point_count_mismatch(self) -> None:
        with self.assertRaises(ValhallaError):
            parse_trace_attributes({"edges": [], "matched_points": []}, 1)


class MapMatchRunTests(unittest.TestCase):
    def test_writes_records_and_edge_path_and_survives_unmatched_chunk(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            run = Path(temp_dir)
            (run / "manifest.json").write_text(
                json.dumps({"activity_id": "ride", "content_sha256": "abc"}), encoding="utf-8"
            )
            with (run / "silver_records.csv").open("w", newline="", encoding="utf-8") as out:
                writer = csv.writer(out)
                writer.writerow(
                    ["timestamp", "latitude_deg", "longitude_deg", "speed_m_s", "vib_rms_low_g"]
                )
                writer.writerow(["2026-11-29T18:41:01Z", "37.4", "-99.75", "5", "0.8"])
                writer.writerow(["2026-11-29T18:41:02Z", "37.4001", "-99.75", "5", ""])
                writer.writerow(["2026-11-29T18:41:03Z", "", "", "5", ""])  # no GPS
                writer.writerow(["2026-11-29T18:45:00Z", "38.0", "-100.0", "5", ""])
                writer.writerow(["2026-11-29T18:45:01Z", "38.0001", "-100.0", "5", ""])

            requests: list[dict[str, Any]] = []

            def fake_post(url: str, payload: dict[str, Any]) -> dict[str, Any]:
                self.assertTrue(url.endswith("/trace_attributes"))
                requests.append(payload)
                if len(requests) == 2:
                    raise ValhallaError("No suitable edges near location")
                return {
                    "edges": [
                        {"id": 5, "way_id": 50, "length": 0.05},
                        {"id": 6, "way_id": 50, "length": 0.003},
                    ],
                    "matched_points": [
                        {"type": "matched", "edge_index": 0, "distance_along_edge": 0.2},
                        {"type": "matched", "edge_index": 0, "distance_along_edge": 0.6},
                    ],
                }

            summary = map_match_run(run, "http://valhalla", fake_post, status={"version": "3.9"})

            self.assertEqual(len(requests), 2)
            self.assertEqual(requests[0]["costing"], "bicycle")
            self.assertEqual(summary["silver_record_count"], 5)
            self.assertEqual(summary["gps_point_count"], 4)
            self.assertEqual(summary["failed_chunk_count"], 1)
            self.assertEqual(summary["matched_point_count"], 2)
            self.assertEqual(summary["matched_edge_count"], 2)
            self.assertEqual(summary["valhalla_version"], "3.9")

            with (run / "matched_records.csv").open(newline="", encoding="utf-8") as records_file:
                records = list(csv.DictReader(records_file))
            self.assertEqual([r["match_type"] for r in records],
                             ["matched", "matched", "unmatched", "unmatched"])
            self.assertEqual([r["chunk_index"] for r in records], ["0", "0", "1", "1"])
            self.assertEqual(records[0]["edge_id"], "5")
            self.assertEqual(records[0]["vib_rms_low_g"], "0.8")
            self.assertEqual(records[0]["speed_m_s"], "5.0")

            with (run / "matched_edges.csv").open(newline="", encoding="utf-8") as edges_file:
                edges = list(csv.DictReader(edges_file))
            self.assertEqual([(e["chunk_index"], e["edge_id"]) for e in edges],
                             [("0", "5"), ("0", "6")])
            self.assertEqual(edges[1]["length_m"], "3.0")


if __name__ == "__main__":
    unittest.main()
