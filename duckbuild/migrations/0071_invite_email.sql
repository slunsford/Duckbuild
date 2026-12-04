-- Invites are emailed when Resend is set up. The link's token is sealed to the worker, which sends the email, and
-- cleared once it's sent or given up on; the invite itself still keeps only the token's hash. An invite with no
-- email_status was never emailed: its link was copied.
alter table invites
    add column sealed_token bytea,
    add column email_status delivery_status,
    add column email_attempts integer not null default 0,
    add column email_next_attempt_at timestamptz not null default now(),
    add column email_error text;
