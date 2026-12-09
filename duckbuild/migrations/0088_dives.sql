-- Dives: a dives environment publishes the dives in its repository's dives directory to MotherDuck, as its
-- connection's account, so a dive is reviewed in a pull request and changes with the models it reads. Like a guides
-- environment, it owns no database, has no jobs, and isn't reconciled.

alter table environments
    drop constraint environments_kind_check,
    add constraint environments_kind_check check (kind in ('dbt', 'flights', 'local', 'guides', 'dives')),
    drop constraint environments_target_database,
    add constraint environments_target_database
        check ((kind in ('guides', 'dives', 'local')) = (target_database is null)),
    -- Where the environment's dives are in its repository, e.g. dives/sales/pipeline/index.tsx.
    add column dives_dir text not null default 'dives'
        check (dives_dir !~ '(^/|\.\.)' and length(dives_dir) between 1 and 200);

-- A dives publish checks out what the environment follows, checks every dive, and publishes the ones that changed.
-- A dives check is the same check on a pull request's commit, which publishes nothing.
alter table runs
    drop constraint runs_kind_check,
    add constraint runs_kind_check check (
        kind in ('dbt', 'deploy', 'diff_save', 'publish', 'guides_check', 'flights_check', 'dives_publish', 'dives_check')
    ),
    -- A dives check's findings: {"problems": [...], "notes": [...], "changes": [...], "unchanged": n}.
    add column dives_report jsonb;

-- A dive Duckbuild publishes, one per folder. Its MotherDuck id is the account's own: the same folder published by
-- two environments is two dives.
create table dives (
    id               bigint generated always as identity primary key,
    environment_id   bigint not null references environments on delete cascade,
    -- The folder it's published from, relative to the dives directory, e.g. sales/pipeline.
    path             text not null,
    dive_id          uuid not null,
    title            text not null,
    access           text not null check (access in ('organization', 'owner')),
    status           text not null check (status in ('draft', 'ready', 'endorsed', 'archived')),
    version          integer,
    -- What the repository stated at the last publish (title, description, access, status, and hashes of the source
    -- and resources), so a pull request's check can say what it would change without opening a token.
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
