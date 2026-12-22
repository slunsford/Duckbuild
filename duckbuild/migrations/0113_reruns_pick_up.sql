-- A run that didn't succeed is run again from the step it stopped at. The new run lists the steps before that one as they
-- went, each with the run that ran it; it runs only the others.
alter table run_steps
    add column from_run_id bigint references runs on delete set null,
    -- The run, and its step, whose failed and skipped nodes are all a dbt step needs to run, with dbt retry.
    add column retry_run_id bigint references runs on delete set null,
    add column retry_step integer;
create index run_steps_from_run on run_steps (from_run_id) where from_run_id is not null;
create index run_steps_retry_run on run_steps (retry_run_id) where retry_run_id is not null;

alter table run_flight_runs
    -- The Run Flights step that waited for it.
    add column step integer,
    -- It succeeded in the step an earlier run stopped at, so this run's leaves its flight out.
    add column carried boolean not null default false;
