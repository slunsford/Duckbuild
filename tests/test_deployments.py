from duckbuild import runs
from tests.conftest import git
from tests.test_ci import REPO, github_setup, hub, pem  # noqa: F401 (fixtures)
from tests.test_worker import make_env, make_job, set_behaviour

DEPLOYMENTS = f"/repos/{REPO}/deployments"


def run(worker, sql, job, trigger="manual"):
    run_id = runs.enqueue_job(sql, job, trigger)
    worker.run_once()
    return run_id


def created(fake):
    return [p for m, path, p in fake.calls if m == "POST" and path == DEPLOYMENTS]


def statuses(fake):
    return [(path.split("/")[-2], p["state"]) for m, path, p in fake.calls if path.endswith("/statuses")]


def test_a_run_that_ships_code_is_a_deployment(worker, sql, keys, repo, hub, github_setup):  # noqa: F811
    env = make_env(sql, keys)
    # GitHub is told it's a deployment to production because it's the project's production.
    sql.execute("update environments set production = true where id = %s", (env,))
    job = make_job(sql, env, name="Deploy Prod")
    run_id = run(worker, sql, job, "git")

    [deployment] = created(hub)
    sha = sql.execute("select git_sha from runs where id = %s", (run_id,)).fetchone()["git_sha"]
    assert deployment["ref"] == sha and deployment["environment"] == "Prod"
    assert deployment["required_contexts"] == [] and deployment["production_environment"] is True
    assert deployment["payload"] == {"run_id": run_id}
    deployment_id = str(
        sql.execute("select github_deployment_id from runs where id = %s", (run_id,)).fetchone()[
            "github_deployment_id"
        ]
    )
    assert statuses(hub) == [(deployment_id, "in_progress"), (deployment_id, "success")]
    final = [p for m, path, p in hub.calls if path.endswith("/statuses")][-1]
    assert final["log_url"].endswith(f"/main/runs/{run_id}") and final["environment_url"].endswith("/docs/prod/")
    log = " ".join(r["line"] for r in sql.execute("select line from run_logs where run_id = %s", (run_id,)))
    assert "Reported to GitHub as a deployment to Prod." in log

    set_behaviour(repo, exit=1)
    run(worker, sql, job, "manual")
    assert len(created(hub)) == 2 and statuses(hub)[-1][1] == "failure"


def test_scheduled_runs_count_only_with_a_new_commit(worker, sql, keys, repo, hub, github_setup):  # noqa: F811
    job = make_job(sql, make_env(sql, keys))
    run(worker, sql, job, "schedule")  # The environment's first deployment.
    run(worker, sql, job, "schedule")  # The same commit again: a refresh, not a deployment.
    run(worker, sql, job, "flights")
    assert len(created(hub)) == 1

    (repo / "transform" / "new.sql").write_text("select 1")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "new model")
    run(worker, sql, job, "schedule")
    assert len(created(hub)) == 2


def test_switched_off_or_without_permission(worker, sql, keys, repo, hub, github_setup):  # noqa: F811
    env = make_env(sql, keys)
    job = make_job(sql, env)
    sql.execute("update environments set github_deployments = false where id = %s", (env,))
    run(worker, sql, job)
    assert created(hub) == []

    # Without the Deployments permission GitHub refuses; the run says so and succeeds anyway.
    sql.execute("update environments set github_deployments = true where id = %s", (env,))
    hub.fail["/deployments"] = 403
    run_id = run(worker, sql, job)
    status = sql.execute("select status::text as s from runs where id = %s", (run_id,)).fetchone()["s"]
    assert status == "success"
    log = " ".join(r["line"] for r in sql.execute("select line from run_logs where run_id = %s", (run_id,)))
    assert "needs the Deployments permission" in log


def test_name_carries_the_project_when_projects_share_a_repository(sql):
    from duckbuild.deployments import environment_name

    row = {"project_name": "Analytics", "environment_name": "Production", "sharing_repo": 2}
    assert environment_name(row) == "Analytics / Production"
    assert environment_name({**row, "sharing_repo": 1}) == "Production"


def test_the_form_and_export_keep_the_setting(app, admin, sql):
    from tests.test_environments import ENV

    browser, _ = admin
    assert 'name="github_deployments" checked' in browser.get("/projects/main/environments/new").text
    browser.post("/projects/main/environments", data={**ENV, "github_deployments": "on"})
    assert sql.execute("select github_deployments from environments").fetchone()["github_deployments"]
    form = {k: v for k, v in ENV.items() if k != "github_deployments"}
    browser.post("/main/prod", data=form)
    assert not sql.execute("select github_deployments from environments").fetchone()["github_deployments"]
