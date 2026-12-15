"""A flight's cadence in jobs: how often a job's Run Flights step runs it."""

import re
from datetime import UTC, datetime, timedelta

import pytest

from duckbuild import cadence, flight_starts, operations, steps
from tests.test_run_flights import pipeline, ran, start
from tests.test_worker import log_text, make_job, run_row

LONDON = "Europe/London"


@pytest.mark.parametrize(
    ("every", "from_hour", "weekday", "zone", "now", "started"),
    [
        ("6h", 2, 0, "UTC", "2026-12-15T13:30Z", "2026-12-15T08:00Z"),
        ("6h", 2, 0, "UTC", "2026-12-15T01:59Z", "2026-12-14T20:00Z"),
        ("daily", 6, 0, "UTC", "2026-12-15T06:00Z", "2026-12-15T06:00Z"),
        ("daily", 6, 0, "UTC", "2026-12-15T05:59Z", "2026-12-14T06:00Z"),
        # In its own time zone: 06:00 in London is 05:00 UTC in summer.
        ("daily", 6, 0, LONDON, "2026-07-01T05:30Z", "2026-07-01T05:00Z"),
        ("weekly", 9, 2, "UTC", "2026-12-15T12:00Z", "2026-12-09T09:00Z"),
        ("weekly", 9, 1, "UTC", "2026-12-15T12:00Z", "2026-12-15T09:00Z"),
        ("1h", 0, 0, "UTC", "2026-12-15T12:59Z", "2026-12-15T12:00Z"),
    ],
)
def test_periods_are_fixed(every, from_hour, weekday, zone, now, started):
    at = datetime.fromisoformat(now)
    assert cadence.period_start(every, from_hour, weekday, zone, at) == datetime.fromisoformat(started)


def test_a_cadence_is_described_and_checked():
    flight = {"cadence": "weekly", "cadence_from": 9, "cadence_weekday": 0, "cadence_timezone": LONDON}
    assert cadence.describe(flight) == "Weekly from Monday 09:00 (Europe/London)"
    # Zones read as people write them.
    assert cadence.describe({**flight, "cadence_timezone": "America/New_York"}).endswith("(America/New York)")
    assert cadence.describe({"cadence": None}, sentence=True) == "every run"
    for bad in [("5h", 0, 0, "UTC"), ("daily", 24, 0, "UTC"), ("daily", 0, 0, "Mars/Base")]:
        with pytest.raises(cadence.CadenceError):
            cadence.check(*bad)


def test_a_step_can_ignore_cadence_but_changed_flights_always_do():
    step = steps.record("run flights --only orders --every-run")
    assert step["every_run"] and steps.record(steps.line(step)) == step
    assert "every_run" not in steps.record("run flights --changed --every-run")
    assert steps.flight_steps("flight orders")[0]["every_run"]


def test_a_job_skips_a_flight_that_has_run_this_period(worker, sql, keys, repo, admin):
    account, env_id = pipeline(worker, sql, keys, repo)
    user = sql.execute("select id from users").fetchone()["id"]
    flight = sql.execute("select * from flights where name = 'orders'").fetchone()
    # A period that began two hours ago and has hours to go, whenever the test runs.
    hour = (datetime.now(UTC).hour - 2) % 24
    operations.set_flight_cadence(sql, flight, "daily", hour, 0, "UTC", user)

    first = start(sql, env_id, "run flights")
    worker.run_once()
    assert (ran(account, "orders"), ran(account, "events")) == (1, 1), log_text(sql, first)
    # The fake account dates its runs in the past; these just ran.
    sql.execute("update flight_runs set started_at = now(), created_at = now()")

    second = start(sql, env_id, "run flights")
    worker.run_once()
    assert run_row(sql, second)["status"] == "success"
    assert (ran(account, "orders"), ran(account, "events")) == (1, 2)
    assert "Skipped orders: it ran at" in log_text(sql, second)
    assert f"its cadence is daily from {hour:02d}:00 (UTC)" in log_text(sql, second)

    # Ignoring it, or asking for the flight by name, runs it again.
    start(sql, env_id, "run flights --only orders --every-run")
    worker.run_once()
    assert ran(account, "orders") == 2
    operations.run_command(sql, env_id, "flight orders", user)
    worker.run_once()
    assert ran(account, "orders") == 3

    # With every flight done for now, the step says so.
    operations.set_flight_cadence(
        sql,
        sql.execute("select * from flights where name = 'events'").fetchone(),
        "daily",
        hour,
        0,
        "UTC",
        user,
    )
    last = start(sql, env_id, "run flights")
    worker.run_once()
    assert run_row(sql, last)["status"] == "success" and "No flight is due yet." in log_text(sql, last)


