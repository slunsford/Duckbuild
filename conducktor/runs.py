"""Queueing runs. The web app, the scheduler and webhooks all start runs through here."""

from typing import Any

from conducktor.db import Conn

NOTIFY_CHANNEL = "conducktor_runs"
FINISHED = ("success", "failed", "error", "cancelled")


def job_args(job: dict[str, Any]) -> list[str]:
    """The selection arguments a job adds after its dbt command."""
    args: list[str] = []
    if job.get("select_spec"):
        args += ["--select", *job["select_spec"].split()]
    if job.get("exclude_spec"):
        args += ["--exclude", *job["exclude_spec"].split()]
    if job.get("full_refresh"):
        args.append("--full-refresh")
    return args


def enqueue_job(conn: Conn, job_id: int, trigger: str, triggered_by: int | None = None) -> int:
    job = conn.execute("select *, command::text as command from jobs where id = %s", (job_id,)).fetchone()
    if job is None:
        raise LookupError(f"No job {job_id}")
    return enqueue(
        conn,
        environment_id=job["environment_id"],
        command=job["command"],
        args=job_args(job),
        trigger=trigger,
        triggered_by=triggered_by,
        job_id=job_id,
    )


def enqueue(
    conn: Conn,
    *,
    environment_id: int,
    command: str,
    args: list[str],
    trigger: str,
    triggered_by: int | None = None,
    job_id: int | None = None,
) -> int:
    row = conn.execute(
        "insert into runs (environment_id, job_id, command, args, trigger, triggered_by)"
        " values (%s, %s, %s, %s, %s, %s) returning id",
        (environment_id, job_id, command, args, trigger, triggered_by),
    ).fetchone()
    assert row is not None
    # Wakes an idle worker; delivered when this transaction commits.
    conn.execute(f"notify {NOTIFY_CHANNEL}")
    return row["id"]


def request_cancel(conn: Conn, run_id: int) -> str | None:
    """Cancel a queued run now, or ask the worker to stop a running one. Returns the new status."""
    row = conn.execute(
        "update runs set status = case when status = 'queued' then 'cancelled'::run_status else status end,"
        " finished_at = case when status = 'queued' then now() else finished_at end,"
        " cancel_requested = true"
        " where id = %s and status in ('queued', 'running') returning status::text as status",
        (run_id,),
    ).fetchone()
    return row["status"] if row else None
