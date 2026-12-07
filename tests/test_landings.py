import json
import re
from datetime import UTC, datetime, timedelta

from duckbuild import landings, runs
from duckbuild.scheduler import Scheduler
from tests.test_flights import FakeAccount, deploy, flights_env, follow, write_flight
from tests.test_worker import log_text, make_env, make_job, run_row


def test_tables_from_effects_and_queries():
    log = "\n".join(
        [
            "starting",
            "@flight-run load ok rows=10 effect=table:ingest.main.orders",
            '@flight-run more ok effect="table:raw.Customers,table:ingest.stripe.charges"',
            "@flight-run check ok",
            "not a progress line effect=table:x.y.z",
        ]
    )
    assert landings.effects(log, "ingest") == [
        "ingest.main.orders",
        "ingest.raw.customers",
        "ingest.stripe.charges",
    ]
    assert landings.effects("no progress here", "ingest") is None

    counted = "\n".join(
        [
            "@flight-run orders running effect=table:main.orders",
            "@flight-run orders ok rows=0 effect=table:main.orders",
            "@flight-run items ok rows=0 effect=table:main.items",
            "@flight-run items_backfill ok rows=5 effect=table:main.items",
            "@flight-run both ok rows=3 effect=table:main.a,table:main.b",
            "@flight-run uncounted ok effect=table:main.c",
            "@flight-run old skipped effect=table:main.d",
            "@flight-run none ok rows=0 effect=table:main.e,table:main.f",
        ]
    )
    assert landings.empty(counted, "ingest") == [
        "ingest.main.d",
        "ingest.main.e",
        "ingest.main.f",
        "ingest.main.orders",
    ]

    queries = [
        "select 1",
        'CREATE OR REPLACE TABLE "ingest".main.orders AS SELECT 1',
        "insert into stripe.charges select * from x",
        "create temp table scratch as select 1",
        "create table if not exists events (id int)",
        "insert into other_db.main.t values (1)",
    ]
    wrote = landings.written(queries, "ingest")
    assert wrote == ["ingest.main.events", "ingest.main.orders", "ingest.stripe.charges", "other_db.main.t"]
    assert landings.in_database(wrote, "ingest") == [
        "ingest.main.events",
        "ingest.main.orders",
        "ingest.stripe.charges",
    ]
    assert landings.written(["select 1", "attach 'md:x'"], "ingest") is None


def test_selectors_and_narrowing(tmp_path):
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "sources": {
                    "source.a.shop.orders": {
                        "source_name": "shop",
                        "name": "orders",
                        "database": "ingest",
                        "schema": "main",
                        "identifier": "orders",
                    },
                    "source.a.pay.charges": {
                        "source_name": "pay",
                        "name": "charges",
                        "database": "INGEST",
                        "schema": "stripe",
                        "identifier": "raw_charges",
                    },
                }
            }
        )
    )
    assert landings.selectors(manifest, ["ingest_dev.main.orders"], "ingest_dev", "ingest") == [
        "source:shop.orders+"
    ]
    assert landings.selectors(
        manifest, ["ingest.stripe.raw_charges", "ingest.main.nope"], "ingest", "ingest"
    ) == ["source:pay.charges+"]
    assert landings.selectors(tmp_path / "missing.json", ["ingest.main.orders"], "ingest", "ingest") is None
    assert landings.narrow(["build"], ["source:a.b+"]) == ["build", "--select", "source:a.b+"]
    assert landings.narrow(["build", "--select", "tag:x"], ["source:a.b+"]) is None
    assert landings.narrow(["seed"], ["source:a.b+"]) is None
    assert landings.shortened(["build", "--select", "source:a.b+", "source:a.c+"]) == [
        "build",
        "--select",
        "…",
    ]
    assert landings.shortened(["build", "--select", "source:a.b+"]) is None
    assert landings.shortened(["build", "--select", "tag:x", "tag:y"]) is None
    assert landings.shortened(["build"]) is None


