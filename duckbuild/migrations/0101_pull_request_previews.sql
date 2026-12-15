-- A CI job publishes a pull request's guides and dives as previews, so the automatic guides and dives checks are gone.
delete from runs where kind in ('guides_check', 'dives_check');
alter table runs drop constraint runs_kind_check;
alter table runs add constraint runs_kind_check check (kind in ('job', 'diff_save', 'flights_check'));

-- The guides and dives a pull request's CI runs published as previews in the CI job's environment, so a later commit
-- updates them and closing the pull request deletes them.
create table pull_request_previews (
    id             bigint generated always as identity primary key,
    project_id     bigint not null references projects on delete cascade,
    pr_number      integer not null,
    environment_id bigint not null references environments on delete cascade,
    kind           text not null check (kind in ('guide', 'dive')),
    -- The file or folder it's published from, relative to the guides or dives directory.
    path           text not null,
    motherduck_id  uuid not null,
    title          text not null,
    version        integer,
    run_id         bigint references runs on delete set null,
    updated_at     timestamptz not null default now(),
    unique (environment_id, pr_number, kind, path)
);
