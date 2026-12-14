-- Setup tracking: bikes, wheels, tires and sensors, and how they were put together over time.
-- See "Setup tracking and device identity" in docs/DESIGN.md.
--
-- Time-ranged tables keep plain valid_from / valid_to columns (valid_to NULL = still current)
-- so admin tools can edit them, plus a generated tstzrange that exclusion constraints and
-- queries use. Ranges are half-open: [valid_from, valid_to).
--
-- Change history through the functions at the bottom: each closes the current record and opens
-- the next in one transaction. They only append (a change may not predate a later change for
-- the same thing); correct older history with plain SQL.

CREATE EXTENSION IF NOT EXISTS btree_gist;

CREATE SCHEMA setup;

-- Things ----------------------------------------------------------------------------------------

CREATE TABLE setup.bikes (
    id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name             text NOT NULL UNIQUE,
    garmin_gear_uuid text UNIQUE,  -- Garmin Connect gear, which says which bike a ride was on
    notes            text
);

CREATE TABLE setup.wheels (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name                text NOT NULL UNIQUE,
    etrto_bead_seat_mm  integer NOT NULL CHECK (etrto_bead_seat_mm > 0),  -- 559 = 26", 406 = 20"
    rim_internal_mm     numeric CHECK (rim_internal_mm > 0),
    notes               text
);

CREATE TABLE setup.tires (
    id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name               text NOT NULL UNIQUE,  -- one physical tire, e.g. "Marathon Racer rear #1"
    model              text NOT NULL,
    nominal_width_mm   numeric CHECK (nominal_width_mm > 0),
    measured_width_mm  numeric CHECK (measured_width_mm > 0),  -- as mounted; printed sizes are often off
    casing             text NOT NULL DEFAULT 'tube' CHECK (casing IN ('tube', 'tubeless', 'tubeless_insert')),
    notes              text
);

CREATE TABLE setup.sensors (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name         text NOT NULL UNIQUE,
    hardware_id  text UNIQUE,  -- the board's factory ID, once the firmware reports it
    notes        text
);

-- Over time -------------------------------------------------------------------------------------

CREATE TABLE setup.wheel_on_bike (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    wheel_id    bigint NOT NULL REFERENCES setup.wheels,
    bike_id     bigint NOT NULL REFERENCES setup.bikes,
    position    text NOT NULL CHECK (position IN ('front', 'rear', 'front_left', 'front_right')),
    valid_from  timestamptz NOT NULL,
    valid_to    timestamptz CHECK (valid_to > valid_from),
    valid       tstzrange GENERATED ALWAYS AS (tstzrange(valid_from, valid_to, '[)')) STORED,
    EXCLUDE USING gist (wheel_id WITH =, valid WITH &&),                 -- one bike at_time a time
    EXCLUDE USING gist (bike_id WITH =, position WITH =, valid WITH &&)  -- one wheel per position
);

CREATE TABLE setup.tire_on_wheel (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tire_id     bigint NOT NULL REFERENCES setup.tires,
    wheel_id    bigint NOT NULL REFERENCES setup.wheels,
    valid_from  timestamptz NOT NULL,
    valid_to    timestamptz CHECK (valid_to > valid_from),
    valid       tstzrange GENERATED ALWAYS AS (tstzrange(valid_from, valid_to, '[)')) STORED,
    EXCLUDE USING gist (tire_id WITH =, valid WITH &&),
    EXCLUDE USING gist (wheel_id WITH =, valid WITH &&)
);

-- Pressure belongs to the tire, so it follows the tire to another wheel or bike.
CREATE TABLE setup.tire_pressure (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tire_id       bigint NOT NULL REFERENCES setup.tires,
    pressure_psi  numeric NOT NULL CHECK (pressure_psi > 0 AND pressure_psi < 200),
    valid_from    timestamptz NOT NULL,
    valid_to      timestamptz CHECK (valid_to > valid_from),
    valid         tstzrange GENERATED ALWAYS AS (tstzrange(valid_from, valid_to, '[)')) STORED,
    EXCLUDE USING gist (tire_id WITH =, valid WITH &&)
);

