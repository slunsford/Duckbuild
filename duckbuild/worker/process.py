"""Running dbt as a child process, streaming its log and honouring cancellation."""

import contextlib
import os
import queue
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import LiteralString

from duckbuild.db import Conn

FLUSH_SECONDS = 0.5
TERMINATE_GRACE_SECONDS = 15.0
# The tables a run's or a task's log lines go in, and the column that names it there.
LOGS: dict[str, tuple[LiteralString, LiteralString]] = {
    "runs": ("run_logs", "run_id"),
    "tasks": ("task_logs", "task_id"),
}


class Heartbeat(threading.Thread):
    """Marks a run (or a task, from `table`) alive every few seconds for as long as it runs, and notices cancel
    requests."""

    def __init__(
        self, connect: Callable[[], Conn], run_id: int, interval: float = 10.0, *, table: str = "runs"
    ):
        super().__init__(daemon=True)
        assert table in LOGS
        self.connect = connect
        self.table: LiteralString = "tasks" if table == "tasks" else "runs"
        self.run_id = run_id
        self.interval = interval
        self.cancel_requested = threading.Event()
        self.stopped = threading.Event()

    def run(self) -> None:
        while not self.stopped.wait(self.interval):
            try:
                with self.connect() as conn:
                    row = conn.execute(
                        f"update {self.table} set heartbeat_at = now() where id = %s returning cancel_requested",
                        (self.run_id,),
                    ).fetchone()
                if row and row["cancel_requested"]:
                    self.cancel_requested.set()
            except Exception:
                pass  # A missed beat is fine; the next one retries.

    def stop(self) -> None:
        self.stopped.set()


class RunLog:
    """Writes a run's (or a task's, from `table`) log lines to Postgres in small batches, with secrets masked."""

    def __init__(self, conn: Conn, run_id: int, secrets: Sequence[str] = (), *, table: str = "runs"):
        self.conn = conn
        self.run_id = run_id
        self.logs, self.key = LOGS[table]
        self.secrets = [s for s in secrets if s]
        self.seq = (
            conn.execute(
                f"select coalesce(max(seq), 0) as n from {self.logs} where {self.key} = %s", (run_id,)
            ).fetchone()
            or {"n": 0}
        )["n"]
        self.pending: list[str] = []
        self.flushed_at = time.monotonic()

    def write(self, line: str) -> None:
        line = line.rstrip("\n")
        for secret in self.secrets:
            line = line.replace(secret, "****")
        self.pending.append(line)
        if len(self.pending) >= 100 or time.monotonic() - self.flushed_at >= FLUSH_SECONDS:
            self.flush()

    def flush(self) -> None:
        self.flushed_at = time.monotonic()
        if not self.pending:
            return
        rows = []
        for line in self.pending:
            self.seq += 1
            rows.append((self.run_id, self.seq, line))
        self.pending = []
        with self.conn.cursor() as cur:
            cur.executemany(f"insert into {self.logs} ({self.key}, seq, line) values (%s, %s, %s)", rows)


def run(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: dict[str, str],
    log: RunLog,
    should_cancel: Callable[[], bool],
    on_tick: Callable[[], None] | None = None,
) -> tuple[int, bool]:
    """Run to completion, stopping the process group if `should_cancel` turns true.

    `on_tick` is called often while dbt runs (at least every FLUSH_SECONDS), to pick up its other output.
    Returns (exit code, whether it was cancelled).
    """
    proc = subprocess.Popen(
        list(argv),
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        text=True,
        errors="replace",
        bufsize=1,
        # Its own process group, so cancelling also stops anything dbt started.
        start_new_session=True,
    )
    lines: queue.Queue[str | None] = queue.Queue()

    def read() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            lines.put(line)
        lines.put(None)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()

    try:
        return _follow(proc, lines, log, should_cancel, on_tick)
    except BaseException:
        # The worker is stopping (Ctrl-C, SIGTERM): don't leave dbt running on its own.
        _signal(proc, signal.SIGKILL)
        raise


def _follow(
    proc, lines, log: RunLog, should_cancel: Callable[[], bool], on_tick: Callable[[], None] | None = None
) -> tuple[int, bool]:
    cancelled = False
    terminate_at: float | None = None
    done = False
    while not done:
        try:
            line = lines.get(timeout=FLUSH_SECONDS)
            if line is None:
                done = True
            else:
                log.write(line)
        except queue.Empty:
            log.flush()
        if on_tick:
            on_tick()
        now = time.monotonic()
        if not cancelled and should_cancel():
            cancelled = True
            log.write("Cancelling: stopping dbt.")
            _signal(proc, signal.SIGTERM)
            terminate_at = now + TERMINATE_GRACE_SECONDS
        if terminate_at and now >= terminate_at and proc.poll() is None:
            _signal(proc, signal.SIGKILL)
            terminate_at = None
    log.flush()
    return proc.wait(), cancelled


def killed_message(exit_code: int) -> str | None:
    """What to tell people when dbt didn't exit but was stopped by a signal (a negative exit code), else None."""
    if exit_code >= 0:
        return None
    if -exit_code == signal.SIGKILL:
        return (
            "dbt was killed by the system (SIGKILL) before it finished, most likely because the host ran out of"
            " memory. Give the host more memory, or lower the environment's dbt threads."
        )
    try:
        name = signal.Signals(-exit_code).name
    except ValueError:
        name = f"signal {-exit_code}"
    return f"dbt was stopped by {name} before it finished."


def _signal(proc: subprocess.Popen, sig: int) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, sig)
