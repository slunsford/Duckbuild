-- A flight run a deploy started: recorded as the deploy starts it, so it shows on the flight and the deploy while it
-- goes, and says which deploy started it.
alter table flight_runs drop constraint flight_runs_trigger_check;
alter table flight_runs
    add constraint flight_runs_trigger_check check (trigger in ('manual', 'schedule', 'deploy')),
    add column deploy_run_id bigint references runs on delete set null;
create index flight_runs_deploy_run on flight_runs (deploy_run_id) where deploy_run_id is not null;
