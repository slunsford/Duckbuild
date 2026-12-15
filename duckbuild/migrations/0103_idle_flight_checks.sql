-- How often, in minutes, the worker looks for an environment's flight runs while none is going and no job keeps its
-- connection awake. Each look wakes the account's duckling, which a Standard or Jumbo one bills for.
alter table environments
    add column flight_check_minutes integer not null default 60 check (flight_check_minutes between 1 and 1440);
