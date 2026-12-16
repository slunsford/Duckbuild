"""Deploying flights safely: the database key, grants, snapshots, runs after a deploy, and checking pull requests."""

import json
from datetime import UTC, datetime, timedelta

from duckbuild import ci, flights, operations, tasks
from duckbuild.worker import flights as flight_work
from tests.conftest import git
from tests.test_api import agent, call, make_token
from tests.test_ci import deliver, github_setup, hub, pem, pull_request  # noqa: F401 (fixtures)
from tests.test_flights import FakeAccount, deploy, flights_env, ship, write_flight
from tests.test_worker import log_text, make_job, run_row, shipping_job

# A manifest written for a developer's account, as committed.
DEV = {"name": "orders", "config": {"TARGET_DATABASE": "ingest_dev", "TARGET_SCHEMA": "raw"}}


def keyed_env(sql, keys, **overrides) -> int:
    return flights_env(sql, keys, flight_database_key="TARGET_DATABASE", **overrides)


def config(account: FakeAccount, name: str) -> dict:
    return account.versions[account.flights[name]][-1].get("config")


def test_the_database_key_follows_the_environment(worker, sql, keys, repo):
    account = FakeAccount()
    worker.flight_api = account.open
    env_id = keyed_env(sql, keys)
    write_flight(repo, "orders", meta=DEV)
    # Deployed before by another script, with production's database: taking it over changes nothing.
    account.create(
        "orders",
        {
            "source_code": "print('hi')\n",
            "requirements_txt": "duckdb==1.5.6\n",
            "config": {"TARGET_DATABASE": "ingest", "TARGET_SCHEMA": "raw"},
        },
    )

    run_id = deploy(worker, sql, env_id)
    log = log_text(sql, run_id)
    assert run_row(sql, run_id)["status"] == "success", log
    assert "Config from Ingest, over each flight's own: TARGET_DATABASE=ingest" in log
    assert "orders is up to date (version 1)" in log
    assert config(account, "orders") == {"TARGET_DATABASE": "ingest", "TARGET_SCHEMA": "raw"}
    # Nothing changed, so nothing was snapshotted or run.
    assert account.snapshots == [] and account.run_data[account.flights["orders"]] == []

    # An override of the same name never wins over the environment's database.
    sql.execute(
        "insert into environment_flight_config (environment_id, name, value)"
        " values (%s, 'TARGET_DATABASE', 'elsewhere')",
        (env_id,),
    )
    deploy(worker, sql, env_id)
    assert config(account, "orders")["TARGET_DATABASE"] == "ingest"


def test_grants_follow_run_grantees(worker, sql, keys, repo):
    account = FakeAccount()
    worker.flight_api = account.open
    env_id = flights_env(sql, keys)
    write_flight(
        repo, "orders", meta={"name": "orders", "run_on_deploy": False, "run_grantees": ["role:builder"]}
    )
    first = deploy(worker, sql, env_id)
    assert "Granted run on orders to role:builder" in log_text(sql, first)
    fid = account.flights["orders"]
    account.grants[fid] += [
        {"grantee_name": "old_team", "grantee_type": "ROLE", "privilege": "RUN"},
        {"grantee_name": "Odd Name", "grantee_type": "USER", "privilege": "RUN"},
    ]
    write_flight(
        repo,
        "orders",
        meta={"name": "orders", "run_on_deploy": False, "run_grantees": ["role:builder", "organization"]},
    )
    second = deploy(worker, sql, env_id)
    log = log_text(sql, second)
    assert run_row(sql, second)["status"] == "success", log
    assert "Granted run on orders to organization" in log
    assert "Revoked run on orders from role:old_team" in log
    assert "Left user Odd Name's grant on orders alone" in log
    assert {(g["grantee_type"], g["grantee_name"]) for g in account.grants[fid]} == {
        ("ROLE", "builder"),
        ("ORGANIZATION", "_ORG_1"),
        ("USER", "Odd Name"),
    }


