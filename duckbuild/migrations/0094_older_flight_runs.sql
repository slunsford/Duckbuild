-- How far reading a flight's older runs from MotherDuck has got: how many of its newest runs the next page skips, or
-- null once it has them all. Flights already followed start from the beginning, so their history fills in too.
alter table flights add column older_runs_offset integer default 0;
