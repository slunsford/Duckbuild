"""Deploying a flights environment's flights, and following their runs in MotherDuck."""

import logging
import shutil
import time
from typing import TYPE_CHECKING, Any

from duck_wrangler import alerts, flights, landings
from duck_wrangler.db import Conn
from duck_wrangler.worker import process
from duck_wrangler.worker.errors import RunError

if TYPE_CHECKING:
    from duck_wrangler.worker.main import Worker

log = logging.getLogger(__name__)

# How often each environment's runs are read: often while one is starting or running, else once a minute.
BUSY_SECONDS = 5.0
IDLE_SECONDS = 60.0
# How many of a flight's newest runs each check reads.
RUNS_READ = 20
# Keeps two workers from following one environment at once.
LOCK_SPACE = 0x0F1167


# Deploying


def deploy(worker: Worker, conn: Conn, run: dict[str, Any]) -> None:
    """Push every flight in the environment's flights directory that differs from what's deployed."""
    from duck_wrangler.worker.main import ENVIRONMENT_FOR_RUN

    run_dir = worker.settings.work_dir / "runs" / str(run["id"])
    log_writer = process.RunLog(conn, run["id"])
    heartbeat = process.Heartbeat(worker.connect, run["id"], worker.heartbeat_seconds)
    heartbeat.start()
    try:
        env = conn.execute(ENVIRONMENT_FOR_RUN, (run["environment_id"],)).fetchone()
        assert env is not None
        project = conn.execute("select repo_url from projects where id = %s", (env["project_id"],)).fetchone()
        assert project is not None
        token = worker._open_token(env)
        log_writer.secrets.append(token)
        _, sha, checkout = worker._checkout(conn, run, env, project, log_writer, run_dir)
        worker._deployment_started(conn, run["id"], log_writer)
        found, problems = flights.scan(checkout, env["flights_dir"])
        overrides = {
            r["name"]: r["value"]
            for r in conn.execute(
                "select name, value from environment_flight_config where environment_id = %s order by name",
                (env["id"],),
            ).fetchall()
        }
        if overrides and found:
            log_writer.write(f"Config from {env['name']}, over each flight's own: {', '.join(overrides)}")
            for flight in found:
                flight.config = {**(flight.config or {}), **overrides}
        for problem in problems:
            log_writer.write(f"Couldn't read {problem}")
        ok = not problems
        if found:
            log_writer.write(
                f"Found {len(found)} flight{'s' if len(found) != 1 else ''} in {env['flights_dir']}/: "
                + ", ".join(f.name for f in found)
            )
        elif not problems:
            log_writer.write(f"There are no flights in {env['flights_dir']}/ at {sha[:12]}.")
        with worker.flight_api(token, worker.settings.work_dir) as api:
            ok = _push(conn, api, env, run, sha, found, list(overrides), log_writer) and ok
        _missing(conn, env, found, problems, log_writer)
        worker._finish(conn, run["id"], "success" if ok else "failed", exit_code=0 if ok else 1)
    except RunError as e:
        log_writer.write(f"Run stopped: {e}")
        worker._finish(conn, run["id"], "error", error=str(e))
    except Exception as e:
        log.exception("Deploy run %s failed unexpectedly", run["id"])
        log_writer.write("Run stopped by an internal error; see the worker log.")
        worker._finish(conn, run["id"], "error", error=f"Internal error: {type(e).__name__}")
    finally:
        heartbeat.stop()
        log_writer.flush()
        shutil.rmtree(run_dir, ignore_errors=True)
    worker._alert(conn, run["id"])


