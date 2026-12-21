from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pipeline import derived, gold  # noqa: E402
from pipeline.bronze import fit_key  # noqa: E402
from pipeline.network import build_network  # noqa: E402
from pipeline.tests.test_dips import write_elevation  # noqa: E402
from pipeline.tests.test_ingest import fake_process_activity, fake_valhalla  # noqa: E402
from pipeline.tests.test_network import osm_xml  # noqa: E402
from pipeline.tests.test_update import MemoryBucket  # noqa: E402
from pipeline.update import update  # noqa: E402


class GoldTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        osm = self.root / "test.osm"
        osm.write_text(osm_xml(), encoding="utf-8")
        self.bronze, self.derived, self.web = MemoryBucket(), MemoryBucket(), MemoryBucket("randosense-web")
        self.add_ride("123", b"ride one")
        self.network_path = build_network(osm, self.root / "built")
        derived.push_network(self.derived, self.network_path, None, log=lambda _: None)
        self.privacy = self.root / "privacy.json"
        self.privacy.write_text(json.dumps({"areas": [{"south": 10, "west": 10, "north": 11, "east": 11}]}))
        patcher = patch("pipeline.ingest.process_activity", side_effect=fake_process_activity)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.pod = 0

    def add_ride(self, activity_id: str, data: bytes) -> None:
        self.bronze.data[fit_key(activity_id, hashlib.sha256(data).hexdigest())] = data

    def fresh_pod(self) -> Path:
        self.pod += 1
        return self.root / f"pod{self.pod}"

    def run_update(self) -> None:
        update(self.fresh_pod(), self.bronze, self.derived, "http://valhalla", log=lambda _: None,
               post_json=fake_valhalla, valhalla_status={"tileset_last_modified": 1})

    def run_gold(self, **kwargs):
        return gold.build(self.fresh_pod(), self.bronze, self.derived, self.privacy, self.web,
                          log=lambda _: None, **kwargs)

    def test_builds_publishes_then_skips_until_an_input_changes(self) -> None:
        self.run_update()
        self.assertTrue(self.run_gold()["built"])
        self.assertIn("gold/heatmap.html", self.derived.data)
        self.assertIn("gold/manifest.json", self.derived.data)
        self.assertEqual(self.web.puts, ["index.html", "model.html"])
        page = self.web.data["index.html"].decode()
        self.assertIn('"public":true', page)
        self.assertIn("gold/public/model.html", self.derived.data)
        self.assertIn('"page":"model"', self.web.data["model.html"].decode())

        self.derived.downloads.clear()
        self.assertFalse(self.run_gold()["built"])  # nothing changed: no rebuild, no network download
        self.assertFalse(any(k.startswith("network/") for k in self.derived.downloads))

        self.add_ride("124", b"ride two")
        self.run_update()
        self.assertEqual(self.run_gold()["rides"], 2)

        self.privacy.write_text(json.dumps({"areas": [{"south": 20, "west": 20, "north": 21, "east": 21}]}))
        self.assertTrue(self.run_gold()["built"])  # new privacy rules rebuild the public page

    def test_dips_review_map_is_built_once_profiles_exist(self) -> None:
        self.run_update()
        self.run_gold()
        self.assertNotIn("gold/dips.html", self.derived.data)  # no elevation profiles yet
        version = self.network_path.parent.name
        write_elevation(self.network_path.parent / "elevation.sqlite", version, {}, [])
        derived.push_network(self.derived, self.network_path, None, log=lambda _: None)
        self.assertIn(f"network/{version}/elevation.sqlite", self.derived.data)
        self.assertTrue(self.run_gold()["built"])  # new profiles: rebuild
        self.assertIn("No dips on your routes", self.derived.data["gold/dips.html"].decode())
        self.assertIn("No power rides yet.", self.derived.data["gold/calibration.html"].decode())
        self.assertFalse({"dips.html", "calibration.html"} & set(self.web.data))  # private: never published
        manifest = json.loads(self.derived.data["gold/manifest.json"])
        self.assertEqual(manifest["dips"]["on_route"], 0)
        self.assertFalse(self.run_gold()["built"])
        self.bronze.data["weather/123.json"] = b'{"windSpeed": 10}'
        self.assertTrue(self.run_gold()["built"])  # a weather report arriving later rebuilds

    def test_a_ride_garmin_re_served_counts_once(self) -> None:
        self.run_update()
        self.add_ride("123", b"ride one, edited on Garmin")  # newest file for the same activity
        self.run_update()
        output = self.fresh_pod()
        derived.pull_silver(self.derived, output)
        self.assertEqual(len(derived.run_directories(output)), 2)
        result = gold.build(output, self.bronze, self.derived, self.privacy, log=lambda _: None)
        self.assertEqual(result["rides"], 1)

    def test_a_failed_publish_is_retried(self) -> None:
        self.run_update()

        class Down(MemoryBucket):
            def put(self, key: str, data: bytes, content_type: str = "") -> None:
                raise OSError("network down")

        with self.assertRaises(OSError):
            gold.build(self.fresh_pod(), self.bronze, self.derived, self.privacy, Down("randosense-web"),
                       log=lambda _: None)
        self.assertNotIn("gold/manifest.json", self.derived.data)
        self.assertTrue(self.run_gold()["built"])
        self.assertEqual(self.web.puts, ["index.html", "model.html"])

    def test_refuses_without_privacy_rules(self) -> None:
        self.run_update()
        self.privacy.write_text("{}")
        with self.assertRaises(ValueError):
            self.run_gold()
        self.assertEqual(self.web.puts, [])


if __name__ == "__main__":
    unittest.main()
