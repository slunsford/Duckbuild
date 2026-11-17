-- The schema dbt builds into. Null leaves dbt's default (main); models with a custom schema get it as a prefix.
alter table environments add column dbt_schema text;
