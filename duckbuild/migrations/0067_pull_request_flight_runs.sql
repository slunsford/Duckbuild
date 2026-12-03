-- What each pull request run of a flight did, kept after the pull request's flights are deleted. They're apart from
-- flight_runs so they never land, alert or count as production's, and take their ids from the same sequence, so an id
-- names one run across both.
create table pull_request_flight_runs (
    id             bigint primary key default nextval(pg_get_serial_sequence('flight_runs', 'id')),
    -- The flights check that ran it, which has the environment and the pull request.
    run_id         bigint not null references runs on delete cascade,
    -- The flight's own name, without the pull request's prefix.
    name           text not null,
    flight_id      uuid not null,
    run_number     bigint,
    flight_version integer,
    status         text not null check (status in ('succeeded', 'failed', 'interrupted', 'cancelled', 'error')),
    -- Whether the check counts it as passed: it succeeded, or was stopped only by the limit for pull requests.
    passed         boolean not null,
    -- A hash of everything it ran with. A later check doesn't run the flight again while it's the same.
    fingerprint    text not null,
    exit_code      integer,
    error          text,
    created_at     timestamptz not null default now(),
    started_at     timestamptz,
    ended_at       timestamptz,
    log            text,
    log_truncated  boolean not null default false,
    -- As in flight_runs, with the clone's tables named as the environment's own.
    wrote          text[],
    empty          text[]
);
create index pull_request_flight_runs_run on pull_request_flight_runs (run_id);
