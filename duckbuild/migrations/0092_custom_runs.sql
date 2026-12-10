-- A custom run: one dbt command a person typed, run once in a dbt environment without a job. It keeps where it
-- defers to itself, since there's no job to say, and the flag tells it apart from a run whose job was deleted.
alter table runs
    add column custom boolean not null default false,
    add column defer_environment_id bigint references environments on delete set null;
