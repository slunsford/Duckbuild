-- Each flight version's chart, so a run's page draws the workflow it ran with. MotherDuck's versions never change, and
-- a pull request's flights are deleted there when it closes.
create table flight_charts (
    flight_id uuid not null,
    version   integer not null,
    chart     text not null,
    primary key (flight_id, version)
);

-- When someone's page last asked about a run that's going. The worker reads a run's log as it goes only while one does.
alter table flight_runs add column watched_at timestamptz;
alter table pull_request_flight_runs
    add column watched_at timestamptz,
    -- A pull request's run is recorded when it starts, so it can be watched too.
    drop constraint pull_request_flight_runs_status_check,
    add constraint pull_request_flight_runs_status_check
        check (status in ('running', 'succeeded', 'failed', 'interrupted', 'cancelled', 'error'));
