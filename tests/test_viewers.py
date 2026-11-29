"""Viewers are for the data going into BI: the health and freshness of the environments marked for them."""

from duck_wrangler import runs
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
    assert 'name="for_viewers" checked' in browser.get("/prod/edit").text


def test_viewers_see_the_health_of_marked_environments_only(app, admin, sql):
    browser, _ = admin
    jobs = setup(browser, sql)
    ok = finished_run(sql, jobs["Nightly"])
    failed = finished_run(sql, jobs["Nightly"], "failed")
    finished_run(sql, jobs["Staging build"])
    viewer = make_viewer(app, browser)

    page = viewer.get("/").text
    assert "Production" in page and "Data last built" in page and "Nightly" in page
    assert f'href="/runs/{failed}"' in page and f'href="/runs/{ok}"' in page
    # Staging isn't marked, and a CI job builds nothing BI reads.
    assert "Staging" not in page and "PR build" not in page
    # No way into how it's built.
    assert 'href="/jobs' not in page and "Recent runs" not in page

    # Operators still get the full dashboard.
    assert "Recent runs" in make_viewer(app, browser, "operator").get("/").text


def test_a_viewer_sees_a_run_as_a_summary(app, admin, sql):
    browser, _ = admin
    jobs = setup(browser, sql)
    run = finished_run(sql, jobs["Nightly"], "failed")
    viewer = make_viewer(app, browser)

    page = viewer.get(f"/runs/{run}").text
    assert "Nightly" in page and "<code>orders</code>" in page and "1 failed" in page
    # Never the log, the messages or the SQL.
    assert "a log line" not in page and "4111" not in page and "secret" not in page and "run-log" not in page
    assert viewer.get(f"/runs/{run}/log").status_code == 403

    staging = finished_run(sql, jobs["Staging build"])
    sql.execute(
        "insert into pull_requests (project_id, number, title, url, head_sha, state)"
        " values (1, 7, 'Add orders', 'https://github.com/acme/a/pull/7', 'abc', 'open')"
    )
    pull_request = finished_run(sql, jobs["Nightly"], pr_number=7)
    assert viewer.get(f"/runs/{staging}").status_code == 404
    assert viewer.get(f"/runs/{pull_request}").status_code == 404
    # Operators see the run in full.
    assert "a log line" in make_viewer(app, browser, "operator").get(f"/runs/{run}").text


def test_viewers_have_no_jobs_runs_or_environments(app, admin, sql):
    browser, _ = admin
    jobs = setup(browser, sql)
    viewer = make_viewer(app, browser)
    for path in ("/jobs", "/runs", "/environments", "/prod", f"/jobs/{jobs['Nightly']}"):
        assert viewer.get(path).status_code == 403, path
    assert 'href="/jobs"' not in viewer.get("/account").text
