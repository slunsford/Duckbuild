-- A schedule's days now live in its cron expression, which the schedule builder writes.
-- Fold the old day set into the day-of-week field where that field allowed every day.
update job_schedules
set cron = regexp_replace(cron, '\*$', case days when 'weekdays' then '1-5' else '6,0' end)
where days <> 'every_day' and cron ~ ' \*$';

alter table job_schedules drop column days;
