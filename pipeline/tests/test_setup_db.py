"""Setup-tracking schema and functions, against a real Postgres.

Skipped unless $RANDOSENSE_TEST_DATABASE_URL points at a server where the tests may create and
drop databases, for example a throwaway container:

    docker run -d --name rs-testdb -p 55432:5432 -e POSTGRES_PASSWORD=test postgres:17-alpine
    export RANDOSENSE_TEST_DATABASE_URL=postgresql://postgres:test@localhost:55432/postgres
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

try:
    import psycopg
    from psycopg import errors
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
except ImportError:  # pragma: no cover - psycopg is in requirements.txt
    psycopg = None

ADMIN_URL = os.environ.get("RANDOSENSE_TEST_DATABASE_URL")
GARAGE_ROLE = "randosense_garage"
GARAGE_PASSWORD = "garage-test"
PIPELINE_ROLE = "randosense_pipeline"
PIPELINE_PASSWORD = "pipeline-test"
CONTRIBUTOR_ROLE = "randosense_contributor"
CONTRIBUTOR_PASSWORD = "contributor-test"


def ts(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


@unittest.skipUnless(psycopg and ADMIN_URL, "set RANDOSENSE_TEST_DATABASE_URL to run database tests")
class DatabaseTestCase(unittest.TestCase):
    """Each test gets a fresh database with the migrations applied."""

    def setUp(self) -> None:
        from pipeline.db.migrate import migrate

        self.db_name = f"rs_test_{uuid.uuid4().hex[:12]}"
        with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
            admin.execute(f'CREATE DATABASE "{self.db_name}"')
            # Roles are server-wide; in the cluster this one is a CNPG managed role.
            for role, password in (
                (GARAGE_ROLE, GARAGE_PASSWORD),
                (PIPELINE_ROLE, PIPELINE_PASSWORD),
                (CONTRIBUTOR_ROLE, CONTRIBUTOR_PASSWORD),
            ):
                if admin.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone() is None:
                    admin.execute(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'")
        params = conninfo_to_dict(ADMIN_URL)
        params["dbname"] = self.db_name
        self.url = make_conninfo(**params)
        self.conn = psycopg.connect(self.url, autocommit=True)
        self.applied = migrate(self.conn)

    def garage_url(self) -> str:
        return self.role_url(GARAGE_ROLE, GARAGE_PASSWORD)

    def role_url(self, role: str, password: str) -> str:
        params = conninfo_to_dict(self.url)
        params.update(user=role, password=password)
        return make_conninfo(**params)

    def tearDown(self) -> None:
        self.conn.close()
        with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{self.db_name}" WITH (FORCE)')

    def sql(self, query: str, *params):
        return self.conn.execute(query, params)

    def one(self, query: str, *params):
        return self.sql(query, *params).fetchone()[0]


class MigrationTests(DatabaseTestCase):
    def test_applies_once_and_then_is_up_to_date(self) -> None:
        from pipeline.db.migrate import migrate

        self.assertEqual(self.applied, ["0001_setup", "0002_garage_role", "0003_sensor_placement", "0004_pipeline_role",
                                        "0005_contributors", "0006_backfill_load", "0007_garmin_gear", "0008_bike_hold",
                                        "0009_rename_bike"])
        self.assertEqual(migrate(self.conn), [])

    def test_refuses_an_edited_migration(self) -> None:
        from pipeline.db.migrate import MIGRATIONS_DIR, migrate

        with tempfile.TemporaryDirectory() as temp_dir:
            copy = Path(temp_dir)
            for path in MIGRATIONS_DIR.glob("*.sql"):
                shutil.copy(path, copy / path.name)
            edited = copy / "0001_setup.sql"
            edited.write_text(edited.read_text() + "\n-- edited\n")
            with self.assertRaisesRegex(ValueError, "changed after it was applied"):
                migrate(self.conn, copy)


def build_dumont(test: DatabaseTestCase) -> None:
    """The real setup so far: the Dumont trike, its wheels and tires, and the sensor's two mounts."""
    test.sql("INSERT INTO setup.bikes (name) VALUES ('dumont'), ('q45')")
    test.sql(
        "INSERT INTO setup.wheels (name, etrto_bead_seat_mm) VALUES "
        "('dumont front left', 406), ('dumont front right', 406), ('dumont rear', 559)"
    )
    test.sql(
        "INSERT INTO setup.tires (name, model, nominal_width_mm) VALUES "
        "('fl', 'Marathon Racer', 40), ('fr', 'Marathon Racer', 40), ('rear', 'Marathon Racer', 40)"
    )
    test.sql("INSERT INTO setup.sensors (name) VALUES ('xiao-1')")
    start = ts("2026-12-01T00:00:00")
    for wheel, position, tire in (
        ("dumont front left", "front_left", "fl"),
        ("dumont front right", "front_right", "fr"),
        ("dumont rear", "rear", "rear"),
    ):
        test.sql("SELECT setup.mount_wheel(%s, 'dumont', %s, %s)", wheel, position, start)
        test.sql("SELECT setup.mount_tire(%s, %s, %s)", tire, wheel, start)
        test.sql("SELECT setup.set_pressure(%s, 60, %s)", tire, start)
    test.sql(
        "SELECT setup.install_sensor('xiao-1', 'dumont', 'rear swing arm', 'strap', 'rear', 51, 'wheel_side', at_time => %s)",
        ts("2026-12-10T12:00:00"),
    )
    test.sql(
        "SELECT setup.install_sensor('xiao-1', 'dumont', 'rear swing arm', 'removable clamp', 'rear', 95, 'wheel_side',"
        " at_time => %s)",
        ts("2026-12-11T12:00:00"),
    )


