"""Copying finished runs, flight runs and metric queries to the duckbuild database in MotherDuck, as the connection of the project's chosen
environment.

Each batch replaces its runs' rows (delete, then insert, in one transaction), so copying a run again, after a retry
or a change of connection and back, never doubles it. The rows go through local temporary tables and in with one
INSERT … SELECT per table, rather than a round trip per row. A column added here is added to a table that's already
there; a migration that clears history_copied_to copies the rows again to fill it in.
"""

import logging
from typing import Any

import duckdb

from duckbuild import history
from duckbuild.worker.errors import RunError

log = logging.getLogger(__name__)

# Column name and DuckDB type, in order, for each table.
TABLES: dict[str, list[tuple[str, str]]] = {
    "runs": [
        ("run_id", "BIGINT"),
        ("project", "VARCHAR"),
        ("environment", "VARCHAR"),
        ("job_id", "BIGINT"),
        ("job", "VARCHAR"),
        ("kind", "VARCHAR"),
        ("trigger", "VARCHAR"),
        ("status", "VARCHAR"),
        ("git_ref", "VARCHAR"),
        ("git_sha", "VARCHAR"),
        ("pr_number", "INTEGER"),
        ("dbt_version", "VARCHAR"),
        ("duckdb_version", "VARCHAR"),
        ("queued_at", "TIMESTAMPTZ"),
        ("started_at", "TIMESTAMPTZ"),
        ("finished_at", "TIMESTAMPTZ"),
        ("seconds", "DOUBLE"),
        ("error", "VARCHAR"),
    ],
    "run_steps": [
        ("run_id", "BIGINT"),
        ("position", "INTEGER"),
        ("command", "VARCHAR"),
        ("status", "VARCHAR"),
        ("exit_code", "INTEGER"),
        ("started_at", "TIMESTAMPTZ"),
        ("finished_at", "TIMESTAMPTZ"),
    ],
    "run_nodes": [
        ("run_id", "BIGINT"),
        ("step", "INTEGER"),
        ("unique_id", "VARCHAR"),
        ("resource_type", "VARCHAR"),
        ("status", "VARCHAR"),
        ("seconds", "DOUBLE"),
        ("message", "VARCHAR"),
        ("failures", "BIGINT"),
        ("rows_affected", "BIGINT"),
        ("relation", "VARCHAR"),
    ],
    "flight_runs": [
        ("flight_run_id", "BIGINT"),
        ("project", "VARCHAR"),
        ("environment", "VARCHAR"),
        ("flight", "VARCHAR"),
        ("run_number", "BIGINT"),
        ("status", "VARCHAR"),
        ("trigger", "VARCHAR"),
        ("flight_version", "INTEGER"),
        ("started_by", "VARCHAR"),
        ("queued_at", "TIMESTAMPTZ"),
        ("started_at", "TIMESTAMPTZ"),
        ("finished_at", "TIMESTAMPTZ"),
        ("seconds", "DOUBLE"),
        ("exit_code", "INTEGER"),
        ("error", "VARCHAR"),
    ],
    "metric_queries": [
        ("query_id", "BIGINT"),
        ("project", "VARCHAR"),
        ("environment", "VARCHAR"),
        ("tool", "VARCHAR"),
        ("metrics", "VARCHAR[]"),
        ("dimension", "VARCHAR"),
        ("saved_query", "VARCHAR"),
        ("token", "VARCHAR"),
        ("run_by", "VARCHAR"),
        ("run_by_kind", "VARCHAR"),
        ("row_count", "INTEGER"),
        ("seconds", "DOUBLE"),
        ("error", "VARCHAR"),
        ("queried_at", "TIMESTAMPTZ"),
    ],
}
# The column each table's rows are replaced by: a batch's runs, its flight runs or its metric queries.
KEYS = {
    "runs": "run_id",
    "run_steps": "run_id",
    "run_nodes": "run_id",
    "flight_runs": "flight_run_id",
    "metric_queries": "query_id",
}


