"""Resolving each ride's setup from the database (see test_setup_db for the database setup)."""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pipeline.ride_setup import garmin_gear, read_ride_setup, resolve_ride, resolve_runs  # noqa: E402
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


DUMONT_GEAR = {"uuid": "11111111-aaaa-4bbb-8ccc-000000000001", "name": "Catrike Dumont"}
CRUZ_GEAR = {"uuid": "22222222-aaaa-4bbb-8ccc-000000000002", "name": "Cruz Q45"}


class GarminGearTests(DatabaseTestCase):
    """The bike from the activity's Garmin gear, with one sensor moving between bikes."""

    def setUp(self) -> None:
        super().setUp()
        build_dumont(self)  # xiao-1 on dumont from 2026-12-10; q45 has no wheels or mount yet
        self.sql("SELECT setup.set_garmin_gear('dumont', %s)", DUMONT_GEAR["uuid"])
        self.sql("SELECT setup.set_garmin_gear('q45', NULL, 'Cruz Q45')")
        self.sql("SELECT setup.set_wheel_suspension('q45', 'rear', 'swing_arm', 559, %s)", ts("2026-12-28T00:00:00"))
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()
        super().tearDown()

    def mount_on_q45(self, at: str) -> None:
        self.sql(
            "SELECT setup.install_sensor('xiao-1', 'q45', 'rear swing arm', 'removable clamp', 'rear', -6,"
            " 'wheel_side', at_time => %s)", ts(at))

    def test_the_gear_says_which_bike(self) -> None:
        run = make_run(self.root, "ride1", "2026-12-11T20:56:22Z")
        result = resolve_ride(self.conn, run, gear=DUMONT_GEAR)
        self.assertEqual((result["status"], result["bike"], result["bike_source"]),
                         ("resolved", "dumont", "garmin_gear"))
        self.assertEqual(result["garmin_gear"], DUMONT_GEAR)

    def test_same_setup_with_or_without_gear(self) -> None:
        run = make_run(self.root, "ride1", "2026-12-11T20:56:22Z")
        by_gear = resolve_ride(self.conn, run, gear=DUMONT_GEAR)
        by_install = resolve_ride(self.conn, run)
        self.assertEqual(by_gear["setup"], by_install["setup"])
        self.assertEqual(by_gear["setup_fingerprint"], by_install["setup_fingerprint"])
        self.assertEqual(by_install["bike_source"], "sensor_install")

    def test_a_new_bikes_gear_is_found_by_name_until_its_uuid_is_linked(self) -> None:
        self.mount_on_q45("2026-12-28T09:00:00")
        run = make_run(self.root, "cruz1", "2026-12-29T15:00:00Z")
        self.assertEqual(resolve_ride(self.conn, run, gear={"uuid": CRUZ_GEAR["uuid"], "name": "cruz q45"})["bike"], "q45")
        self.sql("SELECT setup.set_garmin_gear('q45', %s, 'Cruz Q45')", CRUZ_GEAR["uuid"])
        renamed = {"uuid": CRUZ_GEAR["uuid"], "name": "Cruz (renamed in Garmin)"}
        self.assertEqual(resolve_ride(self.conn, run, gear=renamed)["bike"], "q45")

    def test_moving_the_sensor_needs_no_record(self) -> None:
        # Mounted on q45 once, then moved back to the dumont (recorded), then to q45 again (not).
        self.mount_on_q45("2026-12-28T09:00:00")
        self.sql(
            "SELECT setup.install_sensor('xiao-1', 'dumont', 'rear swing arm', 'removable clamp', 'rear', 95,"
            " 'wheel_side', at_time => %s)", ts("2026-12-30T09:00:00"))
        cruz = resolve_ride(self.conn, make_run(self.root, "cruz2", "2027-01-02T15:00:00Z"), gear=CRUZ_GEAR | {"uuid": None})
        self.assertEqual((cruz["status"], cruz["bike"]), ("resolved", "q45"))
        [sensor] = cruz["setup"]["sensors"]
        self.assertEqual((sensor["axle_offset_mm"], sensor["wheel_motion_ratio"]), (-6, 1.011))
        # And a dumont ride while the install record says q45: the dumont's own clamp mount.
        dumont = resolve_ride(self.conn, make_run(self.root, "ride9", "2026-12-29T15:00:00Z"), gear=DUMONT_GEAR)
        self.assertEqual((dumont["status"], dumont["setup"]["sensors"][0]["axle_offset_mm"]), ("resolved", 95))

    def test_held_until_the_sensor_has_a_mount_on_that_bike(self) -> None:
        run = make_run(self.root, "cruz1", "2026-12-29T15:00:00Z")
        result = resolve_ride(self.conn, run, gear=CRUZ_GEAR)
        self.assertEqual((result["status"], result["bike"]), ("held", "q45"))
        self.assertIn("no mount recorded on q45", result["reason"])
        self.mount_on_q45("2026-12-28T09:00:00")
        self.assertEqual(resolve_ride(self.conn, run, gear=CRUZ_GEAR)["status"], "resolved")

    def test_a_mount_recorded_after_the_ride_does_not_count(self) -> None:
        self.mount_on_q45("2026-12-30T09:00:00")
        result = resolve_ride(self.conn, make_run(self.root, "cruz1", "2026-12-29T15:00:00Z"), gear=CRUZ_GEAR)
        self.assertEqual(result["status"], "held")

    def test_held_when_the_gear_is_linked_to_no_bike(self) -> None:
        run = make_run(self.root, "ride1", "2026-12-11T20:56:22Z")
        result = resolve_ride(self.conn, run, gear={"uuid": "33333333-0000-4000-8000-000000000003", "name": "Loaner"})
        self.assertEqual(result["status"], "held")
        self.assertIn('Garmin gear "Loaner"', result["reason"])

    def test_gear_is_read_from_the_bronze_description(self) -> None:
        bronze = self.root / "bronze"
        bronze.mkdir()
        (bronze / "ride1.json").write_text(json.dumps({"gear": [
            {"gearTypeName": "Shoes", "uuid": "x", "customMakeModel": "Shoes"},
            {"gearTypeName": "Bike", "uuid": DUMONT_GEAR["uuid"], "displayName": None,
             "customMakeModel": "Catrike Dumont", "gearMakeName": "Other"},
        ]}), encoding="utf-8")
        (bronze / "ride2.json").write_text(json.dumps({"gear": []}), encoding="utf-8")
        self.assertEqual(garmin_gear(bronze / "ride1.json"), DUMONT_GEAR)
        self.assertIsNone(garmin_gear(bronze / "ride2.json"))
        self.assertIsNone(garmin_gear(bronze / "missing.json"))
        run = make_run(self.root, "ride1", "2026-12-11T20:56:22Z")
        [(_, result, _)] = resolve_runs(self.conn, [run], bronze_directory=bronze)
        self.assertEqual(result["bike_source"], "garmin_gear")

    def test_a_held_bikes_rides_are_held_with_their_setup(self) -> None:
        self.mount_on_q45("2026-12-28T09:00:00")
        self.sql("SELECT setup.hold_bike('q45', 'new bike, not checked yet')")
        run = make_run(self.root, "cruz1", "2026-12-29T15:00:00Z")
        result = resolve_ride(self.conn, run, gear=CRUZ_GEAR)
        self.assertEqual((result["status"], result["bike"]), ("held", "q45"))
        self.assertIn("q45 is held off the map: new bike", result["reason"])
        self.assertEqual(result["setup"]["sensors"][0]["axle_offset_mm"], -6)
        self.assertIsNotNone(result["setup_fingerprint"])
        dumont = resolve_ride(self.conn, make_run(self.root, "ride1", "2026-12-11T20:56:22Z"), gear=DUMONT_GEAR)
        self.assertEqual(dumont["status"], "resolved")
        self.sql("SELECT setup.hold_bike('q45', NULL)")
        self.assertEqual(resolve_ride(self.conn, run, gear=CRUZ_GEAR)["status"], "resolved")

    def test_contributors_bikes_are_not_matched_for_the_owner(self) -> None:
        friend = self.one("SELECT setup.add_contributor('friend@example.com')")
        with self.conn.transaction():
            self.sql("SELECT set_config('randosense.contributor', %s, true)", str(friend))
            self.sql("SELECT setup.add_bike('loaner')")
            self.sql("SELECT setup.set_garmin_gear('loaner', NULL, 'Loaner')")
        result = resolve_ride(self.conn, make_run(self.root, "ride1", "2026-12-11T20:56:22Z"),
                              gear={"uuid": None, "name": "Loaner"})
        self.assertEqual(result["status"], "held")
