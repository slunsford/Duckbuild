-- How many calls a token may make in a minute, through the JSON API and MCP together. Set on the Service Accounts
-- page, and the same for every token, a person's or a service account's.
alter table instance add column api_rate_limit integer not null default 120
    check (api_rate_limit between 1 and 10000);
