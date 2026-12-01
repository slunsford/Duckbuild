-- Updates: the updater service follows the image tag the instance runs (:main or :stable) and installs new
-- images on its own or when an admin says so.
alter table instance
    add column update_mode text not null default 'notify' check (update_mode in ('off', 'notify', 'auto')),
    -- Automatic installs only start between these times, in update_timezone. Null: any time.
    add column update_window_start time,
    add column update_window_end time,
    add column update_timezone text not null default 'UTC',
    -- What the updater last saw: its own image, and what the tag points to now.
    add column updater_seen_at timestamptz,
    add column update_image text,
    add column update_running_id text,
    add column update_running_version text,
    add column update_available_id text,
    add column update_available_version text,
    add column update_checked_at timestamptz,
    add column update_check_error text,
    -- The image admins were last told about, so each new one is announced once.
    add column update_notified_id text,
    -- Buttons on Settings › Updates; the updater clears them.
    add column update_check_requested_at timestamptz,
    add column update_install_requested_at timestamptz,
    add column update_install_requested_by bigint references users on delete set null,
    -- Set while an update waits for running runs to finish: the worker starts no new ones.
    add column runs_paused_at timestamptz;

create table updates (
    id             bigint generated always as identity primary key,
    image          text not null,
    from_id        text not null,
    from_version   text,
    to_id          text not null,
    to_version     text,
    -- waiting: for runs to finish. installing, rolling_back: the helper is restarting the services.
    status         text not null default 'waiting'
                   check (status in ('waiting', 'installing', 'rolling_back', 'done', 'failed', 'rolled_back', 'cancelled')),
    requested_by   bigint references users on delete set null,
    backup         text,
    -- How many migrations the database had before, to tell whether rolling back is safe.
    migrations     integer,
    error          text,
    started_at     timestamptz not null default now(),
    installed_at   timestamptz,
    finished_at    timestamptz
);

-- At most one update in progress.
create unique index updates_one_active on updates ((true))
    where status in ('waiting', 'installing', 'rolling_back');

-- Admins hear about new versions and failed updates the way they hear about runs.
alter table alerts drop constraint alerts_kind_check;
alter table alerts add constraint alerts_kind_check check (kind in ('failure', 'recovery', 'test', 'update'));
