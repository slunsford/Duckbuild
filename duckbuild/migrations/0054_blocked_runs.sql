-- A run is blocked when its service account doesn't have what the run reads (a share that isn't granted or can't
-- be attached), found before dbt starts. The worker reads the project's reconcile plan for it, and its page offers
-- the operations that fix it, then runs it again.

alter type run_status add value 'blocked';

alter table reconcile_plans
    -- The blocked run this plan was read for, and who asked to apply its fix and run it again.
    add column run_id bigint references runs on delete set null,
    add column rerun_by bigint references users on delete set null,
    -- The run started once the fix was applied.
    add column rerun_id bigint references runs on delete set null;
create index reconcile_plans_run on reconcile_plans (run_id) where run_id is not null;
