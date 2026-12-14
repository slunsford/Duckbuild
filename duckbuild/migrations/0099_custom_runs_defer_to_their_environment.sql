-- A custom run defers as a job does, to the environment it's in, so there's nothing to choose.
alter table runs drop column defer_environment_id;
