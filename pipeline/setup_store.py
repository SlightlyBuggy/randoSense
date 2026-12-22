"""What the setup pages (the garage, and the contributor page's setup screen) read and change.

Every change goes through the ``setup.*`` functions, which are all the pages' database roles may
call; each page's connection acts for one contributor (``randosense.contributor``), so names here
are that contributor's own."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import psycopg
from psycopg.rows import dict_row

POSITIONS = ("front", "rear", "front_left", "front_right")
ATTACHMENTS = ("wheel_side", "frame")
SUSPENSION_TYPES = ("none", "swing_arm", "inline")
CASINGS = ("tube", "tubeless", "tubeless_insert")
MIN_PSI = Decimal(5)
MAX_PSI = Decimal(150)
MAX_NAME = 60
# Total mass: rider, bike and cargo. Stored in kilograms; the pages also take pounds.
MIN_KG = Decimal(20)
MAX_KG = Decimal(400)
KG_PER_LB = Decimal("0.45359237")
MASS_UNITS = ("lb", "kg")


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
    load_since = {
        row["bike"]: row["since"]
        for row in cur.execute(
            "SELECT b.name AS bike, bl.valid_from AS since FROM setup.bike_load bl"
            " JOIN setup.bikes b ON b.id = bl.bike_id WHERE bl.valid @> %s",
            (now,),
        )
    }
    return {
        "bikes": bikes,
        "pressure_checked": checked,
        "load_since": load_since,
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
            SELECT ws.valid_from, format('%%s %%s suspension: %%s', b.name, replace(ws.position, '_', ' '),
                                         CASE ws.suspension_type WHEN 'none' THEN 'none'
                                              WHEN 'inline' THEN 'inline'
                                              ELSE concat_ws(', ', 'swing arm', 'pivot ' || abs(ws.pivot_offset_mm) || ' mm') END)
            FROM setup.wheel_suspension ws JOIN setup.bikes b ON b.id = ws.bike_id
          UNION ALL
            SELECT bl.valid_from, format('%%s total mass %%s kg', b.name, bl.total_kg)
            FROM setup.bike_load bl JOIN setup.bikes b ON b.id = bl.bike_id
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


def parse_mass(text: str, unit: str) -> Decimal:
    """Total mass in kilograms (to 0.01 kg, so pounds come back exactly) from a form value in
    pounds or kilograms."""
    if unit not in MASS_UNITS:
        raise ChangeRefused(f"unknown unit {unit!r}")
    try:
        value = Decimal(str(text).strip())
    except InvalidOperation:
        raise ChangeRefused(f"{text!r} is not a mass") from None
    if not value.is_finite():
        raise ChangeRefused(f"{text!r} is not a mass")
    kg = (value * KG_PER_LB if unit == "lb" else value).quantize(Decimal("0.01"))
    if not MIN_KG <= kg <= MAX_KG:
        low, high = (MIN_KG, MAX_KG) if unit == "kg" else ((MIN_KG / KG_PER_LB).quantize(Decimal(1)),
                                                             (MAX_KG / KG_PER_LB).quantize(Decimal(1)))
        raise ChangeRefused(f"{text} {unit} is outside {low}–{high} {unit}")
    return kg


def set_load(conn: psycopg.Connection, bike: str, total_kg: Decimal, now: datetime) -> None:
    """Record the bike's total mass (rider, bike and cargo) from ``now``."""
    if conn.execute("SELECT 1 FROM setup.bikes WHERE name = %s", (bike,)).fetchone() is None:
        raise ChangeRefused(f"no bike named {bike!r}")
    conn.execute("SELECT setup.set_load(%s, %s, NULL, %s)", (bike, total_kg, now))


def record_check(conn: psycopg.Connection, bike: str, pressures: dict[str, Decimal],
                 total_kg: Decimal | None, now: datetime) -> None:
    """A check before a ride: the tires' pressures and the total mass as ridden, recorded together
    at ``now`` (all or nothing). They stay separate records (each tire's pressure and the bike's
    load have their own history); this only saves them in one step. No mass keeps the current one."""
    if not pressures and total_kg is None:
        raise ChangeRefused("nothing to record")
    with conn.transaction():
        if pressures:
            set_pressures(conn, bike, pressures, now)
        if total_kg is not None:
            set_load(conn, bike, total_kg, now)


