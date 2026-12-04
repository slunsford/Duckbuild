-- A local environment's profile has one output per target. Each builds into its own database and schema, and reads
-- its own source database: a flights environment's, another MotherDuck database or share, or a local file.
create table environment_targets (
    id             bigint generated always as identity primary key,
    environment_id bigint not null references environments on delete cascade,
    position       integer not null,
    name           text not null check (name ~ '^[a-z][a-z0-9_-]{0,39}$'),
    -- A database in the developer's MotherDuck account, or a DuckDB file of that name on their machine.
    builds_into    text not null check (builds_into in ('motherduck', 'file')),
    database       text not null,
    schema         text,
    is_default     boolean not null default false,
    reads          text not null default 'flights' check (reads in ('flights', 'database', 'file', 'none')),
    -- Null follows the project's only flights environment.
    reads_from_id  bigint references environments on delete set null check (reads_from_id is null or reads = 'flights'),
    -- The database, share or file it reads, when that isn't a flights environment's.
    source         text check ((source is not null) = (reads in ('database', 'file'))),
    unique (environment_id, name)
);
create unique index environment_targets_default on environment_targets (environment_id) where is_default;

insert into environment_targets
    (environment_id, position, name, builds_into, database, schema, is_default, reads, reads_from_id)
select e.id, t.position, t.name, t.builds_into, e.target_database, e.dbt_schema, e.default_target = t.key,
       case when e.reads_nothing then 'none' else 'flights' end,
       case when e.reads_nothing then null else e.reads_from_id end
from environments e
cross join lateral (values (0, 'md', e.md_target, 'motherduck'), (1, 'file', e.file_target, 'file'))
    as t (position, key, name, builds_into)
where e.kind = 'local' and t.name is not null;

alter table environments
    drop constraint environments_local_targets,
    drop column md_target,
    drop column file_target,
    drop column default_target,
    drop constraint environments_target_database;
update environments set target_database = null, dbt_schema = null, reads_from_id = null, reads_nothing = false
where kind = 'local';
alter table environments
    add constraint environments_target_database check ((kind in ('guides', 'local')) = (target_database is null));
