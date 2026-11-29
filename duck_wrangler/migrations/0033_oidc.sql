-- Single sign-on through an OIDC identity provider, restricted to one issuer (in Entra ID, one tenant).

alter table instance
    -- The issuer's URL, e.g. https://login.microsoftonline.com/<tenant id>/v2.0. Tokens must name exactly it.
    add column oidc_issuer       text,
    add column oidc_client_id    text,
    -- What the sign-in button calls the provider: "Sign in with Microsoft".
    add column oidc_display_name text,
    -- Whether someone the provider vouches for needs an invite, or gets a Viewer account on first sign-in.
    add column oidc_new_accounts text not null default 'invite' check (oidc_new_accounts in ('invite', 'viewer'));

-- The web app's own key pairs for proving itself to the provider (private_key_jwt). The certificate is what an
-- admin uploads there; no shared client secret exists. The private key is the web app's own, not a secret anyone
-- entered, and all it can do is redeem a sign-in code the provider just issued. The newest verified key signs;
-- a newer unverified one is waiting for a test sign-in, after which older ones are deleted.
create table oidc_keys (
    id              bigint generated always as identity primary key,
    private_key_pem text not null,
    certificate_pem text not null,
    expires_at      timestamptz not null,
    created_at      timestamptz not null default now(),
    verified_at     timestamptz
);

-- Who someone is at the provider. Linked by email once (an invite, or an account from before single sign-on),
-- then by this pair alone.
alter table users
    add column oidc_issuer    text,
    add column oidc_subject   text,
    add column last_sign_in_at timestamptz,
    add constraint users_oidc_identity unique (oidc_issuer, oidc_subject);

-- A sign-in in progress at the provider, keyed by the hash of its state parameter.
create table oidc_logins (
    state_hash bytea primary key,
    nonce      text not null,
    verifier   text not null,
    -- 'test' is an admin checking the setup: on success it links them and verifies the key it used.
    purpose    text not null check (purpose in ('login', 'test')),
    user_id    bigint references users on delete cascade,
    key_id     bigint references oidc_keys on delete cascade,
    next       text not null default '/',
    expires_at timestamptz not null
);
