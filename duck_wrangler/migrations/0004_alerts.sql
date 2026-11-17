alter table instance add column resend_secret_id bigint references secrets on delete set null;

-- Who hears about a job: recipients of the job and of its environment.
create table alert_recipients (
    id             bigint generated always as identity primary key,
    environment_id bigint references environments on delete cascade,
    job_id         bigint references jobs on delete cascade,
    email          text not null,
    created_at     timestamptz not null default now(),
    check (num_nonnulls(environment_id, job_id) = 1)
);
create unique index alert_recipients_environment on alert_recipients (environment_id, lower(email)) where environment_id is not null;
create unique index alert_recipients_job on alert_recipients (job_id, lower(email)) where job_id is not null;

-- Alerts follow state changes: mail on a new failure and on recovery, not on every failed run.
create type alert_state as enum ('ok', 'failing');
alter table jobs
    add column alert_state alert_state not null default 'ok',
    -- The run that started the current failure.
    add column failing_since_run_id bigint references runs on delete set null;

create table alerts (
    id         bigint generated always as identity primary key,
    created_at timestamptz not null default now(),
    kind       text not null check (kind in ('failure', 'recovery', 'test')),
    job_id     bigint references jobs on delete set null,
    run_id     bigint references runs on delete set null,
    subject    text not null,
    body       text not null
);

-- One email per recipient, so one address that can't be mailed doesn't stop the others.
create type delivery_status as enum ('pending', 'sent', 'dropped', 'failed');
create table alert_deliveries (
    id              bigint generated always as identity primary key,
    alert_id        bigint not null references alerts on delete cascade,
    email           text not null,
    status          delivery_status not null default 'pending',
    attempts        integer not null default 0,
    next_attempt_at timestamptz not null default now(),
    last_error      text,
    provider_id     text,
    sent_at         timestamptz
);
create index alert_deliveries_pending on alert_deliveries (next_attempt_at) where status = 'pending';
