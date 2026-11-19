from duck_wrangler import runs
from tests.test_environments import ENV
from tests.test_runs_web import make_viewer


def test_dashboard_setup_checklist_and_overview(app, admin, sql):
    browser, _ = admin
    page = browser.get("/").text
    # The admin fixture added a project and a connection with a token; the first environment is next.
    assert "Finish setting up" in page and 'href="/environments/new"' in page

    browser.post("/admin/projects/main/environments", data=ENV)
    browser.post("/main/prod/jobs", data={"name": "Nightly", "steps": ["build"], "enabled": "on"})
    job_id = sql.execute("select id from jobs").fetchone()["id"]
    browser.post(f"/jobs/{job_id}/schedules", data={"every": "daily", "at": "06:00", "timezone": "UTC"})
    run_id = runs.enqueue_job(sql, job_id, "manual")
    sql.execute("update jobs set alert_state = 'failing', failing_since_run_id = %s", (run_id,))

    page = " ".join(browser.get("/").text.split())
    # Email is the only step left, so the checklist stays until it's done.
    assert "Finish setting up" in page and 'href="/admin/email"' in page
    assert f'href="/runs/{run_id}">Nightly</a>' in page  # queued, under Now
    assert 'Failing</span> <a href="/jobs/' in page and f"run #{run_id}" in page
    assert "Coming up" in page and "06:00 UTC" in page

    viewer = make_viewer(app, browser)
    assert "Finish setting up" not in viewer.get("/").text


def test_jobs_page_lists_every_environment(app, admin, sql):
    browser, _ = admin
    browser.post("/admin/projects/main/environments", data=ENV)
    browser.post(
        "/admin/projects/main/environments",
        data={**ENV, "name": "Staging", "slug": "staging", "dbt_target": "staging"},
    )
    browser.post("/main/prod/jobs", data={"name": "Nightly", "steps": ["build"], "enabled": "on"})
    browser.post("/main/staging/jobs", data={"name": "Hourly", "steps": ["seed", "build"], "enabled": "on"})

    page = browser.get("/jobs").text
    assert "Nightly" in page and "Hourly" in page and "+ 1 more" not in page
    filtered = browser.get("/jobs?environment=staging").text
    assert "Hourly" in filtered and "Nightly" not in filtered

    new = browser.get("/jobs/new?environment=staging", follow_redirects=False)
    assert new.headers["location"] == "/staging/jobs/new"


def test_settings_area_is_for_admins(app, admin):
    browser, _ = admin
    assert browser.get("/admin", follow_redirects=False).headers["location"] == "/admin/projects"
    for path in (
        "/admin/projects",
        "/admin/connections",
        "/admin/users",
        "/admin/email",
        "/admin/branding",
        "/admin/audit",
    ):
        page = browser.get(path).text
        assert (
            '<nav class="tabs" aria-label="Settings">' in page
            and f'href="{path}" aria-current="page"' in page
        )
    assert (
        'href="/admin/projects" title="Settings" aria-current="page"><i class="fa-solid fa-gear" aria-hidden="true"></i><span>Settings</span>'
        in " ".join(browser.get("/admin/users").text.split())
    )
    viewer = make_viewer(app, browser)
    assert ">Settings<" not in viewer.get("/").text
    assert viewer.get("/admin/users").status_code == 403
