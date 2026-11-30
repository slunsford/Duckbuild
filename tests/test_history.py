"""Run history copied to the duck_wrangler database in MotherDuck, as the project's chosen connection."""

import duckdb
import pytest

from duck_wrangler import runs
from duck_wrangler.worker import history as history_work
from duck_wrangler.worker.errors import RunError
from tests.test_environments import ENV
from tests.test_portable import export
from tests.test_worker import TOKEN, make_env, make_job, run_row


@pytest.fixture
def duck():
    conn = duckdb.connect()
    conn.execute("attach ':memory:' as duck_wrangler")
    yield conn
    conn.close()


def test_finished_runs_are_copied_once_with_their_steps_and_results(worker, sql, keys, repo, duck):
    env_id = make_env(sql, keys)
    job = make_job(sql, env_id, steps=["seed", "build"])
    first = runs.enqueue_job(sql, job, "manual")
    assert worker.run_once()
    assert run_row(sql, first)["status"] == "success"
    waiting = runs.enqueue_job(sql, job, "manual")

    tokens = []

    def copy(token, batch, work_dir):
        tokens.append(token)
        history_work.write(duck, batch, "duck_wrangler")

    worker.copy_history = copy
    assert history_work.copy_pending(worker) == 0, "off until a connection is chosen"
    connection = sql.execute("select connection_id from environments where id = %s", (env_id,)).fetchone()
    sql.execute("update projects set history_connection_id = %s", (connection["connection_id"],))

    assert history_work.copy_pending(worker) == 1
    assert tokens == [TOKEN]
    row = duck.execute(
        "select run_id, project, environment, job, status, kind, trigger from duck_wrangler.runs"
    ).fetchall()
    assert row == [(first, "main", "prod", "Nightly", "success", "dbt", "manual")]
    assert duck.execute(
        "select position, command, status from duck_wrangler.run_steps order by 1"
    ).fetchall() == [
        (1, "dbt seed", "success"),
        (2, "dbt build", "success"),
    ]
    nodes = duck.execute(
        "select step, unique_id, status, seconds from duck_wrangler.run_nodes order by step, unique_id"
    ).fetchall()
    assert ("2", "model.analytics.orders", "success", 1.5) in [
        (str(s), u, st, sec) for s, u, st, sec in nodes
    ]

    # Nothing new: nothing copied. A queued run waits until it finishes.
    assert history_work.copy_pending(worker) == 0
    assert worker.run_once()
    assert history_work.copy_pending(worker) == 1
    assert [r[0] for r in duck.execute("select run_id from duck_wrangler.runs order by 1").fetchall()] == [
        first,
        waiting,
    ]

    # Choosing the connection again copies everything again, replacing rather than doubling it.
    sql.execute("update runs set history_copied_to = null")
    assert history_work.copy_pending(worker) == 2
    assert duck.execute("select count(*) from duck_wrangler.runs").fetchone() == (2,)
    assert duck.execute("select count(*) from duck_wrangler.run_steps").fetchone() == (4,)


def test_a_failed_copy_is_kept_and_tried_again_later(worker, sql, keys, repo):
    env_id = make_env(sql, keys)
    runs.enqueue_job(sql, make_job(sql, env_id), "manual")
    assert worker.run_once()
    sql.execute("update projects set history_connection_id = (select connection_id from environments)")

    def broken(token, batch, work_dir):
        raise RunError("Couldn't write to duck_wrangler: no permission")

    worker.copy_history = broken
    assert history_work.copy_pending(worker) == 0
    project = sql.execute("select history_error, history_error_at from projects").fetchone()
    assert project["history_error"] == "Couldn't write to duck_wrangler: no permission"

    called = []
    worker.copy_history = lambda *a: called.append(a)
    assert history_work.copy_pending(worker) == 0 and not called, "it waits a few minutes before trying again"
    sql.execute("update projects set history_error_at = now() - interval '10 minutes'")
    assert history_work.copy_pending(worker) == 1 and called
    assert sql.execute("select history_error from projects").fetchone()["history_error"] is None


def test_an_admin_chooses_the_connection_on_the_projects_edit_page(admin, sql):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    assert "Kept in Duck Wrangler only" in browser.get("/admin/projects/main").text
    form = browser.get("/admin/projects/main/edit").text
    assert 'name="history_connection_id"' in form

    connection = sql.execute("select id from connections").fetchone()["id"]
    project = sql.execute("select * from projects where slug = 'main'").fetchone()
    data = {k: project[k] for k in ("name", "slug", "repo_url", "dbt_project_dir", "pages_dir")}
    saved = browser.post("/admin/projects/main", data=data | {"history_connection_id": str(connection)})
    assert saved.status_code == 200, saved.text
    assert (
        sql.execute("select history_connection_id from projects").fetchone()["history_connection_id"]
        == connection
    )
    page = browser.get("/admin/projects/main").text
    assert "<code>duck_wrangler</code> as Prod writer" in page
    audit = sql.execute("select detail from audit_log where action = 'project.run_history'").fetchone()
    assert audit["detail"] == {"connection": {"from": None, "to": "Prod writer"}}

    assert export(browser)["run_history"] == {"connection": "Prod writer"}

    # A connection can't be deleted while history goes to it.
    browser.post(
        "/admin/connections", data={"name": "History", "service_account": "history_sa", "token": "md_x_1234"}
    )
    other = sql.execute("select id from connections where name = 'History'").fetchone()["id"]
    browser.post("/admin/projects/main", data=data | {"history_connection_id": str(other)})
    refused = browser.post(f"/admin/connections/{other}/delete", data={"confirm": "History"})
    assert refused.status_code == 422 and "run history of Main" in refused.text

    browser.post("/admin/projects/main", data=data | {"history_connection_id": ""})
    assert (
        sql.execute("select history_connection_id from projects").fetchone()["history_connection_id"] is None
    )
