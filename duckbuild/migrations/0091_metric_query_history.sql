-- Metric queries are copied with run history too: which connection's copy each is in.
alter table semantic_queries add column history_copied_to bigint;
create index semantic_queries_history_waiting on semantic_queries (project_id) where history_copied_to is null;
