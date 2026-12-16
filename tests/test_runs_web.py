import re

from duckbuild import job_types, runs, steps
from tests.authenticator import Authenticator
from tests.conftest import ORIGIN
from tests.test_environments import ENV
from tests.test_worker import make_env, make_job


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
    browser.post("/projects/main/environments", data=ENV)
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
    assert steps.lines(job["steps"]) == ["seed", "build --select tag:daily +orders"]
    assert "Nightly" in browser.get("/main/prod").text

    response = browser.post(f"/jobs/{job['id']}/run", follow_redirects=False)
    run_path = response.headers["location"]
    run = sql.execute("select id, status::text as status, trigger from runs").fetchone()
    assert run_path == f"/main/runs/{run['id']}" and run["trigger"] == "manual"
    run_steps = sql.execute("select args from run_steps where run_id = %s order by position", (run["id"],))
    assert [s["args"] for s in run_steps] == [["seed"], ["build", "--select", "tag:daily", "+orders"]]

    page = browser.get(run_path).text
    assert "Queued" in page and 'id="log-poller"' in page

    sql.execute("insert into run_logs (run_id, seq, line) values (%s, 1, 'hello <b>')", (run["id"],))
    update = browser.get(f"{run_path}/log?after=0", headers={"HX-Request": "true"})
    assert "hello &lt;b&gt;" in update.text and "after=1" in update.text
    # No results yet: the page keeps a place for the panel, and the poll doesn't send one.
    assert '<div id="results" hidden>' in page and 'id="results"' not in update.text

    # A result comes in mid-run: the next poll sends the panel, then not again until another arrives.
    sql.execute(
        "insert into run_nodes (run_id, step, unique_id, resource_type, status, execution_time)"
        " values (%s, 2, 'model.shop.orders', 'model', 'success', 1.2)",
        (run["id"],),
    )
    update = browser.get(f"{run_path}/log?after=1&results_seen=0", headers={"HX-Request": "true"}).text
    assert 'id="results" hx-swap-oob="morph"' in update and "orders" in update and "results_seen=1" in update
    update = browser.get(f"{run_path}/log?after=1&results_seen=1", headers={"HX-Request": "true"}).text
    assert 'id="results"' not in update and "results_seen=1" in update

    browser.post(f"{run_path}/cancel")
    assert sql.execute("select status::text as s from runs").fetchone()["s"] == "cancelled"
    assert {s["status"] for s in sql.execute("select status::text as status from run_steps")} == {"cancelled"}
    finished = browser.get(f"{run_path}/log?after=1", headers={"HX-Request": "true"})
    assert finished.headers.get("HX-Refresh") == "true"
    assert "Cancelled" in browser.get("/runs").text


def test_a_job_named_for_its_type_needs_no_label():
    def named(name):
        return job_types.named_for_type({"name": name, "on_pull_request": True})

    assert named("CI Job") and named("ci") and named("build_ci")
    assert not named("Pricing")
    assert not job_types.named_for_type({"name": "Nightly"})


def test_job_validation(admin, sql):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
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
    browser.post("/projects/main/environments", data=ENV)
    browser.post("/main/prod/jobs", data={"name": "Nightly", "steps": ["build"], "enabled": "on"})
    job_id = sql.execute("select id from jobs").fetchone()["id"]

    assert make_viewer(app, browser).post(f"/jobs/{job_id}/run").status_code == 403
    operator = make_viewer(app, browser, "operator")
    assert operator.post(f"/jobs/{job_id}/run", follow_redirects=False).status_code == 303
    assert operator.get(f"/jobs/{job_id}/settings").status_code == 403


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


def test_run_lists_show_how_a_run_started_as_an_icon(admin, sql):
    from duckbuild import runs
    from tests.test_environments import ENV

    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    browser.post("/prod/jobs", data={"name": "Deploy Prod", "steps": ["build"], "enabled": "on"})
    job = sql.execute("select id from jobs").fetchone()["id"]
    browser.post(f"/jobs/{job}/run")
    scheduled = runs.enqueue_job(sql, job, "schedule")
    sql.execute("update runs set status = 'success', finished_at = now()")
    for path in ("/runs", f"/jobs/{job}", "/"):
        page = browser.get(path).text
        assert 'title="Started manually by Ada"' in page and 'title="Scheduled"' in page, path
        assert "· manual" not in page and "· schedule" not in page and ">manual<" not in page, path
    assert 'page-subtitle">Scheduled<' in browser.get(f"/main/runs/{scheduled}").text


