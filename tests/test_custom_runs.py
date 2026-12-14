"""Run Command: one dbt command, run once in a dbt environment without a job."""

import re

from duckbuild import operations, runs
from tests.test_api import agent, call, make_token
from tests.test_environments import ENV
from tests.test_runs_web import make_viewer
from tests.test_worker import log_text, make_env, make_job, printed_attachments, run_row


def _prod(browser, sql) -> int:
    browser.post("/projects/main/environments", data=ENV)
    return sql.execute("select id from environments where slug = 'prod'").fetchone()["id"]


def test_an_operator_runs_a_command_and_lands_on_its_run(app, admin, sql):
    browser, _ = admin
    env_id = _prod(browser, sql)
    operator = make_viewer(app, browser, "operator")
    response = operator.post(
        "/runs/command",
        data={"command": "dbt build  --select 'tag:daily' +orders", "environment": env_id, "defer_to": ""},
        follow_redirects=False,
    )
    assert response.status_code == 303
    run = sql.execute("select id, job_id, custom, trigger, defer_environment_id from runs").fetchone()
    assert response.headers["location"] == f"/runs/{run['id']}"
    assert run | {"id": 0} == {
        "id": 0,
        "job_id": None,
        "custom": True,
        "trigger": "manual",
        "defer_environment_id": None,
    }
    steps = sql.execute("select args from run_steps where run_id = %s", (run["id"],)).fetchall()
    assert steps == [{"args": ["build", "--select", "tag:daily", "+orders"]}]
    # It names itself after its command, in monospace.
    assert (
        '<span class="run-command">dbt build --select tag:daily +orders</span>'
        in operator.get(f"/runs/{run['id']}").text
    )
    assert (
        '<span class="run-command">dbt build --select tag:daily +orders</span>' in operator.get("/runs").text
    )
    entry = sql.execute("select detail from audit_log where action = 'run.start'").fetchone()["detail"]
    assert entry == {"command": "build --select tag:daily +orders"}


def test_a_command_is_checked_like_a_step(app, admin, sql):
    browser, _ = admin
    env_id = _prod(browser, sql)
    # htmx gets the form back with what to fix; without it, a page with the form.
    sent = {"command": "build --target dev", "environment": env_id}
    fragment = browser.post("/runs/command", data=sent, headers={"HX-Request": "true"})
    assert fragment.status_code == 422 and "Remove --target" in fragment.text and "<html" not in fragment.text
    assert 'value="build --target dev"' in fragment.text
    page = browser.post("/runs/command", data={**sent, "command": "system"})
    assert (
        page.status_code == 422
        and "can&#39;t run in a job" in page.text
        and "<h1>Run Command</h1>" in page.text
    )
    assert (
        browser.post("/runs/command", data={**sent, "command": "build", "environment": "999"}).status_code
        == 422
    )
    assert (
        browser.post("/runs/command", data={**sent, "command": "build", "defer_to": "999"}).status_code == 422
    )
    assert sql.execute("select count(*) as n from runs").fetchone()["n"] == 0

    queued = browser.post("/runs/command", data={**sent, "command": "build"}, headers={"HX-Request": "true"})
    assert queued.headers["HX-Redirect"].startswith("/runs/")


def test_viewers_cant_run_a_command_or_see_it_offered(app, admin, sql):
    browser, _ = admin
    env_id = _prod(browser, sql)
    viewer = make_viewer(app, browser)
    assert viewer.post("/runs/command", data={"command": "build", "environment": env_id}).status_code == 403
    assert 'id="run-command"' not in viewer.get("/").text
    assert "#run-command" not in viewer.get("/palette").text

    operator = make_viewer(app, browser, "operator")
    for path in ("/jobs", "/prod"):
        page = operator.get(path).text
        assert 'popovertarget="run-command"' in page and 'id="run-command"' in page
    assert 'href="#run-command"' in operator.get("/palette").text
    # The sheet starts on the environment the page is about, and so does the palette's `!` command mode.
    page = operator.get("/prod").text
    assert page.count(f'<option value="{env_id}" selected>') == 1
    assert re.search(rf'<button type="button" value="{env_id}"[^>]* aria-current="true">', page)
    assert 'class="palette-environment"' in page and 'class="palette-chip"' in page
    # Its key cap in the menu says `!` runs one in the palette.
    assert "<kbd>!</kbd>" in operator.get("/palette").text
    # A viewer's palette has no command mode.
    assert "palette-environment" not in viewer.get("/").text


def test_a_custom_run_defers_where_it_was_told_and_reruns_the_same(worker, sql, keys, admin):
    browser, _ = admin
    env_id = make_env(sql, keys)
    ci_id = make_env(sql, keys, slug="ci")
    first = runs.enqueue_job(sql, make_job(sql, env_id), "manual")
    worker.run_once()

    user = sql.execute("select id from users").fetchone()["id"]
    run_id = operations.run_command(sql, ci_id, "build --select orders+", env_id, user)
    worker.run_once()
    run = run_row(sql, run_id)
    assert run["status"] == "success" and run["defer_run_id"] == first
    assert f"$ dbt build --select orders+ --target ci --state <run {first}> --defer" in log_text(sql, run_id)
    assert {"path": "md:analytics_prod", "alias": "analytics_prod"} in printed_attachments(sql, run_id)

    browser.post(f"/runs/{run_id}/rerun")
    again = sql.execute(
        "select id, custom, defer_environment_id, environment_id from runs order by id desc limit 1"
    ).fetchone()
    assert again["id"] != run_id and again["custom"] and again["defer_environment_id"] == env_id
    assert again["environment_id"] == ci_id
    assert ["build", "--select", "orders+"] in [
        s["args"] for s in sql.execute("select args from run_steps where run_id = %s", (again["id"],))
    ]

    # A run whose job was deleted still can't be: there's no job to say how.
    sql.execute("delete from jobs")
    assert "deleted" in browser.post(f"/runs/{first}/rerun").text


def test_an_agent_runs_a_command(app, admin, sql):
    browser, _ = admin
    _prod(browser, sql)
    client = agent(app, make_token(browser, "Operator", "operate"))
    started = call(client, "run_command", environment="prod", command="dbt run -s orders", defer_to="prod")
    assert started.status_code == 200, started.text
    body = started.json()
    assert body["command"] == "dbt run -s orders" and body["status"] == "queued"
    run = sql.execute(
        "select custom, defer_environment_id from runs where id = %s", (body["run_id"],)
    ).fetchone()
    assert run["custom"] and run["defer_environment_id"] is not None
    refused = call(client, "run_command", environment="prod", command="build --profile x")
    assert refused.status_code >= 400 and "--profile" in refused.json()["error"]["message"]
    assert (
        call(client, "run_command", environment="prod", command="build", defer_to="nope").status_code >= 400
    )
