-- Flights landing no longer starts a job. A scheduled job can instead build only the sources that flights loaded
-- since its last successful run, and, unless told not to, every source that doesn't come from a flights environment.

alter table jobs
    add column landed_only boolean not null default false,
    add column other_sources boolean not null default true;
update jobs set landed_only = true where on_flights_landed is not null;

alter table jobs drop constraint jobs_one_trigger;
alter table jobs add constraint jobs_one_trigger check (on_pull_request::int + on_merges_and_releases::int <= 1);
alter table jobs
    drop column on_flights_landed,
    drop column landed_wait_minutes,
    drop column landed_deadline_hours,
    drop column landed_window_minutes,
    drop column landed_all_flights;

-- When a successful flight run's new data was published to the share's readers. A job building what landed takes
-- in the runs published since its last successful run began.
alter table flight_runs add column landed_at timestamptz;
update flight_runs r set landed_at = l.landed_at
from (select flight_run_id, min(landed_at) as landed_at from flight_landings group by flight_run_id) l
where l.flight_run_id = r.id;

drop table flight_landings;
drop table job_flights;

-- Runs that flights landing started were scheduled runs in all but name.
update runs set trigger = 'schedule' where trigger = 'flights';
update trigger_log set kind = 'schedule' where kind = 'flights';

-- The sources a run built because they don't come from flights, as source_name.table, and two more ways it chose
-- what to build: no_last_run (everything, since there's no successful run to build since) and nothing_landed.
alter table runs add column other_sources text[];
alter table runs drop constraint runs_landed_scope_check;
alter table runs add constraint runs_landed_scope_check check (
    landed_scope in ('sources', 'unknown_tables', 'no_build', 'no_sources', 'no_rows', 'no_last_run', 'nothing_landed')
);
