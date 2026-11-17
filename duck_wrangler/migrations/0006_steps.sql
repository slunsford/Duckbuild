-- Jobs run steps: dbt commands typed in full, run in order.

alter table jobs add column steps text[] not null default '{}';
update jobs set steps = array[concat_ws(' ',
    command::text,
    '--select ' || select_spec,
    '--exclude ' || exclude_spec,
    case when full_refresh then '--full-refresh' end)];
alter table jobs
    drop column command,
    drop column select_spec,
    drop column exclude_spec,
    drop column full_refresh,
    add constraint jobs_have_steps check (cardinality(steps) between 1 and 20);

create type step_status as enum ('pending', 'running', 'success', 'failed', 'error', 'skipped', 'cancelled');

-- A run's steps, fixed when it's queued so editing the job doesn't change a run in flight.
create table run_steps (
    run_id      bigint not null references runs on delete cascade,
    position    smallint not null,
    -- The arguments after `dbt`, without the ones the worker adds.
    args        text[] not null,
    status      step_status not null default 'pending',
    exit_code   integer,
    started_at  timestamptz,
    finished_at timestamptz,
    primary key (run_id, position)
);

insert into run_steps (run_id, position, args, status, exit_code, started_at, finished_at)
select id, 1, array_prepend(command::text, args),
       case status when 'queued' then 'pending' else status::text end::step_status,
       exit_code, started_at, finished_at
from runs;

alter table runs drop column command, drop column args;
drop type dbt_command;

-- The same node can appear in several steps, e.g. seed then build.
alter table run_nodes add column step smallint not null default 1;
alter table run_nodes drop constraint run_nodes_pkey, add primary key (run_id, step, unique_id);
