from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

try:
    import numpy as np
    import rasterio
    from rasterio.transform import from_origin
except ImportError:  # the cluster's pipeline image does not carry rasterio
    rasterio = None

from pipeline.network import build_network  # noqa: E402

# Near the equator 0.001 degrees is about 111 m.
DEG_M = 111194.9
PIXEL_DEG = 0.00001  # ~1.1 m
# Creek: a 5 m deep trench across the whole tile between these longitudes.
CREEK = (0.00150, 0.00170)
# Ditch beside the trail: 1.5 m deep, about 3 m to the trail's north.
DITCH_LAT = (0.000022, 0.000032)


def ground(lat: np.ndarray, lon: np.ndarray) -> np.ndarray:
    """A plane rising 10 m from west to east over 0.003 degrees, cut by the creek and the ditch."""
    z = 100.0 + 10.0 * lon / 0.003
    z = np.where((lon >= CREEK[0]) & (lon <= CREEK[1]), z - 5.0, z)
    return np.where((lat >= DITCH_LAT[0]) & (lat <= DITCH_LAT[1]), z - 1.5, z)


def write_tile(path: Path) -> None:
    west, north = -0.0002, 0.0015
    width, height = 340, 200
    lons = west + (np.arange(width) + 0.5) * PIXEL_DEG
    lats = north - (np.arange(height) + 0.5) * PIXEL_DEG
    grid = ground(lats[:, None], lons[None, :]).astype(np.float32)
    grid[:5, :5] = -999999.0  # a no-data corner
    with rasterio.open(path, "w", driver="GTiff", width=width, height=height, count=1, dtype="float32",
                       crs="EPSG:4326", transform=from_origin(west, north, PIXEL_DEG, PIXEL_DEG),
                       nodata=-999999.0) as dataset:
        dataset.write(grid, 1)


def osm_xml() -> str:
    nodes = {
        # Trail along the equator: 10 -> bridge 11 over the creek -> 12.
        1: (0.0, 0.0), 2: (0.0, 0.00152), 3: (0.0, 0.00168), 4: (0.0, 0.0030),
        # A road to the north crossing the creek with no bridge tag.
        5: (0.001, 0.0), 6: (0.001, 0.0030),
    }
    ways = [
        (10, [1, 2], {"highway": "cycleway"}),
        (11, [2, 3], {"highway": "cycleway", "bridge": "yes", "layer": "1"}),
        (12, [3, 4], {"highway": "cycleway"}),
        (20, [5, 6], {"highway": "residential"}),
    ]
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', '<osm version="0.6" generator="test">']
    lines += [f'  <node id="{n}" version="1" lat="{lat:.9f}" lon="{lon:.9f}"/>' for n, (lat, lon) in nodes.items()]
    for way_id, refs, tags in ways:
        lines.append(f'  <way id="{way_id}" version="1">')
        lines += [f'    <nd ref="{r}"/>' for r in refs]
        lines += [f'    <tag k="{k}" v="{v}"/>' for k, v in tags.items()]
        lines.append("  </way>")
    lines.append("</osm>")
    return "\n".join(lines) + "\n"


