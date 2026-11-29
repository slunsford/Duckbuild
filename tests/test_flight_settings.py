import uuid
from datetime import timedelta

from duck_wrangler import flights
from duck_wrangler.scheduler import Scheduler
from tests.test_flights import FakeAccount, deploy, flights_env, write_flight
from tests.test_ingest import FLIGHTS, add_connection
from tests.test_worker import log_text, run_row


def test_deploys_alert_when_they_start_failing_and_recover(worker, sql, keys, repo):
    account = FakeAccount()
    worker.flight_api = account.open
    env_id = flights_env(sql, keys)
    sql.execute(
        "insert into alert_recipients (environment_id, email) values (%s, 'ops@example.com')", (env_id,)
    )
    write_flight(repo, "orders")
    account.fail_create = "Binder Error: no"
    failed = deploy(worker, sql, env_id)
    assert run_row(sql, failed)["status"] == "failed"
    alert = sql.execute("select kind, subject, body from alerts").fetchone()
    assert alert["kind"] == "failure" and alert["subject"].endswith("Failed: Deploying Ingest's flights")
    assert "Couldn't deploy orders: Binder Error: no" in alert["body"]
    deploy(worker, sql, env_id)  # Still failing: no more email.
    assert sql.execute("select count(*) as n from alerts").fetchone()["n"] == 1
    account.fail_create = None
    deploy(worker, sql, env_id)
    assert sql.execute("select kind from alerts order by id desc").fetchone()["kind"] == "recovery"


def test_config_overrides_go_out_with_each_deploy(worker, sql, keys, repo):
    account = FakeAccount()
    worker.flight_api = account.open
    env_id = flights_env(sql, keys)
    write_flight(repo, "orders")  # Its metadata sets no config.
    deploy(worker, sql, env_id)
    fid = account.flights["orders"]
    account.update(fid, {"config": {"REGION": "eu"}})  # Set in MotherDuck by hand.

    sql.execute(
        "insert into environment_flight_config (environment_id, name, value) values (%s, 'TARGET', 'ingest_dev')",
        (env_id,),
    )
    run_id = deploy(worker, sql, env_id)
    assert "Config from Ingest, over each flight's own: TARGET" in log_text(sql, run_id)
    assert account.versions[fid][-1]["config"] == {"TARGET": "ingest_dev"}
    assert sql.execute("select override_keys from flights").fetchone()["override_keys"] == ["TARGET"]

    # Taking it away again removes it from the flight, rather than leaving the last value behind.
    account.update(fid, {"config": {"TARGET": "ingest_dev", "REGION": "eu"}})
    sql.execute("delete from environment_flight_config")
    deploy(worker, sql, env_id)
    assert account.versions[fid][-1]["config"] == {"REGION": "eu"}


def test_the_form_sets_flight_config_and_redeploys(app, admin, sql):
    browser, _ = admin
    add_connection(browser)
    browser.post(
        "/projects/main/environments",
        data={**FLIGHTS, "config_name": ["TARGET", ""], "config_value": ["ingest", ""]},
    )
    env = sql.execute("select id from environments where slug = 'ingest'").fetchone()
    assert sql.execute("select name, value from environment_flight_config").fetchall() == [
        {"name": "TARGET", "value": "ingest"}
    ]
    bad = browser.post(
        "/main/ingest",
        data={**FLIGHTS, "config_name": ["MOTHERDUCK_TOKEN", "9x"], "config_value": ["a", "b"]},
    )
    assert bad.status_code == 422
    assert "MotherDuck sets the MOTHERDUCK_ variables itself." in bad.text and "9x needs a name" in bad.text
    assert 'value="TARGET"' in browser.get("/main/ingest/edit").text

    sql.execute(
        "insert into flights (environment_id, name, path, flight_id) values (%s, 'orders', 'flights/orders', %s)",
        (env["id"], str(uuid.uuid4())),
    )
    browser.post("/main/ingest", data={**FLIGHTS, "config_name": ["TARGET"], "config_value": ["ingest_dev"]})
    assert sql.execute("select kind, trigger from runs").fetchall() == [
        {"kind": "deploy", "trigger": "manual"}
    ]