-- Where and how a sensor is mounted. A sensor is on one bike at a time; a bike may carry several.
CREATE TABLE setup.sensor_install (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sensor_id       bigint NOT NULL REFERENCES setup.sensors,
    bike_id         bigint NOT NULL REFERENCES setup.bikes,
    mount_location  text NOT NULL,  -- e.g. rear swing arm
    mount_method    text NOT NULL,  -- e.g. strap, removable printed clamp
    axle_offset_mm  numeric,        -- distance forward of the axle
    orientation     text,           -- which sensor axis points where, once known
    notes           text,
    valid_from      timestamptz NOT NULL,
    valid_to        timestamptz CHECK (valid_to > valid_from),
    valid           tstzrange GENERATED ALWAYS AS (tstzrange(valid_from, valid_to, '[)')) STORED,
    EXCLUDE USING gist (sensor_id WITH =, valid WITH &&)
);

-- Firmware decides what the numbers mean (sample rate, band edges, filters).
CREATE TABLE setup.sensor_firmware (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sensor_id   bigint NOT NULL REFERENCES setup.sensors,
    version     text NOT NULL,
    valid_from  timestamptz NOT NULL,
    valid_to    timestamptz CHECK (valid_to > valid_from),
    valid       tstzrange GENERATED ALWAYS AS (tstzrange(valid_from, valid_to, '[)')) STORED,
    EXCLUDE USING gist (sensor_id WITH =, valid WITH &&)
);

CREATE TABLE setup.suspension_setting (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    bike_id     bigint NOT NULL REFERENCES setup.bikes,
    component   text NOT NULL,  -- e.g. rear shock
    setting     text NOT NULL,  -- e.g. "150 psi, lockout open"
    valid_from  timestamptz NOT NULL,
    valid_to    timestamptz CHECK (valid_to > valid_from),
    valid       tstzrange GENERATED ALWAYS AS (tstzrange(valid_from, valid_to, '[)')) STORED,
    EXCLUDE USING gist (bike_id WITH =, component WITH =, valid WITH &&)
);

-- Rider, bike and cargo together: more weight compresses tires and suspension more.
CREATE TABLE setup.bike_load (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    bike_id     bigint NOT NULL REFERENCES setup.bikes,
    total_kg    numeric NOT NULL CHECK (total_kg > 0),
    notes       text,
    valid_from  timestamptz NOT NULL,
    valid_to    timestamptz CHECK (valid_to > valid_from),
    valid       tstzrange GENERATED ALWAYS AS (tstzrange(valid_from, valid_to, '[)')) STORED,
    EXCLUDE USING gist (bike_id WITH =, valid WITH &&)
);

-- Change functions ------------------------------------------------------------------------------

CREATE FUNCTION setup._id(tbl text, item_name text) RETURNS bigint
LANGUAGE plpgsql STABLE AS $$
DECLARE
    found bigint;
BEGIN
    EXECUTE format('SELECT id FROM setup.%I WHERE name = $1', tbl) INTO found USING item_name;
    IF found IS NULL THEN
        RAISE EXCEPTION 'no % named "%"', rtrim(tbl, 's'), item_name USING ERRCODE = 'no_data_found';
    END IF;
    RETURN found;
END $$;

-- End the record current at `at` in `tbl` matching `cond` (a WHERE fragment with $1, $2 bound
-- to key1, key2). Refuses if a later record already exists, since history is append-only here.
CREATE FUNCTION setup._end_at(tbl text, cond text, at_time timestamptz, key1 bigint, key2 text DEFAULT NULL)
RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    later timestamptz;
BEGIN
    EXECUTE format('SELECT min(valid_from) FROM setup.%I WHERE %s AND valid_from >= $3', tbl, cond)
        INTO later USING key1, key2, at_time;
    IF later IS NOT NULL THEN
        RAISE EXCEPTION '% already has a change at %, at or after %; edit older history directly',
            tbl, later, at_time USING ERRCODE = 'invalid_parameter_value';
    END IF;
    EXECUTE format('UPDATE setup.%I SET valid_to = $3 WHERE %s AND valid @> $3', tbl, cond)
        USING key1, key2, at_time;
END $$;

