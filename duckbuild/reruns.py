"""Running a finished run again: from its page or the API, from GitHub's Re-run button, or once what blocked it is
fixed.

A pull request's run builds the pull request's newest commit into its own database or schemas and reports to the pull
request, as a push would, so nobody has to push an empty commit. A job's run uses the job's steps as they are now, so
a fixed job can be tried again. A custom run runs its command again, deferring where it did.
"""

from typing import Any

from duckbuild import checks, ci, runs
from duckbuild import steps as job_steps
from duckbuild.db import Conn


def blocker(conn: Conn, run_id: int) -> str | None:
    """Why a run can't be run again now, in a sentence, or None if it can.

    Only a pull request's latest run of each job can be: a newer one has replaced the others.
    """
    run = conn.execute(
        "select r.project_id, r.kind, r.job_id, r.custom, r.pr_number, r.status::text as status, pr.state, e.name, e.active,"
        " exists (select 1 from runs x where x.project_id = r.project_id and x.pr_number = r.pr_number"
        "   and x.environment_id = r.environment_id and x.kind = r.kind"
        "   and x.job_id is not distinct from r.job_id and x.id > r.id) as replaced"
        " from runs r join environments e on e.id = r.environment_id"
        " left join pull_requests pr on pr.project_id = r.project_id and pr.number = r.pr_number"
        " where r.id = %s",
        (run_id,),
    ).fetchone()
    if run is None or run["kind"] not in ci.PR_KINDS:
        return "Only a job's run can be rerun."
    if run["kind"] == "job" and run["job_id"] is None and not run["custom"]:
        return "The run's job has been deleted."
    if run["status"] not in runs.FINISHED:
        return "The run hasn't finished yet."
    if not run["active"]:
        return f"{run['name']} is inactive. Reactivate it to run anything there."
    if blocker := checks.project_run_blocker(conn, run["project_id"]):
        return checks.blocker_sentence(blocker)
    if run["pr_number"] is not None:
        if run["state"] != "open":
            return "The pull request is closed."
        if run["replaced"]:
            return "A newer run has replaced this one, so only that one can be rerun."
    return None


def start(conn: Conn, run_id: int, triggered_by: int | None) -> int:
    """Queue a finished run again. Returns the new run's id."""
    run = conn.execute(
        "select r.*, pr.head_sha from runs r"
        " left join pull_requests pr on pr.project_id = r.project_id and pr.number = r.pr_number where r.id = %s",
        (run_id,),
    ).fetchone()
    if run is None:
        raise LookupError(f"No run {run_id}")
    if run["job_id"] is not None:
        if run["pr_number"] is None:
            return runs.enqueue_job(conn, run["job_id"], "manual", triggered_by)
        return ci.enqueue_build(
            conn, run["job_id"], run["pr_number"], run["head_sha"], run["installation_id"], triggered_by
        )
    kept = conn.execute(
        "select kind, args from run_steps where run_id = %s order by position", (run_id,)
    ).fetchall()
    # A run of flights was narrowed to what they loaded that time, so it starts again from what was asked for.
    steps: list[Any] = (
        job_steps.flight_steps(run["flight_command"])
        if run["flight_command"]
        else [job_steps.record(job_steps.run_line(s["kind"], s["args"])) for s in kept]
    )
    return runs.enqueue(
        conn,
        environment_id=run["environment_id"],
        steps=steps,
        trigger="ci" if run["pr_number"] is not None else "manual",
        triggered_by=triggered_by,
        kind=run["kind"],
        pr_number=run["pr_number"],
        pr_sha=run["head_sha"],
        schema_override=run["schema_override"],
        database_override=run["database_override"],
        installation_id=run["installation_id"],
        custom=run["custom"],
        flight_command=run["flight_command"],
    )