def test_flight_schedules_start_runs(app, admin, sql, settings):
    browser, _ = admin
    add_connection(browser)
    browser.post("/projects/main/environments", data=FLIGHTS)
    env = sql.execute("select id from environments where slug = 'ingest'").fetchone()
    flight_id = sql.execute(
        "insert into flights (environment_id, name, path, flight_id) values (%s, 'orders', 'flights/orders', %s)"
        " returning id",
        (env["id"], str(uuid.uuid4())),
    ).fetchone()["id"]
    page = browser.get("/main/ingest/flights/orders").text
    assert "No schedules in Duck Wrangler." in page and "Add a schedule" in page
    added = browser.post(
        "/main/ingest/flights/orders/schedules",
        data={"every": "daily", "at": "06:30", "timezone": "Europe/Paris"},
        follow_redirects=False,
    )
    assert added.status_code == 303, added.text
    schedule = sql.execute("select * from flight_schedules").fetchone()
    assert (schedule["cron"], schedule["timezone"]) == ("30 6 * * *", "Europe/Paris")
    assert "Europe/Paris" in browser.get("/main/ingest/flights/orders").text

    scheduler = Scheduler(settings)
    later = schedule["next_run_at"] + timedelta(minutes=1)
    scheduler.fire_flights(sql, later)
    run = sql.execute("select status, trigger, started_by from flight_runs").fetchone()
    assert run == {"status": "requested", "trigger": "schedule", "started_by": "Schedule"}
    # A time is skipped while that run is still going.
    sql.execute("update flight_schedules set next_run_at = %s", (later,))
    scheduler.fire_flights(sql, later + timedelta(minutes=1))
    assert sql.execute("select count(*) as n from flight_runs").fetchone()["n"] == 1
    page = browser.get("/main/ingest/flights/orders").text
    assert "Scheduled" in page

    browser.post(f"/main/ingest/flights/orders/schedules/{schedule['id']}/toggle")
    assert sql.execute("select enabled, next_run_at from flight_schedules").fetchone() == {
        "enabled": False,
        "next_run_at": None,
    }
    browser.post(f"/main/ingest/flights/orders/schedules/{schedule['id']}/delete")
    assert (
        sql.execute(
            "select count(*) as n from flight_schedules where flight_id = %s", (flight_id,)
        ).fetchone()["n"]
        == 0
    )


def test_a_flights_own_recipients(app, admin, sql):
    browser, _ = admin
    add_connection(browser)
    browser.post("/projects/main/environments", data=FLIGHTS)
    env = sql.execute("select id from environments where slug = 'ingest'").fetchone()
    sql.execute(
        "insert into flights (environment_id, name, path, flight_id) values (%s, 'orders', 'flights/orders', %s)",
        (env["id"], str(uuid.uuid4())),
    )
    browser.post("/main/ingest/recipients", data={"email": "team@example.com"})
    added = browser.post(
        "/main/ingest/flights/orders/recipients", data={"email": "Owner@Example.com"}, follow_redirects=False
    )
    assert added.headers["location"].endswith("/flights/orders#alerts")
    page = browser.get("/main/ingest/flights/orders").text
    assert "owner@example.com" in page and "Also emailed, for every flight in Ingest:" in page
    flight = sql.execute("select * from flights").fetchone()
    recipient = sql.execute(
        "select id from alert_recipients where flight_id = %s", (flight["id"],)
    ).fetchone()
    removed = browser.post(f"/recipients/{recipient['id']}/delete", follow_redirects=False)
    assert removed.headers["location"].endswith("/flights/orders#alerts")


def test_progress_lines_become_steps():
    log = "\n".join(
        [
            "@flight-run extract running ts=2026-11-29T12:00:00+00:00",
            "@flight-run extract ok rows=1240 ts=2026-11-29T12:00:30+00:00",
            "@flight-run load running",
            '@flight-run load failed error="timeout after 30s" effect=table:ingest.main.orders',
            "@flight-run @flight failed exit=1",
        ]
    )
    steps = flights.progress(log)
    assert [(s["node"], s["status"], s["rows"], s["error"], s["effects"], s["seconds"]) for s in steps] == [
        ("extract", "ok", "1240", None, [], 30.0),
        ("load", "failed", None, "timeout after 30s", ["ingest.main.orders"], None),
    ]


def test_flight_blackouts_skip_scheduled_times(app, admin, sql, settings):
    browser, _ = admin
    add_connection(browser)
    browser.post("/projects/main/environments", data=FLIGHTS)
    env = sql.execute("select id from environments where slug = 'ingest'").fetchone()
    sql.execute(
        "insert into flights (environment_id, name, path, flight_id) values (%s, 'orders', 'flights/orders', %s)",
        (env["id"], str(uuid.uuid4())),
    )
    browser.post(
        "/main/ingest/flights/orders/schedules", data={"every": "daily", "at": "06:30", "timezone": "UTC"}
    )
    bad = browser.post(
        "/main/ingest/flights/orders/blackouts",
        data={"starts_at": "06:00", "ends_at": "06:00", "timezone": "UTC", "days": "every_day"},
    )
    assert bad.status_code == 422 and "different start and end times" in bad.text
    added = browser.post(
        "/main/ingest/flights/orders/blackouts",
        data={"starts_at": "06:00", "ends_at": "07:00", "timezone": "UTC", "days": "every_day"},
        follow_redirects=False,
    )
    assert added.status_code == 303, added.text
    assert "Every day 06:00–07:00 UTC" in browser.get("/main/ingest/flights/orders").text

    schedule = sql.execute("select * from flight_schedules").fetchone()
    scheduler = Scheduler(settings)
    scheduler.fire_flights(sql, schedule["next_run_at"] + timedelta(minutes=1))
    assert sql.execute("select count(*) as n from flight_runs").fetchone()["n"] == 0
    # The time is used up, so the schedule moves on to tomorrow instead of firing when the window ends.
    assert (
        sql.execute("select next_run_at from flight_schedules").fetchone()["next_run_at"]
        > schedule["next_run_at"]
    )

    blackout = sql.execute("select id from flight_blackouts").fetchone()
    browser.post(f"/main/ingest/flights/orders/blackouts/{blackout['id']}/delete")
    assert sql.execute("select count(*) as n from flight_blackouts").fetchone()["n"] == 0