def landed_setup(worker, sql, keys, repo, **job):
    account = FakeAccount()
    worker.flight_api = account.open
    ingest = flights_env(sql, keys)
    write_flight(repo, "orders")
    write_flight(repo, "events")
    deploy(worker, sql, ingest)
    prod = make_env(sql, keys)
    ids = {r["name"]: r["id"] for r in sql.execute("select id, name from flights")}
    job_id = make_job(
        sql, prod, on_flights_landed=job.pop("mode", "each"), landed_wait_minutes=job.pop("wait", 0)
    )
    for name in job.pop("watch", ["orders"]):
        sql.execute("insert into job_flights (job_id, flight_id) values (%s, %s)", (job_id, ids[name]))
    follow(worker)  # The first read brings in history quietly.
    return account, prod, job_id


def test_a_watched_flight_landing_starts_a_narrowed_build(worker, sql, keys, repo):
    account, prod, job_id = landed_setup(worker, sql, keys, repo)
    account.add_run(
        "orders", "SUCCEEDED", exit_code=0, lines=["@flight-run load ok effect=table:main.orders"]
    )
    account.add_run("events", "SUCCEEDED", exit_code=0)  # Not watched: no landing.
    follow(worker)
    assert account.published == [("ingest", "ingest", "automatic")]
    landing = sql.execute(
        "select l.*, r.wrote from flight_landings l join flight_runs r on r.id = l.flight_run_id"
    ).fetchone()
    assert landing["job_id"] == job_id and landing["wrote"] == ["ingest.main.orders"]

    # A build to find the sources in: the environment's latest successful one.
    state_run = runs.enqueue_job(sql, make_job(sql, prod, name="Full"), "manual")
    sql.execute("update runs set status = 'success' where id = %s", (state_run,))
    sql.execute("insert into environment_state (environment_id, run_id) values (%s, %s)", (prod, state_run))
    kept = worker.settings.artifacts_dir / "runs" / str(state_run)
    kept.mkdir(parents=True)
    (kept / "manifest.json").write_text(
        json.dumps(
            {
                "sources": {
                    "source.a.shop.orders": {
                        "source_name": "shop",
                        "name": "orders",
                        "database": "ingest",
                        "schema": "main",
                        "identifier": "orders",
                    }
                }
            }
        )
    )

    assert Scheduler(worker.settings).tick(sql) == 1
    run = sql.execute("select id, trigger from runs where job_id = %s", (job_id,)).fetchone()
    assert run["trigger"] == "flights"
    assert (
        sql.execute("select reason from trigger_log where job_id = %s", (job_id,)).fetchone()["reason"]
        == "orders landed."
    )
    assert worker.run_once()
    log = log_text(sql, run["id"])
    assert run_row(sql, run["id"])["status"] == "success", log
    assert "Landed: orders" in log and "Building what reads ingest.main.orders: source:shop.orders+" in log
    assert "$ dbt build --select source:shop.orders+ --target prod" in log
    landed = landings.for_run(sql, run["id"])
    assert [f["name"] for f in landed["flights"]] == ["orders"] and len(landed["flights"][0]["runs"]) == 1
    assert (landed["narrowed"], landed["scope"], landed["sources"]) == (True, "sources", ["shop.orders"])

    # A landing whose tables no source reads builds nothing.
    account.add_run("orders", "SUCCEEDED", exit_code=0, lines=["@flight-run load ok effect=table:main.other"])
    follow(worker)
    Scheduler(worker.settings).tick(sql)
    second = sql.execute("select max(id) as id from runs where job_id = %s", (job_id,)).fetchone()["id"]
    worker.run_once()
    assert "No dbt source reads ingest.main.other, so there's nothing to build." in log_text(sql, second)
    assert (
        sql.execute("select status::text from run_steps where run_id = %s", (second,)).fetchone()["status"]
        == "skipped"
    )
    assert landings.for_run(sql, second)["scope"] == "no_sources"

    # Unknown tables, with no query history on the plan: everything the job builds.
    account.add_run("orders", "SUCCEEDED", exit_code=0, lines=["no effects"])
    follow(worker)
    Scheduler(worker.settings).tick(sql)
    third = sql.execute("select max(id) as id from runs where job_id = %s", (job_id,)).fetchone()["id"]
    worker.run_once()
    assert "Couldn't tell which tables landed" in log_text(sql, third)
    assert "$ dbt build --target prod" in log_text(sql, third)
    assert landings.for_run(sql, third)["scope"] == "unknown_tables"

    # Tables that got no rows are left out of the build. (The full build above replaced the manifest.)
    sql.execute("update environment_state set run_id = %s where environment_id = %s", (state_run, prod))
    account.add_run(
        "orders",
        "SUCCEEDED",
        exit_code=0,
        lines=[
            "@flight-run load ok rows=4 effect=table:main.orders",
            "@flight-run extra ok rows=0 effect=table:main.other",
        ],
    )
    follow(worker)
    Scheduler(worker.settings).tick(sql)
    fourth = sql.execute("select max(id) as id from runs where job_id = %s", (job_id,)).fetchone()["id"]
    worker.run_once()
    log = log_text(sql, fourth)
    assert "Leaving out ingest.main.other, which got no rows." in log
    assert "$ dbt build --select source:shop.orders+ --target prod" in log
    assert landings.for_run(sql, fourth)["empty"] == ["ingest.main.other"]

    # When nothing got rows, there's nothing to build.
    account.add_run(
        "orders", "SUCCEEDED", exit_code=0, lines=["@flight-run load ok rows=0 effect=table:main.orders"]
    )
    follow(worker)
    Scheduler(worker.settings).tick(sql)
    fifth = sql.execute("select max(id) as id from runs where job_id = %s", (job_id,)).fetchone()["id"]
    worker.run_once()
    assert "Nothing that landed got any rows, so there's nothing to build." in log_text(sql, fifth)
    assert run_row(sql, fifth)["status"] == "success"
    assert landings.for_run(sql, fifth)["scope"] == "no_rows"


