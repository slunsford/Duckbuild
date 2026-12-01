-- Validate buttons: the worker signs in with a sealed secret and reports what it found. Only the worker can open
-- secrets, so the web app asks by setting a *_requested_at column, and the worker answers on a thread of its own.
alter table connections
    add column check_requested_at timestamptz,
    -- Set while a worker is checking; one that stays set was left by a worker that stopped.
    add column check_started_at timestamptz,
    add column checked_at timestamptz,
    -- The account the token signed in as, and what it could see, from the last check that connected.
    add column checked_as text,
    add column checked_databases integer,
    add column checked_shares integer,
    -- Why the last check failed; null when it passed.
    add column check_error text;

-- Validating the GitHub App: the worker signs in as the app and compares its settings with what Duckbuild needs.
alter table instance
    add column github_check_requested_at timestamptz,
    add column github_check_started_at timestamptz,
    add column github_checked_at timestamptz,
    -- What the check found, as [{"name", "ok", "detail"}]; ok is null for something only reported.
    add column github_check jsonb;
