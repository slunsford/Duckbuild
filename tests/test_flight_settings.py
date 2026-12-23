import uuid

from duckbuild import runs
from duckbuild.worker import flights as flight_work
from tests.test_flights import FakeAccount, deploy, flights_env, write_flight
from tests.test_ingest import FLIGHTS, add_connection
from tests.test_worker import log_text, make_job, run_row, shipping_job


def test_deploys_alert_when_they_start_failing_and_recover(worker, sql, keys, repo):
    account = FakeAccount()
    worker.flight_api = account.open
    env_id = flights_env(sql, keys)
    sql.execute(
        "insert into alert_recipients (environment_id, email) values (%s, 'ops@example.com')", (env_id,)
    )
    job_id = shipping_job(sql, env_id, "deploy flights")

    def run_job():
        run_id = runs.enqueue_job(sql, job_id, "git")
        assert worker.run_once()
        return run_id

    write_flight(repo, "orders")
    account.fail_create = "Binder Error: no"
    failed = run_job()
    assert run_row(sql, failed)["status"] == "failed"
    alert = sql.execute("select kind, subject, body from alerts").fetchone()
    assert alert["kind"] == "failure" and alert["subject"].endswith("Failed: Deploy Flights in Main › Ingest")
    assert "Couldn't deploy orders: Binder Error: no" in alert["body"]
    run_job()  # Still failing: no more email.
    assert sql.execute("select count(*) as n from alerts").fetchone()["n"] == 1
    account.fail_create = None
    run_job()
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
    assert 'value="TARGET"' in browser.get("/main/ingest/settings").text

    sql.execute(
        "insert into flights (environment_id, name, path, flight_id) values (%s, 'orders', 'flights/orders', %s)",
        (env["id"], str(uuid.uuid4())),
    )
    browser.post("/main/ingest", data={**FLIGHTS, "config_name": ["TARGET"], "config_value": ["ingest_dev"]})
    assert sql.execute(
        "select s.kind, r.trigger from runs r join run_steps s on s.run_id = r.id"
    ).fetchall() == [{"kind": "deploy_flights", "trigger": "manual"}]


def test_what_runs_a_flight(app, admin, sql):
    browser, _ = admin
    _flight_page_setup(browser, sql)
    path = "/main/ingest/flights/orders"
    page = browser.get(path).text
    assert "No schedule yet." in page and "Add a Schedule" in page

    # Its own schedule is its cron in MotherDuck, which is in UTC whatever the form says.
    added = browser.post(
        f"{path}/schedule",
        data={"every": "daily", "at": "06:30", "timezone": "Europe/Paris"},
        follow_redirects=False,
    )
    assert added.status_code == 303 and added.headers["location"].endswith("#schedule")
    assert sql.execute("select cron, enabled from flight_schedules").fetchall() == [
        {"cron": "30 6 * * *", "enabled": True}
    ]
    page = browser.get(path).text
    assert "Daily at 06:30" in page and "Not Scheduled" not in page and "Add a Schedule" not in page
    # A flight has one, so setting it again replaces it, and one that's paused stays paused.
    browser.post(f"{path}/schedule/pause")
    edit = browser.get(path).text
    assert "Edit Schedule" in edit and 'value="06:30"' in edit and "data-reopen" not in edit
    bad = browser.post(f"{path}/schedule", data={"every": "cron", "cron": "nope"})
    assert bad.status_code == 422 and "Edit Schedule" in bad.text and 'value="nope"' in bad.text
    assert 'id="flight-schedule" popover data-reopen' in bad.text
    browser.post(f"{path}/schedule", data={"every": "daily", "at": "07:00"})
    assert sql.execute("select cron, enabled from flight_schedules").fetchall() == [
        {"cron": "0 7 * * *", "enabled": False}
    ]
    browser.post(f"{path}/schedule/resume")
    assert sql.execute("select enabled from flight_schedules").fetchone()["enabled"]
    browser.post(f"{path}/schedule/delete")
    assert sql.execute("select 1 from flight_schedules").fetchone() is None

    # Each job with a step that runs it is listed with its schedules. One that runs changed flights isn't.
    env = sql.execute("select id from environments where slug = 'ingest'").fetchone()["id"]
    hourly = make_job(sql, env, name="Hourly", steps=["run flights --only orders"])
    make_job(sql, env, name="Others", steps=["run flights --only events"])
    make_job(sql, env, name="Ship It", steps=["deploy flights", "run flights --changed"])
    page = browser.get(path).text
    assert f'<a href="/jobs/{hourly}">Hourly</a>' in page and "Others" not in page and "Ship It" not in page
    assert "Not Scheduled" in page, "a job without schedules runs only when started"
    sql.execute(
        "insert into job_schedules (job_id, cron, timezone, next_run_at)"
        " values (%s, '0 * * * *', 'Europe/Paris', now())",
        (hourly,),
    )
    page = browser.get(path).text
    assert "Not Scheduled" not in page and "Europe/Paris" in page
    listed = browser.get("/main/ingest").text
    assert f'<a href="/jobs/{hourly}">Hourly</a>' in listed and "Not Scheduled" not in listed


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
    assert "owner@example.com" in page and "From Ingest:" in page
    flight = sql.execute("select * from flights").fetchone()
    recipient = sql.execute(
        "select id from alert_recipients where flight_id = %s", (flight["id"],)
    ).fetchone()
    removed = browser.post(f"/recipients/{recipient['id']}/delete", follow_redirects=False)
    assert removed.headers["location"].endswith("/flights/orders#alerts")


