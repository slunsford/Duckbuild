-- A job starts one way: on its schedules, on pull requests, on merges and releases, or when flights land.
alter table jobs add constraint jobs_one_trigger check (
    on_pull_request::int + on_merges_and_releases::int + (on_flights_landed is not null)::int <= 1
);

-- A flights landed job with schedules runs once per scheduled time: after the landings in this many minutes
-- before it, or at the time itself with what has landed.
alter table jobs add column landed_window_minutes integer not null default 120
    check (landed_window_minutes between 0 and 1440);
