-- A local environment describes how developers build on their own machines, and Duck Wrangler generates their
-- profiles.yml from it. It has no connection, token or jobs and is never run: each developer connects with their
-- own MotherDuck token. Reconcile reads nothing for it, but grants the raw-data share it reads to its developers.

alter table environments
    drop constraint environments_kind_check,
    add constraint environments_kind_check check (kind in ('dbt', 'flights', 'local')),
    alter column connection_id drop not null,
    add constraint environments_connection check ((kind = 'local') = (connection_id is null)),
    drop constraint environments_dbt_target,
    add constraint environments_dbt_target check (kind <> 'dbt' or dbt_target is not null),
    drop constraint environments_source_name,
    add constraint environments_source_name check (kind <> 'flights' or source_name is not null),
    add column threads integer not null default 4 check (threads between 1 and 64),
    -- The two outputs a local environment's profile has, each optional: one building into the database in the
    -- developer's MotherDuck account, one into a DuckDB file of the same name on their machine.
    add column md_target text check (md_target ~ '^[a-z][a-z0-9_-]{0,39}$'),
    add column file_target text check (file_target ~ '^[a-z][a-z0-9_-]{0,39}$'),
    -- Which of them the profile's `target:` names.
    add column default_target text check (default_target in ('md', 'file')),
    add constraint environments_local_targets check (
        kind <> 'local' or (
            (md_target is not null or file_target is not null)
            and md_target is distinct from file_target
            and (default_target = 'md' and md_target is not null or default_target = 'file' and file_target is not null)
        )
    );

-- The MotherDuck users and roles a local environment's developers have. Reconcile grants them the raw-data share
-- of the flights environment the local environment reads.
create table environment_developers (
    id             bigint generated always as identity primary key,
    environment_id bigint not null references environments on delete cascade,
    grantee_type   text not null check (grantee_type in ('user', 'role')),
    grantee        text not null,
    unique (environment_id, grantee_type, grantee)
);

-- A share's URL, md:_share/<name>/<id>, as reconcile last read it from the owning account. A developer's profile
-- attaches a share by its URL, since their own account hasn't attached it.
alter table environment_shares add column url text;

-- The profile name dbt_project.yml gives, recorded whenever the worker reads the project, so a downloaded
-- profile is named to match.
alter table projects
    add column dbt_profile text,
    add column dbt_profile_read_at timestamptz;