def test_landings_wait_to_settle_and_for_all(worker, sql, keys, repo):
    account, _, job_id = landed_setup(worker, sql, keys, repo, mode="all", wait=5, watch=["orders", "events"])
    later = datetime.now(UTC) + timedelta(minutes=10)

    account.add_run("orders", "SUCCEEDED", exit_code=0)
    follow(worker)
    assert landings.fire_due(sql, later) == 0  # events hasn't landed yet.
    account.add_run("events", "SUCCEEDED", exit_code=0)
    follow(worker)
    assert landings.fire_due(sql, datetime.now(UTC)) == 0  # Still inside the wait.
    assert landings.fire_due(sql, later) == 1
    run_id = sql.execute("select id from runs where job_id = %s", (job_id,)).fetchone()["id"]
    reason = sql.execute("select reason from trigger_log where job_id = %s", (job_id,)).fetchone()["reason"]
    assert reason == "events and orders landed."

    # While that run waits, new landings join it instead of queueing another.
    account.add_run("orders", "SUCCEEDED", exit_code=0)
    account.add_run("events", "SUCCEEDED", exit_code=0)
    follow(worker)
    assert landings.fire_due(sql, later) == 1
    assert sql.execute("select count(*) as n from runs where job_id = %s", (job_id,)).fetchone()["n"] == 1
    assert (
        sql.execute("select count(*) as n from flight_landings where run_id = %s", (run_id,)).fetchone()["n"]
        == 4
    )


