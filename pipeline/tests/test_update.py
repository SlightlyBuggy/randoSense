from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pipeline import derived  # noqa: E402
from pipeline.bronze import fit_key  # noqa: E402
from pipeline.network import build_network  # noqa: E402
from pipeline.tests.test_ingest import fake_process_activity, fake_valhalla  # noqa: E402
from pipeline.tests.test_network import osm_xml  # noqa: E402
from pipeline.update import update  # noqa: E402


class MemoryBucket:
    """The parts of pipeline.r2.Bucket the pipeline uses, in memory."""

    def __init__(self, bucket: str = "memory") -> None:
        self.bucket = bucket
        self.data: dict[str, bytes] = {}
        self.downloads: list[str] = []
        self.puts: list[str] = []

    def objects(self, prefix: str = "") -> list[dict]:
        return [{"key": k, "size": len(v), "last_modified": "2026-12-15T00:00:00Z",
                 "etag": hashlib.md5(v).hexdigest()}  # noqa: S324
                for k, v in sorted(self.data.items()) if k.startswith(prefix)]

    def list(self, prefix: str = "") -> list[str]:
        return [o["key"] for o in self.objects(prefix)]

    def get(self, key: str) -> bytes | None:
        return self.data.get(key)

    def put(self, key: str, data: bytes, content_type: str = "") -> None:
        self.puts.append(key)
        self.data[key] = data

    def delete(self, key: str) -> None:
        self.data.pop(key, None)

    def download(self, key: str, path: Path) -> bool:
        if key not in self.data:
            return False
        self.downloads.append(key)
        path.write_bytes(self.data[key])
        return True


class UpdateTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        osm = self.root / "test.osm"
        osm.write_text(osm_xml(), encoding="utf-8")
        network_path = build_network(osm, self.root / "built")
        self.bronze, self.derived = MemoryBucket(), MemoryBucket()
        ride = b"ride one"
        self.bronze.data[fit_key("123", hashlib.sha256(ride).hexdigest())] = ride
        self.version = derived.push_network(self.derived, network_path, None, log=lambda _: None)
        self.derived.puts.clear()
        patcher = patch("pipeline.ingest.process_activity", side_effect=fake_process_activity)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_update(self, output: Path, derived_bucket=None):
        return update(output, self.bronze, derived_bucket, "http://valhalla", log=lambda _: None,
                      post_json=fake_valhalla, valhalla_status={"tileset_last_modified": 1})

    def test_a_fresh_pod_skips_current_steps_and_does_not_fetch_the_network(self) -> None:
        [first] = self.run_update(self.root / "pod1", self.derived)
        self.assertEqual(first.steps["segments"], "ran")
        network_key = f"network/{self.version}/network.sqlite"
        self.assertEqual(self.derived.downloads, [network_key])
        pushed = {k for k in self.derived.puts if k.startswith("silver/")}
        self.assertIn(f"silver/{first.run_directory.name}/segment_passes.csv", pushed)

        self.derived.downloads.clear()
        self.derived.puts.clear()
        [second] = self.run_update(self.root / "pod2", self.derived)  # nothing local: a new pod
        self.assertEqual((second.steps["silver"], second.steps["map_match"], second.steps["segments"]),
                         ("current", "current", "current"))
        self.assertNotIn(network_key, self.derived.downloads)
        self.assertEqual(self.derived.puts, [])

    def test_locally_it_writes_only_to_the_output_directory(self) -> None:
        output = self.root / "local"
        derived.pull_network(self.derived, output)
        self.derived.downloads.clear()
        [result] = self.run_update(output)
        self.assertEqual(result.steps["segments"], "ran")
        self.assertTrue((output / "bronze" / "123_ACTIVITY.fit").exists())
        self.assertEqual((self.derived.puts, self.derived.downloads), ([], []))


class DerivedTests(unittest.TestCase):
    def test_push_only_what_changed_and_pull_valhalla_with_its_tileset_time(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            tiles = Path(temp) / "tiles"
            tiles.mkdir()
            for name in derived.VALHALLA_FILES:
                (tiles / name).write_bytes(name.encode())
            os.utime(tiles / derived.TILE_FILE, (1796821365, 1796821365))
            bucket = MemoryBucket()
            self.assertEqual(derived.push_valhalla(bucket, tiles, log=lambda _: None), 1796821365)
            self.assertEqual(len(bucket.puts), len(derived.VALHALLA_FILES))
            bucket.puts.clear()
            derived.push_valhalla(bucket, tiles, log=lambda _: None)
            self.assertEqual(bucket.puts, [])

            served = Path(temp) / "served"
            self.assertEqual(derived.pull_valhalla(bucket, served, log=lambda _: None), 1796821365)
            self.assertEqual(int((served / derived.TILE_FILE).stat().st_mtime), 1796821365)
            self.assertEqual((served / "valhalla.json").read_bytes(), b"valhalla.json")

    def test_refuses_a_corrupted_download(self) -> None:
        class Corrupting(MemoryBucket):
            def download(self, key: str, path: Path) -> bool:
                path.write_bytes(b"garbled")
                return True

        bucket = Corrupting()
        bucket.data["silver/1-" + "0" * 64 + "/manifest.json"] = b"{}"
        with tempfile.TemporaryDirectory() as temp, self.assertRaises(ValueError):
            derived.pull_silver(bucket, Path(temp))


if __name__ == "__main__":
    unittest.main()
