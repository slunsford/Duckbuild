-- Maintenance tasks: the work Duckbuild does for itself, apart from the runs of jobs. A docs refresh parses an
-- environment's project so its docs match the commit it follows; a cleanup drops what a closed pull request's runs
-- made. They're numbered on their own, so they never use up run numbers.
create table tasks (
    id                bigint generated always as identity primary key,
    environment_id    bigint not null references environments on delete cascade,
    project_id        bigint not null references projects on delete cascade,
    kind              text not null check (kind in ('docs', 'cleanup')),
    status            run_status not null default 'queued',
    -- What started it: git (a push), manual (a person) or ci (a pull request closing).
    trigger           text not null,
    triggered_by      bigint references users on delete set null,
    -- A cleanup's pull request, and the schemas (by prefix) or the database its runs built into.
    pr_number         integer,
    schema_override   text,
    database_override text,
    git_ref           text,
    git_sha           text,
    dbt_version       text,
    duckdb_version    text,
    worker            text,
    queued_at         timestamptz not null default now(),
    started_at        timestamptz,
    heartbeat_at      timestamptz,
    finished_at       timestamptz,
    exit_code         integer,
    error             text,
    cancel_requested  boolean not null default false,
    from_run_id       bigint,
    foreign key (project_id, pr_number) references pull_requests (project_id, number) on delete set null (pr_number)
);
create index tasks_queue on tasks (queued_at) where status = 'queued';
create index tasks_environment on tasks (environment_id, id desc);

create table task_logs (
    task_id bigint not null references tasks on delete cascade,
    seq     integer not null,
    at      timestamptz not null default now(),
    line    text not null,
    primary key (task_id, seq)
);

alter table docs_sites add column task_id bigint references tasks on delete set null;

-- Move the runs that were really tasks: pull request cleanups, and the jobless parses that refreshed docs.
insert into tasks (
    environment_id, project_id, kind, status, trigger, triggered_by, pr_number, schema_override, database_override,
    git_ref, git_sha, dbt_version, duckdb_version, worker, queued_at, started_at, heartbeat_at, finished_at,
    exit_code, error, cancel_requested, from_run_id
)
select r.environment_id, r.project_id, case when r.kind = 'cleanup' then 'cleanup' else 'docs' end, r.status,
    r.trigger, r.triggered_by, r.pr_number, r.schema_override, r.database_override, r.git_ref, r.git_sha,
    r.dbt_version, r.duckdb_version, r.worker, r.queued_at, r.started_at, r.heartbeat_at, r.finished_at,
    r.exit_code, r.error, r.cancel_requested, r.id
from runs r
where r.kind = 'cleanup'
   or (r.kind = 'dbt' and r.job_id is null and r.pr_number is null
       and exists (select 1 from run_steps s where s.run_id = r.id and s.args[1] = 'parse')
       and not exists (select 1 from run_steps s where s.run_id = r.id and s.args[1] not in ('parse', 'deps')))
order by r.id;

insert into task_logs (task_id, seq, at, line)
select t.id, l.seq, l.at, l.line from run_logs l join tasks t on t.from_run_id = l.run_id;

update docs_sites d set task_id = t.id, run_id = null from tasks t where t.from_run_id = d.run_id;

delete from runs r using tasks t where t.from_run_id = r.id;

alter table tasks drop column from_run_id;

alter table runs drop constraint runs_kind_check,
    add constraint runs_kind_check
        check (kind in ('dbt', 'deploy', 'diff_save', 'publish', 'guides_check', 'flights_check'));
