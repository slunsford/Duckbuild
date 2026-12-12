-- One kind of deployed environment. Flights, guides and dives environments become ordinary ones, and deploying flights
-- and publishing guides and dives become steps of their jobs, beside dbt's. Flight runs outlive the flight and the
-- environment they ran in.

-- Directories are the project's: every environment deploys from the same ones. Two environments of a project that
-- disagree can't both be right, so a person has to say which.
do $$
declare
    clash text;
begin
    select string_agg(format('%s in %s (%s)', d.what, p.name, d.named), '; ') into clash
    from (
        select project_id, 'flights directories' as what, string_agg(name || ': ' || flights_dir, ', ' order by name) as named
        from environments where kind = 'flights' group by project_id having count(distinct flights_dir) > 1
        union all
        select project_id, 'guides directories', string_agg(name || ': ' || guides_dir, ', ' order by name)
        from environments where kind = 'guides' group by project_id having count(distinct guides_dir) > 1
        union all
        select project_id, 'dives directories', string_agg(name || ': ' || dives_dir, ', ' order by name)
        from environments where kind = 'dives' group by project_id having count(distinct dives_dir) > 1
    ) d join projects p on p.id = d.project_id;
    if clash is not null then
        raise exception 'A project now has one directory for flights, one for guides and one for dives, but its environments have different %. Give them the same directory on the version you came from, then update again.', clash;
    end if;
end $$;

alter table projects
    add column flights_dir text not null default 'flights'
        check (flights_dir !~ '(^/|\.\.)' and length(flights_dir) between 1 and 200),
    add column guides_dir text not null default 'guides'
        check (guides_dir !~ '(^/|\.\.)' and length(guides_dir) between 1 and 200),
    add column dives_dir text not null default 'dives'
        check (dives_dir !~ '(^/|\.\.)' and length(dives_dir) between 1 and 200);
update projects p set flights_dir = e.flights_dir from environments e where e.project_id = p.id and e.kind = 'flights';
update projects p set guides_dir = e.guides_dir from environments e where e.project_id = p.id and e.kind = 'guides';
update projects p set dives_dir = e.dives_dir from environments e where e.project_id = p.id and e.kind = 'dives';

-- A job's steps, each a record with its kind: a dbt command, or work on the environment's flights, guides or dives.
alter table jobs drop constraint jobs_have_steps;
alter table jobs rename column steps to commands;
alter table jobs add column steps jsonb;
update jobs j set steps = (
    select jsonb_agg(jsonb_build_object('kind', 'dbt', 'command', c.command) order by c.position)
    from unnest(j.commands) with ordinality c (command, position)
);
alter table jobs
    drop column commands,
    alter column steps set not null,
    add constraint jobs_have_steps check (jsonb_typeof(steps) = 'array' and jsonb_array_length(steps) between 1 and 20);
alter table run_steps
    add column kind text not null default 'dbt'
        check (kind in ('dbt', 'deploy_flights', 'publish_guides', 'publish_dives')),
    -- Only a dbt step has arguments.
    add constraint run_steps_args check ((kind = 'dbt') = (cardinality(args) > 0));

-- Each flights, guides and dives environment gets the job that does what it did by itself, starting when what the
-- environment follows moves, with the alert state its deploys or publishes had.
insert into jobs (environment_id, name, steps, on_merges_and_releases, alert_state, failing_since_run_id)
select id,
    case kind when 'flights' then 'Deploy Flights' when 'guides' then 'Publish Guides' else 'Publish Dives' end,
    jsonb_build_array(jsonb_build_object('kind',
        case kind when 'flights' then 'deploy_flights' when 'guides' then 'publish_guides' else 'publish_dives' end)),
    true, deploy_alert_state, deploy_failing_since_run_id
from environments where kind in ('flights', 'guides', 'dives');

-- Their past deploys and publishes become that job's runs, with the same numbers and logs.
insert into run_steps (run_id, position, kind, args, status, exit_code, started_at, finished_at)
select id, 1,
    case kind when 'deploy' then 'deploy_flights' when 'publish' then 'publish_guides' else 'publish_dives' end, '{}',
    case status when 'queued' then 'pending' when 'blocked' then 'error' else status::text end::step_status,
    exit_code, started_at, finished_at
from runs where kind in ('deploy', 'publish', 'dives_publish');
update runs r set job_id = j.id
from jobs j join environments e on e.id = j.environment_id
where r.environment_id = e.id and r.kind in ('deploy', 'publish', 'dives_publish')
    and e.kind in ('flights', 'guides', 'dives');

-- When a run that builds what landed took in what had, which is where the job's next one carries on from.
alter table runs add column landed_until timestamptz;
update runs set landed_until = started_at where landed_scope is not null;

-- A run is a job's (or a custom run of its own steps), a pull request's check, or a data diff being saved. Runs are
-- copied to run history again, since what they're called there changed.
alter table runs drop constraint runs_kind_check, alter column kind set default 'job';
update runs set kind = 'job' where kind in ('dbt', 'deploy', 'publish', 'dives_publish');
alter table runs add constraint runs_kind_check
    check (kind in ('job', 'diff_save', 'guides_check', 'flights_check', 'dives_check'));