def _push(
    conn: Conn,
    api: Any,
    env: dict[str, Any],
    run: dict[str, Any],
    sha: str,
    found: list[flights.Flight],
    override_keys: list[str],
    log_writer: process.RunLog,
) -> bool:
    ok = True
    deployed = {f["flight_name"]: f for f in api.list_flights()} if found else {}
    by_id = {str(f["flight_id"]): f for f in deployed.values()}
    ours = {
        r["name"]: r
        for r in conn.execute("select * from flights where environment_id = %s", (env["id"],)).fetchall()
    }
    # Flight names are per account: another environment deploying as the same account owns its names.
    taken = {
        r["name"]: r["environment_name"]
        for r in conn.execute(
            "select f.name, e.name as environment_name from flights f join environments e on e.id = f.environment_id"
            " where e.connection_id = %s and e.id <> %s",
            (env["connection_id"], env["id"]),
        ).fetchall()
    }
    snapshot_done = False
    for flight in found:
        for note in flight.notes:
            log_writer.write(f"{flight.name}: {note}")
        if flight.name in taken:
            log_writer.write(
                f"Didn't deploy {flight.name}: {taken[flight.name]} already deploys a flight by that name"
                f" as {env['service_account']}."
            )
            ok = False
            continue
        mine = ours.get(flight.name)
        current = by_id.get(str(mine["flight_id"])) if mine else None
        if mine and current is None:
            log_writer.write(f"{flight.name} is no longer in MotherDuck; deploying it again.")
        if current is None and flight.name in deployed:
            current = deployed[flight.name]
            log_writer.write(
                f"Taking over {flight.name}, which {env['service_account']} already has in MotherDuck."
            )
        try:
            if current is None:
                wanted = flights.changes(flight, None)
                if not snapshot_done:
                    snapshot_done = _snapshot(api, env, run, log_writer)
                made = api.create(flight.name, wanted)
                flight_id, version = made["flight_id"], made["current_version"]
                log_writer.write(f"Created {flight.name} (version {version})")
            else:
                flight_id = current["flight_id"]
                existing = api.version(flight_id, current["current_version"])
                dropped = [k for k in (mine["override_keys"] if mine else []) if k not in override_keys]
                if dropped and flight.config is None:
                    # The repository says nothing about config: keep MotherDuck's, less what the environment set.
                    flight.config = {
                        k: v for k, v in (existing.get("config") or {}).items() if k not in dropped
                    }
                wanted = flights.changes(flight, existing)
                if wanted:
                    if not snapshot_done:
                        snapshot_done = _snapshot(api, env, run, log_writer)
                    version = api.update(flight_id, wanted)["current_version"]
                    log_writer.write(f"Updated {flight.name}: {flights.describe(wanted)} (version {version})")
                else:
                    version = current["current_version"]
                    log_writer.write(f"{flight.name} is up to date (version {version})")
        except RunError as e:
            log_writer.write(f"Couldn't deploy {flight.name}: {e}")
            ok = False
            continue
        changed = current is None or bool(wanted)
        conn.execute(
            "insert into flights (environment_id, name, path, flight_id, version, deployed_sha, deployed_at,"
            " deployed_run_id, override_keys)"
            " values (%(env)s, %(name)s, %(path)s, %(id)s, %(version)s, %(sha)s, now(), %(run)s, %(keys)s)"
            " on conflict (environment_id, name) do update set path = excluded.path,"
            " override_keys = excluded.override_keys,"
            " flight_id = excluded.flight_id, version = excluded.version, missing_since = null,"
            " deployed_sha = case when %(changed)s or flights.flight_id <> excluded.flight_id"
            "   then excluded.deployed_sha else flights.deployed_sha end,"
            " deployed_at = case when %(changed)s or flights.flight_id <> excluded.flight_id"
            "   then excluded.deployed_at else flights.deployed_at end,"
            " deployed_run_id = case when %(changed)s or flights.flight_id <> excluded.flight_id"
            "   then excluded.deployed_run_id else flights.deployed_run_id end",
            {
                "env": env["id"],
                "name": flight.name,
                "path": flight.path,
                "id": str(flight_id),
                "version": version,
                "sha": sha,
                "run": run["id"],
                "changed": changed,
                "keys": override_keys,
            },
        )
    return ok


def _snapshot(api: Any, env: dict[str, Any], run: dict[str, Any], log_writer: process.RunLog) -> bool:
    """Take a named snapshot of the environment's database before the first change, so it can be restored.

    A database that doesn't exist yet has nothing to keep. A plan without named snapshots can't take one, which
    is logged; the deploy goes on.
    """
    database = env["target_database"]
    try:
        if not api.database_exists(database):
            return True
        name = flights.snapshot_name(run["id"])
        api.snapshot(database, name)
        log_writer.write(f"Took the snapshot {name} of {database}")
    except RunError as e:
        log_writer.write(f"Couldn't take a named snapshot of {database}, so deploying without one: {e}")
    return True


def _missing(
    conn: Conn,
    env: dict[str, Any],
    found: list[flights.Flight],
    problems: list[str],
    log_writer: process.RunLog,
) -> None:
    """Mark flights that are no longer in the repository. They stay deployed until a person deletes them."""
    names = [f.name for f in found]
    unreadable = [p.split(":", 1)[0] for p in problems]
    for row in conn.execute(
        "update flights set missing_since = coalesce(missing_since, now())"
        " where environment_id = %s and not (name = any(%s)) and not (path = any(%s)) returning name",
        (env["id"], names, unreadable),
    ).fetchall():
        log_writer.write(
            f"{row['name']} is no longer in {env['flights_dir']}/. It stays deployed in MotherDuck"
            " until someone deletes it there."
        )


