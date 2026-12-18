"""Resolving each ride's setup from the database (see test_setup_db for the database setup)."""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pipeline.ride_setup import read_ride_setup, resolve_ride, resolve_runs  # noqa: E402
from pipeline.tests.test_setup_db import DatabaseTestCase, build_dumont, ts  # noqa: E402


def make_run(root: Path, activity_id: str, start: str) -> Path:
    run = root / f"{activity_id}-abc"
    run.mkdir()
    (run / "manifest.json").write_text(
        json.dumps({"activity_id": activity_id, "content_sha256": "abc"}), encoding="utf-8"
    )
    (run / "silver_records.csv").write_text(
        f"timestamp,latitude_deg\n{start},0.0\n2026-12-31T00:00:00Z,0.0\n", encoding="utf-8"
    )
    return run


class RideSetupTests(DatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        build_dumont(self)  # strap from 2026-12-10 12:00Z, clamp from 2026-12-11 12:00Z
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()
        super().tearDown()

    def test_bike_comes_from_the_sensor_install_until_gear_exists(self) -> None:
        run = make_run(self.root, "ride1", "2026-12-11T20:56:22Z")
        result = resolve_ride(self.conn, run)
        self.assertEqual(result["status"], "resolved")
        self.assertEqual((result["sensor"], result["sensor_source"]), ("xiao-1", "only_sensor"))
        self.assertEqual((result["bike"], result["bike_source"]), ("dumont", "sensor_install"))
        self.assertEqual(result["setup"]["sensors"][0]["mount_method"], "removable clamp")
        self.assertEqual(result["ride_start"], "2026-12-11T20:56:22Z")

    def test_same_setup_same_fingerprint_and_rerun_is_idempotent(self) -> None:
        first = make_run(self.root, "ride1", "2026-12-11T20:56:22Z")
        second = make_run(self.root, "ride2", "2026-12-12T19:50:28Z")
        strap = make_run(self.root, "ride0", "2026-12-10T20:49:00Z")
        results = resolve_runs(self.conn, [first, second, strap])
        prints = [result["setup_fingerprint"] for _, result, _ in results]
        self.assertEqual(prints[0], prints[1])
        self.assertNotEqual(prints[0], prints[2])
        self.assertTrue(all(changed for _, _, changed in results))
        self.assertFalse(any(changed for _, _, changed in resolve_runs(self.conn, [first, second, strap])))

    def test_editing_history_changes_the_fingerprint(self) -> None:
        run = make_run(self.root, "ride1", "2026-12-11T20:56:22Z")
        before = resolve_runs(self.conn, [run])[0][1]["setup_fingerprint"]
        # "Actually the rear was at 58 then": a correction to older history, in plain SQL.
        self.sql(
            "UPDATE setup.tire_pressure SET pressure_psi = 58 FROM setup.tires t"
            " WHERE t.id = tire_id AND t.name = 'rear'"
        )
        [(_, result, changed)] = resolve_runs(self.conn, [run])
        self.assertTrue(changed)
        self.assertNotEqual(result["setup_fingerprint"], before)
        self.assertEqual(read_ride_setup(run)["setup_fingerprint"], result["setup_fingerprint"])

    def test_held_when_the_sensor_was_not_installed(self) -> None:
        run = make_run(self.root, "yard", "2026-12-09T23:00:00Z")
        result = resolve_ride(self.conn, run)
        self.assertEqual(result["status"], "held")
        self.assertIn("not installed", result["reason"])
        self.assertIsNone(result["setup_fingerprint"])

    def test_held_when_the_bike_disagrees_with_the_install(self) -> None:
        run = make_run(self.root, "ride1", "2026-12-11T20:56:22Z")
        result = resolve_ride(self.conn, run, bike="q45")
        self.assertEqual(result["status"], "held")
        self.assertIn("installed on dumont", result["reason"])
        self.assertEqual(resolve_ride(self.conn, run, bike="dumont")["status"], "resolved")

    def test_needs_a_sensor_name_once_there_are_several(self) -> None:
        self.sql("INSERT INTO setup.sensors (name) VALUES ('xiao-2')")
        run = make_run(self.root, "ride1", "2026-12-11T20:56:22Z")
        with self.assertRaisesRegex(ValueError, "--sensor"):
            resolve_ride(self.conn, run)
        self.assertEqual(resolve_ride(self.conn, run, sensor="xiao-1")["status"], "resolved")

    def test_owners_rides_are_contributor_1(self) -> None:
        run = make_run(self.root, "ride1", "2026-12-11T20:56:22Z")
        self.assertEqual(resolve_ride(self.conn, run)["contributor_id"], 1)

    def test_a_contributors_sensor_does_not_count_against_the_owners_only_sensor(self) -> None:
        friend = self.one("SELECT setup.add_contributor('friend@example.com')")
        with self.conn.transaction():
            self.sql("SELECT set_config('randosense.contributor', %s, true)", str(friend))
            self.sql("INSERT INTO setup.sensors (name) VALUES ('xiao-2')")
        run = make_run(self.root, "ride1", "2026-12-11T20:56:22Z")
        self.assertEqual(resolve_ride(self.conn, run)["sensor"], "xiao-1")

    def test_new_contributors_rides_are_held_until_their_privacy_areas_are_ready(self) -> None:
        friend = self.one("SELECT setup.add_contributor('friend@example.com')")
        run = make_run(self.root, f"c{friend}-20261221T150000Z", "2026-12-21T15:00:00Z")
        # Held before anything else is looked at: no sensor or bike is needed yet.
        result = resolve_ride(self.conn, run)
        self.assertEqual((result["status"], result["contributor_id"]), ("held", friend))
        self.assertIn("privacy areas are not marked ready", result["reason"])
        self.assertIsNone(result["sensor"])
        self.assertIsNone(result["setup"])

        self.sql("SELECT set_config('randosense.contributor', %s, false)", str(friend))
        self.sql("INSERT INTO setup.sensors (name) VALUES ('xiao-2')")
        self.sql("SELECT setup.add_bike('dumont')")
        self.sql(
            "SELECT setup.install_sensor('xiao-2', 'dumont', 'seat stay', 'zip tie', 'rear', 120, 'wheel_side',"
            " at_time => %s)", ts("2026-12-20T00:00:00"))
        self.assertEqual(resolve_ride(self.conn, run)["status"], "held")
        self.sql("SELECT setup.set_privacy_ready(%s)", friend)
        result = resolve_ride(self.conn, run)
        self.assertEqual((result["status"], result["sensor"], result["bike"]), ("resolved", "xiao-2", "dumont"))

    def test_each_ride_is_resolved_as_its_own_contributor(self) -> None:
        friend = self.one("SELECT setup.add_contributor('friend@example.com')")
        self.sql("SELECT setup.set_privacy_ready(%s)", friend)
        with self.conn.transaction():
            self.sql("SELECT set_config('randosense.contributor', %s, true)", str(friend))
            self.sql("INSERT INTO setup.sensors (name) VALUES ('xiao-2')")
            self.sql("SELECT setup.add_bike('dumont')")
            self.sql(
                "SELECT setup.install_sensor('xiao-2', 'dumont', 'seat stay', 'zip tie', 'rear', 120,"
                " 'wheel_side', at_time => %s)", ts("2026-12-20T00:00:00"))
        theirs = make_run(self.root, f"c{friend}-20261221T150000Z", "2026-12-21T15:00:00Z")
        mine = make_run(self.root, "ride1", "2026-12-11T20:56:22Z")
        for _ in range(2):  # the session switches back and forth
            friend_ride, owner_ride = resolve_ride(self.conn, theirs), resolve_ride(self.conn, mine)
            self.assertEqual((friend_ride["contributor_id"], friend_ride["sensor"], friend_ride["bike"]),
                             (friend, "xiao-2", "dumont"))
            self.assertEqual((owner_ride["contributor_id"], owner_ride["sensor"]), (1, "xiao-1"))
