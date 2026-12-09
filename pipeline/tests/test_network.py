from __future__ import annotations

import math
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pipeline.network import Network, build_network, deflection, project  # noqa: E402

# Near the equator 0.001 degrees of longitude is about 111.3 m.
DEG_M = 111194.9


def osm_xml() -> str:
    nodes: dict[int, tuple[float, float]] = {
        # Straight trail: 10 (111 m) -> bridge 11 (2.2 m) -> 12 (164.6 m); street 20 turns 90°.
        1: (0.0, 0.0), 2: (0.0, 0.001), 3: (0.0, 0.00102), 4: (0.0, 0.0025),
        5: (0.001, 0.00102),
        # Sharp 90° corner between 30 and 31.
        6: (0.01, 0.0), 7: (0.01, 0.001), 8: (0.011, 0.001),
        # 61 runs east, 60 is drawn west toward the shared node.
        20: (0.02, 0.0), 21: (0.02, 0.001), 22: (0.02, 0.002),
        # Closed single way.
        40: (0.03, 0.0), 41: (0.03, 0.001), 42: (0.031, 0.001),
        # Excluded ways.
        50: (0.04, 0.0), 51: (0.04, 0.001),
    }
    ways: list[tuple[int, list[int], dict[str, str]]] = [
        (10, [1, 2], {"highway": "cycleway", "name": "Trail"}),
        (11, [2, 3], {"highway": "cycleway", "bridge": "yes"}),
        (12, [3, 4], {"highway": "cycleway", "name": "Trail"}),
        (20, [3, 5], {"highway": "residential"}),
        (30, [6, 7], {"highway": "residential"}),
        (31, [7, 8], {"highway": "residential"}),
        (61, [20, 21], {"highway": "path"}),
        (60, [22, 21], {"highway": "path"}),
        (40, [40, 41, 42, 40], {"highway": "footway"}),
        (50, [50, 51], {"highway": "steps"}),
        (51, [50, 51], {"highway": "pedestrian", "area": "yes"}),
        (52, [50, 51], {"waterway": "stream"}),
    ]
    # A 12-sided loop of separate ways (30° turns) forms one closed stroke.
    center_lat, center_lon, radius = 0.05, 0.05, 0.001
    for i in range(12):
        angle = 2 * math.pi * i / 12
        nodes[100 + i] = (center_lat + radius * math.sin(angle), center_lon + radius * math.cos(angle))
    for i in range(12):
        ways.append((107 - i if i < 8 else 119 - i, [100 + i, 100 + (i + 1) % 12],
                     {"highway": "cycleway"}))

    lines = ['<?xml version="1.0" encoding="UTF-8"?>', '<osm version="0.6" generator="test">']
    for node_id, (lat, lon) in sorted(nodes.items()):
        lines.append(f'  <node id="{node_id}" version="1" lat="{lat:.9f}" lon="{lon:.9f}"/>')
    for way_id, refs, tags in ways:
        lines.append(f'  <way id="{way_id}" version="1">')
        lines += [f'    <nd ref="{ref}"/>' for ref in refs]
        lines += [f'    <tag k="{k}" v="{v}"/>' for k, v in tags.items()]
        lines.append("  </way>")
    lines.append("</osm>")
    return "\n".join(lines) + "\n"


class NetworkBuildTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.temp_dir = tempfile.TemporaryDirectory()
        root = Path(cls.temp_dir.name)
        osm_path = root / "test.osm"
        osm_path.write_text(osm_xml(), encoding="utf-8")
        cls.database_path = build_network(osm_path, root / "network")
        cls.db = sqlite3.connect(cls.database_path)
        cls.network = Network(cls.database_path)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.network.close()
        cls.db.close()
        cls.temp_dir.cleanup()

    def members(self, stroke_id: int) -> list[tuple[int, int]]:
        return self.db.execute(
            "SELECT way_id, reversed FROM ways WHERE stroke_id = ? ORDER BY stroke_offset_m",
            (stroke_id,),
        ).fetchall()

    def stroke_of(self, way_id: int) -> int:
        return self.db.execute(
            "SELECT stroke_id FROM ways WHERE way_id = ?", (way_id,)
        ).fetchone()[0]

    def test_short_bridge_joins_straight_trail_and_side_street_does_not(self) -> None:
        self.assertEqual(self.members(10), [(10, 0), (11, 0), (12, 0)])
        length, count = self.db.execute(
            "SELECT length_m, segment_count FROM strokes WHERE stroke_id = 10"
        ).fetchone()
        self.assertAlmostEqual(length, 0.0025 * DEG_M, delta=0.5)
        self.assertEqual(count, 4)  # 278 m / 75 m
        self.assertEqual(self.members(20), [(20, 0)])

    def test_sharp_corner_does_not_join(self) -> None:
        self.assertNotEqual(self.stroke_of(30), self.stroke_of(31))

    def test_stroke_follows_lowest_way_direction(self) -> None:
        self.assertEqual(self.members(60), [(60, 0), (61, 1)])

    def test_closed_ways_and_loops(self) -> None:
        self.assertEqual(self.members(40), [(40, 0)])
        closed = self.db.execute("SELECT closed FROM strokes WHERE stroke_id = 40").fetchone()[0]
        self.assertEqual(closed, 1)

        loop_ways = list(range(100, 108)) + list(range(108, 112))
        stroke_ids = {self.stroke_of(way_id) for way_id in loop_ways}
        self.assertEqual(stroke_ids, {100})
        way_count, closed = self.db.execute(
            "SELECT way_count, closed FROM strokes WHERE stroke_id = 100"
        ).fetchone()
        self.assertEqual((way_count, closed), (12, 1))
        self.assertEqual(self.members(100)[0], (100, 0))

    def test_excluded_and_non_highway_ways_are_skipped(self) -> None:
        for way_id in (50, 51, 52):
            self.assertIsNone(self.network.way(way_id))

    def test_rebuild_reuses_existing_version(self) -> None:
        osm_path = Path(self.temp_dir.name) / "test.osm"
        again = build_network(osm_path, Path(self.temp_dir.name) / "network")
        self.assertEqual(again, self.database_path)

    def test_locate_uses_stroke_position(self) -> None:
        way, position, distance = self.network.locate(12, 0.00001, 0.0015)
        self.assertEqual(way.stroke_id, 10)
        self.assertAlmostEqual(position, 0.0015 * DEG_M, delta=0.5)
        self.assertAlmostEqual(distance, 0.00001 * DEG_M, delta=0.1)

        # Way 61 is reversed in stroke 60, which starts at node 22 (lon 0.002).
        way, position, _ = self.network.locate(61, 0.02, 0.0002)
        self.assertTrue(way.reversed)
        self.assertAlmostEqual(position, 0.0018 * DEG_M, delta=0.5)


class GeometryTests(unittest.TestCase):
    def test_deflection_wraps(self) -> None:
        self.assertEqual(deflection(350.0, 10.0), 20.0)
        self.assertEqual(deflection(90.0, 270.0), 180.0)

    def test_project_clamps_to_ends(self) -> None:
        along, distance = project([0.0, 0.0, 0.0, 0.001], 0.0, -0.001)
        self.assertEqual(along, 0.0)
        self.assertAlmostEqual(distance, 0.001 * DEG_M, delta=0.5)


if __name__ == "__main__":
    unittest.main()
