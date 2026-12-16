"""The Run Flights step, the queues runs wait in, and a worker that goes on while one waits on flights."""

import json
import threading
import time

import pytest

from duckbuild import landings, operations, runs, steps
from duckbuild.worker import flights as flight_work
from duckbuild.worker import places
from tests.conftest import git
from tests.test_flights import FakeAccount, deploy, flights_env, follow, ship, write_flight
from tests.test_landings import SOURCES
from tests.test_worker import log_text, make_job, run_row

LOADED = ["@flight-run load ok rows=4 effect=table:main.orders"]


def start(sql, env_id, *lines: str, trigger="manual", **more) -> int:
    return runs.enqueue(
        sql, environment_id=env_id, steps=[steps.record(s) for s in lines], trigger=trigger, **more
    )


def step_statuses(sql, run_id) -> list[str]:
    return [
        r["status"]
        for r in sql.execute(
            "select status::text as status from run_steps where run_id = %s order by position", (run_id,)
        )
    ]


def pipeline(worker, sql, keys, repo, *names: str):
    """One environment that loads raw data with flights and builds from it."""
    account = FakeAccount()
    worker.flight_api = account.open
    env_id = flights_env(
        sql, keys, slug="prod", target_database="analytics", dbt_target="prod", dbt_version="2.0.0"
    )
    for name in names or ("orders", "events"):
        write_flight(repo, name, meta={"name": name})
    deploy(worker, sql, env_id)
    return account, env_id


def ran(account, name: str) -> int:
    return len(account.run_data[account.flights[name]])


def wait_until(found, seconds: float = 15.0):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        if value := found():
            return value
        time.sleep(0.02)
    raise AssertionError("waited too long")


# The line


@pytest.mark.parametrize(
    ("line", "kept", "shown"),
    [
        ("Run  Flights", {"which": "all"}, "Run Flights"),
        ("run flights --changed --if-one-fails stop", {"which": "changed"}, "Run Flights: Changed"),
        (
            "run flights --only orders 'two words' --at-once 2 --if-one-fails stop",
            {"which": "chosen", "flights": ["orders", "two words"], "at_once": 2, "if_one_fails": "stop"},
            "Run Flights: orders, two words",
        ),
    ],
)
def test_a_run_flights_line_round_trips(line, kept, shown):
    step = steps.record(steps.normalize(line))
    assert step == {"kind": "run_flights", **kept}
    assert steps.record(steps.line(step)) == step
    assert steps.record(steps.run_line("run_flights", steps.run_args(step))) == step
    assert steps.shown(steps.line(step)) == shown


@pytest.mark.parametrize(
    ("line", "why"),
    [
        ("run flights --only", "Choose at least one"),
        ("run flights --only a --changed", "not both"),
        ("run flights --at-once 0", "1 to 50"),
        ("run flights --if-one-fails shrug", "build or stop"),
        ("run flights orders", "doesn't take orders"),
    ],
)
def test_a_wrong_run_flights_line_says_why(line, why):
    with pytest.raises(steps.StepError, match=why):
        steps.normalize(line)


# The step


def test_all_chosen_and_changed(worker, sql, keys, repo):
    account, env_id = pipeline(worker, sql, keys, repo)
    assert (ran(account, "orders"), ran(account, "events")) == (0, 0), "deploying runs nothing"

    changed = start(sql, env_id, "run flights --changed")
    worker.run_once()
    assert run_row(sql, changed)["status"] == "success", log_text(sql, changed)
    assert (ran(account, "orders"), ran(account, "events")) == (1, 1)
    assert run_row(sql, changed)["git_sha"] is None, "flights run as deployed, so nothing is checked out"
    # Each has succeeded since it changed, so it isn't changed any more.
    again = start(sql, env_id, "run flights --changed")
    worker.run_once()
    assert "Every flight has run since it last changed." in log_text(sql, again)

    start(sql, env_id, "run flights --only events")
    worker.run_once()
    start(sql, env_id, "run flights")
    worker.run_once()
    assert (ran(account, "orders"), ran(account, "events")) == (2, 3)

    missing = start(sql, env_id, "run flights --only events nope")
    worker.run_once()
    assert run_row(sql, missing)["status"] == "failed" and ran(account, "events") == 4
    assert "Prod has no flight named nope." in log_text(sql, missing)

    # One that fails stays changed until a run of it succeeds, however it's started.
    write_flight(repo, "orders", source="print('new')\n", meta={"name": "orders"})
    account.run_result = "FAILED"
    ship(worker, sql, env_id)
    account.run_result = "SUCCEEDED"
    start(sql, env_id, "run flights --changed")
    worker.run_once()
    assert (ran(account, "orders"), ran(account, "events")) == (4, 4)


