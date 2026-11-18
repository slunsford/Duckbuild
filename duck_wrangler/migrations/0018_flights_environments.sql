-- An environment either builds with dbt, or deploys and runs flights: a flights environment. A flights
-- environment owns the database its flights write to and a share of it that Duck Wrangler keeps. The dbt
-- environments that read from it get that share granted to their service account and attached under the name
-- their sources use.

alter table environments
    add column kind text not null default 'dbt' check (kind in ('dbt', 'flights')),
    alter column dbt_target drop not null,
    add constraint environments_dbt_target check (kind = 'flights' or dbt_target is not null),
    -- The name dbt sources use for a flights environment's database, as in `database: ingest`. The share is
    -- attached under it, so the same sources resolve whichever flights environment a dbt environment reads.
    add column source_name text check (source_name ~ '^[a-z_][a-z0-9_]{0,62}$'),
    add constraint environments_source_name check (kind = 'dbt' or source_name is not null),
    -- The flights environment a dbt environment reads from. Null follows the project's only flights environment;
    -- reads_nothing turns that off.
    add column reads_from_id bigint references environments on delete set null,
    add column reads_nothing boolean not null default false;

-- The share Duck Wrangler keeps of a flights environment's database. Its settings are its own to keep, and it's
-- granted to every dbt environment that reads from it, besides any people and roles granted by hand.
alter table environment_shares add column managed boolean not null default false;
