"""Validate buttons: a connection's token and the GitHub App, checked by the worker."""

from duckbuild import checks
from duckbuild.worker import checks as check_work
from duckbuild.worker.errors import RunError
from tests.test_ci import FakeGitHub, github_setup, hub, pem  # noqa: F401  (fixtures)

ALL_PERMISSIONS = dict(checks.GITHUB_PERMISSIONS)


def connection(sql, name="Prod writer"):
    return sql.execute("select * from connections where name = %s", (name,)).fetchone()


def test_saving_a_token_asks_for_a_check_and_the_worker_answers(admin, worker, sql):
    browser, _ = admin
    c = connection(sql)
    assert c["check_requested_at"] is not None, "the fixture's connection was created with a token"
    assert checks.connection_state(c) == "checking"
    page = browser.get(f"/admin/connections/{c['id']}").text
    assert "Signing in to MotherDuck" in page and 'hx-trigger="every 2s"' in page

    seen = []

    def check_account(token, work_dir):
        seen.append(token)
        return {"user": "prod_sa", "databases": 3, "shares": 1}

    worker.check_account = check_account
    assert check_work.answer_pending(worker) == 1
    assert seen == ["md_secret_token_abcd"]
    c = connection(sql)
    assert checks.connection_state(c) == "valid"
    assert (c["checked_as"], c["checked_databases"], c["checked_shares"]) == ("prod_sa", 3, 1)

    page = browser.get(f"/admin/connections/{c['id']}").text
    assert "Valid" in page and "<code>prod_sa</code> · 3 databases · 1 share shared with it" in page
    assert 'hx-trigger="every 2s"' not in page
    listed = browser.get("/admin/connections").text
    assert "Valid" in listed and 'hx-trigger="every 2s"' not in listed
    assert check_work.answer_pending(worker) == 0, "nothing more to do"


def test_validate_button_reports_a_token_for_another_account(admin, worker, sql):
    browser, _ = admin
    c = connection(sql)
    worker.check_account = lambda token, work_dir: {"user": "someone_else", "databases": 0, "shares": 0}
    check_work.answer_pending(worker)

    partial = browser.post(f"/admin/connections/{c['id']}/check", headers={"HX-Request": "true"})
    assert partial.status_code == 200 and 'id="connection-check"' in partial.text
    assert "Signing in to MotherDuck" in partial.text and "<html" not in partial.text
    check_work.answer_pending(worker)
    got = browser.get(f"/admin/connections/{c['id']}/check").text
    assert "Failed" in got and "signs in as someone_else, not prod_sa" in got

    # Without htmx, the button posts its form and comes back to the page.
    plain = browser.post(f"/admin/connections/{c['id']}/check", follow_redirects=False)
    assert plain.status_code == 303


def test_a_connection_that_cant_sign_in_fails_with_motherducks_reason(admin, worker, sql):
    def refused(token, work_dir):
        raise RunError("Couldn't connect to MotherDuck as the connection's account: invalid token")

    worker.check_account = refused
    check_work.answer_pending(worker)
    c = connection(sql)
    assert checks.connection_state(c) == "failed" and "invalid token" in c["check_error"]
    assert c["checked_as"] is None


def test_renaming_the_username_checks_again(admin, worker, sql):
    browser, _ = admin
    worker.check_account = lambda token, work_dir: {"user": "prod_sa", "databases": 0, "shares": 0}
    check_work.answer_pending(worker)
    c = connection(sql)
    browser.post(
        f"/admin/connections/{c['id']}",
        data={"name": "Prod writer", "username": "other_sa", "token": ""},
    )
    assert connection(sql)["check_requested_at"] is not None
    check_work.answer_pending(worker)
    assert "not other_sa" in connection(sql)["check_error"]


