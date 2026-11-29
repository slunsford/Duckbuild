-- How many sample rows of each kind a CI job's data diff keeps: rows added, removed and changed, per model.
alter table jobs add column diff_samples integer not null default 20 check (diff_samples between 0 and 100);

-- A diff can be saved to MotherDuck to dig into: a run in the environment's queue writes every differing row into
-- tables beside the pull request's build, so its cleanup drops them with the rest.
alter table runs drop constraint runs_kind_check;
alter table runs add constraint runs_kind_check check (kind in ('dbt', 'cleanup', 'deploy', 'diff_save'));
alter table data_diffs
    add column save_run_id bigint references runs on delete set null,
    -- Where the tables went, as database.schema, once the save has run.
    add column saved_to    text,
    add column saved_tables text[] not null default '{}';
