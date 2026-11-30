-- Guides: a guides environment publishes the Markdown files in its repository's guides directory to MotherDuck as
-- guides, as its connection's account, so agents reading the organization's guides get the repository's word.
-- It owns no database, has no jobs, and isn't reconciled.

alter table environments
    drop constraint environments_kind_check,
    add constraint environments_kind_check check (kind in ('dbt', 'flights', 'local', 'guides')),
    alter column target_database drop not null,
    add constraint environments_target_database check ((kind = 'guides') = (target_database is null)),
    -- Where the environment's guides are in its repository, e.g. guides/revenue/nrr.md.
    add column guides_dir text not null default 'guides'
        check (guides_dir !~ '(^/|\.\.)' and length(guides_dir) between 1 and 200);

-- A publish is a run of a guides environment: it checks out what the environment follows, checks every guide, and
-- publishes the ones that changed. It goes through the environment's queue like any other run. A guides check is
-- the same check on a pull request's commit, which publishes nothing: it lists the problems, and what the pull
-- request would change, in a check run and the pull request's comment.
alter table runs
    drop constraint runs_kind_check,
    add constraint runs_kind_check
        check (kind in ('dbt', 'cleanup', 'deploy', 'diff_save', 'publish', 'guides_check')),
    -- A guides check's findings: {"problems": [...], "changes": [...], "unchanged": n}.
    add column guides_report jsonb;

-- A guide Duck Wrangler publishes, one per Markdown file. Its MotherDuck id is the account's own: the same file
-- published by two environments is two guides.
create table guides (
    id               bigint generated always as identity primary key,
    environment_id   bigint not null references environments on delete cascade,
    -- The file it's published from, relative to the guides directory, e.g. revenue/nrr.md.
    path             text not null,
    guide_id         uuid not null,
    title            text not null,
    topic            text,
    access           text not null check (access in ('user', 'organization')),
    version          integer,
    -- What the repository stated at the last publish (title, topic, and hashes of the text and references), so a
    -- pull request's check can say what it would change without opening a token.
    stated           jsonb,
    published_sha    text,
    published_at     timestamptz,
    published_run_id bigint references runs on delete set null,
    -- Set when a publish no longer finds it in the repository. It stays in MotherDuck until a person deletes it.
    missing_since    timestamptz,
    -- A person asked for it to be deleted from MotherDuck; the next publish does it.
    delete_requested_by bigint references users on delete set null,
    created_at       timestamptz not null default now(),
    unique (environment_id, path)
);
