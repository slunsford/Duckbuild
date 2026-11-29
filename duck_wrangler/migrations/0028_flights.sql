-- Flights: a flights environment deploys the flights in its repository's flights directory to MotherDuck, as
-- its connection's account, and Duck Wrangler follows their runs there.

-- Where the environment's flights are in its repository, e.g. flights/<name>/main.py.
alter table environments
    add column flights_dir text not null default 'flights'
        check (flights_dir !~ '(^/|\.\.)' and length(flights_dir) between 1 and 200);

-- A deploy is a run of a flights environment: it checks out what the environment follows and pushes the
-- flights that changed. It goes through the same queue, so two deploys of one environment never overlap.
alter table runs
    drop constraint runs_kind_check,
    add constraint runs_kind_check check (kind in ('dbt', 'cleanup', 'deploy'));

-- A flight Duck Wrangler deploys, one per directory with a flight.metadata.json. Its MotherDuck id is the
-- account's own: the same directory deployed by a dev and a prod environment is two flights.
create table flights (
    id               bigint generated always as identity primary key,
    environment_id   bigint not null references environments on delete cascade,
    name             text not null,
    -- The directory it's deployed from, relative to the repository's root.
    path             text not null,
    flight_id        uuid not null,
    version          integer,
    deployed_sha     text,
    deployed_at      timestamptz,
    deployed_run_id  bigint references runs on delete set null,
    -- Set when a deploy no longer finds it in the repository. It stays deployed until a person deletes it.
    missing_since    timestamptz,
    -- Its newest run Duck Wrangler has read, so each check reads only what's new.
    checked_at       timestamptz,
    alert_state      alert_state not null default 'ok',
    failing_since_id bigint,
    created_at       timestamptz not null default now(),
    unique (environment_id, name)
);

-- A run of a flight in MotherDuck, as Duck Wrangler last read it. A run started from Duck Wrangler is recorded
-- as requested first; the worker starts it and fills in its number.
create table flight_runs (
    id               bigint generated always as identity primary key,
    flight_id        bigint not null references flights on delete cascade,
    run_number       bigint,
    run_uuid         uuid,
    -- requested, then pending, running, succeeded, failed, interrupted (failed with no exit code: something
    -- outside the flight ended it) or cancelled. A request the worker couldn't start is an error.
    status           text not null default 'requested'
        check (status in ('requested', 'pending', 'running', 'succeeded', 'failed', 'interrupted', 'cancelled',
                          'error')),
    is_scheduled     boolean not null default false,
    flight_version   integer,
    started_by       text,
    requested_by     bigint references users on delete set null,
    created_at       timestamptz not null default now(),
    started_at       timestamptz,
    ended_at         timestamptz,
    exit_code        integer,
    error            text,
    cancel_requested boolean not null default false,
    -- Its output, read once it's finished. Long logs keep their last lines.
    log              text,
    log_truncated    boolean not null default false,
    unique (flight_id, run_number)
);
create index flight_runs_recent on flight_runs (flight_id, id desc);
create index flight_runs_waiting on flight_runs (id) where status = 'requested' or cancel_requested;

alter table flights
    add constraint flights_failing_since foreign key (failing_since_id) references flight_runs on delete set null;

-- A flight's own alert recipients, beside its environment's.
alter table alert_recipients
    add column flight_id bigint references flights on delete cascade,
    drop constraint alert_recipients_check,
    add constraint alert_recipients_check check (num_nonnulls(environment_id, job_id, flight_id) = 1);
create unique index alert_recipients_flight on alert_recipients (flight_id, lower(email)) where flight_id is not null;

alter table alerts
    add column flight_id bigint references flights on delete set null,
    add column flight_run_id bigint references flight_runs on delete set null;
