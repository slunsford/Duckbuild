"""Changes to jobs and runs that both the UI and the API make, so the two can't drift apart.

Each records itself in the audit log under the person acting. `via` says how it arrived when it wasn't the UI,
e.g. {"via": "api", "token": "Claude Code", "tool": "run_job"}, so an agent's changes can be told from a person's.
"""

from datetime import UTC, datetime
from typing import Any

from psycopg.types.json import Jsonb

from duckbuild import audit, diffs, job_types, reruns, runs, schedules, steps, tasks
from duckbuild.db import Conn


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


class CantRunCommand(ValueError):
    """Why a custom run can't start, by the field at fault: command, environment or defer_to."""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


def run_command(
    conn: Conn,
    environment_id: int,
    command: str,
    defer_environment_id: int | None,
    actor_id: int,
    via: dict[str, Any] | None = None,
) -> int:
    """Queue a custom run: one dbt command, typed as it would be after `dbt`, run once in an environment without
    a job. It defers to another environment of the same project when one is given. Raises CantRunCommand."""
    env = conn.execute(
        "select project_id, target_database from environments where id = %s", (environment_id,)
    ).fetchone()
    if env is None or not env["target_database"]:
        raise CantRunCommand("environment", "Choose an environment with a target database.")
    if defer_environment_id is not None:
        defer = conn.execute(
            "select 1 from environments where id = %s and project_id = %s and target_database is not null",
            (defer_environment_id, env["project_id"]),
        ).fetchone()
        if defer is None:
            raise CantRunCommand(
                "defer_to",
                "Choose another environment of the same project with a target database, or don't defer.",
            )
    try:
        args = steps.parse(command)
    except steps.StepError as e:
        raise CantRunCommand("command", str(e)) from None
    run_id = runs.enqueue(
        conn,
        environment_id=environment_id,
        steps=[args],
        trigger="manual",
        triggered_by=actor_id,
        custom=True,
        defer_environment_id=defer_environment_id,
    )
    record(conn, actor_id, "run.start", "run", run_id, {"command": steps.normalize(command)}, via)
    return run_id


def cancel_run(conn: Conn, run_id: int, actor_id: int, via: dict[str, Any] | None = None) -> str | None:
    """Cancel a queued run, or ask a running one to stop. Returns what happened, or None if it had finished."""
    status = runs.request_cancel(conn, run_id)
    if status:
        record(conn, actor_id, "run.cancel", "run", run_id, {}, via)
    return status


class CantRerun(ValueError):
    """Why a run can't be run again, as a sentence."""


def rerun(conn: Conn, run_id: int, actor_id: int, via: dict[str, Any] | None = None) -> int:
    """Queue a finished run again. Returns the new run's id. Raises CantRerun with the reason."""
    # One at a time, so a double click doesn't build a pull request twice.
    conn.execute("select 1 from runs where id = %s for update", (run_id,))
    if (reason := reruns.blocker(conn, run_id)) is not None:
        raise CantRerun(reason)
    new_id = reruns.start(conn, run_id, actor_id)
    record(conn, actor_id, "run.rerun", "run", new_id, {"rerun_of": run_id}, via)
    return new_id


class CantSave(ValueError):
    """Why a diff can't be saved to MotherDuck, as a sentence."""


def save_diff(conn: Conn, run_id: int, actor_id: int, via: dict[str, Any] | None = None) -> int:
    """Queue a run that writes a pull request run's data diff to MotherDuck. Returns the save run's id: the one
    already waiting, if there is one. Raises CantSave with the reason."""
    if (pending := diffs.pending_save(conn, run_id)) is not None:
        return pending
    if (reason := diffs.save_blocker(conn, run_id)) is not None:
        raise CantSave(reason)
    source = conn.execute("select * from runs where id = %s", (run_id,)).fetchone()
    assert source is not None
    save_run = runs.enqueue(
        conn,
        environment_id=source["environment_id"],
        steps=[],
        trigger="manual",
        triggered_by=actor_id,
        kind="diff_save",
        pr_number=source["pr_number"],
        schema_override=source["schema_override"],
        database_override=source["database_override"],
    )
    conn.execute("update data_diffs set save_run_id = %s where run_id = %s", (save_run, run_id))
    record(conn, actor_id, "run.save_diff", "run", run_id, {"save_run": save_run}, via)
    return save_run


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
    paused = conn.execute("select * from jobs where id = %s", (job_id,)).fetchone()
    if paused and not job_types.takes_schedules(paused):
        raise schedules.ScheduleError(
            "A job that runs on pull requests or merges starts from git, not a schedule."
        )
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
    "diff_samples",
    "diff_skip_time_columns",
    "on_merges_and_releases",
    "landed_only",
    "other_sources",
)


