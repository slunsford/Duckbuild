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
                    "source.a.crm.accounts": {
                        "source_name": "crm",
                        "name": "accounts",
                        "database": "crm",
                        "schema": "main",
                        "identifier": "accounts",
                    },
                }
            }
        )
    )
    # A flights database attached under another alias is found by either name.
    assert landings.selectors(manifest, ["ingest_dev.main.orders"], [("ingest_dev", "ingest")]) == (
        ["source:shop.orders+"],
        ["source:crm.accounts+"],
    )
    assert landings.selectors(
        manifest, ["ingest.stripe.raw_charges", "ingest.main.nope"], [("ingest", "ingest")]
    ) == (["source:pay.charges+"], ["source:crm.accounts+"])
    # Sources in a database no flights environment writes are the other sources.
    assert landings.selectors(manifest, [], [("other", "other")]) == (
        [],
        ["source:crm.accounts+", "source:pay.charges+", "source:shop.orders+"],
    )
    assert (
        landings.selectors(tmp_path / "missing.json", ["ingest.main.orders"], [("ingest", "ingest")]) is None
    )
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


SOURCES = {
    "source.a.shop.orders": {
        "source_name": "shop",
        "name": "orders",
        "database": "ingest",
        "schema": "main",
        "identifier": "orders",
    },
    "source.a.crm.accounts": {
        "source_name": "crm",
        "name": "accounts",
        "database": "crm",
        "schema": "main",
        "identifier": "accounts",
    },
}


def landed_setup(worker, sql, keys, repo, other_sources=False):
    """A dbt environment reading a flights environment with two flights, and a job building only what lands."""
    account = FakeAccount()
    worker.flight_api = account.open
    ingest = flights_env(sql, keys)
    write_flight(repo, "orders")
    write_flight(repo, "events")
    deploy(worker, sql, ingest)
    prod = make_env(sql, keys)
    sql.execute(
        "update environment_sources set reads = 'flights', reads_from_id = %s, source = null, alias = null"
        " where environment_id = %s",
        (ingest, prod),
    )
    job_id = make_job(sql, prod, landed_only=True, other_sources=other_sources)
    follow(worker)  # The first read brings in history quietly.
    return account, prod, job_id


class Builds:
    """Scheduled runs of a job, each found its sources in the same kept build."""

    def __init__(self, worker, sql, prod, job_id):
        self.worker, self.sql, self.prod, self.job_id = worker, sql, prod, job_id
        self.state_run = runs.enqueue_job(sql, make_job(sql, prod, name="Full"), "manual")
        sql.execute("update runs set status = 'success' where id = %s", (self.state_run,))
        kept = worker.settings.artifacts_dir / "runs" / str(self.state_run)
        kept.mkdir(parents=True)
        (kept / "manifest.json").write_text(json.dumps({"sources": SOURCES}))
        self.keep()

    def keep(self):
        self.sql.execute("delete from environment_state where environment_id = %s", (self.prod,))
        self.sql.execute(
            "insert into environment_state (environment_id, run_id) values (%s, %s)",
            (self.prod, self.state_run),
        )

    def run(self, trigger="schedule"):
        run_id = runs.enqueue_job(self.sql, self.job_id, trigger)
        assert self.worker.run_once()
        # A successful build becomes the environment's state; keep finding sources in the same manifest.
        self.keep()
        return run_id, log_text(self.sql, run_id)


