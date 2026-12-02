-- A flight's schedule can be in MotherDuck, as the flight's own cron, instead of on Duckbuild's clock. Either way
-- the flight runs in MotherDuck; this is only which clock starts it.

-- At most one per flight, since MotherDuck holds one cron, and always in UTC, since that's all it reads.
-- from_cron and from_timezone are the schedule it was converted from, to give back if it moves to Duckbuild
-- again; an edit while it's in MotherDuck clears them.
alter table flight_schedules
    add column in_motherduck boolean not null default false,
    add column from_cron     text,
    add column from_timezone text,
    add constraint flight_schedules_motherduck_utc check (not in_motherduck or timezone = 'UTC');
create unique index flight_schedules_one_in_motherduck on flight_schedules (flight_id) where in_motherduck;

-- The cron MotherDuck and Duckbuild last agreed on for the flight, or null for none. The worker compares it with
-- what MotherDuck has now and what the schedules want, to tell a change made here from one made in MotherDuck.
-- Reset when the flight gets a new id, so a flight deployed again gets its cron back.
alter table flights add column motherduck_cron text;
