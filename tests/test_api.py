"""The API and MCP server: tokens, scopes, the tools, and the MCP protocol on top."""

import html
import re
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx2
import pytest
from fastapi.testclient import TestClient

from duckbuild import diffs, runs
from duckbuild.api import http, registry
from tests.conftest import ORIGIN
from tests.test_environments import ENV
from tests.test_ingest import reading
from tests.test_local import TAB, with_raw_data
from tests.test_runs_web import make_viewer


@pytest.fixture(autouse=True)
def fresh_limits():
    registry.LIMITER.reset()
    yield
    registry.LIMITER.reset()


def make_token(browser, label="Claude Code", scope="read", expires="90", query=False) -> str:
    data = {"label": label, "control_scope": scope, "expires": expires} | ({"query": "on"} if query else {})
    page = browser.post("/account/tokens", data=data)
    assert page.status_code == 200, page.text
    match = re.search(r'value="(duckbuild_[^"]+)"', page.text)
    assert match, "the new token is shown once"
    return match.group(1)


def agent(app, token: str) -> TestClient:
    """A client the way an agent calls: a bearer token, no cookies and no Origin header."""
    return TestClient(app.client.app, base_url=ORIGIN, headers={"Authorization": f"Bearer {token}"})


def call(client: TestClient, tool: str, **args):
    """Call a tool through its JSON API route: what the path names from args, the rest as query or body."""
    route = http.BY_TOOL[tool]
    path = route.path
    for name in route.params:
        path = path.replace("{" + name + "}", str(args.pop(name, "main" if name == "project" else None)))
    if route.method == "GET":
        return client.get(f"/api/v1{path}", params=args)
    return client.request(route.method, f"/api/v1{path}", json=args)


def setup(browser, sql):
    """A production environment, reading the ingest flights environment as a new one starts to when there is one,
    and a job."""
    has_flights = sql.execute("select id from environments where slug = 'ingest'").fetchone()
    browser.post("/projects/main/environments", data=ENV | (reading(sql) if has_flights else {}))
    browser.post("/prod/jobs", data={"name": "Nightly", "steps": ["build"], "enabled": "on"})
    return sql.execute("select id from jobs").fetchone()["id"]


def test_tokens_are_shown_once_kept_as_a_hash_and_can_be_revoked(admin, sql):
    browser, _ = admin
    token = make_token(browser, "Laptop agent")
    row = sql.execute("select * from api_tokens").fetchone()
    assert row["hint"] == token[-4:] and token.encode() not in bytes(row["token_hash"])
    assert row["control_scope"] == "read" and row["expires_at"] > datetime.now(UTC) + timedelta(days=89)
    page = browser.get("/account").text
    assert "Laptop agent" in page and token not in page and f"••••{token[-4:]}" in page

    browser.post(f"/account/tokens/{row['id']}/revoke")
    assert sql.execute("select revoked_at from api_tokens").fetchone()["revoked_at"] is not None
    assert "Laptop agent" not in browser.get("/account").text
    actions = [
        r["action"] for r in sql.execute("select action from audit_log where action like 'api_token%'")
    ]
    assert actions == ["api_token.create", "api_token.revoke"]


def test_a_token_can_be_renamed_and_its_scopes_changed(app, admin, sql):
    browser, _ = admin
    client = agent(app, make_token(browser, "Laptop"))
    token_id = sql.execute("select id from api_tokens").fetchone()["id"]
    path = f"/account/tokens/{token_id}"
    page = browser.get("/account").text
    assert 'data-label="Scope">Read<' in page
    # It reaches every project, as tokens do unless they're limited, so that isn't said, however many there are.
    sql.execute(
        "insert into projects (slug, name, repo_url) values ('other', 'Other', 'https://example.com/o')"
    )
    assert 'data-label="Reaches"' not in browser.get("/account").text
    assert f'popovertarget="edit-token-{token_id}"' in page and f'id="edit-token-{token_id}" popover' in page
    assert f'action="{path}#api-tokens"' in page and "data-reopen" not in page

    data = {"label": "Desktop", "control_scope": "operate", "query": "on"}
    assert browser.post(path, data=data, follow_redirects=False).status_code == 303
    # The same token, with its new scopes at once.
    told = client.get("/api/v1").json()["token"]
    assert told["label"] == "Desktop" and told["scopes"] == ["read", "operate", "query"]
    row = sql.execute("select expires_at from api_tokens").fetchone()
    assert row["expires_at"] is not None
    # Saving it as it is records nothing more.
    browser.post(path, data=data)
    changes = sql.execute("select detail from audit_log where action = 'api_token.update'").fetchall()
    assert [c["detail"] for c in changes] == [
        {
            "token": "Desktop",
            "label": {"from": "Laptop", "to": "Desktop"},
            "scope": {"from": "read", "to": "operate"},
            "query": {"from": False, "to": True},
        }
    ]

    refused = browser.post(path, data={"label": "", "control_scope": ""})
    assert refused.status_code == 422 and "Name it, in up to" in refused.text
    # The form that came back opens again, and only that one.
    assert f'id="edit-token-{token_id}" popover data-reopen' in refused.text
    assert refused.text.count("data-reopen") == 1
    unnamed = browser.post("/account/tokens", data={"label": "", "control_scope": "read"})
    assert 'id="new-api-token" popover data-reopen' in unnamed.text
    assert unnamed.text.count("data-reopen") == 1
    # Not someone else's, nor one that's expired or revoked.
    operator = make_viewer(app, browser, "operator")
    assert operator.post(path, data=data).status_code == 404
    make_token(operator, "Theirs")
    theirs = sql.execute("select id from api_tokens where label = 'Theirs'").fetchone()["id"]
    capped = operator.post(f"/account/tokens/{theirs}", data={"label": "x", "control_scope": "admin"})
    assert capped.status_code == 422 and "up to what the role allows" in capped.text
    sql.execute("update api_tokens set expires_at = now() - interval '1 minute' where id = %s", (token_id,))
    assert browser.post(path, data=data).status_code == 404
    sql.execute("update api_tokens set expires_at = null, revoked_at = now() where id = %s", (token_id,))
    assert browser.post(path, data=data).status_code == 404


def test_a_role_caps_the_scopes_its_tokens_can_have(app, admin, sql):
    browser, _ = admin
    operator = make_viewer(app, browser, "operator")
    refused = operator.post("/account/tokens", data={"label": "x", "control_scope": "admin", "expires": "30"})
    assert refused.status_code == 422 and "up to what the role allows" in refused.text
    assert 'value="admin"' not in operator.get("/account").text
    assert 'value="admin"' in browser.get("/account").text
    # Viewers are for the data going into BI: their tokens read what they see, and query metrics.
    viewer = make_viewer(app, browser)
    refused = viewer.post("/account/tokens", data={"label": "x", "control_scope": "operate", "query": "on"})
    assert refused.status_code == 422 and "up to what the role allows" in refused.text
    page = viewer.get("/account").text
    assert 'id="api-tokens"' in page and 'value="read"' in page and 'value="operate"' not in page
    assert "the health of jobs" in page and "logs and results" not in page
    made = viewer.post("/account/tokens", data={"label": "BI agent", "control_scope": "", "query": "on"})
    assert made.status_code == 200 and "BI agent</strong> is ready" in made.text
    row = sql.execute("select control_scope, query from api_tokens where label = 'BI agent'").fetchone()
    assert row == {"control_scope": None, "query": True}
    # A token has to be able to do something.
    nothing = viewer.post("/account/tokens", data={"label": "y", "control_scope": ""})
    assert nothing.status_code == 422 and "query metrics, or both" in nothing.text


