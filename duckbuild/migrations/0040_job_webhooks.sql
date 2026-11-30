-- Webhooks called when a job's run finishes, such as a BI tool's deploy hook. Each belongs to an environment,
-- so it's set up once, and each of the environment's jobs chooses which of them it calls.

-- Which finished runs call a webhook: successful ones, failed or errored ones, or both. Cancelled runs never do.
create type webhook_when as enum ('success', 'failure', 'finished');

create table webhooks (
    id             bigint generated always as identity primary key,
    environment_id bigint not null references environments on delete cascade,
    name           text not null,
    -- The URL often is the secret (a deploy hook's path is its key), so it's sealed like a token:
    -- the web app stores it and only the worker reads it. The host and last four characters tell hooks apart.
    url_sealed     bytea not null,
    host           text not null,
    hint           text not null,
    fires_on       webhook_when not null default 'success',
    created_at     timestamptz not null default now(),
    created_by     bigint references users on delete set null
);
create unique index webhooks_name on webhooks (environment_id, lower(name));

-- Which jobs call which of their environment's webhooks.
create table job_webhooks (
    job_id     bigint not null references jobs on delete cascade,
    webhook_id bigint not null references webhooks on delete cascade,
    primary key (job_id, webhook_id)
);
create index job_webhooks_webhook on job_webhooks (webhook_id);

-- A job that moves to another environment stops calling the old one's webhooks.
create function forget_job_webhooks() returns trigger language plpgsql as $$
begin
    delete from job_webhooks where job_id = new.id;
    return new;
end $$;
create trigger jobs_forget_webhooks after update of environment_id on jobs
    for each row when (old.environment_id is distinct from new.environment_id) execute function forget_job_webhooks();

-- One call per webhook per run, with the body fixed when it's queued so a retry sends the same thing.
create table webhook_calls (
    id              bigint generated always as identity primary key,
    webhook_id      bigint not null references webhooks on delete cascade,
    run_id          bigint not null references runs on delete cascade,
    payload         jsonb not null,
    status          delivery_status not null default 'pending',
    attempts        integer not null default 0,
    next_attempt_at timestamptz not null default now(),
    response_status integer,
    last_error      text,
    sent_at         timestamptz,
    created_at      timestamptz not null default now(),
    unique (webhook_id, run_id)
);
create index webhook_calls_pending on webhook_calls (next_attempt_at) where status = 'pending';
