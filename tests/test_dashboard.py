from duckbuild import runs
from tests.test_environments import ENV
from tests.test_runs_web import make_viewer


def test_dashboard_setup_checklist_and_overview(app, admin, sql):
    browser, _ = admin
    page = browser.get("/").text
    # The admin fixture added a project and a connection with a token; the first environment is next.
    assert "Setup Checklist" in page and 'href="/environments/new"' in page

    browser.post("/projects/main/environments", data=ENV)
    browser.post("/main/prod/jobs", data={"name": "Nightly", "steps": ["build"], "enabled": "on"})
    job_id = sql.execute("select id from jobs").fetchone()["id"]
    browser.post(f"/jobs/{job_id}/schedules", data={"every": "daily", "at": "06:00", "timezone": "UTC"})
    browser.post(f"/jobs/{job_id}/schedules", data={"every": "daily", "at": "06:30", "timezone": "UTC"})
    sql.execute(
        "update job_schedules set next_run_at = date_trunc('day', now(), 'UTC') + interval '1 day 6 hours'"
    )
    sql.execute(
        "update job_schedules set next_run_at = next_run_at + interval '30 minutes' where cron like '30 %'"
    )
    run_id = runs.enqueue_job(sql, job_id, "manual")
    sql.execute("update jobs set alert_state = 'failing', failing_since_run_id = %s", (run_id,))

    page = " ".join(browser.get("/").text.split())
    # Email is the only step left, so the checklist stays until it's done.
    assert "Setup Checklist" in page and 'href="/admin/email"' in page
    assert f'href="/main/runs/{run_id}">Nightly</a>' in page  # queued, under Now
    assert 'Failing</span> <a href="/jobs/' in page and f"run #{run_id}" in page
    assert "Upcoming Runs" in page and "06:00 UTC" in page
    assert "06:30 UTC" not in page  # Only the job's next run, not one for each schedule.

    viewer = make_viewer(app, browser)
    assert "Setup Checklist" not in viewer.get("/").text


def test_jobs_page_lists_every_environment(app, admin, sql):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    browser.post(
        "/projects/main/environments",
        data={**ENV, "name": "Staging", "slug": "staging", "dbt_target": "staging"},
    )
    browser.post("/main/prod/jobs", data={"name": "Nightly", "steps": ["build"], "enabled": "on"})
    browser.post("/main/staging/jobs", data={"name": "Hourly", "steps": ["seed", "build"], "enabled": "on"})

    page = browser.get("/jobs").text
    assert "Nightly" in page and "Hourly" in page and "+ 1 more" not in page
    # Production's jobs first, though another environment's name sorts before it.
    sql.execute("update environments set production = (slug = 'staging')")
    page = browser.get("/jobs").text
    assert page.index("Hourly") < page.index("Nightly")
    filtered = browser.get("/jobs?environment=staging").text
    assert "Hourly" in filtered and "Nightly" not in filtered

    new = browser.get("/jobs/new?environment=staging", follow_redirects=False)
    assert new.headers["location"] == "/staging/jobs/new"


def test_settings_area_is_for_admins(app, admin):
    browser, _ = admin
    assert browser.get("/admin", follow_redirects=False).headers["location"] == "/admin/projects"
    for path, label in (
        ("/admin/projects", "Projects"),
        ("/admin/connections", "Connections"),
        ("/admin/users", "People"),
        ("/admin/service-accounts", "Service Accounts"),
        ("/admin/email", "Email"),
        ("/admin/branding", "Branding"),
        ("/admin/audit", "Audit Log"),
    ):
        page = browser.get(path).text
        # Settings take over the sidebar with their sections, the current one marked and heading the page.
        nav = page[
            page.index('class="section-nav"') : page.index("</nav>", page.index('class="section-nav"'))
        ]
        assert f'href="{path}" aria-current="page"' in nav and nav.count("<li>") == 10
        assert 'class="has-sidebar has-section"' in page and "data-drawer-toggle" in page
        assert f"<h1>{label}</h1>" in page and 'class="tabs"' not in page
    # A section's inner pages are marked under it, with their own heading.
    page = browser.get("/admin/connections/new").text
    assert 'href="/admin/connections" aria-current="page"' in page and "<h1>New Connection</h1>" in page
    assert (
        'href="/admin/projects" title="Settings" aria-current="page" data-drawer-toggle aria-controls="section-nav"><i class="fa-solid fa-gear" aria-hidden="true"></i><span>Settings</span><i class="fa-solid fa-caret-up drawer-caret"'
        in " ".join(browser.get("/admin/users").text.split())
    )
    # On a phone or a tablet, coming to Settings or the docs from another page's icon opens their links.
    assert " ".join(browser.get("/").text.split()).count("data-drawer-arrive") == 4
    page = " ".join(browser.get("/admin/users").text.split())
    assert (
        page.count("data-drawer-arrive") == 2 and 'aria-controls="section-nav" data-drawer-arrive' not in page
    )
    # The sections' links are pinned (with an Unpin button) until they're folded away, which a cookie keeps.
    page = browser.get("/admin/users").text
    assert "section-folded" not in page and 'data-section-pin aria-label="Unpin"' in page
    browser.cookies.set("duckbuild_section", "0")
    page = browser.get("/admin/users").text
    assert "section-folded" in page and 'data-section-pin aria-label="Pin"' in page
    browser.cookies.delete("duckbuild_section")
    # Elsewhere, admins' pages carry Settings' links for its icon to show, none of them current.
    page = browser.get("/runs").text
    assert 'data-peek="settings-peek"' in page and 'id="settings-peek"' in page
    assert 'id="settings-peek"' not in browser.get("/admin/users").text
    viewer = make_viewer(app, browser)
    assert ">Settings<" not in viewer.get("/").text and "settings-peek" not in viewer.get("/").text
    assert viewer.get("/admin/users").status_code == 403


