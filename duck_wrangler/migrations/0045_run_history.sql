-- Run history copied to MotherDuck for analysis. A project can choose a connection, and after each run finishes the
-- worker appends it (its steps and node results too) to a duck_wrangler database in that account. Off until chosen.
alter table projects
    add column history_connection_id bigint references connections on delete set null,
    -- Why the latest copy failed, kept until one succeeds, and when; the worker waits a while before trying again.
    add column history_error         text,
    add column history_error_at      timestamptz,
    add column history_copied_at     timestamptz;

-- Which connection's duck_wrangler database each finished run was last copied to. Choosing another connection copies
-- the whole history there.
alter table runs add column history_copied_to bigint;
create index runs_history_waiting on runs (project_id) where finished_at is not null and history_copied_to is null;
