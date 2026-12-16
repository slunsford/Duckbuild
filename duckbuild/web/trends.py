"""Run trends for the dashboard: counts, failures and run times over a range of days.

Only finished runs count: success, failed and error. Cancelled runs are left out,
since cancelling says nothing about the job. Days are UTC.

Series colors follow the entity, not its rank: an environment's (or a job's) slot
comes from its id order, so filtering never repaints the ones that remain. Past
the eighth, entities fold into "Other".
"""

from datetime import UTC, date, datetime, timedelta
from typing import Any

from markupsafe import Markup, escape

from duckbuild import steps
from duckbuild.db import Conn

RANGES = (7, 30, 90)
SLOTS = 8
FINISHED = "('success', 'failed', 'error', 'blocked')"


def _slots(rows: list[dict[str, Any]]) -> dict[int, int | None]:
    """Slot 1 to 8 by id order; None means Other."""
    return {
        r["id"]: (i + 1 if i < SLOTS else None) for i, r in enumerate(sorted(rows, key=lambda r: r["id"]))
    }


def build(
    conn: Conn,
    days: int,
    environment: str | None,
    project_id: int | None,
    today: date | None = None,
    docs_prefix: str = "/docs/",
) -> dict[str, Any]:
    """`docs_prefix` is where the project's docs sites are, so a model links to its page in its environment's."""
    today = today or datetime.now(UTC).date()
    start = today - timedelta(days=days - 1)
    since = datetime.combine(start, datetime.min.time(), UTC)
    env_id, builds = None, True
    if environment:
        row = conn.execute(
            "select id, target_database from environments where slug = %s and project_id = %s",
            (environment, project_id),
        ).fetchone()
        env_id, builds = (row["id"], row["target_database"] is not None) if row else (-1, True)
    params = {"since": since, "env": env_id, "project": project_id}
    scope = (
        " and (%(env)s::bigint is null or r.environment_id = %(env)s)"
        " and r.environment_id in (select id from environments where project_id = %(project)s and active)"
    )

    day_list = [start + timedelta(days=i) for i in range(days)]
    counts = {
        r["day"]: r
        for r in conn.execute(
            "select (r.finished_at at time zone 'UTC')::date as day,"
            " count(*) filter (where r.status = 'success') as success,"
            " count(*) filter (where r.status in ('failed', 'error', 'blocked')) as failed"
            f" from runs r where r.status in {FINISHED} and r.finished_at >= %(since)s{scope}"
            " group by 1",
            params,
        )
    }
    per_day: list[dict[str, Any]] = [
        {
            "day": d.isoformat(),
            "success": counts[d]["success"] if d in counts else 0,
            "failed": counts[d]["failed"] if d in counts else 0,
        }
        for d in day_list
    ]

    # Run time: by environment, or by job within one environment.
    if env_id is None:
        entities = conn.execute(
            "select id, name from environments where project_id = %s", (project_id,)
        ).fetchall()
        key = "r.environment_id"
    else:
        entities = conn.execute("select id, name from jobs where environment_id = %s", (env_id,)).fetchall()
        key = "r.job_id"
    slots = _slots(entities)
    names = {e["id"]: e["name"] for e in entities}
    durations = conn.execute(
        f"select {key} as entity, (r.finished_at at time zone 'UTC')::date as day,"
        " extract(epoch from r.finished_at - r.started_at)::float as seconds,"
        f" r.kind = 'job' and {steps.HAS_DBT_SQL} as dbt"
        f" from runs r where r.status in {FINISHED} and r.finished_at >= %(since)s"
        f" and r.started_at is not null{scope}",
        params,
    ).fetchall()
    grouped: dict[tuple[int | None, date], list[float]] = {}
    for d in durations:
        slot = slots.get(d["entity"]) if d["entity"] is not None else None
        grouped.setdefault((slot, d["day"]), []).append(d["seconds"])
    present = sorted({slot for slot, _ in grouped}, key=lambda s: (s is None, s or 0))
    by_slot_name = {slot: names[eid] for eid, slot in slots.items() if slot is not None}
    run_time: list[dict[str, Any]] = [
        {
            "name": by_slot_name.get(slot, "Other") if slot is not None else "Other",
            "slot": slot,
            "values": [_median(grouped.get((slot, d), [])) for d in day_list],
        }
        for slot in present
    ]

    jobs = conn.execute(
        "select j.id, j.name, e.name as environment_name, count(r.id) as runs,"
        " count(r.id) filter (where r.status in ('failed', 'error', 'blocked')) as failures"
        " from runs r join jobs j on j.id = r.job_id join environments e on e.id = j.environment_id"
        f" where r.status in {FINISHED} and r.finished_at >= %(since)s{scope}"
        " group by j.id, j.name, e.name",
        params,
    ).fetchall()
    label = (
        (lambda j: j["name"]) if env_id is not None else (lambda j: f"{j['name']} · {j['environment_name']}")
    )
    failures = sorted((j for j in jobs if j["failures"]), key=lambda j: (-j["failures"], j["name"]))[:10]
    # Models by their median time to build, each in its environment: dev builds against other data than production.
    models = conn.execute(
        "select n.unique_id, e.name as environment_name, e.slug as environment_slug,"
        " ds.environment_id is not null as has_docs, count(*) as runs,"
        " percentile_cont(0.5) within group (order by n.execution_time) as median,"
        " percentile_cont(0.9) within group (order by n.execution_time) as p90"
        " from run_nodes n join runs r on r.id = n.run_id join environments e on e.id = r.environment_id"
        " left join docs_sites ds on ds.environment_id = e.id and ds.pr_number is null"
        " where n.resource_type = 'model' and n.status = 'success' and n.execution_time is not null"
        f" and r.status in {FINISHED} and r.finished_at >= %(since)s{scope}"
        " group by n.unique_id, e.id, e.name, e.slug, ds.environment_id"
        " order by median desc, n.unique_id limit 10",
        params,
    ).fetchall()

    failed = sum(int(d["failed"]) for d in per_day)
    total = sum(int(d["success"]) for d in per_day) + failed
    # The run time tile is about dbt: flight deploys and guide and dive publishes take seconds and would pull it
    # down. An environment without dbt, picked on its own, has only those to show.
    all_seconds = sorted(d["seconds"] for d in durations if d["dbt"] or not builds)
    return {
        "days": days,
        "start": start.isoformat(),
        "per_day": per_day,
        "run_time": run_time,
        "run_time_by": "job" if env_id is not None else "environment",
        # Newest first, only days with a run, for the table view.
        "run_time_rows": [
            {"day": d.isoformat(), "values": [s["values"][i] for s in run_time]}
            for i, d in reversed(list(enumerate(day_list)))
            if any(s["values"][i] is not None for s in run_time)
        ],
        "failures": [
            {"id": j["id"], "label": label(j), "value": j["failures"], "runs": j["runs"]} for j in failures
        ],
        "slowest": [
            {
                "label": m["unique_id"].rsplit(".", 1)[-1]
                + ("" if env_id is not None else f" · {m['environment_name']}"),
                "url": (
                    f"{docs_prefix}{m['environment_slug']}/models/{m['unique_id'].rsplit('.', 1)[-1]}/"
                    if m["has_docs"]
                    else None
                ),
                "value": m["median"],
                "p90": m["p90"],
                "runs": m["runs"],
            }
            for m in models
        ],
        "totals": {
            "runs": total,
            "failed": failed,
            "success_rate": (total - failed) / total if total else None,
            "median": _median(all_seconds),
            "p90": all_seconds[int(0.9 * (len(all_seconds) - 1))] if all_seconds else None,
        },
    }


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    return ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2