def test_the_job_form_sets_the_flights_trigger(app, admin, sql, keys, worker, repo):
    browser, _ = admin
    account = FakeAccount()
    worker.flight_api = account.open
    from tests.test_environments import ENV
    from tests.test_ingest import FLIGHTS, add_connection, reading

    add_connection(browser)
    browser.post("/projects/main/environments", data=FLIGHTS)
    browser.post("/projects/main/environments", data=ENV | reading(sql))
    ingest = sql.execute("select id from environments where slug = 'ingest'").fetchone()["id"]
    orders = sql.execute(
        "insert into flights (environment_id, name, path, flight_id) values (%s, 'orders', 'flights/orders',"
        " gen_random_uuid()) returning id",
        (ingest,),
    ).fetchone()["id"]

    page = browser.get("/main/prod/jobs/new?type=flights").text
    assert (
        "Flights Landed" in page
        and 'id="landed-flights-label">Flights</p>' in page
        and 'value="orders"' not in page
    )
    # Waiting for all of them comes first, and is the default.
    assert page.index('value="all" checked') < page.index('value="each"')
    bad = browser.post(
        "/main/prod/jobs",
        data={"name": "Landed", "steps": ["build"], "enabled": "on", "on_flights_landed": "on"},
    )
    assert bad.status_code == 422 and "Choose at least one flight." in bad.text
    created = browser.post(
        "/main/prod/jobs",
        data={
            "name": "Landed",
            "steps": ["build"],
            "enabled": "on",
            "on_flights_landed": "on",
            "landed_mode": "all",
            "landed_wait_minutes": "3",
            "landed_flights": [str(orders)],
        },
        follow_redirects=False,
    )
    assert created.status_code == 303, created.text
    job = sql.execute("select id, on_flights_landed, landed_wait_minutes from jobs").fetchone()
    assert (job["on_flights_landed"], job["landed_wait_minutes"]) == ("all", 3)
    assert sql.execute("select flight_id from job_flights").fetchone()["flight_id"] == orders
    page = browser.get(f"/jobs/{job['id']}/settings").text
    assert re.search(rf'name="landed_flights" value="{orders}"[^>]* checked', page)
    assert "fa-plane-arrival" in page


def test_a_job_can_watch_all_flights_including_later_ones(app, admin, sql):
    from duckbuild import operations
    from tests.test_api import agent, call, make_token
    from tests.test_environments import ENV
    from tests.test_ingest import FLIGHTS, add_connection, reading

    browser, _ = admin
    add_connection(browser)
    browser.post("/projects/main/environments", data=FLIGHTS)
    browser.post("/projects/main/environments", data=ENV | reading(sql))
    ingest = sql.execute("select id from environments where slug = 'ingest'").fetchone()["id"]

    def add_flight(name):
        return sql.execute(
            "insert into flights (environment_id, name, path, flight_id) values (%s, %s, %s, gen_random_uuid())"
            " returning id",
            (ingest, name, f"flights/{name}"),
        ).fetchone()["id"]

    orders = add_flight("orders")
    page = browser.get("/main/prod/jobs/new?type=flights").text
    assert "All current and future flights" in page
    created = browser.post(
        "/main/prod/jobs",
        data={
            "name": "Landed",
            "steps": ["build"],
            "enabled": "on",
            "on_flights_landed": "on",
            "landed_mode": "all",
            "landed_all_flights": "on",
        },
        follow_redirects=False,
    )
    assert created.status_code == 303, created.text
    job = sql.execute("select id, landed_all_flights from jobs").fetchone()
    assert job["landed_all_flights"]
    assert [r["flight_id"] for r in sql.execute("select flight_id from job_flights")] == [orders]
    assert re.search(
        r'name="landed_all_flights"[^>]* checked', browser.get(f"/jobs/{job['id']}/settings").text
    )

    # A flight deployed later is watched too, as a deploy would leave it.
    events = add_flight("events")
    operations.watch_all_flights(sql)
    assert {r["flight_id"] for r in sql.execute("select flight_id from job_flights")} == {orders, events}

    client = agent(app, make_token(browser, scope="admin"))
    done = call(
        client, "update_job", job_id=job["id"], landed_all_flights=False, landed_flights=["orders"]
    ).json()
    assert done["triggers"]["flights_landed"]["all_flights"] is False
    assert done["triggers"]["flights_landed"]["flights"] == ["orders"]