def test_the_api_needs_a_valid_token(app, admin, sql):
    browser, _ = admin
    assert app.browser().get("/api/v1").status_code == 401  # A session cookie isn't enough.
    assert browser.get("/api/v1").status_code == 401
    bad = agent(app, "duckbuild_nope").get("/api/v1")
    assert bad.status_code == 401 and bad.headers["www-authenticate"].startswith("Bearer")

    token = make_token(browser, expires="30")
    client = agent(app, token)
    assert client.get("/api/v1").status_code == 200
    sql.execute("update api_tokens set expires_at = now() - interval '1 minute'")
    assert "expired" in client.get("/api/v1").json()["error"]["message"]
    sql.execute("update api_tokens set expires_at = null")
    sql.execute("update users set disabled_at = now() where email = 'ada@example.com'")
    assert client.get("/api/v1").status_code == 401


def test_a_token_sees_and_calls_only_what_its_scope_allows(app, admin, sql):
    browser, _ = admin
    job = setup(browser, sql)
    read = agent(app, make_token(browser, "Reader"))
    listed = read.get("/api/v1").json()
    names = {r["name"] for r in listed["routes"]}
    assert {"list_environments", "get_run", "get_local_profile"} <= names
    assert not names & {"run_job", "cancel_run", "create_job", "update_environment"}
    assert listed["token"]["scopes"] == ["read"]
    refused = call(read, "run_job", job_id=job)
    assert refused.status_code == 403 and "don't allow run_job" in refused.json()["error"]["message"]

    operate = agent(app, make_token(browser, "Operator", "operate"))
    started = call(operate, "run_job", job_id=job)
    assert started.status_code == 200, started.text
    run_id = started.json()["run"]
    assert sql.execute("select trigger from runs where id = %s", (run_id,)).fetchone()["trigger"] == "manual"
    # The audit log says it came through the API, with which token and tool.
    entry = sql.execute("select detail from audit_log where action = 'run.start'").fetchone()["detail"]
    assert entry == {"job": job, "via": "api", "token": "Operator", "tool": "run_job"}
    assert call(operate, "create_job", environment="prod", name="x", steps=["build"]).status_code == 403

    # Demoting the owner narrows their tokens at once.
    sql.execute("update users set role = 'viewer' where email = 'ada@example.com'")
    assert call(operate, "run_job", job_id=job).status_code == 403
    assert call(read, "get_run_log", run=run_id).status_code == 403
    assert call(read, "list_projects").status_code == 200
    assert (
        browser.post("/account/tokens", data={"label": "Later", "control_scope": "operate"}).status_code
        == 422
    )


def test_reading_projects_environments_and_jobs(app, admin, sql):
    browser, _ = admin
    job = setup(browser, sql)
    client = agent(app, make_token(browser))
    assert [p["slug"] for p in call(client, "list_projects").json()["projects"]] == ["main"]
    envs = call(client, "list_environments").json()["environments"]
    assert envs[0]["slug"] == "prod" and envs[0]["follows"] == "latest release" and envs[0]["token_set"]
    env = call(client, "get_environment", environment="prod").json()
    assert env["connection"]["token"] == "••••abcd" and "md_secret_token" not in str(env)
    assert env["jobs"] == [{"id": job, "name": "Nightly", "enabled": True}]
    assert call(client, "get_environment", environment="nope").status_code == 404
    assert call(client, "get_environment", environment="prod", bogus=1).status_code == 400

    jobs = call(client, "list_jobs").json()["jobs"]
    assert jobs[0]["name"] == "Nightly" and jobs[0]["type"] == "Scheduled"
    detail = call(client, "get_job", job_id=job).json()
    assert detail["steps"] == ["dbt build"] and detail["url"].endswith(f"/jobs/{job}")
    browser.post("/admin/projects/main/recipients", data={"email": "lead@example.com"})
    assert call(client, "list_projects").json()["projects"][0]["alert_recipients"] == ["lead@example.com"]
    assert call(client, "get_job", job_id=job).json()["alerts"]["project_recipients"] == ["lead@example.com"]
    assert call(client, "list_connections").json()["connections"][0]["token_set"] is True


def test_following_a_run(app, admin, sql):
    browser, _ = admin
    job = setup(browser, sql)
    client = agent(app, make_token(browser))
    run_id = runs.enqueue_job(sql, job, "manual")
    sql.execute(
        "insert into run_logs (run_id, seq, line) select %s, n, 'line ' || n || ' \x1b[32mok\x1b[0m'"
        " from generate_series(1, 30) n",
        (run_id,),
    )
    run = call(client, "get_run", run=run_id).json()
    assert run["status"] == "queued" and run["steps"][0]["command"] == "dbt build" and not run["finished"]

    page = call(client, "get_run_log", run=run_id, limit=10).json()
    assert [line["number"] for line in page["lines"]] == list(range(1, 11)) and page["next"] == 10
    assert page["lines"][0]["text"] == "line 1 ok"  # Colors stripped.
    assert "lines[].text" in page["untrusted"]["fields"]
    tail = call(client, "get_run_log", run=run_id, tail=2).json()
    assert [line["number"] for line in tail["lines"]] == [29, 30] and tail["next"] is None

    listed = call(client, "list_runs", job_id=job).json()
    assert listed["total"] == 1 and listed["runs"][0]["number"] == run_id
    assert call(client, "list_runs", status="bogus").status_code == 400

    # Waiting returns as soon as the run moves, without waiting out the whole time.
    sql.execute("update runs set status = 'success', finished_at = now() where id = %s", (run_id,))
    done = call(client, "get_run", run=run_id, wait_seconds=5).json()
    assert done["finished"]


def test_results_lead_with_what_needs_a_look(app, admin, sql):
    browser, _ = admin
    job = setup(browser, sql)
    client = agent(app, make_token(browser))
    run_id = runs.enqueue_job(sql, job, "manual")
    sql.execute(
        "insert into run_nodes (run_id, step, unique_id, resource_type, status, message, failures) values"
        " (%(r)s, 1, 'model.shop.orders', 'model', 'success', null, null),"
        " (%(r)s, 1, 'test.shop.not_null_orders_id.abc1234567', 'test', 'fail', 'Got 2 results', 2)",
        {"r": run_id},
    )
    out = call(client, "get_run_results", run=run_id).json()
    assert [n["name"] for n in out["needs_attention"]] == ["not_null_orders_id"]
    assert out["summary"]["passed"] == {"model": 1}
    one = call(client, "get_run_results", run=run_id, name="orders").json()
    assert one["result"]["status"] == "success"


def test_operating_jobs_and_schedules(app, admin, sql):
    browser, _ = admin
    job = setup(browser, sql)
    browser.post(f"/jobs/{job}/schedules", data={"every": "cron", "cron": "0 6 * * *", "timezone": "UTC"})
    schedule = sql.execute("select id from job_schedules").fetchone()["id"]
    client = agent(app, make_token(browser, scope="operate"))

    assert call(client, "pause_job", job_id=job).json()["result"] == "Nightly is paused."
    assert call(client, "pause_job", job_id=job).json()["result"] == "Nightly was already paused."
    assert sql.execute("select enabled from jobs").fetchone()["enabled"] is False
    call(client, "resume_job", job_id=job)
    call(client, "pause_schedules", job_id=job)
    assert sql.execute("select next_run_at from job_schedules").fetchone()["next_run_at"] is None
    call(client, "resume_schedules", job_id=job)
    call(client, "pause_schedule", schedule_id=schedule)
    assert sql.execute("select enabled from job_schedules").fetchone()["enabled"] is False
    call(client, "resume_schedule", schedule_id=schedule)
    assert sql.execute("select next_run_at from job_schedules").fetchone()["next_run_at"] is not None

    run_id = call(client, "run_job", job_id=job).json()["run"]
    assert call(client, "cancel_run", run=run_id).json()["result"] == "Cancelled before it started."
    assert "already finished" in call(client, "cancel_run", run=run_id).json()["result"]
    sql.execute("update runs set status = 'running', finished_at = null where id = %s", (run_id,))
    assert call(client, "cancel_run", run=run_id).json()["result"] == "Asked to stop."
    sql.execute("update runs set status = 'cancelled', finished_at = now() where id = %s", (run_id,))


