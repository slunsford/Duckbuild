"""Run history copied to the duckbuild database in MotherDuck, as the project's chosen environment."""

import duckdb
import pytest

from duckbuild import history, ingest, reconcile, runs, semantic
from duckbuild.worker import history as history_work
from duckbuild.worker.errors import RunError
from tests.test_environments import ENV, reads
from tests.test_portable import export
from tests.test_worker import TOKEN, make_env, make_job, run_row


@pytest.fixture
def duck():
    conn = duckdb.connect()
    conn.execute("attach ':memory:' as duckbuild")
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
        history_work.write(duck, batch, "duckbuild")

    worker.copy_history = copy
    assert history_work.copy_pending(worker) == 0, "off until an environment is chosen"
    sql.execute("update projects set history_environment_id = %s", (env_id,))

    assert history_work.copy_pending(worker) == 1
    assert tokens == [TOKEN]
    row = duck.execute(
        "select run_id, project, environment, job, status, kind, trigger from duckbuild.runs"
    ).fetchall()
    assert row == [(first, "main", "prod", "Nightly", "success", "dbt", "manual")]
    assert duck.execute(
        "select position, command, status from duckbuild.run_steps order by 1"
    ).fetchall() == [
        (1, "dbt seed", "success"),
        (2, "dbt build", "success"),
    ]
    nodes = duck.execute(
        "select step, unique_id, status, seconds from duckbuild.run_nodes order by step, unique_id"
    ).fetchall()
    assert ("2", "model.analytics.orders", "success", 1.5) in [
        (str(s), u, st, sec) for s, u, st, sec in nodes
    ]

    # Nothing new: nothing copied. A queued run waits until it finishes.
    assert history_work.copy_pending(worker) == 0
    assert worker.run_once()
    assert history_work.copy_pending(worker) == 1
    assert [r[0] for r in duck.execute("select run_id from duckbuild.runs order by 1").fetchall()] == [
        first,
        waiting,
    ]

    # Choosing the connection again copies everything again, replacing rather than doubling it.
    sql.execute("update runs set history_copied_to = null")
    assert history_work.copy_pending(worker) == 2
    assert duck.execute("select count(*) from duckbuild.runs").fetchone() == (2,)
    assert duck.execute("select count(*) from duckbuild.run_steps").fetchone() == (4,)


def test_a_failed_copy_is_kept_and_tried_again_later(worker, sql, keys, repo):
    env_id = make_env(sql, keys)
    runs.enqueue_job(sql, make_job(sql, env_id), "manual")
    assert worker.run_once()
    sql.execute("update projects set history_environment_id = %s", (env_id,))

    def broken(token, batch, work_dir):
        raise RunError("Couldn't write to duckbuild: no permission")

    worker.copy_history = broken
    assert history_work.copy_pending(worker) == 0
    project = sql.execute("select history_error, history_error_at from projects").fetchone()
    assert project["history_error"] == "Couldn't write to duckbuild: no permission"

    called = []
    worker.copy_history = lambda *a: called.append(a)
    assert history_work.copy_pending(worker) == 0 and not called, "it waits a few minutes before trying again"
    sql.execute("update projects set history_error_at = now() - interval '10 minutes'")
    assert history_work.copy_pending(worker) == 1 and called
    assert sql.execute("select history_error from projects").fetchone()["history_error"] is None


