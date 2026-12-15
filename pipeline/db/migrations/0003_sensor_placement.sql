-- Sensor placement: where a sensor sits relative to an axle, and how that wheel is suspended, so
-- the setup can say how much of the wheel's movement reaches the sensor.
--
-- Sign convention: horizontal distances are measured from an axle, positive toward the front of
-- the bike (the vehicle x axis). A sensor ahead of the rear axle is positive; a swing arm pivot
-- ahead of the rear axle is positive too.

-- How each wheel position of a bike is suspended:
--   none       the wheel is not suspended (rigid fork or rear end)
--   swing_arm  the axle moves on an arm around a pivot; pivot_offset_mm is the pivot's horizontal
--              distance from the axle (NULL until measured)
--   inline     the axle slides on a shock in line with it (a telescopic fork), no arm
CREATE TABLE setup.wheel_suspension (
    id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    bike_id          bigint NOT NULL REFERENCES setup.bikes,
    position         text NOT NULL CHECK (position IN ('front', 'rear', 'front_left', 'front_right')),
    suspension_type  text NOT NULL CHECK (suspension_type IN ('none', 'swing_arm', 'inline')),
    pivot_offset_mm  numeric CHECK (pivot_offset_mm <> 0),
    valid_from       timestamptz NOT NULL,
    valid_to         timestamptz CHECK (valid_to > valid_from),
    valid            tstzrange GENERATED ALWAYS AS (tstzrange(valid_from, valid_to, '[)')) STORED,
    CHECK (suspension_type = 'swing_arm' OR pivot_offset_mm IS NULL),
    EXCLUDE USING gist (bike_id WITH =, position WITH =, valid WITH &&)
);

-- Which axle a sensor's offset is measured from, and whether it is attached to the wheel side of
-- the suspension (swing arm, fork lower, axle) or to the frame above it. NULL on installs
-- recorded before this migration until they are corrected with set_install_placement.
ALTER TABLE setup.sensor_install
    ADD COLUMN axle text CHECK (axle IN ('front', 'rear', 'front_left', 'front_right')),
    ADD COLUMN attached_to text CHECK (attached_to IN ('wheel_side', 'frame'));
COMMENT ON COLUMN setup.sensor_install.axle_offset_mm IS
    'horizontal distance from the axle in mm, positive toward the front of the bike';

GRANT SELECT ON setup.wheel_suspension TO randosense_garage;

-- Refuse a placement that cannot be right: a sensor on a swing arm must lie between the axle and
-- the pivot (same side of the axle, closer than the pivot).
CREATE FUNCTION setup._check_placement(
    bike_id bigint, axle text, axle_offset_mm numeric, attached_to text, at_time timestamptz
) RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    pivot numeric;
    kind text;
BEGIN
    IF axle IS NULL OR attached_to IS NULL THEN
        RAISE EXCEPTION 'a sensor placement needs its axle and what it is attached to'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    SELECT ws.suspension_type, ws.pivot_offset_mm INTO kind, pivot
    FROM setup.wheel_suspension ws
    WHERE ws.bike_id = _check_placement.bike_id AND ws.position = axle AND ws.valid @> at_time;
    IF attached_to = 'wheel_side' AND kind = 'swing_arm' AND pivot IS NOT NULL
       AND axle_offset_mm IS NOT NULL
       AND (sign(axle_offset_mm) = -sign(pivot) OR abs(axle_offset_mm) >= abs(pivot)) THEN
        RAISE EXCEPTION 'a sensor % mm from the % axle is not on its swing arm, whose pivot is at % mm',
            axle_offset_mm, replace(axle, '_', ' '), pivot USING ERRCODE = 'invalid_parameter_value';
    END IF;
END $$;