def test_at_once_limits_how_many_run_together(worker, sql, keys, repo):
    account, env_id = pipeline(worker, sql, keys, repo, "a", "b", "c")
    account.run_result = None
    run_id = start(sql, env_id, "run flights --at-once 2")
    thread = threading.Thread(target=worker.run_once)
    thread.start()
    wait_until(lambda: ran(account, "b"))
    time.sleep(0.1)
    assert ran(account, "c") == 0
    account.finish("a", 1, "SUCCEEDED", 0)
    wait_until(lambda: ran(account, "c"))
    for name in ("b", "c"):
        account.finish(name, 1, "SUCCEEDED", 0)
    thread.join(timeout=20)
    assert run_row(sql, run_id)["status"] == "success"


def test_a_failed_flight_stops_the_run_or_doesnt(worker, sql, keys, repo):
    account, env_id = pipeline(worker, sql, keys, repo)
    account.run_result = "FAILED"
    on = start(sql, env_id, "run flights", "build")
    worker.run_once()
    assert run_row(sql, on)["status"] == "failed" and step_statuses(sql, on) == ["failed", "success"]
    assert "$ dbt build --target prod" in log_text(sql, on)
    # Its build went through, so others can defer to it.
    assert sql.execute("select run_id from environment_state").fetchone()["run_id"] == on

    stopped = start(sql, env_id, "run flights --if-one-fails stop", "build")
    worker.run_once()
    assert step_statuses(sql, stopped) == ["failed", "skipped"]


def test_a_flight_already_going_is_waited_for(worker, sql, keys, repo):
    account, env_id = pipeline(worker, sql, keys, repo, "orders")
    account.run_result = None
    account.add_run("orders", "RUNNING")
    run_id = start(sql, env_id, "run flights")
    thread = threading.Thread(target=worker.run_once)
    thread.start()
    wait_until(lambda: "orders is already running: waiting for run 1" in log_text(sql, run_id))
    account.finish("orders", 1, "SUCCEEDED", 0)
    thread.join(timeout=20)
    assert run_row(sql, run_id)["status"] == "success" and ran(account, "orders") == 1
    joined = sql.execute(
        "select x.trigger, x.job_run_id, x.status from run_flight_runs w join flight_runs x on x.id = w.flight_run_id"
        " where w.run_id = %s",
        (run_id,),
    ).fetchall()
    assert joined == [{"trigger": None, "job_run_id": None, "status": "succeeded"}]


def test_a_changed_flight_waits_out_the_version_before(worker, sql, keys, repo):
    account, env_id = pipeline(worker, sql, keys, repo, "orders")
    account.run_result = None
    account.add_run("orders", "RUNNING")  # Version 1, still going when version 2 is deployed.
    write_flight(repo, "orders", source="print('new')\n", meta={"name": "orders"})
    run_id = start(sql, env_id, "deploy flights", "run flights --changed")
    thread = threading.Thread(target=worker.run_once)
    thread.start()
    wait_until(lambda: "Waiting for orders's run 1, of the version before, to end" in log_text(sql, run_id))
    account.run_result = "SUCCEEDED"
    account.finish("orders", 1, "SUCCEEDED", 0)
    thread.join(timeout=20)
    assert run_row(sql, run_id)["status"] == "success", log_text(sql, run_id)
    assert [r["flight_version"] for r in account.run_data[account.flights["orders"]]] == [1, 2]