def test_a_merge_or_release_run_says_which(admin, sql):
    from duckbuild import runs
    from tests.test_environments import ENV

    browser, _ = admin
    # Production follows the latest release; Staging follows the branch main.
    browser.post("/projects/main/environments", data=ENV)
    browser.post(
        "/projects/main/environments",
        data={
            **ENV,
            "slug": "staging",
            "name": "Staging",
            "ref_kind": "branch",
            "ref_name": "main",
            "dbt_target": "staging",
        },
    )
    for slug in ("prod", "staging"):
        browser.post(
            f"/{slug}/jobs",
            data={"name": "Build", "steps": ["build"], "enabled": "on", "on_merges_and_releases": "on"},
        )
    jobs = {
        r["slug"]: r["id"]
        for r in sql.execute("select j.id, e.slug from jobs j join environments e on e.id = j.environment_id")
    }
    release = runs.enqueue_job(sql, jobs["prod"], "git")
    sql.execute("update runs set git_ref = 'v1.4.0' where id = %s", (release,))
    merge = runs.enqueue_job(sql, jobs["staging"], "git")

    assert 'page-subtitle">Started by release v1.4.0<' in browser.get(f"/main/runs/{release}").text
    assert 'page-subtitle">Started by a merge to main<' in browser.get(f"/main/runs/{merge}").text
    listed = browser.get("/runs").text
    assert 'title="Started by a merge to main"><i class="fa-solid fa-code-merge"' in listed
    assert 'title="Started by release v1.4.0"><i class="fa-solid fa-tag"' in listed


def test_the_runs_list_filters_by_words_and_status(admin, sql, keys):
    browser, _ = admin
    env = make_env(sql, keys)
    nightly = make_job(sql, env, name="Nightly")
    hourly = make_job(sql, env, name="Hourly")
    first = runs.enqueue_job(sql, nightly, "manual")
    second = runs.enqueue_job(sql, hourly, "manual")
    sql.execute("update runs set status = 'failed', git_sha = 'abc1234def' where id = %s", (second,))

    def listed(query):
        page = browser.get(f"/runs?{query}").text
        return {int(n) for n in re.findall(r'<a href="/main/runs/(\d+)">#', page)}

    assert listed("") == {first, second}
    assert listed("q=night") == {first}
    assert listed(f"q=%23{second}") == {second}
    assert listed("q=abc123") == {second}
    assert listed("q=prod+hourly") == {second}
    assert listed("q=prod+weekly") == set()
    assert listed("status=failed") == {second}
    assert listed("status=failed&q=nightly") == set()
    # An unknown status is no filter.
    assert listed("status=nope") == {first, second}
    page = browser.get("/runs?q=night&status=failed").text
    assert "No runs match." in page and 'value="night"' in page and '<option value="failed" selected>' in page


def test_run_lists_read_themselves_again_while_open(admin, sql):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    browser.post("/main/prod/jobs", data={"name": "Nightly", "steps": ["build"], "enabled": "on"})
    job = sql.execute("select id from jobs").fetchone()["id"]

    def poll(path, region):
        """The region's interval and the address it reads, or None when it doesn't poll."""
        page = browser.get(path).text
        match = re.search(rf'id="{region}" hx-get="([^"]*)" hx-trigger="every (\d+s) ', page)
        return match and (match.group(2), match.group(1).replace("&amp;", "&"))

    # Nothing going: every page still reads itself, slowly, so a run that starts later turns up.
    assert poll("/", "dashboard-live") == ("15s", "/")
    assert poll("/runs?q=nightly", "runs-results") == ("15s", "/runs?q=nightly")
    assert poll(f"/jobs/{job}", "job-activity") == ("15s", f"/jobs/{job}")
    assert poll("/main/prod", "environment-activity") == ("15s", "/prod")
    assert poll("/main/prod", "jobs") == ("15s", "/prod")

    # A run going: faster, until it ends.
    browser.post(f"/jobs/{job}/run")
    assert poll("/", "dashboard-live")[0] == "5s"
    assert poll("/runs", "runs-results")[0] == "5s"
    assert poll(f"/jobs/{job}", "job-activity")[0] == "5s"
    assert poll("/main/prod", "environment-activity")[0] == "5s"
    assert poll("/main/prod", "jobs")[0] == "5s"

    # The filter wins over a poll in flight, and a hidden tab doesn't poll but reads at once on coming back.
    page = browser.get("/runs").text
    assert 'hx-sync="closest main:replace"' in page and 'hx-sync="closest main:abort"' in page
    assert "[document.visibilityState == 'visible']" in page and "visibilitychange" in page