# Following runs


def follow(worker: Worker) -> None:
    """Start the flight runs people asked for, pass on cancels, and read new runs and their logs."""
    with worker.connect() as conn:
        envs = conn.execute(
            "select e.id, e.name, s.sealed,"
            " exists (select 1 from flight_runs r join flights f on f.id = r.flight_id"
            "   where f.environment_id = e.id and (r.status in ('requested', 'pending', 'running')"
            "   or r.cancel_requested)) as busy"
            " from environments e join connections c on c.id = e.connection_id"
            " left join secrets s on s.id = c.token_secret_id"
            " where e.kind = 'flights' and exists (select 1 from flights f where f.environment_id = e.id)"
            " order by e.id"
        ).fetchall()
        now = time.monotonic()
        for env in envs:
            last = worker.flights_checked.get(env["id"])
            if last is not None and now - last < (BUSY_SECONDS if env["busy"] else IDLE_SECONDS):
                continue
            locked = conn.execute(
                "select pg_try_advisory_lock(%s, %s) as ok", (LOCK_SPACE, env["id"])
            ).fetchone()
            if not (locked and locked["ok"]):
                continue
            try:
                worker.flights_checked[env["id"]] = now
                follow_environment(worker, conn, env)
            except RunError as e:
                log.warning("Couldn't follow the flights of %s: %s", env["name"], e)
                _fail_requests(conn, env["id"], str(e))
            finally:
                conn.execute("select pg_advisory_unlock(%s, %s)", (LOCK_SPACE, env["id"]))


def _fail_requests(conn: Conn, env_id: int, error: str) -> None:
    conn.execute(
        "update flight_runs r set status = 'error', error = %s, ended_at = now()"
        " from flights f where f.id = r.flight_id and f.environment_id = %s and r.status = 'requested'",
        (error, env_id),
    )


def follow_environment(worker: Worker, conn: Conn, env: dict[str, Any]) -> None:
    token = worker._open_token(env)
    with worker.flight_api(token, worker.settings.work_dir) as api:
        for request in conn.execute(
            "select r.id, f.flight_id, f.name from flight_runs r join flights f on f.id = r.flight_id"
            " where f.environment_id = %s and r.status = 'requested' order by r.id",
            (env["id"],),
        ).fetchall():
            try:
                started = run_values(api.run(request["flight_id"]))
            except RunError as e:
                conn.execute(
                    "update flight_runs set status = 'error', error = %s, ended_at = now() where id = %s",
                    (f"MotherDuck didn't start the run: {e}", request["id"]),
                )
                continue
            conn.execute(
                "update flight_runs set run_number = %(run_number)s, run_uuid = %(run_uuid)s, status = %(status)s,"
                " is_scheduled = %(is_scheduled)s, flight_version = %(flight_version)s,"
                " started_at = %(started_at)s where id = %(id)s",
                {**started, "id": request["id"]},
            )
        for cancel in conn.execute(
            "select r.id, r.run_number, f.flight_id from flight_runs r join flights f on f.id = r.flight_id"
            " where f.environment_id = %s and r.cancel_requested and r.run_number is not null",
            (env["id"],),
        ).fetchall():
            try:
                api.cancel(cancel["flight_id"], cancel["run_number"])
            except RunError as e:
                log.info("Couldn't cancel flight run %s: %s", cancel["id"], e)
            conn.execute("update flight_runs set cancel_requested = false where id = %s", (cancel["id"],))

        for flight in conn.execute(
            "select * from flights where environment_id = %s order by name", (env["id"],)
        ).fetchall():
            try:
                read_runs(worker, conn, api, flight, token)
            except RunError as e:
                log.warning("Couldn't read the runs of flight %s: %s", flight["name"], e)


def run_values(row: dict[str, Any]) -> dict[str, Any]:
    exit_code = row.get("exit_code")
    return {
        "run_number": row["run_number"],
        "run_uuid": str(row["run_id"]) if row.get("run_id") else None,
        "status": flights.run_status(row.get("status"), exit_code),
        "is_scheduled": bool(row.get("is_scheduled")),
        "flight_version": row.get("flight_version"),
        "started_by": row.get("started_by_name"),
        "created_at": row.get("created_at"),
        "started_at": row.get("started_at"),
        "ended_at": row.get("ended_at") or row.get("cancelled_at"),
        "exit_code": exit_code,
    }