CREATE FUNCTION setup.set_pressure(tire text, psi numeric, at_time timestamptz DEFAULT now())
RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    tire_id bigint := setup._id('tires', tire);
BEGIN
    PERFORM setup._end_at('tire_pressure', 'tire_id = $1', at_time, tire_id);
    INSERT INTO setup.tire_pressure (tire_id, pressure_psi, valid_from) VALUES (tire_id, psi, at_time);
END $$;

-- Mount a tire on a wheel, taking it off any other wheel and replacing any tire already there.
CREATE FUNCTION setup.mount_tire(tire text, wheel text, at_time timestamptz DEFAULT now())
RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    tire_id bigint := setup._id('tires', tire);
    wheel_id bigint := setup._id('wheels', wheel);
BEGIN
    PERFORM setup._end_at('tire_on_wheel', 'tire_id = $1', at_time, tire_id);
    PERFORM setup._end_at('tire_on_wheel', 'wheel_id = $1', at_time, wheel_id);
    INSERT INTO setup.tire_on_wheel (tire_id, wheel_id, valid_from) VALUES (tire_id, wheel_id, at_time);
END $$;

CREATE FUNCTION setup.unmount_tire(tire text, at_time timestamptz DEFAULT now())
RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    PERFORM setup._end_at('tire_on_wheel', 'tire_id = $1', at_time, setup._id('tires', tire));
END $$;

-- Put a wheel on a bike, taking it off any other bike and replacing any wheel in that position.
CREATE FUNCTION setup.mount_wheel(wheel text, bike text, wheel_position text, at_time timestamptz DEFAULT now())
RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    wheel_id bigint := setup._id('wheels', wheel);
    bike_id bigint := setup._id('bikes', bike);
BEGIN
    PERFORM setup._end_at('wheel_on_bike', 'wheel_id = $1', at_time, wheel_id);
    PERFORM setup._end_at('wheel_on_bike', 'bike_id = $1 AND position = $2', at_time, bike_id, wheel_position);
    INSERT INTO setup.wheel_on_bike (wheel_id, bike_id, position, valid_from)
        VALUES (wheel_id, bike_id, wheel_position, at_time);
END $$;

CREATE FUNCTION setup.unmount_wheel(wheel text, at_time timestamptz DEFAULT now())
RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    PERFORM setup._end_at('wheel_on_bike', 'wheel_id = $1', at_time, setup._id('wheels', wheel));
END $$;

-- Install (or move, or re-mount) a sensor; the previous installation ends at the same moment.
CREATE FUNCTION setup.install_sensor(
    sensor text, bike text, mount_location text, mount_method text,
    axle_offset_mm numeric DEFAULT NULL, orientation text DEFAULT NULL, notes text DEFAULT NULL,
    at_time timestamptz DEFAULT now()
) RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    sensor_id bigint := setup._id('sensors', sensor);
BEGIN
    PERFORM setup._end_at('sensor_install', 'sensor_id = $1', at_time, sensor_id);
    INSERT INTO setup.sensor_install
        (sensor_id, bike_id, mount_location, mount_method, axle_offset_mm, orientation, notes, valid_from)
    VALUES (sensor_id, setup._id('bikes', bike), mount_location, mount_method, axle_offset_mm,
            orientation, notes, at_time);
END $$;

CREATE FUNCTION setup.remove_sensor(sensor text, at_time timestamptz DEFAULT now())
RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    PERFORM setup._end_at('sensor_install', 'sensor_id = $1', at_time, setup._id('sensors', sensor));
END $$;

CREATE FUNCTION setup.set_firmware(sensor text, version text, at_time timestamptz DEFAULT now())
RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    sensor_id bigint := setup._id('sensors', sensor);
BEGIN
    PERFORM setup._end_at('sensor_firmware', 'sensor_id = $1', at_time, sensor_id);
    INSERT INTO setup.sensor_firmware (sensor_id, version, valid_from) VALUES (sensor_id, version, at_time);
END $$;

