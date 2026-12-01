from duckbuild import gitevents, sealing
from tests.test_environments import ENV
from tests.test_worker import make_env, make_job

OTHER = {"name": "Finance", "slug": "finance", "repo_url": "https://github.com/acme/finance.git"}


def add_project(browser, **overrides) -> None:
    response = browser.post("/admin/projects", data={**OTHER, "dbt_project_dir": ".", **overrides})
    assert response.status_code in (200, 303), response.text


def test_connection_token_is_sealed_rotated_and_shared(admin, sql, keys):
    browser, _ = admin
    connection = sql.execute("select id, token_secret_id from connections").fetchone()
    first = connection["token_secret_id"]
    page = browser.get(f"/admin/connections/{connection['id']}").text
    assert "<code>••••••abcd</code>" in page and "md_secret_token" not in page

    # Blank keeps the token; a new one replaces it and the old secret is deleted.
    data = {"name": "Prod writer", "service_account": "prod_sa"}
    browser.post(f"/admin/connections/{connection['id']}", data=data)
    assert sql.execute("select token_secret_id from connections").fetchone()["token_secret_id"] == first
    browser.post(f"/admin/connections/{connection['id']}", data={**data, "token": "md_rotated_token_wxyz"})
    current = sql.execute("select token_secret_id from connections").fetchone()["token_secret_id"]
    assert current != first
    assert sql.execute("select count(*) as n from secrets where id = %s", (first,)).fetchone()["n"] == 0
    sealed = sql.execute("select sealed from secrets where id = %s", (current,)).fetchone()["sealed"]
    assert sealing.open_sealed(keys.private, bytes(sealed)) == "md_rotated_token_wxyz"


def test_connection_in_use_cannot_be_deleted(admin, sql):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    cid = sql.execute("select id from connections").fetchone()["id"]
    response = browser.post(f"/admin/connections/{cid}/delete", data={"confirm": "Prod writer"})
    assert response.status_code == 422 and "Environments still use this connection" in response.text

    browser.post("/main/prod/delete", data={"confirm": "prod"})
    browser.post(f"/admin/connections/{cid}/delete", data={"confirm": "wrong"})
    assert sql.execute("select count(*) as n from connections").fetchone()["n"] == 1
    browser.post(f"/admin/connections/{cid}/delete", data={"confirm": "Prod writer"})
    assert sql.execute("select count(*) as n from connections").fetchone()["n"] == 0
    assert sql.execute("select count(*) as n from secrets").fetchone()["n"] == 0


def test_project_with_environments_cannot_be_deleted(admin, sql):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    response = browser.post("/admin/projects/main/delete", data={"confirm": "main"})
    assert response.status_code == 422 and "environments first" in response.text
    add_project(browser)
    browser.post("/admin/projects/finance/delete", data={"confirm": "finance"})
    assert [r["slug"] for r in sql.execute("select slug from projects")] == ["main"]


def test_picker_shows_with_several_projects_and_pages_follow_it(admin, sql):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    assert 'class="project-picker ' not in browser.get("/environments").text

    add_project(browser)
    other = ENV | {"slug": "fin", "name": "Finance prod"}
    browser.post("/projects/finance/environments", data=other)

    # The first project by name is Finance, so its environment is what shows until another is picked.
    page = browser.get("/environments").text
    assert 'class="project-picker ' in page and "Finance prod" in page and "Production" not in page

    response = browser.post(
        "/projects/switch", data={"project": "main", "next": "/environments"}, follow_redirects=False
    )
    assert response.status_code == 303 and response.headers["location"] == "/environments"
    page = browser.get("/environments").text
    assert "Production" in page and "Finance prod" not in page
    assert "Finance prod" not in browser.get("/").text

    # Only the lists are valid places to return to.
    away = browser.post(
        "/projects/switch",
        data={"project": "finance", "next": "https://evil.example"},
        follow_redirects=False,
    )
    assert away.headers["location"] == "/"
    # A project that doesn't exist changes nothing.
    browser.post("/projects/switch", data={"project": "nope"})
    assert "Finance prod" in browser.get("/environments").text


