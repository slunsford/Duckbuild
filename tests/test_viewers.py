"""Viewers are for the data going into BI: the health and freshness of the environments marked for them."""

import re

from duckbuild import runs
from tests.test_environments import ENV
from tests.test_runs_web import make_viewer


def finished_run(sql, job_id, status="success", **extra):
    run = runs.enqueue_job(sql, job_id, "manual")
    sql.execute(
        "update runs set status = %s, started_at = now() - interval '3 minutes', finished_at = now() where id = %s",
        (status, run),
    )
    for column, value in extra.items():
        sql.execute(f"update runs set {column} = %s where id = %s", (value, run))
    sql.execute(
        "insert into run_nodes (run_id, step, unique_id, resource_type, status, message) values"
        " (%(r)s, 1, 'model.shop.orders', 'model', 'success', 'SELECT 42 secret'),"
        " (%(r)s, 1, 'test.shop.not_null_orders_id', 'test', 'fail', 'Got 2 results: 4111-1111')",
        {"r": run},
    )
    sql.execute("insert into run_logs (run_id, seq, line) values (%s, 1, 'a log line')", (run,))
    return run


def setup(browser, sql):
    browser.post("/projects/main/environments", data={**ENV, "for_viewers": "on"})
    browser.post(
        "/projects/main/environments",
        data={**ENV, "name": "Staging", "slug": "staging", "target_database": "stg"},
    )
    browser.post("/prod/jobs", data={"name": "Nightly", "steps": ["build"], "enabled": "on"})
    browser.post("/staging/jobs", data={"name": "Staging build", "steps": ["build"], "enabled": "on"})
    jobs = {r["name"]: r["id"] for r in sql.execute("select id, name from jobs")}
    sql.execute(
        "insert into jobs (environment_id, name, steps, on_pull_request)"
        " select environment_id, 'PR build', steps, true from jobs where name = 'Nightly'"
    )
    return jobs


def test_the_environment_form_marks_what_viewers_see(admin, sql):
    browser, _ = admin
    setup(browser, sql)
    marked = {r["slug"]: r["for_viewers"] for r in sql.execute("select slug, for_viewers from environments")}
    assert marked == {"prod": True, "staging": False}
    assert 'name="for_viewers" checked' in browser.get("/prod/settings").text


def test_viewers_see_the_health_of_marked_environments_only(app, admin, sql):
    browser, _ = admin
    jobs = setup(browser, sql)
    ok = finished_run(sql, jobs["Nightly"])
    failed = finished_run(sql, jobs["Nightly"], "failed")
    finished_run(sql, jobs["Staging build"])
    viewer = make_viewer(app, browser)

    page = viewer.get("/").text
    assert "Production" in page and "Last Build" in page and "Nightly" in page
    assert f'href="/main/runs/{failed}"' in page and f'href="/main/runs/{ok}"' in page
    # Staging isn't marked, and a CI job builds nothing BI reads.
    assert "Staging" not in page and "PR build" not in page
    # No way into how it's built.
    assert 'href="/jobs' not in page and "Recent Runs" not in page

    # Operators still get the full dashboard.
    assert "Recent Runs" in make_viewer(app, browser, "operator").get("/").text


def test_a_viewer_sees_a_run_as_a_summary(app, admin, sql):
    browser, _ = admin
    jobs = setup(browser, sql)
    run = finished_run(sql, jobs["Nightly"], "failed")
    viewer = make_viewer(app, browser)

    page = viewer.get(f"/main/runs/{run}").text
    assert "Nightly" in page and "<code>orders</code>" in page and "1 failed" in page
    # Never the log, the messages or the SQL. An asset's version is a hash, which can hold any digits.
    page = re.sub(r"\?v=\w+", "", page)
    assert "a log line" not in page and "4111" not in page and "secret" not in page and "run-log" not in page
    assert viewer.get(f"/main/runs/{run}/log").status_code == 403

    staging = finished_run(sql, jobs["Staging build"])
    sql.execute(
        "insert into pull_requests (project_id, number, title, url, head_sha, state)"
        " values (1, 7, 'Add orders', 'https://github.com/acme/a/pull/7', 'abc', 'open')"
    )
    pull_request = finished_run(sql, jobs["Nightly"], pr_number=7)
    assert viewer.get(f"/main/runs/{staging}").status_code == 404
    assert viewer.get(f"/main/runs/{pull_request}").status_code == 404
    # Operators see the run in full.
    assert "a log line" in make_viewer(app, browser, "operator").get(f"/main/runs/{run}").text


