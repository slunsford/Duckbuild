-- A way back in for admins with no passkey, when an instance leaves single sign-on: `duck-wrangler use-passkeys`
-- prints a one-time link that adds a passkey to their existing account.
create table passkey_recoveries (
    token_hash bytea primary key,
    user_id    bigint not null references users on delete cascade,
    created_at timestamptz not null default now(),
    expires_at timestamptz not null,
    used_at    timestamptz
);

alter table webauthn_challenges drop constraint webauthn_challenges_purpose_check;
alter table webauthn_challenges add constraint webauthn_challenges_purpose_check
    check (purpose in ('setup', 'invite', 'login', 'add', 'recover'));