def test_an_admin_chooses_the_environment_on_the_projects_edit_page(admin, sql):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    assert "Kept in Duckbuild only" in browser.get("/admin/projects/main").text
    form = browser.get("/admin/projects/main/edit").text
    assert 'name="history_environment_id"' in form
    assert ">Production (Prod writer)</option>" in form

    env_id = sql.execute("select id from environments").fetchone()["id"]
    project = sql.execute("select * from projects where slug = 'main'").fetchone()
    data = {k: project[k] for k in ("name", "slug", "repo_url", "dbt_project_dir", "pages_dir")}
    saved = browser.post("/admin/projects/main", data=data | {"history_environment_id": str(env_id)})
    assert saved.status_code == 200, saved.text
    assert (
        sql.execute("select history_environment_id from projects").fetchone()["history_environment_id"]
        == env_id
    )
    page = browser.get("/admin/projects/main").text
    assert '/settings/databases"><code>duckbuild</code></a>, owned by' in page
    assert "as Prod writer" in page
    audit = sql.execute("select detail from audit_log where action = 'project.run_history'").fetchone()
    assert audit["detail"] == {"environment": {"from": None, "to": "prod"}}

    assert export(browser)["run_history"] == {"environment": "prod"}

    # Only one of the project's own dbt or flights environments.
    refused = browser.post("/admin/projects/main", data=data | {"history_environment_id": "999999"})
    assert refused.status_code == 422 and "Choose one of the project" in refused.text

    browser.post("/admin/projects/main", data=data | {"history_environment_id": ""})
    assert (
        sql.execute("select history_environment_id from projects").fetchone()["history_environment_id"]
        is None
    )


def test_the_history_environment_owns_duckbuild_and_can_share_it(admin, sql):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    env = sql.execute("select id, slug from environments").fetchone()
    owned = f"/{env['slug']}/owned"
    tab = f"/{env['slug']}/settings/databases"
    assert "<code>duckbuild</code>" not in browser.get(tab).text
    refused = browser.post(
        f"{owned}/shares",
        data={
            "database": "duckbuild",
            "access": "restricted",
            "visibility": "hidden",
            "update_mode": "automatic",
        },
    )
    assert refused.status_code == 422

    sql.execute("update projects set history_environment_id = %s", (env["id"],))
    page = browser.get(tab).text
    assert "<code>duckbuild</code>" in page and ">Run history</a>" in page
    assert '<option value="duckbuild"' in page
    added = browser.post(
        f"{owned}/shares",
        data={
            "database": "duckbuild",
            "access": "restricted",
            "visibility": "hidden",
            "update_mode": "automatic",
        },
    )
    assert added.status_code == 200, added.text
    share = sql.execute(
        "select name, database_name from environment_shares where environment_id = %s", (env["id"],)
    ).fetchone()
    assert dict(share) == {"name": "duckbuild", "database_name": "duckbuild"}

    # It's never recorded as one of the environment's databases.
    recorded = browser.post(f"{owned}/databases", data={"name": "duckbuild"})
    assert recorded.status_code == 422 and "copies run history" in recorded.text


def test_finished_flight_runs_are_copied_too(worker, sql, keys, duck):
    env_id = make_env(sql, keys)
    flight = sql.execute(
        "insert into flights (environment_id, name, path, flight_id) values (%s, 'orders', 'flights/orders',"
        " gen_random_uuid()) returning id",
        (env_id,),
    ).fetchone()["id"]
    sql.execute(
        "insert into flight_runs (flight_id, run_number, status, trigger, flight_version, started_at, ended_at,"
        " exit_code) values (%s, 1, 'succeeded', 'schedule', 3, now() - interval '90 seconds', now(), 0),"
        " (%s, 2, 'running', 'manual', 3, now(), null, null)",
        (flight, flight),
    )
    sql.execute("update projects set history_environment_id = %s", (env_id,))
    worker.copy_history = lambda token, batch, work_dir: history_work.write(duck, batch, "duckbuild")

    assert history_work.copy_pending(worker) == 1, "only the finished run"
    row = duck.execute(
        "select project, environment, flight, run_number, status, trigger, flight_version, exit_code,"
        " round(seconds) from duckbuild.flight_runs"
    ).fetchall()
    assert row == [("main", "prod", "orders", 1, "succeeded", "schedule", 3, 0, 90.0)]
    assert history_work.copy_pending(worker) == 0

    sql.execute(
        "update flight_runs set status = 'failed', ended_at = now(), exit_code = 1 where run_number = 2"
    )
    assert history_work.copy_pending(worker) == 1
    sql.execute("update flight_runs set history_copied_to = null")
    assert history_work.copy_pending(worker) == 2
    assert duck.execute("select count(*) from duckbuild.flight_runs").fetchone() == (2,)


