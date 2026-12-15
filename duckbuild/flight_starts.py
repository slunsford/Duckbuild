"""What runs a flight: its own schedule, which is its cron in MotherDuck, and the jobs with a step that runs it."""

from datetime import UTC, datetime, timedelta
from typing import Any

from duckbuild import cadence, schedules, steps
from duckbuild.db import Conn

# Whether nothing runs a flight `f`: it has no schedule, and no job with schedules runs it. Steps that run only flights
# that changed don't count, since they run each version once.
UNSCHEDULED_SQL = (
    "(not exists (select 1 from flight_schedules s where s.flight_id = f.id) and not exists (select 1 from jobs j"
    " join job_schedules js on js.job_id = j.id, jsonb_array_elements(j.steps) as step"
    " where j.environment_id = f.environment_id and step ->> 'kind' = 'run_flights'"
    "   and (step ->> 'which' = 'all' or step -> 'flights' ? f.name)))"
)


def next_at(schedule: dict[str, Any], now: datetime) -> datetime | None:
    """When MotherDuck next starts a flight on its schedule, or None while it's paused."""
    return schedules.next_run(schedule["cron"], "UTC", now) if schedule["enabled"] else None


def schedule_of(conn: Conn, flight_id: int) -> dict[str, Any] | None:
    return conn.execute("select * from flight_schedules where flight_id = %s", (flight_id,)).fetchone()


def add_to(conn: Conn, environment_id: int, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Give each of an environment's flights what runs it: `schedule`, with its description and next time, or None;
    `jobs`, each with its schedules the same way; `next_at`, the first of them; and whether it's `unscheduled`.

    `job_runs` gives each of those jobs with the flight's cadence in it (None when the job runs it every time) and
    when the job next runs it: a job's run skips a flight that has already run in its cadence's period, so for one
    that has, that counts from the next period. `ran_this_period` says when it ran, for one that has."""
    now = datetime.now(UTC)
    own = {
        s["flight_id"]: s
        for s in conn.execute(
            "select * from flight_schedules where flight_id = any(%s)", ([f["id"] for f in rows],)
        )
    }
    jobs = [
        j
        for j in conn.execute(
            "select id, name, enabled, schedules_paused, steps from jobs where environment_id = %s"
            " order by lower(name)",
            (environment_id,),
        ).fetchall()
        if any(s["kind"] == steps.RUN_FLIGHTS for s in j["steps"])
    ]
    of_job: dict[int, list[dict[str, Any]]] = {}
    for s in conn.execute(
        "select * from job_schedules where job_id = any(%s) order by id", ([j["id"] for j in jobs],)
    ):
        of_job.setdefault(s["job_id"], []).append(s)
    for j in jobs:
        j["schedules"] = [
            {
                "description": schedules.describe(s["cron"]),
                "cron": s["cron"],
                "timezone": s["timezone"],
                "paused": paused,
                "next_at": None if paused else s["next_run_at"],
            }
            for s in of_job.get(j["id"], [])
            for paused in [not (s["enabled"] and j["enabled"]) or j["schedules_paused"]]
        ]
    done = cadence.not_due(conn, [f for f in rows if f.get("flight_id")], now)
    for f in rows:
        schedule = own.get(f["id"])
        f["schedule"] = (
            {
                **schedule,
                "description": schedules.describe(schedule["cron"]),
                "paused": not schedule["enabled"],
                "next_at": next_at(schedule, now),
            }
            if schedule
            else None
        )
        f["jobs"] = [j for j in jobs if steps.runs_flight(j["steps"], f["name"])]
        f["ran_this_period"] = done.get(f["id"])
        # A job's run skips it until its next period, unless the job runs it every time.
        due = (
            cadence.next_period(
                f["cadence"], f["cadence_from"], f["cadence_weekday"], f["cadence_timezone"], now
            )
            if f["ran_this_period"]
            else None
        )
        f["job_runs"] = []
        for j in f["jobs"]:
            every_run = not f.get("cadence") or steps.runs_flight_every_run(j["steps"], f["name"])
            times = []
            for s in j["schedules"]:
                at = s["next_at"]
                if at is not None and due is not None and not every_run and at < due:
                    at = schedules.next_run(s["cron"], s["timezone"], due - timedelta(seconds=1))
                times.append(at)
            f["job_runs"].append(
                {
                    "job": j,
                    # Its name alone, as the list has room for: the flight's page has the hour and zone.
                    "cadence": None if every_run else cadence.LABELS[f["cadence"]],
                    "scheduled": bool(j["schedules"]),
                    "next_at": min((t for t in times if t is not None), default=None),
                }
            )
        times = [f["schedule"]["next_at"]] if f["schedule"] else []
        times += [r["next_at"] for r in f["job_runs"]]
        f["next_at"] = min((t for t in times if t is not None), default=None)
        f["unscheduled"] = schedule is None and not any(j["schedules"] for j in f["jobs"])
    return rows