def test_viewers_have_no_jobs_runs_or_environments(app, admin, sql):
    browser, _ = admin
    jobs = setup(browser, sql)
    viewer = make_viewer(app, browser)
    for path in ("/jobs", "/runs", "/environments", "/prod", f"/jobs/{jobs['Nightly']}"):
        assert viewer.get(path).status_code == 403, path
    assert 'title="Deploy"' not in viewer.get("/account").text


def test_a_run_of_what_landed_says_what_landed_and_what_it_built(app, admin, sql):
    browser, _ = admin
    jobs = setup(browser, sql)
    from tests.test_ingest import FLIGHTS, add_connection

    add_connection(browser)
    browser.post("/projects/main/environments", data=FLIGHTS)
    ingest = sql.execute("select id from environments where slug = 'ingest'").fetchone()["id"]
    flight = sql.execute(
        "insert into flights (environment_id, name, path, flight_id) values (%s, 'orders', 'flights/orders',"
        " gen_random_uuid()) returning id",
        (ingest,),
    ).fetchone()["id"]
    flight_run = sql.execute(
        "insert into flight_runs (flight_id, run_number, status) values (%s, 7, 'succeeded') returning id",
        (flight,),
    ).fetchone()["id"]
    run = finished_run(
        sql,
        jobs["Nightly"],
        trigger="schedule",
        landed_scope="sources",
        landed_sources=["shop.orders"],
        other_sources=["crm.accounts"],
        landed_empty=["ingest.main.refunds"],
    )
    sql.execute("insert into run_landings (run_id, flight_run_id) values (%s, %s)", (run, flight_run))

    page = make_viewer(app, browser, "operator").get(f"/main/runs/{run}").text
    assert '<a href="/ingest/flights/orders">orders</a>' in page
    assert f'<a href="/ingest/flights/orders/runs/{flight_run}">#7</a>' in page
    assert "<li><code>shop.orders</code></li>" in page and "downstream" not in page
    assert "<dt>Other Sources</dt>" in page and "<li><code>crm.accounts</code></li>" in page
    assert "<li><code>ingest.main.refunds</code></li>" in page and "landed-list" not in page

    # Agents read the same through the API, and the flight run's tables.
    from tests.test_api import agent, call, make_token

    sql.execute(
        "update flight_runs set wrote = %s, empty = %s where id = %s",
        (["ingest.main.orders", "ingest.main.refunds"], ["ingest.main.refunds"], flight_run),
    )
    client = agent(app, make_token(browser))
    assert call(client, "get_run", run=run).json()["landed"] == {
        "flights": [{"name": "orders", "runs": [7]}],
        "scope": "sources",
        "sources": ["shop.orders"],
        "other_sources": ["crm.accounts"],
        "no_rows": ["ingest.main.refunds"],
    }
    got = call(client, "get_flight_run", flight_run_id=flight_run).json()
    assert got["wrote"] == ["ingest.main.orders", "ingest.main.refunds"] and got["no_rows"] == [
        "ingest.main.refunds"
    ]
    assert "rows=0" in call(client, "get_flights_guide").json()["guide"]

    # Viewers see the same, without links to flight pages they can't open.
    viewer = make_viewer(app, browser)
    page = viewer.get(f"/main/runs/{run}").text
    assert (
        "<li>orders (#7)</li>" in page
        and "<code>shop.orders</code>" in page
        and "/ingest/flights" not in page
    )

    # A long list starts closed, under its count.
    sql.execute("update runs set landed_sources = %s where id = %s", ([f"shop.t{i}" for i in range(12)], run))
    page = viewer.get(f"/main/runs/{run}").text
    assert '<details class="landed-list"><summary>12 sources</summary>' in page


