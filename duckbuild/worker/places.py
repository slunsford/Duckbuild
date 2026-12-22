"""Whose turn it is. Two runs never write the same thing at once, and a run holds only what its current step writes.

Each environment has a queue for its target database (dbt steps, pull requests' included, cleanups and data diff
saves), one for deploying flights, one for guides and one for dives. A run or task takes a place in a queue and holds
it while it writes; Postgres allows one holder each, however many workers run. Waiting on flights holds nothing.

A worker also does one thing at a time, since a build can take all the memory there is: `Turn` is the worker's own.
It's given up while waiting in a queue or on flights, so another run gets on with its build meanwhile.
"""

import threading
import time
from typing import TYPE_CHECKING, Any

from duckbuild import runs, steps
from duckbuild.db import Conn
from duckbuild.worker import process
from duckbuild.worker.errors import Cancelled

if TYPE_CHECKING:
    from duckbuild.worker.main import Worker

BUILD, DEPLOY, GUIDES, DIVES = "build", "deploy", "guides", "dives"
QUEUE_OF = {
    steps.DBT: BUILD,
    steps.DEPLOY_FLIGHTS: DEPLOY,
    steps.PUBLISH_GUIDES: GUIDES,
    steps.PUBLISH_DIVES: DIVES,
}
WAIT_SECONDS = 1.0
# The queues a queued run `q` or task `q` starts in, as SQL. A run starts in the queue of the first step it
# runs itself.
RUN_QUEUES = (
    "case when q.kind = 'diff_save' then array['build']"
    " when q.kind <> 'job' then '{}'::text[]"
    " else (select case s.kind when 'dbt' then array['build'] when 'deploy_flights' then array['deploy']"
    "   when 'publish_guides' then array['guides'] when 'publish_dives' then array['dives'] else '{}'::text[] end"
    "   from run_steps s where s.run_id = q.id and s.from_run_id is null order by s.position limit 1) end"
)
TASK_QUEUES = "case q.kind when 'removal' then array['guides', 'dives'] else array['build'] end"


def lock(conn: Conn) -> None:
    """Places are given out one at a time, until the transaction ends."""
    conn.execute("select pg_advisory_xact_lock(hashtext('duckbuild.claim'))")


def hold(conn: Conn, source: str, row: dict[str, Any], queues: list[str]) -> None:
    column = "task_id" if source == "tasks" else "run_id"
    for queue in queues:
        conn.execute(
            f"insert into queue_places (environment_id, queue, {column}, holding) values (%s, %s, %s, true)",
            (row["environment_id"], queue, row["id"]),
        )


def leave(conn: Conn, source: str, row_id: int) -> None:
    """Give up every place a run or task has, and let whoever's waiting know."""
    column = "task_id" if source == "tasks" else "run_id"
    if conn.execute(f"delete from queue_places where {column} = %s returning 1", (row_id,)).fetchone():
        conn.execute(f"notify {runs.NOTIFY_CHANNEL}")


class Turn:
    """The worker's own turn to do heavy work. Whoever waits for it goes before a new run is claimed."""

    def __init__(self) -> None:
        self._free = threading.Condition()
        self._taken = False
        self._waiting = 0

    def try_take(self) -> bool:
        with self._free:
            if self._taken or self._waiting:
                return False
            self._taken = True
            return True

    def take(self) -> None:
        with self._free:
            self._waiting += 1
            try:
                while self._taken:
                    self._free.wait()
                self._taken = True
            finally:
                self._waiting -= 1

    def give_up(self) -> None:
        with self._free:
            self._taken = False
            self._free.notify()


class Places:
    """A running run's place: the queue it holds, and the worker's turn. It starts with what claiming it took."""

    def __init__(
        self,
        worker: Worker,
        conn: Conn,
        run: dict[str, Any],
        heartbeat: process.Heartbeat,
        log_writer: process.RunLog,
    ) -> None:
        self.worker, self.conn, self.run = worker, conn, run
        self.heartbeat, self.log = heartbeat, log_writer
        self.has_turn = True
        held = conn.execute(
            "select queue from queue_places where run_id = %s and holding", (run["id"],)
        ).fetchone()
        self.queue: str | None = held["queue"] if held else None

    def enter(self, queue: str | None) -> bool:
        """Leave the queue the run is in and wait for a turn in another, or with None for neither it nor the worker's.
        Returns whether it waited. Raises Cancelled."""
        if queue == self.queue and self.has_turn == (queue is not None):
            return False
        waited = False
        if queue != self.queue:
            leave(self.conn, "runs", self.run["id"])
            self.queue = None
            if queue is not None:
                waited = self._wait(queue)
        if queue is None:
            self.pause()
        elif not self.has_turn:
            self.worker.turn.take()
            self.has_turn = True
            self.worker.paused.discard(self.run["id"])
        return waited

    def pause(self) -> None:
        """Let the worker get on with something else."""
        if self.has_turn:
            self.has_turn = False
            self.worker.paused.add(self.run["id"])
            self.worker.turn.give_up()
            self.conn.execute(f"notify {runs.NOTIFY_CHANNEL}")

    def _wait(self, queue: str) -> bool:
        place = self.conn.execute(
            "insert into queue_places (environment_id, queue, run_id) values (%s, %s, %s) returning id",
            (self.run["environment_id"], queue, self.run["id"]),
        ).fetchone()
        assert place is not None
        waited = False
        while True:
            ahead = take(self.conn, place["id"])
            if ahead is None:
                self.queue = queue
                return waited
            if not waited:
                waited = True
                self.log.write(f"Waiting for {ahead}.")
                self.log.flush()
                self.pause()
            if self.heartbeat.cancel_requested.is_set():
                raise Cancelled()
            self.worker.check_stopping()
            time.sleep(WAIT_SECONDS)


def take(conn: Conn, place_id: int) -> str | None:
    """Hold a place if it's next. Returns what's ahead of it otherwise, as words."""
    with conn.transaction():
        lock(conn)
        ahead = conn.execute(
            "select a.run_id, (select number from runs where id = a.run_id) as number from queue_places p"
            " join queue_places a on a.environment_id = p.environment_id"
            " and a.queue = p.queue and a.id <> p.id and (a.holding or a.id < p.id)"
            " where p.id = %s order by a.holding desc, a.id limit 1",
            (place_id,),
        ).fetchone()
        if ahead is None:
            conn.execute("update queue_places set holding = true, since = now() where id = %s", (place_id,))
            return None
    return f"run #{ahead['number']}" if ahead["run_id"] else "a maintenance task"
