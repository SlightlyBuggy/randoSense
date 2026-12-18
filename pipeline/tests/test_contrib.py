from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pipeline import contrib, derived, gold, heatmap  # noqa: E402
from pipeline.bronze import fit_key as bronze_key  # noqa: E402
from pipeline.heatmap import ride_passes  # noqa: E402
from pipeline.network import build_network  # noqa: E402
from pipeline.tests.test_ingest import fake_process_activity, fake_valhalla  # noqa: E402
from pipeline.tests.test_network import osm_xml  # noqa: E402
from pipeline.tests.test_update import MemoryBucket  # noqa: E402
from pipeline.update import update  # noqa: E402


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class LayoutTests(unittest.TestCase):
    def test_keys_and_activity_ids_round_trip(self) -> None:
        key = contrib.fit_key(2, "20261221T150000Z", sha(b"x"))
        self.assertEqual(key, f"fit/2/20261221T150000Z/{sha(b'x')}.fit")
        self.assertEqual(contrib.parse_fit_key(key), (2, "20261221T150000Z", sha(b"x")))
        self.assertEqual(contrib.activity_id(2, "20261221T150000Z"), "c2-20261221T150000Z")
        self.assertEqual(contrib.contributor_of("c2-20261221T150000Z"), 2)
        self.assertEqual(contrib.contributor_of("c12-a.b"), 12)

    def test_garmin_activity_ids_are_the_owners(self) -> None:
        for activity_id in ("10000000002", "ride1", "c-1", "c0-x", "cx-1"):
            self.assertEqual(contrib.contributor_of(activity_id), 1, activity_id)

    def test_refuses_owner_files_and_unsafe_ride_ids(self) -> None:
        with self.assertRaises(ValueError):
            contrib.fit_key(1, "ride", sha(b"x"))
        for ride_id in ("../2", "a/b", "a-b", "", ".hidden"):
            with self.assertRaises(ValueError, msg=ride_id):
                contrib.fit_key(2, ride_id, sha(b"x"))
        for key in ("fit/2/ride/short.fit", f"fit/2/a/b/{sha(b'x')}.fit", f"fit/0/ride/{sha(b'x')}.fit"):
            self.assertIsNone(contrib.parse_fit_key(key), key)


class PullTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.destination = Path(temp.name) / "contrib"
        self.bucket = MemoryBucket("randosense-contrib")
        self.log: list[str] = []

    def add(self, contributor: int, ride_id: str, data: bytes, modified: str = "2026-12-15T00:00:00Z") -> str:
        key = f"fit/{contributor}/{ride_id}/{sha(data)}.fit"
        self.bucket.data[key] = data
        self.bucket.modified = {**getattr(self.bucket, "modified", {}), key: modified}
        return key

    def pull(self) -> dict[str, int]:
        return contrib.pull(self.bucket, self.destination, self.log.append)

    def test_mirrors_the_bucket(self) -> None:
        self.add(2, "rideA", b"a")
        self.add(3, "rideB", b"b")
        self.add(1, "mine", b"owner")  # never pulled: the owner's rides come from bronze
        self.bucket.data["fit/2/notes.txt"] = b"junk"
        self.assertEqual(self.pull(), {"activities": 2, "pulled": 2, "unchanged": 0, "removed": 0})
        self.assertEqual(sorted(p.name for p in self.destination.iterdir()), ["c2-rideA.fit", "c3-rideB.fit"])
        self.assertEqual(sum("skipped" in line for line in self.log), 2)

        self.assertEqual(self.pull()["unchanged"], 2)
        for key in [k for k in self.bucket.data if k.startswith("fit/3/")]:
            del self.bucket.data[key]
        self.assertEqual(self.pull()["removed"], 1)
        self.assertEqual([p.name for p in self.destination.iterdir()], ["c2-rideA.fit"])

    def test_the_newest_upload_of_a_ride_wins(self) -> None:
        objects = self.bucket.objects

        def with_times(prefix: str = "") -> list[dict]:
            return [{**o, "last_modified": self.bucket.modified[o["key"]]} for o in objects(prefix)]

        self.bucket.objects = with_times  # type: ignore[method-assign]
        self.add(2, "rideA", b"first", "2026-12-15T00:00:00Z")
        self.add(2, "rideA", b"second", "2026-12-16T00:00:00Z")
        self.pull()
        self.assertEqual((self.destination / "c2-rideA.fit").read_bytes(), b"second")
        self.assertEqual(contrib.newest_hashes(self.bucket, self.log.append), {"c2-rideA": sha(b"second")})

    def test_refuses_a_corrupted_download(self) -> None:
        key = self.add(2, "rideA", b"a")
        self.bucket.data[key] = b"tampered"
        with self.assertRaises(ValueError):
            self.pull()


