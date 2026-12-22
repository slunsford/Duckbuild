"""Queueing runs. The web app, the scheduler and webhooks all start runs through here."""

from typing import Any

from duckbuild import steps as job_steps
from duckbuild.db import Conn

NOTIFY_CHANNEL = "duckbuild_runs"
# What a run keeps of a step an earlier one finished.
DONE_COLUMNS = ("kind", "args", "status", "exit_code", "started_at", "finished_at", "from_run_id")
FINISHED = ("success", "failed", "error", "cancelled", "blocked")


class InactiveEnvironment(ValueError):
    """Nothing runs in an inactive environment. Maintenance tasks, such as a pull request's cleanup, still do."""

    def __init__(self, name: str):
        super().__init__(f"{name} is inactive. Reactivate it to run anything there.")


def path(project_slug: str, number: int) -> str:
    """A run's page: under its project, by its number there."""
    return f"/{project_slug}/runs/{number}"


def numbered(conn: Conn, run_id: int) -> dict[str, Any]:
    """A run's number and its page, for what knows only its id."""
    row = conn.execute(
        "select r.number, p.slug as project_slug from runs r join projects p on p.id = r.project_id where r.id = %s",
        (run_id,),
    ).fetchone()
    if row is None:
        raise LookupError(f"No run {run_id}")
    return {"number": row["number"], "path": path(row["project_slug"], row["number"])}


def enqueue_job(conn: Conn, job_id: int, trigger: str, triggered_by: int | None = None) -> int:
    job = conn.execute("select environment_id, steps from jobs where id = %s", (job_id,)).fetchone()
    if job is None:
        raise LookupError(f"No job {job_id}")
    return enqueue(
        conn,
        environment_id=job["environment_id"],
        steps=job["steps"],
        trigger=trigger,
        triggered_by=triggered_by,
        job_id=job_id,
    )


def enqueue(
    conn: Conn,
    *,
    environment_id: int,
    steps: list[list[str] | dict[str, Any]],
    trigger: str,
    triggered_by: int | None = None,
    job_id: int | None = None,
    kind: str = "job",
    pr_number: int | None = None,
    pr_sha: str | None = None,
    schema_override: str | None = None,
    database_override: str | None = None,
    installation_id: int | None = None,
    custom: bool = False,
    flight_command: str | None = None,
    done: list[dict[str, Any]] | None = None,
) -> int:
    """Queue a run of the given steps, each the arguments after `dbt` or a step as a job keeps it.

    A pull request run builds `pr_sha` into `database_override` or `schema_override` instead of what the
    environment follows. A cleanup run has no steps: it drops what those name, which for a database is only
    one Duckbuild recorded making. A custom run is steps a person asked for, run without a job.
    `flight_command` is what one that runs flights was asked for as. `done` are the steps before these that an earlier
    run finished, as `run_steps` rows: they're listed on the run and not run again.
    """
    if not steps and kind == "job":
        raise ValueError("A run needs at least one step.")
    env = conn.execute("select name, active from environments where id = %s", (environment_id,)).fetchone()
    if env and not env["active"]:
        raise InactiveEnvironment(env["name"])
    # The database numbers it in its project (migration 0108).
    row = conn.execute(
        "insert into runs (environment_id, project_id, job_id, trigger, triggered_by, kind, pr_number, pr_sha,"
        " schema_override, database_override, installation_id, custom, flight_command)"
        " select e.id, e.project_id, %s::bigint, %s::text, %s::bigint, %s::text, %s::integer, %s::text,"
        " %s::text, %s::text, %s::bigint, %s::boolean, %s::text from environments e where e.id = %s"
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
            custom,
            flight_command,
            environment_id,
        ),
    ).fetchone()
    assert row is not None
    done = done or []
    with conn.cursor() as cur:
        cur.executemany(
            f"insert into run_steps (run_id, position, {', '.join(DONE_COLUMNS)})"
            " values (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            [(row["id"], i, *(s[c] for c in DONE_COLUMNS)) for i, s in enumerate(done, start=1)],
        )
        cur.executemany(
            "insert into run_steps (run_id, position, kind, args) values (%s, %s, %s, %s)",
            [(row["id"], i, *_step(step)) for i, step in enumerate(steps, start=len(done) + 1)],
        )
    # Wakes an idle worker; delivered when this transaction commits.
    conn.execute(f"notify {NOTIFY_CHANNEL}")
    return row["id"]


def _step(step: list[str] | dict[str, Any]) -> tuple[str, list[str]]:
    """A step's kind and dbt arguments."""
    if isinstance(step, list):
        return job_steps.DBT, step
    return step["kind"], job_steps.run_args(step)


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


def waiting_for(conn: Conn, run_id: int) -> dict[str, Any] | None:
    """What a running run is waiting behind: {run_id, run_number} (None for a maintenance task), or None if it isn't
    waiting. Queues are an environment's, so that run is in the same project."""
    return conn.execute(
        "select a.run_id, (select number from runs where id = a.run_id) as run_number from queue_places p join queue_places a on a.environment_id = p.environment_id"
        " and a.queue = p.queue and a.id <> p.id and (a.holding or a.id < p.id)"
        " where p.run_id = %s and not p.holding order by a.holding desc, a.id limit 1",
        (run_id,),
    ).fetchone()
