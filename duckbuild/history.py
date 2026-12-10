"""Run history in MotherDuck: a project's runs, steps and node results, copied to a duckbuild database.

Runs of jobs, deploys and checks go to runs, run_steps and run_nodes; finished flight runs, as MotherDuck ran
them, to flight_runs; and the semantic layer's query log to metric_queries. Postgres stays where history is kept and served from; the copy is for analysis, in SQL or Dives, next to the data
it describes. A project chooses one of its environments, and it's off until one is chosen. The copy goes to that
environment's account, as its connection, and the environment owns duckbuild there: its Databases tab lists it and
can share it, though it's never dropped. The worker copies each run once it finishes (worker/history.py), the whole
history when an environment is first chosen, and the whole history again when the account it copies to changes.
"""

from typing import Any

from duckbuild import audit, flights
from duckbuild.db import Conn

DATABASE = "duckbuild"
# Runs, flight runs and metric queries copied per batch, so a first copy of a long history doesn't hold up the worker's other work for long.
BATCH = 200
# A flight run is copied once it has finished.
FINISHED_FLIGHT_RUNS = "(" + ", ".join(f"'{s}'" for s in flights.FINISHED) + ")"
# After a copy fails, how long the worker waits before trying that project again.
RETRY_AFTER = "5 minutes"


def environment_choices(conn: Conn, project_id: int) -> list[dict[str, Any]]:
    """The environments a project's history can be copied as: those with an account of their own to own it in."""
    return conn.execute(
        "select e.id, e.slug, e.name, e.kind, c.name as connection_name from environments e"
        " join connections c on c.id = e.connection_id"
        " where e.project_id = %s and e.kind in ('dbt', 'flights') order by e.production desc, lower(e.name)",
        (project_id,),
    ).fetchall()


def validate(conn: Conn, project_id: int, form: dict[str, str]) -> tuple[dict[str, Any], dict[str, str]]:
    raw = form.get("history_environment_id") or ""
    values: dict[str, Any] = {"history_environment_id": int(raw) if raw.isdigit() else None}
    chosen = values["history_environment_id"]
    if chosen is not None and chosen not in {e["id"] for e in environment_choices(conn, project_id)}:
        return values, {
            "history_environment_id": "Choose one of the project's dbt or flights environments, or none."
        }
    return values, {}


def save(conn: Conn, project: dict[str, Any], values: dict[str, Any], actor_id: int) -> None:
    before = status(conn, project["id"])
    if before["environment_id"] == values["history_environment_id"]:
        return
    conn.execute(
        "update projects set history_environment_id = %s, history_error = null, history_error_at = null"
        " where id = %s",
        (values["history_environment_id"], project["id"]),
    )
    for pid in {*ensure_shares(conn, project["id"])} - {project["id"]}:
        conn.execute(
            "update reconcile_plans set status = 'superseded' where project_id = %s and status = 'ready'",
            (pid,),
        )
    after = status(conn, project["id"])
    audit.record(
        conn,
        actor_id,
        "project.run_history",
        "project",
        project["slug"],
        {"environment": {"from": before["environment_slug"], "to": after["environment_slug"]}},
    )


def status(conn: Conn, project_id: int) -> dict[str, Any]:
    """Where a project's history goes, how many finished runs and metric queries wait to be copied, and the latest
    error."""
    row = conn.execute(
        "select p.history_environment_id as environment_id, e.slug as environment_slug, e.name as environment_name,"
        " e.connection_id, c.name as connection_name, c.username,"
        " p.history_error as error, p.history_error_at as error_at, p.history_copied_at as copied_at,"
        " (select count(*) from runs r where r.project_id = p.id and r.finished_at is not null"
        "    and r.history_copied_to is distinct from e.connection_id)"
        " + (select count(*) from flight_runs fr join flights f on f.id = fr.flight_id"
        "    join environments fe on fe.id = f.environment_id where fe.project_id = p.id"
        f"    and fr.status in {FINISHED_FLIGHT_RUNS} and fr.history_copied_to is distinct from e.connection_id)"
        " as waiting,"
        " (select count(*) from semantic_queries q where q.project_id = p.id"
        "    and q.history_copied_to is distinct from e.connection_id) as waiting_queries"
        " from projects p left join environments e on e.id = p.history_environment_id"
        " left join connections c on c.id = e.connection_id where p.id = %s",
        (project_id,),
    ).fetchone()
    assert row is not None
    return dict(row) | {"on": row["connection_id"] is not None, "database": DATABASE}