def test_a_check_asked_for_again_while_it_runs_leaves_the_answer_to_the_next(admin, worker, sql):
    c = connection(sql)

    answers = []

    def check_account(token, work_dir):
        if not answers:
            # Someone rotates the token while the first check runs.
            sql.execute("update connections set check_requested_at = now() where id = %s", (c["id"],))
        answers.append("old_sa" if not answers else "prod_sa")
        return {"user": answers[-1], "databases": 0, "shares": 0}

    worker.check_account = check_account
    with worker.connect() as conn:
        assert check_work.check_connections(worker, conn) == 2
    assert answers == ["old_sa", "prod_sa"]
    assert connection(sql)["checked_as"] == "prod_sa" and connection(sql)["check_error"] is None


def test_a_check_left_by_a_stopped_worker_fails(admin, worker, sql):
    c = connection(sql)
    sql.execute(
        "update connections set check_requested_at = null, check_started_at = now() - interval '10 minutes'"
        " where id = %s",
        (c["id"],),
    )
    check_work.answer_pending(worker)
    assert connection(sql)["check_error"] == checks.STOPPED


def test_api_lists_the_check(app, admin, worker, sql):
    from tests.test_api import agent, call, make_token

    browser, _ = admin
    worker.check_account = lambda token, work_dir: {"user": "prod_sa", "databases": 0, "shares": 0}
    check_work.answer_pending(worker)
    client = agent(app, make_token(browser, scope="read"))
    got = call(client, "list_connections").json()["connections"][0]
    assert got["token_check"] == "valid" and got["checked_as"] == "prod_sa"
    assert "token_secret_id" not in got and "check_requested_at" not in got


# The GitHub App


def test_github_findings_name_each_problem():
    found = checks.github_findings(
        {
            "name": "Duckbuild",
            "html_url": "https://github.com/apps/duckbuild",
            "permissions": {"checks": "read", "contents": "read"},
            "events": ["push"],
        },
        {"url": "https://elsewhere.example/hook", "content_type": "json"},
        "https://duckbuild.example/webhooks/github",
        True,
        {"status": "rejected", "note": "The signature doesn't match the webhook secret."},
        {
            "acme/analytics": checks.NOT_INSTALLED,
            "acme/other": {"id": 9, "permissions": {"checks": "write"}},
        },
    )
    by = {f["name"]: f for f in found}
    assert by["App"]["ok"] is True and "Duckbuild" in by["App"]["detail"]
    assert by["Permissions"]["ok"] is False
    assert "Checks: write" in by["Permissions"]["detail"] and "Contents" not in by["Permissions"]["detail"]
    assert by["Events"]["ok"] is False and "Pull request, Release" in by["Events"]["detail"]
    assert by["Webhook"]["ok"] is False and "elsewhere.example" in by["Webhook"]["detail"]
    assert by["Webhook Secret"]["ok"] is False and "signature" in by["Webhook Secret"]["detail"]
    assert by["Installed on acme/analytics"]["ok"] is False
    assert (
        by["Installed on acme/analytics"]["link"]["href"]
        == "https://github.com/apps/duckbuild/installations/new"
    )
    assert "hasn't accepted" in by["Installed on acme/other"]["detail"]
    assert "link" not in by["Installed on acme/other"]


def test_github_findings_all_good():
    found = checks.github_findings(
        {
            "slug": "duckbuild",
            "permissions": ALL_PERMISSIONS | {"issues": "write"},
            "events": list(checks.GITHUB_EVENTS),
        },
        {"url": "https://duckbuild.example/webhooks/github/", "content_type": "json"},
        "https://duckbuild.example/webhooks/github",
        True,
        None,
        {"acme/analytics": {"id": 1, "permissions": {k: "write" for k in ALL_PERMISSIONS}}},
    )
    assert [f["ok"] for f in found] == [True, True, True, True, None, True]
    assert (
        checks.github_state(
            {"github_app_id": "1", "github_key_secret_id": 1, "github_checked_at": 1, "github_check": found}
        )
        == "valid"
    )


