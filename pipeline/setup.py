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
    python -m pipeline.setup install-sensor xiao-1 dumont --location "rear swing arm" \\
        --method "removable clamp" --axle-mm 95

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
        offset = f", {sensor['axle_offset_mm']} mm forward of the axle" if sensor["axle_offset_mm"] else ""
        firmware = f", firmware {sensor['firmware']}" if sensor["firmware"] else ""
        lines.append(f"  sensor       {sensor['sensor']}: {sensor['mount_location']}, {sensor['mount_method']}{offset}{firmware}")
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
            "SELECT setup.install_sensor(%s, %s, %s, %s, %s, %s, %s, %s)",
            (args.sensor, args.bike, args.location, args.method, args.axle_mm, args.orientation, args.notes, at),
        )
        return f"{args.sensor} on {args.bike}: {args.location}, {args.method}"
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
    install.add_argument("--axle-mm", type=Decimal, help="distance forward of the axle in mm")
    install.add_argument("--orientation")
    install.add_argument("--notes")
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
