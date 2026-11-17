-- What a result page shows when a row is opened: the file, the SQL, what a test checks and its thresholds,
-- timing. Built from dbt's artifacts when the run is loaded, so it outlives the artifact files.
alter table run_nodes add column detail jsonb;
