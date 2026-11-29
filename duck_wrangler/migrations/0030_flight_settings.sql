-- The rest of a flights environment's settings: config its flights get here, schedules kept in Duck Wrangler, and
-- alerts when a deploy fails.

-- Config every flight in a flights environment gets, over what the repository sets, so the same flight can write
-- to ingest_dev in one environment and ingest in another. Not for secrets: those are MotherDuck flight secrets.
create table environment_flight_config (
    environment_id bigint not null references environments on delete cascade,
    name           text not null check (name ~ '^[A-Za-z_][A-Za-z0-9_]{0,99}$'),
    value          text not null check (length(value) <= 4000),
    primary key (environment_id, name)
);
-- The environment's config names a flight was last deployed with, so taking them all away removes them from
-- the flight too, instead of leaving the last values in MotherDuck.
alter table flights add column override_keys text[] not null default '{}';

-- A flight's schedules, on Duck Wrangler's clock: cron in a time zone, which MotherDuck's UTC-only cron can't do.
create table flight_schedules (
    id            bigint generated always as identity primary key,
    flight_id     bigint not null references flights on delete cascade,
    cron          text not null,
    timezone      text not null default 'UTC',
    enabled       boolean not null default true,
    next_run_at   timestamptz,
    last_fired_at timestamptz,
    created_at    timestamptz not null default now()
);
create index flight_schedules_due on flight_schedules (next_run_at) where enabled;

-- How a run Duck Wrangler started came about: by hand, or on one of its schedules. Null for runs MotherDuck
-- started, whose is_scheduled says whether its own cron did.
alter table flight_runs
    add column trigger text check (trigger in ('manual', 'schedule')),
    add column schedule_id bigint references flight_schedules on delete set null;
update flight_runs set trigger = 'manual' where requested_by is not null;

-- Deploys follow the same state-change rule as jobs: mail when they start failing and when they recover.
alter table environments
    add column deploy_alert_state alert_state not null default 'ok',
    add column deploy_failing_since_run_id bigint references runs on delete set null;
