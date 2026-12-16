-- When each node started and finished, for a run's timeline: from dbt's log as it goes, else its run_results.json.
alter table run_nodes add column started_at timestamptz, add column finished_at timestamptz;

-- Nodes dbt has started and not yet finished, so the timeline can show them running. A node's row in run_nodes,
-- once it finishes, takes over from its row here; one that never finished (its step was killed) ends with its step.
create table run_node_starts (
    run_id        bigint not null references runs on delete cascade,
    step          smallint not null,
    unique_id     text not null,
    resource_type text not null,
    started_at    timestamptz not null,
    primary key (run_id, step, unique_id)
);
