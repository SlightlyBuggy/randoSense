-- Holding a bike's rides off the map and model: a new bike's rides are kept out until their
-- effect on the results has been checked locally. pipeline.ride_setup holds every ride on a bike
-- with a hold_reason, but still records its setup, so the rides stay in silver for analysis.
-- Releasing the bike (reason NULL) puts them back on the next update.

ALTER TABLE setup.bikes ADD COLUMN hold_reason text CHECK (btrim(hold_reason) <> '');

CREATE FUNCTION setup.hold_bike(bike text, reason text)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    UPDATE setup.bikes SET hold_reason = NULLIF(btrim(reason), '') WHERE id = setup._id('bikes', bike);
END $$;

REVOKE EXECUTE ON FUNCTION setup.hold_bike(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION setup.hold_bike(text, text) TO randosense_garage;
