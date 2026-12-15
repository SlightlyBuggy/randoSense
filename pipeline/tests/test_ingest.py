from __future__ import annotations

import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pipeline.ingest import ingest  # noqa: E402
from pipeline.network import build_network  # noqa: E402
from pipeline.process_activity import (  # noqa: E402
    MANIFEST_SCHEMA_VERSION,
    default_activity_id,
    source_hashes,
)
from pipeline.tests.test_network import DEG_M, osm_xml  # noqa: E402


def fake_process_activity(fit_path: Path, packet_csv: Path | None, output_root: Path,
                          activity_id: str) -> Path:
    """Stand-in for FIT parsing: four eastbound records on test stroke 10."""
    if fit_path.read_bytes() == b"corrupt":
        raise ValueError("not a FIT file")
    fit_sha256, _, content_hash = source_hashes(fit_path, packet_csv)
    run = output_root / f"{activity_id}-{content_hash}"
    run.mkdir(parents=True, exist_ok=True)
    (run / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": MANIFEST_SCHEMA_VERSION,
                "activity_id": activity_id,
                "content_sha256": content_hash,
                "source_fit_sha256": fit_sha256,
            }
        ),
        encoding="utf-8",
    )
    with (run / "silver_records.csv").open("w", newline="", encoding="utf-8") as out:
        writer = csv.writer(out)
        writer.writerow(["timestamp", "latitude_deg", "longitude_deg", "speed_m_s"])
        for i in range(4):
            writer.writerow([f"2026-11-29T18:41:0{i}Z", "0.0", str((10 + 10 * i) / DEG_M), "5"])
    return run


def fake_valhalla(url: str, payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "edges": [{"id": 1, "way_id": 10, "length": 0.111}],
        "matched_points": [
            {"type": "matched", "edge_index": 0, "lat": point["lat"], "lon": point["lon"],
             "distance_along_edge": 0.0}
            for point in payload["shape"]
        ],
    }


class IngestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        osm_path = self.root / "test.osm"
        osm_path.write_text(osm_xml(), encoding="utf-8")
        self.network_path = build_network(osm_path, self.root / "network")
        self.output = self.root / "output"
        self.fit = self.root / "123_ACTIVITY.fit"
        self.fit.write_bytes(b"ride one")
        patcher = patch("pipeline.ingest.process_activity", side_effect=fake_process_activity)
        self.process_activity = patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.temp_dir.cleanup)

    def run_ingest(self, fit_paths: list[Path], tileset: int = 1, **kwargs: Any):
        return ingest(
            fit_paths,
            output_root=self.output,
            network_path=self.network_path,
            valhalla_url="http://valhalla",
            post_json=fake_valhalla,
            valhalla_status={"version": "3.9", "tileset_last_modified": tileset},
            **kwargs,
        )

    def test_garmin_filename_gives_activity_number(self) -> None:
        self.assertEqual(default_activity_id(Path("10000000001_ACTIVITY.fit")), "10000000001")
        self.assertEqual(default_activity_id(Path("morning-ride.fit")), "morning-ride")

    def test_runs_all_steps_then_skips_current_ones(self) -> None:
        [first] = self.run_ingest([self.fit])
        self.assertIsNone(first.error)
        self.assertEqual(first.activity_id, "123")
        self.assertEqual(first.steps, {"silver": "ran", "map_match": "ran", "segments": "ran", "setup": "skipped (no database)"})
        with (first.run_directory / "segment_passes.csv").open(newline="", encoding="utf-8") as f:
            self.assertEqual([r["segment_id"] for r in csv.DictReader(f)], ["10:0:f"])

        [second] = self.run_ingest([self.fit])
        self.assertEqual(
            second.steps, {"silver": "current", "map_match": "current", "segments": "current", "setup": "skipped (no database)"}
        )
        self.assertEqual(self.process_activity.call_count, 1)

    def test_new_tileset_rematches_but_unchanged_matches_skip_segments(self) -> None:
        self.run_ingest([self.fit], tileset=1)
        [result] = self.run_ingest([self.fit], tileset=2)
        self.assertEqual(
            result.steps, {"silver": "current", "map_match": "ran", "segments": "current", "setup": "skipped (no database)"}
        )

    def test_changed_fit_gets_new_run_directory(self) -> None:
        [first] = self.run_ingest([self.fit])
        self.fit.write_bytes(b"ride one, re-downloaded with edits")
        [second] = self.run_ingest([self.fit])
        self.assertNotEqual(first.run_directory, second.run_directory)
        self.assertEqual(second.steps["silver"], "ran")

    def test_force_reruns_everything(self) -> None:
        self.run_ingest([self.fit])
        [result] = self.run_ingest([self.fit], force=True)
        self.assertEqual(result.steps, {"silver": "ran", "map_match": "ran", "segments": "ran", "setup": "skipped (no database)"})

    def test_failure_is_reported_and_other_activities_continue(self) -> None:
        corrupt = self.root / "999_ACTIVITY.fit"
        corrupt.write_bytes(b"corrupt")
        bad, good = self.run_ingest([corrupt, self.fit])
        self.assertIn("not a FIT file", bad.error)
        self.assertIsNone(good.error)
        self.assertEqual(good.steps["segments"], "ran")

    def test_single_file_options_need_one_file(self) -> None:
        with self.assertRaisesRegex(ValueError, "single FIT file"):
            self.run_ingest([self.fit, self.fit], activity_id="x")


if __name__ == "__main__":
    unittest.main()