def test_the_api_sets_the_flights_trigger_by_flight_name(app, admin, sql):
    from tests.test_api import agent, call, make_token, setup, with_raw_data

    browser, _ = admin
    with_raw_data(browser, sql)
    job = setup(browser, sql)
    sql.execute(
        "insert into flights (environment_id, name, path, flight_id)"
        " select id, 'orders', 'flights/orders', gen_random_uuid() from environments where slug = 'ingest'"
    )
    client = agent(app, make_token(browser, scope="admin"))
    wrong = call(client, "update_job", job_id=job, on_flights_landed="each", landed_flights=["nope"])
    assert wrong.status_code == 400 and "no flight nope" in wrong.json()["error"]["message"]
    done = call(client, "update_job", job_id=job, on_flights_landed="all", landed_flights=["orders"]).json()
    assert done["triggers"]["flights_landed"] == {
        "start": "all",
        "flights": ["orders"],
        "wait_minutes": 2,
        "start_anyway_after_hours": 3,
        "window_minutes": 120,
        "all_flights": False,
    }
    assert any("landed flights" in c for c in done["changed"])
    # Changing something else keeps the flights it watches.
    kept = call(client, "update_job", job_id=job, name="Renamed").json()
    assert kept["triggers"]["flights_landed"]["flights"] == ["orders"]
    off = call(client, "update_job", job_id=job, on_flights_landed=None).json()
    assert off["triggers"]["flights_landed"] is None


def test_all_starts_anyway_after_its_deadline(worker, sql, keys, repo):
    account, _, job_id = landed_setup(worker, sql, keys, repo, mode="all", watch=["orders", "events"])
    account.add_run("orders", "SUCCEEDED", exit_code=0)
    account.add_run("events", "FAILED", exit_code=1)  # A failure isn't a landing.
    follow(worker)
    now = datetime.now(UTC)
    assert landings.fire_due(sql, now + timedelta(hours=2)) == 0
    sql.execute("update jobs set landed_deadline_hours = null where id = %s", (job_id,))
    assert landings.fire_due(sql, now + timedelta(days=30)) == 0  # Null waits as long as it takes.
    sql.execute("update jobs set landed_deadline_hours = 3 where id = %s", (job_id,))
    assert landings.fire_due(sql, now + timedelta(hours=3, minutes=1)) == 1
    reason = sql.execute("select reason from trigger_log where job_id = %s", (job_id,)).fetchone()["reason"]
    assert reason == "orders landed; events hasn't landed in 3 hours, so building what has."