def test_a_deploy_without_a_snapshot_deploys_nothing(worker, sql, keys, repo):
    account = FakeAccount()
    worker.flight_api = account.open
    env_id = flights_env(sql, keys)
    write_flight(repo, "orders")
    account.fail_snapshot = "Named snapshots are not available on your plan"
    run_id = deploy(worker, sql, env_id)
    log = log_text(sql, run_id)
    assert run_row(sql, run_id)["status"] == "failed"
    assert "Couldn't take a named snapshot of ingest: Named snapshots are not available" in log
    assert "Deployed nothing" in log and account.flights == {}

    # Nothing written since another deployer named the latest snapshot: that one is the restore point.
    account.fail_snapshot = "Invalid Input Error: Snapshot already has a name"
    account.named["ingest"] = [{"snapshot_name": "predeploy_1", "created_ts": datetime.now(UTC)}]
    run_id = deploy(worker, sql, env_id)
    assert "since its snapshot predeploy_1, so that's the restore point" in log_text(sql, run_id)
    assert "orders" in account.flights

    # An environment can allow deploying without one.
    account.fail_snapshot = "Named snapshots are not available on your plan"
    sql.execute("update environments set deploy_without_snapshot = true where id = %s", (env_id,))
    write_flight(repo, "orders", source="print('again')\n")
    run_id = deploy(worker, sql, env_id)
    assert run_row(sql, run_id)["status"] == "success"
    assert "so deploying without one" in log_text(sql, run_id)


def test_old_deploy_snapshots_lose_their_names(worker, sql, keys, repo):
    account = FakeAccount()
    worker.flight_api = account.open
    env_id = flights_env(sql, keys)
    old = datetime.now(UTC) - timedelta(days=31)
    account.named["ingest"] = [
        {"snapshot_name": "duckbuild_deploy_999", "created_ts": old},
        {"snapshot_name": "predeploy_kept", "created_ts": old},
    ]
    write_flight(repo, "orders")
    run_id = deploy(worker, sql, env_id)
    assert "Took the name off duckbuild_deploy_999, older than 30 days" in log_text(sql, run_id)
    assert [s["snapshot_name"] for s in account.named["ingest"]] == [
        "predeploy_kept",
        f"duckbuild_deploy_{run_id}",
    ]


def test_changed_flights_run_once_deployed(worker, sql, keys, repo):
    account = FakeAccount()
    worker.flight_api = account.open
    env_id = flights_env(sql, keys)
    write_flight(repo, "orders", meta={"name": "orders"})
    write_flight(repo, "costly", meta={"name": "costly", "run_on_deploy": False})
    first = ship(worker, sql, env_id)
    log = log_text(sql, first)
    assert run_row(sql, first)["status"] == "success", log
    assert "Checked 2 deployed flights against the repository" in log
    assert "Started run 1 of orders" in log and "orders's run 1: succeeded" in log
    assert "Didn't run costly: its run_on_deploy is false." in log
    assert account.run_data[account.flights["costly"]] == []

    # Nothing changed: nothing runs.
    second = ship(worker, sql, env_id)
    assert "Every flight has run since it last changed." in log_text(sql, second)

    # A run that fails fails the step, with the end of its log.
    account.run_result = "FAILED"
    write_flight(repo, "orders", source="raise SystemExit(1)\n", meta={"name": "orders"})
    third = ship(worker, sql, env_id)
    log = log_text(sql, third)
    assert run_row(sql, third)["status"] == "failed"
    assert "orders's run 2: failed" in log and "  done" in log


def test_a_deploys_runs_show_on_the_flight_and_the_deploy(app, admin, worker, sql, keys, repo):
    account = FakeAccount()
    worker.flight_api = account.open
    env_id = flights_env(sql, keys)
    write_flight(repo, "orders", meta={"name": "orders"})
    run_id = ship(worker, sql, env_id)
    row = sql.execute("select * from flight_runs").fetchone()
    assert (row["run_number"], row["trigger"], row["job_run_id"], row["status"]) == (
        1,
        "job",
        run_id,
        "succeeded",
    )
    assert row["log"]

    browser, _ = admin
    flight_page = browser.get("/ingest/flights/orders").text
    assert f"Started by run #{run_id}" in flight_page and "fa-list-check" in flight_page
    run_page = browser.get(f"/ingest/flights/orders/runs/{row['id']}").text
    assert f'<a href="/main/runs/{run_id}">run #{run_id}</a>' in run_page
    deploy_page = browser.get(f"/main/runs/{run_id}").text
    assert "Flight Runs" in deploy_page and f"/runs/flights/{row['id']}" in deploy_page


