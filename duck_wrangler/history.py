"""Run history in MotherDuck: a project's runs, steps and node results, copied to a duck_wrangler database.

Postgres stays where history is kept and served from; the copy is for analysis, in SQL or Dives, next to the data
it describes. A project chooses the connection whose account holds it, and it's off until one is chosen. The worker
copies each run once it finishes (worker/history.py), the whole history when a connection is first chosen, and the
whole history again when another one is.
"""

from typing import Any

from duck_wrangler import audit
from duck_wrangler.db import Conn

DATABASE = "duck_wrangler"
# Runs copied per batch, so a first copy of a long history doesn't hold up the worker's other work for long.
BATCH = 200
# After a copy fails, how long the worker waits before trying that project again.
RETRY_AFTER = "5 minutes"


def validate(conn: Conn, form: dict[str, str]) -> tuple[dict[str, Any], dict[str, str]]:
    raw = form.get("history_connection_id") or ""
    values: dict[str, Any] = {"history_connection_id": int(raw) if raw.isdigit() else None}
    if (
        values["history_connection_id"] is not None
        and not conn.execute(
            "select 1 from connections where id = %s", (values["history_connection_id"],)
        ).fetchone()
    ):
        return values, {"history_connection_id": "Choose one of the connections, or none."}
    return values, {}


def save(conn: Conn, project: dict[str, Any], values: dict[str, Any], actor_id: int) -> None:
    before = status(conn, project["id"])
    if before["connection_id"] == values["history_connection_id"]:
        return
    conn.execute(
        "update projects set history_connection_id = %s, history_error = null, history_error_at = null"
        " where id = %s",
        (values["history_connection_id"], project["id"]),
    )
    after = status(conn, project["id"])
    audit.record(
        conn,
        actor_id,
        "project.run_history",
        "project",
        project["slug"],
        {"connection": {"from": before["connection_name"], "to": after["connection_name"]}},
    )


def status(conn: Conn, project_id: int) -> dict[str, Any]:
    """Where a project's history goes, how many finished runs wait to be copied, and the latest error."""
    row = conn.execute(
        "select p.history_connection_id as connection_id, c.name as connection_name, c.service_account,"
        " p.history_error as error, p.history_error_at as error_at, p.history_copied_at as copied_at,"
        " (select count(*) from runs r where r.project_id = p.id and r.finished_at is not null"
        "    and r.history_copied_to is distinct from p.history_connection_id) as waiting"
        " from projects p left join connections c on c.id = p.history_connection_id where p.id = %s",
        (project_id,),
    ).fetchone()
    assert row is not None
    return dict(row) | {"on": row["connection_id"] is not None, "database": DATABASE}


def waiting(conn: Conn, project_id: int, connection_id: int) -> dict[str, list[dict[str, Any]]]:
    """The next batch of finished runs not yet in this connection's duck_wrangler, with their steps and results."""
    runs = conn.execute(
        "select r.id as run_id, p.slug as project, e.slug as environment, r.job_id, j.name as job, r.kind,"
        " r.trigger::text as trigger, r.status::text as status, r.git_ref, r.git_sha, r.pr_number, r.dbt_version,"
        " r.duckdb_version, r.queued_at, r.started_at, r.finished_at,"
        " extract(epoch from r.finished_at - r.started_at)::double precision as seconds, r.error"
        " from runs r join projects p on p.id = r.project_id join environments e on e.id = r.environment_id"
        " left join jobs j on j.id = r.job_id"
        " where r.project_id = %s and r.finished_at is not null and r.history_copied_to is distinct from %s"
        " order by r.id limit %s",
        (project_id, connection_id, BATCH),
    ).fetchall()
    ids = [r["run_id"] for r in runs]
    steps = conn.execute(
        "select run_id, position, 'dbt ' || array_to_string(args, ' ') as command, status::text as status,"
        " exit_code, started_at, finished_at from run_steps where run_id = any(%s) order by run_id, position",
        (ids,),
    ).fetchall()
    nodes = conn.execute(
        "select run_id, step, unique_id, resource_type, status, execution_time as seconds, message, failures,"
        " (detail->>'rows')::bigint as rows_affected, detail->>'relation' as relation"
        " from run_nodes where run_id = any(%s) order by run_id, step, unique_id",
        (ids,),
    ).fetchall()
    return {"runs": runs, "run_steps": steps, "run_nodes": nodes}


def mark_copied(conn: Conn, project_id: int, connection_id: int, run_ids: list[int]) -> None:
    conn.execute("update runs set history_copied_to = %s where id = any(%s)", (connection_id, run_ids))
    conn.execute(
        "update projects set history_copied_at = now(), history_error = null, history_error_at = null"
        " where id = %s",
        (project_id,),
    )


def mark_failed(conn: Conn, project_id: int, error: str) -> None:
    conn.execute(
        "update projects set history_error = %s, history_error_at = now() where id = %s", (error, project_id)
    )