def _job_values(values: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(Jsonb(values[k]) if k == "steps" else values[k] for k in JOB_FIELDS)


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
        f"insert into jobs ({', '.join(JOB_FIELDS)}) values ({', '.join(['%s'] * len(JOB_FIELDS))}) returning id",
        _job_values(values),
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
            "steps": steps.lines(values["steps"]),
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
        f"update jobs set {', '.join(f'{k} = %s' for k in JOB_FIELDS)}, updated_at = now() where id = %s",
        (*_job_values(values), job["id"]),
    )
    changed = {k: {"from": job[k], "to": values[k]} for k in JOB_FIELDS if job[k] != values[k]}
    if "steps" in changed:
        changed["steps"] = {way: steps.lines(kept) for way, kept in changed["steps"].items()}
    if changed:
        record(conn, actor_id, "job.update", "job", job["id"], changed, via)
    return changed


# Deploying flights, and publishing guides and dives, without a job


def _run_step(
    conn: Conn,
    environment_id: int,
    kind: str,
    trigger: str,
    actor_id: int | None,
    action: str,
    via: dict[str, Any] | None,
) -> tuple[int, bool]:
    """Queue a run of one step that isn't a dbt command. One still waiting already covers the newest commit, so it's
    returned instead of queueing another. Returns the run and whether it's new."""
    waiting = conn.execute(
        "select r.id from runs r where r.environment_id = %s and r.custom and r.status = 'queued'"
        " and exists (select 1 from run_steps s where s.run_id = r.id and s.kind = %s) order by r.id limit 1",
        (environment_id, kind),
    ).fetchone()
    if waiting:
        return waiting["id"], False
    run_id = runs.enqueue(
        conn,
        environment_id=environment_id,
        steps=[{"kind": kind}],
        trigger=trigger,
        triggered_by=actor_id,
        custom=True,
    )
    if actor_id is not None:
        record(conn, actor_id, action, "run", run_id, {"environment": environment_id}, via)
    return run_id, True


def deploy_flights(
    conn: Conn, environment_id: int, trigger: str, actor_id: int | None, via: dict[str, Any] | None = None
) -> tuple[int, bool]:
    """Queue a deploy of an environment's flights, as a run of its own."""
    return _run_step(conn, environment_id, steps.DEPLOY_FLIGHTS, trigger, actor_id, "flights.deploy", via)


def publish_guides(
    conn: Conn, environment_id: int, trigger: str, actor_id: int | None, via: dict[str, Any] | None = None
) -> tuple[int, bool]:
    """Queue a publish of the project's guides from an environment, as a run of its own."""
    return _run_step(conn, environment_id, steps.PUBLISH_GUIDES, trigger, actor_id, "guides.publish", via)


def publish_dives(
    conn: Conn, environment_id: int, trigger: str, actor_id: int | None, via: dict[str, Any] | None = None
) -> tuple[int, bool]:
    """Queue a publish of the project's dives from an environment, as a run of its own."""
    return _run_step(conn, environment_id, steps.PUBLISH_DIVES, trigger, actor_id, "dives.publish", via)


def preview_flights(
    conn: Conn, environment_id: int, actor_id: int | None, via: dict[str, Any] | None = None
) -> int:
    """Queue a preview of an environment's deploy: what deploying what it follows would change, flight by flight.
    It changes nothing in MotherDuck."""
    run_id = runs.enqueue(
        conn,
        environment_id=environment_id,
        steps=[],
        trigger="manual",
        triggered_by=actor_id,
        kind="flights_check",
    )
    if actor_id is not None:
        record(conn, actor_id, "flights.preview", "run", run_id, {"environment": environment_id}, via)
    return run_id


def _remove_published(conn: Conn, environment_id: int, actor_id: int) -> int:
    """Queue the task that deletes the guides and dives people asked to, since only the worker holds the token."""
    waiting = conn.execute(
        "select id from tasks where environment_id = %s and kind = 'removal' and status = 'queued' limit 1",
        (environment_id,),
    ).fetchone()
    if waiting:
        return waiting["id"]
    return tasks.enqueue(
        conn, environment_id=environment_id, kind="removal", trigger="manual", triggered_by=actor_id
    )