def test_cancelling_cancels_the_flights_it_started(worker, sql, keys, repo):
    account, env_id = pipeline(worker, sql, keys, repo)
    account.run_result = None
    account.add_run("events", "RUNNING")
    run_id = start(sql, env_id, "run flights", "build")
    thread = threading.Thread(target=worker.run_once)
    thread.start()
    wait_until(lambda: ran(account, "orders"))
    sql.execute("update runs set cancel_requested = true where id = %s", (run_id,))
    thread.join(timeout=20)
    assert run_row(sql, run_id)["status"] == "cancelled"
    assert step_statuses(sql, run_id) == ["cancelled", "cancelled"] or step_statuses(sql, run_id)[1] in (
        "skipped",
        "cancelled",
    )
    # The one that was going already isn't this run's to stop.
    assert account.cancelled == [(account.flights["orders"], 1)]


def test_a_run_asked_for_becomes_the_steps(worker, sql, keys, repo):
    account, env_id = pipeline(worker, sql, keys, repo, "orders")
    sql.execute(
        "insert into flight_runs (flight_id, status, trigger) select id, 'requested', 'manual' from flights"
    )
    run_id = start(sql, env_id, "run flights")
    worker.run_once()
    assert sql.execute("select run_number, status, trigger from flight_runs").fetchall() == [
        {"run_number": 1, "status": "succeeded", "trigger": "manual"}
    ]
    assert run_row(sql, run_id)["status"] == "success" and ran(account, "orders") == 1


# Building what a run's own flights loaded


def keep_sources(worker, sql, env_id, job_id) -> None:
    """A build of the environment whose manifest names its sources, as its state."""
    run_id = runs.enqueue_job(sql, job_id, "manual")
    sql.execute(
        "update runs set status = 'success', started_at = now(), finished_at = now() where id = %s", (run_id,)
    )
    sql.execute("update run_steps set status = 'success' where run_id = %s", (run_id,))
    kept = worker.settings.artifacts_dir / "runs" / str(run_id)
    kept.mkdir(parents=True)
    (kept / "manifest.json").write_text(json.dumps({"sources": SOURCES}))
    sql.execute(
        "insert into environment_state (environment_id, run_id) values (%s, %s)"
        " on conflict (environment_id) do update set run_id = excluded.run_id",
        (env_id, run_id),
    )


def says(account, lines):
    """Have each run the account starts from now on log these lines."""
    finish = account.finish
    account.finish = lambda name, number, status, exit_code=None, lines=lines: finish(
        name, number, status, exit_code, lines
    )


def test_a_scheduled_job_builds_what_its_own_flights_loaded(worker, sql, keys, repo):
    account, env_id = pipeline(worker, sql, keys, repo, "orders")
    follow(worker)
    job_id = make_job(sql, env_id, steps=["run flights", "build"], landed_only=True, other_sources=False)
    keep_sources(worker, sql, env_id, job_id)
    says(account, LOADED)
    run_id = runs.enqueue_job(sql, job_id, "schedule")
    worker.run_once()
    log = log_text(sql, run_id)
    assert run_row(sql, run_id)["status"] == "success", log
    assert "$ dbt build --select source:shop.orders+ --target prod" in log


def test_a_changed_flights_tables_join_the_changed_models(worker, sql, keys, repo):
    account, env_id = pipeline(worker, sql, keys, repo, "orders")
    follow(worker)
    job_id = make_job(
        sql,
        env_id,
        steps=["deploy flights", "run flights --changed", "build --select state:modified+"],
    )
    keep_sources(worker, sql, env_id, job_id)
    says(account, LOADED)
    run_id = runs.enqueue_job(sql, job_id, "git")
    worker.run_once()
    log = log_text(sql, run_id)
    assert run_row(sql, run_id)["status"] == "success", log
    assert "$ dbt build --select state:modified+ source:shop.orders+" in log


# Flights run by name


