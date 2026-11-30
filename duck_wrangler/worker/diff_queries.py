"""Answering requests for pages of a saved data diff, on a thread of the worker's own.

The main loop can spend an hour in a dbt build; these only read a table, so they don't wait for it. Each answer is
one page of rows from a table the diff's save wrote, read as the run's environment's service account.
"""

import json
import logging
import threading
from pathlib import Path
from typing import Any

import duckdb

from duck_wrangler import diff_queries
from duck_wrangler.worker.diff import quote, value
from duck_wrangler.worker.errors import RunError

log = logging.getLogger(__name__)

# A page that takes longer than this is stopped; it's a plain read of one table, so it shouldn't.
QUERY_SECONDS = 60


def page(
    conn: duckdb.DuckDBPyConnection, relation: list[str], offset: int, limit: int
) -> tuple[list[str], list[list[Any]], int]:
    """(columns, rows, total) for one page of a saved table, in a stable order."""
    table = ".".join(quote(p) for p in relation)
    timer = threading.Timer(QUERY_SECONDS, conn.interrupt)
    timer.start()
    try:
        total = conn.execute(f"select count(*) from {table}").fetchone()
        cursor = conn.execute(f"select * from {table} order by all limit {int(limit)} offset {int(offset)}")
        columns = [d[0] for d in cursor.description or []]
        rows = [[value(v) for v in row] for row in cursor.fetchall()]
    except duckdb.Error as e:
        message = str(e).splitlines()[0][:300]
        raise RunError(f"Couldn't read {'.'.join(relation)}: {message}") from e
    finally:
        timer.cancel()
    return columns, rows, int(total[0]) if total else 0


def read_page(
    token: str, relation: list[str], offset: int, limit: int, work_dir: Path
) -> tuple[list[str], list[list[Any]], int]:
    """One page of a saved table, read as the token's account."""
    from duck_wrangler.worker.motherduck import connect

    with connect(token, work_dir) as conn:
        return page(conn, relation, offset, limit)


def answer_pending(worker: Any) -> int:
    """Answer every waiting request, and sweep answers nobody collected. Returns how many were answered."""
    from duck_wrangler.worker.main import ENVIRONMENT_FOR_RUN

    answered = 0
    with worker.connect() as conn:
        conn.execute(
            f"delete from diff_queries where requested_at < now() - interval '{diff_queries.SWEEP_AFTER}'"
        )
        while query := conn.execute(
            "update diff_queries set status = 'running' where id = ("
            "  select id from diff_queries where status = 'requested' order by id limit 1 for update skip locked"
            ") returning *"
        ).fetchone():
            answered += 1
            try:
                env = conn.execute(ENVIRONMENT_FOR_RUN, (query["environment_id"],)).fetchone()
                if env is None:
                    raise RunError("The environment is gone.")
                token = worker._open_token(env)
                columns, rows, total = worker.read_diff_page(
                    token,
                    list(query["relation"]),
                    query["row_offset"],
                    query["row_limit"],
                    worker.settings.work_dir,
                )
                conn.execute(
                    "update diff_queries set status = 'done', columns = %s, rows = %s::jsonb, total = %s,"
                    " answered_at = now() where id = %s",
                    (columns, json.dumps(rows, default=str), total, query["id"]),
                )
            except RunError as e:
                conn.execute(
                    "update diff_queries set status = 'failed', error = %s, answered_at = now() where id = %s",
                    (str(e), query["id"]),
                )
            except Exception as e:
                log.exception("Answering diff query %s failed unexpectedly", query["id"])
                conn.execute(
                    "update diff_queries set status = 'failed', error = %s, answered_at = now() where id = %s",
                    (f"Internal error: {type(e).__name__}", query["id"]),
                )
    return answered


def serve(worker: Any, stop: threading.Event | None = None) -> None:
    """Answer requests as they arrive, until `stop` is set."""
    while stop is None or not stop.is_set():
        try:
            with worker.connect() as listener:
                listener.execute(f"listen {diff_queries.NOTIFY_CHANNEL}")
                while stop is None or not stop.is_set():
                    answer_pending(worker)
                    for _ in listener.notifies(timeout=5.0, stop_after=1):
                        pass
        except Exception:
            log.exception("Answering data diff queries failed; retrying shortly")
            if stop is not None and stop.wait(5):
                return
            if stop is None:
                threading.Event().wait(5)
