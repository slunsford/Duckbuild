from dataclasses import replace

from tests.test_environments import ENV
from tests.test_projects import add_project
from tests.test_runs_web import make_viewer


def test_command_palette_lists_pages_jobs_environments_and_projects(admin, sql):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    browser.post("/main/prod/jobs", data={"name": "Nightly build", "steps": ["build"], "enabled": "on"})
    add_project(browser)

    page = browser.get("/jobs").text
    assert 'id="palette"' in page and "data-palette-open" in page

    menu = browser.get("/palette").text
    job_id = sql.execute("select id from jobs").fetchone()["id"]
    assert f'href="/jobs/{job_id}"' in menu and "Nightly build" in menu
    assert 'href="/main/prod"' in menu  # Environments, by their full path once there are two projects.
    assert (
        'action="/projects/switch"' in menu and 'value="main"' in menu and 'value="finance"' not in menu
    )  # Not the current one.
    assert 'href="/admin/branding"' in menu and 'href="/admin/updates"' in menu


def test_command_palette_leaves_out_what_a_viewer_cannot_open(app, admin):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    browser.post("/prod/jobs", data={"name": "Nightly build", "steps": ["build"], "enabled": "on"})
    viewer = make_viewer(app, browser)
    menu = viewer.get("/palette").text
    # Viewers have the dashboard, docs and their account: jobs, runs, environments and settings aren't for them.
    assert 'href="/"' in menu and 'href="/docs"' in menu and 'href="/account"' in menu
    assert "Nightly build" not in menu and 'href="/runs"' not in menu and 'href="/prod"' not in menu
    assert "/admin/" not in menu


def test_settings_pages_carry_the_settings_on_them_as_terms(admin):
    browser, _ = admin
    menu = browser.get("/palette").text
    branding = menu.split('href="/admin/branding"')[1].split(">")[0]
    assert "icon" in branding and "opengraph" in branding and "accent" in branding


def test_the_theme_is_kept_in_a_cookie_and_offered_in_the_menu(admin):
    browser, _ = admin
    assert 'data-theme="system"' in browser.get("/").text
    browser.cookies.set("duckbuild_theme", "dark")
    page = browser.get("/").text
    assert 'data-theme="dark"' in page and "<span>Dark Theme</span>" in page and "fa-moon" in page
    browser.cookies.set("duckbuild_theme", "sepia")
    assert 'data-theme="system"' in browser.get("/").text

    # All three, since the page leaves out whichever is in use.
    menu = browser.get("/palette").text
    assert all(f'data-set-theme="{name}"' in menu for name in ("system", "light", "dark"))


def test_admins_get_actions_for_the_project_showing(app, admin):
    browser, _ = admin
    menu = browser.get("/palette").text
    # No environment yet: nothing to make a job in or reconcile.
    assert 'href="/projects/main/environments/new"' in menu and 'href="/admin/connections/new"' in menu
    assert 'href="/jobs/new"' not in menu and "/environments/reconcile" not in menu

    browser.post("/projects/main/environments", data=ENV)
    menu = browser.get("/palette").text
    assert 'href="/jobs/new"' in menu and 'href="/projects/main/environments/reconcile"' in menu

    assert (
        'href="/admin/users#invite"' in menu and 'href="/admin/service-accounts#new-service-account"' in menu
    )
    assert 'href="/account#new-api-token"' in menu

    # Anyone can make a token; the rest are for admins.
    viewer = make_viewer(app, browser)
    menu = viewer.get("/palette").text
    assert 'href="/account#new-api-token"' in menu and "New Job" not in menu and "#invite" not in menu


def test_operators_can_run_a_job_from_the_menu(app, admin, sql):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    browser.post("/prod/jobs", data={"name": "Nightly build", "steps": ["build"], "enabled": "on"})
    job_id = sql.execute("select id from jobs").fetchone()["id"]
    assert f'action="/jobs/{job_id}/run"' in browser.get("/palette").text
    assert f'action="/jobs/{job_id}/run"' not in make_viewer(app, browser).get("/palette").text


def test_admins_can_check_for_updates_from_the_menu(app, admin, sql):
    browser, _ = admin
    assert 'action="/admin/updates/check-all"' in browser.get("/palette").text
    assert 'action="/admin/updates/check-all"' not in make_viewer(app, browser).get("/palette").text
    response = browser.post("/admin/updates/check-all", follow_redirects=False)
    assert response.headers["location"] == "/admin/updates"
    i = sql.execute("select update_check_requested_at, dbt_check_requested_at from instance").fetchone()
    assert i["update_check_requested_at"] is not None and i["dbt_check_requested_at"] is not None


def test_only_the_dev_server_offers_the_other_platforms_keyboard_hints(app, admin):
    browser, _ = admin
    assert "data-set-hints" not in browser.get("/palette").text
    state = app.client.app.state
    state.settings = replace(state.settings, dev=True)
    menu = browser.get("/palette").text
    assert 'data-set-hints="mac"' in menu and 'data-set-hints="windows"' in menu


def test_admins_see_the_app_as_a_lower_role(app, admin):
    browser, _ = admin
    operator = make_viewer(app, browser, "operator")
    assert 'data-view-as="viewer"' in browser.get("/palette").text
    page = browser.get("/account").text
    assert "Viewing as" not in page and "data-view-as" not in page
    browser.cookies.set("duckbuild_view_as", "viewer")
    page = browser.get("/account").text
    assert "Viewing as Viewer" in page and 'data-view-as="admin"' in page and "Back to Admin" in page
    assert browser.get("/admin/users").status_code == 403 and browser.get("/runs").status_code == 403
    menu = browser.get("/palette").text
    assert 'data-view-as="admin"' in menu and 'data-view-as="operator"' in menu
    assert 'data-view-as="viewer"' not in menu and "/admin/" not in menu

    browser.cookies.set("duckbuild_view_as", "operator")
    assert browser.get("/admin/users").status_code == 403 and browser.get("/runs").status_code == 200
    browser.cookies.set("duckbuild_view_as", "admin")
    assert browser.get("/admin/users").status_code == 200

    # Only admins, but for the dev server.
    operator.cookies.set("duckbuild_view_as", "viewer")
    assert operator.get("/runs").status_code == 200
    assert "data-view-as" not in operator.get("/palette").text
    state = app.client.app.state
    state.settings = replace(state.settings, dev=True)
    assert operator.get("/runs").status_code == 403
    # Never a higher role than their own.
    operator.cookies.set("duckbuild_view_as", "admin")
    assert operator.get("/admin/users").status_code == 403 and operator.get("/runs").status_code == 200
    assert 'data-view-as="admin"' not in operator.get("/palette").text