def test_a_flight_that_doesnt_match_after_deploying_isnt_run(worker, sql, keys, repo):
    account = FakeAccount()
    worker.flight_api = account.open
    env_id = flights_env(sql, keys)
    write_flight(repo, "orders", meta={"name": "orders"})
    real_create = account.create

    def lossy_create(name, fields):
        return real_create(name, {k: v for k, v in fields.items() if k != "requirements_txt"})

    account.create = lossy_create
    run_id = ship(worker, sql, env_id)
    log = log_text(sql, run_id)
    assert run_row(sql, run_id)["status"] == "failed"
    assert "orders doesn't match the repository after deploying: requirements.txt" in log
    assert account.run_data[account.flights["orders"]] == []


def test_a_preview_changes_nothing(worker, sql, keys, repo):
    account = FakeAccount()
    worker.flight_api = account.open
    env_id = keyed_env(sql, keys)
    write_flight(repo, "orders", meta={**DEV, "run_grantees": ["role:builder"]})
    account.create(
        "orders",
        {
            "source_code": "print('hi')\n",
            "requirements_txt": "duckdb==1.5.6\n",
            "config": {"TARGET_DATABASE": "ingest_dev", "TARGET_SCHEMA": "raw"},
        },
    )
    before = json.dumps(account.versions, default=str)
    run_id = operations.preview_flights(sql, env_id, None)
    assert worker.run_once()
    log = log_text(sql, run_id)
    assert run_row(sql, run_id)["status"] == "success", log
    assert (
        "orders: Takes over version 1; changes config (TARGET_DATABASE: ingest_dev → ingest);"
        " grants run to role:builder" in log
    )
    assert json.dumps(account.versions, default=str) == before and account.grants == {}
    assert account.snapshots == []


def pr_run(sql, env_id: int, sha: str, number: int = 7, steps=("run flights --changed",)) -> int:
    """A pull request's run of the environment's CI job, as a push starts it."""
    sql.execute(
        "insert into pull_requests (project_id, number, title, url, head_sha, state)"
        " select project_id, %s, 't', 'u', %s, 'open' from environments where id = %s on conflict do nothing",
        (number, sha, env_id),
    )
    job = sql.execute(
        "select id from jobs where environment_id = %s and on_pull_request", (env_id,)
    ).fetchone()
    job_id = job["id"] if job else make_job(sql, env_id, name="CI", steps=list(steps), on_pull_request=True)
    return ci.enqueue_build(sql, job_id, number, sha, None)


def branch(repo, name: str, meta: dict, source: str) -> str:
    git(repo, "checkout", "-q", "-b", name, "main")
    write_flight(repo, meta["name"], source=source, meta=meta)
    sha = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "main")
    return sha


