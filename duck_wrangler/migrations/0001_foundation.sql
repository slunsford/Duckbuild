-- Instance-wide settings: one row.
create table instance (
    id              boolean primary key default true check (id),
    name            text not null default 'Duck Wrangler',
    accent_color    text not null default '#3b6fd8' check (accent_color ~ '^#[0-9a-fA-F]{6}$'),
    logo_url        text,
    favicon_url     text,
    sender_address  text,
    sign_in_method  text not null default 'passkeys' check (sign_in_method in ('passkeys', 'oidc')),
    -- Hash of the one-time setup code printed in the container log. Null once setup is done.
    setup_code_hash bytea,
    setup_done_at   timestamptz
);
insert into instance default values;

create type user_role as enum ('viewer', 'operator', 'admin');

create table users (
    id           bigint generated always as identity primary key,
    email        text not null unique,
    display_name text not null,
    role         user_role not null default 'viewer',
    -- Opaque handle given to authenticators; never the email.
    webauthn_id  bytea not null unique,
    created_at   timestamptz not null default now(),
    disabled_at  timestamptz
);

create table passkeys (
    id            bigint generated always as identity primary key,
    user_id       bigint not null references users on delete cascade,
    credential_id bytea not null unique,
    public_key    bytea not null,
    sign_count    bigint not null default 0,
    transports    text[] not null default '{}',
    label         text not null default 'Passkey',
    created_at    timestamptz not null default now(),
    last_used_at  timestamptz
);

create table sessions (
    token_hash bytea primary key,
    user_id    bigint not null references users on delete cascade,
    created_at timestamptz not null default now(),
    expires_at timestamptz not null
);
create index sessions_user on sessions (user_id);

create table invites (
    token_hash  bytea primary key,
    email       text not null,
    role        user_role not null,
    invited_by  bigint references users on delete set null,
    created_at  timestamptz not null default now(),
    expires_at  timestamptz not null,
    accepted_at timestamptz
);

-- A WebAuthn ceremony in progress, keyed by a random id held in a short-lived cookie.
create table webauthn_challenges (
    id         bytea primary key,
    challenge  bytea not null,
    purpose    text not null check (purpose in ('setup', 'invite', 'login', 'add')),
    -- What the ceremony will create or sign in to, e.g. the pending user's details.
    context    jsonb not null default '{}',
    expires_at timestamptz not null
);

-- Encrypted secrets: MotherDuck tokens, the GitHub App key, the Resend key.
-- Sealed to the worker's public key; the web app can write them but never read them.
create table secrets (
    id         bigint generated always as identity primary key,
    purpose    text not null,
    sealed     bytea not null,
    -- Last four characters, so people can tell tokens apart without seeing them.
    hint       text not null,
    created_at timestamptz not null default now(),
    created_by bigint references users on delete set null
);

create type ref_kind as enum ('release', 'prerelease', 'branch', 'tag');

create table environments (
    id              bigint generated always as identity primary key,
    slug            text not null unique check (slug ~ '^[a-z][a-z0-9_-]{0,39}$'),
    name            text not null,
    service_account text not null,
    token_secret_id bigint references secrets on delete set null,
    ref_kind        ref_kind not null default 'branch',
    -- Branch or tag name; ignored for release and prerelease.
    ref_name        text,
    target_database text not null,
    dbt_target      text not null,
    dbt_version     text,
    duckdb_version  text,
    created_at      timestamptz not null default now(),
    updated_at      timestamptz not null default now(),
    check (ref_kind in ('release', 'prerelease') or ref_name is not null)
);

-- Databases or shares an environment attaches, each under an alias.
create table environment_attachments (
    id             bigint generated always as identity primary key,
    environment_id bigint not null references environments on delete cascade,
    alias          text not null check (alias ~ '^[a-z_][a-z0-9_]*$'),
    -- A database name (md:analytics) or a share URL (md:_share/...).
    source         text not null,
    unique (environment_id, alias)
);

create table audit_log (
    id          bigint generated always as identity primary key,
    at          timestamptz not null default now(),
    actor_id    bigint references users on delete set null,
    action      text not null,
    target_type text,
    target_id   text,
    detail      jsonb not null default '{}'
);
create index audit_log_at on audit_log (at desc);
