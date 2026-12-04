-- A person's own MotherDuck tokens, so they can create the databases they develop in with a button. Only the worker can
-- open them, so the web app leaves a request and the worker answers on the thread that answers Validate buttons.
create table motherduck_tokens (
    id         bigint generated always as identity primary key,
    user_id    bigint not null references users on delete cascade,
    name       text not null,
    secret_id  bigint not null references secrets on delete cascade,
    created_at timestamptz not null default now()
);
create unique index on motherduck_tokens (user_id, lower(name));

create table motherduck_token_requests (
    id           bigint generated always as identity primary key,
    token_id     bigint not null references motherduck_tokens on delete cascade,
    -- The databases to create. With none, it only signs in, to check the token.
    databases    text[] not null default '{}',
    requested_at timestamptz not null default now(),
    started_at   timestamptz,
    finished_at  timestamptz,
    signed_in_as text,
    -- Why it failed; null when it worked.
    error        text
);
create index on motherduck_token_requests (token_id);
create index on motherduck_token_requests (requested_at) where finished_at is null;