def test_a_scheduled_run_builds_what_landed_since_the_last_successful_run(worker, sql, keys, repo):
    account, prod, job_id = landed_setup(worker, sql, keys, repo)
    builds = Builds(worker, sql, prod, job_id)

    # With no successful run to build since, it builds everything.
    first, log = builds.run()
    assert run_row(sql, first)["status"] == "success", log
    assert "no successful run to build since" in log and "$ dbt build --target prod" in log
    assert landings.for_run(sql, first)["scope"] == "no_last_run"

    account.add_run(
        "orders", "SUCCEEDED", exit_code=0, lines=["@flight-run load ok effect=table:main.orders"]
    )
    account.add_run("events", "FAILED", exit_code=1)  # A failure never lands.
    follow(worker)
    assert account.published == [("ingest", "ingest", "automatic")]
    landed = sql.execute("select wrote from flight_runs where landed_at is not null").fetchall()
    assert landed == [{"wrote": ["ingest.main.orders"]}]

    second, log = builds.run()
    assert run_row(sql, second)["status"] == "success", log
    assert "UTC: orders" in log and "Building what reads ingest.main.orders: source:shop.orders+" in log
    assert "$ dbt build --select source:shop.orders+ --target prod" in log
    found = landings.for_run(sql, second)
    assert [f["name"] for f in found["flights"]] == ["orders"] and len(found["flights"][0]["runs"]) == 1
    assert (found["scope"], found["sources"], found["other"]) == ("sources", ["shop.orders"], [])

    # A landing whose tables no source reads builds nothing.
    account.add_run("orders", "SUCCEEDED", exit_code=0, lines=["@flight-run load ok effect=table:main.other"])
    follow(worker)
    third, log = builds.run()
    assert "No dbt source reads ingest.main.other." in log and "There's nothing to build." in log
    assert sql.execute("select status::text from run_steps where run_id = %s", (third,)).fetchone()[
        "status"
    ] == ("skipped")
    assert landings.for_run(sql, third)["scope"] == "no_sources"

    # Unknown tables, with no query history on the plan: everything the job builds.
    account.add_run("orders", "SUCCEEDED", exit_code=0, lines=["no effects"])
    follow(worker)
    fourth, log = builds.run()
    assert "Couldn't tell which tables landed" in log and "$ dbt build --target prod" in log
    assert landings.for_run(sql, fourth)["scope"] == "unknown_tables"

    # Tables that got no rows are left out of the build.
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
    fifth, log = builds.run()
    assert "Leaving out ingest.main.other, which got no rows." in log
    assert "$ dbt build --select source:shop.orders+ --target prod" in log
    assert landings.for_run(sql, fifth)["empty"] == ["ingest.main.other"]

    # When nothing got rows, there's nothing to build.
    account.add_run(
        "orders", "SUCCEEDED", exit_code=0, lines=["@flight-run load ok rows=0 effect=table:main.orders"]
    )
    follow(worker)
    sixth, log = builds.run()
    assert run_row(sql, sixth)["status"] == "success" and "There's nothing to build." in log
    assert landings.for_run(sql, sixth)["scope"] == "no_rows"

    # With nothing new, nothing is built.
    seventh, log = builds.run()
    assert "Nothing has landed since the last successful run" in log
    assert landings.for_run(sql, seventh)["scope"] == "nothing_landed"

    # A run started by hand builds everything and takes nothing in.
    manual, log = builds.run("manual")
    assert "$ dbt build --target prod" in log and landings.for_run(sql, manual) is None


def test_other_sources_are_built_too_unless_turned_off(worker, sql, keys, repo):
    account, prod, job_id = landed_setup(worker, sql, keys, repo, other_sources=True)
    builds = Builds(worker, sql, prod, job_id)
    builds.run()  # The first builds everything.

    account.add_run(
        "orders", "SUCCEEDED", exit_code=0, lines=["@flight-run load ok effect=table:main.orders"]
    )
    follow(worker)
    run_id, log = builds.run()
    assert "Building the sources that don't come from flights: source:crm.accounts+" in log
    assert "$ dbt build --select source:shop.orders+ source:crm.accounts+ --target prod" in log
    found = landings.for_run(sql, run_id)
    assert (found["sources"], found["other"]) == (["shop.orders"], ["crm.accounts"])

    # With nothing landed, the other sources are still built.
    run_id, log = builds.run()
    assert "$ dbt build --select source:crm.accounts+ --target prod" in log
    assert landings.for_run(sql, run_id)["scope"] == "nothing_landed"


def test_a_failed_runs_landings_are_built_by_the_next(worker, sql, keys, repo):
    account, prod, job_id = landed_setup(worker, sql, keys, repo)
    builds = Builds(worker, sql, prod, job_id)
    builds.run()

    account.add_run("orders", "SUCCEEDED", exit_code=0, lines=["@flight-run a ok effect=table:main.orders"])
    follow(worker)
    first, _ = builds.run()
    sql.execute("update runs set status = 'failed' where id = %s", (first,))
    sql.execute("update run_steps set status = 'failed' where run_id = %s", (first,))

    account.add_run("orders", "SUCCEEDED", exit_code=0, lines=["@flight-run a ok effect=table:main.items"])
    follow(worker)
    second, _ = builds.run()
    assert landings.landed_tables(sql, second)[0] == ["ingest.main.items", "ingest.main.orders"]
    # The failed run's page still says what it took in.
    assert len(landings.for_run(sql, first)["flights"][0]["runs"]) == 1
    assert len(landings.for_run(sql, second)["flights"][0]["runs"]) == 2