def test_operating_a_flights_schedule(app, admin, sql):
    """An agent sets, pauses and deletes a flight's cron in MotherDuck, and sees the jobs that run it too."""
    browser, _ = admin
    with_raw_data(browser, sql)
    env_id = sql.execute("select id from environments where slug = 'ingest'").fetchone()["id"]
    sql.execute(
        "insert into flights (environment_id, name, path, flight_id) values (%s, 'orders', 'flights/orders',"
        " gen_random_uuid())",
        (env_id,),
    )
    client = agent(app, make_token(browser, scope="operate"))
    at = {"environment": "ingest", "flight": "orders"}

    def listed():
        return call(client, "list_flights", environment="ingest").json()["flights"][0]

    assert (listed()["schedule"], listed()["jobs"], listed()["scheduled"]) == (None, [], False)
    assert call(client, "pause_flight_schedule", **at).status_code == 404
    made = call(client, "set_flight_schedule", **at, cron="15 10-23 * * *")
    assert made.status_code == 200, made.text
    assert made.json()["schedule"]["cron"] == "15 10-23 * * *" and made.json()["schedule"]["next_run_at"]
    assert listed()["scheduled"]
    assert call(client, "set_flight_schedule", **at, cron="nope").status_code == 400

    assert "cleared in MotherDuck" in call(client, "pause_flight_schedule", **at).json()["result"]
    assert call(client, "pause_flight_schedule", **at).json()["result"] == "It was already paused."
    again = call(client, "set_flight_schedule", **at, cron="0 6 * * *").json()
    assert again["result"].endswith("It's still paused.") and again["schedule"]["next_run_at"] is None
    assert call(client, "resume_flight_schedule", **at).json()["schedule"]["paused"] is False
    gone = call(client, "delete_flight_schedule", **at).json()
    assert gone["result"] == "Deleted Daily at 06:00 UTC." and gone["schedule"] is None
    assert call(client, "delete_flight_schedule", **at).status_code == 404

    admin_client = agent(app, make_token(browser, scope="admin"))
    job = call(
        admin_client,
        "create_job",
        environment="ingest",
        name="Hourly",
        steps=["run flights"],
        schedules=[{"cron": "0 * * * *", "timezone": "Europe/Paris"}],
    )
    assert job.status_code == 200, job.text
    assert [(j["name"], j["schedules"][0]["timezone"]) for j in listed()["jobs"]] == [
        ("Hourly", "Europe/Paris")
    ]
    assert listed()["scheduled"]
    actions = {r["action"] for r in sql.execute("select action from audit_log").fetchall()}
    assert {f"flight.schedule.{a}" for a in ("set", "pause", "resume", "delete")} <= actions


def test_an_admin_token_changes_jobs_and_environments(app, admin, sql):
    browser, _ = admin
    setup(browser, sql)
    client = agent(app, make_token(browser, scope="admin"))
    made = call(
        client,
        "create_job",
        environment="prod",
        name="Hourly",
        steps=["build --select tag:hourly"],
        schedules=[{"cron": "0 * * * *", "timezone": "Europe/Paris"}],
    )
    assert made.status_code == 200, made.text
    job = made.json()
    assert job["schedules"][0]["timezone"] == "Europe/Paris" and job["steps"] == [
        "dbt build --select tag:hourly"
    ]
    # The form's own checks apply.
    bad = call(client, "create_job", environment="prod", name="Bad", steps=["deps; rm -rf /"])
    assert bad.status_code == 400 and "step 1" in bad.json()["error"]["message"]
    dup = call(client, "create_job", environment="prod", name="Hourly", steps=["build"])
    assert dup.status_code == 409

    # Pull requests merge into a branch, so a CI job can't be where releases go.
    refused = call(client, "update_job", job_id=job["id"], on_pull_request=True)
    assert refused.status_code == 400 and "follows a branch" in refused.json()["error"]["message"]
    sql.execute("update environments set ref_kind = 'branch', ref_name = 'main' where slug = 'prod'")

    changed = call(
        client,
        "update_job",
        job_id=job["id"],
        steps=["seed", "build"],
        on_pull_request=True,
        remove_schedules=[job["schedules"][0]["id"]],
    ).json()
    assert changed["steps"] == ["dbt seed", "dbt build"] and changed["triggers"]["pull_requests"]
    assert changed["schedules"] == [] and any("removed schedule" in c for c in changed["changed"])

    # Deleting a job takes its name again.
    assert call(client, "delete_job", job_id=job["id"], confirm="Nightly").status_code == 400
    gone = call(client, "delete_job", job_id=job["id"], confirm="Hourly")
    assert gone.status_code == 200 and "past runs are kept" in gone.json()["result"]
    assert call(client, "get_job", job_id=job["id"]).status_code == 404

    env = call(
        client,
        "update_environment",
        environment="prod",
        schema="prod",
        source_databases=[{"source": "md:lookups", "alias": "lookups"}, {"source": "run history"}],
        alert_recipients=["team@example.com"],
    ).json()
    assert env["schema"] == "prod" and env["source_databases"] == [
        {"source": "md:lookups", "alias": "lookups"},
        {"source": "run history", "alias": None},
    ]
    assert env["alert_recipients"] == ["team@example.com"]
    assert (
        call(client, "update_environment", environment="prod", alert_recipients=[]).json()["alert_recipients"]
        == []
    )
    assert call(client, "update_environment", environment="prod", database="bad name").status_code == 400
    changes = sql.execute(
        "select action, detail->>'via' as via from audit_log"
        " where action in ('environment.update', 'environment.sources', 'alert_recipient.add') order by id"
    ).fetchall()
    # Each change through the API says so; the environment's sources were first set on the web form.
    assert [c["action"] for c in changes if c["via"] == "api"] == [
        "environment.sources",
        "environment.update",
        "alert_recipient.add",
    ]


