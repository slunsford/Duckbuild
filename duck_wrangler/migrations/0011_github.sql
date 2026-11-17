-- The GitHub App: its id, private key and webhook secret. The keys are sealed like every other secret,
-- so only the worker can open them.
alter table instance
    add column github_app_id             text,
    add column github_key_secret_id      bigint references secrets on delete set null,
    add column github_webhook_secret_id  bigint references secrets on delete set null;

-- Webhooks arrive at the web app, which can't read the webhook secret. It stores each delivery as it
-- came, and the worker checks the signature before acting on it.
create table webhook_deliveries (
    id           bigint generated always as identity primary key,
    -- GitHub's X-GitHub-Delivery, so a redelivery is recognised and not run twice.
    delivery_id  text not null unique,
    event        text not null,
    signature    text,
    body         bytea not null,
    received_at  timestamptz not null default now(),
    status       text not null default 'pending' check (status in ('pending', 'done', 'ignored', 'rejected', 'failed')),
    note         text,
    processed_at timestamptz
);
create index webhook_deliveries_pending on webhook_deliveries (id) where status = 'pending';

-- Jobs that run on pull requests: CI.
alter table jobs add column on_pull_request boolean not null default false;

create table pull_requests (
    number          integer primary key,
    title           text not null,
    url             text not null,
    head_sha        text not null,
    state           text not null check (state in ('open', 'closed')),
    installation_id bigint,
    -- The one comment Duck Wrangler keeps up to date on the pull request.
    comment_id      bigint,
    updated_at      timestamptz not null default now()
);

-- A run for a pull request builds that commit, not what the environment follows, into its own schema.
-- A cleanup run drops the schemas a closed pull request left behind.
alter table runs
    add column kind            text not null default 'dbt' check (kind in ('dbt', 'cleanup')),
    add column pr_number       integer references pull_requests on delete set null,
    add column pr_sha          text,
    add column schema_override text,
    add column installation_id bigint,
    add column check_run_id    bigint;
create index runs_pull_request on runs (pr_number) where pr_number is not null;
