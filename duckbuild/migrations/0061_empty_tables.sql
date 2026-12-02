-- The tables a successful flight run wrote that it said got no rows: every step that names one, once it has
-- finished, printed rows=0 or was skipped. Its landing builds nothing downstream of them.
alter table flight_runs add column empty text[];

-- The tables a flights landed run left out of its build because they got no rows, and a fifth way it chose what
-- to build: no_rows, when nothing that landed got any.
alter table runs add column landed_empty text[];
alter table runs drop constraint runs_landed_scope_check;
alter table runs add constraint runs_landed_scope_check
    check (landed_scope in ('sources', 'unknown_tables', 'no_build', 'no_sources', 'no_rows'));