def is_history_environment(conn: Conn, env_id: int) -> bool:
    """Whether run history is copied as this environment, which then owns the duckbuild database."""
    return bool(
        conn.execute("select 1 from projects where history_environment_id = %s", (env_id,)).fetchone()
    )


def waiting(conn: Conn, project_id: int, connection_id: int) -> dict[str, list[dict[str, Any]]]:
    """The next batch of finished runs, flight runs and metric queries not yet in this connection's duckbuild, with
    the runs' steps and results."""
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
    flight_runs = conn.execute(
        "select fr.id as flight_run_id, p.slug as project, e.slug as environment, f.name as flight,"
        " fr.run_number, fr.status, coalesce(fr.trigger, case when fr.is_scheduled then 'schedule' end) as trigger,"
        " fr.flight_version, fr.started_by, fr.created_at as queued_at, fr.started_at, fr.ended_at as finished_at,"
        " extract(epoch from fr.ended_at - fr.started_at)::double precision as seconds, fr.exit_code, fr.error"
        " from flight_runs fr join flights f on f.id = fr.flight_id join environments e on e.id = f.environment_id"
        " join projects p on p.id = e.project_id"
        f" where e.project_id = %s and fr.status in {FINISHED_FLIGHT_RUNS}"
        " and fr.history_copied_to is distinct from %s order by fr.id limit %s",
        (project_id, connection_id, BATCH),
    ).fetchall()
    metric_queries = conn.execute(
        "select q.id as query_id, p.slug as project, e.slug as environment, q.tool, q.metrics, q.dimension,"
        " q.saved_query, t.label as token, u.display_name as run_by, u.kind as run_by_kind, q.row_count,"
        " q.duration_ms / 1000.0::double precision as seconds, q.error, q.created_at as queried_at"
        " from semantic_queries q join projects p on p.id = q.project_id"
        " left join environments e on e.id = q.environment_id left join api_tokens t on t.id = q.token_id"
        " left join users u on u.id = t.user_id"
        " where q.project_id = %s and q.history_copied_to is distinct from %s order by q.id limit %s",
        (project_id, connection_id, BATCH),
    ).fetchall()
    return {
        "runs": runs,
        "run_steps": steps,
        "run_nodes": nodes,
        "flight_runs": flight_runs,
        "metric_queries": metric_queries,
    }


def mark_copied(
    conn: Conn, project_id: int, connection_id: int, batch: dict[str, list[dict[str, Any]]]
) -> None:
    run_ids = [r["run_id"] for r in batch["runs"]]
    flight_run_ids = [r["flight_run_id"] for r in batch["flight_runs"]]
    conn.execute("update runs set history_copied_to = %s where id = any(%s)", (connection_id, run_ids))
    conn.execute(
        "update flight_runs set history_copied_to = %s where id = any(%s)", (connection_id, flight_run_ids)
    )
    conn.execute(
        "update semantic_queries set history_copied_to = %s where id = any(%s)",
        (connection_id, [q["query_id"] for q in batch["metric_queries"]]),
    )
    conn.execute(
        "update projects set history_copied_at = now(), history_error = null, history_error_at = null"
        " where id = %s",
        (project_id,),
    )


def mark_failed(conn: Conn, project_id: int, error: str) -> None:
    conn.execute(
        "update projects set history_error = %s, history_error_at = now() where id = %s", (error, project_id)
    )


# Reading run history. A dbt environment that lists it among its source databases attaches duckbuild by name, as
# does a local environment's target. One that runs as another account than the history environment, and every
# developer, reads it through a share of duckbuild, which Duckbuild keeps and grants to them.


def source(conn: Conn, project_id: int) -> dict[str, Any] | None:
    """The environment a project's run history is read from, while it's copied to MotherDuck."""
    return conn.execute(
        "select e.id, e.slug, e.name, e.connection_id, p.name as project_name from projects p"
        " join environments e on e.id = p.history_environment_id where p.id = %s and e.connection_id is not null",
        (project_id,),
    ).fetchone()


def attachment(conn: Conn, project_id: int) -> dict[str, Any] | None:
    """What a run's profile attaches for run history, or None while it isn't copied: duckbuild, read-only."""
    if source(conn, project_id) is None:
        return None
    return {"alias": DATABASE, "source": f"md:{DATABASE}", "read_only": True}


