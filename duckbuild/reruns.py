"""Running a finished run again: from its page or the API, from GitHub's Re-run button, or once what blocked it is
fixed.

A pull request's run builds the pull request's newest commit into its own database or schemas and reports to the pull
request, as a push would, so nobody has to push an empty commit. A job's run uses the job's steps as they are now, so
a fixed job can be tried again. A custom run runs its command again, deferring where it did.

A run that didn't succeed picks up at the step it stopped at, so a failed build doesn't load everything again,
and a Run Flights step runs only the flights that didn't succeed. A dbt step runs only the nodes that didn't, with `dbt retry`, while the
commit is the same. A pull
request's starts over: its report covers the whole run, and its flights that haven't changed don't run again anyway.
"""

from typing import Any

from duckbuild import checks, ci, landings, runs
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


def _same(kept: dict[str, Any], step: dict[str, Any]) -> bool:
    """Whether a run's step is this one of its job's, which the run may have fitted to what flights loaded."""
    asked = job_steps.run_args(step)
    if kept["kind"] != step["kind"]:
        return False
    if kept["args"] == asked:
        return True
    sources = [a for a in kept["args"] if a.startswith("source:") and a not in asked]
    return bool(sources) and kept["args"] in (landings.narrow(asked, sources), landings.widen(asked, sources))


def _split(
    conn: Conn, run: dict[str, Any], planned: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any] | None]:
    """The steps a run finished before the one it stopped at, those of `planned` left to run, and the step it
    stopped at, if that's the first of them. Everything is left when it succeeded, or when the steps it finished aren't the ones `planned` starts with any more."""
    if run["status"] == "success":
        return [], planned, None
    kept = conn.execute(
        "select position, kind, args, status::text as status, exit_code, started_at, finished_at,"
        " coalesce(from_run_id, run_id) as from_run_id from run_steps where run_id = %s order by position",
        (run["id"],),
    ).fetchall()
    stopped = next((i for i, s in enumerate(kept) if s["status"] in ("failed", "error", "cancelled")), None)
    if stopped is None:
        # It stopped between steps, as a blocked run does.
        stopped = next((i for i, s in enumerate(kept) if s["status"] != "success"), len(kept))
    # Packages are installed in each run's own checkout, so that's never done already.
    done = [s for s in kept[:stopped] if s["args"][:1] != ["deps"]]
    left = list(planned)
    for step in done:
        while left and job_steps.run_args(left[0])[:1] == ["deps"]:
            left.pop(0)
        if not left or not _same(step, left.pop(0)):
            return [], planned, None
    if not left:
        return [], planned, None
    at = kept[stopped] if stopped < len(kept) else None
    if at and not (_same(at, left[0]) or at["kind"] == left[0]["kind"] == job_steps.RUN_FLIGHTS):
        at = None  # It has been changed since.
    # Without a finished step, what's left is everything, a step that installs packages included.
    return done, left if done else planned, at


def _carry(
    conn: Conn, run: dict[str, Any], new_id: int, done: list[dict[str, Any]], at: dict[str, Any] | None
) -> None:
    """Give a new run what the steps, flights and nodes it doesn't run again did. `at` is the step it picks up at."""
    flights = at if at and at["kind"] == job_steps.RUN_FLIGHTS else None
    if flights or any(s["kind"] == job_steps.RUN_FLIGHTS for s in done):
        # So its build knows what they loaded. Its first step leaves out those that
        # succeeded in the step it picks up at, or that one left out itself.
        conn.execute(
            "insert into run_flight_runs (run_id, flight_run_id, carried)"
            " select %s, x.id, %s::integer is not null and (w.carried or coalesce(w.step = %s, false)) from run_flight_runs w"
            " join flight_runs x on x.id = w.flight_run_id where w.run_id = %s and x.status = 'succeeded'",
            (new_id, step := flights["position"] if flights else None, step, run["id"]),
        )
    if at and at["kind"] == job_steps.DBT and at["status"] == "failed" and job_steps.retries(at["args"]):
        conn.execute(
            "update run_steps set retry_run_id = %s, retry_step = %s where run_id = %s and position = %s",
            (run["id"], at["position"], new_id, len(done) + 1),
        )
    if any(s["kind"] == job_steps.DBT for s in done):
        # What has landed since isn't in what those steps built.
        conn.execute("update runs set landed_until = %s where id = %s", (run["landed_until"], new_id))


def start(conn: Conn, run_id: int, triggered_by: int | None) -> int:
    """Queue a finished run again, from the step it stopped at if it didn't succeed. Returns the new run's id."""
    run = conn.execute(
        "select r.*, pr.head_sha from runs r"
        " left join pull_requests pr on pr.project_id = r.project_id and pr.number = r.pr_number where r.id = %s",
        (run_id,),
    ).fetchone()
    if run is None:
        raise LookupError(f"No run {run_id}")
    if run["job_id"] is not None:
        if run["pr_number"] is None:
            job = conn.execute("select steps from jobs where id = %s", (run["job_id"],)).fetchone()
            assert job is not None
            done, left, at = _split(conn, run, job["steps"])
            new_id = runs.enqueue(
                conn,
                environment_id=run["environment_id"],
                steps=left,
                trigger="manual",
                triggered_by=triggered_by,
                job_id=run["job_id"],
                done=done,
            )
            _carry(conn, run, new_id, done, at)
            return new_id
        return ci.enqueue_build(
            conn, run["job_id"], run["pr_number"], run["head_sha"], run["installation_id"], triggered_by
        )
    kept = conn.execute(
        "select kind, args from run_steps where run_id = %s order by position", (run_id,)
    ).fetchall()
    # A run of flights was narrowed to what they loaded that time, so it starts again from what was asked for.
    steps: list[dict[str, Any]] = (
        job_steps.flight_steps(run["flight_command"])
        if run["flight_command"]
        else [job_steps.record(job_steps.run_line(s["kind"], s["args"])) for s in kept]
    )
    done, left, at = _split(conn, run, steps) if run["pr_number"] is None else ([], steps, None)
    new_id = runs.enqueue(
        conn,
        environment_id=run["environment_id"],
        steps=left,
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
        done=done,
    )
    _carry(conn, run, new_id, done, at)
    return new_id
