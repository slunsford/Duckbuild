-- A target can read several source databases, each attached under the name dbt sources use. They take the place of
-- the databases and shares a local environment attached to every target.
create table environment_target_sources (
    id            bigint generated always as identity primary key,
    target_id     bigint not null references environment_targets on delete cascade,
    position      integer not null,
    reads         text not null check (reads in ('flights', 'database', 'file')),
    -- Null follows the project's only flights environment.
    reads_from_id bigint references environments on delete set null check (reads_from_id is null or reads = 'flights'),
    -- The database, share or file, and its alias. A flights environment names its own.
    source        text check ((source is null) = (reads = 'flights')),
    alias         text check (alias ~ '^[a-z_][a-z0-9_]{0,62}$') check ((alias is null) = (reads = 'flights')),
    unique (target_id, alias)
);

insert into environment_target_sources (target_id, position, reads, reads_from_id, source, alias)
select t.id, 0, t.reads, t.reads_from_id, t.source,
       case when t.source is not null then coalesce(
           e.source_name,
           (select min(f.source_name) from environments f where f.project_id = e.project_id and f.kind = 'flights'),
           'raw'
       ) end
from environment_targets t join environments e on e.id = t.environment_id
where t.reads <> 'none';

insert into environment_target_sources (target_id, position, reads, source, alias)
select t.id, row_number() over (partition by t.id order by a.alias), 'database', a.source, a.alias
from environment_targets t join environment_attachments a on a.environment_id = t.environment_id
on conflict do nothing;

delete from environment_attachments a using environments e where e.id = a.environment_id and e.kind = 'local';
update environments set source_name = null where kind = 'local';
alter table environment_targets drop column reads, drop column reads_from_id, drop column source;
