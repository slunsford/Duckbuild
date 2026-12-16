"""Run Command: one dbt command, run once in a dbt environment without a job."""

import re

from duckbuild import operations, runs
from tests.test_api import agent, call, make_token
from tests.test_environments import ENV
from tests.test_runs_web import make_viewer
from tests.test_worker import log_text, make_env, make_job, run_row


def _prod(browser, sql) -> int:
    browser.post("/projects/main/environments", data=ENV)
    return sql.execute("select id from environments where slug = 'prod'").fetchone()["id"]


def test_an_operator_runs_a_command_and_lands_on_its_run(app, admin, sql):
    browser, _ = admin
    env_id = _prod(browser, sql)
    operator = make_viewer(app, browser, "operator")
    response = operator.post(
        "/runs/command",
        data={"command": "dbt build  --select 'tag:daily' +orders", "environment": env_id},
        follow_redirects=False,
    )
    assert response.status_code == 303
    run = sql.execute("select id, job_id, custom, trigger from runs").fetchone()
    assert response.headers["location"] == f"/main/runs/{run['id']}"
    assert run | {"id": 0} == {
        "id": 0,
        "job_id": None,
        "custom": True,
        "trigger": "manual",
    }
    steps = sql.execute("select args from run_steps where run_id = %s", (run["id"],)).fetchall()
    assert steps == [{"args": ["build", "--select", "tag:daily", "+orders"]}]
    # It names itself after its command, in monospace.
    assert (
        '<span class="run-command">dbt build --select tag:daily +orders</span>'
        in operator.get(f"/main/runs/{run['id']}").text
    )
    assert (
        '<span class="run-command">dbt build --select tag:daily +orders</span>' in operator.get("/runs").text
    )
    entry = sql.execute("select detail from audit_log where action = 'run.start'").fetchone()["detail"]
    assert entry == {"command": "build --select tag:daily +orders"}


def test_a_command_is_checked_like_a_step(app, admin, sql):
    browser, _ = admin
    env_id = _prod(browser, sql)
    sent = {"command": "build --target dev", "environment": env_id}
    refused = browser.post("/runs/command", data=sent, headers={"HX-Request": "true"})
    assert refused.status_code == 422 and "Remove --target" in refused.text and "<" not in refused.text
    assert "can't run in a job" in browser.post("/runs/command", data={**sent, "command": "system"}).text
    elsewhere = browser.post("/runs/command", data={**sent, "command": "build", "environment": "999"})
    assert elsewhere.status_code == 422 and "environment" in elsewhere.text
    assert sql.execute("select count(*) as n from runs").fetchone()["n"] == 0

    queued = browser.post("/runs/command", data={**sent, "command": "build"}, headers={"HX-Request": "true"})
    assert queued.headers["HX-Redirect"].startswith("/main/runs/")


def test_viewers_cant_run_a_command_or_see_it_offered(app, admin, sql):
    browser, _ = admin
    env_id = _prod(browser, sql)
    viewer = make_viewer(app, browser)
    assert viewer.post("/runs/command", data={"command": "build", "environment": env_id}).status_code == 403
    assert "data-command-mode" not in viewer.get("/palette").text

    operator = make_viewer(app, browser, "operator")
    assert "data-command-mode" in operator.get("/palette").text
    # `!` in the palette starts on the environment the page is about.
    page = operator.get("/prod").text
    assert re.search(rf'<button type="button" value="{env_id}"[^>]* aria-current="true">', page)
    assert 'class="palette-environment"' in page and 'class="palette-chip"' in page
    # Its key cap in the menu says `!` runs one in the palette.
    assert "<kbd>!</kbd>" in operator.get("/palette").text
    # A viewer's palette has no command mode.
    assert "palette-environment" not in viewer.get("/").text


def test_a_custom_run_defers_to_its_own_environment_and_reruns_the_same(worker, sql, keys, admin):
    browser, _ = admin
    env_id = make_env(sql, keys)
    first = runs.enqueue_job(sql, make_job(sql, env_id), "manual")
    worker.run_once()

    user = sql.execute("select id from users").fetchone()["id"]
    run_id = operations.run_command(sql, env_id, "build --select state:modified+", user)
    worker.run_once()
    run = run_row(sql, run_id)
    assert run["status"] == "success" and run["defer_run_id"] == first
    assert f"--state <run {first}> --defer" in log_text(sql, run_id)
    # One that compares with nothing builds where everything already is.
    plain = operations.run_command(sql, env_id, "build --select orders+", user)
    worker.run_once()
    assert run_row(sql, plain)["defer_run_id"] is None and "--defer" not in log_text(sql, plain)

    browser.post(f"/main/runs/{run_id}/rerun")
    again = sql.execute("select id, custom, environment_id from runs order by id desc limit 1").fetchone()
    assert again["id"] != run_id and again["custom"] and again["environment_id"] == env_id
    assert ["build", "--select", "state:modified+"] in [
        s["args"] for s in sql.execute("select args from run_steps where run_id = %s", (again["id"],))
    ]

    # A run whose job was deleted still can't be: there's no job to say how.
    sql.execute("delete from jobs")
    assert "deleted" in browser.post(f"/main/runs/{first}/rerun").text


def test_an_agent_runs_a_command(app, admin, sql):
    browser, _ = admin
    _prod(browser, sql)
    client = agent(app, make_token(browser, "Operator", "operate"))
    started = call(client, "run_command", environment="prod", command="dbt run -s orders")
    assert started.status_code == 200, started.text
    body = started.json()
    assert body["command"] == "dbt run -s orders" and body["status"] == "queued"
    assert sql.execute("select custom from runs where number = %s", (body["run"],)).fetchone()["custom"]
    refused = call(client, "run_command", environment="prod", command="build --profile x")
    assert refused.status_code >= 400 and "--profile" in refused.json()["error"]["message"]