def test_a_schedule_skips_when_nothing_landed(worker, sql, keys, repo):
    account, _, job_id = landed_setup(worker, sql, keys, repo)
    now = datetime.now(UTC)
    schedule = sql.execute(
        "insert into job_schedules (job_id, cron, timezone, next_run_at) values (%s, '0 * * * *', 'UTC', %s)"
        " returning id",
        (job_id, now - timedelta(seconds=30)),
    ).fetchone()["id"]

    def due_now():
        sql.execute(
            "update job_schedules set next_run_at = %s where id = %s", (now - timedelta(seconds=30), schedule)
        )

    # With no successful run yet, everything is new.
    assert Scheduler(worker.settings, now=lambda: now).tick(sql) == 1
    first = sql.execute("select id from runs where job_id = %s", (job_id,)).fetchone()["id"]
    sql.execute(
        "update runs set status = 'success', started_at = %s, finished_at = %s where id = %s",
        (now - timedelta(minutes=1), now, first),
    )
    sql.execute("update run_steps set status = 'success' where run_id = %s", (first,))

    due_now()
    Scheduler(worker.settings, now=lambda: now).tick(sql)
    assert sql.execute("select count(*) as n from runs where job_id = %s", (job_id,)).fetchone()["n"] == 1
    assert sql.execute(
        "select outcome, reason from trigger_log where schedule_id = %s order by id desc limit 1", (schedule,)
    ).fetchone() == {"outcome": "skipped", "reason": "Nothing has landed since its last successful run."}

    # Once something lands, the next time runs.
    account.add_run("orders", "SUCCEEDED", exit_code=0)
    follow(worker)
    later = datetime.now(UTC) + timedelta(seconds=1)
    due_now()
    Scheduler(worker.settings, now=lambda: later).tick(sql)
    assert sql.execute("select count(*) as n from runs where job_id = %s", (job_id,)).fetchone()["n"] == 2

    # A job that also builds other sources always runs.
    sql.execute("update jobs set other_sources = true where id = %s", (job_id,))
    sql.execute("update runs set status = 'success', started_at = %s where job_id = %s", (later, job_id))
    due_now()
    Scheduler(worker.settings, now=lambda: later + timedelta(seconds=1)).tick(sql)
    assert sql.execute("select count(*) as n from runs where job_id = %s", (job_id,)).fetchone()["n"] == 3


def test_the_job_form_sets_building_what_landed(app, admin, sql):
    browser, _ = admin
    from tests.test_environments import ENV
    from tests.test_ingest import FLIGHTS, add_connection, reading

    add_connection(browser)
    browser.post("/projects/main/environments", data=FLIGHTS)
    browser.post("/projects/main/environments", data=ENV | reading(sql))

    page = browser.get("/main/prod/jobs/new").text
    assert "Flights Landed" not in page and 'data-kind="flights"' not in page
    assert 'name="landed_only"' in page and re.search(r'name="other_sources"[^>]* checked', page)
    assert 'data-reads-flights="yes"' in page
    created = browser.post(
        "/main/prod/jobs",
        data={"name": "Landed", "steps": ["build"], "enabled": "on", "landed_only": "on"},
        follow_redirects=False,
    )
    assert created.status_code == 303, created.text
    job = sql.execute("select id, landed_only, other_sources from jobs").fetchone()
    assert (job["landed_only"], job["other_sources"]) == (True, False)
    page = browser.get(f"/jobs/{job['id']}/settings").text
    assert re.search(r'name="landed_only"[^>]* checked', page)
    assert not re.search(r'name="other_sources"[^>]* checked', page)


def test_building_what_landed_needs_a_flights_environment(admin, sql, keys):
    browser, _ = admin
    make_env(sql, keys)  # Reads a database, not a flights environment.
    page = browser.get("/prod/jobs/new").text
    assert 'name="landed_only"' not in page
    created = browser.post(
        "/prod/jobs",
        data={"name": "Nightly", "steps": "build", "enabled": "on", "landed_only": "on"},
        follow_redirects=False,
    )
    assert created.status_code == 303, created.text
    assert sql.execute("select landed_only from jobs").fetchone()["landed_only"] is False


def test_the_api_sets_building_what_landed(app, admin, sql):
    from tests.test_api import agent, call, make_token, setup
    from tests.test_local import with_raw_data

    browser, _ = admin
    with_raw_data(browser, sql)
    job = setup(browser, sql)
    client = agent(app, make_token(browser, scope="admin"))
    done = call(client, "update_job", job_id=job, landed_only=True).json()
    assert (done["triggers"]["landed_only"], done["triggers"]["other_sources"]) == (True, True)
    assert any("landed only" in c for c in done["changed"])
    done = call(client, "update_job", job_id=job, other_sources=False).json()
    assert (done["triggers"]["landed_only"], done["triggers"]["other_sources"]) == (True, False)
    # Changing something else keeps both.
    kept = call(client, "update_job", job_id=job, name="Renamed").json()
    assert (kept["triggers"]["landed_only"], kept["triggers"]["other_sources"]) == (True, False)
