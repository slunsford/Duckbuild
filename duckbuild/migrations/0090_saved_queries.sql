-- query_saved_query runs a saved query by name, which the query log keeps with the metrics it ran.
alter table semantic_queries add column saved_query text;