def test_a_pull_request_runs_its_changed_flights_against_a_clone(worker, sql, keys, repo):
    account = FakeAccount()
    worker.flight_api = account.open
    env_id = keyed_env(sql, keys)
    write_flight(repo, "orders", meta={**DEV, "max_runtime_sec": 3600})
    write_flight(repo, "untouched", meta={"name": "untouched", "run_on_deploy": False})
    deploy(worker, sql, env_id)
    deployed = dict(account.flights)
    account.update(deployed["orders"], {"flight_secret_names": ["hubspot"]})  # Set in MotherDuck.

    sha = branch(repo, "faster", {**DEV, "max_runtime_sec": 3600}, "print('faster')\n")
    run_id = pr_run(sql, env_id, sha)
    assert worker.run_once()
    log = log_text(sql, run_id)
    assert run_row(sql, run_id)["status"] == "success", log
    assert "TARGET_DATABASE=ingest_pr_7" in log
    assert "Cloned ingest as ingest_pr_7" in log
    assert "Deployed orders as pr-7-orders, writing to ingest_pr_7" in log
    assert account.clones == [("ingest", "ingest_pr_7")]
    trial = account.versions[account.flights["pr-7-orders"]][-1]
    assert trial["config"] == {
        "TARGET_DATABASE": "ingest_pr_7",
        "TARGET_SCHEMA": "raw",
        "DUCKBUILD_PULL_REQUEST": "7",
    }
    assert trial["source_code"] == "print('faster')\n" and trial["max_runtime_sec"] == 600
    assert trial["flight_secret_names"] == ["hubspot"]
    # The real flights are untouched, and only the changed one ran.
    assert {k: v for k, v in account.flights.items() if k in deployed} == deployed
    assert account.versions[deployed["orders"]][-1]["source_code"] == "print('hi')\n"
    report = sql.execute("select flights_report from runs where id = %s", (run_id,)).fetchone()[
        "flights_report"
    ]
    assert [f["name"] for f in report["flights"]] == ["orders"]
    assert report["flights"][0]["run"]["status"] == "succeeded" and report["database"] == "ingest_pr_7"

    # A newer commit replaces the clone and updates the same pull request flight.
    sha = branch(repo, "faster-2", {**DEV, "max_runtime_sec": 3600}, "print('fastest')\n")
    account.run_result = "INTERRUPTED"  # Cut off by the limit.
    run_id = pr_run(sql, env_id, sha)
    assert worker.run_once()
    log = log_text(sql, run_id)
    assert account.dropped == ["ingest_pr_7"] and len(account.clones) == 2
    assert "pr-7-orders's run 2: stopped at the limit" in log
    assert run_row(sql, run_id)["status"] == "success", log

    # Closing the pull request deletes its flights and drops its clone.
    pr_flight = account.flights["pr-7-orders"]
    tasks.enqueue(sql, environment_id=env_id, kind="cleanup", trigger="ci", pr_number=7)
    dropped = []
    worker.drop_pr_database = lambda token, name, work_dir: dropped.append(name) or True
    assert worker.run_once()
    assert account.deleted == [pr_flight] and dropped == ["ingest_pr_7"]
    assert sql.execute("select count(*) as n from pull_request_flights").fetchone()["n"] == 0


def test_a_pull_request_runs_flights_another_environment_on_the_account_deploys(worker, sql, keys, repo):
    account = FakeAccount()
    worker.flight_api = account.open
    prod = keyed_env(sql, keys)
    for name in ("orders", "untouched"):
        write_flight(repo, name, meta={**DEV, "name": name})
    deploy(worker, sql, prod)
    deployed = dict(account.flights)
    staging = keyed_env(sql, keys, slug="staging", raw_database="ingest_staging")
    sql.execute(
        "update environments set connection_id = (select connection_id from environments where id = %s)"
        " where id = %s",
        (prod, staging),
    )
    sha = branch(repo, "faster", {**DEV, "name": "orders"}, "print('faster')\n")
    run_id = pr_run(sql, staging, sha)
    assert worker.run_once()
    log = log_text(sql, run_id)
    assert run_row(sql, run_id)["status"] == "success", log
    # Only the one the pull request changes: the environments' own databases don't count as a change.
    assert list(reported(sql, run_id)) == ["orders"]
    trial = account.versions[account.flights["pr-7-orders"]][-1]
    assert trial["source_code"] == "print('faster')\n"
    assert trial["config"]["TARGET_DATABASE"] == "ingest_staging_pr_7"
    assert {k: v for k, v in account.flights.items() if k in deployed} == deployed
    assert account.versions[deployed["orders"]][-1]["source_code"] == "print('hi')\n"