def test_a_job_cannot_defer_to_another_projects_environment(admin, sql):
    browser, _ = admin
    add_project(browser)
    browser.post("/projects/finance/environments", data={**ENV, "slug": "fin", "name": "Fin"})
    browser.post("/projects/main/environments", data=ENV)
    fin_env = sql.execute("select id from environments where slug = 'fin'").fetchone()["id"]
    response = browser.post(
        "/main/prod/jobs",
        data={"name": "Nightly", "steps": ["build"], "enabled": "on", "defer_environment_id": str(fin_env)},
    )
    assert response.status_code == 422 and "Defer to an environment in this project." in response.text


def test_merges_and_releases_only_start_the_projects_own_jobs(sql, keys):
    a = make_env(sql, keys, slug="a")
    other = sql.execute(
        "insert into projects (slug, name, repo_url) values ('other', 'Other', 'https://github.com/x/y.git')"
        " returning id"
    ).fetchone()["id"]
    b = make_env(sql, keys, slug="b", project_id=other)
    make_job(sql, a, on_merges_and_releases=True)
    make_job(sql, b, on_merges_and_releases=True)
    project_a = sql.execute("select project_id from environments where id = %s", (a,)).fetchone()[
        "project_id"
    ]

    status, _ = gitevents.push(sql, project_a, {"ref": "refs/heads/main", "after": "abc1234"})
    assert status == "done"
    assert [r["environment_id"] for r in sql.execute("select environment_id from runs")] == [a]


