from __future__ import annotations

import csv
import json
import math
import sqlite3
import sys
import tempfile
import unittest
from array import array
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pipeline import dips  # noqa: E402
from pipeline.network import Network, build_network  # noqa: E402

DEG_M = 111194.9  # metres per degree of longitude at the equator
TRAIL_DEG = 0.005  # ~556 m
SPACING_M = 5.0


def osm_xml() -> str:
    nodes = {1: (0.0, 0.0), 2: (0.0, TRAIL_DEG), 3: (0.002, 0.0), 4: (0.002, TRAIL_DEG)}
    ways = [(10, [1, 2], {"highway": "cycleway", "name": "Trail"}), (20, [3, 4], {"highway": "residential"})]
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', '<osm version="0.6" generator="test">']
    lines += [f'  <node id="{n}" version="1" lat="{lat:.9f}" lon="{lon:.9f}"/>' for n, (lat, lon) in nodes.items()]
    for way_id, refs, tags in ways:
        lines.append(f'  <way id="{way_id}" version="1">')
        lines += [f'    <nd ref="{r}"/>' for r in refs]
        lines += [f'    <tag k="{k}" v="{v}"/>' for k, v in tags.items()]
        lines.append("  </way>")
    return "\n".join(lines + ["</osm>"]) + "\n"


def write_elevation(path: Path, network_version: str, profiles: dict[int, tuple[list[float], list[int]]],
                    dip_rows: list[tuple[int, float, float]]) -> None:
    """An ``elevation.sqlite`` as pipeline.elevation writes it, without needing rasterio."""
    connection = sqlite3.connect(path)
    connection.executescript("""
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE profiles (stroke_id INTEGER PRIMARY KEY, spacing_m REAL NOT NULL, sample_count INTEGER NOT NULL,
                               elevation BLOB NOT NULL, raw_elevation BLOB NOT NULL, flags BLOB NOT NULL);
        CREATE TABLE dips (stroke_id INTEGER NOT NULL, position_m REAL NOT NULL, depth_m REAL NOT NULL);
    """)
    connection.execute("INSERT INTO meta VALUES ('network_version', ?)", (network_version,))
    for stroke_id, (raw, flags) in profiles.items():
        blob = array("f", raw).tobytes()
        connection.execute("INSERT INTO profiles VALUES (?, ?, ?, ?, ?, ?)",
                           (stroke_id, SPACING_M, len(raw), blob, blob, bytes(flags)))
    connection.executemany("INSERT INTO dips VALUES (?, ?, ?)", dip_rows)
    connection.commit()
    connection.close()


def dipped(length_m: float, at: list[float], depth: float = 4.0) -> list[float]:
    """A level 100 m road with ``depth`` m dips 15 m wide at each position in ``at``."""
    count = round(length_m / SPACING_M) + 1
    return [100.0 - (depth if any(abs(k * SPACING_M - p) <= 7.5 for p in at) else 0.0) for k in range(count)]


