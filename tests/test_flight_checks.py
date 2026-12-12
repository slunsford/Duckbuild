"""Reading a flight run's log for its check: progress lines, charts, warnings and outside failures."""

import json
import threading
from types import SimpleNamespace

from duckbuild import flight_charts, flight_checks, flights, landings, runs
from duckbuild.worker import flights as flight_work
from tests.test_flights import FakeAccount
from tests.test_landings import landed_setup
from tests.test_worker import make_job

LINE = "@flight-run merge ok key=a rows=383 effect=table:raw.orders"


def test_a_loggers_prefix_is_read_as_the_explainer_reads_it():
    for prefix in ("", "  ", "2026-12-02 17:15:14,695 INFO ", "[123] WARNING "):
        assert flights.events(prefix + LINE) == [LINE]
        assert landings.counts(prefix + LINE, "ingest") == {"ingest.raw.orders": 383}
        assert list(flight_charts.steps(prefix + LINE)) == ["merge"]
    for prefix in ("will print ", "INFO retrying: "):
        assert flights.events(prefix + LINE) == []
        assert landings.effects(prefix + LINE, "ingest") is None


def test_counts_add_up():
    log = "\n".join(
        [
            "@flight-run a ok rows=2 effect=table:main.x",
            "@flight-run a ok rows=3 effect=table:main.x",
            "@flight-run b ok rows=4 effect=table:main.y,table:main.z",
            "@flight-run c skipped effect=table:main.w",
        ]
    )
    assert landings.counts(log, "d") == {"d.main.x": 5, "d.main.y": None, "d.main.z": None, "d.main.w": 0}
    assert landings.empty(log, "d") == ["d.main.w"]


def test_external_failures():
    trace = "Traceback (most recent call last):\n  File 'x', line 1\n"
    assert flight_checks.external("RateLimited: User request limit reached") == "rate limit"
    assert (
        flight_checks.external(trace + "HTTPError: 503 Server Error: for url") == "server error at the source"
    )
    assert flight_checks.external(trace + "ReadTimeout: timed out") == "timeout or lost connection"
    assert flight_checks.external("HTTPError: 401 Client Error") == "authentication error"
    # A rate limit it got past isn't why it failed, and a number isn't a status.
    assert flight_checks.external("rate limit, waiting\n" + trace + "KeyError: 'id'") is None
    assert flight_checks.external(trace + "ValueError: got 503 rows, not 429") is None


def test_warnings():
    def warn(log, chart="", truncated=False):
        return " ".join(flight_checks.warnings(log, truncated, chart, True))

    assert warn(LINE) == "" and warn("plain output") == ""
    assert "no line starts with it" in warn("will print " + LINE)
    assert "none says which table" in warn("@flight-run a ok rows=1")
    assert "No rows= for main.x" in warn("@flight-run a ok effect=table:main.x")
    assert "covers several" in warn("@flight-run a ok rows=2 effect=table:main.x,table:main.y")
    assert "1,900 lines" in warn("\n".join([LINE] + ["x"] * 1899))
    assert "over 2,000 lines" in warn(LINE, truncated=True)
    assert "Logged but not in chart.mmd: merge." in warn(LINE, "flowchart TD\n load")
    assert "never logged: load." in warn(LINE, "flowchart TD\n merge --> load")
    assert warn(LINE, "flowchart TD\n merge -->|x| load") == ""


def test_what_a_job_would_build_had_the_run_landed(worker, sql, keys, repo):
    _, prod, _ = landed_setup(worker, sql, keys, repo)
    env = sql.execute("select * from environments where raw_database is not null").fetchone()
    row = {
        "name": "orders",
        "wrote": ["ingest.main.orders", "ingest.main.empty"],
        "empty": ["ingest.main.empty"],
    }

    def builds(**changes):
        found = flight_checks._builds(sql, worker.settings.artifacts_dir, env, {**row, **changes})
        return [b["sources"] for b in found]

    assert builds() == [None]  # No build to find the sources in, so everything.
    state_run = runs.enqueue_job(sql, make_job(sql, prod, name="Full"), "manual")
    sql.execute("insert into environment_state (environment_id, run_id) values (%s, %s)", (prod, state_run))
    kept = worker.settings.artifacts_dir / "runs" / str(state_run)
    kept.mkdir(parents=True)
    sources = {
        f"source.a.shop.{name}": {
            "source_name": "shop",
            "name": name,
            "database": "ingest",
            "schema": "main",
            "identifier": name,
        }
        for name in ("orders", "empty")
    }
    (kept / "manifest.json").write_text(json.dumps({"sources": sources}))
    assert builds() == [["shop.orders"]]
    assert builds(wrote=None) == [None]
    assert builds(wrote=["ingest.main.empty"]) == [[]]
    # Only jobs that build what landed would build anything.
    sql.execute("update jobs set landed_only = false")
    assert builds() == []


def test_only_so_many_run_at_once():
    account = FakeAccount()
    account.run_result = None
    for name in ("a", "b", "c", "d"):
        account.create(name, {})
    most = 0
    real = account.runs

    def poll(flight_id, limit=20):
        nonlocal most
        going = [
            (n, r["run_number"])
            for n, fid in account.flights.items()
            for r in account.run_data[fid]
            if r["ended_at"] is None
        ]
        most = max(most, len(going))
        account.finish(*going[0], "SUCCEEDED", exit_code=0)
        return real(flight_id, limit)

    account.runs = poll
    results = flight_work._run_and_wait(
        SimpleNamespace(flight_poll_seconds=0, check_stopping=lambda: None),
        account,
        [(n, fid, 60) for n, fid in account.flights.items()],
        SimpleNamespace(cancel_requested=threading.Event()),
        SimpleNamespace(write=lambda line: None),
        at_once=2,
    )
    assert most == 2 and {r["status"] for r in results.values()} == {"succeeded"} and len(results) == 4
