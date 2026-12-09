from __future__ import annotations

import csv
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pipeline.map_match import (  # noqa: E402
    MATCHED_EDGE_COLUMNS,
    MATCHED_RECORD_COLUMNS,
    VIBRATION_COLUMNS,
)
from pipeline.segments import (  # noqa: E402
    Activity,
    EdgeInfo,
    build_chains,
    build_passes,
    build_segments,
    find_run_directories,
    merge_edge_info,
    pass_row,
)


def info(edge_id: int, length_m: float) -> EdgeInfo:
    return EdgeInfo(edge_id, length_m, "service_other", "paved_smooth", "cycleway", "Trail")


def edge_table(*edges: EdgeInfo) -> dict[int, EdgeInfo]:
    return {edge.edge_id: edge for edge in edges}


def record(
    second: int,
    edge_id: int | None,
    fraction: float | None,
    chunk: int = 0,
    speed: float = 5.0,
    vib_low: float | None = None,
) -> dict[str, str]:
    row = dict.fromkeys(MATCHED_RECORD_COLUMNS, "")
    row.update(
        timestamp=f"2026-11-29T18:41:{second:02d}Z",
        chunk_index=str(chunk),
        speed_m_s=str(speed),
        edge_id="" if edge_id is None else str(edge_id),
        distance_along_edge="" if fraction is None else str(fraction),
        match_type="unmatched" if edge_id is None else "matched",
    )
    if vib_low is not None:
        row["vib_rms_low_g"] = str(vib_low)
    return row


class ChainTests(unittest.TestCase):
    def test_joins_linear_path_and_absorbs_short_edges(self) -> None:
        edges = edge_table(info(1, 100), info(2, 3), info(3, 47), info(4, 2))
        [chain] = build_chains([[1, 2, 3, 4]], edges)
        self.assertEqual([edge.edge_id for edge in chain.edges], [1, 2, 3, 4])
        self.assertEqual(chain.length_m, 152)
        self.assertEqual(chain.bin_count, 2)
        self.assertEqual(chain.bin_length_m, 76)
        self.assertEqual(chain.segment_id(1), "1:1")

    def test_branch_ends_chain(self) -> None:
        edges = edge_table(info(1, 80), info(2, 80), info(3, 80), info(4, 80))
        chains = build_chains([[1, 2, 3], [1, 2, 4]], edges)
        self.assertEqual(
            sorted([edge.edge_id for edge in chain.edges] for chain in chains),
            [[1, 2], [3], [4]],
        )

    def test_merge_point_ends_chain(self) -> None:
        edges = edge_table(info(1, 80), info(2, 80), info(3, 80))
        chains = build_chains([[1, 3], [2, 3]], edges)
        self.assertEqual(len(chains), 3)

    def test_chains_do_not_depend_on_ride_order(self) -> None:
        edges = edge_table(info(1, 80), info(2, 80), info(3, 80), info(4, 80))
        first = build_chains([[1, 2, 3], [2, 3, 4]], edges)
        second = build_chains([[2, 3, 4], [1, 2, 3]], edges)
        self.assertEqual(
            [[edge.edge_id for edge in chain.edges] for chain in first],
            [[edge.edge_id for edge in chain.edges] for chain in second],
        )

    def test_loop_breaks_at_lowest_edge(self) -> None:
        edges = edge_table(info(7, 80), info(5, 80), info(9, 80))
        [chain] = build_chains([[9, 5, 7, 9]], edges)
        self.assertEqual([edge.edge_id for edge in chain.edges], [5, 7, 9])

    def test_keeps_longest_reported_edge_length(self) -> None:
        merged = merge_edge_info([info(1, 40), info(1, 120), info(1, 60)])
        self.assertEqual(merged[1].length_m, 120)