class SetupFunctionTests(DatabaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        build_dumont(self)

    def resolve(self, bike: str, at: str) -> dict:
        return self.one("SELECT setup.resolve_setup(%s, %s)", bike, ts(at))

    def test_resolves_the_whole_setup_at_a_moment(self) -> None:
        first = self.resolve("dumont", "2026-12-10T20:00:00")
        self.assertEqual([w["position"] for w in first["wheels"]], ["front_left", "front_right", "rear"])
        rear = first["wheels"][2]
        self.assertEqual(rear["etrto_bead_seat_mm"], 559)
        self.assertEqual(rear["tire"]["model"], "Marathon Racer")
        self.assertEqual(rear["tire"]["pressure_psi"], 60)
        self.assertEqual(first["sensors"][0]["mount_method"], "strap")
        second = self.resolve("dumont", "2026-12-11T20:00:00")
        self.assertEqual(second["sensors"][0]["mount_method"], "removable clamp")
        self.assertEqual(second["sensors"][0]["axle_offset_mm"], 95)

    def test_equal_setups_resolve_to_equal_json(self) -> None:
        self.assertEqual(
            self.resolve("dumont", "2026-12-12T20:00:00"), self.resolve("dumont", "2026-12-13T20:00:00")
        )
        self.assertNotEqual(
            self.resolve("dumont", "2026-12-10T20:00:00"), self.resolve("dumont", "2026-12-11T20:00:00")
        )

    def test_before_anything_was_set_up(self) -> None:
        empty = self.resolve("dumont", "2026-11-01T00:00:00")
        self.assertEqual((empty["wheels"], empty["sensors"]), ([], []))
        self.assertIsNone(self.one("SELECT setup.resolve_setup('no such bike', now())"))

    def test_pressure_change_closes_the_previous_setting(self) -> None:
        self.sql("SELECT setup.set_pressure('rear', 55, %s)", ts("2026-12-12T08:00:00"))
        self.assertEqual(self.resolve("dumont", "2026-12-12T07:59:59")["wheels"][2]["tire"]["pressure_psi"], 60)
        self.assertEqual(self.resolve("dumont", "2026-12-12T08:00:00")["wheels"][2]["tire"]["pressure_psi"], 55)
        rows = self.sql(
            "SELECT pressure_psi, valid_to FROM setup.tire_pressure tp JOIN setup.tires t ON t.id = tp.tire_id"
            " WHERE t.name = 'rear' ORDER BY valid_from"
        ).fetchall()
        self.assertEqual(rows, [(60, ts("2026-12-12T08:00:00")), (55, None)])

    def test_changes_are_append_only(self) -> None:
        self.sql("SELECT setup.set_pressure('rear', 55, %s)", ts("2026-12-12T08:00:00"))
        with self.assertRaisesRegex(errors.InvalidParameterValue, "already has a change"):
            self.sql("SELECT setup.set_pressure('rear', 58, %s)", ts("2026-12-11T08:00:00"))
        with self.assertRaisesRegex(errors.InvalidParameterValue, "already has a change"):
            self.sql("SELECT setup.set_pressure('rear', 58, %s)", ts("2026-12-12T08:00:00"))  # same moment

    def test_wheel_moves_to_another_bike(self) -> None:
        self.sql("SELECT setup.mount_wheel('dumont rear', 'q45', 'rear', %s)", ts("2026-12-13T00:00:00"))
        dumont = self.resolve("dumont", "2026-12-13T12:00:00")
        q45 = self.resolve("q45", "2026-12-13T12:00:00")
        self.assertEqual([w["position"] for w in dumont["wheels"]], ["front_left", "front_right"])
        self.assertEqual(q45["wheels"][0]["wheel"], "dumont rear")
        self.assertEqual(q45["wheels"][0]["tire"]["pressure_psi"], 60)  # the tire and its pressure came along

    def test_new_wheel_replaces_the_one_in_that_position(self) -> None:
        self.sql("INSERT INTO setup.wheels (name, etrto_bead_seat_mm) VALUES ('aeolus rear', 622)")
        self.sql("SELECT setup.mount_wheel('aeolus rear', 'dumont', 'rear', %s)", ts("2026-12-13T00:00:00"))
        rear = self.resolve("dumont", "2026-12-13T12:00:00")["wheels"][2]
        self.assertEqual((rear["wheel"], rear["tire"]), ("aeolus rear", None))

    def test_tire_moves_to_another_wheel(self) -> None:
        self.sql("SELECT setup.mount_tire('fl', 'dumont front right', %s)", ts("2026-12-13T00:00:00"))
        wheels = self.resolve("dumont", "2026-12-13T12:00:00")["wheels"]
        self.assertIsNone(wheels[0]["tire"])  # front left lost its tire
        self.assertEqual(wheels[1]["tire"]["name"], "fl")  # and fr was taken off front right

    def test_sensor_bike_at(self) -> None:
        self.assertEqual(self.one("SELECT setup.sensor_bike_at('xiao-1', %s)", ts("2026-12-12T00:00:00")), "dumont")
        self.sql(
            "SELECT setup.install_sensor('xiao-1', 'q45', 'rear dropout', 'clamp', 'rear', 0, 'wheel_side', at_time => %s)",
            ts("2026-12-13T00:00:00"),
        )
        self.assertEqual(self.one("SELECT setup.sensor_bike_at('xiao-1', %s)", ts("2026-12-13T12:00:00")), "q45")
        self.sql("SELECT setup.remove_sensor('xiao-1', %s)", ts("2026-12-14T00:00:00"))
        self.assertIsNone(self.one("SELECT setup.sensor_bike_at('xiao-1', %s)", ts("2026-12-14T12:00:00")))

    def test_suspension_firmware_and_load(self) -> None:
        at = ts("2026-12-12T00:00:00")
        self.sql("SELECT setup.set_suspension('dumont', 'rear shock', '120 psi', %s)", at)
        self.sql("SELECT setup.set_firmware('xiao-1', 'v1.0.0', %s)", at)
        self.sql("SELECT setup.set_load('dumont', 110, 'rider + bags', %s)", at)
        setup = self.resolve("dumont", "2026-12-12T12:00:00")
        self.assertEqual(setup["suspension"], {"rear shock": "120 psi"})
        self.assertEqual(setup["sensors"][0]["firmware"], "v1.0.0")
        self.assertEqual(setup["total_kg"], 110)

    def test_backfill_load_fills_the_gap_before_a_later_mass(self) -> None:
        with self.assertRaisesRegex(errors.InvalidParameterValue, "no total mass after"):
            self.sql("SELECT setup.backfill_load('dumont', 100, %s)", ts("2026-12-20T00:00:00"))
        self.sql("SELECT setup.set_load('dumont', 116, NULL, %s)", ts("2026-12-22T10:00:00"))
        # set_load only appends, so it can't reach back before the later mass.
        with self.assertRaisesRegex(errors.InvalidParameterValue, "already has a change"):
            self.sql("SELECT setup.set_load('dumont', 116, NULL, %s)", ts("2026-12-20T10:00:00"))
        self.sql("SELECT setup.backfill_load('dumont', 116, %s, 'weighed later')", ts("2026-12-20T10:00:00"))
        self.assertIsNone(self.resolve("dumont", "2026-12-19T12:00:00")["total_kg"])
        self.assertEqual(self.resolve("dumont", "2026-12-21T12:00:00")["total_kg"], 116)
        self.assertEqual(self.resolve("dumont", "2026-12-22T12:00:00")["total_kg"], 116)
        self.assertEqual(self.one("SELECT valid_to FROM setup.bike_load WHERE notes = 'weighed later'"),
                         ts("2026-12-22T10:00:00"))
        # Only into a gap, and only before a recorded mass.
        with self.assertRaisesRegex(errors.InvalidParameterValue, "already has a total mass"):
            self.sql("SELECT setup.backfill_load('dumont', 100, %s)", ts("2026-12-21T00:00:00"))

    def test_unknown_names_are_refused(self) -> None:
        with self.assertRaisesRegex(errors.NoDataFound, 'no tire named "nope"'):
            self.sql("SELECT setup.set_pressure('nope', 60)")

    def test_exclusion_constraints_block_impossible_states(self) -> None:
        # Bypassing the functions: a second tire on a wheel that already has one.
        self.sql("INSERT INTO setup.tires (name, model) VALUES ('spare', 'Marathon Racer')")
        with self.assertRaises(errors.ExclusionViolation):
            self.sql(
                "INSERT INTO setup.tire_on_wheel (tire_id, wheel_id, valid_from)"
                " SELECT t.id, w.id, %s FROM setup.tires t, setup.wheels w"
                " WHERE t.name = 'spare' AND w.name = 'dumont rear'",
                ts("2026-12-12T00:00:00"),
            )
        # The sensor on two bikes at once.
        with self.assertRaises(errors.ExclusionViolation):
            self.sql(
                "INSERT INTO setup.sensor_install (sensor_id, bike_id, mount_location, mount_method, valid_from)"
                " SELECT s.id, b.id, 'frame', 'tape', %s FROM setup.sensors s, setup.bikes b"
                " WHERE s.name = 'xiao-1' AND b.name = 'q45'",
                ts("2026-12-12T00:00:00"),
            )



class PlacementTests(DatabaseTestCase):
    """Where the sensor sits relative to an axle, and how that wheel is suspended."""

    def setUp(self) -> None:
        super().setUp()
        build_dumont(self)
        start = ts("2026-12-10T00:00:00")
        self.sql("SELECT setup.set_wheel_suspension('dumont', 'front_left', 'inline', at_time => %s)", start)
        self.sql("SELECT setup.set_wheel_suspension('dumont', 'rear', 'swing_arm', at_time => %s)", start)

    def sensor(self, at: str) -> dict:
        return self.one("SELECT setup.resolve_setup('dumont', %s)", ts(at))["sensors"][0]

    def wheel(self, position: str, at: str) -> dict:
        wheels = self.one("SELECT setup.resolve_setup('dumont', %s)", ts(at))["wheels"]
        return next(w for w in wheels if w["position"] == position)

    def test_suspension_and_placement_resolve(self) -> None:
        self.assertEqual(self.wheel("front_left", "2026-12-12T00:00:00")["suspension"],
                         {"type": "inline", "pivot_offset_mm": None})
        self.assertIsNone(self.wheel("front_right", "2026-12-12T00:00:00")["suspension"])
        sensor = self.sensor("2026-12-12T00:00:00")
        self.assertEqual((sensor["axle"], sensor["attached_to"], sensor["sprung"]), ("rear", "wheel_side", False))
        self.assertIsNone(sensor["wheel_motion_ratio"])  # pivot not measured yet

    def test_motion_ratio_once_the_pivot_is_known(self) -> None:
        self.sql("SELECT setup.correct_wheel_suspension('dumont', 'rear', %s, 'swing_arm', 380)",
                 ts("2026-12-10T00:00:00"))
        self.assertEqual(self.sensor("2026-12-10T20:00:00")["wheel_motion_ratio"], 0.866)  # 1 - 51/380
        self.assertEqual(self.sensor("2026-12-11T20:00:00")["wheel_motion_ratio"], 0.75)  # 1 - 95/380
        # A correction does not split the history: still one row for the rear.
        self.assertEqual(self.one("SELECT count(*) FROM setup.wheel_suspension WHERE position = 'rear'"), 1)

    def test_inline_wheel_side_moves_with_the_wheel_and_frame_is_sprung(self) -> None:
        at = ts("2026-12-13T00:00:00")
        self.sql("SELECT setup.install_sensor('xiao-1', 'dumont', 'front left knuckle', 'clamp',"
                 " 'front_left', 0, 'wheel_side', at_time => %s)", at)
        self.assertEqual(self.sensor("2026-12-13T12:00:00")["wheel_motion_ratio"], 1)
        self.sql("SELECT setup.set_install_placement('xiao-1', %s, 'front_left', -300, 'frame')", at)
        sensor = self.sensor("2026-12-13T12:00:00")
        self.assertEqual((sensor["axle_offset_mm"], sensor["sprung"]), (-300, True))
        self.assertIsNone(sensor["wheel_motion_ratio"])

    def test_unknown_suspension_leaves_sprung_unknown(self) -> None:
        self.sql("SELECT setup.install_sensor('xiao-1', 'dumont', 'boom', 'clamp', 'front_right', -200, 'frame',"
                 " at_time => %s)", ts("2026-12-13T00:00:00"))
        self.assertIsNone(self.sensor("2026-12-13T12:00:00")["sprung"])

    def test_refuses_a_swing_arm_sensor_past_the_pivot_or_well_behind_the_axle(self) -> None:
        self.sql("SELECT setup.correct_wheel_suspension('dumont', 'rear', %s, 'swing_arm', 380)",
                 ts("2026-12-10T00:00:00"))
        for offset in (380, 400, -60):
            with self.subTest(offset=offset), self.assertRaises(errors.InvalidParameterValue):
                self.sql("SELECT setup.install_sensor('xiao-1', 'dumont', 'rear swing arm', 'clamp',"
                         " 'rear', %s, 'wheel_side', at_time => %s)", offset, ts("2026-12-13T00:00:00"))

    def test_a_swing_arm_sensor_may_sit_on_the_dropout_just_behind_the_axle(self) -> None:
        self.sql("SELECT setup.correct_wheel_suspension('dumont', 'rear', %s, 'swing_arm', 559)",
                 ts("2026-12-10T00:00:00"))
        self.sql("SELECT setup.install_sensor('xiao-1', 'dumont', 'rear dropout', 'clamp',"
                 " 'rear', -6, 'wheel_side', at_time => %s)", ts("2026-12-13T00:00:00"))
        self.assertEqual(self.sensor("2026-12-13T12:00:00")["wheel_motion_ratio"], 1.011)

    def test_renaming_a_bike_keeps_its_history(self) -> None:
        before = self.one("SELECT setup.resolve_setup(%s, %s)", "dumont", ts("2026-12-12T00:00:00"))
        self.sql("SELECT setup.rename_bike('dumont', ' Catrike Dumont ')")
        after = self.one("SELECT setup.resolve_setup(%s, %s)", "Catrike Dumont", ts("2026-12-12T00:00:00"))
        self.assertEqual((after["bike"], after["wheels"], after["sensors"]),
                         ("Catrike Dumont", before["wheels"], before["sensors"]))
        with self.assertRaises(errors.NoDataFound):
            self.sql("SELECT setup.rename_bike('dumont', 'again')")
        with self.assertRaises(errors.InvalidParameterValue):
            self.sql("SELECT setup.rename_bike('Catrike Dumont', ' ')")

    def test_placement_needs_axle_and_attachment(self) -> None:
        with self.assertRaises(errors.InvalidParameterValue):
            self.sql("SELECT setup.install_sensor('xiao-1', 'dumont', 'rear', 'clamp', NULL, 10, 'frame')")
        with self.assertRaises(errors.CheckViolation):
            self.sql("SELECT setup.set_wheel_suspension('dumont', 'front_right', 'inline', 300)")

    def test_corrections_need_a_record_in_effect(self) -> None:
        with self.assertRaises(errors.NoDataFound):
            self.sql("SELECT setup.correct_wheel_suspension('dumont', 'front_right', now(), 'none')")


class GarageRoleTests(DatabaseTestCase):
    """The garage page's role reads setup and changes it only through the functions."""

    def setUp(self) -> None:
        super().setUp()
        build_dumont(self)
        self.garage = psycopg.connect(self.garage_url(), autocommit=True)
        self.addCleanup(self.garage.close)

    def test_reads_tables_and_resolves_setup(self) -> None:
        names = [r[0] for r in self.garage.execute("SELECT name FROM setup.bikes ORDER BY name")]
        self.assertEqual(names, ["dumont", "q45"])
        setup = self.garage.execute(
            "SELECT setup.resolve_setup('dumont', %s)", (ts("2026-12-12T00:00:00"),)
        ).fetchone()[0]
        self.assertEqual(setup["sensors"][0]["mount_method"], "removable clamp")

    def test_changes_through_functions(self) -> None:
        self.garage.execute("SELECT setup.set_pressure('rear', 55, %s)", (ts("2026-12-13T00:00:00"),))
        self.garage.execute("SELECT setup.remove_sensor('xiao-1', %s)", (ts("2026-12-13T00:00:00"),))
        self.assertEqual(
            self.one("SELECT pressure_psi FROM setup.tire_pressure WHERE valid_to IS NULL AND tire_id = "
                     "(SELECT id FROM setup.tires WHERE name = 'rear')"),
            55,
        )
        self.assertIsNone(self.one("SELECT setup.sensor_bike_at('xiao-1', %s)", ts("2026-12-14T00:00:00")))

    def test_function_errors_still_reach_the_caller(self) -> None:
        with self.assertRaises(errors.NoDataFound):
            self.garage.execute("SELECT setup.set_pressure('no such tire', 55)")

    def test_cannot_write_tables_directly(self) -> None:
        for statement in (
            "INSERT INTO setup.bikes (name) VALUES ('stolen')",
            "UPDATE setup.tire_pressure SET pressure_psi = 10",
            "DELETE FROM setup.sensor_install",
        ):
            with self.subTest(statement=statement), self.assertRaises(errors.InsufficientPrivilege):
                self.garage.execute(statement)

    def test_cannot_call_the_helpers(self) -> None:
        # _end_at builds SQL from its arguments; running it as the owner would be an injection.
        with self.assertRaises(errors.InsufficientPrivilege):
            self.garage.execute(
                "SELECT setup._end_at('bikes', 'true; DROP TABLE setup.bikes; --', now(), 1)"
            )
        with self.assertRaises(errors.InsufficientPrivilege):
            self.garage.execute("SELECT setup._id('bikes', 'dumont')")

    def test_installs_with_placement_but_cannot_change_suspension(self) -> None:
        self.garage.execute(
            "SELECT setup.install_sensor('xiao-1', 'q45', 'rear dropout', 'clamp', 'rear', 0, 'wheel_side',"
            " at_time => %s)", (ts("2026-12-13T00:00:00"),))
        self.assertEqual(self.one("SELECT setup.sensor_bike_at('xiao-1', %s)", ts("2026-12-13T12:00:00")), "q45")
        self.garage.execute("SELECT * FROM setup.wheel_suspension")
        for statement in (
            "SELECT setup.set_wheel_suspension('dumont', 'rear', 'none')",
            "SELECT setup.correct_wheel_suspension('dumont', 'rear', now(), 'none')",
            "SELECT setup.set_install_placement('xiao-1', now(), 'rear', 0, 'frame')",
        ):
            with self.subTest(statement=statement), self.assertRaises(errors.InsufficientPrivilege):
                self.garage.execute(statement)

    def test_cannot_create_objects_in_setup(self) -> None:
        with self.assertRaises(errors.InsufficientPrivilege):
            self.garage.execute("CREATE TABLE setup.mine (x int)")



class PipelineRoleTests(DatabaseTestCase):
    """The pipeline jobs' role resolves setups and can change nothing."""

    def setUp(self) -> None:
        super().setUp()
        build_dumont(self)
        self.pipeline = psycopg.connect(self.role_url(PIPELINE_ROLE, PIPELINE_PASSWORD), autocommit=True)
        self.addCleanup(self.pipeline.close)

    def test_resolves_setups(self) -> None:
        at = (ts("2026-12-12T00:00:00"),)
        setup = self.pipeline.execute("SELECT setup.resolve_setup('dumont', %s)", at).fetchone()[0]
        self.assertEqual(setup["sensors"][0]["mount_method"], "removable clamp")
        self.assertEqual(self.pipeline.execute("SELECT setup.sensor_bike_at('xiao-1', %s)", at).fetchone()[0], "dumont")

    def test_finds_the_bike_for_a_rides_gear(self) -> None:
        self.sql("SELECT setup.set_garmin_gear('dumont', NULL, 'Catrike Dumont')")
        at = ts("2026-12-12T00:00:00")
        bike = self.pipeline.execute("SELECT setup.bike_for_gear(NULL, 'catrike dumont')").fetchone()[0]
        self.assertEqual(bike, "dumont")
        setup = self.pipeline.execute("SELECT setup.resolve_ride_setup('dumont', 'xiao-1', %s)", (at,)).fetchone()[0]
        self.assertEqual(setup["sensors"][0]["mount_method"], "removable clamp")

    def test_cannot_change_anything(self) -> None:
        for statement in (
            "SELECT setup.set_pressure('rear', 55)",
            "SELECT setup.remove_sensor('xiao-1')",
            "INSERT INTO setup.bikes (name) VALUES ('stolen')",
            "UPDATE setup.tire_pressure SET pressure_psi = 10",
            "SELECT setup.set_garmin_gear('dumont', 'stolen')",
            "SELECT setup.hold_bike('dumont', 'stolen')",
        ):
            with self.subTest(statement=statement), self.assertRaises(errors.InsufficientPrivilege):
                self.pipeline.execute(statement)


class ContributorTests(DatabaseTestCase):
    """Contributors: each one's setup is theirs alone, and the owner's keeps working as before."""

    AT = ts("2026-12-20T12:00:00")

    def setUp(self) -> None:
        super().setUp()
        build_dumont(self)
        self.garage = psycopg.connect(self.garage_url(), autocommit=True)
        self.addCleanup(self.garage.close)
        self.friend = self.garage.execute("SELECT setup.add_contributor('  Friend@Example.com ')").fetchone()[0]
        self.page = psycopg.connect(self.role_url(CONTRIBUTOR_ROLE, CONTRIBUTOR_PASSWORD), autocommit=True)
        self.addCleanup(self.page.close)

    def act_as(self, conn, contributor: int) -> None:
        conn.execute("SELECT set_config('randosense.contributor', %s, false)", (str(contributor),))

    def add_friend_sensor(self, name: str = "xiao-2") -> None:
        # The owner builds the sensors and adds each one for its contributor.
        with self.conn.transaction():
            self.sql("SELECT set_config('randosense.contributor', %s, true)", str(self.friend))
            self.sql("INSERT INTO setup.sensors (name) VALUES (%s)", name)

    def build_friend_bike(self) -> None:
        """The friend's own bike, reusing names the owner already uses."""
        self.add_friend_sensor()
        self.act_as(self.page, self.friend)
        for statement, params in (
            ("SELECT setup.add_bike('dumont')", ()),
            ("SELECT setup.add_wheel('dumont rear', 622)", ()),
            ("SELECT setup.add_tire('rear', 'GP5000', 28)", ()),
            ("SELECT setup.mount_wheel('dumont rear', 'dumont', 'rear', %s)", (self.AT,)),
            ("SELECT setup.mount_tire('rear', 'dumont rear', %s)", (self.AT,)),
            ("SELECT setup.set_pressure('rear', 80, %s)", (self.AT,)),
            ("SELECT setup.install_sensor('xiao-2', 'dumont', 'seat stay', 'zip tie', 'rear', 120, 'wheel_side',"
             " at_time => %s)", (self.AT,)),
        ):
            self.page.execute(statement, params)

    def test_existing_setup_belongs_to_the_owner(self) -> None:
        self.assertEqual(self.one("SELECT count(*) FROM setup.bikes WHERE contributor_id <> 1"), 0)
        self.assertIsNotNone(self.one("SELECT privacy_ready_at FROM setup.contributors WHERE id = 1"))
        self.assertIsNone(self.one("SELECT privacy_ready_at FROM setup.contributors WHERE id = %s", self.friend))
        self.assertGreater(self.friend, 1)

    def test_emails_are_stored_lowercase_and_found_by_the_page(self) -> None:
        self.assertEqual(self.one("SELECT email FROM setup.contributors WHERE id = %s", self.friend), "friend@example.com")
        found = self.page.execute("SELECT setup.contributor_for_email('FRIEND@example.com')").fetchone()[0]
        self.assertEqual(found, self.friend)
        self.assertIsNone(self.page.execute("SELECT setup.contributor_for_email('stranger@example.com')").fetchone()[0])

    def test_page_must_say_who_it_acts_for(self) -> None:
        for statement in ("SELECT name FROM setup.bikes", "SELECT setup.add_bike('mine')"):
            with self.subTest(statement=statement), self.assertRaises(errors.InsufficientPrivilege):
                self.page.execute(statement)

    def test_unknown_contributor_is_refused(self) -> None:
        self.page.execute("SELECT set_config('randosense.contributor', '999', false)")
        with self.assertRaises(errors.NoDataFound):
            self.page.execute("SELECT name FROM setup.bikes")
        self.page.execute("SELECT set_config('randosense.contributor', '1; drop', false)")
        with self.assertRaises(errors.InvalidParameterValue):
            self.page.execute("SELECT name FROM setup.bikes")

    def test_contributor_builds_a_setup_with_names_the_owner_uses(self) -> None:
        self.build_friend_bike()
        self.assertEqual([r[0] for r in self.page.execute("SELECT name FROM setup.bikes")], ["dumont"])
        setup = self.page.execute("SELECT setup.resolve_setup('dumont', %s)", (self.AT,)).fetchone()[0]
        self.assertEqual(setup["wheels"][0]["tire"]["model"], "GP5000")
        self.assertEqual(setup["wheels"][0]["tire"]["pressure_psi"], 80)
        self.assertEqual(setup["sensors"][0]["sensor"], "xiao-2")
        self.assertEqual(
            self.page.execute("SELECT setup.sensor_bike_at('xiao-2', %s)", (self.AT,)).fetchone()[0], "dumont"
        )
        # The owner's setup is unchanged, and still what everyone else resolves by default.
        for conn in (self.conn, self.garage):
            mine = conn.execute("SELECT setup.resolve_setup('dumont', %s)", (self.AT,)).fetchone()[0]
            self.assertEqual(mine["wheels"][-1]["tire"]["model"], "Marathon Racer")
            self.assertEqual(mine["sensors"][0]["sensor"], "xiao-1")

    def test_contributor_sees_only_their_own_rows(self) -> None:
        self.build_friend_bike()
        for table in ("bikes", "wheels", "tires", "sensors"):
            with self.subTest(table=table):
                owners = {r[0] for r in self.page.execute(f"SELECT contributor_id FROM setup.{table}")}
                self.assertEqual(owners, {self.friend})
        for table, expected in (("tire_pressure", 1), ("tire_on_wheel", 1), ("wheel_on_bike", 1), ("sensor_install", 1)):
            with self.subTest(table=table):
                self.assertEqual(self.page.execute(f"SELECT count(*) FROM setup.{table}").fetchone()[0], expected)
        self.assertIsNone(self.page.execute("SELECT setup.sensor_bike_at('xiao-1', %s)", (self.AT,)).fetchone()[0])

    def test_cannot_use_another_contributors_things(self) -> None:
        self.build_friend_bike()
        for statement in (
            "SELECT setup.set_pressure('fl', 20)",
            "SELECT setup.mount_wheel('dumont front left', 'dumont', 'front')",
            "SELECT setup.install_sensor('xiao-1', 'dumont', 'x', 'y', 'rear', 0, 'wheel_side')",
            "SELECT setup.remove_sensor('xiao-1')",
        ):
            with self.subTest(statement=statement), self.assertRaises(errors.NoDataFound):
                self.page.execute(statement)
        self.assertEqual(self.one("SELECT setup.sensor_bike_at('xiao-1', %s)", self.AT), "dumont")

    def test_owner_roles_see_only_the_owners_setup_by_default(self) -> None:
        self.build_friend_bike()
        pipeline = psycopg.connect(self.role_url(PIPELINE_ROLE, PIPELINE_PASSWORD), autocommit=True)
        self.addCleanup(pipeline.close)
        for conn in (self.garage, pipeline):
            names = [r[0] for r in conn.execute("SELECT name FROM setup.sensors")]
            self.assertEqual(names, ["xiao-1"])
        # Acting for the friend, the pipeline resolves the friend's rides.
        self.act_as(pipeline, self.friend)
        self.assertEqual(pipeline.execute("SELECT setup.sensor_bike_at('xiao-2', %s)", (self.AT,)).fetchone()[0], "dumont")

    def test_contributor_manages_their_suspension_and_placement(self) -> None:
        self.build_friend_bike()
        self.page.execute("SELECT setup.set_wheel_suspension('dumont', 'rear', 'swing_arm', 400, %s)", (self.AT,))
        self.page.execute("SELECT setup.set_install_placement('xiao-2', %s, 'rear', 100, 'wheel_side')", (self.AT,))
        setup = self.page.execute("SELECT setup.resolve_setup('dumont', %s)", (self.AT,)).fetchone()[0]
        self.assertEqual(float(setup["sensors"][0]["wheel_motion_ratio"]), 0.75)

    def test_contributor_page_limits(self) -> None:
        self.act_as(self.page, self.friend)
        for statement in (
            "SELECT * FROM setup.contributors",
            "INSERT INTO setup.bikes (name) VALUES ('direct')",
            "INSERT INTO setup.sensors (name) VALUES ('made up')",
            "UPDATE setup.tire_pressure SET pressure_psi = 10",
            "SELECT setup.add_contributor('someone@example.com')",
            "SELECT setup.set_privacy_ready(2)",
            "SELECT setup.delete_contributor(2)",
            "SELECT setup.set_firmware('xiao-2', '9')",
            "SELECT setup._id('bikes', 'dumont')",
        ):
            with self.subTest(statement=statement), self.assertRaises(errors.InsufficientPrivilege):
                self.page.execute(statement)

    def test_pipeline_sees_privacy_readiness_but_not_emails(self) -> None:
        self.garage.execute("SELECT setup.set_privacy_ready(%s)", (self.friend,))
        pipeline = psycopg.connect(self.role_url(PIPELINE_ROLE, PIPELINE_PASSWORD), autocommit=True)
        self.addCleanup(pipeline.close)
        ready = pipeline.execute("SELECT privacy_ready_at FROM setup.contributors WHERE id = %s", (self.friend,))
        self.assertIsNotNone(ready.fetchone()[0])
        with self.assertRaises(errors.InsufficientPrivilege):
            pipeline.execute("SELECT email FROM setup.contributors")
        self.garage.execute("SELECT setup.set_privacy_ready(%s, false)", (self.friend,))
        self.assertIsNone(self.one("SELECT privacy_ready_at FROM setup.contributors WHERE id = %s", self.friend))

    def test_delete_contributor_removes_everything_of_theirs(self) -> None:
        self.build_friend_bike()
        before = self.one("SELECT count(*) FROM setup.tire_pressure")
        self.sql("SELECT setup.delete_contributor(%s)", self.friend)
        for table in ("bikes", "wheels", "tires", "sensors"):
            with self.subTest(table=table):
                self.assertEqual(self.one(f"SELECT count(*) FROM setup.{table} WHERE contributor_id <> 1"), 0)
        self.assertEqual(self.one("SELECT count(*) FROM setup.tire_pressure"), before - 1)
        self.assertEqual(self.one("SELECT count(*) FROM setup.contributors"), 1)
        with self.assertRaises(errors.InvalidParameterValue):
            self.sql("SELECT setup.delete_contributor(1)")


if __name__ == "__main__":
    unittest.main()