CREATE FUNCTION setup.set_wheel_suspension(
    bike text, wheel_position text, suspension_type text, pivot_offset_mm numeric DEFAULT NULL,
    at_time timestamptz DEFAULT now()
) RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    bike_id bigint := setup._id('bikes', bike);
BEGIN
    PERFORM setup._end_at('wheel_suspension', 'bike_id = $1 AND position = $2', at_time, bike_id, wheel_position);
    INSERT INTO setup.wheel_suspension (bike_id, position, suspension_type, pivot_offset_mm, valid_from)
        VALUES (bike_id, wheel_position, suspension_type, pivot_offset_mm, at_time);
END $$;

-- Corrections to a record already in effect at a moment (a fact learned later, such as a
-- measurement), without splitting its history. Not for changes to the bike: those go through
-- set_wheel_suspension and install_sensor.
CREATE FUNCTION setup.correct_wheel_suspension(
    bike text, wheel_position text, at_time timestamptz, suspension_type text,
    pivot_offset_mm numeric DEFAULT NULL
) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    UPDATE setup.wheel_suspension ws
    SET suspension_type = correct_wheel_suspension.suspension_type,
        pivot_offset_mm = correct_wheel_suspension.pivot_offset_mm
    WHERE ws.bike_id = setup._id('bikes', bike) AND ws.position = wheel_position AND ws.valid @> at_time;
    IF NOT FOUND THEN
        RAISE EXCEPTION '% has no % suspension recorded at %', bike, replace(wheel_position, '_', ' '), at_time
            USING ERRCODE = 'no_data_found';
    END IF;
END $$;

CREATE FUNCTION setup.set_install_placement(
    sensor text, at_time timestamptz, axle text, axle_offset_mm numeric, attached_to text
) RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    install setup.sensor_install;
BEGIN
    SELECT * INTO install FROM setup.sensor_install si
    WHERE si.sensor_id = setup._id('sensors', sensor) AND si.valid @> at_time;
    IF NOT FOUND THEN
        RAISE EXCEPTION '% was not installed at %', sensor, at_time USING ERRCODE = 'no_data_found';
    END IF;
    PERFORM setup._check_placement(install.bike_id, axle, axle_offset_mm, attached_to, install.valid_from);
    UPDATE setup.sensor_install si
    SET axle = set_install_placement.axle, axle_offset_mm = set_install_placement.axle_offset_mm,
        attached_to = set_install_placement.attached_to
    WHERE si.id = install.id;
END $$;

-- install_sensor now takes the placement. Its old signature goes; every caller is in this repo.
DROP FUNCTION setup.install_sensor(text, text, text, text, numeric, text, text, timestamptz);
CREATE FUNCTION setup.install_sensor(
    sensor text, bike text, mount_location text, mount_method text,
    axle text, axle_offset_mm numeric, attached_to text,
    orientation text DEFAULT NULL, notes text DEFAULT NULL, at_time timestamptz DEFAULT now()
) RETURNS void LANGUAGE plpgsql
SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    sensor_id bigint := setup._id('sensors', sensor);
    bike_id bigint := setup._id('bikes', bike);
BEGIN
    PERFORM setup._check_placement(bike_id, axle, axle_offset_mm, attached_to, at_time);
    PERFORM setup._end_at('sensor_install', 'sensor_id = $1', at_time, sensor_id);
    INSERT INTO setup.sensor_install
        (sensor_id, bike_id, mount_location, mount_method, axle, axle_offset_mm, attached_to,
         orientation, notes, valid_from)
    VALUES (sensor_id, bike_id, mount_location, mount_method, axle, axle_offset_mm, attached_to,
            orientation, notes, at_time);
END $$;

REVOKE EXECUTE ON FUNCTION
    setup._check_placement(bigint, text, numeric, text, timestamptz),
    setup.set_wheel_suspension(text, text, text, numeric, timestamptz),
    setup.correct_wheel_suspension(text, text, timestamptz, text, numeric),
    setup.set_install_placement(text, timestamptz, text, numeric, text),
    setup.install_sensor(text, text, text, text, text, numeric, text, text, text, timestamptz)
