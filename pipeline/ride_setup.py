#!/usr/bin/env python3
"""Resolve the bike setup a ride was ridden on, from the setup database.

Reads the ride's start time from ``silver_records.csv`` in a run directory and writes
``ride_setup.json`` next to it:

- ``status``: ``resolved``, or ``held`` with a ``reason`` when the ride must stay off the map and
  model: its contributor's privacy areas are not marked ready yet, the sensor was not installed at
  the start, or the bike given disagrees with where the sensor was installed. Held rides come back
  once that is fixed, since every ingest resolves the setup again.
- ``contributor_id``: whose ride it is, read from the activity ID (``c<n>-…`` for contributor
  n's uploads, contributor 1, the owner, otherwise; ``pipeline.contrib``). The session acts as
  that contributor (``randosense.contributor``), so only their sensors and bikes are seen.
- ``bike`` / ``sensor`` and where each came from (``bike_source``, ``sensor_source``).
- ``setup``: ``setup.resolve_setup(bike, start)``, and ``setup_fingerprint``, its SHA-256, so
  rides on identical setups share a fingerprint and an edit to the history shows up as a
  changed fingerprint.

The sensor is the one given, or the only sensor in the database; later it comes from the hardware
ID the firmware reports (DESIGN.md). The bike is, in order:

1. the one given (held if the sensor was installed on another bike at the start);
2. the bike linked to the activity's Garmin Connect gear (``garmin_gear``, read from the bronze
   description ``<activity id>.json`` beside the FIT file; ``setup.bike_for_gear`` matches the
   gear's UUID, or its name until the UUID is linked). One sensor moves between bikes without the
   move being recorded: a ride on a bike's gear had the sensor on that bike, at the mount it last
   had there (``setup.resolve_ride_setup``). Held if the gear is linked to no bike, or the sensor
   was never mounted on that bike; also held, with its setup still recorded, while its bike is held
   (``setup.hold_bike``: a new bike's rides stay off the map until their effect is checked);
3. otherwise (no gear, as on contributors' uploads), the bike the sensor was installed on at the
   start.

The file is rewritten only when its content changes, so rerunning is idempotent.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
from collections.abc import Iterable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

import psycopg

from pipeline import contrib
from pipeline.db import connect
from pipeline.process_activity import parse_utc_timestamp

SCHEMA_VERSION = 3
FILE_NAME = "ride_setup.json"


def fingerprint(setup: dict[str, Any]) -> str:
    canonical = json.dumps(setup, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def ride_start(run_directory: Path) -> datetime:
    with (run_directory / "silver_records.csv").open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            return parse_utc_timestamp(row["timestamp"])
    raise ValueError(f"{run_directory}: silver_records.csv has no records")


def garmin_gear(description_path: Path) -> dict[str, str | None] | None:
    """The activity's bike gear from its bronze description: ``{"uuid", "name"}``, or None when
    there is no description or no bike gear. The name is the one Garmin Connect shows (its
    display name, else its custom make and model)."""
    try:
        record = json.loads(description_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    bikes = [g for g in record.get("gear") or [] if isinstance(g, dict) and g.get("gearTypeName", "Bike") == "Bike"]
    if not bikes:
        return None
    gear = bikes[0]
    name = gear.get("displayName") or gear.get("customMakeModel")
    if not name and gear.get("gearMakeName") not in (None, "Other"):
        name = f'{gear["gearMakeName"]} {gear.get("gearModelName") or ""}'.strip()
    return {"uuid": gear.get("uuid"), "name": name}


def description_path(fit_path: Path, activity_id: str) -> Path:
    """Where ``pipeline.bronze pull`` puts an activity's description: beside its FIT file."""
    return fit_path.with_name(f"{activity_id}.json")


def only_sensor(conn: psycopg.Connection) -> str:
    # The acting contributor's sensors (contributor 1, the owner, unless the session sets another).
    names = [
        row[0]
        for row in conn.execute(
            "SELECT name FROM setup.sensors WHERE contributor_id = setup.acting_contributor() ORDER BY name"
        )
    ]
    if len(names) != 1:
        raise ValueError(
            f"the database has {len(names)} sensors ({', '.join(names) or 'none'}); "
            "say which one recorded the ride with --sensor"
        )
    return names[0]


def contributor_status(conn: psycopg.Connection) -> tuple[int, bool]:
    """The acting contributor and whether their privacy areas are marked ready."""
    row = conn.execute(
        "SELECT id, privacy_ready_at IS NOT NULL FROM setup.contributors WHERE id = setup.acting_contributor()"
    ).fetchone()
    if row is None:  # acting_contributor() refuses unknown ids, so this means a broken database
        raise ValueError("the acting contributor is not in setup.contributors")
    return row[0], row[1]


