-- Times when a flight's Duck Wrangler schedules must not start it, as job_blackouts are for jobs. MotherDuck's
-- own cron doesn't know about them.
create table flight_blackouts (
    id         bigint generated always as identity primary key,
    flight_id  bigint not null references flights on delete cascade,
    timezone   text not null default 'UTC',
    days       day_set not null default 'every_day',
    -- Local times; a window whose end is before its start runs past midnight.
    starts_at  time not null,
    ends_at    time not null,
    check (starts_at <> ends_at)
);
