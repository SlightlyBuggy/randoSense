"""What the garage page reads and changes. Every change goes through the ``setup.*`` functions,
which are all the page's database role may call."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import psycopg
from psycopg.rows import dict_row

POSITIONS = ("front", "rear", "front_left", "front_right")
ATTACHMENTS = ("wheel_side", "frame")
MIN_PSI = Decimal(5)
MAX_PSI = Decimal(150)


class ChangeRefused(ValueError):
    """A change the page will not send, or one the database refused; the message is for the rider."""


def overview(conn: psycopg.Connection, now: datetime) -> dict[str, Any]:
    """Everything the page shows, as of ``now``."""
    cur = conn.cursor(row_factory=dict_row)
    bikes = []
    for (name,) in conn.execute("SELECT name FROM setup.bikes ORDER BY name").fetchall():
        setup = conn.execute("SELECT setup.resolve_setup(%s, %s)", (name, now)).fetchone()[0]
        bikes.append(setup)
    checked = {
        row["tire"]: row["since"]
        for row in cur.execute(
            "SELECT t.name AS tire, tp.valid_from AS since FROM setup.tire_pressure tp"
            " JOIN setup.tires t ON t.id = tp.tire_id WHERE tp.valid @> %s",
            (now,),
        )
    }
    idle_sensors = cur.execute(
        """
        SELECT s.name, last.mount_location, last.mount_method, last.axle, last.axle_offset_mm,
               last.attached_to, last.orientation, last.notes, lb.name AS last_bike
        FROM setup.sensors s
        LEFT JOIN LATERAL (
            SELECT * FROM setup.sensor_install si WHERE si.sensor_id = s.id
            ORDER BY si.valid_from DESC LIMIT 1
        ) last ON true
        LEFT JOIN setup.bikes lb ON lb.id = last.bike_id
        WHERE NOT EXISTS (
            SELECT 1 FROM setup.sensor_install si WHERE si.sensor_id = s.id AND si.valid @> %s
        )
        ORDER BY s.name
        """,
        (now,),
    ).fetchall()
    spare_tires = [
        r[0]
        for r in conn.execute(
            "SELECT name FROM setup.tires t WHERE NOT EXISTS (SELECT 1 FROM setup.tire_on_wheel"
            " tow WHERE tow.tire_id = t.id AND tow.valid @> %s) ORDER BY name",
            (now,),
        )
    ]
    spare_wheels = [
        r[0]
        for r in conn.execute(
            "SELECT name FROM setup.wheels w WHERE NOT EXISTS (SELECT 1 FROM setup.wheel_on_bike"
            " wob WHERE wob.wheel_id = w.id AND wob.valid @> %s) ORDER BY name",
            (now,),
        )
    ]
    return {
        "bikes": bikes,
        "pressure_checked": checked,
        "idle_sensors": idle_sensors,
        "spare_tires": spare_tires,
        "spare_wheels": spare_wheels,
        "recent": recent_changes(conn),
    }


def recent_changes(conn: psycopg.Connection, limit: int = 12) -> list[tuple[datetime, str]]:
    return conn.execute(
        """
        SELECT at, what FROM (
            SELECT tp.valid_from AS at, format('%%s at %%s psi', t.name, tp.pressure_psi) AS what
            FROM setup.tire_pressure tp JOIN setup.tires t ON t.id = tp.tire_id
          UNION ALL
            SELECT si.valid_from, format('%%s installed on %%s (%%s)', s.name, b.name,
                                         concat_ws(', ', si.mount_location, si.mount_method))
            FROM setup.sensor_install si JOIN setup.sensors s ON s.id = si.sensor_id
            JOIN setup.bikes b ON b.id = si.bike_id
          UNION ALL
            SELECT si.valid_to, format('%%s removed from %%s', s.name, b.name)
            FROM setup.sensor_install si JOIN setup.sensors s ON s.id = si.sensor_id
            JOIN setup.bikes b ON b.id = si.bike_id
            WHERE si.valid_to IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM setup.sensor_install n
                WHERE n.sensor_id = si.sensor_id AND n.valid_from = si.valid_to)
          UNION ALL
            SELECT tow.valid_from, format('%%s mounted on %%s', t.name, w.name)
            FROM setup.tire_on_wheel tow JOIN setup.tires t ON t.id = tow.tire_id
            JOIN setup.wheels w ON w.id = tow.wheel_id
          UNION ALL
            SELECT wob.valid_from, format('%%s on %%s, %%s', w.name, b.name, replace(wob.position, '_', ' '))
            FROM setup.wheel_on_bike wob JOIN setup.wheels w ON w.id = wob.wheel_id
            JOIN setup.bikes b ON b.id = wob.bike_id
        ) events
        ORDER BY at DESC, what
        LIMIT %s
        """,
        (limit,),
    ).fetchall()


def parse_psi(text: str) -> Decimal:
    try:
        psi = Decimal(text.strip())
    except InvalidOperation:
        raise ChangeRefused(f"{text!r} is not a pressure") from None
    if not psi.is_finite() or not MIN_PSI <= psi <= MAX_PSI:
        raise ChangeRefused(f"{text} psi is outside {MIN_PSI}–{MAX_PSI}")
    return psi


def set_pressures(conn: psycopg.Connection, bike: str, pressures: dict[str, Decimal], now: datetime) -> None:
    """Record each tire's pressure; an unchanged value still records that it was checked."""
    setup = conn.execute("SELECT setup.resolve_setup(%s, %s)", (bike, now)).fetchone()[0]
    if setup is None:
        raise ChangeRefused(f"no bike named {bike!r}")
    on_bike = {w["tire"]["name"] for w in setup["wheels"] if w["tire"]}
    stray = set(pressures) - on_bike
    if stray:
        raise ChangeRefused(f"{', '.join(sorted(stray))} not on {bike}")
    if not pressures:
        raise ChangeRefused("no pressures given")
    with conn.transaction():
        for tire, psi in sorted(pressures.items()):
            conn.execute("SELECT setup.set_pressure(%s, %s, %s)", (tire, psi, now))


def install_sensor(conn: psycopg.Connection, sensor: str, bike: str, location: str, method: str,
                   axle: str, axle_offset_mm: Decimal | None, attached_to: str,
                   orientation: str | None, notes: str | None, now: datetime) -> None:
    if not location or not method:
        raise ChangeRefused("mount location and method are required")
    if axle not in POSITIONS:
        raise ChangeRefused("choose the axle the distance is measured from")
    if attached_to not in ATTACHMENTS:
        raise ChangeRefused("choose whether the sensor is on the wheel side or the frame")
    conn.execute(
        "SELECT setup.install_sensor(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (sensor, bike, location, method, axle, axle_offset_mm, attached_to, orientation, notes, now),
    )


def remove_sensor(conn: psycopg.Connection, sensor: str, now: datetime) -> None:
    conn.execute("SELECT setup.remove_sensor(%s, %s)", (sensor, now))


def mount_tire(conn: psycopg.Connection, tire: str, wheel: str, now: datetime) -> None:
    conn.execute("SELECT setup.mount_tire(%s, %s, %s)", (tire, wheel, now))


def mount_wheel(conn: psycopg.Connection, wheel: str, bike: str, position: str, now: datetime) -> None:
    if position not in POSITIONS:
        raise ChangeRefused(f"unknown position {position!r}")
    conn.execute("SELECT setup.mount_wheel(%s, %s, %s, %s)", (wheel, bike, position, now))