def write_run(root: Path, activity_id: str, lat: float, way_id: int, altitude) -> Path:
    """A ride along one road at 5 m/s, one record a second, with barometric altitude ``altitude(x)``."""
    run = root / f"{activity_id}-{'0' * 64}"
    run.mkdir(parents=True)
    (run / "manifest.json").write_text(json.dumps({"activity_id": activity_id}))
    start = datetime(2026, 12, 20, 15, tzinfo=timezone.utc)
    silver, matched = [], []
    length = TRAIL_DEG * DEG_M
    for k in range(int(length // 5) + 1):
        x = k * 5.0
        stamp = (start + timedelta(seconds=k)).strftime("%Y-%m-%dT%H:%M:%SZ")
        lon = x / DEG_M
        silver.append({"timestamp": stamp, "latitude_deg": lat, "longitude_deg": lon, "altitude_m": altitude(x)})
        matched.append({"timestamp": stamp, "way_id": way_id, "matched_latitude_deg": lat, "matched_longitude_deg": lon})
    for name, rows in (("silver_records.csv", silver), ("matched_records.csv", matched)):
        with (run / name).open("w", newline="") as target:
            writer = csv.DictWriter(target, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    return run


class DipsTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        osm = self.root / "test.osm"
        osm.write_text(osm_xml())
        self.network_path = build_network(osm, self.root / "network")
        network = Network(self.network_path)
        self.version = network.version
        self.trail, self.street = network.way(10).stroke_id, network.way(20).stroke_id
        network.close()
        length = TRAIL_DEG * DEG_M
        # Dip A at 150 m (the barometer stays level: a missing bridge); dip B at 400 m (real).
        self.elevation = self.network_path.parent / "elevation.sqlite"
        bridge_flags = [0] * (round(length / SPACING_M) + 1)
        for k in range(round(170 / SPACING_M), round(185 / SPACING_M)):
            bridge_flags[k] = dips.FLAG_BRIDGE  # a tagged bridge just past dip A
        write_elevation(self.elevation, self.version, {
            self.trail: (dipped(length, [150.0, 400.0]), bridge_flags),
            self.street: (dipped(length, [250.0]), [0] * (round(length / SPACING_M) + 1)),
        }, [(self.trail, 150.0, 4.0), (self.trail, 400.0, 4.0), (self.street, 250.0, 4.0)])
        real_dip = lambda x: 100.0 - (3.5 if abs(x - 400.0) <= 10 else 0.0)  # noqa: E731
        self.runs = [
            write_run(self.root, "111", 0.0, 10, real_dip),
            write_run(self.root, "c2-20261220T150000Z", 0.002, 20, lambda x: 100.0),  # a contributor
        ]

    def build(self, runs=None) -> tuple[dict, dict]:
        page = self.root / "gold" / dips.PAGE_NAME
        counts = dips.build_page(self.network_path, self.elevation, runs or self.runs, page)
        text = page.read_text()
        data = json.loads(text.split("const DATA = ", 1)[1].split(";\n", 1)[0])
        return counts, data

    def test_flags_level_barometer_as_fix_and_dipping_barometer_as_real(self) -> None:
        counts, data = self.build()
        self.assertEqual((counts["all"], counts["on_route"]), (3, 2))  # the street dip is off the owner's routes
        by_verdict = {d["verdict"]: d for d in data["dips"]}
        self.assertEqual(set(by_verdict), {"fix", "real"})
        fix, real = by_verdict["fix"], by_verdict["real"]
        self.assertAlmostEqual(fix["lon"] * DEG_M, 150.0, delta=1.0)
        self.assertEqual(fix["barometer_depth"], 0.0)
        self.assertFalse(fix["confident"])  # one crossing so far
        self.assertTrue(fix["near_bridge"])
        self.assertAlmostEqual(real["barometer_depth"], 3.5, delta=0.01)
        self.assertEqual(data["dips"][0]["verdict"], "fix")  # fixes come first
        self.assertEqual(fix["way"], 10)

    def test_two_crossings_make_a_fix_fairly_confident(self) -> None:
        second = write_run(self.root, "112", 0.0, 10, lambda x: 100.0)
        counts, data = self.build(self.runs + [second])
        self.assertEqual(counts["fix_confident"], 1)
        fix = next(d for d in data["dips"] if d["verdict"] == "fix")
        self.assertTrue(fix["confident"])
        self.assertEqual((fix["crossings"], fix["conclusive"]), (2, 2))
        # Each crossing's barometer is drawn on the profile, level with the road beside the dip.
        self.assertEqual(len(fix["barometer"]), 2)
        self.assertTrue(all(abs(z - 100.0) < 0.01 for line in fix["barometer"] for _, z in line))

    def test_tracks_are_the_owner_s_rides_only(self) -> None:
        _, data = self.build()
        self.assertEqual(len(data["tracks"]), 1)
        self.assertTrue(all(abs(lat) < 1e-9 for lat, _ in data["tracks"][0]))

    def test_a_crossing_without_records_on_both_sides_is_unclear(self) -> None:
        short = self.root / "short"
        run = write_run(short, "113", 0.0, 10, lambda x: 100.0)
        for name in ("silver_records.csv", "matched_records.csv"):
            with (run / name).open() as source:
                rows = list(csv.DictReader(source))
            # The ride turns back just past the dip: one record beyond it, too few on that side.
            keep = [r for r in rows if float(r.get("longitude_deg") or r.get("matched_longitude_deg")) * DEG_M <= 157]
            with (run / name).open("w", newline="") as target:
                writer = csv.DictWriter(target, fieldnames=list(rows[0]))
                writer.writeheader()
                writer.writerows(keep)
        counts, data = self.build([run])
        self.assertEqual(counts["on_route"], 1)
        self.assertEqual(data["dips"][0]["verdict"], "unclear")
        self.assertIsNone(data["dips"][0]["barometer_depth"])

    def test_refuses_profiles_for_another_network(self) -> None:
        other = self.root / "other.sqlite"
        write_elevation(other, "0000000000000000", {}, [])
        with self.assertRaises(ValueError):
            dips.build_page(self.network_path, other, self.runs, self.root / "x.html")

    def test_verdict_thresholds(self) -> None:
        dip = dips.Dip(1, 0.0, 5.0, SPACING_M, array("f"), array("f"), b"")
        for seen, expected in ((0.5, "fix"), (1.5, "fix"), (1.6, "unclear"), (2.9, "unclear"), (3.0, "real")):
            dip.crossings = [dips.Crossing("a", seen, [])]
            self.assertEqual(dips.verdict(dip)[0], expected, seen)
        self.assertTrue(math.isclose(dips.FIX_RATIO * 5.0, 1.5))


if __name__ == "__main__":
    unittest.main()