CREATE FUNCTION setup.set_suspension(bike text, component text, setting text, at_time timestamptz DEFAULT now())
RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    bike_id bigint := setup._id('bikes', bike);
BEGIN
    PERFORM setup._end_at('suspension_setting', 'bike_id = $1 AND component = $2', at_time, bike_id, component);
    INSERT INTO setup.suspension_setting (bike_id, component, setting, valid_from)
        VALUES (bike_id, component, setting, at_time);
END $$;

CREATE FUNCTION setup.set_load(bike text, total_kg numeric, notes text DEFAULT NULL, at_time timestamptz DEFAULT now())
RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    bike_id bigint := setup._id('bikes', bike);
BEGIN
    PERFORM setup._end_at('bike_load', 'bike_id = $1', at_time, bike_id);
    INSERT INTO setup.bike_load (bike_id, total_kg, notes, valid_from) VALUES (bike_id, total_kg, notes, at_time);
END $$;

-- Reading ---------------------------------------------------------------------------------------

-- The whole setup of a bike at one moment, as JSON: what the pipeline fingerprints per ride.
-- Keys are sorted by jsonb and arrays are ordered, so equal setups give equal JSON; the moment
-- itself is left out for the same reason.
CREATE FUNCTION setup.resolve_setup(bike text, at_time timestamptz)
RETURNS jsonb LANGUAGE sql STABLE AS $$
    WITH b AS (SELECT id, name, garmin_gear_uuid FROM setup.bikes WHERE name = bike)
    SELECT jsonb_build_object(
        'bike', b.name,
        'wheels', COALESCE((
            SELECT jsonb_agg(jsonb_build_object(
                'position', wob.position,
                'wheel', w.name,
                'etrto_bead_seat_mm', w.etrto_bead_seat_mm,
                'rim_internal_mm', w.rim_internal_mm,
                'tire', CASE WHEN t.id IS NULL THEN NULL ELSE jsonb_build_object(
                    'name', t.name, 'model', t.model, 'nominal_width_mm', t.nominal_width_mm,
                    'measured_width_mm', t.measured_width_mm, 'casing', t.casing,
                    'pressure_psi', tp.pressure_psi) END
            ) ORDER BY wob.position)
            FROM setup.wheel_on_bike wob
            JOIN setup.wheels w ON w.id = wob.wheel_id
            LEFT JOIN setup.tire_on_wheel tow ON tow.wheel_id = w.id AND tow.valid @> at_time
            LEFT JOIN setup.tires t ON t.id = tow.tire_id
            LEFT JOIN setup.tire_pressure tp ON tp.tire_id = t.id AND tp.valid @> at_time
            WHERE wob.bike_id = b.id AND wob.valid @> at_time), '[]'::jsonb),
        'sensors', COALESCE((
            SELECT jsonb_agg(jsonb_build_object(
                'sensor', s.name, 'hardware_id', s.hardware_id,
                'mount_location', si.mount_location, 'mount_method', si.mount_method,
                'axle_offset_mm', si.axle_offset_mm, 'orientation', si.orientation,
                'firmware', sf.version
            ) ORDER BY s.name)
            FROM setup.sensor_install si
            JOIN setup.sensors s ON s.id = si.sensor_id
            LEFT JOIN setup.sensor_firmware sf ON sf.sensor_id = s.id AND sf.valid @> at_time
            WHERE si.bike_id = b.id AND si.valid @> at_time), '[]'::jsonb),
        'suspension', COALESCE((
            SELECT jsonb_object_agg(ss.component, ss.setting)
            FROM setup.suspension_setting ss
            WHERE ss.bike_id = b.id AND ss.valid @> at_time), '{}'::jsonb),
        'total_kg', (SELECT bl.total_kg FROM setup.bike_load bl WHERE bl.bike_id = b.id AND bl.valid @> at_time)
    )
    FROM b
$$;

-- Which bike a sensor was installed on at a moment (NULL if none): checked against the ride's
-- Garmin gear.
CREATE FUNCTION setup.sensor_bike_at(sensor text, at_time timestamptz)
RETURNS text LANGUAGE sql STABLE AS $$
    SELECT b.name
    FROM setup.sensor_install si
    JOIN setup.sensors s ON s.id = si.sensor_id
    JOIN setup.bikes b ON b.id = si.bike_id
    WHERE s.name = sensor AND si.valid @> at_time
$$;
