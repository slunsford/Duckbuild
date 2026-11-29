-- A job can run when flights land: after each chosen flight succeeds, or once all of them have, after a quiet
-- spell so a burst of landings starts one run. The run builds only what reads the tables those flights wrote.

alter table jobs
    -- each, all, or null when flights landing doesn't start the job.
    add column on_flights_landed text check (on_flights_landed in ('each', 'all')),
    -- How long to wait after the last landing before starting, so landings close together share a run.
    add column landed_wait_minutes integer not null default 2 check (landed_wait_minutes between 0 and 1440);

-- The flights a job watches. They belong to the flights environment its environment reads raw data from.
create table job_flights (
    job_id    bigint not null references jobs on delete cascade,
    flight_id bigint not null references flights on delete cascade,
    primary key (job_id, flight_id)
);

-- A watched flight's successful run, waiting for the job to build it. Once a run is queued for it, run_id says
-- which; a run that hasn't started yet takes in later landings too.
create table flight_landings (
    id            bigint generated always as identity primary key,
    job_id        bigint not null references jobs on delete cascade,
    flight_id     bigint not null references flights on delete cascade,
    flight_run_id bigint not null references flight_runs on delete cascade,
    landed_at     timestamptz not null default now(),
    run_id        bigint references runs on delete set null,
    unique (job_id, flight_run_id)
);
create index flight_landings_waiting on flight_landings (job_id) where run_id is null;

-- The tables a successful flight run wrote, as database.schema.table, when Duck Wrangler could tell: from the
-- run's @flight-run effects, or its queries in MotherDuck's query history. Null when it couldn't, and then
-- whatever it starts builds everything its job builds.
alter table flight_runs add column wrote text[];
