#!/usr/bin/env python3
"""Record bike setups and changes in the randoSense database.

Every change goes through the ``setup.*`` SQL functions, which end the current record and start
the next in one transaction, and only append: a change dated before a later recorded change for
the same thing is refused (fix older history with SQL). ``--at`` takes an ISO time; without a
zone it is local time. The default is now.

Examples:
    python -m pipeline.setup show dumont
    python -m pipeline.setup pressure dumont 60              # every tire on the bike
    python -m pipeline.setup pressure dumont rear=60 front=55  # front = front, front_left, front_right
    python -m pipeline.setup add tire "marathon racer 26 #2" --model "Marathon Racer" --width-mm 40
    python -m pipeline.setup mount-tire "marathon racer 26 #2" "dumont rear"
    python -m pipeline.setup wheel-suspension dumont rear swing-arm --pivot-mm 450
    python -m pipeline.setup install-sensor xiao-1 dumont --location "rear swing arm" \\
        --method "removable clamp" --axle rear --axle-mm 95 --attached-to wheel-side
    python -m pipeline.setup gear cruz --name "Cruz Q45"    # rides on that Garmin gear are on cruz

A ride's bike comes from its Garmin gear (``pipeline.ride_setup``), so moving the sensor between
bikes needs no record: each bike keeps the mount last recorded on it with install-sensor. Record
install-sensor only for a new mount on a bike.

Distances from an axle are horizontal, in mm, positive toward the front of the bike.

Connection: ``--url``, ``$RANDOSENSE_DATABASE_URL``, or the standard ``PG*`` variables.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Iterable, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any

import psycopg

from pipeline.db import connect

POSITIONS = ("front", "rear", "front_left", "front_right")
SUSPENSION_TYPES = ("none", "swing-arm", "inline")
ATTACHMENTS = ("wheel-side", "frame")


def db_word(choice: str | None) -> str | None:
    """Command-line spelling (swing-arm) to the database's (swing_arm)."""
    return None if choice is None else choice.replace("-", "_")


def placement_text(sensor: dict[str, Any]) -> str:
    parts = []
    offset = sensor.get("axle_offset_mm")
    axle = (sensor.get("axle") or "").replace("_", " ")
    if offset is not None and axle:
        side = "ahead of" if offset > 0 else "behind" if offset < 0 else "at"
        parts.append(f"{abs(offset)} mm {side} the {axle} axle" if offset else f"at the {axle} axle")
    elif offset is not None:
        parts.append(f"{offset} mm from the axle")
    if sensor.get("attached_to"):
        parts.append("on the frame" if sensor["attached_to"] == "frame" else "on the wheel side")
    if sensor.get("wheel_motion_ratio") is not None:
        parts.append(f"wheel motion ratio {sensor['wheel_motion_ratio']}")
    elif sensor.get("sprung"):
        parts.append("sprung")
    return ", ".join(parts)


CASINGS = ("tube", "tubeless", "tubeless_insert")


def parse_time(text: str) -> datetime:
    """ISO 8601 time; a time without a zone is local."""
    value = datetime.fromisoformat(text)
    return value if value.tzinfo else value.astimezone()


def parse_pressures(values: Sequence[str]) -> tuple[Decimal | None, dict[str, Decimal]]:
    """``["60"]`` sets every tire; ``["rear=60", "front=55"]`` sets by position."""
    if len(values) == 1 and "=" not in values[0]:
        return Decimal(values[0]), {}
    by_position: dict[str, Decimal] = {}
    for value in values:
        position, sep, psi = value.partition("=")
        if not sep or position not in POSITIONS:
            raise ValueError(f"{value!r}: give one pressure, or position=psi with a position in {POSITIONS}")
        by_position[position] = Decimal(psi)
    return None, by_position


def pressure_plan(setup: dict[str, Any], every: Decimal | None, by_position: dict[str, Decimal]) -> list[tuple[str, Decimal]]:
    """(tire, psi) for each tire to set, from a bike's resolved setup."""
    plan = []
    used: set[str] = set()
    for wheel in setup["wheels"]:
        if wheel["tire"] is None:
            continue
        position = wheel["position"]
        if every is not None:
            key = None
        elif position in by_position:
            key = position
        elif position.startswith("front_") and "front" in by_position:
            key = "front"
        else:
            continue
        if key is not None:
            used.add(key)
        plan.append((wheel["tire"]["name"], every if key is None else by_position[key]))
    unused = set(by_position) - used
    if unused:
        raise ValueError(f"{setup['bike']} has no tire at {', '.join(sorted(unused))}")
    if not plan:
        raise ValueError(f"{setup['bike']} has no tires mounted")
    return plan


