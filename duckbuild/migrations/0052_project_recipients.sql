-- Recipients for a whole project: they hear about every job, flight, deploy and publish in its environments.
alter table alert_recipients
    add column project_id bigint references projects on delete cascade,
    drop constraint alert_recipients_check,
    add constraint alert_recipients_check check (num_nonnulls(project_id, environment_id, job_id, flight_id) = 1);
create unique index alert_recipients_project on alert_recipients (project_id, lower(email)) where project_id is not null;