def test_an_admin_token_imports_projects_and_deletes_what_nothing_uses(app, admin, sql):
    from tests.test_portable import export

    browser, _ = admin
    setup(browser, sql)
    client = agent(app, make_token(browser, scope="admin"))
    doc = export(browser)
    doc["connections"][0]["name"] = "Elsewhere"
    doc["environments"][0]["connection"] = "Elsewhere"

    # An import is checked as the form checks it, and a problem imports nothing.
    taken = call(client, "import_project", file=doc)
    assert taken.status_code == 400 and "main" in taken.json()["error"]["message"]
    assert call(client, "import_project", file={"project": {}}).status_code == 400
    made = call(client, "import_project", file=doc, slug="copy", name="Copy")
    assert made.status_code == 200, made.text
    copy = made.json()
    assert copy["project"] == "copy" and copy["environments"] == ["prod"] and copy["jobs"] == 1
    assert copy["connections_added"] == ["Elsewhere"] and "Set a token for Elsewhere" in copy["result"]
    assert [e["slug"] for e in call(client, "list_environments", project="copy").json()["environments"]] == [
        "prod"
    ]

    # Deletes are named twice, and refused while something still uses what they'd delete.
    assert call(client, "delete_project", project="copy", confirm="main").status_code == 400
    in_use = call(client, "delete_project", project="copy", confirm="copy")
    assert in_use.status_code == 409 and "environments first" in in_use.json()["error"]["message"]
    used = call(client, "delete_connection", connection="Elsewhere", confirm="Elsewhere")
    assert used.status_code == 409 and "Environments still use" in used.json()["error"]["message"]
    assert (
        call(client, "delete_environment", project="copy", environment="prod", confirm="dev").status_code
        == 400
    )
    gone = call(client, "delete_environment", project="copy", environment="prod", confirm="prod")
    assert gone.status_code == 200, gone.text
    assert "Nothing in MotherDuck changed" in gone.json()["result"]
    assert call(client, "delete_connection", connection="Elsewhere", confirm="Elsewhere").status_code == 200
    assert call(client, "delete_connection", connection="Elsewhere", confirm="Elsewhere").status_code == 404
    assert call(client, "delete_project", project="copy", confirm="copy").status_code == 200
    assert [p["slug"] for p in call(client, "list_projects").json()["projects"]] == ["main"]
    # The main project was left as it was.
    assert [e["slug"] for e in call(client, "list_environments").json()["environments"]] == ["prod"]

    actions = sql.execute("select action from audit_log where detail->>'via' = 'api' order by id").fetchall()
    assert [a["action"] for a in actions] == [
        "project.import",
        "environment.delete",
        "connection.delete",
        "project.delete",
    ]

    # Below admin, none of them is offered.
    operator = agent(app, make_token(browser, label="Operator", scope="operate"))
    assert call(operator, "delete_environment", environment="prod", confirm="prod").status_code == 403
    # A token limited to some projects can't make another, or delete a connection, which projects share.
    main = sql.execute("select id from projects where slug = 'main'").fetchone()["id"]
    page = browser.post(
        "/account/tokens",
        data={
            "label": "Main",
            "control_scope": "admin",
            "expires": "30",
            "reach": "some",
            "projects": [main],
        },
    )
    limited = agent(app, re.search(r'value="(duckbuild_[^"]+)"', page.text).group(1))
    assert call(limited, "import_project", file=doc, slug="mine").status_code == 403
    browser.post("/admin/connections", data={"name": "Spare", "username": "spare_sa"})
    assert call(limited, "delete_connection", connection="Spare", confirm="Spare").status_code == 403


def test_a_developers_profile_for_agents(app, admin, sql):
    browser, _ = admin
    with_raw_data(browser, sql)
    client = agent(app, make_token(browser))
    profile = call(client, "get_local_profile").json()
    assert profile["project"] == "main" and profile["token_variable"] == "MOTHERDUCK_TOKEN"
    assert (
        profile["entry"].startswith("main:")
        and profile["create_database"] == "create database if not exists dbt_dev;"
    )
    # An admin's token can replace the targets.
    offline = {
        "name": "offline",
        "builds_into": "file",
        "database": "dbt_dev",
        "source_databases": [{"source": "raw/ingest.duckdb"}],
    }
    own = {
        "name": "md",
        "builds_into": "motherduck",
        "database": "dbt_dev",
        "source_databases": [{"source": "ingest"}],
    }
    admins = agent(app, make_token(browser, "Admin", "admin"))
    role = {"type": "role", "name": "developers"}
    found = call(admins, "update_local_development", targets=[own, offline], developers=[role]).json()
    assert [(t["name"], t["default"], t["source_databases"][0]["source"]) for t in found["targets"]] == [
        ("md", True, "ingest"),
        ("offline", False, "raw/ingest.duckdb"),
    ]
    assert found["changed"] == ["targets: md, offline", "developers: developers"]
    # Only what's given changes.
    found = call(admins, "update_local_development", threads=2).json()
    assert (found["threads"], len(found["targets"]), found["developers"]) == (2, 2, [role])
    assert call(client, "get_local_development").json()["threads"] == 2
    assert call(client, "update_local_development", threads=3).status_code == 403
    bad = {**own, "source_databases": [{"source": "nowhere"}]}
    for wrong in ({"targets": [bad]}, {"targets": [own, own]}, {"threads": 99}):
        assert call(admins, "update_local_development", **wrong).status_code == 400
    # Without targets it's off.
    assert call(admins, "update_local_development", targets=[]).json()["targets"] == []
    assert call(client, "get_local_profile").status_code == 404


def test_calls_are_rate_limited_per_token(app, admin, monkeypatch):
    browser, _ = admin
    monkeypatch.setattr(registry, "LIMITER", registry.RateLimiter(limit=2))
    client = agent(app, make_token(browser))
    assert call(client, "list_projects").status_code == 200
    assert call(client, "list_projects").status_code == 200
    limited = call(client, "list_projects")
    assert limited.status_code == 429 and int(limited.headers["retry-after"]) >= 1


def test_the_rate_limit_is_set_on_the_service_accounts_page(app, admin, sql):
    browser, _ = admin
    client = agent(app, make_token(browser))
    assert 'value="120"' in browser.get("/admin/service-accounts").text
    # An admin's change holds for the next call, from a token that already exists.
    saved = browser.post(
        "/admin/service-accounts/rate-limit", data={"api_rate_limit": "2"}, follow_redirects=False
    )
    assert saved.status_code == 303 and saved.headers["location"] == "/admin/service-accounts#rate-limit"
    assert [call(client, "list_projects").status_code for _ in range(3)] == [200, 200, 429]
    assert "At most 2 calls a minute per token." in browser.get("/api").text
    detail = sql.execute("select detail from audit_log where action = 'instance.api_rate_limit'").fetchone()
    assert detail["detail"] == {"from": 120, "to": 2}

    for wrong in ("0", "10001", "lots", "1.5"):
        refused = browser.post("/admin/service-accounts/rate-limit", data={"api_rate_limit": wrong})
        assert refused.status_code == 422 and "A whole number from 1 to 10,000." in refused.text
    operator = make_viewer(app, browser, "operator")
    assert (
        operator.post("/admin/service-accounts/rate-limit", data={"api_rate_limit": "500"}).status_code == 403
    )
    assert sql.execute("select api_rate_limit from instance").fetchone()["api_rate_limit"] == 2


# MCP


def mcp(app, token: str | None, steps):
    """Run `steps(client)` against /mcp with the SDK's own client, in the app's event loop."""
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    headers = {"Authorization": f"Bearer {token}"} if token else {}

    async def go():
        http = httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app.client.app), base_url=ORIGIN, headers=headers
        )
        async with http, Client(streamable_http_client(f"{ORIGIN}/mcp", http_client=http)) as client:
            return await steps(client)

    return app.client.portal.call(go)


def test_mcp_lists_the_tokens_tools_and_calls_them(app, admin, sql):
    browser, _ = admin
    job = setup(browser, sql)

    async def as_reader(client):
        listed = await client.list_tools()
        result = await client.call_tool("get_job", {"job_id": job})
        refused = await client.call_tool("run_job", {"job_id": job})
        return listed, result, refused

    listed, result, refused = mcp(app, make_token(browser), as_reader)
    tools = {t.name: t for t in listed.tools}
    assert "get_job" in tools and "run_job" not in tools
    assert tools["get_job"].annotations.read_only_hint is True
    assert result.structured_content["name"] == "Nightly" and not result.is_error
    assert refused.is_error and "don't allow run_job" in refused.content[0].text

    async def as_operator(client):
        tools = {t.name: t for t in (await client.list_tools()).tools}
        return tools, await client.call_tool("run_job", {"job_id": job})

    tools, started = mcp(app, make_token(browser, "Operator", "operate"), as_operator)
    assert tools["cancel_run"].annotations.destructive_hint is True
    assert (
        tools["run_job"].annotations.destructive_hint is False
        and tools["run_job"].annotations.open_world_hint
    )
    assert started.structured_content["status"] == "queued"


