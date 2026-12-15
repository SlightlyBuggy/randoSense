"""The setup CLI, end to end against a throwaway Postgres (see test_setup_db for the setup)."""

from __future__ import annotations

import contextlib
import io
import sys
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from pipeline.setup import parse_pressures, pressure_plan  # noqa: E402
from pipeline.tests.test_setup_db import DatabaseTestCase  # noqa: E402

TRIKE = {
    "bike": "dumont",
    "wheels": [
        {"position": "front_left", "tire": {"name": "fl"}},
        {"position": "front_right", "tire": {"name": "fr"}},
        {"position": "rear", "tire": {"name": "rear"}},
    ],
}


class PressurePlanTests(unittest.TestCase):
    def test_one_value_sets_every_tire(self) -> None:
        every, by_position = parse_pressures(["60"])
        self.assertEqual(
            pressure_plan(TRIKE, every, by_position),
            [("fl", Decimal(60)), ("fr", Decimal(60)), ("rear", Decimal(60))],
        )

    def test_front_covers_both_trike_fronts(self) -> None:
        every, by_position = parse_pressures(["front=55", "rear=60"])
        self.assertEqual(
            pressure_plan(TRIKE, every, by_position),
            [("fl", Decimal(55)), ("fr", Decimal(55)), ("rear", Decimal(60))],
        )

    def test_rejects_positions_the_bike_lacks_and_bad_input(self) -> None:
        with self.assertRaisesRegex(ValueError, "no tire at front$"):
            pressure_plan({"bike": "dumont", "wheels": TRIKE["wheels"][2:]}, *parse_pressures(["front=55"]))
        with self.assertRaises(ValueError):
            parse_pressures(["middle=40"])
        with self.assertRaises(ValueError):
            parse_pressures(["60", "55"])


class CliTests(DatabaseTestCase):
    def cli(self, *argv: str) -> str:
        from pipeline.setup import main

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            main(["--url", self.url, *argv])
        return out.getvalue()

    def test_build_a_trike_and_change_it(self) -> None:
        self.cli("add", "bike", "dumont")
        for side in ("left", "right"):
            self.cli("add", "wheel", f"front {side}", "--etrto", "406")
            self.cli("add", "tire", f"racer 20 {side}", "--model", "Marathon Racer", "--width-mm", "40")
        self.cli("add", "wheel", "rear", "--etrto", "559")
        self.cli("add", "tire", "racer 26", "--model", "Marathon Racer", "--width-mm", "40")
        self.cli("add", "sensor", "xiao-1")
        start = "2026-12-01T00:00:00-06:00"
        for wheel, position, tire in (
            ("front left", "front_left", "racer 20 left"),
            ("front right", "front_right", "racer 20 right"),
            ("rear", "rear", "racer 26"),
        ):
            self.cli("mount-wheel", wheel, "dumont", position, "--at", start)
            self.cli("mount-tire", tire, wheel, "--at", start)
        self.assertIn("racer 26: 60 psi", self.cli("pressure", "dumont", "60", "--at", start))
        self.cli(
            "install-sensor", "xiao-1", "dumont", "--location", "rear swing arm", "--method", "strap",
            "--axle", "rear", "--axle-mm", "51", "--attached-to", "wheel-side", "--at", "2026-12-10T14:00:00-06:00",
        )
        self.cli("pressure", "dumont", "front=55", "--at", "2026-12-12T08:00:00-06:00")
        shown = self.cli("show", "dumont", "--at", "2026-12-12T09:00:00-06:00")
        self.assertIn("front_left   front left (ETRTO 406): racer 20 left, Marathon Racer 40 mm tube, 55 psi", shown)
        self.assertIn("rear         rear (ETRTO 559): racer 26, Marathon Racer 40 mm tube, 60 psi", shown)
        self.assertIn("sensor       xiao-1: rear swing arm, strap; 51 mm ahead of the rear axle, on the wheel side", shown)

    def test_suspension_and_placement_commands(self) -> None:
        self.cli("add", "bike", "dumont")
        self.cli("add", "sensor", "xiao-1")
        at = "2026-12-10T00:00:00-06:00"
        self.cli("wheel-suspension", "dumont", "rear", "swing-arm", "--at", at)
        self.cli("install-sensor", "xiao-1", "dumont", "--location", "rear swing arm", "--method", "strap",
                 "--axle", "rear", "--axle-mm", "51", "--attached-to", "wheel-side", "--at", at)
        self.cli("correct-suspension", "dumont", "rear", "swing-arm", "--pivot-mm", "380", "--at", at)
        self.cli("correct-placement", "xiao-1", "--axle", "rear", "--axle-mm", "95", "--attached-to",
                 "wheel-side", "--at", at)
        shown = self.cli("show", "dumont", "--at", "2026-12-11T00:00:00-06:00")
        self.assertIn("95 mm ahead of the rear axle, on the wheel side, wheel motion ratio 0.75", shown)
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            self.cli("wheel-suspension", "dumont", "front_left", "inline", "--pivot-mm", "300")

    def test_errors_are_reported_not_raised(self) -> None:
        self.cli("add", "bike", "dumont")
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            self.cli("pressure", "nope", "60", "--tire")
        self.assertIn('no tire named "nope"', err.getvalue())


if __name__ == "__main__":
    unittest.main()
