-- get_dimension_values reads data as a query does, so it's kept in the query log too, with the dimension it listed.
alter table semantic_queries add column dimension text;
