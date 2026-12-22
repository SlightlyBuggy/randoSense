-- Backfilling total mass: a mass weighed later that also held for earlier rides. set_load only
-- appends (it refuses a moment before a later change), so a mass recorded today can't reach back
-- to yesterday's rides through it.
--
-- backfill_load records total_kg from at_time until the bike's next recorded mass, in a gap only:
-- it refuses a moment that already has a mass, and a bike with no later mass (use set_load).
-- The later record is left as it is, so the history keeps when each value was recorded.
CREATE FUNCTION setup.backfill_load(bike text, total_kg numeric, at_time timestamptz, notes text DEFAULT NULL)
RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    the_bike bigint := setup._id('bikes', bike);
    next_from timestamptz;
BEGIN
    IF EXISTS (SELECT 1 FROM setup.bike_load bl WHERE bl.bike_id = the_bike AND bl.valid @> at_time) THEN
        RAISE EXCEPTION '% already has a total mass at %', bike, at_time USING ERRCODE = 'invalid_parameter_value';
    END IF;
    SELECT min(bl.valid_from) INTO next_from
    FROM setup.bike_load bl WHERE bl.bike_id = the_bike AND bl.valid_from > at_time;
    IF next_from IS NULL THEN
        RAISE EXCEPTION '% has no total mass after %; record it with set_load', bike, at_time
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    INSERT INTO setup.bike_load (bike_id, total_kg, notes, valid_from, valid_to)
    VALUES (the_bike, total_kg, notes, at_time, next_from);
END $$;

-- Runs as its owner like the other change functions, and finds the bike through _id, so only
-- among the acting contributor's bikes.
ALTER FUNCTION setup.backfill_load(text, numeric, timestamptz, text)
    SECURITY DEFINER SET search_path = pg_catalog, pg_temp;

GRANT EXECUTE ON FUNCTION setup.backfill_load(text, numeric, timestamptz, text)
    TO randosense_garage, randosense_contributor;