@unittest.skipIf(rasterio is None, "rasterio is not installed (pip install -r pipeline/requirements-elevation.txt)")
class ElevationProfileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from pipeline import elevation

        cls.elevation = elevation
        cls.temp = tempfile.TemporaryDirectory()
        root = Path(cls.temp.name)
        cls.extract = root / "test.osm"
        cls.extract.write_text(osm_xml())
        cls.network_path = build_network(cls.extract, root / "network")
        tile_path = root / "tile.tif"
        write_tile(tile_path)
        cls.tiles = [elevation.Tile(tile_path, "test tile", "2026-01-01")]
        boxes = elevation.stroke_boxes(cls.network_path)
        cls.output = cls.network_path.parent / "elevation.sqlite"
        cls.summary = elevation.build_profiles(cls.network_path, cls.extract, cls.tiles, set(boxes), cls.output,
                                               log=lambda _: None)
        cls.profiles = elevation.Elevation(cls.output)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.profiles.close()
        cls.temp.cleanup()

    def expected(self, lon: float) -> float:
        return 100.0 + 10.0 * lon / 0.003

    def test_bridge_follows_the_road_not_the_creek(self) -> None:
        trail = 10  # the stroke is named for its lowest way
        mid = 0.0016 * DEG_M
        fixed, flag = self.profiles.at(trail, mid)
        raw, _ = self.profiles.at(trail, mid, raw=True)
        self.assertEqual(flag, self.elevation.FLAG_BRIDGE)
        self.assertAlmostEqual(raw, self.expected(0.0016) - 5.0, delta=0.3)  # the DEM sees the creek
        self.assertAlmostEqual(fixed, self.expected(0.0016), delta=0.3)
        # The grade across the bridge is the plane's 3%, not a plunge into the creek.
        self.assertAlmostEqual(self.profiles.grade(trail, mid, "f"), 10.0 / (0.003 * DEG_M), delta=0.005)
        self.assertAlmostEqual(self.profiles.grade(trail, mid, "r"), -10.0 / (0.003 * DEG_M), delta=0.005)

    def test_cross_road_median_ignores_the_ditch(self) -> None:
        raw, flag = self.profiles.at(10, 0.0008 * DEG_M, raw=True)
        self.assertEqual(flag, self.elevation.FLAG_DEM)
        self.assertAlmostEqual(raw, self.expected(0.0008), delta=0.2)

    def test_untagged_creek_crossing_is_listed_as_a_dip(self) -> None:
        import sqlite3

        dips = sqlite3.connect(self.output).execute("SELECT stroke_id, position_m, depth_m FROM dips").fetchall()
        self.assertEqual([d[0] for d in dips], [20])
        self.assertAlmostEqual(dips[0][1], 0.0016 * DEG_M, delta=15)
        self.assertGreater(dips[0][2], 3.0)
        self.assertEqual(self.summary["bridged_strokes"], 1)

    def test_meta_records_what_was_used(self) -> None:
        meta = self.profiles.meta
        self.assertEqual(json.loads(meta["tiles"])[0]["title"], "test tile")
        self.assertEqual(json.loads(meta["parameters"])["sample_spacing_m"], self.elevation.SAMPLE_SPACING_M)
        self.assertEqual(len(meta["version"]), 16)

    def test_smoothing_short_roads_keeps_their_length(self) -> None:
        for count in (2, 3, 4, 5, 6):
            values = np.arange(count, dtype=float)
            self.assertEqual(len(self.elevation.smooth(values, 5.0)), count)
        self.assertTrue(np.isnan(self.elevation.smooth(np.array([1.0, np.nan, 3.0]), 5.0)[1]))

    def test_missing_profile_and_out_of_range_positions(self) -> None:
        self.assertIsNone(self.profiles.at(999, 10.0))
        start, _ = self.profiles.at(10, -50.0)
        self.assertAlmostEqual(start, self.expected(0.0), delta=0.5)


@unittest.skipIf(rasterio is None, "rasterio is not installed")
class TileSelectionTests(unittest.TestCase):
    def item(self, title: str, box: tuple[float, float, float, float], published: str) -> dict:
        return {"title": title, "publicationDate": published, "sizeInBytes": 4,
                "downloadURL": f"https://example.test/{title}.tif",
                "boundingBox": {"minX": box[0], "minY": box[1], "maxX": box[2], "maxY": box[3]}}

    def test_selects_touched_tiles_newest_first(self) -> None:
        from pipeline import elevation

        items = [self.item("old", (0, 0, 1, 1), "2020-01-01"), self.item("new", (0, 0, 1, 1), "2024-01-01"),
                 self.item("far", (5, 5, 6, 6), "2024-01-01")]
        chosen = elevation.select_products(items, [(0.2, 0.2, 0.3, 0.3)])
        self.assertEqual([i["title"] for i in chosen], ["new", "old"])

    def test_inside_any_needs_every_corner_covered(self) -> None:
        from pipeline import elevation

        tiles = [(0, 0, 1, 1), (1, 0, 2, 1)]
        self.assertTrue(elevation.inside_any((0.5, 0.2, 1.5, 0.8), tiles))
        self.assertFalse(elevation.inside_any((0.5, 0.2, 2.5, 0.8), tiles))

    def test_query_pages_and_download_checks_size(self) -> None:
        from pipeline import elevation

        pages = [{"total": 2, "items": [self.item("a", (0, 0, 1, 1), "2024")]},
                 {"total": 2, "items": [self.item("b", (0, 0, 1, 1), "2024")]}]
        requests = []

        def opener(request):
            requests.append(request.full_url)
            if "tnmaccess" in request.full_url:
                return io.BytesIO(json.dumps(pages[len(requests) - 1]).encode())
            return io.BytesIO(b"tiff")

        items = elevation.query_products((0, 0, 1, 1), opener)
        self.assertEqual([i["title"] for i in items], ["a", "b"])
        self.assertIn("offset=1", requests[1])
        with tempfile.TemporaryDirectory() as temp:
            tile = elevation.download(items[0], Path(temp), opener, log=lambda _: None)
            self.assertEqual(tile.path.read_bytes(), b"tiff")
            again = elevation.download(items[0], Path(temp), lambda _: self.fail("re-downloaded"), log=lambda _: None)
            self.assertEqual(again.path, tile.path)
            bad = dict(items[1], sizeInBytes=99)
            with self.assertRaises(OSError):
                elevation.download(bad, Path(temp), opener, log=lambda _: None)


if __name__ == "__main__":
    unittest.main()