def read_runs(worker: Worker, conn: Conn, api: Any, flight: dict[str, Any], token: str) -> None:
    """Record the flight's newest runs. A run that has just finished gets its log, and may send an alert.

    The first time a flight is read, its history comes in without alerts: a failure from before Duck Wrangler
    deployed it isn't news.
    """
    first = flight["checked_at"] is None
    for found in sorted(api.runs(flight["flight_id"], RUNS_READ), key=lambda r: r["run_number"]):
        values = run_values(found)
        known = conn.execute(
            "select id, status from flight_runs where flight_id = %s and run_number = %s",
            (flight["id"], values["run_number"]),
        ).fetchone()
        if known and known["status"] in flights.FINISHED:
            continue
        row = conn.execute(
            "insert into flight_runs (flight_id, run_number, run_uuid, status, is_scheduled, flight_version,"
            " started_by, created_at, started_at, ended_at, exit_code)"
            " values (%(flight)s, %(run_number)s, %(run_uuid)s, %(status)s, %(is_scheduled)s, %(flight_version)s,"
            " %(started_by)s, coalesce(%(created_at)s, now()), %(started_at)s, %(ended_at)s, %(exit_code)s)"
            " on conflict (flight_id, run_number) do update set run_uuid = excluded.run_uuid,"
            " status = excluded.status, is_scheduled = excluded.is_scheduled,"
            " flight_version = excluded.flight_version,"
            " started_by = coalesce(flight_runs.started_by, excluded.started_by),"
            " started_at = excluded.started_at, ended_at = excluded.ended_at, exit_code = excluded.exit_code"
            " returning id",
            {**values, "flight": flight["id"]},
        ).fetchone()
        assert row is not None
        if values["status"] not in flights.FINISHED:
            continue
        try:
            lines = api.logs(flight["flight_id"], values["run_number"], flights.LOG_LINES + 1)
        except RunError as e:
            lines = [f"Duck Wrangler couldn't read this run's log: {e}"]
        truncated = len(lines) > flights.LOG_LINES
        text = "\n".join(lines[-flights.LOG_LINES :]).replace(token, "****")
        conn.execute(
            "update flight_runs set log = %s, log_truncated = %s where id = %s", (text, truncated, row["id"])
        )
        try:
            with conn.transaction():
                alerts.on_flight_run_finished(conn, row["id"], worker.settings.base_url, quiet=first)
        except Exception:
            log.exception("Couldn't evaluate alerts for flight run %s", row["id"])
        if values["status"] == "succeeded" and not first and landings.watched(conn, flight["id"]):
            land(conn, api, flight, row["id"], values, text, truncated)
    conn.execute("update flights set checked_at = now() where id = %s", (flight["id"],))


def land(
    conn: Conn,
    api: Any,
    flight: dict[str, Any],
    flight_run_id: int,
    values: dict[str, Any],
    log_text: str,
    truncated: bool,
) -> None:
    """A watched flight succeeded: note which tables it wrote, publish them to the share's readers, and record a
    landing for each job watching it."""
    env = conn.execute(
        "select e.target_database, s.name as share_name, s.update_mode from environments e"
        " left join environment_shares s on s.environment_id = e.id and s.managed and s.removed_at is null"
        " where e.id = %s order by s.id desc limit 1",
        (flight["environment_id"],),
    ).fetchone()
    assert env is not None
    database = env["target_database"]
    # A truncated log may have lost some of its effects, so it only counts when it's whole.
    wrote = None if truncated else landings.effects(log_text, database)
    if wrote is None and values["run_uuid"]:
        try:
            wrote = landings.written(api.queries(flight["flight_id"], values["run_uuid"]), database)
        except RunError as e:
            log.info("Couldn't read the queries of %s's run %s: %s", flight["name"], values["run_number"], e)
    wrote = landings.in_database(wrote, database)
    try:
        log.info(
            "%s for %s's run %s",
            api.publish(database, env["share_name"], env["update_mode"]),
            flight["name"],
            values["run_number"],
        )
    except RunError as e:
        log.warning("Couldn't publish %s's new data to the share's readers: %s", flight["name"], e)
    conn.execute("update flight_runs set wrote = %s where id = %s", (wrote, flight_run_id))
    landings.record(conn, flight_run_id)