def test_setup_checklist_asks_for_the_github_app_for_a_github_repo(app, admin, sql):
    browser, _ = admin
    # The fixture's repository isn't on GitHub, so the app isn't a step.
    assert "Set Up the GitHub App" not in browser.get("/").text

    sql.execute("update projects set repo_url = 'https://github.com/acme/analytics.git'")
    assert '<a href="/admin/github">Set Up the GitHub App</a>' in browser.get("/").text

    secret = sql.execute(
        "insert into secrets (purpose, sealed, hint) values ('x', 'x', 'x') returning id"
    ).fetchone()["id"]
    sql.execute(
        "update instance set github_app_id = '1', github_key_secret_id = %s, github_webhook_secret_id = %s",
        (secret, secret),
    )
    page = browser.get("/").text
    assert '<li class="is-done">Set Up the GitHub App</li>' in page


def test_setup_checklist_reopens_for_a_failed_check(app, admin, sql):
    browser, _ = admin
    sql.execute(
        "update connections set check_requested_at = null, checked_at = now(),"
        " check_error = 'MotherDuck refused the token.'"
    )
    c = sql.execute("select id from connections where name = 'Prod writer'").fetchone()["id"]
    assert f'<a href="/admin/connections/{c}">Fix Prod writer&#39;s Token</a>' in browser.get("/").text

    sql.execute("update connections set check_error = null")
    sql.execute("update projects set repo_url = 'https://github.com/acme/analytics.git'")
    secret = sql.execute(
        "insert into secrets (purpose, sealed, hint) values ('x', 'x', 'x') returning id"
    ).fetchone()["id"]
    sql.execute(
        "update instance set github_app_id = '1', github_key_secret_id = %s, github_webhook_secret_id = %s,"
        " github_checked_at = now(), github_check = %s",
        (secret, secret, '[{"name": "App", "ok": false, "detail": "No."}]'),
    )
    page = browser.get("/").text
    assert '<a href="/admin/github">Fix the GitHub App</a>' in page
    assert "Fix Prod writer" not in page


def test_dashboard_leaves_flights_to_failing_and_their_environment(app, admin, sql):
    import uuid

    from tests.test_flights import FLIGHTS

    browser, _ = admin
    browser.post(
        "/admin/connections", data={"name": "Flights", "username": "ingest_sa", "token": "md_flights_token_1"}
    )
    browser.post("/projects/main/environments", data=FLIGHTS)
    env = sql.execute("select id from environments where slug = 'ingest'").fetchone()["id"]
    sql.execute(
        "insert into flights (environment_id, name, path, flight_id) values (%s, 'orders', 'flights/orders', %s)",
        (env, str(uuid.uuid4())),
    )
    page = browser.get("/").text
    assert "<h2>Flights</h2>" not in page and ">orders<" not in page


def test_setup_checklist_stays_folded_until_a_new_step_is_left(app, admin, sql):
    import re

    browser, _ = admin
    page = browser.get("/").text
    assert re.search(r'<details class="panel setup-checklist" data-key="[0-9a-f.]+" open>', page)
    key = re.search(r'data-key="([0-9a-f.]+)"', page)[1]
    browser.cookies.set("duckbuild_setup", key)
    assert re.search(r'setup-checklist" data-key="[0-9a-f.]+" >', browser.get("/").text)  # Folded.
    browser.post("/projects/main/environments", data=ENV)  # One fewer left: still folded.
    assert re.search(r'setup-checklist" data-key="[0-9a-f.]+" >', browser.get("/").text)
    sql.execute(
        "update connections set check_requested_at = null, check_error = 'MotherDuck refused the token.'"
    )
    assert re.search(
        r'setup-checklist" data-key="[0-9a-f.]+" open>', browser.get("/").text
    )  # A new step opens it.


def test_failing_lists_an_environment_its_schedules_left_stale(app, admin, sql):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    browser.post("/main/prod/jobs", data={"name": "Nightly", "steps": ["build"], "enabled": "on"})
    job_id = sql.execute("select id from jobs").fetchone()["id"]
    browser.post(f"/jobs/{job_id}/schedules", data={"every": "daily", "at": "06:00", "timezone": "UTC"})
    assert "Stale" not in browser.get("/").text  # A new schedule has its first runs to get going.

    sql.execute("update job_schedules set created_at = now() - interval '3 days'")
    page = " ".join(browser.get("/").text.split())
    assert '<a href="/prod">Production</a> <span class="feed-meta">Never built</span>' in page

    run_id = runs.enqueue_job(sql, job_id, "manual")
    sql.execute(
        "update runs set status = 'success', finished_at = now() - interval '30 hours' where id = %s",
        (run_id,),
    )
    sql.execute("update run_steps set status = 'success' where run_id = %s", (run_id,))
    assert "Stale" not in browser.get("/").text  # Within twice a day.
    sql.execute("update runs set finished_at = now() - interval '50 hours'")
    assert "Last built" in browser.get("/").text

    # Pausing the job doesn't hide it: with every schedule paused, the paused ones set the pace.
    sql.execute("update jobs set schedules_paused = true")
    assert "Stale" in browser.get("/").text
    # A weekly schedule running beside it sets a slower pace, and the paused daily one no longer counts.
    browser.post(
        f"/jobs/{job_id}/schedules", data={"every": "weekly", "at": "06:00", "timezone": "UTC", "days": "1"}
    )
    sql.execute("update jobs set schedules_paused = false")
    sql.execute("update job_schedules set enabled = false where cron like '% * * *'")
    assert "Stale" not in browser.get("/").text
