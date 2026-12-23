-- The admins who hear about new versions of Duckbuild and dbt, and updates that failed, picked on Settings › Updates.
-- It starts with whoever set up the instance: on one already set up, its longest-standing active admin.
alter table users add column update_alerts boolean not null default false;

update users set update_alerts = true
where id = (select min(id) from users where kind = 'person' and role = 'admin' and disabled_at is null);