@pytest.mark.parametrize(
    ("line", "why"),
    [
        ("flight", "Name a flight"),
        ("flight --changed", "remove --changed"),
        ("flight +orders", "goes after a name: orders"),
        ("flight 'orders", "Couldn't read"),
    ],
)
def test_a_wrong_flight_command_says_why(line, why):
    with pytest.raises(steps.StepError, match=why):
        steps.parse_flight_command(line)


def command(sql, env_id, text: str) -> int:
    user = sql.execute(
        "insert into users (email, display_name, webauthn_id, role) values ('op@example.com', 'Op', 'op', 'operator')"
        " on conflict (email) do update set display_name = excluded.display_name returning id"
    ).fetchone()
    return operations.run_command(sql, env_id, text, user["id"])


def test_a_flight_by_name_runs_alone(worker, sql, keys, repo):
    account, env_id = pipeline(worker, sql, keys, repo)
    run_id = command(sql, env_id, "flight  orders")
    worker.run_once()
    assert run_row(sql, run_id)["status"] == "success", log_text(sql, run_id)
    assert (ran(account, "orders"), ran(account, "events")) == (1, 0)
    assert step_statuses(sql, run_id) == ["success"] and "$ dbt" not in log_text(sql, run_id)


def test_a_plus_builds_whats_downstream_of_what_it_loaded(worker, sql, keys, repo):
    account, env_id = pipeline(worker, sql, keys, repo)
    follow(worker)
    keep_sources(worker, sql, env_id, make_job(sql, env_id))
    says(account, LOADED)
    run_id = command(sql, env_id, "flight orders+ events")
    worker.run_once()
    log = log_text(sql, run_id)
    assert run_row(sql, run_id)["status"] == "success", log
    assert (ran(account, "orders"), ran(account, "events")) == (1, 1)
    assert "$ dbt build --select source:shop.orders+ --target prod" in log
    landed = landings.for_run(sql, run_id)
    assert [f["name"] for f in landed["flights"]] == ["orders"] and landed["sources"] == ["shop.orders"]

    # Run again, it starts from what was asked for rather than what that run was narrowed to.
    again = operations.rerun(sql, run_id, sql.execute("select id from users").fetchone()["id"])
    row = sql.execute("select flight_command from runs where id = %s", (again,)).fetchone()
    assert row["flight_command"] == "flight orders+ events"
    asked = sql.execute("select args from run_steps where run_id = %s order by position", (again,)).fetchall()
    assert [s["args"] for s in asked] == [["--only", "orders", "events", "--every-run"], ["build"]]


def test_nothing_is_built_when_it_cant_tell_whats_downstream(worker, sql, keys, repo):
    account, env_id = pipeline(worker, sql, keys, repo)
    follow(worker)
    # There's no build yet to say what reads what.
    with pytest.raises(operations.CantRunCommand, match="hasn't been built yet"):
        command(sql, env_id, "flight orders+")
    keep_sources(worker, sql, env_id, make_job(sql, env_id))
    run_id = command(sql, env_id, "flight orders+")
    worker.run_once()
    run, log = run_row(sql, run_id), log_text(sql, run_id)
    assert run["status"] == "error" and "Couldn't tell which tables orders loaded" in run["error"], log
    assert "$ dbt build" not in log

    # A flight that fails has loaded nothing, so nothing is built and the run fails.
    finish = account.finish
    account.finish = lambda name, number, status, exit_code=None, lines=None: finish(
        name, number, "FAILED", 1, lines or []
    )
    failed = command(sql, env_id, "flight orders+")
    worker.run_once()
    assert run_row(sql, failed)["status"] == "failed", log_text(sql, failed)
    assert step_statuses(sql, failed) == ["failed", "skipped"]


