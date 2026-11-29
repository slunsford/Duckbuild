-- A pull request run's data diff: each model it built, compared with the same model in the run it deferred to.
-- Stored when the run finishes, so the run page, the pull request comment and the API serve the same report.
create table data_diffs (
    run_id      bigint primary key references runs on delete cascade,
    -- compared: the models were compared; skipped: there was nothing to compare with; error: it couldn't run.
    status      text not null check (status in ('compared', 'skipped', 'error')),
    base_run_id bigint references runs on delete set null,
    note        text,
    created_at  timestamptz not null default now()
);

create table data_diff_models (
    run_id         bigint not null references data_diffs on delete cascade,
    unique_id      text not null,
    name           text not null,
    -- compared, added (new model), removed (gone from the project), skipped or error.
    change         text not null check (change in ('compared', 'added', 'removed', 'skipped', 'error')),
    base_relation  text,
    head_relation  text,
    primary_key    text[],
    key_source     text,
    base_rows      bigint,
    head_rows      bigint,
    added_rows     bigint,
    removed_rows   bigint,
    changed_rows   bigint,
    matched_rows   bigint,
    -- [{name, base_type, head_type, changed}], changed being how many matched rows differ in that column.
    columns        jsonb not null default '[]',
    -- {added: [row], removed: [row], changed: [{key, values: [{column, base, head}]}]}
    samples        jsonb not null default '{}',
    note           text,
    primary key (run_id, unique_id)
);
