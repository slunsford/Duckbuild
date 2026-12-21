-- How many calls a token may make in a minute, through the JSON API and MCP together. Set on the Service Accounts
-- page, and the same for every token, a person's or a service account's.
-- First shipped misnumbered as 0063: a database that ran it then has the column, and loses the old name, which this
-- code no longer has.
delete from schema_migrations where name = '0063_api_rate_limit.sql';
alter table instance add column if not exists api_rate_limit integer not null default 120
    check (api_rate_limit between 1 and 10000);
