"""Moving flights, guides and dives between environments, and the flight runs that outlive what ran them."""

from duckbuild import operations
from tests.test_flights import FakeAccount, deploy, flights_env, follow, write_flight
from tests.test_guides import guides_env
from tests.test_worker import make_env, shipping_job


def two_accounts(worker, accounts: dict[str, FakeAccount]):
    """Give the worker a fake account per environment, by its token."""
    seen: list[str] = []

    def open_account(token, work_dir):
        seen.append(token)
        return accounts[token].open(token, work_dir)

    worker.flight_api = open_account
    return seen


def apart(sql, keys, worker):
    """Two environments whose flights run in different accounts, each with its own token."""
    from duckbuild import sealing

    old, new = FakeAccount(), FakeAccount()
    ingest = flights_env(sql, keys, slug="ingest", name="Ingest")
    prod = flights_env(sql, keys, slug="prod", name="Production", raw_database="prod_raw", source_name="raw")
    sql.execute(
        "update secrets set sealed = %s where id = (select c.token_secret_id from connections c"
        " join environments e on e.connection_id = c.id where e.id = %s)",
        (sealing.seal(keys.public, "md_prod_token_1234"), prod),
    )
    tokens = {}
    from tests.test_worker import TOKEN

    tokens[TOKEN], tokens["md_prod_token_1234"] = old, new
    two_accounts(worker, tokens)
    return ingest, prod, old, new


def move(browser, what: str, slug: str, to: int, **fields):
    return browser.post(f"/main/{slug}/move/{what}", data={"to": str(to), **fields}, follow_redirects=False)


def test_flights_move_to_another_account_with_their_history(worker, sql, keys, repo, admin):
    browser, _ = admin
    ingest, prod, old, new = apart(sql, keys, worker)
    write_flight(repo, "orders")
    deploy(worker, sql, ingest)
    first_id = old.flights["orders"]
    old.add_run("orders", "SUCCEEDED", exit_code=0)
    old.crons[first_id] = ("0 6 * * *", "ACTIVE")
    follow(worker)
    flight = sql.execute("select * from flights").fetchone()
    assert sql.execute("select enabled from flight_schedules").fetchone()["enabled"]

    page = browser.get("/main/ingest/move/flights").text
    assert "Production" in page and "orders" in page
    moved = move(browser, "flights", "ingest", prod)
    assert moved.status_code == 303 and moved.headers["location"].endswith("/prod#flights"), moved.text

    # The same flight here, waiting to be deployed there, with nothing started on its schedule meanwhile.
    now = sql.execute("select * from flights").fetchone()
    assert (now["id"], now["environment_id"], now["flight_id"]) == (flight["id"], prod, None)
    assert not sql.execute(
        "select 1 from flight_schedules where flight_id = %s and enabled", (flight["id"],)
    ).fetchone()
    page = browser.get("/main/prod/flights/orders").text
    assert "Ingest" in page and "Run Now</button>" not in page
    assert browser.post("/main/prod/flights/orders/run").status_code == 404

    # The worker clears the schedule it left in the old account, so the two never both run.
    worker.left_behind_checked.clear()
    from duckbuild.worker import flights as flight_work

    flight_work.follow_left_behind(worker)
    assert first_id not in old.crons and "orders" in old.flights

    deploy(worker, sql, prod)
    now = sql.execute("select * from flights").fetchone()
    assert str(now["flight_id"]) == new.flights["orders"] != first_id
    new.add_run("orders", "SUCCEEDED", exit_code=0)
    follow(worker)
    runs = sql.execute("select run_number, environment_name from flight_runs order by id").fetchall()
    assert runs == [
        {"run_number": 1, "environment_name": "Ingest"},
        {"run_number": 1, "environment_name": "Production"},
    ]
    page = " ".join(browser.get("/main/prod/flights/orders").text.split())
    assert "Run Now" in page and "Moved from Ingest" in page

    # The one left behind is listed where it is, until a person deletes it.
    page = browser.get("/main/ingest").text
    left = sql.execute("select id from left_behind_flights").fetchone()["id"]
    assert f"/left-behind/{left}/delete" in page
    browser.post(f"/main/ingest/left-behind/{left}/delete")
    worker.left_behind_checked.clear()
    flight_work.follow_left_behind(worker)
    assert old.deleted == [first_id] and "orders" in new.flights
    assert sql.execute("select count(*) as n from left_behind_flights").fetchone()["n"] == 0
    assert sql.execute("select count(*) as n from flight_runs").fetchone()["n"] == 2