def test_flights_are_offered_and_checked_before_they_run(worker, sql, keys, repo, admin):
    browser, _ = admin
    _account, env_id = pipeline(worker, sql, keys, repo)
    ingest = flights_env(sql, keys, slug="ingest", name="Ingest", raw_database="other", source_name="other")
    sql.execute(
        "insert into flights (environment_id, name, path) values (%s, 'stock', 'flights/stock')", (ingest,)
    )
    page = browser.get("/jobs").text
    assert """data-flights='["events", "orders"]' data-builds""" in page

    def refused(text, environment):
        sent = {"command": text, "environment": environment}
        response = browser.post("/runs/command", data=sent, headers={"HX-Request": "true"})
        assert response.status_code == 422
        return response.text

    assert "has no flight named nope" in refused("flight nope", env_id)
    assert "been deployed to Ingest yet" in refused("flight stock", ingest)
    sql.execute("update flights set flight_id = gen_random_uuid() where name = 'stock'")
    assert "build with dbt" in refused("flight stock+", ingest)
    assert "target database" in refused("dbt build", ingest)

    assert "Run and Build Downstream" not in browser.get("/main/prod/flights/orders").text
    keep_sources(worker, sql, env_id, make_job(sql, env_id))
    flight = browser.get("/main/prod/flights/orders").text
    assert "Run and Build Downstream" in flight and 'value="flight orders+"' in flight
    assert "Run and Build Downstream" not in browser.get("/main/ingest/flights/stock").text
    sent = browser.post(
        "/runs/command",
        data={"command": "flight orders+", "environment": env_id},
        follow_redirects=False,
    )
    assert sent.status_code == 303
    run = browser.get(sent.headers["location"]).text
    assert '<span class="run-command">flight orders+</span>' in run


# Alerts


def test_one_failed_flight_is_one_alert(worker, sql, keys, repo):
    account, env_id = pipeline(worker, sql, keys, repo, "orders")
    follow(worker)
    job_id = make_job(sql, env_id, steps=["run flights", "build"])
    sql.execute("insert into alert_recipients (environment_id, email) values (%s, 'team@x.com')", (env_id,))
    sql.execute("insert into alert_recipients (flight_id, email) select id, 'owner@x.com' from flights")
    account.run_result = "FAILED"
    run_id = runs.enqueue_job(sql, job_id, "manual")
    worker.run_once()

    def sent():
        return sql.execute(
            "select a.kind, a.run_id, d.email from alerts a join alert_deliveries d on d.alert_id = a.id order by a.id"
        ).fetchall()

    # The flight's own recipient hears of the flight; whoever hears of the job hears only of the job.
    assert sent() == [
        {"kind": "failure", "run_id": None, "email": "owner@x.com"},
        {"kind": "failure", "run_id": run_id, "email": "team@x.com"},
    ]
    body = sql.execute("select body from alerts where run_id = %s", (run_id,)).fetchone()["body"]
    assert "orders: failed with exit code 1 (run 1)" in body

    account.run_result = "SUCCEEDED"
    fixed = runs.enqueue_job(sql, job_id, "manual")
    worker.run_once()
    assert sent()[2:] == [
        {"kind": "recovery", "run_id": None, "email": "owner@x.com"},
        {"kind": "recovery", "run_id": fixed, "email": "team@x.com"},
    ]


# Queues


def test_a_run_waits_only_for_what_its_step_writes(worker, sql, keys, repo):
    _, env_id = pipeline(worker, sql, keys, repo, "orders")
    building = start(sql, env_id, "build")
    with sql.transaction():
        source, row = worker.claim(sql)
    assert (source, row["id"]) == ("runs", building)
    # Another build waits for it, and what doesn't build goes ahead.
    second = start(sql, env_id, "build")
    flights_only = start(sql, env_id, "run flights")
    deploying = start(sql, env_id, "deploy flights")
    assert worker.claim(sql)[1]["id"] == flights_only
    assert worker.claim(sql)[1]["id"] == deploying
    assert worker.claim(sql) is None
    held = sql.execute("select queue, run_id from queue_places where holding order by id").fetchall()
    assert held == [{"queue": "build", "run_id": building}, {"queue": "deploy", "run_id": deploying}]
    places.leave(sql, "runs", building)
    assert worker.claim(sql)[1]["id"] == second