def remove_sensor(conn: psycopg.Connection, sensor: str, now: datetime) -> None:
    conn.execute("SELECT setup.remove_sensor(%s, %s)", (sensor, now))


def mount_tire(conn: psycopg.Connection, tire: str, wheel: str, now: datetime) -> None:
    conn.execute("SELECT setup.mount_tire(%s, %s, %s)", (tire, wheel, now))


def mount_wheel(conn: psycopg.Connection, wheel: str, bike: str, position: str, now: datetime) -> None:
    if position not in POSITIONS:
        raise ChangeRefused(f"unknown position {position!r}")
    conn.execute("SELECT setup.mount_wheel(%s, %s, %s, %s)", (wheel, bike, position, now))


# --- adding things (the contributor page's setup screen) ---------------------------------------


def clean_name(text: str, what: str) -> str:
    name = " ".join(str(text).split())
    if not name:
        raise ChangeRefused(f"give the {what} a name")
    if len(name) > MAX_NAME:
        raise ChangeRefused(f"the {what} name is longer than {MAX_NAME} characters")
    return name


def parse_number(text: str | None, what: str, low: Decimal, high: Decimal, *, allow_zero: bool = True) -> Decimal | None:
    """A number within [low, high] from a form field, or None if it was left empty."""
    if text is None or not str(text).strip():
        return None
    try:
        value = Decimal(str(text).strip())
    except InvalidOperation:
        raise ChangeRefused(f"{what} must be a number") from None
    if not value.is_finite() or not low <= value <= high or (not allow_zero and value == 0):
        raise ChangeRefused(f"{what} must be between {low} and {high}" + ("" if allow_zero else ", not 0"))
    return value


def add_bike(conn: psycopg.Connection, name: str) -> None:
    conn.execute("SELECT setup.add_bike(%s)", (clean_name(name, "bike"),))


def add_wheel(conn: psycopg.Connection, bike: str, position: str, name: str, etrto_bead_seat_mm: Decimal | None,
              since: datetime) -> None:
    """A new wheel, mounted on the bike at ``position`` from ``since``."""
    if position not in POSITIONS:
        raise ChangeRefused(f"unknown position {position!r}")
    if etrto_bead_seat_mm is None or etrto_bead_seat_mm != etrto_bead_seat_mm.to_integral_value():
        raise ChangeRefused("give the rim's bead seat diameter in whole millimetres (622 for 700C)")
    name = clean_name(name, "wheel")
    with conn.transaction():
        conn.execute("SELECT setup.add_wheel(%s, %s)", (name, int(etrto_bead_seat_mm)))
        conn.execute("SELECT setup.mount_wheel(%s, %s, %s, %s)", (name, bike, position, since))


def add_tire(conn: psycopg.Connection, wheel: str, name: str, model: str, width_mm: Decimal | None, casing: str,
             psi: Decimal | None, since: datetime) -> None:
    """A new tire, mounted on ``wheel`` from ``since``, with its pressure if given."""
    if casing not in CASINGS:
        raise ChangeRefused(f"unknown casing {casing!r}")
    name, model = clean_name(name, "tire"), clean_name(model, "tire model")
    with conn.transaction():
        conn.execute("SELECT setup.add_tire(%s, %s, %s, NULL, %s)", (name, model, width_mm, casing))
        conn.execute("SELECT setup.mount_tire(%s, %s, %s)", (name, wheel, since))
        if psi is not None:
            conn.execute("SELECT setup.set_pressure(%s, %s, %s)", (name, psi, since))


def set_wheel_suspension(conn: psycopg.Connection, bike: str, position: str, suspension_type: str,
                         pivot_offset_mm: Decimal | None, since: datetime) -> None:
    if position not in POSITIONS:
        raise ChangeRefused(f"unknown position {position!r}")
    if suspension_type not in SUSPENSION_TYPES:
        raise ChangeRefused(f"unknown suspension {suspension_type!r}")
    if suspension_type != "swing_arm":
        pivot_offset_mm = None
    conn.execute("SELECT setup.set_wheel_suspension(%s, %s, %s, %s, %s)",
                 (bike, position, suspension_type, pivot_offset_mm, since))
