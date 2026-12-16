-- When the worker last asked GitHub which webhook deliveries failed, so it can have those that never arrived sent
-- again. It starts now: deliveries that failed before this version are left alone.
alter table instance add column webhooks_swept_at timestamptz not null default now();