class ContributorRidesTests(unittest.TestCase):
    """update and gold with the owner's ride in bronze and a friend's in the contributor bucket."""

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        osm = self.root / "test.osm"
        osm.write_text(osm_xml(), encoding="utf-8")
        self.bronze, self.derived = MemoryBucket("randosense-bronze"), MemoryBucket("randosense-derived")
        self.contrib, self.web = MemoryBucket("randosense-contrib"), MemoryBucket("randosense-web")
        self.bronze.data[bronze_key("123", sha(b"mine"))] = b"mine"
        self.contrib.data[contrib.fit_key(2, "rideA", sha(b"theirs"))] = b"theirs"
        derived.push_network(self.derived, build_network(osm, self.root / "built"), None, log=lambda _: None)
        self.privacy = self.root / "privacy.json"
        self.privacy.write_text(json.dumps({"areas": [
            {"south": 10, "west": 10, "north": 11, "east": 11},
            {"south": 20, "west": 20, "north": 21, "east": 21, "contributor": 2},
        ]}))
        patcher = patch("pipeline.ingest.process_activity", side_effect=fake_process_activity)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.pod = 0

    def fresh_pod(self) -> Path:
        self.pod += 1
        return self.root / f"pod{self.pod}"

    def run_update(self, output: Path | None = None):
        return update(output or self.fresh_pod(), self.bronze, self.derived, "http://valhalla",
                      log=lambda _: None, contrib_bucket=self.contrib,
                      post_json=fake_valhalla, valhalla_status={"tileset_last_modified": 1})

    def run_gold(self):
        return gold.build(self.fresh_pod(), self.bronze, self.derived, self.privacy, self.web,
                          log=lambda _: None, contrib_bucket=self.contrib)

    def test_contributor_rides_get_their_own_runs_in_silver(self) -> None:
        results = {r.activity_id: r for r in self.run_update()}
        self.assertEqual(sorted(results), ["123", "c2-rideA"])
        self.assertIsNone(results["c2-rideA"].error)
        self.assertTrue(results["c2-rideA"].run_directory.name.startswith("c2-rideA-"))
        self.assertTrue(any(k.startswith("silver/c2-rideA-") for k in self.derived.data))

    def test_without_a_database_a_contributors_ride_is_held(self) -> None:
        output = self.fresh_pod()
        self.run_update(output)
        _, used, held = ride_passes(derived.run_directories(output), derived.network_versions(self.derived)[0])
        self.assertEqual(held, ["c2-rideA"])
        self.assertEqual([run.name.split("-")[0] for run in used], ["123"])

    def test_forget_deletes_a_contributor_everywhere_and_gold_drops_them(self) -> None:
        local = self.fresh_pod()
        self.run_update(local)
        self.assertTrue(self.run_gold()["built"])
        bystander = {k: v for k, v in self.derived.data.items() if not k.startswith("silver/c2-")}

        log: list[str] = []
        counts = contrib.forget(2, self.contrib, self.derived, local, log=log.append)
        self.assertEqual((counts["uploads"], counts["local_files"], counts["local_runs"]), (1, 1, 1))
        self.assertGreater(counts["silver_objects"], 0)
        self.assertTrue(log[0].startswith("would delete"))
        self.assertIn(contrib.fit_key(2, "rideA", sha(b"theirs")), self.contrib.data)  # dry run

        contrib.forget(2, self.contrib, self.derived, local, delete=True, log=log.append)
        self.assertEqual(self.contrib.data, {})
        self.assertEqual(self.derived.data.keys() - {"gold/manifest.json"}, bystander.keys() - {"gold/manifest.json"})
        self.assertEqual(list((local / "contrib").iterdir()), [])
        self.assertFalse(any(p.name.startswith("c2-") for p in local.iterdir()))
        self.assertTrue(any(p.name.startswith("123-") for p in local.iterdir()))
        with self.assertRaises(ValueError):
            contrib.forget(1, self.contrib, self.derived, local)

    def test_a_deleted_ride_loses_its_silver_on_the_next_update(self) -> None:
        local = self.fresh_pod()
        self.run_update(local)
        owner_silver = {k for k in self.derived.data if k.startswith("silver/123-")}
        self.contrib.data.clear()  # the contributor deleted the ride on the upload page
        self.run_update(local)
        self.assertFalse(any(k.startswith("silver/c2-") for k in self.derived.data))
        self.assertEqual({k for k in self.derived.data if k.startswith("silver/")}, owner_silver)
        self.assertEqual([run.name.split("-")[0] for run in derived.run_directories(local)], ["123"])

    def resolve_setups(self) -> None:
        """What ride_setup writes with a database: both rides resolved, each its rider's."""
        for key in [k for k in self.derived.data if k.endswith("/manifest.json") and k.startswith("silver/")]:
            run = key.split("/")[1]
            activity = run.rpartition("-")[0]
            setup = {"status": "resolved", "activity_id": activity, "contributor_id": contrib.contributor_of(activity),
                     "setup_fingerprint": f"setup-{activity}", "sensor": None, "setup": None}
            self.derived.data[f"silver/{run}/ride_setup.json"] = json.dumps(setup).encode()
            # The fake rides carry no vibration readings; give their passes one, so they reach the map.
            passes_key = f"silver/{run}/segment_passes.csv"
            rows = list(csv.DictReader(io.StringIO(self.derived.data[passes_key].decode())))
            assert rows, "the fixture's rides should have segment passes"
            for row in rows:
                row.update(median_log_vib_rms_g=math.log(0.1), mean_log_speed=math.log(5.0),
                           segment_coverage=1.0, moving_point_count=10)
            out = io.StringIO()
            writer = csv.DictWriter(out, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
            self.derived.data[passes_key] = out.getvalue().encode()

    def test_gold_builds_a_map_per_rider_and_puts_each_contributors_own_in_their_bucket(self) -> None:
        self.run_update()
        self.resolve_setups()
        result = gold.build(self.fresh_pod(), self.bronze, self.derived, self.privacy, self.web,
                            log=lambda _: None, contrib_bucket=self.contrib)
        self.assertTrue(result["built"])
        self.assertNotIn(contrib.map_key(2), self.contrib.data)  # only with --contributor-maps
        self.assertIn("gold/contributors/c1.html", self.derived.data)
        self.assertIn("gold/contributors/c2.html", self.derived.data)
        self.assertIn('href="contributors/c2.html"', self.derived.data["gold/heatmap.html"].decode())
        self.assertNotIn("contributors/", self.web.data["index.html"].decode())  # never on the public page
        self.assertIn('"riders"', self.web.data["model.html"].decode())

        output = self.fresh_pod()
        result = gold.build(output, self.bronze, self.derived, self.privacy, self.web, log=lambda _: None,
                            contrib_bucket=self.contrib, contributor_maps=True)
        self.assertTrue(result["built"])  # the flag is part of the fingerprint
        own = self.contrib.data[contrib.map_key(2)].decode()
        self.assertIn('"public":true', own)
        self.assertIn("<title>Your rides</title>", own)
        self.assertNotIn("c2-rideA", own)
        self.assertEqual([k for k in self.contrib.data if k.startswith("maps/")], ["maps/2/index.html"])

        # Each rider's map keeps the shared fit but only their own passes.
        network = derived.pull_network(self.derived, output)
        runs = derived.run_directories(output)
        mine = heatmap.build_map(network, runs, output / "c1.html", contributor=1)
        everyone = heatmap.build_map(network, runs, output / "all.html")
        self.assertEqual(mine["activity_ids"], ["123"])
        self.assertEqual(everyone["riders"], [1, 2])
        self.assertEqual(mine["speed_exponent"], everyone["speed_exponent"])

        # The friend deletes their ride: next update drops its silver, next gold its map.
        for key in [k for k in self.contrib.data if k.startswith("fit/")]:
            del self.contrib.data[key]
        self.run_update()
        gold.build(self.fresh_pod(), self.bronze, self.derived, self.privacy, self.web, log=lambda _: None,
                   contrib_bucket=self.contrib, contributor_maps=True)
        self.assertEqual(self.contrib.data, {})

    def test_gold_keeps_only_rides_still_in_their_bucket(self) -> None:
        self.run_update()
        self.contrib.data.clear()  # the upload deleted, its silver left behind
        output = self.fresh_pod()
        derived.pull_silver(self.derived, output)
        newest = {"123": sha(b"mine"), **contrib.newest_hashes(self.contrib, lambda _: None)}
        self.assertEqual([run.name.split("-")[0] for run in gold.current_runs(output, newest)], ["123"])


if __name__ == "__main__":
    unittest.main()