update runs set history_copied_to = null where history_copied_to is not null;

-- Environments: deployed or local. A deployed one builds into its target database, has flights that write to its raw
-- database, or both. One with neither only publishes guides or dives.
alter table environments
    drop constraint environments_kind_check,
    drop constraint environments_dbt_target,
    drop constraint environments_source_name,
    drop constraint environments_connection,
    drop constraint environments_production_dbt,
    drop constraint environments_target_database,
    add column raw_database text;
update environments set raw_database = target_database, target_database = null where kind = 'flights';
update environments set kind = 'deployed' where kind <> 'local';
alter table environments
    alter column kind set default 'deployed',
    add constraint environments_kind_check check (kind in ('deployed', 'local')),
    add constraint environments_connection check ((kind = 'local') = (connection_id is null)),
    add constraint environments_production_deployed check (not production or kind = 'deployed'),
    add constraint environments_local_databases check (kind = 'deployed' or num_nonnulls(target_database, raw_database) = 0),
    add constraint environments_dbt_target check (target_database is null or dbt_target is not null),
    add constraint environments_source_name check ((raw_database is null) = (source_name is null)),
    add constraint environments_two_databases check (lower(raw_database) <> lower(target_database)),
    drop column flights_dir,
    drop column guides_dir,
    drop column dives_dir,
    drop column deploy_alert_state,
    drop column deploy_failing_since_run_id;

-- Deleting a guide or dive that has left the repository is maintenance, not a publish.
alter table tasks
    drop constraint tasks_kind_check,
    add constraint tasks_kind_check check (kind in ('docs', 'cleanup', 'removal'));

-- A flight run keeps what it was a run of, so it outlives its flight and its environment. A flight that moves to
-- another account is a new flight there, so its runs' numbers start again.
alter table flight_runs
    add column project_id bigint references projects on delete cascade,
    add column flight_name text,
    add column environment_name text,
    add column environment_slug text,
    -- The flight it ran as in MotherDuck.
    add column motherduck_flight_id uuid,
    alter column flight_id drop not null,
    drop constraint flight_runs_flight_id_fkey,
    add constraint flight_runs_flight_id_fkey foreign key (flight_id) references flights on delete set null,
    drop constraint flight_runs_flight_id_run_number_key;
update flight_runs r
set project_id = e.project_id, flight_name = f.name, environment_name = e.name, environment_slug = e.slug,
    motherduck_flight_id = f.flight_id
from flights f join environments e on e.id = f.environment_id where f.id = r.flight_id;
alter table flight_runs
    alter column project_id set not null,
    alter column flight_name set not null,
    alter column environment_name set not null,
    alter column environment_slug set not null,
    add constraint flight_runs_number unique (flight_id, motherduck_flight_id, run_number);
create index flight_runs_project on flight_runs (project_id, id desc);

create function flight_run_of() returns trigger language plpgsql as $$
begin
    select coalesce(new.project_id, e.project_id), coalesce(new.flight_name, f.name),
        coalesce(new.environment_name, e.name), coalesce(new.environment_slug, e.slug),
        coalesce(new.motherduck_flight_id, f.flight_id)
    into new.project_id, new.flight_name, new.environment_name, new.environment_slug, new.motherduck_flight_id
    from flights f join environments e on e.id = f.environment_id where f.id = new.flight_id;
    return new;
end $$;
create trigger flight_run_of before insert on flight_runs
    for each row when (new.flight_id is not null) execute function flight_run_of();

-- A flight that moves to another environment has no MotherDuck flight until it's deployed there. Runs created before
-- `raw_since` loaded the raw database it had before, so they say nothing about the one it has now.
alter table flights
    alter column flight_id drop not null,
    add column raw_since timestamptz;

-- Each move of a flight, marked among its runs.
create table flight_moves (
    id               bigint generated always as identity primary key,
    flight_id        bigint not null references flights on delete cascade,
    from_environment text not null,
    to_environment   text not null,
    moved_by         bigint references users on delete set null,
    moved_at         timestamptz not null default now()
);
create index flight_moves_flight on flight_moves (flight_id, moved_at);

-- The flights a move left in the account they were deployed to, until a person deletes them. They're the
-- connection's, not an environment's, so they're still here once the environment has gone.
create table left_behind_flights (
    id                  bigint generated always as identity primary key,
    project_id          bigint not null references projects on delete cascade,
    connection_id       bigint not null references connections on delete cascade,
    name                text not null,
    flight_id           uuid not null,
    environment_name    text not null,
    environment_slug    text not null,
    -- The flight as it goes on, which takes in the runs still to be read here.
    moved_flight_id     bigint references flights on delete set null,
    moved_at            timestamptz not null default now(),
    -- As on flights: how far reading its older runs has got, or null once Duckbuild has them all.
    older_runs_offset   integer default 0,
    -- Set once its schedule in MotherDuck is cleared, so it and the flight that moved never both run on one.
    unscheduled_at      timestamptz,
    delete_requested_by bigint references users on delete set null,
    delete_error        text,
    unique (connection_id, flight_id)
);