def utc(moment: datetime) -> datetime:
    """A moment in UTC. Postgres hands back timestamps in its session's zone, which needn't be UTC."""
    return moment.astimezone(UTC) if moment.tzinfo else moment


def duration(seconds: float | None) -> str:
    """0.4s, 38s, 4m, 1h 5m: tenths of a second under ten, seconds under a minute, then to the nearest minute, never
    more than two units."""
    if seconds is None:
        return "—"
    if seconds < 9.95:
        return f"{seconds:.1f}s"
    s = round(seconds)
    if s < 60:
        return f"{s}s"
    hours, minutes = divmod(round(s / 60), 60)
    if not hours:
        return f"{minutes}m"
    return f"{hours}h {minutes}m" if minutes else f"{hours}h"


CHECK_NAMES = {
    "flights_check": "Preview Flights Deploy",
    "diff_save": "Save Data Diff",
}


def run_name(run) -> str:
    """What to call a run: its job, what it checks, or else (it's a custom run, or its job was deleted) its first step,
    passing over the `dbt deps` the worker puts first."""
    kind = run.get("kind")
    if kind in CHECK_NAMES:
        return CHECK_NAMES[kind]
    if run["job_name"]:
        return run["job_name"]
    return steps.shown(run["first_step"]) if run["first_step"] else "dbt"


def run_label(run) -> Markup:
    """A run's name for a page: run_name, with a command (a custom run's, or the dbt one of a run whose job was deleted)
    in monospace."""
    name = run_name(run)
    if not run["job_name"] and (name.startswith("dbt") or steps.is_flight_command(name)):
        return Markup('<span class="run-command">{}</span>').format(name)
    return escape(name)