def test_a_schedule_paces_a_flights_job(worker, sql, keys, repo):
    account, _, job_id = landed_setup(worker, sql, keys, repo, watch=["orders", "events"])
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    cutoff = now + timedelta(hours=5)
    schedule = sql.execute(
        "insert into job_schedules (job_id, cron, timezone, next_run_at) values (%s, %s, 'UTC', %s) returning id",
        (job_id, f"{cutoff.minute} {cutoff.hour} * * *", cutoff),
    ).fetchone()["id"]

    def next_time():
        return sql.execute("select next_run_at from job_schedules where id = %s", (schedule,)).fetchone()[
            "next_run_at"
        ]

    account.add_run("orders", "SUCCEEDED", exit_code=0)
    follow(worker)
    assert landings.fire_due(sql, now + timedelta(minutes=1)) == 0  # Before the window: it waits.

    # Inside the window, but a flight it watches is still going.
    events = sql.execute("select id from flights where name = 'events'").fetchone()["id"]
    going = sql.execute(
        "insert into flight_runs (flight_id, trigger, started_by, status) values (%s, 'manual', 'x', 'running')"
        " returning id",
        (events,),
    ).fetchone()["id"]
    assert landings.fire_due(sql, cutoff - timedelta(hours=1)) == 0
    sql.execute("update flight_runs set status = 'failed' where id = %s", (going,))
    assert landings.fire_due(sql, cutoff - timedelta(hours=1)) == 1
    first = sql.execute("select id from runs where job_id = %s", (job_id,)).fetchone()["id"]
    reason = sql.execute("select reason from trigger_log where run_id = %s", (first,)).fetchone()["reason"]
    assert reason.startswith("orders landed, within the window before its time at")
    assert next_time() == cutoff + timedelta(days=1)  # That time is used.
    sql.execute("update runs set status = 'success' where id = %s", (first,))

    # A landing now waits for the next day's window.
    account.add_run("orders", "SUCCEEDED", exit_code=0)
    follow(worker)
    assert landings.fire_due(sql, cutoff - timedelta(minutes=30)) == 0

    # At the time itself it builds what has landed, without the flight due in the window that hasn't.
    later = next_time()
    due = (later - timedelta(minutes=30)).astimezone(UTC)
    sql.execute(
        "insert into flight_schedules (flight_id, cron, timezone) values (%s, %s, 'UTC')",
        (events, f"{due.minute} {due.hour} * * *"),
    )
    Scheduler(worker.settings, now=lambda: later + timedelta(seconds=30)).tick(sql)
    second = sql.execute("select max(id) as id from runs where job_id = %s", (job_id,)).fetchone()["id"]
    assert second != first
    reason = sql.execute("select reason from trigger_log where run_id = %s", (second,)).fetchone()["reason"]
    assert reason.endswith("came: orders landed; building without events, which hasn't landed yet.")
    sql.execute("update runs set status = 'success' where id = %s", (second,))

    # With nothing new, the time is skipped.
    last = next_time()
    Scheduler(worker.settings, now=lambda: last + timedelta(seconds=30)).tick(sql)
    assert sql.execute("select count(*) as n from runs where job_id = %s", (job_id,)).fetchone()["n"] == 2
    assert sql.execute(
        "select outcome, reason from trigger_log where schedule_id = %s order by id desc limit 1", (schedule,)
    ).fetchone() == {
        "outcome": "skipped",
        "reason": "Nothing has landed since its last run, so there's nothing new to build.",
    }


def test_all_waits_only_for_flights_due_in_the_window(worker, sql, keys, repo):
    account, _, job_id = landed_setup(worker, sql, keys, repo, mode="all", watch=["orders", "events"])
    ids = {r["name"]: r["id"] for r in sql.execute("select id, name from flights")}
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    cutoff = now + timedelta(hours=1)
    sql.execute(
        "insert into job_schedules (job_id, cron, timezone, next_run_at) values (%s, %s, 'UTC', %s)",
        (job_id, f"{cutoff.minute} {cutoff.hour} * * *", cutoff),
    )
    # orders runs in the window; events runs once a day, hours from it.
    daily = cutoff + timedelta(hours=6)
    for name, cron in [("orders", "*/30 * * * *"), ("events", f"{daily.minute} {daily.hour} * * *")]:
        sql.execute(
            "insert into flight_schedules (flight_id, cron, timezone) values (%s, %s, 'UTC')",
            (ids[name], cron),
        )
    assert landings.due(sql, job_id, cutoff, 120) == ["orders"]

    account.add_run("orders", "SUCCEEDED", exit_code=0)
    follow(worker)
    assert landings.due(sql, job_id, cutoff, 120) == []
    # events isn't due, so it doesn't hold the job until its time.
    assert landings.fire_due(sql, cutoff - timedelta(minutes=30)) == 1

    # Due in the window but blacked out, it isn't waited for either.
    sql.execute(
        "insert into flight_blackouts (flight_id, starts_at, ends_at) values (%s, '00:00', '23:59')",
        (ids["orders"],),
    )
    assert landings.due(sql, job_id, cutoff + timedelta(days=1), 120) == []


