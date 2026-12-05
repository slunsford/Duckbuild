-- Moving the instance to a new host name. The web app notes the host it starts under; when it differs from the last
-- one, it records the move and sees to what follows from it: passkeys are tied to a host, so everyone who had one gets a
-- link to add one for the new host, and the GitHub App's webhook is pointed at it.

-- Null until the web app first starts with this migration, which sets it.
alter table instance add column host text;

-- The host a passkey was made for, which is the only one it works on. Null ones are filled in with the current host
-- when the web app starts.
alter table passkeys add column rp_id text;

create table host_changes (
    id               bigint generated always as identity primary key,
    old_host         text not null,
    new_host         text not null,
    changed_at       timestamptz not null default now(),
    -- Whether people were sent links to add a passkey for the new host: only when they sign in with passkeys.
    passkey_links    boolean not null default false,
    -- Null when there's no GitHub App to update.
    github_status    text check (github_status in ('pending', 'done', 'failed')),
    github_error     text,
    -- Set when the instance signs in with single sign-on, until someone first does so on the new host, which shows the
    -- provider has its new redirect URI.
    oidc_pending     boolean not null default false,
    dismissed_at     timestamptz
);

-- A recovery link can be emailed, as an invite can: the token is sealed to the worker, which sends it, and cleared once
-- it's sent or given up on.
alter table passkey_recoveries
    add column sealed_token bytea,
    add column email_status delivery_status,
    add column email_attempts integer not null default 0,
    add column email_next_attempt_at timestamptz not null default now(),
    add column email_error text;
