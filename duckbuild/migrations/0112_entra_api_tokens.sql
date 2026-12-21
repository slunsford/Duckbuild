-- Entra ID access tokens on the API and MCP server, so an app that signs a person in with Entra can call Duckbuild as
-- them. The token's object ID (oid) names the person in every app, unlike its subject, which differs from app to
-- app, so it's kept at browser sign-in and matched on.
alter table users add column oidc_object_id text;
alter table users add constraint users_oidc_object unique (oidc_issuer, oidc_object_id);

-- The apps, by their client ID (the token's azp), whose Entra tokens are taken: set on Settings › Sign-in, with the
-- name people see under Connected Apps. A token from any other app is refused.
create table entra_apps (
    id         bigint generated always as identity primary key,
    name       text not null unique check (length(name) between 1 and 80),
    client_id  text not null unique,
    created_at timestamptz not null default now()
);

-- A person's use of an allowed app is an API token like any other, made on its first call, so the rate limit, the
-- audit log and the query log name it. It has no secret: its hash is of random bytes no one holds. Its scopes are the
-- latest token's, and revoking it refuses that app's tokens for the person until they allow it again.
alter table api_tokens add column entra_app_id bigint references entra_apps on delete cascade;
create unique index api_tokens_entra_app on api_tokens (user_id, entra_app_id) where entra_app_id is not null;