def test_a_ci_jobs_check_flights_plans_and_runs_nothing(worker, sql, keys, repo):
    account = FakeAccount()
    worker.flight_api = account.open
    env_id = keyed_env(sql, keys)
    write_flight(repo, "orders", meta=DEV)
    deploy(worker, sql, env_id)
    sha = branch(repo, "changed", DEV, "print('changed')\n")
    sql.execute(
        "insert into pull_requests (project_id, number, title, url, head_sha, state)"
        " select project_id, 7, 't', 'u', %s, 'open' from environments where id = %s",
        (sha, env_id),
    )
    job_id = make_job(sql, env_id, name="CI", steps=["check flights"], on_pull_request=True)
    run_id = ci.enqueue_build(sql, job_id, 7, sha, None)
    assert worker.run_once()
    log = log_text(sql, run_id)
    assert run_row(sql, run_id)["status"] == "success", log
    assert "orders: Changes main.py; runs once deployed" in log
    assert account.clones == [] and "pr-7-orders" not in account.flights
    report = sql.execute("select deploy_report from runs where id = %s", (run_id,)).fetchone()[
        "deploy_report"
    ]
    assert report["environment"] == "Ingest" and [f["name"] for f in report["flights"]] == ["orders"]

    # A secret the account doesn't have fails it, before anything deploys.
    sha = branch(repo, "secret", {**DEV, "flight_secret_names": ["STRIPE_KEY"]}, "print('x')\n")
    run_id = ci.enqueue_build(sql, job_id, 7, sha, None)
    assert worker.run_once()
    assert run_row(sql, run_id)["status"] == "failed", log_text(sql, run_id)
    assert "STRIPE_KEY" in log_text(sql, run_id)


def test_check_flights_compares_with_the_environment_that_deploys_them(worker, sql, keys, repo):
    account = FakeAccount()
    worker.flight_api = account.open
    prod = keyed_env(sql, keys, name="Ingest")
    shipping_job(sql, prod, "deploy flights")
    write_flight(repo, "orders", meta=DEV)
    deploy(worker, sql, prod)
    # A CI environment of its own, with no raw database and nothing it deploys.
    ci_env = flights_env(sql, keys, slug="ci", name="CI", raw_database=None, source_name=None)
    sha = branch(repo, "changed", DEV, "print('changed')\n")
    sql.execute(
        "insert into pull_requests (project_id, number, title, url, head_sha, state)"
        " select project_id, 7, 't', 'u', %s, 'open' from environments where id = %s",
        (sha, ci_env),
    )
    job_id = make_job(sql, ci_env, name="CI", steps=["check flights"], on_pull_request=True)
    run_id = ci.enqueue_build(sql, job_id, 7, sha, None)
    assert worker.run_once()
    assert run_row(sql, run_id)["status"] == "success", log_text(sql, run_id)
    assert "deploying this pull request's flights to Ingest" in log_text(sql, run_id)
    report = sql.execute("select deploy_report from runs where id = %s", (run_id,)).fetchone()[
        "deploy_report"
    ]
    assert report["environment"] == "Ingest" and [f["change"] for f in report["flights"]] == ["changed"]


def test_a_failed_pull_request_flight_fails_its_job(app, sql, keys, worker, hub, github_setup, repo):  # noqa: F811
    account = FakeAccount()
    worker.flight_api = account.open
    env_id = keyed_env(sql, keys, name="Ingest")
    shipping_job(sql, env_id, "deploy flights")
    write_flight(repo, "orders", meta=DEV)
    ship(worker, sql, env_id)
    make_job(sql, env_id, name="CI", steps=["check flights", "run flights --changed"], on_pull_request=True)
    sha = branch(repo, "broken", DEV, "raise SystemExit(1)\n")
    account.run_result = "FAILED"
    deliver(app, pull_request("opened", sha))
    worker.process_webhooks()
    while worker.run_once():
        pass
    run = sql.execute("select * from runs where kind = 'job' and pr_number = 7").fetchone()
    assert run["database_override"] is None and run["raw_clone"] == "ingest_pr_7"
    assert run["status"] == "failed"
    # One check, the CI job's: no other is queued for the flights.
    (done,) = [p for p in hub.to("/check-runs", "PATCH") if p.get("status") == "completed"]
    assert done["conclusion"] == "failure" and done["output"]["title"] == "1 flight run failed"
    assert (
        "Compared with what's deployed in Ingest, deploying its flights would change these."
        in (done["output"]["summary"])
    )
    kept = sql.execute("select id from pull_request_flight_runs").fetchone()["id"]
    assert (
        "| orders | Changes main.py; runs once deployed |"
        f" [Failed](http://testserver/main/runs/{run['id']}/flights/{kept}) |" in done["output"]["summary"]
    )
    # The job recorded the run it started, so the check compares with it.
    assert "Ingest's latest run of it succeeded." in done["output"]["text"]
    report = ci.Reporter(sql, None, run["project_id"], "acme/analytics", "http://testserver").comment_body(7)
    assert "#### Flights: CI" in report and "#### Flights Deploy: CI" in report


