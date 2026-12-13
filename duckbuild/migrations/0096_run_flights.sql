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
-- raw database, and an environment whose flights were checked gets a CI job if it has none. Only one that follows a
-- branch does: that's what pull requests merge into, and a release's environment isn't where they're tried.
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
where e.raw_database is not null and e.flight_database_key is not null and e.ref_kind = 'branch'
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

-- Local development is a project's setting rather than an environment: its targets, the MotherDuck users and roles its
-- developers have, and their threads. A project with several local environments keeps all their targets, the first
-- one's default and threads, and a number on a name two of them used.
alter table projects
    add column local_threads integer not null default 4 check (local_threads between 1 and 64),
    add column local_updated_at timestamptz not null default now();

create temp table local_environments on commit drop as
select id, project_id, profile_name, threads, updated_at, row_number() over (partition by project_id order by id) as place
from environments where kind = 'local';

update projects p set
    local_threads = l.threads,
    local_updated_at = (select max(updated_at) from local_environments where project_id = p.id),
    -- The name a run read from dbt_project.yml wins over one set by hand, as it did there.
    dbt_profile = coalesce(p.dbt_profile, l.profile_name)
from local_environments l where l.project_id = p.id and l.place = 1;

create table local_targets (
    id          bigint generated always as identity primary key,
    project_id  bigint not null references projects on delete cascade,
    position    integer not null,
    name        text not null check (name ~ '^[a-z][a-z0-9_-]{0,39}$'),
    builds_into text not null check (builds_into in ('motherduck', 'file')),
    database    text not null,
    schema      text,
    is_default  boolean not null default false,
    unique (project_id, name)
);
create unique index local_targets_default on local_targets (project_id) where is_default;

create temp table moved_targets on commit drop as
select
    t.id as old_id, l.project_id, t.builds_into, t.database, t.schema,
    row_number() over (partition by l.project_id order by l.place, t.position) - 1 as position,
    t.is_default and l.place = 1 as is_default,
    case when row_number() over same > 1 then left(t.name, 36) || '_' || row_number() over same else t.name end as name
from environment_targets t join local_environments l on l.id = t.environment_id
window same as (partition by l.project_id, t.name order by l.place, t.position);

insert into local_targets (project_id, position, name, builds_into, database, schema, is_default)
select project_id, position, name, builds_into, database, schema, is_default from moved_targets order by old_id;

-- What each target reads, in order: another environment's raw data, run history, a MotherDuck database or share, or a file.
create table local_target_sources (
    id            bigint generated always as identity primary key,
    target_id     bigint not null references local_targets on delete cascade,
    position      integer not null,
    reads         text not null check (reads in ('flights', 'history', 'database', 'file')),
    reads_from_id bigint references environments on delete cascade,
    source        text,
    alias         text check (alias ~ '^[a-z_][a-z0-9_]{0,62}$'),
    unique (target_id, alias),
    check ((reads_from_id is not null) = (reads = 'flights')),
    check ((source is null) = (reads in ('flights', 'history'))),
    check ((alias is null) = (reads in ('flights', 'history')))
);
insert into local_target_sources (target_id, position, reads, reads_from_id, source, alias)
select t.id, s.position, s.reads, s.reads_from_id, s.source, s.alias
from environment_target_sources s
join moved_targets m on m.old_id = s.target_id
join local_targets t on t.project_id = m.project_id and t.name = m.name
order by s.id;

create table local_developers (
    id           bigint generated always as identity primary key,
    project_id   bigint not null references projects on delete cascade,
    grantee_type text not null check (grantee_type in ('user', 'role')),
    grantee      text not null,
    unique (project_id, grantee_type, grantee)
);
insert into local_developers (project_id, grantee_type, grantee)
select distinct l.project_id, d.grantee_type, d.grantee
from environment_developers d join local_environments l on l.id = d.environment_id;

-- A request to create a person's own databases is for a project's targets.
alter table motherduck_token_requests add column project_id bigint references projects on delete cascade;
update motherduck_token_requests r set project_id = e.project_id from environments e where e.id = r.environment_id;
alter table motherduck_token_requests drop column environment_id;

drop table environment_target_sources, environment_targets, environment_developers;
delete from environments where kind = 'local';

-- Every environment left is one Duckbuild runs jobs in.
alter table environments
    drop column kind,
    drop column profile_name,
    drop column threads,
    alter column connection_id set not null;
