-- Which bike a ride was on, from its Garmin Connect gear.
--
-- One sensor can move between bikes without anyone recording the move: a ride with sensor
-- readings on a bike's gear had the sensor on that bike. Each bike keeps its own mount, the
-- sensor's latest install recorded on that bike, so moving it back to a bike needs no record and
-- only a new mount on a bike does (install_sensor, as before).
--
-- A bike is linked to its gear by Garmin's gear UUID, or until that is known by the gear's name
-- as Garmin Connect shows it (its custom make and model), so a new bike's first ride is found.

ALTER TABLE setup.bikes ADD COLUMN garmin_gear_name text CHECK (btrim(garmin_gear_name) <> '');
CREATE UNIQUE INDEX bikes_garmin_gear_name ON setup.bikes (contributor_id, lower(garmin_gear_name));

-- Link a bike to its Garmin gear (either value may be NULL to clear it).
CREATE FUNCTION setup.set_garmin_gear(bike text, gear_uuid text, gear_name text DEFAULT NULL)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    UPDATE setup.bikes
    SET garmin_gear_uuid = NULLIF(btrim(gear_uuid), ''), garmin_gear_name = NULLIF(btrim(gear_name), '')
    WHERE id = setup._id('bikes', bike);
END $$;

-- The acting contributor's bike for a ride's gear: by UUID, else by name; NULL if neither matches.
CREATE FUNCTION setup.bike_for_gear(gear_uuid text, gear_name text)
RETURNS text LANGUAGE sql STABLE AS $$
    SELECT b.name FROM setup.bikes b
    WHERE b.contributor_id = setup.acting_contributor()
      AND (b.garmin_gear_uuid = gear_uuid
           OR (b.garmin_gear_uuid IS NULL AND lower(b.garmin_gear_name) = lower(btrim(gear_name))))
    ORDER BY b.garmin_gear_uuid = gear_uuid DESC NULLS LAST
    LIMIT 1
$$;

-- A ride's setup: resolve_setup's, with the sensor that recorded it on the bike it was on, at the
-- mount it last had there (its latest install on that bike starting at or before the ride, even
-- if the sensor has since been recorded on another bike). The sensor list is empty when it was
-- never installed on that bike by then. Each sensor entry is built as in resolve_setup, so a ride
-- whose sensor was installed where it was ridden resolves to the same setup either way.
CREATE FUNCTION setup.resolve_ride_setup(bike text, sensor text, at_time timestamptz)
RETURNS jsonb LANGUAGE sql STABLE AS $$
    WITH b AS (
        SELECT id FROM setup.bikes WHERE name = bike AND contributor_id = setup.acting_contributor()
    ), mount AS (
        SELECT si.* FROM setup.sensor_install si
        JOIN setup.sensors s ON s.id = si.sensor_id
        JOIN b ON b.id = si.bike_id
        WHERE s.name = sensor AND s.contributor_id = setup.acting_contributor() AND si.valid_from <= at_time
        ORDER BY si.valid_from DESC
        LIMIT 1
    )
    SELECT jsonb_set(setup.resolve_setup(bike, at_time), '{sensors}', COALESCE((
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
        ))
        FROM mount si
        JOIN setup.sensors s ON s.id = si.sensor_id
        LEFT JOIN setup.sensor_firmware sf ON sf.sensor_id = s.id AND sf.valid @> at_time
        LEFT JOIN setup.wheel_suspension ws
            ON ws.bike_id = si.bike_id AND ws.position = si.axle AND ws.valid @> at_time), '[]'::jsonb))
    WHERE EXISTS (SELECT FROM b)
$$;

REVOKE EXECUTE ON FUNCTION setup.set_garmin_gear(text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION setup.set_garmin_gear(text, text, text) TO randosense_garage, randosense_contributor;
GRANT EXECUTE ON FUNCTION
    setup.bike_for_gear(text, text),
    setup.resolve_ride_setup(text, text, timestamptz)
TO randosense_pipeline, randosense_contributor, randosense_garage;

-- A sensor on a swing arm may sit a little behind the axle, on the dropout, where the arm extends
-- past it (its motion ratio is then just over 1). The check now refuses a sensor at or beyond the
-- pivot, or more than 50 mm behind the axle (farther than a dropout reaches).
CREATE OR REPLACE FUNCTION setup._check_placement(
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
       AND ((sign(axle_offset_mm) = sign(pivot) AND abs(axle_offset_mm) >= abs(pivot))
            OR (sign(axle_offset_mm) = -sign(pivot) AND abs(axle_offset_mm) > 50)) THEN
        RAISE EXCEPTION 'a sensor % mm from the % axle is not on its swing arm, whose pivot is at % mm',
            axle_offset_mm, replace(axle, '_', ' '), pivot USING ERRCODE = 'invalid_parameter_value';
    END IF;
END $$;