def resolve_ride(
    conn: psycopg.Connection, run_directory: Path, bike: str | None = None, sensor: str | None = None,
    gear: dict[str, str | None] | None = None,
) -> dict[str, Any]:
    manifest = json.loads((run_directory / "manifest.json").read_text(encoding="utf-8"))
    start = ride_start(run_directory)
    # Act as the ride's contributor (c<n>-… activity IDs; the owner otherwise), so row-level
    # security shows only their sensors, bikes and history.
    conn.execute("SELECT set_config('randosense.contributor', %s, false)",
                 (str(contrib.contributor_of(manifest["activity_id"])),))
    contributor, privacy_ready = contributor_status(conn)
    result: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "contributor_id": contributor,
        "activity_id": manifest["activity_id"],
        "content_sha256": manifest.get("content_sha256"),
        "ride_start": start.isoformat().replace("+00:00", "Z"),
        "sensor": sensor,
        "sensor_source": "argument" if sensor else None,
        "bike": bike,
        "bike_source": "argument" if bike else None,
        "garmin_gear": gear,
        "status": "resolved",
        "reason": None,
        "setup": None,
        "setup_fingerprint": None,
    }
    if not privacy_ready:
        # Before anything else: a new contributor's rides must not reach the public map before
        # their home area is in the privacy rules.
        result.update(status="held", reason=f"contributor {contributor}'s privacy areas are not marked ready")
        return result
    if sensor is None:
        result.update(sensor=only_sensor(conn), sensor_source="only_sensor")
    installed_on = conn.execute(
        "SELECT setup.sensor_bike_at(%s, %s)", (result["sensor"], start)
    ).fetchone()[0]
    if bike is None and gear is not None:
        on_gear = conn.execute("SELECT setup.bike_for_gear(%s, %s)", (gear.get("uuid"), gear.get("name"))).fetchone()[0]
        if on_gear is None:
            result.update(status="held", reason=(
                f'Garmin gear "{gear.get("name")}" ({gear.get("uuid")}) is not linked to a bike: '
                "link it with python -m pipeline.setup gear <bike> <uuid>"))
            return result
        result.update(bike=on_gear, bike_source="garmin_gear")
    elif installed_on is None:
        result.update(status="held", reason=f"sensor {result['sensor']} was not installed on a bike at the ride's start")
        return result
    elif bike is None:
        result.update(bike=installed_on, bike_source="sensor_install")
    elif bike != installed_on:
        result.update(
            status="held",
            reason=f"the ride is on {bike}, but sensor {result['sensor']} was installed on {installed_on}",
        )
        return result
    setup = conn.execute(
        "SELECT setup.resolve_ride_setup(%s, %s, %s)", (result["bike"], result["sensor"], start)
    ).fetchone()[0]
    if setup is None:
        raise ValueError(f'no bike named "{result["bike"]}"')
    if not setup["sensors"]:
        result.update(status="held", reason=(
            f"sensor {result['sensor']} has no mount recorded on {result['bike']} by the ride's start: "
            "record one with install-sensor"))
        return result
    result.update(setup=setup, setup_fingerprint=fingerprint(setup))
    hold = conn.execute(
        "SELECT hold_reason FROM setup.bikes WHERE name = %s AND contributor_id = setup.acting_contributor()",
        (result["bike"],),
    ).fetchone()
    if hold is not None and hold[0]:
        # The setup stays recorded, so the ride can still be analysed locally.
        result.update(status="held", reason=f"{result['bike']} is held off the map: {hold[0]}")
    return result


def write_ride_setup(run_directory: Path, result: dict[str, Any]) -> bool:
    """Write ride_setup.json if its content changed; return whether it did."""
    path = run_directory / FILE_NAME
    text = json.dumps(result, indent=2, sort_keys=True, default=str) + "\n"
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    path.write_text(text, encoding="utf-8")
    return True


def read_ride_setup(run_directory: Path) -> dict[str, Any] | None:
    path = run_directory / FILE_NAME
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def run_gear(run_directory: Path, bronze_directory: Path | None) -> dict[str, str | None] | None:
    """A run's gear from its activity's description in ``bronze_directory``, if given."""
    if bronze_directory is None:
        return None
    manifest = json.loads((run_directory / "manifest.json").read_text(encoding="utf-8"))
    return garmin_gear(bronze_directory / f"{manifest['activity_id']}.json")


def resolve_runs(
    conn: psycopg.Connection,
    run_directories: Sequence[Path],
    bike: str | None = None,
    sensor: str | None = None,
    bronze_directory: Path | None = None,
) -> list[tuple[Path, dict[str, Any], bool]]:
    results = []
    for run_directory in run_directories:
        result = resolve_ride(conn, run_directory, bike, sensor, run_gear(run_directory, bronze_directory))
        results.append((run_directory, result, write_ride_setup(run_directory, result)))
    return results


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("run_directories", type=Path, nargs="+", help="processed run directories")
    parser.add_argument("--bike", help="the bike the rides were on (default: from the Garmin gear, else where the "
                                       "sensor was installed)")
    parser.add_argument("--sensor", help="the sensor that recorded them (default: the only sensor)")
    parser.add_argument("--bronze", type=Path, default=Path("pipeline/output/bronze"),
                        help="where the rides' bronze descriptions are, for their Garmin gear "
                             "(default: pipeline/output/bronze; a missing description means no gear)")
    parser.add_argument("--url", help="database URL (default: $RANDOSENSE_DATABASE_URL or PG* variables)")
    args = parser.parse_args(argv)
    try:
        with connect(args.url) as conn:
            conn.autocommit = True
            results = resolve_runs(conn, args.run_directories, args.bike, args.sensor, args.bronze)
    except (psycopg.Error, OSError, ValueError, KeyError) as error:
        parser.error(str(error).strip())
    for _, result, changed in results:
        state = "updated" if changed else "unchanged"
        if result["status"] == "held":
            print(f"{result['activity_id']}: HELD ({result['reason']}) [{state}]")
        else:
            print(
                f"{result['activity_id']}: {result['bike']} via {result['bike_source']}, "
                f"setup {result['setup_fingerprint'][:12]} [{state}]"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