class PassTests(unittest.TestCase):
    def setUp(self) -> None:
        # One 150 m chain (two 75 m segments): 1 (70 m) → 2 (5 m, a junction piece) → 3 (75 m).
        self.chains = build_chains(
            [[1, 2, 3]], edge_table(info(1, 70), info(2, 5), info(3, 75))
        )

    def passes(self, records: list[dict[str, str]]):
        activity = Activity("ride", None, None, [[1, 2, 3]], records)
        return build_passes(activity, self.chains)

    def test_pass_continues_across_short_edge(self) -> None:
        passes = self.passes([
            record(0, 1, 0.8),   # 56 m
            record(1, 2, 0.5),   # 72.5 m
            record(2, 3, 0.0),   # 75 m: second segment
            record(3, 3, 0.5),
        ])
        self.assertEqual([p.segment_id for p in passes], ["1:0", "1:1"])
        self.assertEqual([len(p.points) for p in passes], [2, 2])

    def test_unmatched_record_and_chunk_boundary_end_pass(self) -> None:
        passes = self.passes([
            record(0, 1, 0.1),
            record(1, None, None),
            record(2, 1, 0.3),
            record(3, 1, 0.5, chunk=1),
        ])
        self.assertEqual([p.segment_id for p in passes], ["1:0", "1:0", "1:0"])

    def test_pass_statistics_exclude_stopped_points(self) -> None:
        [segment_pass] = self.passes([
            record(0, 1, 0.0, speed=4.0, vib_low=0.5),
            record(1, 1, 0.1, speed=0.2, vib_low=9.0),  # stopped: excluded
            record(2, 1, 0.75, speed=9.0, vib_low=2.0),
        ])
        row = pass_row("ride", segment_pass)
        self.assertEqual(row["point_count"], 3)
        self.assertEqual(row["moving_point_count"], 2)
        self.assertAlmostEqual(row["mean_log_speed"], (math.log(4.0) + math.log(9.0)) / 2)
        self.assertAlmostEqual(
            row["median_log_vib_rms_low_g"], (math.log(0.5) + math.log(2.0)) / 2
        )
        self.assertIsNone(row["median_log_vib_rms_high_g"])
        self.assertAlmostEqual(row["segment_coverage"], 0.7)


class BuildSegmentsTests(unittest.TestCase):
    def write_run(
        self,
        root: Path,
        activity_id: str,
        path: list[tuple[int, float]],
        records: list[dict[str, str]],
        tileset: int = 1,
    ) -> None:
        run = root / f"{activity_id}-hash"
        run.mkdir()
        (run / "map_match.json").write_text(
            json.dumps({
                "activity_id": activity_id,
                "content_sha256": f"sha-{activity_id}",
                "valhalla_tileset_last_modified": tileset,
            }),
            encoding="utf-8",
        )
        with (run / "matched_edges.csv").open("w", newline="", encoding="utf-8") as out:
            writer = csv.DictWriter(out, fieldnames=MATCHED_EDGE_COLUMNS)
            writer.writeheader()
            for order, (edge_id, length) in enumerate(path):
                writer.writerow({
                    "chunk_index": 0, "edge_order": order, "edge_id": edge_id,
                    "way_id": 1, "length_m": length, "road_class": "service_other",
                    "surface": "paved_smooth", "road_use": "cycleway",
                    "road_names": "Trail",
                })
        with (run / "matched_records.csv").open("w", newline="", encoding="utf-8") as out:
            writer = csv.DictWriter(out, fieldnames=MATCHED_RECORD_COLUMNS)
            writer.writeheader()
            writer.writerows(records)

    def test_builds_shared_segments_for_all_rides(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            # Ride b starts partway along edge 1, so its edge 1 length is partial.
            self.write_run(root, "b", [(1, 30.0), (2, 4.0), (3, 76.0)],
                           [record(0, 1, 0.9), record(1, 3, 0.5)])
            self.write_run(root, "a", [(1, 70.0), (2, 4.0), (3, 76.0)],
                           [record(0, 1, 0.2), record(1, 3, 0.9)])
            out = root / "segments"
            summary = build_segments(find_run_directories(root), out)

            self.assertEqual(summary["edge_count"], 3)
            self.assertEqual(summary["chain_count"], 1)
            self.assertEqual(summary["segment_count"], 2)
            self.assertEqual(summary["short_segment_count"], 0)
            self.assertEqual(list(summary["activities"]), ["a", "b"])

            with (out / "segments.csv").open(newline="", encoding="utf-8") as segments_file:
                segments = list(csv.DictReader(segments_file))
            self.assertEqual([s["segment_id"] for s in segments], ["1:0", "1:1"])
            self.assertEqual([s["length_m"] for s in segments], ["75.0", "75.0"])
            self.assertEqual(segments[0]["edge_ids"], "1|2|3")  # edge 3 starts at 74 m
            self.assertEqual(segments[1]["edge_ids"], "3")

            with (out / "segment_passes.csv").open(newline="", encoding="utf-8") as passes_file:
                passes = list(csv.DictReader(passes_file))
            self.assertEqual(
                [(p["activity_id"], p["segment_id"]) for p in passes],
                [("a", "1:0"), ("a", "1:1"), ("b", "1:0"), ("b", "1:1")],
            )

            # Re-running over the same inputs (with the output inside the root) is repeatable.
            again = build_segments(find_run_directories(root), out)
            self.assertEqual(again, summary)

    def test_rejects_mixed_tilesets(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            self.write_run(root, "a", [(1, 80.0)], [record(0, 1, 0.5)], tileset=1)
            self.write_run(root, "b", [(1, 80.0)], [record(0, 1, 0.5)], tileset=2)
            with self.assertRaisesRegex(ValueError, "different Valhalla tilesets"):
                build_segments(find_run_directories(root), root / "segments")


if __name__ == "__main__":
    unittest.main()
