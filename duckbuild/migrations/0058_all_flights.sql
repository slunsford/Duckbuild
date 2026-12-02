-- A flights landed job can watch all the flights of the environment it reads, including ones deployed later:
-- its job_flights are kept to every one of them, when it's saved, after each deploy and when what it reads changes.
alter table jobs add column landed_all_flights boolean not null default false;
