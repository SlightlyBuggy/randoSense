-- Access for the pipeline jobs (pipeline.update in the cluster): they resolve each ride's setup and
-- nothing else. Read-only: no change functions, no table writes.
--
-- Like randosense_garage, the role is created outside migrations (a CNPG managed role in the
-- cluster; CREATE ROLE in a test server). Tables added later must be granted to it here too.

DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'randosense_pipeline') THEN
        RAISE EXCEPTION 'role randosense_pipeline does not exist: create it before migrating '
            '(managed role in deploy/helm/randosense-db, or CREATE ROLE randosense_pipeline LOGIN)';
    END IF;
END $$;

GRANT USAGE ON SCHEMA setup TO randosense_pipeline;
GRANT SELECT ON ALL TABLES IN SCHEMA setup TO randosense_pipeline;
GRANT EXECUTE ON FUNCTION
    setup.resolve_setup(text, timestamptz),
    setup.sensor_bike_at(text, timestamptz)
TO randosense_pipeline;