def test_a_dbt_environment_reads_run_history_through_a_kept_share(admin, sql):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    owner = sql.execute("select * from environments where slug = 'prod'").fetchone()
    new_form = browser.get("/projects/main/environments/new").text
    assert '<option value="history"' not in new_form, "offered only once run history is on"

    sql.execute("update projects set history_environment_id = %s", (owner["id"],))
    assert ">Run History</option>" in browser.get("/projects/main/environments/new").text
    browser.post(
        "/admin/connections",
        data={"name": "Analytics", "username": "analytics_sa", "token": "md_x_5678"},
    )
    other = sql.execute("select id from connections where name = 'Analytics'").fetchone()["id"]
    reader = ENV | {
        "name": "Analytics",
        "slug": "analytics",
        "connection_id": str(other),
        "target_database": "analytics_marts",
        "dbt_target": "analytics",
        **reads("history"),
    }

    # Its alias is run history's.
    clash = browser.post(
        "/projects/main/environments", data=reader | reads("history", ("database", "md:other", "duckbuild"))
    )
    assert clash.status_code == 422 and "two source databases called duckbuild" in clash.text

    created = browser.post("/projects/main/environments", data=reader, follow_redirects=False)
    assert created.status_code == 303, created.text
    env = sql.execute("select * from environments where slug = 'analytics'").fetchone()
    assert ingest.run_attachments(sql, env) == [
        {"alias": "duckbuild", "source": "md:duckbuild", "read_only": True}
    ]

    share = sql.execute("select * from environment_shares where for_history").fetchone()
    assert share["visibility"] == "discoverable"
    assert (share["environment_id"], share["name"], share["database_name"], share["managed"]) == (
        owner["id"],
        "duckbuild",
        "duckbuild",
        True,
    )
    loaded = {e["slug"]: e for e in reconcile.load_environments(sql, owner["project_id"])}
    kept = next(s for s in loaded["prod"]["shares"] if s["name"] == "duckbuild")
    assert [(d["grantee_type"], d["grantee"], d["environments"]) for d in kept["derived"]] == [
        ("user", "analytics_sa", ["Analytics"])
    ]
    tab = browser.get("/prod/settings/databases").text
    assert "Kept for Run History Readers" in tab
    refused = browser.post(f"/prod/owned/shares/{share['id']}/remove")
    assert refused.status_code == 422 and "read run history" in refused.text

    # Without the row, nobody reads it from another account, so its drop waits for a person.
    browser.post("/analytics", data=reader | reads())
    assert ingest.run_attachments(sql, env) == []
    assert sql.execute("select removed_at from environment_shares where for_history").fetchone()["removed_at"]

    # A reader in the history environment's own account reads the database itself: no share.
    sql.execute("delete from environment_shares where for_history")
    browser.post("/prod", data=ENV | reads("history"))
    assert sql.execute("select count(*) as n from environment_shares where for_history").fetchone()["n"] == 0
    prod = sql.execute("select * from environments where slug = 'prod'").fetchone()
    assert ingest.run_attachments(sql, prod) == [
        {"alias": "duckbuild", "source": "md:duckbuild", "read_only": True}
    ]

    # With history off, a row that reads it attaches nothing.
    sql.execute("update projects set history_environment_id = null")
    assert ingest.run_attachments(sql, prod) == []