def share_url(conn: Conn, project_id: int) -> str | None:
    """The URL of the share of a project's run history, once reconcile has read it: how developers attach it."""
    row = conn.execute(
        "select s.url from projects p join environment_shares s on s.environment_id = p.history_environment_id"
        " where p.id = %s and s.for_history and s.removed_at is null",
        (project_id,),
    ).fetchone()
    return row["url"] if row else None


# Environments that list run history: a dbt environment's own rows or a local environment's targets'.
_READS_HISTORY = (
    "exists (select from environment_sources s where s.environment_id = r.id and s.reads = 'history'"
    " union all select from environment_targets t join environment_target_sources s on s.target_id = t.id"
    " where t.environment_id = r.id and s.reads = 'history')"
)


def readers(conn: Conn, connection_id: int) -> list[dict[str, Any]]:
    """The environments, in any project, that read the duckbuild of this account through its share: dbt
    environments that run as another account, and local environments, with their developers."""
    found = conn.execute(
        "select r.id, r.name, r.kind, r.connection_id, c.username from environments r"
        " left join connections c on c.id = r.connection_id join projects p on p.id = r.project_id"
        " join environments h on h.id = p.history_environment_id"
        f" where h.connection_id = %s and r.kind in ('dbt', 'local') and {_READS_HISTORY}"
        " and (r.kind = 'local' or r.connection_id <> %s) order by lower(r.name)",
        (connection_id, connection_id),
    ).fetchall()
    for reader in found:
        reader["developers"] = (
            conn.execute(
                "select grantee_type, grantee from environment_developers where environment_id = %s"
                " order by grantee_type, grantee",
                (reader["id"],),
            ).fetchall()
            if reader["kind"] == "local"
            else []
        )
    return found


def derived_grants(conn: Conn, share: dict[str, Any]) -> list[dict[str, Any]]:
    """The grants a kept run-history share needs: its readers' service accounts and developers."""
    from duckbuild.ingest import reader_grants

    owner = conn.execute(
        "select e.connection_id from environment_shares s join environments e on e.id = s.environment_id"
        " where s.id = %s",
        (share["id"],),
    ).fetchone()
    if owner is None:
        return []
    return reader_grants(owner["connection_id"], readers(conn, owner["connection_id"]))


def ensure_shares(conn: Conn, project_id: int) -> list[int]:
    """Keep a share of duckbuild for each history environment on this project's history account, while an
    environment reads it from another account; otherwise let it go. Returns the projects whose shares it checked.

    A kept share no longer wanted, because history was turned off or moved, or nobody reads it from another
    account, is marked removed, so its drop waits on a person like any other.
    """
    found = conn.execute(
        "select e.connection_id from projects p join environments e on e.id = p.history_environment_id"
        " where p.id = %s",
        (project_id,),
    ).fetchone()
    projects = [project_id]
    if found and found["connection_id"] is not None:
        projects += [
            r["id"]
            for r in conn.execute(
                "select p.id from projects p join environments e on e.id = p.history_environment_id"
                " where e.connection_id = %s and p.id <> %s",
                (found["connection_id"], project_id),
            ).fetchall()
        ]
    for pid in projects:
        _ensure_share(conn, pid)
    return projects


def _ensure_share(conn: Conn, project_id: int) -> None:
    owner = conn.execute(
        "select e.id, e.connection_id from projects p join environments e on e.id = p.history_environment_id"
        " where p.id = %s and e.connection_id is not null",
        (project_id,),
    ).fetchone()
    keep: int | None = None
    if owner and readers(conn, owner["connection_id"]):
        row = conn.execute(
            "insert into environment_shares (environment_id, name, database_name, managed, for_history, visibility)"
            " values (%s, %s, %s, true, true, 'discoverable')"
            " on conflict (environment_id, name) do update set managed = true, for_history = true,"
            " removed_at = null, database_name = excluded.database_name,"
            " access = 'restricted', visibility = 'discoverable', update_mode = 'automatic'"
            " returning id",
            (owner["id"], DATABASE, DATABASE),
        ).fetchone()
        assert row is not None
        keep = row["id"]
    conn.execute(
        "update environment_shares set removed_at = now() where for_history and removed_at is null"
        " and environment_id in (select id from environments where project_id = %s)"
        " and id is distinct from %s",
        (project_id, keep),
    )
