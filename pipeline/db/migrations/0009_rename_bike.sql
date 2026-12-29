-- Renaming a bike (e.g. "cruz" to the name it is known by, "Cruz Q45"). The name is how the
-- command line, the garage page and ride setups refer to it; history is kept by id, so a rename
-- changes the name in the setups of its rides (and so their fingerprints) on the next update.

CREATE FUNCTION setup.rename_bike(bike text, new_name text)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    IF btrim(new_name) = '' THEN
        RAISE EXCEPTION 'a bike needs a name' USING ERRCODE = 'invalid_parameter_value';
    END IF;
    UPDATE setup.bikes SET name = btrim(new_name) WHERE id = setup._id('bikes', bike);
END $$;

REVOKE EXECUTE ON FUNCTION setup.rename_bike(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION setup.rename_bike(text, text) TO randosense_garage, randosense_contributor;