def test_a_local_environment_reads_run_history_through_the_kept_share(admin, sql):
    from tests.test_local import LOCAL, MD, targets

    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    owner = sql.execute("select * from environments where slug = 'prod'").fetchone()
    sql.execute("update projects set history_environment_id = %s", (owner["id"],))
    created = browser.post(
        "/projects/main/environments",
        data=LOCAL | targets({**MD, "sources": [{"reads": "history"}]}),
        follow_redirects=False,
    )
    assert created.status_code == 303, created.text
    browser.post("/local/developers", data={"grantee_type": "role", "grantee": "developers"})

    # The share is kept for its developers, who have no account of their own here.
    share = sql.execute("select * from environment_shares where for_history").fetchone()
    assert share["environment_id"] == owner["id"]
    loaded = {e["slug"]: e for e in reconcile.load_environments(sql, owner["project_id"])}
    kept = next(s for s in loaded["prod"]["shares"] if s["name"] == "duckbuild")
    assert [(d["grantee_type"], d["grantee"]) for d in kept["derived"]] == [("role", "developers")]

    # Until reconcile has read its URL, the profile attaches it by name and says so.
    page = browser.get("/local").text
    assert "path: md:duckbuild" in page and "Run a reconcile check" in page
    url = "md:_share/duckbuild/6f1c9a2e-1b5d-4c3e-8a7f-2d9e0b4c5a61"
    sql.execute("update environment_shares set url = %s where id = %s", (url, share["id"]))
    profile = browser.get("/local/profiles.yml").text
    assert f"path: {url}" in profile and "alias: duckbuild" in profile

    # A profiles.yml that attaches it fills in run history.
    filled = browser.post("/projects/main/environments/profile", data={"profile": profile})
    assert filled.status_code == 200, filled.text
    assert '<option value="history" selected>Run History</option>' in filled.text


def test_metric_queries_are_copied_too(worker, sql, keys, duck):
    env_id = make_env(sql, keys)
    user = sql.execute(
        "insert into users (email, display_name, role, webauthn_id) values ('bo@example.com', 'Bo', 'viewer', '\\x01')"
        " returning id"
    ).fetchone()["id"]
    token = sql.execute(
        "insert into api_tokens (user_id, label, token_hash, hint, query) values (%s, 'Claude', '\\x02', 'abcd', true)"
        " returning id",
        (user,),
    ).fetchone()["id"]
    project_id = sql.execute("select project_id from environments where id = %s", (env_id,)).fetchone()[
        "project_id"
    ]
    semantic.log_query(
        sql,
        token_id=token,
        project_id=project_id,
        environment_id=env_id,
        tool="query_saved_query",
        metrics=["revenue", "orders"],
        row_count=12,
        duration_ms=1500,
        error=None,
        saved_query="weekly_revenue",
    )
    sql.execute("update projects set history_environment_id = %s", (env_id,))
    assert history.status(sql, project_id)["waiting_queries"] == 1
    worker.copy_history = lambda token, batch, work_dir: history_work.write(duck, batch, "duckbuild")

    assert history_work.copy_pending(worker) == 1
    assert duck.execute(
        "select project, environment, tool, metrics, saved_query, token, run_by, run_by_kind, row_count, seconds,"
        " error from duckbuild.metric_queries"
    ).fetchall() == [
        (
            "main",
            "prod",
            "query_saved_query",
            ["revenue", "orders"],
            "weekly_revenue",
            "Claude",
            "Bo",
            "person",
            12,
            1.5,
            None,
        )
    ]
    assert history_work.copy_pending(worker) == 0
    assert history.status(sql, project_id)["waiting_queries"] == 0

    # Copying again replaces rather than doubles.
    sql.execute("update semantic_queries set history_copied_to = null")
    assert history_work.copy_pending(worker) == 1
    assert duck.execute("select count(*) from duckbuild.metric_queries").fetchone() == (1,)


def test_a_column_added_since_is_added_to_a_table_already_there(worker, sql, keys, duck):
    columns = [c for c in history_work.TABLES["metric_queries"] if c[0] != "run_by_kind"]
    duck.execute(
        "create table duckbuild.metric_queries (" + ", ".join(f'"{c}" {t}' for c, t in columns) + ")"
    )
    duck.execute("insert into duckbuild.metric_queries (query_id, run_by) values (1, 'Bo')")
    batch = {t: [] for t in history_work.TABLES}
    batch["metric_queries"] = [{"query_id": 1, "run_by": "Bo", "run_by_kind": "service", "tool": "query"}]

    history_work.write(duck, batch, "duckbuild")
    assert duck.execute(
        "select query_id, run_by, run_by_kind, tool from duckbuild.metric_queries"
    ).fetchall() == [(1, "Bo", "service", "query")]