def test_the_flight_page_sets_it(worker, sql, keys, repo, admin):
    browser, _ = admin
    pipeline(worker, sql, keys, repo)
    page = browser.get("/main/prod/flights/orders").text
    assert "<h3>Cadence in Jobs</h3>" in page and '<option value="" selected>Every Run</option>' in page

    sent = {"every": "weekly", "from_hour": "9", "weekday": "2", "timezone": LONDON}
    saved = browser.post("/main/prod/flights/orders/cadence", data=sent, follow_redirects=False)
    assert saved.status_code == 303 and saved.headers["location"].endswith("/flights/orders#cadence")
    row = sql.execute(
        "select cadence, cadence_from, cadence_weekday, cadence_timezone from flights where name = 'orders'"
    )
    assert row.fetchone() == {
        "cadence": "weekly",
        "cadence_from": 9,
        "cadence_weekday": 2,
        "cadence_timezone": LONDON,
    }
    page = browser.get("/main/prod/flights/orders").text
    assert (
        '<option value="weekly" selected>Weekly</option>' in page
        and '<option value="2" selected>Wednesday</option>' in page
    )

    refused = browser.post("/main/prod/flights/orders/cadence", data={**sent, "timezone": "Mars/Base"})
    assert refused.status_code == 422 and "Unknown time zone" in refused.text


def test_an_agent_sets_and_reads_it(worker, sql, keys, repo, app, admin):
    from tests.test_api import agent, call, make_token

    browser, _ = admin
    pipeline(worker, sql, keys, repo)
    client = agent(app, make_token(browser, "Operator", "operate"))
    done = call(client, "set_flight_cadence", environment="prod", flight="orders", every="6h", from_hour=2)
    assert done.status_code == 200, done.text
    assert done.json()["cadence"]["description"] == "Every 6 Hours from 02:00 (UTC)"
    listed = call(client, "list_flights", environment="prod").json()["flights"]
    assert {f["name"]: f["cadence"]["every"] for f in listed} == {"events": None, "orders": "6h"}
    assert (
        call(client, "set_flight_cadence", environment="prod", flight="orders", every="5h").status_code >= 400
    )


def test_flight_lists_show_each_job_with_the_cadence_and_when_it_next_runs_the_flight(
    worker, sql, keys, repo, admin
):
    browser, _ = admin
    _, env_id = pipeline(worker, sql, keys, repo)
    user = sql.execute("select id from users").fetchone()["id"]
    flight = sql.execute("select * from flights where name = 'orders'").fetchone()
    hour = (datetime.now(UTC).hour - 2) % 24
    operations.set_flight_cadence(sql, flight, "daily", hour, 0, "UTC", user)
    hourly = make_job(sql, env_id, name="Hourly", steps=["run flights"])
    every = make_job(sql, env_id, name="Every Time", steps=["run flights --only orders --every-run"])
    soon_at = datetime.now(UTC) + timedelta(minutes=30)
    for job in (hourly, every):
        sql.execute(
            "insert into job_schedules (job_id, cron, timezone, next_run_at) values (%s, '0 * * * *', 'UTC', %s)",
            (job, soon_at),
        )

    def runs():
        rows = sql.execute(
            "select * from flights where environment_id = %s order by name", (env_id,)
        ).fetchall()
        orders = next(f for f in flight_starts.add_to(sql, env_id, rows) if f["name"] == "orders")
        return {r["job"]["name"]: r for r in orders["job_runs"]}

    soon = runs()
    assert soon["Hourly"]["cadence"] == "Daily" and soon["Every Time"]["cadence"] is None
    assert soon["Hourly"]["next_at"] == soon["Every Time"]["next_at"]

    # Once it has run this period, a job that keeps its cadence next runs it in the next one.
    sql.execute(
        "insert into flight_runs (flight_id, run_number, status, motherduck_flight_id, started_at)"
        " values (%s, 1, 'succeeded', %s, now())",
        (flight["id"], flight["flight_id"]),
    )
    later = runs()
    next_period = cadence.next_period("daily", hour, 0, "UTC", datetime.now(UTC))
    assert later["Hourly"]["next_at"] == next_period
    assert later["Every Time"]["next_at"] < next_period - timedelta(hours=1)

    page = " ".join(browser.get("/main/prod").text.split())
    assert re.search(
        r'Hourly</a> · <span class="muted">next .*?</span> · <span class="muted">Daily</span></span>', page
    )
    assert "Every hour" not in page
    assert "Daily" not in browser.get("/flights").text
