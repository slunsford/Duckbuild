-- The repository the instance builds from: the dbt project, flights/, guides/ and docs pages.
alter table instance
    add column repo_url text,
    -- Path of the dbt project inside the repository.
    add column dbt_project_dir text not null default '.';

create type dbt_command as enum ('build', 'run', 'test', 'seed', 'snapshot', 'parse');

create table jobs (
    id                   bigint generated always as identity primary key,
    environment_id       bigint not null references environments on delete cascade,
    name                 text not null,
    command              dbt_command not null default 'build',
    select_spec          text,
    exclude_spec         text,
    full_refresh         boolean not null default false,
    -- Pass --state and --defer using another environment's latest successful run, e.g. prod.
    defer_environment_id bigint references environments on delete set null,
    executor             text not null default 'local' check (executor in ('local', 'flight')),
    enabled              boolean not null default true,
    created_at           timestamptz not null default now(),
    updated_at           timestamptz not null default now(),
    unique (environment_id, name)
);

create type run_status as enum ('queued', 'running', 'success', 'failed', 'error', 'cancelled');

create table runs (
    id               bigint generated always as identity primary key,
    environment_id   bigint not null references environments on delete cascade,
    job_id           bigint references jobs on delete set null,
    status           run_status not null default 'queued',
    -- What started it: manual, schedule, git, flights, ci.
    trigger          text not null,
    triggered_by     bigint references users on delete set null,
    -- The dbt arguments after the command, resolved when the run was queued.
    command          dbt_command not null,
    args             text[] not null default '{}',
    defer_run_id     bigint references runs on delete set null,
    git_ref          text,
    git_sha          text,
    dbt_version      text,
    duckdb_version   text,
    worker           text,
    queued_at        timestamptz not null default now(),
    started_at       timestamptz,
    heartbeat_at     timestamptz,
    finished_at      timestamptz,
    exit_code        integer,
    error            text,
    cancel_requested boolean not null default false
);
create index runs_queue on runs (queued_at) where status = 'queued';
create index runs_environment on runs (environment_id, id desc);
-- One run at a time per environment: two jobs can never write the same database at once.
create unique index runs_one_running_per_environment on runs (environment_id) where status = 'running';

create table run_logs (
    run_id bigint not null references runs on delete cascade,
    seq    integer not null,
    at     timestamptz not null default now(),
    line   text not null,
    primary key (run_id, seq)
);

-- Per-node results from run_results.json.
create table run_nodes (
    run_id         bigint not null references runs on delete cascade,
    unique_id      text not null,
    resource_type  text not null,
    status         text not null,
    execution_time double precision,
    message        text,
    failures       integer,
    primary key (run_id, unique_id)
);

-- Each environment's latest successful run, whose artifacts feed --state and --defer.
create table environment_state (
    environment_id bigint primary key references environments on delete cascade,
    run_id         bigint not null references runs on delete cascade,
    git_sha        text,
    updated_at     timestamptz not null default now()
);
