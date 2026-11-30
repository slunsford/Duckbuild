-- A job that waits for all its flights starts anyway after this many hours with what has landed, so one flight
-- that keeps failing doesn't hold back the others' data for good. Null waits as long as it takes.
alter table jobs
    add column landed_deadline_hours integer default 3 check (landed_deadline_hours between 1 and 168);