def test_a_move_within_an_account_takes_the_flight_over_again(worker, sql, keys, repo, admin):
    browser, _ = admin
    account = FakeAccount()
    worker.flight_api = account.open
    ingest = flights_env(sql, keys, name="Ingest")
    connection = sql.execute("select connection_id from environments where id = %s", (ingest,)).fetchone()
    prod = flights_env(
        sql,
        keys,
        slug="prod",
        raw_database="prod_raw",
        source_name="raw",
        connection_id=connection["connection_id"],
    )
    write_flight(repo, "orders")
    deploy(worker, sql, ingest)
    flight_id = account.flights["orders"]
    assert move(browser, "flights", "ingest", prod).status_code == 303
    deploy(worker, sql, prod)
    assert account.flights == {"orders": flight_id} and account.deleted == []
    assert str(sql.execute("select flight_id from flights").fetchone()["flight_id"]) == flight_id
    assert sql.execute("select count(*) as n from left_behind_flights").fetchone()["n"] == 0


def test_flights_of_the_same_name_join_only_when_asked(worker, sql, keys, repo, admin):
    browser, _ = admin
    ingest, prod, old, new = apart(sql, keys, worker)
    write_flight(repo, "orders")
    for env_id, account in ((ingest, old), (prod, new)):
        deploy(worker, sql, env_id)
        account.add_run("orders", "SUCCEEDED", exit_code=0)
    follow(worker)
    kept = sql.execute("select id from flights where environment_id = %s", (prod,)).fetchone()["id"]
    sql.execute(
        "insert into alert_recipients (flight_id, email) select id, 'ops@example.com' from flights"
        " where environment_id = %s",
        (ingest,),
    )

    asked = move(browser, "flights", "ingest", prod)
    assert asked.status_code == 422 and "orders" in asked.text and 'name="join"' in asked.text
    assert sql.execute("select count(*) as n from flights").fetchone()["n"] == 2

    assert move(browser, "flights", "ingest", prod, join="on").status_code == 303
    assert sql.execute("select id, environment_id from flights").fetchall() == [
        {"id": kept, "environment_id": prod}
    ]
    runs = sql.execute("select flight_id, environment_slug from flight_runs order by id").fetchall()
    assert {(r["flight_id"], r["environment_slug"]) for r in runs} == {(kept, "ingest"), (kept, "prod")}
    assert sql.execute("select email from alert_recipients where flight_id = %s", (kept,)).fetchone()


def test_flights_dont_move_while_they_might_change(worker, sql, keys, repo, admin):
    browser, _ = admin
    ingest, prod, old, _ = apart(sql, keys, worker)
    write_flight(repo, "orders")
    deploy(worker, sql, ingest)
    run_id, _ = operations.deploy_flights(sql, prod, "manual", None)
    refused = move(browser, "flights", "ingest", prod)
    assert refused.status_code == 422 and f"Run #{run_id} may still change them" in refused.text
    operations.cancel_run(sql, run_id, None)
    old.add_run("orders", "RUNNING")
    follow(worker)
    refused = move(browser, "flights", "ingest", prod)
    assert refused.status_code == 422 and "orders is still running." in refused.text


def test_a_flight_the_repository_dropped_stays(worker, sql, keys, repo, admin):
    browser, _ = admin
    ingest, prod, _, _ = apart(sql, keys, worker)
    write_flight(repo, "orders")
    write_flight(repo, "old_one")
    deploy(worker, sql, ingest)
    sql.execute("update flights set missing_since = now() where name = 'old_one'")
    assert move(browser, "flights", "ingest", prod).status_code == 303
    rows = sql.execute("select name, environment_id from flights order by name").fetchall()
    assert [tuple(r.values()) for r in rows] == [("old_one", ingest), ("orders", prod)]


def test_guides_move_only_within_a_connection(sql, keys, admin):
    browser, _ = admin
    guides = guides_env(sql, keys, name="Guides")
    connection = sql.execute("select connection_id from environments where id = %s", (guides,)).fetchone()
    other = make_env(sql, keys, slug="other")
    same = make_env(sql, keys, slug="prod", connection_id=connection["connection_id"])
    sql.execute(
        "insert into guides (environment_id, path, guide_id, title, access, version, published_at)"
        " values (%s, 'nrr.md', gen_random_uuid(), 'NRR', 'organization', 1, now())",
        (guides,),
    )
    before = sql.execute("select guide_id from guides").fetchone()
    assert move(browser, "guides", "guides", other).status_code == 422
    assert move(browser, "guides", "guides", same).status_code == 303
    # It's the same guide in MotherDuck, so its links still work.
    assert sql.execute("select environment_id, guide_id from guides").fetchone() == {
        "environment_id": same,
        **before,
    }
    assert "NRR" in browser.get("/main/prod").text


