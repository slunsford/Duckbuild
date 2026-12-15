"""Jobs whose steps deploy flights and publish guides and dives beside dbt's."""

from duckbuild import runs, steps
from tests.test_api import agent, call, make_token
from tests.test_ci import (  # noqa: F401
    deliver,
    github_setup,
    hub,
    pem,
    pull_request,
)
from tests.test_environments import ENV
from tests.test_flights import FakeAccount, flights_env, write_flight
from tests.test_guides import FakeAccount as FakeGuides
from tests.test_guides import write as write_guide
from tests.test_portable import export, upload
from tests.test_worker import log_text, make_job, run_row, set_behaviour


def pipeline(worker, sql, keys):
    flights, guides = FakeAccount(), FakeGuides()
    worker.flight_api, worker.guide_api = flights.open, guides.open
    env_id = flights_env(
        sql,
        keys,
        slug="prod",
        target_database="analytics_prod",
        raw_database="raw_prod",
        source_name="raw",
        dbt_target="prod",
        dbt_version="2.0.0",
    )
    job_id = make_job(
        sql,
        env_id,
        name="Release",
        steps=["deploy flights", "build", "publish guides"],
        on_merges_and_releases=True,
    )
    return flights, guides, env_id, job_id


def step_rows(sql, run_id):
    return [
        (s["kind"], s["status"])
        for s in sql.execute(
            "select kind, status::text as status from run_steps where run_id = %s order by position",
            (run_id,),
        )
    ]


def built(sql, env_id):
    row = sql.execute("select run_id from environment_state where environment_id = %s", (env_id,)).fetchone()
    return row and row["run_id"]


def test_one_run_deploys_builds_and_publishes_the_same_commit(worker, sql, keys, repo):
    flights, guides, env_id, job_id = pipeline(worker, sql, keys)
    attached = []
    worker.prepare_account = lambda token, database, attachments, work_dir: attached.append(attachments) or []
    write_flight(repo, "orders")
    write_guide(repo, "nrr.md", "# NRR\n")
    run_id = runs.enqueue_job(sql, job_id, "git")
    assert worker.run_once()
    log = log_text(sql, run_id)
    assert run_row(sql, run_id)["status"] == "success", log
    assert step_rows(sql, run_id) == [
        ("deploy_flights", "success"),
        ("dbt", "success"),
        ("publish_guides", "success"),
    ]
    assert "orders" in flights.flights and len(guides.guides) == 1
    assert log.index("Step 1 of 3: Deploy Flights") < log.index("$ dbt build") < log.index("Publish Guides")
    sha = run_row(sql, run_id)["git_sha"]
    assert sql.execute("select deployed_sha from flights").fetchone()["deployed_sha"] == sha
    assert sql.execute("select published_sha from guides").fetchone()["published_sha"] == sha
    assert built(sql, env_id) == run_id
    # Its models read its own raw database by the name dbt sources use.
    assert any(a["alias"] == "raw" for a in attached[0])


def test_a_step_that_fails_stops_those_after_it(worker, sql, keys, repo):
    flights, guides, env_id, job_id = pipeline(worker, sql, keys)
    flights.fail_create = "Binder Error: no"
    write_flight(repo, "orders")
    write_guide(repo, "nrr.md", "# NRR\n")
    run_id = runs.enqueue_job(sql, job_id, "git")
    assert worker.run_once()
    assert run_row(sql, run_id)["status"] == "failed"
    assert step_rows(sql, run_id) == [
        ("deploy_flights", "failed"),
        ("dbt", "skipped"),
        ("publish_guides", "skipped"),
    ]
    assert built(sql, env_id) is None and not guides.guides

    # A build that fails publishes nothing that describes it.
    flights.fail_create = None
    set_behaviour(repo, exit=1)
    run_id = runs.enqueue_job(sql, job_id, "git")
    assert worker.run_once()
    assert step_rows(sql, run_id)[0] == ("deploy_flights", "success")
    assert step_rows(sql, run_id)[2] == ("publish_guides", "skipped") and not guides.guides


def test_a_build_counts_though_publishing_after_it_failed(worker, sql, keys, repo):
    _, guides, env_id, job_id = pipeline(worker, sql, keys)
    guides.fail_create = "Permission denied"
    write_guide(repo, "nrr.md", "# NRR\n")
    run_id = runs.enqueue_job(sql, job_id, "git")
    assert worker.run_once()
    assert run_row(sql, run_id)["status"] == "failed"
    # The models were built from this commit, so it's what the next run defers to.
    assert built(sql, env_id) == run_id


