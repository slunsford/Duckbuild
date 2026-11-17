-- A CI job builds each pull request into its own database (the default) or into its own schemas.
alter table jobs add column pr_isolation text not null default 'database' check (pr_isolation in ('database', 'schema'));

alter table runs add column database_override text;

-- The databases Duck Wrangler made for pull requests. Cleanup drops only these, never one it didn't make.
create table pull_request_databases (
    pr_number      integer not null references pull_requests on delete cascade,
    environment_id bigint not null references environments on delete cascade,
    name           text not null,
    created_at     timestamptz not null default now(),
    primary key (pr_number, environment_id, name)
);
