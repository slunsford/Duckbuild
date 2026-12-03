-- How many nodes dbt says a step will run, recorded once it starts on them, for the run page's progress.
alter table run_steps add column node_total integer;
