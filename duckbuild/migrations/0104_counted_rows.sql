-- Rows recorded so far were dbt's rows_affected, which its DuckDB adapter reports as 0 for every model. The worker
-- now counts each table it builds; the old figures are dropped so nothing shows a count that was never true.
update run_nodes set detail = detail - 'rows' where detail ? 'rows';