def test_a_viewers_token_reads_only_what_a_viewer_sees(app, admin, sql):
    from jsonschema import Draft202012Validator

    from duckbuild.api import registry
    from tests.test_api import agent, call, make_token

    browser, _ = admin
    jobs = setup(browser, sql)
    ok = finished_run(sql, jobs["Nightly"])
    failed = finished_run(sql, jobs["Nightly"], "failed", error="secret error")
    staging = finished_run(sql, jobs["Staging build"])
    sql.execute(
        "insert into pull_requests (project_id, number, title, url, head_sha, state)"
        " values (1, 7, 'Add orders', 'https://github.com/acme/a/pull/7', 'abc', 'open')"
    )
    pull_request = finished_run(sql, jobs["Nightly"], pr_number=7)
    ci_job = sql.execute("select id from jobs where name = 'PR build'").fetchone()["id"]
    ci = finished_run(sql, ci_job)
    viewer = agent(app, make_token(make_viewer(app, browser), query=True))

    # Every other tool is closed to them, whatever is added later.
    open_to_viewers = {
        *("list_projects", "list_environments", "list_jobs", "list_runs", "get_run"),
        *("list_docs", "get_docs_page"),
    }
    metrics = {t.name for t in registry.REGISTRY.values() if t.scope == "query"}
    assert {r["name"] for r in viewer.get("/api/v1").json()["routes"]} == open_to_viewers | metrics
    for name in set(registry.REGISTRY) - open_to_viewers - metrics:
        # Refused before its arguments are looked at, so what it takes doesn't matter.
        path = {p: "1" for p in ("job_id", "schedule_id", "flight_run_id", "run", "pull_request")}
        route_args = {k: path.get(k, "prod") for k in registry.REGISTRY[name].required if k in path}
        refused = call(viewer, name, **route_args)
        assert refused.status_code == 403, (name, refused.text)

    def checked(name, **args):
        response = call(viewer, name, **args)
        assert response.status_code == 200, response.text
        Draft202012Validator(registry.REGISTRY[name].output_schema).validate(response.json())
        assert "secret" not in response.text and "4111" not in response.text
        return response.json()

    (project,) = checked("list_projects")["projects"]
    assert project == {"name": "Main", "slug": "main", "environments": 1}
    (env,) = checked("list_environments")["environments"]
    assert set(env) == {"name", "slug", "last_built_at", "raw_data_landed_at"} and env["slug"] == "prod"
    (job,) = checked("list_jobs")["jobs"]
    assert job["name"] == "Nightly" and job["last_run"]["number"] == failed
    assert job["last_success"]["number"] == ok
    assert checked("list_jobs", environment="staging")["jobs"] == []

    # Only the runs they can open, with nothing of how they were built.
    listed = checked("list_runs")
    assert [r["number"] for r in listed["runs"]] == [failed, ok] and listed["total"] == 2
    assert not {"git_sha", "trigger", "pull_request"} & set(listed["runs"][0])
    assert checked("list_runs", environment="staging")["runs"] == []
    run = checked("get_run", run=failed)
    assert run["built"] == [{"name": "orders", "type": "model", "status": "success"}]
    assert run["tests"] == {"passed": 0, "warned": 0, "failed": 1}
    assert not {"steps", "error", "git_sha", "git_ref", "triggered_by", "trigger"} & set(run)
    for hidden in (staging, pull_request):
        gone = call(viewer, "get_run", run=hidden)
        assert gone.status_code == 404
        absent = call(viewer, "get_run", run=999).json()["error"]["message"]
        assert gone.json()["error"]["message"].replace(str(hidden), "999") == absent
    assert ci not in [r["number"] for r in listed["runs"]]