def test_flight_runs_outlive_their_flight_and_environment(worker, sql, keys, repo, admin):
    browser, _ = admin
    account = FakeAccount()
    worker.flight_api = account.open
    env_id = flights_env(sql, keys, name="Ingest")
    shipping_job(sql, env_id, "deploy flights")
    write_flight(repo, "orders")
    deploy(worker, sql, env_id)
    account.add_run("orders", "SUCCEEDED", exit_code=0, lines=["loaded"])
    follow(worker)
    run_id = sql.execute("select id from flight_runs").fetchone()["id"]
    gone = browser.post("/main/ingest/delete", data={"confirm": "ingest"}, follow_redirects=False)
    assert gone.status_code == 303, gone.text
    assert sql.execute("select count(*) as n from flights").fetchone()["n"] == 0
    row = sql.execute("select flight_id, flight_name, environment_name from flight_runs").fetchone()
    assert row == {"flight_id": None, "flight_name": "orders", "environment_name": "Ingest"}
    # The project has no flights left, but its Flights tab lists this one, with its runs a link away.
    assert 'href="/flights"' in browser.get("/runs").text
    listed = browser.get("/flights").text
    assert "Deleted Flights" in listed and 'href="/flights/deleted/ingest/orders"' in listed
    assert f'href="/runs/flights/{run_id}"' in browser.get("/flights/deleted/ingest/orders").text
    assert browser.get("/flights/deleted/ingest/events").status_code == 404
    page = browser.get(f"/runs/flights/{run_id}").text
    assert "loaded" in page and "orders" in page and "Ingest" in page
    assert 'href="/flights/deleted/ingest/orders"' in page
    # Older runs are a page at a time.
    sql.execute(
        "insert into flight_runs (project_id, flight_name, environment_name, environment_slug, run_number, status,"
        " started_at) select project_id, flight_name, environment_name, environment_slug, 100 + n, 'succeeded',"
        " now() - interval '1 day' * n from flight_runs, generate_series(1, 55) n"
    )
    first = browser.get("/flights/deleted/ingest/orders").text
    assert "?skip=50" in first and "#155<" not in first
    last = browser.get("/flights/deleted/ingest/orders?skip=50").text
    assert "#155<" in last and "Older Runs" not in last
    assert browser.get("/flights").text.count('href="/flights/deleted/') == 1


def test_an_agent_moves_flights_as_the_move_page_does(worker, sql, keys, repo, app, admin):
    from tests.test_api import agent, call, make_token

    browser, _ = admin
    ingest, prod, _, _ = apart(sql, keys, worker)
    write_flight(repo, "orders")
    deploy(worker, sql, ingest)
    asked = {"environment": "ingest", "what": "flights", "to": "prod"}
    operator = agent(app, make_token(browser, label="Operator", scope="operate"))
    assert call(operator, "move_to_environment", **asked).status_code == 403

    client = agent(app, make_token(browser, label="Admin", scope="admin"))
    # Only where they can go, and the answer says which those are.
    wrong = call(client, "move_to_environment", **{**asked, "to": "nowhere"})
    assert wrong.status_code == 400 and "Those that can: prod" in wrong.json()["error"]["message"]
    assert call(client, "move_to_environment", **{**asked, "what": "jobs"}).status_code == 400

    done = call(client, "move_to_environment", **asked)
    assert done.status_code == 200, done.text
    assert done.json()["moved"] == ["orders"] and "its branch main" in done.json()["result"]
    assert sql.execute("select environment_id from flights").fetchone()["environment_id"] == prod
    audit = sql.execute("select detail from audit_log where action = 'flights.move'").fetchone()["detail"]
    assert audit["via"] == "api" and audit["moved"] == ["orders"]

    # A second flight of that name joins the first only when asked.
    deploy(worker, sql, ingest)
    refused = call(client, "move_to_environment", **asked)
    assert refused.status_code == 409 and "join_histories" in refused.json()["error"]["message"]
    assert call(client, "move_to_environment", **asked, join_histories=True).status_code == 200
    assert sql.execute("select count(*) as n from flights").fetchone()["n"] == 1
