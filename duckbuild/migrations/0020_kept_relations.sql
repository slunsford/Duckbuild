-- Tables and views in an environment's database that its dbt project no longer builds, which a person chose to
-- keep: reconcile stops offering to drop them. Names are stored lowercased, as DuckDB compares them.
create table kept_relations (
    id             bigserial primary key,
    environment_id bigint not null references environments on delete cascade,
    database_name  text not null,
    schema_name    text not null,
    name           text not null,
    kept_by        bigint references users on delete set null,
    created_at     timestamptz not null default now(),
    unique (environment_id, database_name, schema_name, name)
);
