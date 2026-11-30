"""Reading the rows a saved data diff wrote to MotherDuck, a page at a time, for query_data_diff.

The web app can't open tokens, so it leaves a request in diff_queries and waits; the worker answers it on a thread
of its own (worker/diff_queries.py), so a page never waits behind a dbt build. The answer is read once and deleted.
"""

import time
from collections.abc import Callable
from typing import Any

from duck_wrangler import diffs
from duck_wrangler.db import Conn

NOTIFY_CHANNEL = "duck_wrangler_diff_queries"
KINDS = ("added", "removed", "changed")
# How long the API waits for the worker, and how long an answer nobody collected is kept.
WAIT_SECONDS = 30
SWEEP_AFTER = "2 minutes"


class Unavailable(Exception):
    """Why the rows can't be read, in a sentence."""


def saved_table(conn: Conn, run_id: int, model: str, kind: str) -> tuple[list[str], dict[str, Any]]:
    """The saved table holding a model's rows of one kind, as [database, schema, table], and the model's diff.

    The tables stay this run's until the pull request's cleanup drops them, or another save writes the same
    tables (a newer run of the job, or another job's run that saves the same model to the same place).
    """
    diff = diffs.load(conn, run_id)
    if diff is None:
        raise Unavailable(f"Run {run_id} has no data diff.")
    match = [m for m in diff["models"] if model in (m["unique_id"], m["name"])]
    if not match:
        raise Unavailable(f"Run {run_id}'s data diff has no model named {model}.")
    m = match[0]
    if not diff["saved_to"]:
        raise Unavailable(
            f"Run {run_id}'s data diff hasn't been saved to MotherDuck. Save it with save_data_diff, then ask again."
        )
    table = f"{m['name']}__{kind}"
    if table not in diff["saved_tables"]:
        if kind == "changed" and not m["primary_key"]:
            raise Unavailable(f"{m['name']} has no key, so only its added and removed rows were saved.")
        raise Unavailable(f"Saving run {run_id}'s data diff made no {table} table.")
    row = conn.execute(
        "select r.project_id, r.pr_number, pr.state from runs r left join pull_requests pr"
        " on pr.project_id = r.project_id and pr.number = r.pr_number where r.id = %s",
        (run_id,),
    ).fetchone()
    if row is None or row["state"] != "open":
        raise Unavailable("The pull request is closed, so its cleanup has dropped the saved tables.")
    newer = conn.execute(
        "select d.run_id from data_diffs d join runs s on s.id = d.save_run_id"
        " where d.saved_to = %s and %s = any(d.saved_tables) and d.run_id <> %s"
        " and s.finished_at > (select s2.finished_at from data_diffs d2 join runs s2 on s2.id = d2.save_run_id"
        "                      where d2.run_id = %s)"
        " order by s.finished_at desc limit 1",
        (diff["saved_to"], table, run_id, run_id),
    ).fetchone()
    if newer:
        raise Unavailable(
            f"Run {newer['run_id']}'s saved diff has replaced {table} since, so ask with that run instead."
        )
    database, schema = diff["saved_to"].split(".", 1)
    return [database, schema, table], m


def request(
    connect: Callable[[], Any], run_id: int, environment_id: int, relation: list[str], offset: int, limit: int
) -> dict[str, Any]:
    """Ask the worker for a page and wait for it. Returns the answered row, already deleted.

    `connect` gives a connection that commits on leaving, so the worker sees the request and the API never holds
    one open while it waits.
    """
    with connect() as conn:
        query_id = conn.execute(
            "insert into diff_queries (run_id, environment_id, relation, row_offset, row_limit)"
            " values (%s, %s, %s, %s, %s) returning id",
            (run_id, environment_id, relation, offset, limit),
        ).fetchone()["id"]
        conn.execute(f"notify {NOTIFY_CHANNEL}")
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        with connect() as conn:
            row = conn.execute(
                "delete from diff_queries where id = %s and status in ('done', 'failed') returning *",
                (query_id,),
            ).fetchone()
            if row is not None:
                return row
            if time.monotonic() >= deadline:
                conn.execute("delete from diff_queries where id = %s", (query_id,))
                raise TimeoutError
        time.sleep(0.25)
