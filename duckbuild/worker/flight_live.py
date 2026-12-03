"""Reading the logs of flight runs people are watching, on a thread of the worker's own.

A run's page asks for the run again every couple of seconds while it's going. Until it stops asking, this reads the
run's log from MotherDuck, whatever the worker's main loop is doing. A run that turns out to have finished is recorded
as the main loop would, so its page doesn't wait behind a dbt build.
"""

import contextlib
import logging
import time
from typing import Any

from duckbuild import flights
from duckbuild.db import Conn
from duckbuild.worker import flights as flight_work
from duckbuild.worker.errors import RunError

log = logging.getLogger(__name__)

SECONDS = 2.0
# A page that hasn't asked for this long has been closed.
WATCHED = "x.watched_at > now() - interval '15 seconds'"


def watched(conn: Conn) -> list[dict[str, Any]]:
    """The runs being watched that have started, production's and pull requests', with their environments."""
    return conn.execute(
        "select 'flight_runs' as source, x.id, x.run_number, x.flight_version, f.flight_id, f.id as flight,"
        " f.environment_id from flight_runs x join flights f on f.id = x.flight_id"
        f" where {WATCHED} and x.status in ('pending', 'running') and x.run_number is not null"
        " union all"
        " select 'pull_request_flight_runs', x.id, x.run_number, x.flight_version, x.flight_id, null,"
        " r.environment_id from pull_request_flight_runs x join runs r on r.id = x.run_id"
        f" where {WATCHED} and x.status = 'running' order by environment_id, id"
    ).fetchall()


def read(worker: Any, conn: Conn, api: Any, run: dict[str, Any], token: str) -> None:
    """Bring one watched run's log, and production's statuses, up to date."""
    flight_work.keep_chart(conn, api, run["flight_id"], run["flight_version"])
    with contextlib.suppress(RunError):  # A run that's only starting has no log yet.
        lines = api.logs(run["flight_id"], run["run_number"], flights.LOG_LINES + 1)
        text, truncated = flight_work.kept_log(lines, [token])
        # Whoever records the end of the run has its whole log, so never write over that.
        conn.execute(
            f"update {run['source']} set log = %s, log_truncated = %s where id = %s and status in ('pending', 'running')",
            (text, truncated, run["id"]),
        )
    if run["flight"] is None:
        return  # Its check is waiting on it, and records how it ends.
    locked = conn.execute(
        "select pg_try_advisory_lock(%s, %s) as ok", (flight_work.LOCK_SPACE, run["environment_id"])
    ).fetchone()
    if not (locked and locked["ok"]):
        return  # The main loop is reading this environment's runs now.
    try:
        flight = conn.execute("select * from flights where id = %s", (run["flight"],)).fetchone()
        if flight is not None:
            flight_work.read_runs(worker, conn, api, flight, token)
    finally:
        conn.execute("select pg_advisory_unlock(%s, %s)", (flight_work.LOCK_SPACE, run["environment_id"]))


class Reader:
    """Keeps a connection to MotherDuck open for each environment with a watched run, since opening one is slow."""

    def __init__(self, worker: Any):
        self.worker = worker
        self.open: dict[int, tuple[contextlib.ExitStack, Any, str]] = {}

    def close(self, environment_id: int) -> None:
        stack, _, _ = self.open.pop(environment_id)
        with contextlib.suppress(Exception):
            stack.close()

    def api(self, conn: Conn, environment_id: int) -> tuple[Any, str]:
        if environment_id not in self.open:
            env = conn.execute(
                "select e.id, e.name, s.sealed from environments e join connections c on c.id = e.connection_id"
                " left join secrets s on s.id = c.token_secret_id where e.id = %s",
                (environment_id,),
            ).fetchone()
            assert env is not None
            token = self.worker._open_token(env)
            stack = contextlib.ExitStack()
            api = stack.enter_context(self.worker.flight_api(token, self.worker.settings.work_dir))
            self.open[environment_id] = (stack, api, token)
        _, api, token = self.open[environment_id]
        return api, token

    def once(self, conn: Conn) -> int:
        """Read every watched run once. Returns how many there are."""
        found = watched(conn)
        for environment_id in set(self.open) - {r["environment_id"] for r in found}:
            self.close(environment_id)
        for run in found:
            try:
                api, token = self.api(conn, run["environment_id"])
                read(self.worker, conn, api, run, token)
            except Exception as e:
                log.warning("Couldn't read watched flight run %s: %s", run["id"], e)
                if run["environment_id"] in self.open:
                    self.close(run["environment_id"])
        return len(found)


def serve(worker: Any) -> None:
    reader = Reader(worker)
    while True:
        try:
            with worker.connect() as conn:
                while True:
                    reader.once(conn)
                    time.sleep(SECONDS)
        except Exception:
            log.exception("Reading watched flight runs failed; retrying shortly")
            time.sleep(5)