def reported(sql, run_id: int) -> dict:
    report = sql.execute("select flights_report from runs where id = %s", (run_id,)).fetchone()
    return {f["name"]: f.get("run") for f in report["flights_report"]["flights"]}


def test_flights_run_again_only_when_one_changed_or_failed(worker, sql, keys, repo):
    account = FakeAccount()
    worker.flight_api = account.open
    env_id = keyed_env(sql, keys)
    for name in ("orders", "events"):
        write_flight(repo, name, meta={"name": name})
    deploy(worker, sql, env_id)
    git(repo, "checkout", "-q", "-b", "both", "main")
    write_flight(repo, "orders", source="print('a')\n", meta={"name": "orders"})
    write_flight(repo, "events", source="print('b')\n", meta={"name": "events"})
    sha = git(repo, "rev-parse", "HEAD")

    def check(sha: str) -> tuple[int, dict]:
        run_id = pr_run(sql, env_id, sha)
        assert worker.run_once()
        return run_id, reported(sql, run_id)

    def ran(name: str) -> int:
        return len(account.run_data[account.flights[f"pr-7-{name}"]])

    _, found = check(sha)
    assert (ran("orders"), ran("events")) == (1, 1) and not found["orders"]["reused"]

    # A push that changes one flight replaces the clone, so both load it again.
    write_flight(repo, "events", source="print('c')\n", meta={"name": "events"})
    sha = git(repo, "rev-parse", "HEAD")
    account.run_result = "FAILED"
    second, found = check(sha)
    assert (ran("orders"), ran("events")) == (2, 2) and account.dropped == ["ingest_pr_7"]
    assert not found["orders"]["reused"] and run_row(sql, second)["status"] == "failed"

    # So does a run after one that failed.
    account.run_result = "SUCCEEDED"
    third, found = check(sha)
    assert (ran("orders"), ran("events")) == (3, 3) and run_row(sql, third)["status"] == "success"

    # A push that touches no flight runs none, and leaves the clone alone.
    git(repo, "commit", "-q", "--allow-empty", "-m", "nothing")
    sha = git(repo, "rev-parse", "HEAD")
    clones = len(account.clones)
    fourth, found = check(sha)
    assert (ran("orders"), ran("events")) == (3, 3) and len(account.clones) == clones
    assert found["orders"]["reused"] and found["orders"]["check_run"] == third
    assert run_row(sql, fourth)["status"] == "success" and run_row(sql, fourth)["raw_clone"] == "ingest_pr_7"
    assert f"orders: Succeeded in run #{third}" in log_text(sql, fourth)

    # Running the same commit again after it passed runs everything again.
    check(sha)
    assert (ran("orders"), ran("events")) == (4, 4)
    git(repo, "checkout", "-q", "main")