def resolve(conn: psycopg.Connection, bike: str, at: datetime) -> dict[str, Any]:
    setup = conn.execute("SELECT setup.resolve_setup(%s, %s)", (bike, at)).fetchone()[0]
    if setup is None:
        raise ValueError(f'no bike named "{bike}"')
    return setup


def describe(setup: dict[str, Any], at: datetime) -> str:
    lines = [f"{setup['bike']} at {at:%Y-%m-%d %H:%M %Z}"]
    for wheel in setup["wheels"]:
        tire = wheel["tire"]
        size = f"ETRTO {wheel['etrto_bead_seat_mm']}"
        suspension = wheel.get("suspension")
        if suspension:
            kind = suspension["type"].replace("_", " ")
            if suspension["type"] == "swing_arm":
                pivot = suspension["pivot_offset_mm"]
                kind += f", pivot {pivot} mm" if pivot is not None else ", pivot not measured"
            size += f", {kind}"
        if tire is None:
            lines.append(f"  {wheel['position']:<12} {wheel['wheel']} ({size}), no tire")
            continue
        width = tire["measured_width_mm"] or tire["nominal_width_mm"]
        pressure = f"{tire['pressure_psi']} psi" if tire["pressure_psi"] is not None else "pressure not set"
        lines.append(
            f"  {wheel['position']:<12} {wheel['wheel']} ({size}): {tire['name']}, {tire['model']}"
            f"{f' {width} mm' if width else ''} {tire['casing']}, {pressure}"
        )
    if not setup["wheels"]:
        lines.append("  no wheels")
    for sensor in setup["sensors"]:
        placement = placement_text(sensor)
        placement = f"; {placement}" if placement else ""
        firmware = f"; firmware {sensor['firmware']}" if sensor["firmware"] else ""
        lines.append(
            f"  sensor       {sensor['sensor']}: {sensor['mount_location']}, {sensor['mount_method']}"
            f"{placement}{firmware}"
        )
    if not setup["sensors"]:
        lines.append("  no sensor")
    for component, setting in sorted(setup["suspension"].items()):
        lines.append(f"  suspension   {component}: {setting}")
    if setup["total_kg"] is not None:
        lines.append(f"  load         {setup['total_kg']} kg")
    return "\n".join(lines)