def delete_guide(conn: Conn, guide: dict[str, Any], actor_id: int, via: dict[str, Any] | None = None) -> int:
    """Ask for a guide that's no longer in the repository to be deleted from MotherDuck. Returns the task that
    does it."""
    conn.execute("update guides set delete_requested_by = %s where id = %s", (actor_id, guide["id"]))
    record(
        conn,
        actor_id,
        "guides.delete",
        "guide",
        guide["path"],
        {"environment": guide["environment_id"], "title": guide["title"], "guide_id": str(guide["guide_id"])},
        via,
    )
    return _remove_published(conn, guide["environment_id"], actor_id)


def delete_dive(conn: Conn, dive: dict[str, Any], actor_id: int, via: dict[str, Any] | None = None) -> int:
    """Ask for a dive that's no longer in the repository to be deleted from MotherDuck. Returns the task that
    does it."""
    conn.execute("update dives set delete_requested_by = %s where id = %s", (actor_id, dive["id"]))
    record(
        conn,
        actor_id,
        "dives.delete",
        "dive",
        dive["path"],
        {"environment": dive["environment_id"], "title": dive["title"], "dive_id": str(dive["dive_id"])},
        via,
    )
    return _remove_published(conn, dive["environment_id"], actor_id)


# Flights


def delete_flight(
    conn: Conn, flight: dict[str, Any], actor_id: int, via: dict[str, Any] | None = None
) -> None:
    """Ask the worker to delete a flight that's no longer in the repository from MotherDuck."""
    conn.execute(
        "update flights set delete_requested_by = %s, delete_error = null where id = %s",
        (actor_id, flight["id"]),
    )
    conn.execute(f"notify {runs.NOTIFY_CHANNEL}")
    record(
        conn,
        actor_id,
        "flight.delete",
        "flight",
        flight["id"],
        {
            "environment": flight["environment_id"],
            "name": flight["name"],
            "flight_id": str(flight["flight_id"]),
        },
        via,
    )


