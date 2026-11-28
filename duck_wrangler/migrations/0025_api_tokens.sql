-- API tokens: how agents and apps use the API and MCP server, since they can't sign in with a passkey or single
-- sign-on. A person makes one on their account page and sees it once; only its hash is kept. A token acts as its
-- owner, so its control scope is capped by the owner's role, and it stops working when the owner is disabled.
create table api_tokens (
    id            bigint generated always as identity primary key,
    user_id       bigint not null references users on delete cascade,
    label         text not null check (length(label) between 1 and 80),
    token_hash    bytea not null unique,
    -- The last four characters, so a person can tell their tokens apart.
    hint          text not null,
    -- What it may do to Duck Wrangler itself: read < operate < admin. Null for none.
    control_scope text check (control_scope in ('read', 'operate', 'admin')),
    -- Whether it may query data through the semantic layer. A separate branch that no control scope includes.
    query         boolean not null default false,
    created_at    timestamptz not null default now(),
    expires_at    timestamptz,
    last_used_at  timestamptz,
    revoked_at    timestamptz,
    check (control_scope is not null or query)
);
create index api_tokens_user on api_tokens (user_id);