def write(conn: duckdb.DuckDBPyConnection, batch: dict[str, list[dict[str, Any]]], database: str) -> None:
    """Create the database and its tables if they're missing, and replace the batch's runs in them."""
    attached = conn.execute("select 1 from duckdb_databases() where database_name = ?", [database]).fetchone()
    if not attached:
        conn.execute(f'create database if not exists "{database}"')
    ids = {
        "run_id": [r["run_id"] for r in batch["runs"]],
        "flight_run_id": [r["flight_run_id"] for r in batch.get("flight_runs", [])],
        "query_id": [r["query_id"] for r in batch.get("metric_queries", [])],
    }
    existing: dict[str, set[str]] = {}
    for table, column in conn.execute(
        "select table_name, column_name from duckdb_columns() where database_name = ? and schema_name = 'main'",
        [database],
    ).fetchall():
        existing.setdefault(table, set()).add(column)
    for table, columns in TABLES.items():
        spec = ", ".join(f'"{c}" {t}' for c, t in columns)
        if table not in existing:
            conn.execute(f'create table if not exists "{database}".main."{table}" ({spec})')
        # A column added since the table was made goes on its end; rows go in by name, so its place doesn't matter.
        for c, t in columns:
            if table in existing and c not in existing[table]:
                conn.execute(f'alter table "{database}".main."{table}" add column if not exists "{c}" {t}')
        conn.execute(f'create or replace temp table "staged_{table}" ({spec})')
        rows = [tuple(row.get(c) for c, _ in columns) for row in batch.get(table, [])]
        if rows:
            marks = ", ".join("?" for _ in columns)
            conn.executemany(f'insert into "staged_{table}" values ({marks})', rows)
    conn.execute("begin")
    try:
        for table in TABLES:
            conn.execute(
                f'delete from "{database}".main."{table}" where "{KEYS[table]}" in (select unnest(?::bigint[]))',
                [ids[KEYS[table]]],
            )
            conn.execute(f'insert into "{database}".main."{table}" by name select * from "staged_{table}"')
        conn.execute("commit")
    except BaseException:
        conn.execute("rollback")
        raise


def copy_batch(token: str, batch: dict[str, list[dict[str, Any]]], work_dir: Any) -> None:
    from duckbuild.worker.motherduck import connect

    with connect(token, work_dir) as conn:
        try:
            write(conn, batch, history.DATABASE)
        except duckdb.Error as e:
            raise RunError(f"Couldn't write to {history.DATABASE}: {str(e).splitlines()[0][:300]}") from e


def copy_pending(worker: Any) -> int:
    """Copy a batch of each project's finished runs, flight runs and metric queries that aren't in its duckbuild
    yet. Returns how many."""
    copied = 0
    with worker.connect() as conn:
        projects = conn.execute(
            "select p.id, e.connection_id as history_connection_id from projects p"
            " join environments e on e.id = p.history_environment_id where e.connection_id is not null"
            f" and (p.history_error_at is null or p.history_error_at < now() - interval '{history.RETRY_AFTER}')"
            " and (exists (select 1 from runs r where r.project_id = p.id and r.finished_at is not null"
            "              and r.history_copied_to is distinct from e.connection_id)"
            "  or exists (select 1 from flight_runs fr join flights f on f.id = fr.flight_id"
            "             join environments fe on fe.id = f.environment_id where fe.project_id = p.id"
            f"            and fr.status in {history.FINISHED_FLIGHT_RUNS}"
            "             and fr.history_copied_to is distinct from e.connection_id)"
            "  or exists (select 1 from semantic_queries q where q.project_id = p.id"
            "             and q.history_copied_to is distinct from e.connection_id))"
            " order by p.id"
        ).fetchall()
        for project in projects:
            batch = history.waiting(conn, project["id"], project["history_connection_id"])
            if not any(batch[t] for t in ("runs", "flight_runs", "metric_queries")):
                continue
            try:
                token = worker._connection_token(conn, project["history_connection_id"])
                worker.copy_history(token, batch, worker.settings.work_dir)
            except RunError as e:
                history.mark_failed(conn, project["id"], str(e))
                continue
            except Exception as e:
                log.exception("Copying run history for project %s failed unexpectedly", project["id"])
                history.mark_failed(conn, project["id"], f"Internal error: {type(e).__name__}")
                continue
            history.mark_copied(conn, project["id"], project["history_connection_id"], batch)
            copied += len(batch["runs"]) + len(batch["flight_runs"]) + len(batch["metric_queries"])
    return copied