def test_a_jobs_runs_take_turns(worker, sql, keys, repo):
    _, env_id = pipeline(worker, sql, keys, repo, "orders")
    job_id = make_job(sql, env_id, steps=["run flights", "build"])
    first = runs.enqueue_job(sql, job_id, "manual")
    second = runs.enqueue_job(sql, job_id, "manual")
    assert worker.claim(sql)[1]["id"] == first and worker.claim(sql) is None
    sql.execute("update runs set status = 'success' where id = %s", (first,))
    assert worker.claim(sql)[1]["id"] == second


def test_another_run_builds_while_one_waits_on_flights(worker, sql, keys, repo, app, admin):
    """The worker's loop gives a run that runs flights a thread, and builds another run meanwhile. The first then waits
    for the second to be done building."""
    browser, _ = admin
    account, env_id = pipeline(worker, sql, keys, repo, "orders")
    account.run_result = None
    slow = start(sql, env_id, "run flights", "build")
    assert worker.run_once(beside=True)
    wait_until(lambda: ran(account, "orders"))
    quick = start(sql, env_id, "build")
    wait_until(lambda: worker.run_once(beside=True))
    assert run_row(sql, quick)["status"] == "success" and run_row(sql, slow)["status"] == "running"

    # Someone else is building as its flights finish.
    other = start(sql, env_id, "build")
    with sql.transaction():
        assert worker.claim(sql)[1]["id"] == other
    account.finish("orders", 1, "SUCCEEDED", 0)
    wait_until(lambda: f"Waiting for run #{other}." in log_text(sql, slow))
    assert f'Waiting for <a href="/main/runs/{other}">run #{other}</a>' in " ".join(
        browser.get(f"/main/runs/{slow}").text.split()
    )
    sql.execute("update runs set status = 'success', finished_at = now() where id = %s", (other,))
    places.leave(sql, "runs", other)
    for thread in worker.beside:
        thread.join(timeout=20)
    assert run_row(sql, slow)["status"] == "success", log_text(sql, slow)
    assert sql.execute("select 1 from queue_places").fetchone() is None
    assert worker.turn.try_take(), "the worker is free again"


def test_a_run_that_waited_never_puts_older_code_back(worker, sql, keys, repo):
    account, env_id = pipeline(worker, sql, keys, repo, "orders")
    account.run_result = None
    slow = start(sql, env_id, "run flights", "build")
    assert worker.run_once(beside=True)
    wait_until(lambda: ran(account, "orders"))
    (repo / "transform" / "new.sql").write_text("select 1")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "newer")
    newer = git(repo, "rev-parse", "HEAD")
    quick = start(sql, env_id, "build")
    wait_until(lambda: worker.run_once(beside=True))
    assert run_row(sql, quick)["git_sha"] == newer != run_row(sql, slow)["git_sha"]
    account.finish("orders", 1, "SUCCEEDED", 0)
    for thread in worker.beside:
        thread.join(timeout=20)
    assert run_row(sql, slow)["status"] == "success", log_text(sql, slow)
    assert f"Run #{quick} has since used main at {newer[:12]}" in log_text(sql, slow)
    assert run_row(sql, slow)["git_sha"] == newer
    assert sql.execute("select git_sha from environment_state").fetchone()["git_sha"] == newer


def test_a_stopping_worker_says_so_on_its_runs(worker, sql, keys, repo):
    account, env_id = pipeline(worker, sql, keys, repo, "orders")
    account.run_result = None
    run_id = start(sql, env_id, "run flights", "build")
    assert worker.run_once(beside=True)
    wait_until(lambda: ran(account, "orders"))
    worker.stop_beside()
    assert run_row(sql, run_id)["status"] == "error"
    assert "the worker was shut down" in log_text(sql, run_id)
    # The flight goes on, and is followed like any other.
    assert account.cancelled == []
    account.finish("orders", 1, "SUCCEEDED", 0)
    worker.flights_checked.clear()
    flight_work.follow(worker)
    assert sql.execute("select status from flight_runs").fetchone()["status"] == "succeeded"