class AppHub(FakeGitHub):
    """GitHub answering for an app set up right, except where a test changes it."""

    def __init__(self, base_url):
        super().__init__()
        self.app = {
            "name": "Duckbuild",
            "html_url": "https://github.com/apps/duckbuild",
            "permissions": dict(ALL_PERMISSIONS),
            "events": list(checks.GITHUB_EVENTS),
        }
        self.hook = {"url": f"{base_url}/webhooks/github", "content_type": "json"}

    def __call__(self, method, url, headers, body):
        path = url.removeprefix("https://api.github.com")
        self.calls.append((method, path, None))
        for fragment, status in self.fail.items():
            if fragment in path:
                return status, {"message": "nope"}, {}
        if path == "/app":
            return 200, self.app, {}
        if path == "/app/hook/config":
            return 200, self.hook, {}
        if path.endswith("/installation"):
            return 200, {"id": 555, "permissions": dict(ALL_PERMISSIONS)}, {}
        return 404, {"message": "Not Found"}, {}


def test_github_validate(admin, worker, sql, github_setup):  # noqa: F811
    browser, _ = admin
    fake = AppHub(worker.settings.base_url)
    worker.github_transport = fake
    worker.check_account = lambda token, work_dir: {"user": "prod_sa", "databases": 0, "shares": 0}
    check_work.answer_pending(worker)  # the fixture's connection
    page = browser.get("/admin/github").text
    assert "Validation" in page and "Not Checked" in page

    partial = browser.post("/admin/github/check", headers={"HX-Request": "true"}).text
    assert 'id="github-check"' in partial and "Signing in to GitHub" in partial
    # The app, and whether the project's repository is public.
    assert check_work.answer_pending(worker) == 2
    found = sql.execute("select github_check from instance").fetchone()["github_check"]
    assert {f["name"]: f["ok"] for f in found} == {
        "App": True,
        "Permissions": True,
        "Events": True,
        "Webhook": True,
        "Webhook Secret": None,
        "Installed on acme/analytics": True,
    }
    assert "Valid" in browser.get("/admin/github/check").text

    fake.fail["/repos/"] = 404
    fake.app["permissions"].pop("deployments")
    browser.post("/admin/github/check")
    check_work.answer_pending(worker)
    got = browser.get("/admin/github/check").text
    assert "Failed" in got and "Deployments: write" in got and "installed on it" in got

    fake.fail["/app"] = 401
    browser.post("/admin/github/check")
    check_work.answer_pending(worker)
    found = sql.execute("select github_check from instance").fetchone()["github_check"]
    assert len(found) == 1 and "app ID and private key" in found[0]["detail"]


def test_saving_the_github_app_asks_for_a_check(admin, sql, pem):  # noqa: F811
    browser, _ = admin
    browser.post("/admin/github/app", data={"app_id": "42", "private_key_pem": pem})
    assert sql.execute("select github_check_requested_at from instance").fetchone()[
        "github_check_requested_at"
    ]


def test_a_refused_token_shows_motherducks_reason_alone():
    from duckbuild.worker.motherduck import refusal

    raw = (
        "Couldn't connect to MotherDuck as the connection's account: Invalid Input Error: Initialization function"
        ' "motherduck_duckdb_cpp_init" from file "/tmp/x.duckdb_extension" threw an exception: "Invalid Error:'
        " Request failed: Your request is not authenticated. Please check your MotherDuck token. (Jwt is not"
        " in the form of Header.Payload.Signature, request id: 'abc')\""
    )
    assert refusal(raw) == (
        "MotherDuck refused the token: Your request is not authenticated. Please check your MotherDuck token."
    )
    assert refusal("Couldn't connect: IO Error: no network") == "Couldn't connect: IO Error: no network"


def test_creating_a_connection_with_a_token_opens_its_page_to_show_the_check(admin, worker, sql):
    browser, _ = admin
    response = browser.post(
        "/admin/connections",
        data={"name": "Staging", "username": "staging_sa", "token": "md_staging_token_wxyz"},
        follow_redirects=False,
    )
    c = connection(sql, "Staging")
    assert response.status_code == 303 and response.headers["location"] == f"/admin/connections/{c['id']}"
    page = browser.get(response.headers["location"]).text
    assert "Signing in to MotherDuck" in page and 'id="connection-check-form"' in page

    worker.check_account = lambda token, work_dir: {"user": "someone_else", "databases": 0, "shares": 0}
    check_work.answer_pending(worker)
    assert (
        "signs in as someone_else, not staging_sa" in browser.get(f"/admin/connections/{c['id']}/check").text
    )

    # Without a token there's nothing to check, so it goes back to the list.
    blank = browser.post(
        "/admin/connections", data={"name": "Later", "username": "later_sa"}, follow_redirects=False
    )
    assert blank.headers["location"] == "/admin/connections?saved=1"


