-- The flight runs a dbt run took in, kept with the run: a failed run's landings move on to the job's next run,
-- but its page still says what it was building.
create table run_landings (
    run_id        bigint not null references runs on delete cascade,
    flight_run_id bigint not null references flight_runs on delete cascade,
    primary key (run_id, flight_run_id)
);

alter table runs
    -- How a flights landed run chose what to build: sources (only what reads them), unknown_tables (it couldn't
    -- tell what the flights wrote), no_build (no successful build to find the sources in) or no_sources (no
    -- source reads what landed, so nothing). Null when it wasn't narrowed to its landings.
    add column landed_scope text check (landed_scope in ('sources', 'unknown_tables', 'no_build', 'no_sources')),
    -- The sources it built from, as source_name.table.
    add column landed_sources text[];

-- What earlier runs took in, from the landings still with them.
insert into run_landings (run_id, flight_run_id)
select run_id, flight_run_id from flight_landings where run_id is not null on conflict do nothing;
