"""Changes to jobs and runs that both the UI and the API make, so the two can't drift apart.

Each records itself in the audit log under the person acting. `via` says how it arrived when it wasn't the UI,
e.g. {"via": "api", "token": "Claude Code", "tool": "run_job"}, so an agent's changes can be told from a person's.
"""

from datetime import UTC, datetime
from typing import Any

from duck_wrangler import audit, runs, schedules
from duck_wrangler.db import Conn


def record(
    conn: Conn,
    actor_id: int,
    action: str,
    target_type: str,
    target_id: str | int,
    detail: dict[str, Any] | None = None,
    via: dict[str, Any] | None = None,
) -> None:
    """Record a change in the audit log, with how it arrived when that wasn't the UI."""
    audit.record(conn, actor_id, action, target_type, target_id, {**(detail or {}), **(via or {})})


def start_job(conn: Conn, job_id: int, actor_id: int, via: dict[str, Any] | None = None) -> int:
    """Queue a run of a job as it's defined. It waits in its environment's queue like any other run."""
    run_id = runs.enqueue_job(conn, job_id, "manual", actor_id)
    record(conn, actor_id, "run.start", "run", run_id, {"job": job_id}, via)
    return run_id


def cancel_run(conn: Conn, run_id: int, actor_id: int, via: dict[str, Any] | None = None) -> str | None:
    """Cancel a queued run, or ask a running one to stop. Returns what happened, or None if it had finished."""
    status = runs.request_cancel(conn, run_id)
    if status:
        record(conn, actor_id, "run.cancel", "run", run_id, {}, via)
    return status


def set_job_enabled(
    conn: Conn, job: dict[str, Any], enabled: bool, actor_id: int, via: dict[str, Any] | None = None
) -> bool:
    """Stop a job from starting new runs, from any trigger, or let it again. Returns whether anything changed."""
    if job["enabled"] == enabled:
        return False
    conn.execute("update jobs set enabled = %s, updated_at = now() where id = %s", (enabled, job["id"]))
    record(
        conn,
        actor_id,
        "job.update",
        "job",
        job["id"],
        {"enabled": {"from": job["enabled"], "to": enabled}},
        via,
    )
    return True


def set_schedules_paused(
    conn: Conn, job: dict[str, Any], paused: bool, actor_id: int, via: dict[str, Any] | None = None
) -> bool:
    """Pause or resume all of a job's schedules at once, keeping each one and whether it's paused on its own.

    Resuming starts from now, so the job doesn't run for the times it was paused. Returns whether anything changed.
    """
    if job["schedules_paused"] == paused:
        return False
    conn.execute("update jobs set schedules_paused = %s where id = %s", (paused, job["id"]))
    for s in conn.execute(
        "select id, cron, timezone from job_schedules where job_id = %s and enabled", (job["id"],)
    ).fetchall():
        next_at = None if paused else schedules.next_run(s["cron"], s["timezone"], datetime.now(UTC))
        conn.execute("update job_schedules set next_run_at = %s where id = %s", (next_at, s["id"]))
    record(conn, actor_id, "schedules.pause" if paused else "schedules.resume", "job", job["id"], {}, via)
    return True


def set_schedule_paused(
    conn: Conn,
    schedule: dict[str, Any],
    job: dict[str, Any],
    paused: bool,
    actor_id: int,
    via: dict[str, Any] | None = None,
) -> bool:
    """Pause or resume one schedule. Resuming starts from now; while the job's schedules are all paused, it gets
    a next time only when they resume. Returns whether anything changed."""
    enabled = not paused
    if schedule["enabled"] == enabled:
        return False
    running = enabled and not job["schedules_paused"]
    next_at = (
        schedules.next_run(schedule["cron"], schedule["timezone"], datetime.now(UTC)) if running else None
    )
    conn.execute(
        "update job_schedules set enabled = %s, next_run_at = %s where id = %s",
        (enabled, next_at, schedule["id"]),
    )
    action = "schedule.resume" if enabled else "schedule.pause"
    record(conn, actor_id, action, "job", schedule["job_id"], {"schedule": schedule["id"]}, via)
    return True