def test_a_pull_request_run_says_what_each_flight_loaded_beside_production(
    app, admin, worker, sql, keys, repo
):
    account = FakeAccount()
    worker.flight_api = account.open
    env_id = keyed_env(sql, keys)
    write_flight(repo, "orders", meta=DEV)
    deploy(worker, sql, env_id)
    flight = sql.execute("select id from flights").fetchone()["id"]
    sql.execute(
        "insert into flight_runs (flight_id, run_number, status, started_at, ended_at, log) values"
        " (%s, 90, 'succeeded', now() - interval '70 seconds', now(), %s)",
        (
            flight,
            "@flight-run load ok rows=1000 effect=table:main.orders\n@flight-run old ok rows=5 effect=table:main.old",
        ),
    )
    sha = branch(repo, "faster", DEV, "print('faster')\n")
    finish = account.finish
    lines = [
        "2026-12-02 17:15:14,695 INFO @flight-run load ok rows=12 effect=table:ingest_pr_7.main.orders",
        "2026-12-02 17:15:15,001 INFO @flight-run items ok effect=table:ingest.main.items",
        "@flight-run none ok rows=0 effect=table:main.none",
    ]

    def finish_with_log(name, number, *args, **kwargs):
        finish(name, number, *args, **kwargs)
        account.log_data[(account.flights[name], number)] = lines

    account.finish = finish_with_log
    run_id = pr_run(sql, env_id, sha)
    assert worker.run_once()
    run = reported(sql, run_id)["orders"]
    assert run["tables"] == [
        {"name": "main.items", "rows": "No count", "production": "—"},
        {"name": "main.none", "rows": "0", "production": "—"},
        {"name": "main.old", "rows": "—", "production": "5"},
        {"name": "main.orders", "rows": "12", "production": "1,000"},
    ]
    assert run["no_rows"] == ["main.none"]
    assert run["production"]["status"] == "succeeded" and run["production"]["seconds"] == 70
    assert run["warnings"] == [
        "No rows= for ingest.main.items, so a build counts each as loaded on every run."
    ]
    log = log_text(sql, run_id)
    assert f"http://testserver/main/runs/{run_id}/flights/{run['id']}" in log
    assert "main.orders rows: 12 (Ingest: 1,000)" in log
    assert "Ingest's last successful run: 1m 10s" in log

    browser, _ = admin
    page = browser.get(f"/main/runs/{run_id}/flights/{run['id']}")
    assert "<th>Ingest</th>" in page.text
    assert page.status_code == 200 and "1,000" in page.text and "Open in MotherDuck" in page.text
    assert f"/main/runs/{run_id}/flights/{run['id']}" in browser.get(f"/main/runs/{run_id}").text
    assert browser.get(f"/main/runs/{run_id + 1}/flights/{run['id']}").status_code == 404

    client = agent(app, make_token(browser))
    project = sql.execute(
        "select p.slug, e.slug as env from environments e join projects p on p.id = e.project_id where e.id = %s",
        (env_id,),
    ).fetchone()
    where = {"project": project["slug"], "environment": project["env"], "flight": "orders"}
    [listed] = call(client, "list_flight_runs", **where, pull_request=7).json()["runs"]
    assert listed["id"] == run["id"] and listed["pull_request"] == 7
    assert run["id"] not in [r["id"] for r in call(client, "list_flight_runs", **where).json()["runs"]]
    got = call(client, "get_flight_run", flight_run_id=run["id"]).json()
    assert got["wrote"] == ["ingest.main.items", "ingest.main.none", "ingest.main.orders"]
    assert got["no_rows"] == ["ingest.main.none"] and got["url"].endswith(f"/flights/{run['id']}")

    # It never counts as a run of the real flight.
    assert (
        sql.execute(
            "select count(*) as n from flight_runs where run_number <> 90 and trigger is distinct from 'deploy'"
        ).fetchone()["n"]
        == 0
    )


def test_change_words():
    entry = {
        "name": "orders",
        "change": "changed",
        "fields": ["config"],
        "config": flights.config_changes({"A": "1", "B": "x"}, {"A": "2", "C": "y"}),
        "grant": [],
        "revoke": ["role:old"],
        "runs_on_deploy": True,
    }
    assert flights.change_words(entry) == (
        "Changes config (A: 1 → 2, B: x → unset, C: unset → y); revokes run from role:old; runs once deployed"
    )
    assert flight_work.Plan(flights.Flight("x", "p", ""), "create").runs
