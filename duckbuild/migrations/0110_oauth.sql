-- OAuth for MCP clients that can't take a pasted token, such as claude.ai's and ChatGPT's connectors. Duckbuild is
-- its own authorization server: a client registers itself, a signed-in person approves it with a scope and projects,
-- and the grant becomes an API token like any other, acting as that person.

-- Clients that registered themselves (RFC 7591). `info` is what they registered, as the SDK reads it back. Nothing is
-- granted by registering: a client that no one approves within a day is deleted.
create table oauth_clients (
    id         text primary key,
    name       text not null,
    info       jsonb not null,
    created_at timestamptz not null default now()
);

-- An authorization request, from when the client sends a person to approve it until its code is exchanged. A person
-- approving it sets what it may do and its code; exchanging the code deletes it.
create table oauth_requests (
    id                bigint generated always as identity primary key,
    request_hash      bytea not null unique,
    client_id         text not null references oauth_clients on delete cascade,
    state             text,
    scopes            text[],
    code_challenge    text not null,
    redirect_uri      text not null,
    redirect_explicit boolean not null,
    resource          text,
    -- Set when a person approves it.
    code_hash         bytea unique,
    user_id           bigint references users on delete cascade,
    control_scope     text check (control_scope in ('read', 'operate', 'admin')),
    query             boolean not null default false,
    -- The projects it may reach, or null for every project.
    projects          bigint[],
    expires_at        timestamptz not null
);
create index oauth_requests_client on oauth_requests (client_id);

-- A grant is an API token whose hash is its current access token's. It also has a refresh token, both rotated on
-- each refresh, and an access token that expires within the hour; `expires_at` is when the grant itself ends unless
-- it's refreshed again.
alter table api_tokens
  add column oauth_client_id   text references oauth_clients on delete cascade,
  add column refresh_hash      bytea unique,
  add column access_expires_at timestamptz;
create index api_tokens_oauth_client on api_tokens (oauth_client_id) where oauth_client_id is not null;
