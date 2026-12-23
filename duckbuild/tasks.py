"""Queueing maintenance tasks: the work Duckbuild does for itself, apart from the runs of jobs.

A docs refresh parses an environment's project so its docs match the commit it follows. A cleanup drops what a
closed pull request's runs made. A removal deletes the guides and dives an admin said to, once they've left the
repository. Tasks go through the same worker as runs and wait in the same queues, so nothing is dropped
under a build, but they're numbered on their own and listed on their environment's page, not with the runs.
"""

from duckbuild import runs, steps
from duckbuild.db import Conn

FINISHED = runs.FINISHED
NAMES = {"docs": "Refresh Docs", "cleanup": "Pull Request Cleanup", "removal": "Delete Guides and Dives"}


def enqueue(
    conn: Conn,
    *,
    environment_id: int,
    kind: str,
    trigger: str,
    triggered_by: int | None = None,
    pr_number: int | None = None,
    schema_override: str | None = None,
    database_override: str | None = None,
) -> int:
    row = conn.execute(
        "insert into tasks (environment_id, project_id, kind, trigger, triggered_by, pr_number, schema_override,"
        " database_override)"
        " select e.id, e.project_id, %s, %s, %s, %s, %s, %s from environments e where e.id = %s returning id",
        (kind, trigger, triggered_by, pr_number, schema_override, database_override, environment_id),
    ).fetchone()
    assert row is not None
    # Wakes an idle worker; delivered when this transaction commits.
    conn.execute(f"notify {runs.NOTIFY_CHANNEL}")
    return row["id"]


def docs_waiting(conn: Conn, environment_id: int) -> tuple[str, int] | None:
    """What will already render the environment's docs from the newest commit, if anything: a docs refresh or a
    run there that's still waiting, as ("task" or "run", its id). A run waiting checks out the newest commit too,
    and a dbt run writes the manifest the docs are built from."""
    task = conn.execute(
        "select id from tasks where environment_id = %s and kind = 'docs' and status = 'queued' order by id limit 1",
        (environment_id,),
    ).fetchone()
    if task:
        return "task", task["id"]
    run = conn.execute(
        "select r.id from runs r where r.environment_id = %s and r.status = 'queued' and r.kind = 'job'"
        f" and r.pr_number is null and {steps.HAS_DBT_SQL} order by r.id limit 1",
        (environment_id,),
    ).fetchone()
    return ("run", run["id"]) if run else None


def docs_refreshing(conn: Conn, environment_id: int) -> tuple[str, int] | None:
    """The docs refresh waiting or running in the environment, if there is one, as refresh_docs returns it."""
    row = conn.execute(
        "select id from tasks where environment_id = %s and kind = 'docs' and status in ('queued', 'running')"
        " order by id desc limit 1",
        (environment_id,),
    ).fetchone()
    return ("task", row["id"]) if row else None


def status(conn: Conn, environment_id: int, what: str, id: int) -> str | None:
    """The status of what refresh_docs returned, or None if the environment has no such task or run."""
    table = "tasks" if what == "task" else "runs"
    row = conn.execute(
        f"select status::text as status from {table} where id = %s and environment_id = %s",
        (id, environment_id),
    ).fetchone()
    return row["status"] if row else None


def page(conn: Conn, what: str, id: int) -> str:
    """Where to follow what docs_waiting or refresh_docs returned: a task's page, or a run's."""
    return f"/tasks/{id}" if what == "task" else runs.numbered(conn, id)["path"]


def refresh_docs(
    conn: Conn, environment_id: int, trigger: str, triggered_by: int | None = None
) -> tuple[str, int]:
    """Queue a docs refresh, unless something waiting already covers it. Returns what will do it."""
    return docs_waiting(conn, environment_id) or (
        "task",
        enqueue(conn, environment_id=environment_id, kind="docs", trigger=trigger, triggered_by=triggered_by),
    )


def request_cancel(conn: Conn, task_id: int) -> str | None:
    """Cancel a queued task now, or ask the worker to stop a running one. Returns the new status."""
    row = conn.execute(
        "update tasks set status = case when status = 'queued' then 'cancelled'::run_status else status end,"
        " finished_at = case when status = 'queued' then now() else finished_at end,"
        " cancel_requested = true"
        " where id = %s and status in ('queued', 'running') returning status::text as status",
        (task_id,),
    ).fetchone()
    return row["status"] if row else None
