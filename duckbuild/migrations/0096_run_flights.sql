-- Running flights is a job's step. A run holds only what its current step writes, so flights can take their time while
-- other runs build. Duckbuild's scheduler starts only jobs: a flight it ran on a schedule of its own gets a job.

alter table run_steps
    drop constraint run_steps_kind_check,
    drop constraint run_steps_args,
    add constraint run_steps_kind_check
        check (kind in ('dbt', 'deploy_flights', 'run_flights', 'publish_guides', 'publish_dives')),
    add constraint run_steps_args check (
        case kind when 'dbt' then cardinality(args) > 0 when 'run_flights' then true else cardinality(args) = 0 end
    );

-- The flight runs a run's steps waited for: those it started, and those already going when it got there.
create table run_flight_runs (
    run_id bigint not null references runs (id) on delete cascade,
    flight_run_id bigint not null references flight_runs (id) on delete cascade,
    primary key (run_id, flight_run_id)
);
create index run_flight_runs_flight_run on run_flight_runs (flight_run_id);
insert into run_flight_runs (run_id, flight_run_id)
select deploy_run_id, id from flight_runs where deploy_run_id is not null;

-- The run that started a flight run.
alter table flight_runs rename column deploy_run_id to job_run_id;
alter table flight_runs rename constraint flight_runs_deploy_run_id_fkey to flight_runs_job_run_id_fkey;
alter index flight_runs_deploy_run rename to flight_runs_job_run;
alter table flight_runs drop constraint flight_runs_trigger_check;
update flight_runs set trigger = 'job' where trigger = 'deploy';
-- 'schedule' is a run Duckbuild's scheduler started when flights had schedules there.
alter table flight_runs add constraint flight_runs_trigger_check check (trigger in ('manual', 'schedule', 'job'));

alter table flights
    -- The version its code, requirements or config last changed in. A flight with no successful run since is changed.
    add column code_version integer,
    add column run_on_deploy boolean not null default true;

-- Who writes what. Each environment has a queue for its target database, and for deploying flights, publishing guides
-- and publishing dives: a run or a task takes its place in one and holds it while it writes.
drop index runs_one_running_per_environment;
create table queue_places (
    id bigint generated always as identity primary key,
    environment_id bigint not null references environments (id) on delete cascade,
    queue text not null check (queue in ('build', 'deploy', 'guides', 'dives')),
    run_id bigint references runs (id) on delete cascade,
    task_id bigint references tasks (id) on delete cascade,
    holding boolean not null default false,
    since timestamptz not null default now(),
    check (num_nonnulls(run_id, task_id) = 1)
);
create unique index queue_places_one_holder on queue_places (environment_id, queue) where holding;
create index queue_places_run on queue_places (run_id);
create index queue_places_task on queue_places (task_id);

-- When a run read what its environment follows, so one that waited on flights can tell a newer commit has been built.
alter table runs add column checked_out_at timestamptz;

-- A job that deploys flights ran the ones that changed as part of the deploy. Now that's a step of its own.
update jobs j set steps = (
    select jsonb_agg(s.step order by s.position, s.part) from (
        select e.step, e.position, 0 as part from jsonb_array_elements(j.steps) with ordinality as e (step, position)
        union all
        select '{"kind": "run_flights", "which": "changed"}'::jsonb, e.position, 1
        from jsonb_array_elements(j.steps) with ordinality as e (step, position)
        where e.step ->> 'kind' = 'deploy_flights'
    ) s
)
where jsonb_array_length(j.steps) < 20 and j.steps @> '[{"kind": "deploy_flights"}]';

-- A job for each flight Duckbuild's scheduler started, with the flight's schedules, in their time zones, and its
-- blackout windows.
create temporary table new_jobs on commit drop as
select f.id as flight_id, f.environment_id, f.name as flight_name,
    'Run ' || f.name || case when exists (
        select 1 from jobs j where j.environment_id = f.environment_id and j.name = 'Run ' || f.name
    ) then ' (Flight)' else '' end as job_name
from flights f
where exists (select 1 from flight_schedules s where s.flight_id = f.id and not s.in_motherduck);

insert into jobs (environment_id, name, steps)
select environment_id, job_name,
    jsonb_build_array(
        jsonb_build_object('kind', 'run_flights', 'which', 'chosen', 'flights', jsonb_build_array(flight_name))
    )
from new_jobs order by environment_id, flight_name;

insert into job_schedules (job_id, cron, timezone, enabled, next_run_at, last_fired_at, created_at)
select j.id, s.cron, s.timezone, s.enabled, s.next_run_at, s.last_fired_at, s.created_at
from new_jobs n
join jobs j on j.environment_id = n.environment_id and j.name = n.job_name
join flight_schedules s on s.flight_id = n.flight_id and not s.in_motherduck
order by s.id;

insert into job_blackouts (job_id, timezone, days, starts_at, ends_at)
select j.id, b.timezone, b.days, b.starts_at, b.ends_at
from new_jobs n
join jobs j on j.environment_id = n.environment_id and j.name = n.job_name
join flight_blackouts b on b.flight_id = n.flight_id
order by b.id;

-- What's left is the flight's own schedule: its cron in MotherDuck, one to a flight and in UTC.
drop table flight_blackouts;
alter table flight_runs drop column schedule_id;
delete from flight_schedules where not in_motherduck;
alter table flight_schedules
    drop column in_motherduck,
    drop column timezone,
    drop column from_cron,
    drop column from_timezone,
    drop column next_run_at,
    drop column last_fired_at,
    add constraint flight_schedules_flight unique (flight_id);

-- A pull request's flights run in its CI job's Run Flights step, and the build after it reads what they loaded: the
-- clone of the raw database the run's dbt steps read in its place, and the run whose flights loaded a clone, while
-- nothing has replaced it.
alter table runs add column raw_clone text;
alter table pull_request_databases add column flights_run_id bigint references runs on delete set null;

-- The flights check now only says what a deploy would change.
update runs set database_override = null where kind = 'flights_check' and status = 'queued';

-- So that a pull request's flights still run: CI jobs run them first, where the environment can keep them out of its
-- raw database, and an environment whose flights were checked gets a CI job if it has none.
update jobs j set steps = '[{"kind": "run_flights", "which": "changed"}]'::jsonb || j.steps
from environments e
where e.id = j.environment_id and j.on_pull_request and e.raw_database is not null and e.flight_database_key is not null;

insert into jobs (environment_id, name, steps, on_pull_request)
select
    e.id,
    'CI Job' || case when exists (select 1 from jobs x where x.environment_id = e.id and x.name = 'CI Job') then ' (Flights)' else '' end,
    '[{"kind": "run_flights", "which": "changed"}]'::jsonb,
    true
from environments e
where e.raw_database is not null and e.flight_database_key is not null
    and not exists (select 1 from jobs j where j.environment_id = e.id and j.on_pull_request)
    and exists (
        select 1 from jobs j where j.environment_id = e.id and j.enabled and j.on_merges_and_releases
            and j.steps @> '[{"kind": "deploy_flights"}]'
    );

-- A data diff also compares the raw tables they loaded, and a view the pull request built is compared by a copy of it,
-- since anywhere else it reads the environment's raw database.
alter table data_diff_models
    add column raw boolean not null default false,
    add column head_read text;