FROM PUBLIC;
-- The garage page installs sensors; suspension geometry and corrections stay with the command line.
GRANT EXECUTE ON FUNCTION
    setup.install_sensor(text, text, text, text, text, numeric, text, text, text, timestamptz)
TO randosense_garage;

-- The setup now carries each wheel's suspension and, per sensor, its placement and two derived
-- values:
--   wheel_motion_ratio  share of the wheel's vertical movement that reaches the sensor: 1 on the
--                       wheel side of an inline shock; 1 - offset / pivot offset on a swing arm
--                       (1 at the axle, 0 at the pivot); NULL when it cannot be known yet
--   sprung              true on the frame above a suspended wheel (a different signal, not a
--                       scaled one); NULL when the wheel's suspension is not recorded
CREATE OR REPLACE FUNCTION setup.resolve_setup(bike text, at_time timestamptz)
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
                'suspension', CASE WHEN ws.id IS NULL THEN NULL ELSE jsonb_build_object(
                    'type', ws.suspension_type, 'pivot_offset_mm', ws.pivot_offset_mm) END,
                'tire', CASE WHEN t.id IS NULL THEN NULL ELSE jsonb_build_object(
                    'name', t.name, 'model', t.model, 'nominal_width_mm', t.nominal_width_mm,
                    'measured_width_mm', t.measured_width_mm, 'casing', t.casing,
                    'pressure_psi', tp.pressure_psi) END
            ) ORDER BY wob.position)
            FROM setup.wheel_on_bike wob
            JOIN setup.wheels w ON w.id = wob.wheel_id
            LEFT JOIN setup.wheel_suspension ws
                ON ws.bike_id = b.id AND ws.position = wob.position AND ws.valid @> at_time
            LEFT JOIN setup.tire_on_wheel tow ON tow.wheel_id = w.id AND tow.valid @> at_time
            LEFT JOIN setup.tires t ON t.id = tow.tire_id
            LEFT JOIN setup.tire_pressure tp ON tp.tire_id = t.id AND tp.valid @> at_time
            WHERE wob.bike_id = b.id AND wob.valid @> at_time), '[]'::jsonb),
        'sensors', COALESCE((
            SELECT jsonb_agg(jsonb_build_object(
                'sensor', s.name, 'hardware_id', s.hardware_id,
                'mount_location', si.mount_location, 'mount_method', si.mount_method,
                'axle', si.axle, 'axle_offset_mm', si.axle_offset_mm, 'attached_to', si.attached_to,
                'orientation', si.orientation, 'firmware', sf.version,
                'sprung', CASE WHEN ws.id IS NULL OR si.attached_to IS NULL THEN NULL
                               ELSE si.attached_to = 'frame' AND ws.suspension_type <> 'none' END,
                'wheel_motion_ratio', CASE
                    WHEN si.attached_to = 'wheel_side' AND ws.suspension_type = 'inline'
                        THEN 1
                    WHEN si.attached_to = 'wheel_side' AND ws.suspension_type = 'swing_arm'
                        THEN round(1 - si.axle_offset_mm / ws.pivot_offset_mm, 3)
                    END
            ) ORDER BY s.name)
            FROM setup.sensor_install si
            JOIN setup.sensors s ON s.id = si.sensor_id
            LEFT JOIN setup.sensor_firmware sf ON sf.sensor_id = s.id AND sf.valid @> at_time
            LEFT JOIN setup.wheel_suspension ws
                ON ws.bike_id = b.id AND ws.position = si.axle AND ws.valid @> at_time
            WHERE si.bike_id = b.id AND si.valid @> at_time), '[]'::jsonb),
        'suspension', COALESCE((
            SELECT jsonb_object_agg(ss.component, ss.setting)
            FROM setup.suspension_setting ss
            WHERE ss.bike_id = b.id AND ss.valid @> at_time), '{}'::jsonb),
        'total_kg', (SELECT bl.total_kg FROM setup.bike_load bl WHERE bl.bike_id = b.id AND bl.valid @> at_time)
    )
    FROM b
$$;