def _flight_page_setup(browser, sql):
    add_connection(browser)
    browser.post("/projects/main/environments", data=FLIGHTS)
    env = sql.execute("select id from environments where slug = 'ingest'").fetchone()
    fid = str(uuid.uuid4())
    sql.execute(
        "insert into flights (environment_id, name, path, flight_id) values (%s, 'orders', 'flights/orders', %s)",
        (env["id"], fid),
    )
    return fid


def test_the_worker_keeps_motherduck_in_step(worker, sql, keys, repo):
    account = FakeAccount()
    worker.flight_api = account.open
    env_id = flights_env(sql, keys)
    write_flight(repo, "orders")
    deploy(worker, sql, env_id)
    fid = account.flights["orders"]
    flight = sql.execute("select * from flights").fetchone()

    def sync():
        with account.open(None, None) as api:
            flight_work.sync_schedules(sql, api, {"id": env_id})

    sql.execute(
        "insert into flight_schedules (flight_id, cron) values (%s, '0 6 * * *')",
        (flight["id"],),
    )
    sync()
    assert account.crons[fid] == ("0 6 * * *", "ACTIVE")
    sync()  # In step: nothing more is written.
    assert account.cron_writes == [(fid, "0 6 * * *")]

    # Pausing here clears it there; resuming sets it again.
    sql.execute("update flight_schedules set enabled = false")
    sync()
    assert fid not in account.crons
    sql.execute("update flight_schedules set enabled = true")
    sync()
    assert account.crons[fid] == ("0 6 * * *", "ACTIVE")

    # Changed in MotherDuck: taken in. Disabled there: paused here, keeping its times.
    account.crons[fid] = ("0 7 * * *", "ACTIVE")
    sync()
    assert sql.execute("select cron, enabled from flight_schedules").fetchone() == {
        "cron": "0 7 * * *",
        "enabled": True,
    }
    account.crons[fid] = ("0 7 * * *", "DISABLED")
    sync()
    assert sql.execute("select cron, enabled from flight_schedules").fetchone() == {
        "cron": "0 7 * * *",
        "enabled": False,
    }
    assert (
        sql.execute(
            "select count(*) as n from audit_log where action = 'flight.schedule.take_in'"
        ).fetchone()["n"]
        == 2
    )

    # Resumed here, it's set again there (cleared first, since that's the only way past disabled).
    sql.execute("update flight_schedules set enabled = true")
    sync()
    assert account.crons[fid] == ("0 7 * * *", "ACTIVE") and account.cron_writes[-2:] == [
        (fid, ""),
        (fid, "0 7 * * *"),
    ]

    # A cron set in MotherDuck on a flight with none here becomes its schedule.
    sql.execute("delete from flight_schedules")
    sync()
    assert fid not in account.crons
    account.crons[fid] = ("15 3 * * *", "ACTIVE")
    sync()
    taken = sql.execute("select cron, enabled from flight_schedules").fetchone()
    assert taken == {"cron": "15 3 * * *", "enabled": True}

    # Deployed again under a new id, the flight gets its cron back.
    account.delete(fid)
    deploy(worker, sql, env_id)
    new_fid = account.flights["orders"]
    assert (
        new_fid != fid
        and sql.execute("select motherduck_cron from flights").fetchone()["motherduck_cron"] is None
    )
    sync()
    assert account.crons[new_fid] == ("15 3 * * *", "ACTIVE")


def test_a_runs_page_links_to_motherduck(app, admin, sql):
    browser, _ = admin
    fid = _flight_page_setup(browser, sql)
    flight = sql.execute("select id from flights").fetchone()
    run = sql.execute(
        "insert into flight_runs (flight_id, run_number, status) values (%s, 7, 'succeeded') returning id",
        (flight["id"],),
    ).fetchone()
    page = browser.get(f"/main/ingest/flights/orders/runs/{run['id']}").text
    assert f"https://app.motherduck.com/flights/flight-{fid}/runs/7" in page
