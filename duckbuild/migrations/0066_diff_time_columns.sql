-- Whether a CI job's data diff leaves out columns that change with time alone: counts of days since or until a date,
-- and metadata timestamps such as when a row was synced.
alter table jobs add column diff_skip_time_columns boolean not null default true;
