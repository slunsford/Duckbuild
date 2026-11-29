-- Viewers are for the data going into BI: they see the health and freshness of the dbt environments an admin marks,
-- typically production, and nothing of the rest.
alter table environments add column for_viewers boolean not null default false;