def test_a_new_project_looks_for_the_app_on_its_repository(admin, worker, sql, github_setup):  # noqa: F811
    browser, _ = admin
    fake = AppHub(worker.settings.base_url)
    worker.github_transport = fake
    worker.check_account = lambda token, work_dir: {"user": "prod_sa", "databases": 0, "shares": 0}
    fake.fail["/repos/acme/finance/"] = 404
    response = browser.post(
        "/admin/projects",
        data={"name": "Finance", "slug": "finance", "repo_url": "https://github.com/acme/finance.git"},
    )
    assert str(response.url).endswith("/admin/projects/finance?saved=1")
    page = browser.get("/admin/projects/finance").text
    assert "GitHub App" in page and 'hx-get="/admin/projects/finance/github"' in page

    check_work.answer_pending(worker)
    got = browser.get("/admin/projects/finance/github").text
    assert "Not Installed" in got and "https://github.com/apps/duckbuild/installations/new" in got
    assert "hx-get" not in got
    assert "App Not Installed" in browser.get("/admin/projects").text
    assert "Installed" in browser.get("/admin/projects/main/github").text
    assert "App Not Installed" not in browser.get("/admin/projects/main").text

    # Pointing it at a repository the app is on checks again.
    browser.post(
        "/admin/projects/finance",
        data={"name": "Finance", "slug": "finance", "repo_url": "https://github.com/acme/analytics.git"},
    )
    assert sql.execute("select github_check_requested_at from instance").fetchone()[
        "github_check_requested_at"
    ]
    check_work.answer_pending(worker)
    assert "Not Installed" not in browser.get("/admin/projects/finance/github").text


def test_a_project_off_github_is_not_checked(admin, sql, github_setup):  # noqa: F811
    browser, _ = admin
    browser.post(
        "/admin/projects", data={"name": "Lab", "slug": "lab", "repo_url": "https://gitlab.com/acme/lab.git"}
    )
    assert (
        sql.execute("select github_check_requested_at from instance").fetchone()["github_check_requested_at"]
        is None
    )
    assert "GitHub App" not in browser.get("/admin/projects/lab").text


# Runs wait for the app on a private repository

PRIVATE = {"repo_url": "https://github.com/acme/finance.git", "repo_public": False}
NOT_INSTALLED_CHECK = {
    "github_app_id": "1",
    "github_key_secret_id": 1,
    "github_checked_at": 1,
    "github_check": [
        checks.finding(
            "Installed on acme/finance",
            False,
            checks.NOT_INSTALLED,
            {"label": "Install the App", "href": "https://github.com/apps/duckbuild/installations/new"},
        )
    ],
}


def test_only_a_private_repository_without_the_app_stops_runs():
    blocker = checks.run_blocker(NOT_INSTALLED_CHECK, PRIVATE)
    assert blocker and "acme/finance is private" in blocker["reason"]
    assert blocker["link"]["href"].endswith("/installations/new")
    # Public, or not yet known to be private: it can be read without the app.
    assert checks.run_blocker(NOT_INSTALLED_CHECK, {**PRIVATE, "repo_public": True}) is None
    assert checks.run_blocker(NOT_INSTALLED_CHECK, {**PRIVATE, "repo_public": None}) is None
    # Over ssh, or off GitHub, the app's token is never used.
    assert (
        checks.run_blocker(NOT_INSTALLED_CHECK, {**PRIVATE, "repo_url": "git@github.com:acme/finance.git"})
        is None
    )
    assert (
        checks.run_blocker(NOT_INSTALLED_CHECK, {**PRIVATE, "repo_url": "https://gitlab.com/acme/finance"})
        is None
    )
    # Installed, still checking, or never checked: runs go ahead.
    installed = [checks.finding("Installed on acme/finance", True, "Installation 1.")]
    assert checks.run_blocker({**NOT_INSTALLED_CHECK, "github_check": installed}, PRIVATE) is None
    assert checks.run_blocker({**NOT_INSTALLED_CHECK, "github_check_requested_at": 1}, PRIVATE) is None
    assert checks.run_blocker({**NOT_INSTALLED_CHECK, "github_check": []}, PRIVATE) is None
    # No app at all: it's set up first.
    blocker = checks.run_blocker({}, PRIVATE)
    assert blocker and blocker["link"]["href"] == "/admin/github"