def test_mcp_refuses_a_request_without_a_token(app, admin):
    response = TestClient(app.client.app, base_url=ORIGIN).post(
        "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    )
    assert response.status_code == 401 and response.headers["www-authenticate"].startswith("Bearer")


def test_a_token_limited_to_some_projects_sees_nothing_of_the_others(app, admin, sql):
    from tests.test_projects import add_project

    browser, _ = admin
    job = setup(browser, sql)
    add_project(browser)
    other = sql.execute("select id, slug from projects where slug <> 'main'").fetchone()
    browser.post(
        f"/projects/{other['slug']}/environments", data={**ENV, "slug": "fin", "target_database": "fin_prod"}
    )
    other_job = sql.execute(
        'insert into jobs (environment_id, name, steps) select id, \'Theirs\', \'[{"kind": "dbt", "command": "build"}]\' from environments'
        " where slug = 'fin' returning id"
    ).fetchone()["id"]
    main = sql.execute("select id from projects where slug = 'main'").fetchone()["id"]

    # Limiting it needs a project ticked.
    unticked = browser.post(
        "/account/tokens", data={"label": "x", "control_scope": "operate", "expires": "30", "reach": "some"}
    )
    assert unticked.status_code == 422 and "Choose the projects" in unticked.text
    page = browser.post(
        "/account/tokens",
        data={
            "label": "Main only",
            "control_scope": "operate",
            "expires": "30",
            "reach": "some",
            "projects": [main],
        },
    )
    token = re.search(r'value="(duckbuild_[^"]+)"', page.text).group(1)
    client = agent(app, token)

    assert [p["slug"] for p in call(client, "list_projects").json()["projects"]] == ["main"]
    # With one project it can see, the project can be left out, as on a one-project instance.
    assert [e["slug"] for e in call(client, "list_environments").json()["environments"]] == ["prod"]
    assert call(client, "list_environments", project=other["slug"]).status_code == 404
    assert call(client, "get_job", job_id=other_job).status_code == 404
    assert call(client, "run_job", job_id=other_job).status_code == 404
    assert call(client, "run_job", job_id=job).status_code == 200
    # Its run is #1 there, as the token's run is in main: only main's can be read.
    theirs = runs.numbered(sql, runs.enqueue_job(sql, other_job, "manual"))["number"]
    assert call(client, "get_run", project=other["slug"], run=theirs).status_code == 404
    assert call(client, "get_run", project=other["slug"], run=theirs, wait_seconds=1).status_code == 404
    assert call(client, "cancel_run", project=other["slug"], run=theirs).status_code == 404
    assert [(r["number"], r["job"]) for r in call(client, "list_runs").json()["runs"]] == [(1, "Nightly")]
    # Connections show only those its projects use: here both projects share one, so it's listed once.
    assert [c["environments"] for c in call(client, "list_connections").json()["connections"]] == [1]

    row = browser.get("/account").text.split("Main only")[1].split("</tr>")[0]
    assert 'data-label="Reaches">Main<' in row
    # Once its projects are gone it reaches nothing, never everything.
    sql.execute("delete from api_token_projects")
    assert call(client, "list_projects").json()["projects"] == []


# What the semantic service answers, in the shapes it returns (see semantic/tests).
SEMANTIC_ANSWERS = {
    "list_metrics": {
        "metrics": [
            {
                "name": "revenue",
                "label": "Revenue",
                "description": "Total.",
                "type": "simple",
                "domains": ["sales"],
            }
        ],
        "total": 1,
        "next": None,
    },
    "get_dimensions": {
        "metrics": ["revenue"],
        "dimensions": [
            {
                "name": "metric_time",
                "label": None,
                "description": None,
                "type": "time_dimension",
                "grains": ["day", "month"],
            }
        ],
    },
    "get_entities": {
        "metrics": ["revenue"],
        "entities": [{"name": "customer", "description": "", "type": "foreign"}],
    },
    "query_metrics": {
        "columns": [{"name": "revenue", "type": "DOUBLE"}],
        "rows": [[120.0]],
        "row_count": 1,
        "truncated": False,
        "duration_ms": 4,
        "sql": "SELECT 1",
    },
    "get_metrics_compiled_sql": {"sql": "SELECT 1"},
    "get_dimension_values": {
        "dimension": "customer__region",
        "metrics": [],
        "values": ["CA", "US"],
        "truncated": False,
        "duration_ms": 3,
    },
    "list_saved_queries": {
        "saved_queries": [
            {
                "name": "revenue_by_region",
                "label": "Revenue by region",
                "description": None,
                "metrics": ["revenue"],
                "group_by": ["Dimension('customer__region')"],
                "where": [],
                "order_by": [],
                "limit": None,
            }
        ]
    },
    "query_saved_query": {
        "saved_query": "revenue_by_region",
        "metrics": ["revenue"],
        "columns": [{"name": "customer__region", "type": "VARCHAR"}, {"name": "revenue", "type": "DOUBLE"}],
        "rows": [["US", 120.0]],
        "row_count": 1,
        "truncated": False,
        "duration_ms": 5,
    },
}


def fake_semantic(monkeypatch, sent=None):
    """Stand in for the semantic service, which runs MetricFlow on another Python."""
    import json

    from duckbuild import semantic

    def transport(url, body, timeout):
        request = json.loads(body)
        if sent is not None:
            sent.append(request)
        return 200, json.dumps({"result": SEMANTIC_ANSWERS[request["op"]]}).encode()

    monkeypatch.setattr(semantic, "transport", transport)


def serve_semantic(sql, run_id, env_slug="prod"):
    """Turn on main's semantic layer for an environment, as built by `run_id`, with a minted token."""
    env = sql.execute("select id, connection_id from environments where slug = %s", (env_slug,)).fetchone()
    sql.execute(
        "update projects set semantic_environment_id = %s, semantic_connection_id = %s where slug = 'main'",
        (env["id"], env["connection_id"]),
    )
    sql.execute(
        "insert into environment_state (environment_id, run_id, git_sha) values (%s, %s, 'abc')"
        " on conflict (environment_id) do update set run_id = excluded.run_id",
        (env["id"], run_id),
    )
    sql.execute(
        "insert into semantic_tokens (connection_id, sealed, minted_from, expires_at, minted_at)"
        " select c.id, 'sealed'::bytea, c.token_secret_id, now() + interval '1 day', now() from connections c"
        " where c.id = %s",
        (env["connection_id"],),
    )


def answer_diff_queries(dsn: str, stop: threading.Event) -> None:
    """Stands in for the worker's thread: answers every page asked for with one row."""
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as conn:
        while not stop.wait(0.05):
            conn.execute(
                "update diff_queries set status = 'done', columns = '{id}', rows = '[[3]]', total = 1,"
                " answered_at = now() where status = 'requested'"
            )


def test_every_result_matches_its_output_schema(app, admin, sql, monkeypatch, tmp_path):
    """Every tool, for each kind of environment, returns what its schema says, so MCP clients can rely on it."""
    from jsonschema import Draft202012Validator

    browser, _ = admin
    with_raw_data(browser, sql)
    job = setup(browser, sql)
    browser.post(f"/jobs/{job}/schedules", data={"every": "cron", "cron": "0 6 * * *", "timezone": "UTC"})
    browser.post("/prod/recipients", data={"email": "team@example.com"})
    browser.post(f"{TAB}/developers", data={"grantee_type": "role", "grantee": "developers"})
    run = runs.enqueue_job(sql, job, "manual")
    sql.execute("insert into run_logs (run_id, seq, line) values (%s, 1, 'hello')", (run,))
    sql.execute(
        "insert into run_nodes (run_id, step, unique_id, resource_type, status, message, failures, execution_time)"
        " values (%(r)s, 1, 'model.shop.orders', 'model', 'success', null, null, 0.4),"
        " (%(r)s, 1, 'test.shop.nn.abc1234567', 'test', 'fail', 'Got 2', 2, 0.1)",
        {"r": run},
    )
    sql.execute(
        "insert into pull_requests (project_id, number, title, url, head_sha, state)"
        " values (1, 7, 'Add orders', 'https://github.com/acme/a/pull/7', 'abc', 'open')"
    )
    sql.execute("update runs set pr_number = 7, pr_sha = 'abc' where id = %s", (run,))
    schedule = sql.execute("select id from job_schedules").fetchone()["id"]
    flight = sql.execute(
        "insert into flights (environment_id, name, path, flight_id, version, deployed_at)"
        " select id, 'orders', 'flights/orders', gen_random_uuid(), 2, now() from environments where slug = 'ingest'"
        " returning id"
    ).fetchone()["id"]
    flight_run = sql.execute(
        "insert into flight_runs (flight_id, run_number, status, exit_code, started_at, ended_at, log)"
        " values (%s, 1, 'failed', 1, now(), now(), 'boom') returning id",
        (flight,),
    ).fetchone()["id"]
    created = browser.post(
        "/projects/main/environments",
        data={
            "name": "Guides",
            "slug": "guides",
            "ref_kind": "release",
            "connection_id": "1",
        },
        follow_redirects=False,
    )
    assert created.status_code == 303, created.text
    sql.execute(
        "insert into guides (environment_id, path, guide_id, title, topic, access, version, published_at)"
        " select id, 'revenue/nrr.md', gen_random_uuid(), 'Net revenue retention', 'revenue', 'organization', 1,"
        " now() from environments where slug = 'guides'"
    )
    created = browser.post(
        "/projects/main/environments",
        data={"name": "Dives", "slug": "dives", "ref_kind": "release", "connection_id": "1"},
        follow_redirects=False,
    )
    assert created.status_code == 303, created.text
    sql.execute(
        "insert into dives (environment_id, path, dive_id, title, access, status, version, published_at)"
        " select id, 'sales/pipeline', gen_random_uuid(), 'Pipeline', 'organization', 'ready', 3, now()"
        " from environments where slug = 'dives'"
    )
    diffs.store(
        sql,
        run,
        "compared",
        models=[
            {
                "unique_id": "model.shop.orders",
                "name": "orders",
                "change": "compared",
                "base_relation": ["shop", "main", "orders"],
                "head_relation": ["shop_pr_7", "main", "orders"],
                "primary_key": ["id"],
                "key_source": "unique test",
                "base_rows": 2,
                "head_rows": 3,
                "added_rows": 1,
                "removed_rows": 0,
                "changed_rows": 1,
                "matched_rows": 2,
                "columns": [{"name": "id", "base_type": "BIGINT", "head_type": "BIGINT", "changed": None}],
                "samples": {
                    "added": [{"id": 3}],
                    "changed": [{"key": {"id": 1}, "values": [{"column": "n", "base": 1, "head": 2}]}],
                },
            }
        ],
    )
    browser.post("/admin/connections", data={"name": "Spare", "username": "spare_sa"})
    client = agent(app, make_token(browser, scope="admin", query=True))
    fake_semantic(monkeypatch)
    # Docs for production, where the worker would put them.
    from tests.test_docs import build

    env_id = sql.execute("select id from environments where slug = 'prod'").fetchone()["id"]
    built, _ = build(tmp_path)
    (tmp_path / "docs" / str(env_id)).mkdir(parents=True)
    built.rename(tmp_path / "docs" / str(env_id) / "one")
    sql.execute("insert into docs_sites (environment_id, build) values (%s, 'one')", (env_id,))
    state = app.client.app.state
    state.settings = replace(state.settings, artifacts_dir=tmp_path)
    serve_semantic(sql, run)
    calls = [
        ("list_metrics", {}),
        ("get_dimensions", {"metrics": ["revenue"]}),
        ("get_entities", {"metrics": ["revenue"]}),
        ("query_metrics", {"metrics": ["revenue"]}),
        ("get_metrics_compiled_sql", {"metrics": ["revenue"]}),
        ("get_dimension_values", {"dimension": "customer__region"}),
        ("list_saved_queries", {}),
        ("query_saved_query", {"name": "revenue_by_region"}),
        ("list_projects", {}),
        ("list_docs", {}),
        ("get_docs_page", {"path": "models/orders/"}),
        ("get_docs_page", {"path": "metrics/revenue/"}),
        ("get_pages_guide", {}),
        ("get_flights_guide", {}),
        ("get_guides_guide", {}),
        ("get_dives_guide", {}),
        ("get_development_guide", {}),
        ("list_environments", {}),
        *[("get_environment", {"environment": slug}) for slug in ("prod", "ingest", "guides", "dives")],
        ("get_local_development", {}),
        ("get_local_profile", {}),
        ("list_connections", {}),
        ("list_jobs", {}),
        ("get_job", {"job_id": job}),
        ("list_runs", {}),
        ("get_run", {"run": run}),
        ("get_run_log", {"run": run}),
        ("get_run_results", {"run": run}),
        ("get_run_results", {"run": run, "name": "orders"}),
        ("get_run_artifacts", {"run": run}),
        ("get_ci_report", {"pull_request": 7}),
        ("get_data_diff", {"run": run}),
        ("get_data_diff", {"run": run, "model": "orders"}),
        ("query_data_diff", {"run": run, "model": "orders", "kind": "added"}),
        ("save_data_diff", {"run": run}),
        ("pause_job", {"job_id": job}),
        ("resume_job", {"job_id": job}),
        ("pause_schedules", {"job_id": job}),
        ("resume_schedules", {"job_id": job}),
        ("pause_schedule", {"schedule_id": schedule}),
        ("resume_schedule", {"schedule_id": schedule}),
        ("run_job", {"job_id": job}),
        ("run_command", {"environment": "prod", "command": "build --select orders+"}),
        ("cancel_run", {"run": run}),
        ("rerun_run", {"run": run}),
        (
            "create_job",
            {
                "environment": "prod",
                "name": "Hourly",
                "steps": ["build"],
                "schedules": [{"cron": "0 * * * *"}],
            },
        ),
        ("update_job", {"job_id": job, "name": "Nightly build"}),
        ("update_environment", {"environment": "prod", "schema": "prod"}),
        ("list_flights", {"environment": "ingest"}),
        ("list_flight_runs", {"environment": "ingest", "flight": "orders"}),
        ("set_flight_schedule", {"environment": "ingest", "flight": "orders", "cron": "0 6 * * *"}),
        (
            "set_flight_cadence",
            {"environment": "ingest", "flight": "orders", "every": "daily", "from_hour": 6},
        ),
        ("pause_flight_schedule", {"environment": "ingest", "flight": "orders"}),
        ("resume_flight_schedule", {"environment": "ingest", "flight": "orders"}),
        ("delete_flight_schedule", {"environment": "ingest", "flight": "orders"}),
        ("get_flight_run", {"flight_run_id": flight_run}),
        ("deploy_flights", {"environment": "ingest"}),
        ("preview_flights_deploy", {"environment": "ingest"}),
        ("run_flight", {"environment": "ingest", "flight": "orders"}),
        ("cancel_flight_run", {"flight_run_id": flight_run}),
        ("list_guides", {"environment": "guides"}),
        ("publish_guides", {"environment": "guides"}),
        ("list_dives", {"environment": "dives"}),
        ("publish_dives", {"environment": "dives"}),
        ("refresh_docs", {"environment": "prod"}),
        ("update_environment", {"environment": "guides", "follows": "branch", "ref_name": "main"}),
        ("update_local_development", {"threads": 2}),
        ("get_version", {}),
        ("get_updates", {}),
        ("install_update", {}),
        # Last, since they take things away.
        (
            "import_project",
            {
                "file": {
                    "duckbuild": 2,
                    "project": {
                        "slug": "empty",
                        "name": "Empty",
                        "repo_url": "https://github.com/acme/empty.git",
                    },
                }
            },
        ),
        ("move_to_environment", {"environment": "guides", "what": "guides", "to": "dives"}),
        ("delete_project", {"project": "empty", "confirm": "empty"}),
        ("delete_job", {"job_id": job, "confirm": "Nightly build"}),
        ("delete_environment", {"environment": "guides", "confirm": "guides"}),
        ("delete_connection", {"connection": "Spare", "confirm": "Spare"}),
    ]
    assert {name for name, _ in calls} == set(registry.REGISTRY), "every tool is checked"
    sql.execute("update instance set updater_seen_at = now()")
    sql.execute(
        "update data_diffs set saved_to = 'shop_pr_7.duckbuild_diff', saved_tables = '{orders__added}'"
        " where run_id = %s",
        (run,),
    )
    stop = threading.Event()
    answerer = threading.Thread(target=answer_diff_queries, args=(sql.info.dsn, stop), daemon=True)
    answerer.start()
    for name, args in calls:
        if name == "move_to_environment":
            # Guides move only within a connection, and not under a publish that's waiting.
            sql.execute("update runs set status = 'cancelled' where status = 'queued'")
            sql.execute(
                "update environments set connection_id = (select connection_id from environments where slug = 'guides')"
                " where slug = 'dives'"
            )
        response = call(client, name, **args)
        assert response.status_code == 200, (name, response.text)
        schema = registry.REGISTRY[name].output_schema
        Draft202012Validator.check_schema(schema)
        errors = [
            f"{'.'.join(map(str, e.absolute_path))}: {e.message}"
            for e in Draft202012Validator(schema).iter_errors(response.json())
        ]
        assert not errors, (name, args, errors)
    stop.set()
    answerer.join(5)


def test_the_reference_page_lists_every_tool(app, admin):
    browser, _ = admin
    viewer = make_viewer(app, browser)
    page = viewer.get("/api")
    assert page.status_code == 200
    for name in registry.REGISTRY:
        assert f'id="{name}"' in page.text, name
    # Examples call the JSON API with the token from the shell, and the arguments a tool requires.
    assert "/api/v1/jobs/{job_id}" in page.text and "curl http://testserver/api/v1/jobs/12" in page.text
    assert "lines[].text" in page.text and "Untrusted" in page.text
    assert "(not for your role)" in page.text  # A viewer can't make operate or admin tokens.
    # Which scopes each role's tokens can have, a person's or a service account's.
    assert "Who Can Make Tokens" in page.text and 'Viewer <span class="muted">(your role)</span>' in page.text
    assert '<td data-label="Scopes">Query Metrics, Read</td>' in page.text
    assert "Query Metrics, Read, Operate, Admin" in page.text
    assert (
        'href="/admin/service-accounts"' not in page.text
        and 'href="/admin/service-accounts"' in browser.get("/api").text
    )
    assert app.browser().get("/api", follow_redirects=False).status_code == 303
    assert 'href="/api"' in browser.get("/account").text

    # The same reference, as Markdown for the copy button: every tool, its route, and untrusted fields marked.
    markdown = page.text.split('class="reference-markdown"')[1].split("</textarea>")[0]
    assert "# Duckbuild API" in markdown and "Copy as Markdown" in page.text
    for name in registry.REGISTRY:
        assert f"MCP tool `{name}`" in markdown, name
    assert "`GET /api/v1/projects/{project}/runs`" in markdown and "`lines[].text` (untrusted)" in markdown
    # Backticks in a description are code on the page and stay backticks in the Markdown.
    assert "<code>next</code>" in page.text and "Pass the returned `next`" in markdown
    assert "| Operator | Query Metrics, Read, Operate |" in markdown


def test_the_json_api_names_resources_by_path(app, admin, sql):
    browser, _ = admin
    job = setup(browser, sql)
    client = agent(app, make_token(browser, scope="operate"))
    routes = client.get("/api/v1").json()["routes"]
    assert {k: next(r for r in routes if r["name"] == "list_runs")[k] for k in ("method", "path")} == {
        "method": "GET",
        "path": "/api/v1/projects/{project}/runs",
    }
    assert [p["slug"] for p in client.get("/api/v1/projects").json()["projects"]] == ["main"]
    assert client.get(f"/api/v1/jobs/{job}").json()["name"] == "Nightly"
    run = client.post(f"/api/v1/jobs/{job}/runs").json()["run"]
    # Filters go in the query string, typed by what the tool takes.
    assert (
        client.get("/api/v1/projects/main/runs", params={"status": "queued", "limit": 5}).json()["total"] == 1
    )
    assert client.get("/api/v1/projects/main/runs", params={"limit": "five"}).status_code == 400
    assert client.get(f"/api/v1/projects/main/runs/{run}/log", params={"tail": 10}).status_code == 200

    wrong = client.put("/api/v1/projects")
    assert (
        wrong.status_code == 405
        and wrong.headers["allow"] == "GET, POST"
        and wrong.json()["error"]["kind"] == "method"
    )
    missing = client.get("/api/v1/nothing/here")
    assert missing.status_code == 404 and "GET /api/v1 lists the routes" in missing.json()["error"]["message"]
    assert client.get("/api/v1/projects/main/environments/nope").status_code == 404
    # What the path names can't be overridden by the body.
    clash = client.post(f"/api/v1/projects/main/runs/{run}/cancel", json={"run": 1})
    assert clash.status_code == 400 and "come from the path" in clash.json()["error"]["message"]


MANIFEST = {
    "nodes": {
        "model.shop.orders": {
            "name": "orders",
            "resource_type": "model",
            "original_file_path": "models/orders.sql",
            "database": "shop",
            "schema": "main",
            "alias": "orders",
            "config": {"materialized": "table"},
            "raw_code": "select * from {{ source('raw', 'orders') }}",
            "compiled_code": "select * from raw.main.orders",
            "depends_on": {"nodes": ["source.shop.raw.orders"], "macros": []},
            "columns": {"id": {"name": "id", "data_type": "bigint", "description": "The order."}},
        },
        "model.shop.revenue": {"name": "revenue", "resource_type": "model"},
        "test.shop.unique_orders_id.abc": {"name": "unique_orders_id", "resource_type": "test"},
    },
    "sources": {
        "source.shop.raw.orders": {
            "name": "orders",
            "source_name": "raw",
            "resource_type": "source",
            "relation_name": '"raw"."main"."orders"',
        }
    },
    "child_map": {"model.shop.orders": ["model.shop.revenue", "test.shop.unique_orders_id.abc"]},
}


def test_run_artifacts_are_listed_queried_by_node_and_downloaded(app, admin, sql, tmp_path):
    import json
    from dataclasses import replace

    browser, _ = admin
    job = setup(browser, sql)
    run = runs.enqueue_job(sql, job, "manual")
    state = app.client.app.state
    state.settings = replace(state.settings, artifacts_dir=tmp_path)
    kept = tmp_path / "runs" / str(run)
    (kept / "steps" / "1").mkdir(parents=True)
    (kept / "metadata").mkdir()
    (kept / "manifest.json").write_text(json.dumps(MANIFEST))
    (kept / "run_results.json").write_text(json.dumps({"results": []}))
    (kept / "steps" / "1" / "run_results.json").write_text(json.dumps({"results": []}))
    (kept / "metadata" / "nodes.parquet").write_bytes(b"PAR1")
    (tmp_path / "secret.json").write_text("{}")
    client = agent(app, make_token(browser))

    listed = call(client, "get_run_artifacts", run=run).json()
    assert [a["path"] for a in listed["artifacts"]] == [
        "manifest.json",
        "run_results.json",
        "metadata/nodes.parquet",
        "steps/1/run_results.json",
    ]

    node = call(client, "get_run_artifacts", run=run, node="orders").json()
    assert node["node"]["unique_id"] == "model.shop.orders"
    assert node["node"]["compiled_code"] == "select * from raw.main.orders"
    assert node["node"]["relation"] == "shop.main.orders"
    assert node["node"]["referenced_by"] == ["model.shop.revenue"]
    assert node["node"]["tests"] == [
        {"unique_id": "test.shop.unique_orders_id.abc", "name": "unique_orders_id"}
    ]
    assert node["other_matches"] == ["source.shop.raw.orders"], "a source of the same name comes after"
    assert "node" in node["untrusted"]["fields"]
    source = call(client, "get_run_artifacts", run=run, node="raw.orders").json()["node"]
    assert source["type"] == "source" and source["relation"] == "raw.main.orders"

    content = call(client, "get_run_artifacts", run=run, artifact="steps/1/run_results.json").json()
    assert content["content"] == {"results": []}
    assert call(client, "get_run_artifacts", run=run, artifact="metadata/nodes.parquet").status_code == 400
    assert call(client, "get_run_artifacts", run=run, artifact="../../secret.json").status_code == 404
    assert call(client, "get_run_artifacts", run=run, node="nothing").status_code == 404

    download = browser.get(f"/main/runs/{run}/artifacts/manifest.json")
    assert download.status_code == 200 and download.json() == MANIFEST
    assert "attachment" in download.headers["content-disposition"]
    assert browser.get(f"/main/runs/{run}/artifacts/..%2F..%2Fsecret.json").status_code == 404
    page = browser.get(f"/main/runs/{run}").text
    assert f'href="/main/runs/{run}/artifacts/metadata/nodes.parquet"' in page
    viewer = make_viewer(app, browser, "viewer")
    assert viewer.get(f"/main/runs/{run}/artifacts/manifest.json").status_code in (403, 404)


def test_an_environment_that_builds_elsewhere_forgets_its_last_build(app, admin, sql):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    browser.post("/admin/connections", data={"name": "Other", "username": "other_sa"})
    other = sql.execute("select id from connections where name = 'Other'").fetchone()["id"]

    def remembered(send) -> bool:
        """Whether a build recorded just before is still there after."""
        sql.execute(
            "with r as (insert into runs (project_id, environment_id, trigger, status)"
            " select project_id, id, 'manual', 'success' from environments returning id, environment_id)"
            " insert into environment_state (environment_id, run_id) select environment_id, id from r"
            " on conflict (environment_id) do update set run_id = excluded.run_id"
        )
        response = send()
        assert response.status_code in (200, 303), response.text
        return sql.execute("select 1 from environment_state").fetchone() is not None

    def save(**values):
        return browser.post("/main/prod", data={**ENV, **values}, follow_redirects=False)

    assert remembered(lambda: save(name="Live"))
    assert not remembered(lambda: save(connection_id=str(other)))
    assert not remembered(lambda: save(connection_id=str(other), target_database="analytics_live"))
    client = agent(app, make_token(browser, scope="admin"))
    assert remembered(lambda: call(client, "update_environment", environment="prod", for_viewers=True))
    assert not remembered(lambda: call(client, "update_environment", environment="prod", schema="live"))

    def rename(**values):
        return browser.post(f"/admin/connections/{other}", data=values, follow_redirects=False)

    assert remembered(lambda: rename(name="Another", username="other_sa"))
    assert not remembered(lambda: rename(name="Another", username="new_sa"))


def test_agents_know_the_instance_by_its_name(app, admin, sql):
    browser, _ = admin
    sql.execute("update instance set name = 'Acme Data'")
    token = make_token(browser)
    page = html.unescape(
        browser.post(
            "/account/tokens", data={"label": "Laptop", "control_scope": "read", "expires": "90"}
        ).text
    )
    assert "claude mcp add --scope user --transport http acme-data " in page
    assert "claude mcp add --transport http acme-data " in page and "--scope project" not in page

    async def look(client):
        tools = {t.name: t for t in (await client.list_tools()).tools}
        guide = await client.call_tool("get_flights_guide", {})
        return (client.server_info, client.instructions), tools, guide

    hello, tools, guide = mcp(app, token, look)
    about = hello[0]
    assert about.name == "acme-data" and about.title == "Acme Data"
    assert about.website_url and about.website_url.endswith("/") and about.version
    assert about.icons and [i.sizes for i in about.icons] == [["192x192"], ["512x512"]]
    icon = agent(app, token).get(about.icons[0].src.removeprefix(about.website_url.rstrip("/")))
    assert icon.status_code == 200 and icon.headers["content-type"] == "image/png"
    assert hello[1].startswith("Acme Data runs dbt on MotherDuck with Duckbuild.")
    assert tools["get_flights_guide"].description.startswith("What Acme Data reads from a flight")
    assert (
        "{{app}}" not in guide.structured_content["guide"]
        and "Acme Data" in guide.structured_content["guide"]
    )
    # The product keeps its own name where it's meant.
    assert "new version of Duckbuild" in tools["get_updates"].description

    routes = agent(app, token).get("/api/v1").json()["routes"]
    assert not any("{{app}}" in str(r) for r in routes)
    reference = browser.get("/api").text
    assert "{{app}}" not in reference and "What Acme Data reads" in reference
    resource = agent(app, token).get("/.well-known/oauth-protected-resource/mcp").json()
    assert resource["resource_name"] == "Acme Data"

    # Renamed again, the server follows at once.
    sql.execute("update instance set name = 'Duckbuild'")
    hello, _, _ = mcp(app, token, look)
    assert (
        hello[0].name == "duckbuild"
        and hello[0].title == "Duckbuild"
        and hello[1].startswith("Duckbuild runs dbt on MotherDuck.")
    )


def test_the_account_page_opens_on_api_and_agents(admin):
    browser, _ = admin
    page = browser.get("/account").text
    tabs = page.split('<nav class="tabs" aria-label="Account">')[1].split("</nav>")[0]
    assert tabs.index("API &amp; Agents") < tabs.index("Local Development") < tabs.index("Notifications")
    assert tabs.index("Notifications") < tabs.index("Passkeys") and 'id="api-tokens"' in page
    # Its earlier address still works, anchors and all, since the browser keeps the fragment across the redirect.
    moved = browser.get("/account/api", follow_redirects=False)
    assert moved.status_code == 308 and moved.headers["location"] == "/account"