def start_flight(conn: Conn, flight: dict[str, Any], actor_id: int, via: dict[str, Any] | None = None) -> int:
    """Ask the worker to start a run of a flight in MotherDuck. Returns the run Duckbuild records for it."""
    row = conn.execute(
        "insert into flight_runs (flight_id, requested_by, started_by, trigger) values (%s, %s,"
        " (select display_name from users where id = %s), 'manual') returning id",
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


def _check_motherduck(
    conn: Conn, flight_id: int, timezone: str, in_motherduck: bool, schedule_id: int | None = None
) -> None:
    """A schedule in MotherDuck is the flight's one cron there, so it's in UTC and no other schedule has it."""
    if not in_motherduck:
        return
    if timezone != "UTC":
        raise schedules.ScheduleError("A schedule in MotherDuck is in UTC.")
    other = conn.execute(
        "select cron from flight_schedules where flight_id = %s and in_motherduck and id is distinct from %s",
        (flight_id, schedule_id),
    ).fetchone()
    if other:
        raise schedules.ScheduleError(
            f"Only one schedule can be in MotherDuck, and {schedules.describe(other['cron'])} UTC already is."
        )


def _flight_next_run(cron: str, timezone: str, enabled: bool, in_motherduck: bool) -> datetime | None:
    """When Duckbuild's scheduler next starts it: never for one MotherDuck runs, or while it's paused."""
    if in_motherduck or not enabled:
        return None
    return schedules.next_run(cron, timezone, datetime.now(UTC))


def _wake_worker(conn: Conn, in_motherduck: bool) -> None:
    """A change to the schedule in MotherDuck is the worker's to make, since it holds the token."""
    if in_motherduck:
        conn.execute(f"notify {runs.NOTIFY_CHANNEL}")


def add_flight_schedule(
    conn: Conn,
    flight: dict[str, Any],
    cron: str,
    timezone: str,
    actor_id: int,
    via: dict[str, Any] | None = None,
    *,
    in_motherduck: bool = False,
    came_from: tuple[str, str] | None = None,
) -> int:
    """Give a flight a schedule, on Duckbuild's clock or as its cron in MotherDuck. came_from is the schedule a
    MotherDuck one was converted from, to give back if it moves to Duckbuild again. Raises ScheduleError for a bad
    cron or time zone, or a second schedule in MotherDuck."""
    cron = schedules.validate_cron(cron)
    schedules.zone(timezone)
    _check_motherduck(conn, flight["id"], timezone, in_motherduck)
    if schedules.next_run(cron, timezone, datetime.now(UTC)) is None:
        raise schedules.ScheduleError("That schedule never runs.")
    from_cron, from_timezone = came_from if in_motherduck and came_from else (None, None)
    row = conn.execute(
        "insert into flight_schedules (flight_id, cron, timezone, next_run_at, in_motherduck, from_cron,"
        " from_timezone) values (%s, %s, %s, %s, %s, %s, %s) returning id",
        (
            flight["id"],
            cron,
            timezone,
            _flight_next_run(cron, timezone, True, in_motherduck),
            in_motherduck,
            from_cron,
            from_timezone,
        ),
    ).fetchone()
    assert row is not None
    conn.execute("update flights set remind_to_schedule = false where id = %s", (flight["id"],))
    _wake_worker(conn, in_motherduck)
    record(
        conn,
        actor_id,
        "flight.schedule.add",
        "flight",
        flight["id"],
        {"schedule": row["id"], "cron": cron, "timezone": timezone, "in_motherduck": in_motherduck},
        via,
    )
    return row["id"]


def update_flight_schedule(
    conn: Conn,
    schedule: dict[str, Any],
    cron: str,
    timezone: str,
    actor_id: int,
    via: dict[str, Any] | None = None,
    *,
    in_motherduck: bool = False,
    came_from: tuple[str, str] | None = None,
) -> None:
    """Change a flight's schedule in place, or move it between Duckbuild and MotherDuck. It keeps whether it's
    paused. came_from is what a schedule moved to MotherDuck was converted from; without it, an edit forgets it."""
    cron = schedules.validate_cron(cron)
    schedules.zone(timezone)
    _check_motherduck(conn, schedule["flight_id"], timezone, in_motherduck, schedule["id"])
    if schedules.next_run(cron, timezone, datetime.now(UTC)) is None:
        raise schedules.ScheduleError("That schedule never runs.")
    from_cron, from_timezone = came_from if in_motherduck and came_from else (None, None)
    conn.execute(
        "update flight_schedules set cron = %s, timezone = %s, in_motherduck = %s, from_cron = %s,"
        " from_timezone = %s, next_run_at = %s where id = %s",
        (
            cron,
            timezone,
            in_motherduck,
            from_cron,
            from_timezone,
            _flight_next_run(cron, timezone, schedule["enabled"], in_motherduck),
            schedule["id"],
        ),
    )
    _wake_worker(conn, in_motherduck or schedule["in_motherduck"])
    record(
        conn,
        actor_id,
        "flight.schedule.update",
        "flight",
        schedule["flight_id"],
        {
            "schedule": schedule["id"],
            "from": {
                "cron": schedule["cron"],
                "timezone": schedule["timezone"],
                "in_motherduck": schedule["in_motherduck"],
            },
            "to": {"cron": cron, "timezone": timezone, "in_motherduck": in_motherduck},
        },
        via,
    )


def set_flight_schedule_enabled(
    conn: Conn, schedule: dict[str, Any], enabled: bool, actor_id: int, via: dict[str, Any] | None = None
) -> bool:
    """Pause or resume one of a flight's schedules. Resuming starts from its next time after now. Pausing the one
    in MotherDuck clears its cron there, and resuming sets it again."""
    if schedule["enabled"] == enabled:
        return False
    next_at = _flight_next_run(schedule["cron"], schedule["timezone"], enabled, schedule["in_motherduck"])
    conn.execute(
        "update flight_schedules set enabled = %s, next_run_at = %s where id = %s",
        (enabled, next_at, schedule["id"]),
    )
    _wake_worker(conn, schedule["in_motherduck"])
    record(
        conn,
        actor_id,
        "flight.schedule.resume" if enabled else "flight.schedule.pause",
        "flight",
        schedule["flight_id"],
        {"schedule": schedule["id"]},
        via,
    )
    return True


def delete_flight_schedule(
    conn: Conn, schedule: dict[str, Any], actor_id: int, via: dict[str, Any] | None = None
) -> None:
    conn.execute("delete from flight_schedules where id = %s", (schedule["id"],))
    _wake_worker(conn, schedule["in_motherduck"])
    record(
        conn,
        actor_id,
        "flight.schedule.delete",
        "flight",
        schedule["flight_id"],
        {"cron": schedule["cron"]},
        via,
    )
