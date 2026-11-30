-- What each environment owns in MotherDuck, beyond its target database: other databases, the shares made from
-- them, and who each share is granted to. Reconcile compares these with what MotherDuck has.
--
-- Removing one in the UI sets removed_at instead of deleting the row: it stays until a person confirms the drop
-- on a reconcile plan, or a check finds it is already gone. Nothing is ever dropped without that confirmation.

create table environment_databases (
    id             bigint generated always as identity primary key,
    environment_id bigint not null references environments on delete cascade,
    name           text not null check (name ~ '^[A-Za-z_][A-Za-z0-9_]{0,62}$'),
    removed_at     timestamptz,
    created_at     timestamptz not null default now(),
    unique (environment_id, name)
);

create table environment_shares (
    id             bigint generated always as identity primary key,
    environment_id bigint not null references environments on delete cascade,
    name           text not null check (name ~ '^[A-Za-z_][A-Za-z0-9_]{0,62}$'),
    -- The database it's made from: the environment's target database or one it owns.
    database_name  text not null,
    access         text not null default 'restricted'
                   check (access in ('restricted', 'organization', 'unrestricted')),
    visibility     text not null default 'hidden' check (visibility in ('discoverable', 'hidden')),
    update_mode    text not null default 'automatic' check (update_mode in ('automatic', 'manual')),
    removed_at     timestamptz,
    created_at     timestamptz not null default now(),
    unique (environment_id, name),
    -- MotherDuck's rules: an organization share is discoverable, an unrestricted one hidden.
    check (access = 'restricted' or (access = 'organization') = (visibility = 'discoverable'))
);

-- Who a restricted share is granted to. Granting a role covers everyone in it.
create table share_grants (
    id           bigint generated always as identity primary key,
    share_id     bigint not null references environment_shares on delete cascade,
    grantee_type text not null check (grantee_type in ('user', 'role')),
    grantee      text not null,
    unique (share_id, grantee_type, grantee)
);

-- When an environment's existing databases and shares were first read and recorded.
alter table environments add column imported_at timestamptz;

-- A reconcile of one project: what MotherDuck had, and the operations that would make it match.
--   requested → reading → ready → apply_requested → applying → applied | failed
-- A ready plan is superseded when what it was computed from changes.
create table reconcile_plans (
    id           bigint generated always as identity primary key,
    project_id   bigint not null references projects on delete cascade,
    -- check: a person asked; drift: the scheduler's regular comparison.
    kind         text not null check (kind in ('check', 'drift')),
    status       text not null default 'requested' check (status in (
                     'requested', 'reading', 'ready', 'superseded', 'apply_requested', 'applying', 'applied', 'failed')),
    requested_by bigint references users on delete set null,
    requested_at timestamptz not null default now(),
    worker       text,
    started_at   timestamptz,
    read_at      timestamptz,
    applied_by   bigint references users on delete set null,
    applied_at   timestamptz,
    finished_at  timestamptz,
    -- What each connection showed, and what was recorded on first read.
    observed     jsonb not null default '{}',
    imported     jsonb not null default '[]',
    -- Ordered operations, each with its SQL, whether it needs a person to tick it, and once applied its outcome.
    operations   jsonb not null default '[]',
    -- Differences with no operation: things in MotherDuck no environment records, and connections it couldn't read.
    findings     jsonb not null default '[]',
    error        text
);
create index reconcile_plans_project on reconcile_plans (project_id, id desc);
-- One reconcile at a time per project.
create unique index reconcile_plans_one_active on reconcile_plans (project_id)
    where status in ('requested', 'reading', 'apply_requested', 'applying');
