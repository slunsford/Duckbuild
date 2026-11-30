-- Push notifications through the browser's own push service (Web Push, with VAPID). The instance makes its key pair
-- the first time someone opens their Account page: the public half goes to browsers when they subscribe, and the
-- private half, which signs every push, is sealed like any other secret, so only the worker can open it.
alter table instance
    add column vapid_public_key text,
    add column vapid_secret_id  bigint references secrets on delete set null;

-- One per device a person turned notifications on for. The endpoint is the push service's address for that
-- browser; the keys encrypt what's sent to it, so only that browser can read it.
create table push_subscriptions (
    id           bigint generated always as identity primary key,
    user_id      bigint not null references users on delete cascade,
    endpoint     text not null unique,
    p256dh       text not null,
    auth         text not null,
    label        text not null,
    created_at   timestamptz not null default now(),
    last_sent_at timestamptz,
    last_error   text
);
create index push_subscriptions_user on push_subscriptions (user_id);

-- A push alert's short title and text, and where tapping it goes, beside the email's.
alter table alerts
    add column push_title text,
    add column push_body text,
    add column link      text;

-- One push per device, retried like email. A device whose subscription the push service says is gone is forgotten.
create table push_deliveries (
    id              bigint generated always as identity primary key,
    alert_id        bigint not null references alerts on delete cascade,
    subscription_id bigint not null references push_subscriptions on delete cascade,
    status          delivery_status not null default 'pending',
    attempts        integer not null default 0,
    next_attempt_at timestamptz not null default now(),
    last_error      text,
    sent_at         timestamptz
);
create index push_deliveries_pending on push_deliveries (next_attempt_at) where status = 'pending';