class VisibleHub(AppHub):
    """GitHub, where the repository is public or private, and the app installed on it or not."""

    def __init__(self, base_url):
        super().__init__(base_url)
        self.public = False
        self.installed = False

    def __call__(self, method, url, headers, body):
        path = url.removeprefix("https://api.github.com")
        if path == "/repos/acme/analytics":
            self.calls.append((method, path, headers.get("Authorization")))
            return (200, {"private": False}, {}) if self.public else (404, {"message": "Not Found"}, {})
        if path.endswith("/installation") and not self.installed:
            self.calls.append((method, path, None))
            return 404, {"message": "Not Found"}, {}
        return super().__call__(method, url, headers, body)


def test_jobs_wait_for_the_app_on_a_private_repository(app, admin, worker, sql, github_setup):  # noqa: F811
    from tests.test_api import agent, call, make_token
    from tests.test_api import setup as setup_job

    browser, _ = admin
    github_hub = VisibleHub(worker.settings.base_url)
    worker.github_transport = github_hub
    worker.check_account = lambda token, work_dir: {"user": "prod_sa", "databases": 0, "shares": 0}
    job = setup_job(browser, sql)
    browser.post("/admin/github/check")
    check_work.answer_pending(worker)
    assert ("GET", "/repos/acme/analytics", None) in github_hub.calls, "asked without signing in"
    assert sql.execute("select repo_public from projects").fetchone()["repo_public"] is False

    response = browser.post(f"/jobs/{job}/run")
    assert response.status_code == 409 and "acme/analytics is private" in response.text
    page = browser.get(f"/jobs/{job}").text
    assert "run-blocked-notice" in page and "https://github.com/apps/duckbuild/installations/new" in page
    assert 'disabled title="acme/analytics is private' in page
    assert "run-blocked-notice" in browser.get("/jobs").text
    assert f'action="/jobs/{job}/run"' not in browser.get("/palette").text
    client = agent(app, make_token(browser, scope="operate"))
    got = call(client, "run_job", job_id=job)
    assert (
        got.status_code == 409
        and "Install the App: https://github.com/apps/" in got.json()["error"]["message"]
    )
    got = call(client, "run_command", environment="prod", command="dbt build")
    assert got.status_code == 400 and "private" in got.json()["error"]["message"]
    assert sql.execute("select count(*) as n from runs").fetchone()["n"] == 0

    # Made public, it's read without the app.
    github_hub.public = True
    browser.post("/admin/github/check")
    check_work.answer_pending(worker)
    assert "run-blocked-notice" not in browser.get(f"/jobs/{job}").text
    assert call(client, "run_job", job_id=job).status_code == 200

    # Private again, with the app installed.
    github_hub.public, github_hub.installed = False, True
    browser.post("/admin/github/check")
    check_work.answer_pending(worker)
    assert sql.execute("select repo_public from projects").fetchone()["repo_public"] is False
    assert "run-blocked-notice" not in browser.get(f"/jobs/{job}").text

    # A finished run can't be rerun while it can't be read, and its Rerun says why.
    github_hub.installed = False
    browser.post("/admin/github/check")
    check_work.answer_pending(worker)
    run = sql.execute(
        "update runs set status = 'success', finished_at = now() returning project_id, number"
    ).fetchone()
    path = f"/main/runs/{run['number']}"
    page = browser.get(path).text
    assert 'disabled title="acme/analytics is private' in page
    response = browser.post(f"{path}/rerun")
    assert response.status_code == 409 and "acme/analytics is private" in response.text
