-- Access for the garage page (pipeline.garage): it may read setup tables and call the change
-- functions, and nothing else. It cannot write tables directly, so every change it makes goes
-- through the append-only functions.
--
-- The role itself is created outside migrations (a CNPG managed role in the cluster; CREATE ROLE
-- in a test server), because the app user that runs migrations cannot create roles.

DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'randosense_garage') THEN
        RAISE EXCEPTION 'role randosense_garage does not exist: create it before migrating '
            '(managed role in deploy/helm/randosense-db, or CREATE ROLE randosense_garage LOGIN)';
    END IF;
END $$;

-- Functions are executable by PUBLIC by default; only the owner and the grants below remain.
REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA setup FROM PUBLIC;
ALTER DEFAULT PRIVILEGES IN SCHEMA setup REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;

-- The change functions run as their owner, so callers need no table privileges. A fixed
-- search_path keeps a caller's objects out of them (all of their own names are qualified).
-- The helpers _id and _end_at stay SECURITY INVOKER and are not granted: _end_at builds SQL
-- from its arguments.
ALTER FUNCTION setup.set_pressure(text, numeric, timestamptz)
    SECURITY DEFINER SET search_path = pg_catalog, pg_temp;
ALTER FUNCTION setup.mount_tire(text, text, timestamptz)
    SECURITY DEFINER SET search_path = pg_catalog, pg_temp;
ALTER FUNCTION setup.unmount_tire(text, timestamptz)
    SECURITY DEFINER SET search_path = pg_catalog, pg_temp;
ALTER FUNCTION setup.mount_wheel(text, text, text, timestamptz)
    SECURITY DEFINER SET search_path = pg_catalog, pg_temp;
ALTER FUNCTION setup.unmount_wheel(text, timestamptz)
    SECURITY DEFINER SET search_path = pg_catalog, pg_temp;
ALTER FUNCTION setup.install_sensor(text, text, text, text, numeric, text, text, timestamptz)
    SECURITY DEFINER SET search_path = pg_catalog, pg_temp;
ALTER FUNCTION setup.remove_sensor(text, timestamptz)
    SECURITY DEFINER SET search_path = pg_catalog, pg_temp;
ALTER FUNCTION setup.set_firmware(text, text, timestamptz)
    SECURITY DEFINER SET search_path = pg_catalog, pg_temp;
ALTER FUNCTION setup.set_suspension(text, text, text, timestamptz)
    SECURITY DEFINER SET search_path = pg_catalog, pg_temp;
ALTER FUNCTION setup.set_load(text, numeric, text, timestamptz)
    SECURITY DEFINER SET search_path = pg_catalog, pg_temp;

GRANT USAGE ON SCHEMA setup TO randosense_garage;
GRANT SELECT ON ALL TABLES IN SCHEMA setup TO randosense_garage;
GRANT EXECUTE ON FUNCTION
    setup.set_pressure(text, numeric, timestamptz),
    setup.mount_tire(text, text, timestamptz),
    setup.unmount_tire(text, timestamptz),
    setup.mount_wheel(text, text, text, timestamptz),
    setup.unmount_wheel(text, timestamptz),
    setup.install_sensor(text, text, text, text, numeric, text, text, timestamptz),
    setup.remove_sensor(text, timestamptz),
    setup.set_firmware(text, text, timestamptz),
    setup.set_suspension(text, text, text, timestamptz),
    setup.set_load(text, numeric, text, timestamptz),
    setup.resolve_setup(text, timestamptz),
    setup.sensor_bike_at(text, timestamptz)
TO randosense_garage;
