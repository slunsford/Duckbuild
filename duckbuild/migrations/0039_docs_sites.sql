-- The docs site: rendered by the worker to static files after each run, and served behind sign-in.

-- Where a project's hand-written docs pages live in its repository, relative to the repository root.
alter table projects add column pages_dir text not null default 'pages';

-- The site each environment shows, and each open pull request's preview. A render writes a new build directory
-- and then points this row at it, so a reader never sees a half-written site.
create table docs_sites (
    id              bigint generated always as identity primary key,
    environment_id  bigint not null references environments (id) on delete cascade,
    -- Null for the environment's own site; a pull request's number for its preview.
    pr_number       integer,
    -- The build directory's name under <artifacts>/docs/<environment id>/.
    build           text not null,
    run_id          bigint references runs (id) on delete set null,
    git_sha         text,
    rendered_at     timestamptz not null default now(),
    -- Links in hand-written pages that resolve to nothing, as [{"page", "link"}].
    broken_links    jsonb not null default '[]'
);
create unique index docs_sites_one_per_target on docs_sites (environment_id, coalesce(pr_number, 0));
