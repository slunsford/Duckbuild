-- How often a job's Run Flights step runs a flight: at most once in each period of `cadence` (null runs it on every
-- run), the periods starting at `cadence_from` o'clock in `cadence_timezone`, on `cadence_weekday` for a weekly one
-- (0 is Monday). Run Now, flight commands and changed flights run it whatever this says.
alter table flights
    add column cadence text check (cadence in ('1h', '2h', '3h', '4h', '6h', '8h', '12h', 'daily', 'weekly')),
    add column cadence_from smallint not null default 0 check (cadence_from between 0 and 23),
    add column cadence_weekday smallint not null default 0 check (cadence_weekday between 0 and 6),
    add column cadence_timezone text not null default 'UTC';
