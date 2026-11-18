import re

from tests.authenticator import Authenticator
from tests.conftest import ORIGIN
from tests.test_environments import ENV


def make_viewer(app, admin_browser, role="viewer"):
    page = admin_browser.post("/admin/users/invite", data={"email": f"{role}@example.com", "role": role})
    match = re.search(r'value="http://testserver(/invite/[^"]+)"', page.text)
    assert match, page.text
    path = match.group(1)
    browser = app.browser()
    app.register(browser, f"{path}/options", {"display_name": role.title()}, Authenticator(ORIGIN))
    return browser


def test_jobs_and_runs_ui(app, admin, sql):
    browser, _ = admin
    browser.post("/admin/projects/main/environments", data=ENV)
    response = browser.post(
        "/main/prod/jobs",
        data={
            "name": "Nightly",
            "steps": ["dbt seed", "", "build  --select 'tag:daily' +orders"],
            "enabled": "on",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    job = sql.execute("select id, steps from jobs").fetchone()
    # Blank rows are dropped, a leading `dbt` is optional, and spacing and quoting are normalized.
    assert job["steps"] == ["seed", "build --select tag:daily +orders"]
    assert "Nightly" in browser.get("/main/prod").text

    response = browser.post(f"/jobs/{job['id']}/run", follow_redirects=False)
    run_path = response.headers["location"]
    run = sql.execute("select id, status::text as status, trigger from runs").fetchone()
    assert run_path == f"/runs/{run['id']}" and run["trigger"] == "manual"
    run_steps = sql.execute("select args from run_steps where run_id = %s order by position", (run["id"],))
    assert [s["args"] for s in run_steps] == [["seed"], ["build", "--select", "tag:daily", "+orders"]]

    page = browser.get(run_path).text
    assert "Queued" in page and 'id="log-poller"' in page

    sql.execute("insert into run_logs (run_id, seq, line) values (%s, 1, 'hello <b>')", (run["id"],))
    update = browser.get(f"{run_path}/log?after=0", headers={"HX-Request": "true"})
    assert "hello &lt;b&gt;" in update.text and "after=1" in update.text

    browser.post(f"{run_path}/cancel")
    assert sql.execute("select status::text as s from runs").fetchone()["s"] == "cancelled"
    assert {s["status"] for s in sql.execute("select status::text as status from run_steps")} == {"cancelled"}
    finished = browser.get(f"{run_path}/log?after=1", headers={"HX-Request": "true"})
    assert finished.headers.get("HX-Refresh") == "true"
    assert "Cancelled" in browser.get("/runs").text


def test_job_validation(admin, sql):
    browser, _ = admin
    browser.post("/admin/projects/main/environments", data=ENV)
    response = browser.post(
        "/main/prod/jobs",
        data={
            "name": "x",
            "steps": ["build", "build --target dev", "system update", "run --select 'unclosed"],
        },
    )
    assert response.status_code == 422
    assert "Remove --target: The environment sets the target." in response.text
    assert "dbt system can&#39;t run in a job" in response.text
    assert "Couldn&#39;t read this step" in response.text
    assert sql.execute("select count(*) as n from jobs").fetchone()["n"] == 0
    assert browser.post("/main/prod/jobs", data={"name": "x", "steps": [""]}).status_code == 422


def test_viewers_cannot_run_jobs_but_operators_can(app, admin, sql):
    browser, _ = admin
    browser.post("/admin/projects/main/environments", data=ENV)
    browser.post("/main/prod/jobs", data={"name": "Nightly", "steps": ["build"], "enabled": "on"})
    job_id = sql.execute("select id from jobs").fetchone()["id"]

    assert make_viewer(app, browser).post(f"/jobs/{job_id}/run").status_code == 403
    operator = make_viewer(app, browser, "operator")
    assert operator.post(f"/jobs/{job_id}/run", follow_redirects=False).status_code == 303
    assert operator.get(f"/jobs/{job_id}/edit").status_code == 403


def test_project_settings(admin, sql):
    browser, _ = admin
    bad = {"name": "Analytics", "slug": "analytics", "repo_url": "https://github.com/acme/analytics.git"}
    assert browser.post("/admin/projects", data={**bad, "dbt_project_dir": "../etc"}).status_code == 422
    browser.post("/admin/projects", data={**bad, "dbt_project_dir": "transform/"})
    assert sql.execute(
        "select repo_url, dbt_project_dir from projects where slug = 'analytics'"
    ).fetchone() == {"repo_url": "https://github.com/acme/analytics.git", "dbt_project_dir": "transform"}
    assert (
        browser.post("/admin/projects", data={**bad, "dbt_project_dir": "."}).status_code == 422
    )  # Slug taken.
    assert browser.get("/admin/repository", follow_redirects=False).headers["location"] == "/admin/projects"
