-- dbt is installed by the worker, from dbt's release channels, not by hand on the host. The instance has one dbt
-- that every environment runs unless it pins a version; Settings › Updates keeps it current.
alter table instance
    add column dbt_channel text not null default 'stable' check (dbt_channel in ('stable', 'latest', 'extended')),
    add column dbt_mode text not null default 'auto' check (dbt_mode in ('off', 'notify', 'auto')),
    -- The instance's dbt. Null until the worker first installs one.
    add column dbt_version text,
    -- What the channel offered when the worker last looked.
    add column dbt_available text,
    add column dbt_checked_at timestamptz,
    add column dbt_check_error text,
    -- Why the available version isn't installed: its DuckDB is newer than MotherDuck supports.
    add column dbt_blocked text,
    add column dbt_notified text,
    -- Buttons on Settings › Updates; the worker clears them.
    add column dbt_check_requested_at timestamptz,
    add column dbt_install_requested_at timestamptz;

-- What the worker has installed, or was asked to: the instance's dbt and every version an environment pins.
create table dbt_installs (
    version        text primary key,
    status         text not null default 'wanted' check (status in ('wanted', 'installed', 'failed')),
    duckdb_version text,
    error          text,
    requested_at   timestamptz not null default now(),
    installed_at   timestamptz
);