def test_a_ci_job_runs_only_dbt(admin, sql):
    browser, _ = admin
    browser.post("/projects/main/environments", data={**ENV, "raw_database": "raw_prod"})
    page = browser.get("/prod/jobs/new").text
    assert 'data-add-step="deploy_flights"' in page and 'data-add-step="publish_guides"' in page
    job = {"name": "CI", "steps": ["deploy flights", "build"], "enabled": "on"}
    refused = browser.post("/prod/jobs", data={**job, "on_pull_request": "on"})
    assert refused.status_code == 422 and not sql.execute("select 1 from jobs").fetchone()
    made = browser.post("/prod/jobs", data=job, follow_redirects=False)
    assert made.status_code == 303, made.text
    kept = sql.execute("select id, steps from jobs").fetchone()
    assert kept["steps"] == [{"kind": "deploy_flights"}, {"kind": "dbt", "command": "build"}]
    page = browser.get("/prod").text
    assert "Deploy Flights" in page and "+ 1 more" in page
    # The raw database can't go while a job deploys flights to it.
    refused = browser.post("/main/prod", data={**ENV, "raw_database": ""})
    assert refused.status_code == 422 and "CI deploys flights here" in refused.text


def test_a_pull_request_checks_only_what_a_merge_would_ship(app, worker, sql, keys, repo, hub, github_setup):  # noqa: F811
    _, _, env_id, job_id = pipeline(worker, sql, keys)
    deliver(app, pull_request("opened", "abc"))
    worker.process_webhooks()
    kinds = {r["kind"] for r in sql.execute("select kind from runs where environment_id = %s", (env_id,))}
    # Its guides aren't checked: a CI job previews them.
    assert kinds == {"flights_check"}
    sql.execute("delete from runs")
    sql.execute("update jobs set enabled = false where id = %s", (job_id,))
    deliver(app, pull_request("synchronize", "def"))
    worker.process_webhooks()
    assert not sql.execute("select 1 from runs").fetchone()


def test_a_run_started_by_the_button_waits_once(sql, keys):
    from duckbuild import operations

    env_id = flights_env(sql, keys)
    first, new = operations.deploy_flights(sql, env_id, "manual", None)
    assert new and operations.deploy_flights(sql, env_id, "manual", None) == (first, False)
    assert operations.publish_guides(sql, env_id, "manual", None)[1]


def test_step_lines():
    for line, kind in (("Deploy  Flights", "deploy_flights"), ("publish guides", "publish_guides")):
        assert steps.record(steps.normalize(line)) == {"kind": kind}
    assert steps.record("build") == {"kind": "dbt", "command": "build"}
    assert steps.lines([{"kind": "publish_dives"}, {"kind": "dbt", "command": "test"}]) == [
        "publish dives",
        "test",
    ]
    assert steps.shown("deploy flights") == "Deploy Flights" and steps.shown("build") == "dbt build"


def test_the_api_takes_and_gives_back_the_same_steps(app, admin, sql):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    client = agent(app, make_token(browser, scope="admin"))
    refused = call(client, "create_job", environment="prod", name="Ship", steps=["deploy flights"])
    assert refused.status_code == 400 and "no raw database" in refused.text
    changed = call(
        client, "update_environment", environment="prod", raw_database="raw_prod", source_name="raw"
    )
    assert changed.status_code == 200, changed.text
    body = changed.json()
    assert (body["database"], body["raw_database"], body["source_name"]) == (
        "analytics_prod",
        "raw_prod",
        "raw",
    )
    made = call(
        client, "create_job", environment="prod", name="Ship", steps=["deploy flights", "dbt build"]
    ).json()
    assert made["steps"] == ["deploy flights", "dbt build"]
    again = call(client, "update_job", job_id=made["id"], steps=[*made["steps"], "publish dives"]).json()
    assert again["steps"] == ["deploy flights", "dbt build", "publish dives"]
    kept = call(client, "update_environment", environment="prod", raw_database=None)
    assert kept.status_code == 400 and "Ship deploys flights here" in kept.text


def test_an_export_keeps_every_kind_of_step(admin, sql):
    browser, _ = admin
    browser.post(
        "/projects/main/environments", data={**ENV, "raw_database": "raw_prod", "source_name": "raw"}
    )
    lines = ["deploy flights", "build", "publish guides", "publish dives"]
    browser.post("/prod/jobs", data={"name": "Release", "steps": lines, "enabled": "on"})
    doc = export(browser)
    [env] = doc["environments"]
    assert (env["raw_database"], env["jobs"][0]["steps"]) == ("raw_prod", lines)
    imported = upload(browser, doc, slug="copy", name="Copy")
    assert imported.status_code == 200, imported.text
    again = export(browser, "copy")
    assert again["environments"] == doc["environments"]
