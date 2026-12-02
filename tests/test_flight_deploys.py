"""Deploying flights safely: the database key, grants, snapshots, runs after a deploy, and checking pull requests."""

import json
from datetime import UTC, datetime, timedelta

from duckbuild import flights, operations, runs
from duckbuild.worker import flights as flight_work
from tests.conftest import git
from tests.test_ci import deliver, github_setup, hub, pem, pull_request  # noqa: F401 (fixtures)
from tests.test_flights import FakeAccount, deploy, flights_env, write_flight
from tests.test_worker import log_text, run_row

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
    first = deploy(worker, sql, env_id)
    log = log_text(sql, first)
    assert run_row(sql, first)["status"] == "success", log
    assert "Checked 2 deployed flights against the repository" in log
    assert "Started run 1 of orders" in log and "orders's run 1: succeeded" in log
    assert "Didn't run costly: its run_on_deploy is false." in log
    assert account.run_data[account.flights["costly"]] == []

    # Nothing changed: nothing runs.
    second = deploy(worker, sql, env_id)
    assert "Started run" not in log_text(sql, second)

    # A run that fails fails the deploy, with the end of its log.
    account.run_result = "FAILED"
    write_flight(repo, "orders", source="raise SystemExit(1)\n", meta={"name": "orders"})
    third = deploy(worker, sql, env_id)
    log = log_text(sql, third)
    assert run_row(sql, third)["status"] == "failed"
    assert "orders's run 2: failed" in log and "  done" in log


def test_a_flight_that_doesnt_match_after_deploying_isnt_run(worker, sql, keys, repo):
    account = FakeAccount()
    worker.flight_api = account.open
    env_id = flights_env(sql, keys)
    write_flight(repo, "orders", meta={"name": "orders"})
    real_create = account.create

    def lossy_create(name, fields):
        return real_create(name, {k: v for k, v in fields.items() if k != "requirements_txt"})

    account.create = lossy_create
    run_id = deploy(worker, sql, env_id)
    log = log_text(sql, run_id)
    assert run_row(sql, run_id)["status"] == "failed"
    assert "orders doesn't match the repository after deploying: requirements.txt" in log
    assert "Ran nothing" in log and account.run_data[account.flights["orders"]] == []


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


def pr_check(sql, env_id: int, sha: str, number: int = 7, fork: bool = False) -> int:
    sql.execute(
        "insert into pull_requests (project_id, number, title, url, head_sha, state)"
        " select project_id, %s, 't', 'u', %s, 'open' from environments where id = %s on conflict do nothing",
        (number, sha, env_id),
    )
    return runs.enqueue(
        sql,
        environment_id=env_id,
        steps=[],
        trigger="ci",
        kind="flights_check",
        pr_number=number,
        pr_sha=sha,
        database_override=None if fork else f"ingest_pr_{number}",
    )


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
    run_id = pr_check(sql, env_id, sha)
    assert worker.run_once()
    log = log_text(sql, run_id)
    assert run_row(sql, run_id)["status"] == "success", log
    assert "orders: Changes main.py; runs once deployed" in log
    assert "TARGET_DATABASE=ingest (runs here write to ingest_pr_7)" in log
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
    run_id = pr_check(sql, env_id, sha)
    assert worker.run_once()
    log = log_text(sql, run_id)
    assert account.dropped == ["ingest_pr_7"] and len(account.clones) == 2
    assert "pr-7-orders's run 2: stopped at the limit" in log
    assert run_row(sql, run_id)["status"] == "success", log

    # Closing the pull request deletes its flights and drops its clone.
    pr_flight = account.flights["pr-7-orders"]
    runs.enqueue(
        sql,
        environment_id=env_id,
        steps=[],
        trigger="ci",
        kind="cleanup",
        pr_number=7,
        database_override="ingest_pr_7",
    )
    dropped = []
    worker.drop_pr_database = lambda token, name, work_dir: dropped.append(name) or True
    assert worker.run_once()
    assert account.deleted == [pr_flight] and dropped == ["ingest_pr_7"]
    assert sql.execute("select count(*) as n from pull_request_flights").fetchone()["n"] == 0


def test_a_forks_flights_are_planned_not_run(worker, sql, keys, repo):
    account = FakeAccount()
    worker.flight_api = account.open
    env_id = keyed_env(sql, keys)
    write_flight(repo, "orders", meta=DEV)
    deploy(worker, sql, env_id)
    sha = branch(repo, "forked", DEV, "print('fork')\n")
    run_id = pr_check(sql, env_id, sha, fork=True)
    assert worker.run_once()
    log = log_text(sql, run_id)
    assert run_row(sql, run_id)["status"] == "success", log
    assert "orders: Changes main.py" in log and "Ran nothing: the pull request is from a fork" in log
    assert account.clones == [] and "pr-7-orders" not in account.flights


def test_a_failed_pull_request_run_fails_its_check(app, sql, keys, worker, hub, github_setup, repo):  # noqa: F811
    account = FakeAccount()
    worker.flight_api = account.open
    env_id = keyed_env(sql, keys, name="Ingest")
    write_flight(repo, "orders", meta=DEV)
    deploy(worker, sql, env_id)
    sha = branch(repo, "broken", DEV, "raise SystemExit(1)\n")
    account.run_result = "FAILED"
    deliver(app, pull_request("opened", sha))
    worker.process_webhooks()
    run = sql.execute("select * from runs where kind = 'flights_check'").fetchone()
    assert run["database_override"] == "ingest_pr_7"
    assert worker.run_once()
    assert run_row(sql, run["id"])["status"] == "failed"
    [done] = [p for p in hub.to("/check-runs", "PATCH") if p.get("status") == "completed"]
    assert done["conclusion"] == "failure" and done["output"]["title"] == "1 flight run failed"
    assert (
        "| orders | Changes main.py; runs once deployed; pull request run: failed |"
        in done["output"]["summary"]
    )
    [comment] = hub.to("/issues/7/comments", "POST")
    assert "#### Flights: Ingest" in comment["body"]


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