def run(conn: psycopg.Connection, args: argparse.Namespace) -> str:
    at = args.at
    command = args.command
    if command == "show":
        setup = resolve(conn, args.bike, at)
        return json.dumps(setup, indent=2, sort_keys=True) if args.json else describe(setup, at)
    if command == "add":
        if args.kind == "bike":
            conn.execute(
                "INSERT INTO setup.bikes (name, garmin_gear_uuid, notes) VALUES (%s, %s, %s)",
                (args.name, args.garmin_gear, args.notes),
            )
        elif args.kind == "wheel":
            conn.execute(
                "INSERT INTO setup.wheels (name, etrto_bead_seat_mm, rim_internal_mm, notes) VALUES (%s, %s, %s, %s)",
                (args.name, args.etrto, args.rim_mm, args.notes),
            )
        elif args.kind == "tire":
            conn.execute(
                "INSERT INTO setup.tires (name, model, nominal_width_mm, measured_width_mm, casing, notes)"
                " VALUES (%s, %s, %s, %s, %s, %s)",
                (args.name, args.model, args.width_mm, args.measured_mm, args.casing, args.notes),
            )
        else:
            conn.execute(
                "INSERT INTO setup.sensors (name, hardware_id, notes) VALUES (%s, %s, %s)",
                (args.name, args.hardware_id, args.notes),
            )
        return f"added {args.kind} {args.name}"
    if command == "pressure":
        if args.tire:
            if len(args.values) != 1:
                raise ValueError("with --tire, give one pressure")
            plan = [(args.target, Decimal(args.values[0]))]
        else:
            every, by_position = parse_pressures(args.values)
            plan = pressure_plan(resolve(conn, args.target, at), every, by_position)
        with conn.transaction():
            for tire, psi in plan:
                conn.execute("SELECT setup.set_pressure(%s, %s, %s)", (tire, psi, at))
        return "\n".join(f"{tire}: {psi} psi" for tire, psi in plan)
    if command == "mount-tire":
        conn.execute("SELECT setup.mount_tire(%s, %s, %s)", (args.tire, args.wheel, at))
        return f"{args.tire} on {args.wheel}"
    if command == "unmount-tire":
        conn.execute("SELECT setup.unmount_tire(%s, %s)", (args.tire, at))
        return f"{args.tire} off its wheel"
    if command == "mount-wheel":
        conn.execute("SELECT setup.mount_wheel(%s, %s, %s, %s)", (args.wheel, args.bike, args.position, at))
        return f"{args.wheel} on {args.bike} at {args.position}"
    if command == "unmount-wheel":
        conn.execute("SELECT setup.unmount_wheel(%s, %s)", (args.wheel, at))
        return f"{args.wheel} off its bike"
    if command == "install-sensor":
        conn.execute(
            "SELECT setup.install_sensor(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (args.sensor, args.bike, args.location, args.method, args.axle, args.axle_mm,
             db_word(args.attached_to), args.orientation, args.notes, at),
        )
        return f"{args.sensor} on {args.bike}: {args.location}, {args.method}"
    if command == "correct-placement":
        conn.execute(
            "SELECT setup.set_install_placement(%s, %s, %s, %s, %s)",
            (args.sensor, at, args.axle, args.axle_mm, db_word(args.attached_to)),
        )
        return f"{args.sensor}: placement of the install in effect at {at:%Y-%m-%d %H:%M} corrected"
    if command in ("wheel-suspension", "correct-suspension"):
        if args.type == "swing-arm" and args.pivot_mm is None:
            note = " (pivot not measured yet)"
        elif args.type != "swing-arm" and args.pivot_mm is not None:
            raise ValueError("--pivot-mm is only for a swing arm")
        else:
            note = ""
        if command == "wheel-suspension":
            conn.execute(
                "SELECT setup.set_wheel_suspension(%s, %s, %s, %s, %s)",
                (args.bike, args.position, db_word(args.type), args.pivot_mm, at),
            )
        else:
            conn.execute(
                "SELECT setup.correct_wheel_suspension(%s, %s, %s, %s, %s)",
                (args.bike, args.position, at, db_word(args.type), args.pivot_mm),
            )
        return f"{args.bike} {args.position.replace('_', ' ')}: {args.type}{note}"
    if command == "gear":
        conn.execute("SELECT setup.set_garmin_gear(%s, %s, %s)", (args.bike, args.uuid, args.name))
        linked = " and ".join(f'{label} {value}' for label, value in (("UUID", args.uuid), ("name", args.name)) if value)
        return f"{args.bike}: Garmin gear {linked or 'cleared'}"
    if command == "rename-bike":
        conn.execute("SELECT setup.rename_bike(%s, %s)", (args.bike, args.new_name))
        return f'{args.bike} is now "{args.new_name}"'
    if command == "hold":
        conn.execute("SELECT setup.hold_bike(%s, %s)", (args.bike, args.reason))
        return f"{args.bike}: rides held off the map ({args.reason})"
    if command == "release":
        conn.execute("SELECT setup.hold_bike(%s, NULL)", (args.bike,))
        return f"{args.bike}: rides back on the map from the next update"
    if command == "remove-sensor":
        conn.execute("SELECT setup.remove_sensor(%s, %s)", (args.sensor, at))
        return f"{args.sensor} removed"
    if command == "firmware":
        conn.execute("SELECT setup.set_firmware(%s, %s, %s)", (args.sensor, args.version, at))
        return f"{args.sensor} firmware {args.version}"
    if command == "suspension":
        conn.execute("SELECT setup.set_suspension(%s, %s, %s, %s)", (args.bike, args.component, args.setting, at))
        return f"{args.bike} {args.component}: {args.setting}"
    if command == "load":
        conn.execute("SELECT setup.set_load(%s, %s, %s, %s)", (args.bike, args.kg, args.notes, at))
        return f"{args.bike} load {args.kg} kg"
    if command == "backfill-load":
        conn.execute("SELECT setup.backfill_load(%s, %s, %s, %s)", (args.bike, args.kg, at, args.notes))
        return f"{args.bike} load {args.kg} kg backfilled from {at.isoformat()}"
    raise ValueError(f"unknown command {command}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n\n")[0], epilog=__doc__.split("\n\n", 1)[1],
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--url", help="database URL (default: $RANDOSENSE_DATABASE_URL or PG* variables)")
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name: str, help_text: str) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=help_text)
        sub.add_argument("--at", type=parse_time, default=None, help="when (ISO time, local if no zone; default now)")
        return sub

    show = command("show", "a bike's setup at a moment")
    show.add_argument("bike")
    show.add_argument("--json", action="store_true", help="the resolved setup as JSON")

    add = command("add", "add a bike, wheel, tire, or sensor")
    kinds = add.add_subparsers(dest="kind", required=True)
    bike = kinds.add_parser("bike")
    bike.add_argument("name")
    bike.add_argument("--garmin-gear", help="Garmin Connect gear UUID")
    wheel = kinds.add_parser("wheel")
    wheel.add_argument("name")
    wheel.add_argument("--etrto", type=int, required=True, help="bead seat diameter in mm (559 = 26\", 406 = 20\")")
    wheel.add_argument("--rim-mm", type=Decimal, help="rim internal width in mm")
    tire = kinds.add_parser("tire")
    tire.add_argument("name", help="one physical tire")
    tire.add_argument("--model", required=True)
    tire.add_argument("--width-mm", type=Decimal, help="printed width")
    tire.add_argument("--measured-mm", type=Decimal, help="measured mounted width")
    tire.add_argument("--casing", choices=CASINGS, default="tube")
    sensor = kinds.add_parser("sensor")
    sensor.add_argument("name")
    sensor.add_argument("--hardware-id")
    for sub in (bike, wheel, tire, sensor):
        sub.add_argument("--notes")

    pressure = command("pressure", "set tire pressure: every tire on a bike, by position, or one --tire")
    pressure.add_argument("target", help="bike, or tire with --tire")
    pressure.add_argument("values", nargs="+", help="psi, or position=psi ...")
    pressure.add_argument("--tire", action="store_true", help="target is a tire")

    mount_tire = command("mount-tire", "put a tire on a wheel")
    mount_tire.add_argument("tire")
    mount_tire.add_argument("wheel")
    unmount_tire = command("unmount-tire", "take a tire off its wheel")
    unmount_tire.add_argument("tire")

    mount_wheel = command("mount-wheel", "put a wheel on a bike")
    mount_wheel.add_argument("wheel")
    mount_wheel.add_argument("bike")
    mount_wheel.add_argument("position", choices=POSITIONS)
    unmount_wheel = command("unmount-wheel", "take a wheel off its bike")
    unmount_wheel.add_argument("wheel")

    install = command("install-sensor", "install, move, or re-mount a sensor")
    install.add_argument("sensor")
    install.add_argument("bike")
    install.add_argument("--location", required=True, help="e.g. rear swing arm")
    install.add_argument("--method", required=True, help="e.g. strap, removable clamp")
    def add_placement(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--axle", required=True, choices=POSITIONS, help="axle the distance is measured from")
        sub.add_argument("--axle-mm", type=Decimal,
                         help="horizontal distance from that axle in mm, positive toward the front")
        sub.add_argument("--attached-to", required=True, choices=ATTACHMENTS,
                         help="wheel-side: swing arm, fork lower, or axle; frame: above the suspension")

    add_placement(install)
    install.add_argument("--orientation")
    install.add_argument("--notes")
    correct = command("correct-placement", "correct the placement of the install in effect at --at")
    correct.add_argument("sensor")
    add_placement(correct)

    for name, help_text in (
        ("wheel-suspension", "record how a wheel position is suspended, from --at on"),
        ("correct-suspension", "correct the wheel suspension in effect at --at (a measurement learned later)"),
    ):
        sub = command(name, help_text)
        sub.add_argument("bike")
        sub.add_argument("position", choices=POSITIONS)
        sub.add_argument("type", choices=SUSPENSION_TYPES)
        sub.add_argument("--pivot-mm", type=Decimal,
                         help="swing arm only: horizontal distance from the axle to the pivot, positive toward the front")
    gear = command("gear", "link a bike to its Garmin Connect gear, which says which bike a ride was on")
    gear.add_argument("bike")
    gear.add_argument("uuid", nargs="?", help="the gear's UUID (from a ride's bronze description); omit to clear")
    gear.add_argument("--name", help='the gear\'s name as Garmin Connect shows it, e.g. "Cruz Q45": matches rides '
                                     "until the UUID is linked")
    rename = command("rename-bike", "rename a bike (its history is kept)")
    rename.add_argument("bike")
    rename.add_argument("new_name")
    hold = command("hold", "keep a bike's rides off the map and model (still in silver, for analysis)")
    hold.add_argument("bike")
    hold.add_argument("reason", help='e.g. "new bike, effect on the model not checked yet"')
    release = command("release", "put a held bike's rides back on the map")
    release.add_argument("bike")
    remove = command("remove-sensor", "take a sensor off its bike")
    remove.add_argument("sensor")

    firmware = command("firmware", "record the firmware a sensor runs")
    firmware.add_argument("sensor")
    firmware.add_argument("version")

    suspension = command("suspension", "record a suspension setting")
    suspension.add_argument("bike")
    suspension.add_argument("component", help="e.g. rear shock")
    suspension.add_argument("setting", help='e.g. "120 psi, lockout open"')

    load = command("load", "record total mass: rider, bike, and cargo")
    load.add_argument("bike")
    load.add_argument("kg", type=Decimal)
    load.add_argument("--notes")

    backfill = command("backfill-load", "record total mass from --at until the next recorded mass (fills a gap only)")
    backfill.add_argument("bike")
    backfill.add_argument("kg", type=Decimal)
    backfill.add_argument("--notes")
    return parser


def main(argv: Iterable[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.at is None:
        args.at = datetime.now().astimezone()
    try:
        with connect(args.url) as conn:
            conn.autocommit = True
            print(run(conn, args))
    except (psycopg.Error, ValueError) as error:
        message = getattr(getattr(error, "diag", None), "message_primary", None) or str(error)
        parser.error(message.strip())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
