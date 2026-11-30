-- The semantic layer. Each project can serve one of its dbt environments, usually production, through MetricFlow:
-- agents and apps with a query-scope token list its metrics and run metric queries against what it last built.
-- It's off until an admin chooses the environment and the connection queries run as: the environment's own, which
-- reads its database directly, or another, which reads through a share Duck Wrangler keeps of that database.
alter table projects
    add column semantic_environment_id bigint references environments on delete set null,
    add column semantic_connection_id  bigint references connections on delete set null,
    -- Through a share: all of the database, or only the tables and columns the semantic models read. Filtering
    -- needs a MotherDuck plan with table-level security and secure views (Business or Enterprise).
    add column semantic_tables text not null default 'all'
        check (semantic_tables in ('all', 'semantic_models'));

-- The share kept for a semantic layer that reads as another connection. Reconcile creates it and grants it to that
-- connection's account. When it's filtered, the worker keeps its include pattern and secure views to the semantic
-- models' tables and columns after each build; reconcile creates it with them.
alter table environment_shares
    add column for_semantic    boolean not null default false,
    -- Schema.table patterns, as INCLUDE_PATTERN takes them. Null shares the whole database.
    add column include_pattern text[],
    -- {"schema.table": [column, …]}: a secure view replacing each table with only those columns.
    add column secure_views    jsonb;

-- A read-scaling token per connection, for the semantic service. The worker mints it from the connection's own token
-- (it lasts a day at most and can only read) and seals it to a key only the semantic service holds, so neither the
-- web app nor the semantic service ever opens a connection's long-lived token.
create table semantic_tokens (
    connection_id bigint primary key references connections on delete cascade,
    sealed        bytea,
    -- The connection token it was minted from: rotating that one mints a new one.
    minted_from   bigint,
    expires_at    timestamptz,
    minted_at     timestamptz,
    -- Why the latest attempt failed, kept until one succeeds.
    error         text,
    error_at      timestamptz,
    check (sealed is not null or error is not null)
);

-- What the worker last found setting up each project's semantic layer: the share attached, or why not.
create table semantic_status (
    project_id  bigint primary key references projects on delete cascade,
    checked_at  timestamptz not null default now(),
    -- What it was checked against, so a new build or a change of settings is checked again.
    fingerprint text not null default '',
    problems    text[] not null default '{}'
);

-- Semantic queries change nothing, so they're kept here rather than in the audit log.
create table semantic_queries (
    id             bigint generated always as identity primary key,
    token_id       bigint references api_tokens on delete set null,
    project_id     bigint not null references projects on delete cascade,
    environment_id bigint references environments on delete set null,
    tool           text not null,
    metrics        text[] not null default '{}',
    row_count      integer,
    duration_ms    integer not null,
    error          text,
    created_at     timestamptz not null default now()
);
create index semantic_queries_project on semantic_queries (project_id, created_at desc);