def test_a_failed_runs_landings_go_to_the_next_run(worker, sql, keys, repo):
    account, _, job_id = landed_setup(worker, sql, keys, repo)
    account.add_run("orders", "SUCCEEDED", exit_code=0, lines=["@flight-run a ok effect=table:main.orders"])
    follow(worker)
    later = datetime.now(UTC) + timedelta(minutes=1)
    landings.fire_due(sql, later)
    first = sql.execute("select id from runs where job_id = %s", (job_id,)).fetchone()["id"]
    sql.execute("update runs set status = 'failed' where id = %s", (first,))

    account.add_run("orders", "SUCCEEDED", exit_code=0, lines=["@flight-run a ok effect=table:main.items"])
    follow(worker)
    landings.fire_due(sql, later)
    second = sql.execute("select max(id) as id from runs where job_id = %s", (job_id,)).fetchone()["id"]
    assert second != first
    reason = sql.execute("select reason from trigger_log where run_id = %s", (second,)).fetchone()["reason"]
    assert reason == f"orders landed. It also rebuilds what run #{first} didn't."
    _, tables, _, _ = landings.landed_tables(sql, second)
    assert tables == ["ingest.main.items", "ingest.main.orders"]
    # The failed run's page still says what it took in.
    assert len(landings.for_run(sql, first)["flights"][0]["runs"]) == 1
    assert len(landings.for_run(sql, second)["flights"][0]["runs"]) == 2

    # A cancelled run's landings stay with it: someone chose to stop it.
    sql.execute("update runs set status = 'cancelled' where id = %s", (second,))
    account.add_run("orders", "SUCCEEDED", exit_code=0, lines=["@flight-run a ok effect=table:main.x"])
    follow(worker)
    landings.fire_due(sql, later)
    third = sql.execute("select max(id) as id from runs where job_id = %s", (job_id,)).fetchone()["id"]
    assert landings.landed_tables(sql, third)[1] == ["ingest.main.x"]


def test_a_full_build_covers_what_has_landed(worker, sql, keys, repo):
    account, _, job_id = landed_setup(worker, sql, keys, repo, wait=60)
    account.add_run("orders", "SUCCEEDED", exit_code=0)
    follow(worker)
    scheduled = runs.enqueue_job(sql, job_id, "schedule")
    assert worker.run_once()
    assert "This build covers what landed from orders since the last one." in log_text(sql, scheduled)
    assert landings.for_run(sql, scheduled)["narrowed"] is False
    assert landings.fire_due(sql, datetime.now(UTC) + timedelta(hours=2)) == 0
    # Had the build failed, the next landing's run would pick them up again.
    sql.execute("update runs set status = 'failed' where id = %s", (scheduled,))
    account.add_run("orders", "SUCCEEDED", exit_code=0)
    follow(worker)
    assert landings.fire_due(sql, datetime.now(UTC) + timedelta(hours=2)) == 1
    run_id = sql.execute("select max(id) as id from runs where job_id = %s", (job_id,)).fetchone()["id"]
    assert (
        sql.execute("select count(*) as n from flight_landings where run_id = %s", (run_id,)).fetchone()["n"]
        == 2
    )


def test_a_refused_flights_job_says_why_even_with_no_flights_to_choose(admin, sql, keys):
    # The environment reads from no flights environment, so there are no flight boxes to put the error beside.
    browser, _ = admin
    make_env(sql, keys)
    response = browser.post(
        "/main/prod/jobs",
        data={
            "job_type": "flights",
            "name": "Deploy",
            "steps": "build",
            "on_flights_landed": "on",
            "landed_mode": "each",
        },
    )
    assert response.status_code == 422
    assert '<p class="form-error" role="alert">Choose at least one flight.</p>' in response.text
    # The page is the one it was sent from: the type cards are still there.
    assert 'aria-label="Type"' in response.text
    assert 'data-kind="flights" href="/prod/jobs/new?type=flights" aria-current="true"' in response.text