def add_schedule(
    conn: Conn, job_id: int, cron: str, timezone: str, actor_id: int, via: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Add a schedule to a job. Raises ScheduleError if the cron or time zone isn't valid."""
    cron = schedules.validate_cron(cron)
    schedules.zone(timezone)
    paused = conn.execute("select schedules_paused from jobs where id = %s", (job_id,)).fetchone()
    next_at = schedules.next_run(cron, timezone, datetime.now(UTC))
    if next_at is None:
        raise schedules.ScheduleError("That schedule never runs.")
    row = conn.execute(
        "insert into job_schedules (job_id, cron, timezone, next_run_at) values (%s, %s, %s, %s) returning *",
        (job_id, cron, timezone, None if paused and paused["schedules_paused"] else next_at),
    ).fetchone()
    assert row is not None
    record(
        conn,
        actor_id,
        "schedule.create",
        "job",
        job_id,
        {"schedule": row["id"], "cron": cron, "timezone": timezone},
        via,
    )
    return row


def update_schedule(
    conn: Conn,
    schedule: dict[str, Any],
    job: dict[str, Any],
    cron: str,
    timezone: str,
    actor_id: int,
    via: dict[str, Any] | None = None,
) -> None:
    """Change a schedule in place. It keeps whether it's paused and takes its next time from the new expression."""
    cron = schedules.validate_cron(cron)
    schedules.zone(timezone)
    running = schedule["enabled"] and not job["schedules_paused"]
    next_at = schedules.next_run(cron, timezone, datetime.now(UTC))
    if next_at is None:
        raise schedules.ScheduleError("That schedule never runs.")
    conn.execute(
        "update job_schedules set cron = %s, timezone = %s, next_run_at = %s where id = %s",
        (cron, timezone, next_at if running else None, schedule["id"]),
    )
    record(
        conn,
        actor_id,
        "schedule.update",
        "job",
        schedule["job_id"],
        {
            "schedule": schedule["id"],
            "from": {"cron": schedule["cron"], "timezone": schedule["timezone"]},
            "to": {"cron": cron, "timezone": timezone},
        },
        via,
    )


def delete_schedule(
    conn: Conn, schedule: dict[str, Any], actor_id: int, via: dict[str, Any] | None = None
) -> None:
    conn.execute("delete from job_schedules where id = %s", (schedule["id"],))
    record(
        conn,
        actor_id,
        "schedule.delete",
        "job",
        schedule["job_id"],
        {"schedule": schedule["id"], "cron": schedule["cron"]},
        via,
    )


# The columns a job's form and the API set, in the order the SQL below takes them.
JOB_FIELDS = (
    "environment_id",
    "name",
    "steps",
    "defer_environment_id",
    "enabled",
    "on_pull_request",
    "pr_isolation",
    "on_merges_and_releases",
)


def create_job(
    conn: Conn,
    values: dict[str, Any],
    schedule: tuple[str, str, datetime] | None,
    actor_id: int,
    via: dict[str, Any] | None = None,
    environment_slug: str | None = None,
) -> int:
    """Save a new job, with a first schedule if it has one. Raises psycopg's UniqueViolation if its environment
    already has a job of that name, so call it inside a transaction."""
    job = conn.execute(
        "insert into jobs (environment_id, name, steps, defer_environment_id, enabled, on_pull_request,"
        " pr_isolation, on_merges_and_releases) values (%s, %s, %s, %s, %s, %s, %s, %s) returning id",
        tuple(values[k] for k in JOB_FIELDS),
    ).fetchone()
    assert job is not None
    if schedule is not None:
        conn.execute(
            "insert into job_schedules (job_id, cron, timezone, next_run_at) values (%s, %s, %s, %s)",
            (job["id"], *schedule),
        )
    record(
        conn,
        actor_id,
        "job.create",
        "job",
        job["id"],
        {
            **({"environment": environment_slug} if environment_slug else {}),
            **values,
            **({"schedule": schedule[0]} if schedule else {}),
        },
        via,
    )
    return job["id"]


def update_job(
    conn: Conn, job: dict[str, Any], values: dict[str, Any], actor_id: int, via: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Save a job's settings. Returns what changed, as {field: {from, to}}. Raises UniqueViolation like create_job.

    A job that deferred to the environment it was in keeps deferring to its own environment when it moves.
    """
    values = dict(values)
    if (
        values["environment_id"] not in (None, job["environment_id"])
        and values["defer_environment_id"] == job["environment_id"]
    ):
        values["defer_environment_id"] = values["environment_id"]
    conn.execute(
        "update jobs set environment_id = %s, name = %s, steps = %s, defer_environment_id = %s, enabled = %s,"
        " on_pull_request = %s, pr_isolation = %s, on_merges_and_releases = %s, updated_at = now() where id = %s",
        (*(values[k] for k in JOB_FIELDS), job["id"]),
    )
    changed = {k: {"from": job[k], "to": values[k]} for k in JOB_FIELDS if job[k] != values[k]}
    if changed:
        record(conn, actor_id, "job.update", "job", job["id"], changed, via)
    return changed


# Flights


def deploy_flights(
    conn: Conn, environment_id: int, trigger: str, actor_id: int | None, via: dict[str, Any] | None = None
) -> tuple[int, bool]:
    """Queue a deploy of a flights environment's flights. A deploy still waiting already covers the newest
    commit, so it's returned instead of queueing another. Returns the run and whether it's new."""
    waiting = conn.execute(
        "select id from runs where environment_id = %s and kind = 'deploy' and status = 'queued' order by id limit 1",
        (environment_id,),
    ).fetchone()
    if waiting:
        return waiting["id"], False
    run_id = runs.enqueue(
        conn, environment_id=environment_id, steps=[], trigger=trigger, triggered_by=actor_id, kind="deploy"
    )
    if actor_id is not None:
        record(conn, actor_id, "flights.deploy", "run", run_id, {"environment": environment_id}, via)
    return run_id, True


def start_flight(conn: Conn, flight: dict[str, Any], actor_id: int, via: dict[str, Any] | None = None) -> int:
    """Ask the worker to start a run of a flight in MotherDuck. Returns the run Duck Wrangler records for it."""
    row = conn.execute(
        "insert into flight_runs (flight_id, requested_by, started_by) values (%s, %s,"
        " (select display_name from users where id = %s)) returning id",
        (flight["id"], actor_id, actor_id),
    ).fetchone()
    assert row is not None
    conn.execute(f"notify {runs.NOTIFY_CHANNEL}")
    record(
        conn, actor_id, "flight.run", "flight", flight["id"], {"name": flight["name"], "run": row["id"]}, via
    )
    return row["id"]


def cancel_flight_run(
    conn: Conn, flight_run_id: int, actor_id: int, via: dict[str, Any] | None = None
) -> str | None:
    """Cancel a flight run that hasn't started yet, or ask MotherDuck to stop one. Returns the new status, or None
    if it had already finished."""
    row = conn.execute(
        "update flight_runs set"
        " status = case when status = 'requested' then 'cancelled' else status end,"
        " ended_at = case when status = 'requested' then now() else ended_at end,"
        " cancel_requested = status <> 'requested'"
        " where id = %s and status in ('requested', 'pending', 'running') returning status, flight_id",
        (flight_run_id,),
    ).fetchone()
    if row is None:
        return None
    conn.execute(f"notify {runs.NOTIFY_CHANNEL}")
    record(conn, actor_id, "flight.cancel", "flight", row["flight_id"], {"run": flight_run_id}, via)
    return row["status"]
