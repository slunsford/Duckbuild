-- Sharing a database a dive reads: a dive shared beyond its owner that reads a database rather than a share works
-- only for the account that publishes it. An admin can share the database in one step, which records a share on
-- the environment that owns it and creates it straight away.

-- The databases each dive reads as a database while it's shared beyond its owner, as its last publish found them:
-- [{"url": "md:sales", "database": "sales", "alias": "sales"}, ...].
alter table dives add column unshared jsonb not null default '[]';

-- A plan that creates one share: read like any plan, then only that share's create and grants are applied, without
-- waiting for a person to look over the rest.
alter table reconcile_plans
    drop constraint reconcile_plans_kind_check,
    add constraint reconcile_plans_kind_check check (kind in ('check', 'drift', 'share')),
    add column share_id bigint references environment_shares on delete set null;
