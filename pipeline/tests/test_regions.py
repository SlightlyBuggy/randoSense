"""Map regions: which regions rides reach, what the network lacks, and the network pointer."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pipeline import derived, regions  # noqa: E402
from pipeline.ingest import find_network  # noqa: E402


def square(west: float, south: float, size: float) -> list[list[float]]:
    return [[west, south], [west + size, south], [west + size, south + size], [west, south + size], [west, south]]


# Made-up regions on an empty part of the map: two side by side inside a parent, one with a hole.
INDEX = {
    "features": [
        {"type": "Feature", "properties": {"id": "land", "name": "Land", "urls": {"pbf": "https://example.invalid/land.pbf"}},
         "geometry": {"type": "Polygon", "coordinates": [square(10, 10, 2)]}},
        # A grouping with no subregions of its own, like Geofabrik's "US Midwest".
        {"type": "Feature", "properties": {"id": "group", "name": "Group", "urls": {"pbf": "https://example.invalid/g.pbf"}},
         "geometry": {"type": "Polygon", "coordinates": [square(9, 9, 5)]}},
        {"type": "Feature", "properties": {"id": "land/west", "parent": "land", "name": "West",
                                           "urls": {"pbf": "https://example.invalid/west.pbf"}},
         "geometry": {"type": "Polygon", "coordinates": [square(10, 10, 1)]}},
        {"type": "Feature", "properties": {"id": "land/east", "parent": "land", "name": "East",
                                           "urls": {"pbf": "https://example.invalid/east.pbf"}},
         "geometry": {"type": "MultiPolygon", "coordinates": [[square(11, 10, 1), square(11.4, 10.4, 0.2)]]}},
    ]
}


def make_run(root: Path, activity: str, points: list[tuple[float, float]], content: str = "abc") -> Path:
    run = root / f"{activity}-{'0' * 64}"
    run.mkdir()
    (run / "manifest.json").write_text(json.dumps({"activity_id": activity, "content_sha256": content}))
    rows = ["timestamp,latitude_deg,longitude_deg"]
    for i, (lat, lon) in enumerate(points):
        for _ in range(regions.SAMPLE_EVERY):  # each point held for one sampling interval
            rows.append(f"2026-12-28T15:{i // 60:02d}:{i % 60:02d}Z,{lat},{lon}")
    rows.append("2026-12-28T16:00:00Z,,")
    (run / "silver_records.csv").write_text("\n".join(rows) + "\n")
    return run


class FakeBucket:
    def __init__(self) -> None:
        self.data: dict[str, bytes] = {}

    def objects(self, prefix: str = "") -> list[dict]:
        import hashlib

        return [{"key": k, "size": len(v), "etag": hashlib.md5(v).hexdigest()}  # noqa: S324
                for k, v in sorted(self.data.items()) if k.startswith(prefix)]

    def get(self, key: str) -> bytes | None:
        return self.data.get(key)

    def put(self, key: str, data: bytes, content_type: str = "") -> None:
        self.data[key] = data

    def download(self, key: str, path: Path) -> bool:
        path.write_bytes(self.data[key])
        return True


class RegionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.index = regions.RegionIndex(json.dumps(INDEX).encode())

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_a_point_belongs_to_the_smallest_region_containing_it(self) -> None:
        self.assertEqual(sorted(self.index.regions), ["group", "land", "land/east", "land/west"])
        self.assertEqual(self.index.region_at(10.5, 10.5), "land/west")
        self.assertEqual(self.index.region_at(11.5, 10.5), "land")  # in the land, between its parts
        self.assertEqual(self.index.region_at(10.2, 11.2), "land/east")
        self.assertEqual(self.index.region_at(10.5, 11.5), "land")  # in east's hole
        self.assertIsNone(self.index.region_at(30.0, 30.0))

    def test_a_ride_into_a_second_region_needs_it(self) -> None:
        stay = make_run(self.root, "stay", [(10.5, 10.5), (10.6, 10.6)])
        cross = make_run(self.root, "cross", [(10.5, 10.5), (10.2, 11.2)])
        self.assertEqual(regions.ride_regions(cross, self.index), ["land/east", "land/west"])
        result = regions.check([stay, cross], self.index, ["land/west"], "v1")
        self.assertEqual((result["needed"], result["rides"]), (["land/east"], {"cross": ["land/east"]}))
        self.assertEqual(regions.check([stay, cross], self.index, ["land/east", "land/west"], "v2")["needed"], [])

    def test_regions_are_cached_until_the_ride_or_index_changes(self) -> None:
        run = make_run(self.root, "ride", [(10.5, 10.5)])
        regions.ride_regions(run, self.index)
        cached = json.loads((run / regions.REGIONS_FILE).read_text())
        cached["regions"] = ["stale"]
        (run / regions.REGIONS_FILE).write_text(json.dumps(cached))
        self.assertEqual(regions.ride_regions(run, self.index), ["stale"])
        other = regions.RegionIndex(json.dumps({**INDEX, "note": 1}).encode())
        self.assertEqual(regions.ride_regions(run, other), ["land/west"])

    def test_update_records_what_the_local_network_lacks(self) -> None:
        network_dir = self.root / "network" / "v1"
        network_dir.mkdir(parents=True)
        cross = make_run(self.root, "cross", [(10.5, 10.5), (10.2, 11.2)])
        logs: list[str] = []
        self.assertIsNone(regions.check_update(self.root, [cross], "v1", network_dir, None, logs.append))
        self.assertIn("not checked", logs[-1])
        (network_dir / regions.REGIONS_FILE).write_text(json.dumps({"regions": ["land/west"]}))
        (self.root / "regions").mkdir()
        (self.root / "regions" / regions.INDEX_FILE).write_text(json.dumps(INDEX))
        regions.check_update(self.root, [cross], "v1", network_dir, None, logs.append)
        self.assertIn("cross reaches land/east", logs[-1])
        needed = json.loads((self.root / "regions" / regions.NEEDED_FILE).read_text())
        self.assertEqual(needed["needed"], ["land/east"])

    def test_update_reads_the_network_and_index_from_the_derived_bucket(self) -> None:
        bucket = FakeBucket()
        bucket.put(regions.INDEX_KEY, json.dumps(INDEX).encode())
        bucket.put("network/v1/regions.json", json.dumps({"regions": ["land/west"]}).encode())
        cross = make_run(self.root, "cross", [(10.2, 11.2)])
        regions.check_update(self.root, [cross], "v1", None, bucket, lambda _: None)
        self.assertEqual(json.loads(bucket.data[regions.NEEDED_KEY])["rides"], {"cross": ["land/east"]})

    def test_merged_extract_keeps_shared_objects_once(self) -> None:
        import osmium

        def osm(nodes: list[int], way: int) -> str:
            body = "".join(f'<node id="{n}" version="1" lat="10.{n}" lon="10.{n}"/>' for n in nodes)
            refs = "".join(f'<nd ref="{n}"/>' for n in nodes)
            return (f'<?xml version="1.0"?><osm version="0.6">{body}'
                    f'<way id="{way}" version="1">{refs}<tag k="highway" v="path"/></way></osm>')

        a, b = self.root / "a.osm", self.root / "b.osm"
        a.write_text(osm([1, 2, 3], 100))
        b.write_text(osm([3, 4], 101))
        merged = regions.merge_extracts([a, b], self.root / "ab.osm.pbf")
        counts = {"n": 0, "w": 0}
        for obj in osmium.FileProcessor(str(merged)):
            counts["n" if obj.is_node() else "w"] += 1
        self.assertEqual(counts, {"n": 4, "w": 2})
        self.assertEqual(regions.merged_name(["us/missouri", "us/kansas"]), "kansas-missouri.osm.pbf")


class CurrentNetworkTests(unittest.TestCase):
    def test_the_only_network_until_current_names_one(self) -> None:
        bucket = FakeBucket()
        bucket.put("network/old/network.sqlite", b"old")
        self.assertEqual(derived.current_network(bucket), "old")
        self.assertIsNone(derived.current_tileset(bucket))
        bucket.put("network/new/network.sqlite", b"new")
        with self.assertRaisesRegex(ValueError, "CURRENT"):
            derived.current_network(bucket)
        with self.assertRaisesRegex(ValueError, "tileset"):
            derived.set_current(bucket, "new", 7)
        bucket.put("valhalla/7/valhalla_tiles.tar", b"tiles")
        with self.assertRaisesRegex(ValueError, "no network"):
            derived.set_current(bucket, "missing", 7)
        derived.set_current(bucket, "new", 7)
        self.assertEqual((derived.current_network(bucket), derived.current_tileset(bucket)), ("new", 7))

    def test_local_network_follows_current(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for version in ("old", "new"):
                (root / version).mkdir()
                (root / version / "network.sqlite").write_bytes(b"")
            with self.assertRaises(ValueError):
                find_network(root)
            (root / "CURRENT").write_text(json.dumps({"network": "new", "tileset": 7}))
            self.assertEqual(find_network(root), root / "new" / "network.sqlite")


if __name__ == "__main__":
    unittest.main()
