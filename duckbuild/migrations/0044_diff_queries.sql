-- Pages of a saved data diff's rows, asked for through the API. Only the worker can open the token that reads them
-- from MotherDuck, so the API leaves a request here, the worker answers it on a thread of its own, and the API reads
-- the answer and deletes the row. Rows of the data pass through; the worker sweeps any nobody collected.
create table diff_queries (
    id             bigint generated always as identity primary key,
    run_id         bigint not null references runs on delete cascade,
    environment_id bigint not null references environments on delete cascade,
    -- The saved table: database, schema, table.
    relation       text[] not null check (cardinality(relation) = 3),
    row_offset     bigint not null check (row_offset >= 0),
    row_limit      integer not null check (row_limit between 1 and 500),
    status         text not null default 'requested' check (status in ('requested', 'running', 'done', 'failed')),
    columns        text[],
    rows           jsonb,
    total          bigint,
    error          text,
    requested_at   timestamptz not null default now(),
    answered_at    timestamptz
);
create index diff_queries_waiting on diff_queries (id) where status = 'requested';