def test_environment_slugs_are_per_project_and_urls_name_the_project(admin, sql):
    browser, _ = admin
    add_project(browser)
    for slug in ("main", "finance"):
        response = browser.post(f"/projects/{slug}/environments", data=ENV, follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == f"/{slug}/prod?reconcile=1"
    assert browser.get("/main/prod").status_code == 200 and browser.get("/finance/prod").status_code == 200
    assert browser.get("/finance/stage").status_code == 404

    again = browser.post("/projects/main/environments", data=ENV)
    assert again.status_code == 422 and "Another environment in this project" in again.text

    # Each project's jobs and pages hang off its own URL.
    browser.post("/finance/prod/jobs", data={"name": "Nightly", "steps": ["build"], "enabled": "on"})
    job = sql.execute("select id from jobs").fetchone()["id"]
    assert '/finance/prod">' in browser.get(f"/jobs/{job}").text


def test_project_slugs_cannot_shadow_the_apps_own_paths(app, admin):
    browser, _ = admin
    for word in ("runs", "admin", "environments"):
        response = browser.post("/admin/projects", data={**OTHER, "slug": word, "dbt_project_dir": "."})
        assert response.status_code == 422 and "own pages, so it can" in response.text
    # Every fixed top-level path of the app is reserved, so a future route can't be shadowed by a project.
    from duckbuild.web.routes_projects import RESERVED_SLUGS

    def paths(routes):
        for route in routes:
            if hasattr(route, "original_router"):  # A router included in the app.
                yield from paths(route.original_router.routes)
            elif hasattr(route, "path"):
                yield route.path

    firsts = {
        path.split("/")[1].split(".")[0] for path in paths(app.client.app.routes) if not path.startswith("/{")
    } - {""}
    assert firsts <= RESERVED_SLUGS, firsts - RESERVED_SLUGS


def test_slug_fields_follow_the_name_on_every_form(admin):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    marker = 'data-slug-from="name"'
    assert marker in browser.get("/admin/projects/new").text
    assert marker in browser.get("/projects/main/environments/new").text
    # A saved project follows too, but only while its slug is still what its name makes (decided in the browser).
    assert marker in browser.get("/admin/projects/main/edit").text
    # An environment's slug is fixed once it's created.
    assert marker not in browser.get("/prod/edit").text


def test_one_project_uses_short_paths_and_a_second_redirects_them_to_the_full_path(admin, sql):
    browser, _ = admin
    created = browser.post("/projects/main/environments", data=ENV, follow_redirects=False)
    assert created.headers["location"] == "/prod?reconcile=1"
    # Short paths work, and every link on the page is short too.
    assert browser.get("/prod").status_code == 200 and browser.get("/prod/edit").status_code == 200
    assert 'href="/prod/edit"' in browser.get("/prod").text
    browser.post("/prod/jobs", data={"name": "Nightly", "steps": ["build"], "enabled": "on"})
    job = sql.execute("select id from jobs").fetchone()["id"]
    assert 'href="/prod">' in browser.get(f"/jobs/{job}").text
    # The full path keeps working, and so do the app's own paths.
    assert browser.get("/main/prod").status_code == 200 and browser.get("/runs").status_code == 200
    assert browser.get("/nope", follow_redirects=False).status_code == 404

    # With a second project, the short paths redirect, keeping the method, query and body.
    add_project(browser)
    moved = browser.get("/prod/edit?x=1", follow_redirects=False)
    assert moved.status_code == 307 and moved.headers["location"] == "/main/prod/edit?x=1"
    assert 'href="/main/prod/edit"' in browser.get("/main/prod").text
    posted = browser.post("/prod/jobs", data={"name": "Second", "steps": ["build"]}, follow_redirects=True)
    assert posted.status_code == 200 and sql.execute("select count(*) as n from jobs").fetchone()["n"] == 2
    # An environment the redirect can't place is still a 404; a signed-out visitor learns nothing.
    assert browser.get("/stage", follow_redirects=False).status_code == 404
    assert (
        (browser.__class__(browser.app, base_url=str(browser.base_url)).get("/prod", follow_redirects=False))
        .headers["location"]
        .startswith("/login")
    )


def test_the_same_slug_in_two_projects_redirects_to_the_picked_one(admin, sql):
    browser, _ = admin
    add_project(browser)
    for slug in ("main", "finance"):
        browser.post(f"/projects/{slug}/environments", data=ENV)
    browser.post("/projects/switch", data={"project": "finance", "next": "/"})
    assert browser.get("/prod", follow_redirects=False).headers["location"] == "/finance/prod"
    browser.post("/projects/switch", data={"project": "main", "next": "/"})
    assert browser.get("/prod", follow_redirects=False).headers["location"] == "/main/prod"


def test_environment_slugs_cannot_be_the_apps_own_paths(admin):
    browser, _ = admin
    response = browser.post("/projects/main/environments", data={**ENV, "slug": "runs"})
    assert response.status_code == 422 and "own pages, so it can" in response.text


def test_runs_jobs_and_environments_are_tabs_of_the_deploy_page(admin):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    for path in ("/jobs", "/runs", "/environments", "/projects/main/environments"):
        page = browser.get(path).text
        assert '<nav class="tabs" aria-label="Deploy">' in page, path
        assert 'href="/runs" title="Deploy" aria-current="page"' in page, path
        assert 'title="Runs"' not in page, path  # Runs is a tab, not its own place in the nav.
    tab = browser.get("/environments").text.split('aria-label="Deploy">')[1].split("</nav>")[0]
    assert 'href="/environments" aria-current="page"' in tab
    assert 'href="/prod"' in browser.get("/environments").text

    # An environment's pages sit under the Deploy page, not Settings.
    for path in ("/prod", "/prod/edit", "/prod/edit/databases", "/prod/edit/alerts"):
        page = browser.get(path).text
        assert 'href="/runs" title="Deploy" aria-current="page"' in page, path
        assert 'aria-label="Settings"' not in page, path

    # A project's settings page counts its environments and links to the tab.
    page = browser.get("/admin/projects/main").text
    assert 'href="/projects/main/environments">1 environment</a>' in page and 'id="environments"' not in page


def test_job_pages_show_the_job_and_its_environment(app, admin, sql):
    from tests.test_runs_web import make_viewer

    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    browser.post("/prod/jobs", data={"name": "Nightly", "steps": ["build"], "enabled": "on"})
    job = sql.execute("select id from jobs").fetchone()["id"]
    trail = browser.get(f"/jobs/{job}").text.split('aria-label="Breadcrumb">')[1].split("</nav>")[0]
    assert '<a href="/prod">Production</a>' in trail and '<span aria-current="page">Nightly</span>' in trail
    assert f'<a href="/jobs/{job}">Nightly</a>' in browser.get(f"/jobs/{job}/edit").text
    assert '<a href="/prod">Production</a>' in browser.get("/prod/jobs/new").text
    # Everyone gets the trail, which starts at the environment it runs in.
    operator = make_viewer(app, browser, "operator")
    for path in (f"/jobs/{job}", f"/jobs/{job}/edit/schedule"):
        page = operator.get(path).text
        assert 'class="breadcrumbs"' in page and '<a href="/prod">Production</a>' in page, path


def test_non_admins_see_environments_but_cannot_change_them(app, admin, sql):
    from tests.test_runs_web import make_viewer

    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    browser.post("/prod/jobs", data={"name": "Nightly", "steps": ["build"], "enabled": "on"})
    job = sql.execute("select id from jobs").fetchone()["id"]

    operator = make_viewer(app, browser, "operator")
    for path in ("/environments", "/prod"):
        assert operator.get(path).status_code == 200, path
    for path in ("/prod/edit", "/prod/edit/alerts", "/projects/main/environments/new"):
        assert operator.get(path).status_code == 403, path
    page = operator.get("/environments").text
    assert "New environment" not in page and "Reconcile" not in page
    for path in ("/", "/jobs", f"/jobs/{job}"):
        assert 'href="/prod"' in operator.get(path).text, path

    # Environment-wide recipients are edited from the job's alerts tab, and only return to a job's alerts page.
    back = f"/jobs/{job}/edit/alerts"
    env_id = sql.execute("select id from environments").fetchone()["id"]
    added = operator.post(
        f"/recipients/environment/{env_id}",
        data={"email": "team@example.com", "back": back},
        follow_redirects=False,
    )
    assert added.headers["location"] == f"{back}#env-alerts"
    assert "team@example.com" in operator.get(back).text
    rid = sql.execute("select id from alert_recipients").fetchone()["id"]
    gone = operator.post(
        f"/recipients/{rid}/delete", data={"back": "https://evil.example"}, follow_redirects=False
    )
    assert gone.status_code == 303 and gone.headers["location"].startswith(
        "/prod/edit/alerts"
    )  # Not the bad URL.


def test_every_trail_is_the_same_breadcrumbs(admin, sql):
    """Trails are the shared breadcrumbs, naming the items above a page; under Jobs they start at Environments."""
    from duckbuild import runs

    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    browser.post("/prod/jobs", data={"name": "Deploy Prod", "steps": ["build"], "enabled": "on"})
    job = sql.execute("select id, environment_id from jobs").fetchone()
    by_job = runs.enqueue_job(sql, job["id"], "schedule")
    on_its_own = runs.enqueue(sql, environment_id=job["environment_id"], steps=[["parse"]], trigger="manual")
    connection = sql.execute("select id from connections").fetchone()["id"]

    def trail(path):
        page = browser.get(path).text
        if 'class="breadcrumbs"' not in page:
            return []
        assert page.count('class="breadcrumbs"') == 1, path
        nav = page.split('<nav class="breadcrumbs" aria-label="Breadcrumb">')[1].split("</nav>")[0]
        return [part.split("<")[0] for part in nav.split('">')[1:] if part.split("<")[0].strip()]

    # Each page's trail is its parent's with one more step.
    assert trail("/prod") == ["Environments", "Production"]
    assert trail("/prod/edit") == ["Environments", "Production", "Edit"]
    assert trail("/prod/jobs/new") == ["Environments", "Production", "New job"]
    assert trail(f"/jobs/{job['id']}") == ["Environments", "Production", "Deploy Prod"]
    assert trail(f"/jobs/{job['id']}/edit") == ["Environments", "Production", "Deploy Prod", "Edit"]
    assert trail(f"/runs/{by_job}") == ["Environments", "Production", "Deploy Prod", f"Run #{by_job}"]
    assert trail(f"/runs/{on_its_own}") == ["Environments", "Production", f"Run #{on_its_own}"]
    assert trail("/projects/main/environments/new") == ["Environments", "New environment"]
    assert trail("/projects/main/environments/reconcile") == ["Environments", "Reconcile with MotherDuck"]
    assert trail("/admin/projects/main/edit") == ["Main", "Edit"]
    # A page with nothing above it has no trail.
    for path in (
        "/admin/projects/main",
        "/admin/projects/new",
        f"/admin/connections/{connection}",
        "/admin/connections/new",
    ):
        assert trail(path) == [], path
