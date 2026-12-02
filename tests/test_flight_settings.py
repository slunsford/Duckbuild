import uuid
from datetime import timedelta

from duckbuild import flights
from duckbuild.scheduler import Scheduler
from duckbuild.worker import flights as flight_work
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
    assert alert["kind"] == "failure" and alert["subject"].endswith(
        "Failed: Deploying flights in Main › Ingest"
    )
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
    assert "No schedules yet." in page and "Add a schedule" in page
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


def test_a_schedule_moves_to_motherduck_and_back(app, admin, sql, settings):
    browser, _ = admin
    fid = _flight_page_setup(browser, sql)
    page = browser.get("/main/ingest/flights/orders").text
    assert f"https://app.motherduck.com/flights/flight-{fid}" in page and "Schedule in MotherDuck" in page

    # Checking the box converts the picker to UTC, and remembers where it came from.
    picker = browser.post(
        "/main/ingest/flights/orders/schedules/convert",
        data={"every": "weekdays", "at": "20:00", "timezone": "America/New_York", "in_motherduck": "1"},
    ).text
    assert 'value="01:00"' in picker and 'name="timezone" value="UTC"' in picker
    assert 'name="from_cron" value="0 20 * * 1-5"' in picker and "an hour" in picker
    # Unchecking it gives the zone and times back.
    back = browser.post(
        "/main/ingest/flights/orders/schedules/convert",
        data={
            "every": "cron",
            "cron": "0 1 * * 2-6",
            "timezone": "UTC",
            "from_cron": "0 20 * * 1-5",
            "from_timezone": "America/New_York",
        },
    )
    assert 'value="20:00"' in back.text and "America/New_York" in back.text and "from_cron" not in back.text
    refused = browser.post(
        "/main/ingest/flights/orders/schedules/convert",
        data={
            "every": "monthly",
            "day_of_month": "1",
            "at": "00:30",
            "timezone": "Europe/Berlin",
            "in_motherduck": "1",
        },
    ).text
    assert (
        "a day not every month has" in refused
        and "checked" not in refused.split("Schedule in MotherDuck")[0][-200:]
    )

    # Saved without the page's script, the server converts it itself.
    browser.post(
        "/main/ingest/flights/orders/schedules",
        data={"every": "weekdays", "at": "20:00", "timezone": "America/New_York", "in_motherduck": "1"},
    )
    md = sql.execute("select * from flight_schedules").fetchone()
    assert (md["cron"], md["timezone"], md["in_motherduck"], md["next_run_at"]) == (
        "0 1 * * 2-6",
        "UTC",
        True,
        None,
    )
    assert (md["from_cron"], md["from_timezone"]) == ("0 20 * * 1-5", "America/New_York")
    # The scheduler leaves it to MotherDuck.
    Scheduler(settings).fire_flights(sql, md["created_at"] + timedelta(days=8))
    assert sql.execute("select count(*) as n from flight_runs").fetchone()["n"] == 0

    # Only one can run there: the box is off on another, and the server refuses it too.
    page = browser.get("/main/ingest/flights/orders").text
    assert "already is" in page and "MotherDuck" in page
    second = browser.post(
        "/main/ingest/flights/orders/schedules",
        data={"every": "daily", "at": "06:00", "timezone": "UTC", "in_motherduck": "1"},
    )
    assert second.status_code == 422 and "Only one schedule can be in MotherDuck" in second.text

    # Its edit form holds it in UTC with the box checked; saved unchecked and unchanged, it gets its zone back.
    edit = browser.get(f"/main/ingest/flights/orders?edit={md['id']}").text
    assert "Edit schedule" in edit and 'name="from_timezone" value="America/New_York"' in edit
    browser.post(
        f"/main/ingest/flights/orders/schedules/{md['id']}",
        data={"every": "cron", "cron": "0 1 * * 2-6", "timezone": "UTC"},
    )
    moved = sql.execute("select * from flight_schedules").fetchone()
    assert (moved["cron"], moved["timezone"], moved["in_motherduck"]) == (
        "0 20 * * 1-5",
        "America/New_York",
        False,
    )
    assert moved["next_run_at"] is not None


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
        "insert into flight_schedules (flight_id, cron, in_motherduck) values (%s, '0 6 * * *', true)",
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

    # A cron set in MotherDuck on a flight with none here becomes its MotherDuck schedule.
    sql.execute("delete from flight_schedules")
    sync()
    assert fid not in account.crons
    account.crons[fid] = ("15 3 * * *", "ACTIVE")
    sync()
    taken = sql.execute("select cron, timezone, in_motherduck, enabled from flight_schedules").fetchone()
    assert taken == {"cron": "15 3 * * *", "timezone": "UTC", "in_motherduck": True, "enabled": True}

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
