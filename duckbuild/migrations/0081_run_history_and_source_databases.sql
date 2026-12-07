-- Run history is copied as one of the project's environments, which owns the duckbuild database there and can share
-- it, and flight runs are copied too. A dbt environment reads one list of source databases, like a local
-- environment's targets: flights environments, each named, its project's run history, and other databases and shares.

-- Run history: an environment, not a bare connection. An existing choice goes to the project's environment that
-- runs as that connection, production first.
alter table projects add column history_environment_id bigint references environments on delete set null;
update projects p set history_environment_id = (
    select e.id from environments e
    where e.project_id = p.id and e.connection_id = p.history_connection_id and e.kind in ('dbt', 'flights')
    order by e.production desc, e.kind = 'dbt' desc, e.id limit 1
) where p.history_connection_id is not null;
alter table projects drop column history_connection_id;

-- Finished flight runs are copied as well: which connection's copy each is in.
alter table flight_runs add column history_copied_to bigint;
create index flight_runs_history_waiting on flight_runs (flight_id)
    where ended_at is not null and history_copied_to is null;

-- The share of duckbuild Duckbuild keeps for readers in other accounts and developers.
alter table environment_shares add column for_history boolean not null default false;

-- A dbt environment's source databases. A flights row names its environment, and goes when that does.
create table environment_sources (
    id             bigint generated always as identity primary key,
    environment_id bigint not null references environments on delete cascade,
    position       integer not null,
    reads          text not null check (reads in ('flights', 'history', 'database')),
    reads_from_id  bigint references environments on delete cascade,
    -- The database or share, and its alias. A flights environment names its own, and run history is duckbuild.
    source         text check ((source is null) = (reads in ('flights', 'history'))),
    alias          text check (alias ~ '^[a-z_][a-z0-9_]{0,62}$'),
    check ((reads_from_id is not null) = (reads = 'flights')),
    check ((alias is null) = (reads in ('flights', 'history'))),
    unique (environment_id, alias)
);
create index environment_sources_reads_from on environment_sources (reads_from_id) where reads_from_id is not null;

-- What a dbt environment read: its raw data, named or its project's only flights environment, then what it
-- attached by hand.
insert into environment_sources (environment_id, position, reads, reads_from_id)
select e.id, 0, 'flights', coalesce(e.reads_from_id, (
    select f.id from environments f where f.project_id = e.project_id and f.kind = 'flights'
    and (select count(*) from environments x where x.project_id = e.project_id and x.kind = 'flights') = 1
))
from environments e where e.kind = 'dbt' and not e.reads_nothing
and coalesce(e.reads_from_id, (
    select f.id from environments f where f.project_id = e.project_id and f.kind = 'flights'
    and (select count(*) from environments x where x.project_id = e.project_id and x.kind = 'flights') = 1
)) is not null;

insert into environment_sources (environment_id, position, reads, source, alias)
select a.environment_id, row_number() over (partition by a.environment_id order by a.alias), 'database', a.source, a.alias
from environment_attachments a join environments e on e.id = a.environment_id where e.kind = 'dbt';

drop table environment_attachments;
alter table environments drop column reads_from_id, drop column reads_nothing;

-- A local environment's targets can read run history too, and their flights rows name their environment: one that
-- followed the project's only flights environment takes it, and one that followed none read nothing, so it goes.
update environment_target_sources s set reads_from_id = (
    select f.id from environment_targets t join environments e on e.id = t.environment_id
    join environments f on f.project_id = e.project_id and f.kind = 'flights'
    where t.id = s.target_id
    and (select count(*) from environments x where x.project_id = e.project_id and x.kind = 'flights') = 1
) where s.reads = 'flights' and s.reads_from_id is null;
delete from environment_target_sources where reads = 'flights' and reads_from_id is null;

alter table environment_target_sources
    drop constraint environment_target_sources_reads_check,
    drop constraint environment_target_sources_check,
    drop constraint environment_target_sources_check1,
    drop constraint environment_target_sources_check2,
    drop constraint environment_target_sources_reads_from_id_fkey,
    add constraint environment_target_sources_reads_check check (reads in ('flights', 'history', 'database', 'file')),
    add constraint environment_target_sources_reads_from_check check ((reads_from_id is not null) = (reads = 'flights')),
    add constraint environment_target_sources_source_check check ((source is null) = (reads in ('flights', 'history'))),
    add constraint environment_target_sources_alias_null_check check ((alias is null) = (reads in ('flights', 'history'))),
    add constraint environment_target_sources_reads_from_id_fkey
        foreign key (reads_from_id) references environments on delete cascade;
