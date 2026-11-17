-- DuckDB comes inside the dbt binary, so the worker reads it from the binary instead of a pin.
alter table environments drop column duckdb_version;
