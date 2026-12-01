"""Queueing runs. The web app, the scheduler and webhooks all start runs through here."""

from duckbuild import steps
from duckbuild.db import Conn

NOTIFY_CHANNEL = "duckbuild_runs"
FINISHED = ("success", "failed", "error", "cancelled", "blocked")


def enqueue_job(conn: Conn, job_id: int, trigger: str, triggered_by: int | None = None) -> int:
    job = conn.execute("select environment_id, steps from jobs where id = %s", (job_id,)).fetchone()
    if job is None:
        raise LookupError(f"No job {job_id}")
    return enqueue(
        conn,
        environment_id=job["environment_id"],
        steps=[steps.parse(line) for line in job["steps"]],
        trigger=trigger,
        triggered_by=triggered_by,
        job_id=job_id,
    )


def enqueue(
    conn: Conn,
    *,
    environment_id: int,
    steps: list[list[str]],
    trigger: str,
    triggered_by: int | None = None,
    job_id: int | None = None,
    kind: str = "dbt",
    pr_number: int | None = None,
    pr_sha: str | None = None,
    schema_override: str | None = None,
    database_override: str | None = None,
    installation_id: int | None = None,
) -> int:
    """Queue a run of the given steps, each the arguments after `dbt`.

    A pull request run builds `pr_sha` into `database_override` or `schema_override` instead of what the
    environment follows. A cleanup run has no steps: it drops what those name, which for a database is only
    one Duckbuild recorded making.
    """
    if not steps and kind == "dbt":
        raise ValueError("A run needs at least one step.")
    row = conn.execute(
        "insert into runs (environment_id, project_id, job_id, trigger, triggered_by, kind, pr_number, pr_sha,"
        " schema_override, database_override, installation_id)"
        " select e.id, e.project_id, %s::bigint, %s::text, %s::bigint, %s::text, %s::integer, %s::text,"
        " %s::text, %s::text, %s::bigint from environments e where e.id = %s"
        " returning id",
        (
            job_id,
            trigger,
            triggered_by,
            kind,
            pr_number,
            pr_sha,
            schema_override,
            database_override,
            installation_id,
            environment_id,
        ),
    ).fetchone()
    assert row is not None
    with conn.cursor() as cur:
        cur.executemany(
            "insert into run_steps (run_id, position, args) values (%s, %s, %s)",
            [(row["id"], i, args) for i, args in enumerate(steps, start=1)],
        )
    # Wakes an idle worker; delivered when this transaction commits.
    conn.execute(f"notify {NOTIFY_CHANNEL}")
    return row["id"]


def rerun(conn: Conn, run_id: int, triggered_by: int | None) -> int:
    """Run a finished dbt run again with the same steps, started by a person.

    A pull request's run builds the same commit into the same place, and reports to the pull request as before.
    Any other run starts manually; a job's run picks up what has landed since, as any of its runs does.
    """
    run = conn.execute("select * from runs where id = %s", (run_id,)).fetchone()
    if run is None:
        raise LookupError(f"No run {run_id}")
    run_steps = conn.execute(
        "select args from run_steps where run_id = %s order by position", (run_id,)
    ).fetchall()
    return enqueue(
        conn,
        environment_id=run["environment_id"],
        steps=[s["args"] for s in run_steps],
        trigger="ci" if run["pr_number"] is not None else "manual",
        triggered_by=triggered_by,
        job_id=run["job_id"],
        pr_number=run["pr_number"],
        pr_sha=run["pr_sha"],
        schema_override=run["schema_override"],
        database_override=run["database_override"],
        installation_id=run["installation_id"],
    )


def request_cancel(conn: Conn, run_id: int) -> str | None:
    """Cancel a queued run now, or ask the worker to stop a running one. Returns the new status."""
    row = conn.execute(
        "update runs set status = case when status = 'queued' then 'cancelled'::run_status else status end,"
        " finished_at = case when status = 'queued' then now() else finished_at end,"
        " cancel_requested = true"
        " where id = %s and status in ('queued', 'running') returning status::text as status",
        (run_id,),
    ).fetchone()
    if row and row["status"] == "cancelled":
        conn.execute(
            "update run_steps set status = 'cancelled' where run_id = %s and status = 'pending'", (run_id,)
        )
    return row["status"] if row else None
