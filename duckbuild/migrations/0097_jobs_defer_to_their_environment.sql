-- A job always defers to the environment it's in, so there's nothing to choose. A custom run still can.
alter table jobs drop column defer_environment_id;
