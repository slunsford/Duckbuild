-- Deploying flights safely: the database a flight writes to follows the environment, a deploy keeps a restore point
-- or deploys nothing, changed flights are run once, and pull requests are checked before they merge.

alter table environments
    -- The config key that names the database a flight writes to. Every deploy sets it to the environment's own
    -- database, so a manifest written for a developer's database never sends production flights there. Null when
    -- the environment's flights don't take their database from config.
    add column flight_database_key text default 'TARGET_DATABASE'
        check (flight_database_key ~ '^[A-Za-z_][A-Za-z0-9_]{0,99}$' and flight_database_key !~ '^MOTHERDUCK_'),
    -- A deploy that changes a flight first takes a named snapshot of the database. Off, a deploy that can't take
    -- one deploys nothing; on, it logs that and deploys anyway.
    add column deploy_without_snapshot boolean not null default false,
    -- Named deploy snapshots older than this lose their names after a successful deploy, so MotherDuck's usual
    -- retention can collect them.
    add column snapshot_keep_days integer not null default 30 check (snapshot_keep_days between 1 and 3650),
    -- The longest a pull request's run of a flight may take, in minutes, when it's shorter than the flight's own.
    add column pr_flight_minutes integer not null default 10 check (pr_flight_minutes between 1 and 240);

-- A flights check: what deploying a commit would change in a flights environment, and for a pull request the runs
-- of its changed flights against a clone of the environment's database. Without a pull request it's a preview of
-- what the environment follows.
alter table runs
    drop constraint runs_kind_check,
    add constraint runs_kind_check
        check (kind in ('dbt', 'cleanup', 'deploy', 'diff_save', 'publish', 'guides_check', 'flights_check')),
    add column flights_report jsonb;

-- The flights a pull request's checks made in MotherDuck, so its cleanup deletes exactly those.
create table pull_request_flights (
    project_id     bigint not null references projects on delete cascade,
    pr_number      integer not null,
    environment_id bigint not null references environments on delete cascade,
    name           text not null,
    flight_id      uuid not null,
    created_at     timestamptz not null default now(),
    primary key (environment_id, pr_number, name)
);
