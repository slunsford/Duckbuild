-- Pausing a job's schedules stops the scheduler starting it while keeping the schedules to resume later.
-- Unlike disabling the job, it leaves runs from git and by hand alone.
alter table jobs add column schedules_paused boolean not null default false;
