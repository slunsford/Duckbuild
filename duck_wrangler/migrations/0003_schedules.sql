create type day_set as enum ('every_day', 'weekdays', 'weekends');

-- A job can have several schedules, e.g. hourly on weekdays and once a day at weekends.
create table job_schedules (
    id           bigint generated always as identity primary key,
    job_id       bigint not null references jobs on delete cascade,
    cron         text not null,
    timezone     text not null default 'UTC',
    days         day_set not null default 'every_day',
    enabled      boolean not null default true,
    next_run_at  timestamptz,
    last_fired_at timestamptz,
    created_at   timestamptz not null default now()
);
create index job_schedules_due on job_schedules (next_run_at) where enabled;

-- Times when a job's schedules must not start it, e.g. while a source system is down for maintenance.
create table job_blackouts (
    id         bigint generated always as identity primary key,
    job_id     bigint not null references jobs on delete cascade,
    timezone   text not null default 'UTC',
    days       day_set not null default 'every_day',
    -- Local times; a window whose end is before its start runs past midnight.
    starts_at  time not null,
    ends_at    time not null,
    check (starts_at <> ends_at)
);

-- Every trigger, and every skipped trigger with its reason.
create table trigger_log (
    id          bigint generated always as identity primary key,
    at          timestamptz not null default now(),
    job_id      bigint references jobs on delete cascade,
    schedule_id bigint references job_schedules on delete set null,
    kind        text not null,
    -- When it was due, which can be earlier than `at` after downtime.
    due_at      timestamptz,
    outcome     text not null check (outcome in ('queued', 'skipped')),
    reason      text,
    run_id      bigint references runs on delete set null
);
create index trigger_log_job on trigger_log (job_id, id desc);
