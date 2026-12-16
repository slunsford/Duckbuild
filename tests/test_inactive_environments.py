"""Switching an environment off without deleting it: nothing runs there, and it's hidden but on Environments."""

from datetime import timedelta

import pytest

from duckbuild import gitevents, reruns, runs
from duckbuild.worker import flights as flight_work
from tests.test_api import agent, call, make_token
from tests.test_environments import ENV
from tests.test_flights import FakeAccount, deploy, flights_env, write_flight
from tests.test_schedules import add_schedule, clock, scheduler, triggers  # noqa: F401 (fixtures)
from tests.test_worker import make_env, make_job

STAGING = {**ENV, "name": "Staging", "slug": "staging", "target_database": "analytics_staging"}


def deactivate(sql, env_id):
    sql.execute("update environments set active = false where id = %s", (env_id,))


def two_environments(browser, sql):
    """Production and staging, each with a job; returns staging's job."""
    browser.post("/projects/main/environments", data={**ENV, "production": "on"})
    browser.post("/projects/main/environments", data=STAGING)
    browser.post("/prod/jobs", data={"name": "Deploy Prod", "steps": ["build"], "enabled": "on"})
    browser.post("/staging/jobs", data={"name": "Deploy Staging", "steps": ["build"], "enabled": "on"})
    return sql.execute("select id from jobs where name = 'Deploy Staging'").fetchone()["id"]


def test_nothing_starts_in_an_inactive_environment(sql, keys):
    env = make_env(sql, keys)
    job = make_job(sql, env, on_merges_and_releases=True)
    deactivate(sql, env)
    with pytest.raises(runs.InactiveEnvironment, match="Prod is inactive"):
        runs.enqueue_job(sql, job, "manual")
    project = sql.execute("select id from projects").fetchone()["id"]
    status, message = gitevents.push(sql, project, {"ref": "refs/heads/main", "after": "abc1234"})
    assert status == "ignored" and message == "No enabled job runs on a merge to main."


def test_schedules_wait_while_inactive_and_start_afresh(scheduler, clock, sql, keys):  # noqa: F811
    env = make_env(sql, keys)
    job = make_job(sql, env)
    add_schedule(sql, job, next_run_at=clock.value)
    deactivate(sql, env)
    clock.value += timedelta(hours=3)
    assert scheduler.tick(sql) == 0
    # Nothing is logged for the times it would have run.
    assert triggers(sql) == []

    # Back on, it starts from its next time, not with the ones it missed.
    sql.execute("update environments set active = true where id = %s", (env,))
    sql.execute("update job_schedules set next_run_at = null")
    assert scheduler.tick(sql) == 0
    next_at = sql.execute("select next_run_at from job_schedules").fetchone()["next_run_at"]
    assert next_at == clock.value + timedelta(hours=1)


def test_deactivating_from_settings(admin, sql):
    browser, _ = admin
    job = two_environments(browser, sql)
    queued = runs.enqueue_job(sql, job, "manual")

    page = browser.get("/staging/settings").text
    assert "Deactivate Environment" in page
    # Production can't be switched off.
    assert "Production can&#39;t be deactivated" in browser.get("/prod/settings").text
    browser.post("/prod/active", data={"confirm": "prod"})
    assert sql.execute("select active from environments where slug = 'prod'").fetchone()["active"]

    # Without the slug typed, nothing happens.
    browser.post("/staging/active", data={"confirm": "nope"})
    assert sql.execute("select active from environments where slug = 'staging'").fetchone()["active"]
    response = browser.post("/staging/active", data={"confirm": "staging"}, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/staging"
    assert not sql.execute("select active from environments where slug = 'staging'").fetchone()["active"]
    assert (
        sql.execute("select status::text from runs where id = %s", (queued,)).fetchone()["status"]
        == "cancelled"
    )
    # The job keeps its own setting for when it's back.
    assert sql.execute("select enabled from jobs where id = %s", (job,)).fetchone()["enabled"]
    assert sql.execute("select action from audit_log order by id desc").fetchone()["action"] == (
        "environment.deactivate"
    )

    page = browser.get("/staging").text
    assert "This environment is inactive" in page and "Reactivate" in page
    job_page = browser.get(f"/jobs/{job}").text
    assert "is inactive, so this job doesn't run" in job_page and "Run Now" not in job_page
    refused = browser.post(f"/jobs/{job}/run")
    assert refused.status_code == 409 and "Staging is inactive" in refused.text
    # It can't be made production while it's off.
    assert "Reactivate it to make it production." in browser.get("/staging/settings").text

    # Loaded again by the browser, the address goes to the environment's page rather than an error.
    again = browser.get("/staging/active", follow_redirects=False)
    assert again.status_code == 303 and again.headers["location"] == "/staging"
    browser.post("/staging/active", data={"active": "true"})
    assert sql.execute("select active from environments where slug = 'staging'").fetchone()["active"]
    assert "This environment is inactive" not in browser.get("/staging").text


def test_an_inactive_environment_is_hidden_but_on_environments(admin, sql):
    browser, _ = admin
    job = two_environments(browser, sql)
    run = runs.enqueue_job(sql, job, "manual")
    sql.execute("update runs set status = 'success', finished_at = now() where id = %s", (run,))
    browser.post("/staging/active", data={"confirm": "staging"})

    environments = browser.get("/environments").text
    assert "Inactive Environments" in environments and 'href="/staging"' in environments
    assert "Deploy Staging" not in browser.get("/jobs").text
    assert "Deploy Prod" in browser.get("/jobs").text
    assert f'href="/main/runs/{run}"' not in browser.get("/runs").text
    assert ">Staging<" not in browser.get("/").text
    # Asked for by name, as its page links, its jobs and runs are there.
    assert "Deploy Staging" in browser.get("/jobs?environment=staging").text
    assert f'href="/main/runs/{run}"' in browser.get("/runs?environment=staging").text
    assert reruns.blocker(sql, run) == "Staging is inactive. Reactivate it to run anything there."


def test_the_api_switches_environments_and_leaves_inactive_ones_out(app, admin, sql):
    browser, _ = admin
    job = two_environments(browser, sql)
    client = agent(app, make_token(browser, scope="admin"))

    refused = call(client, "update_environment", environment="prod", active=False)
    assert refused.status_code == 400 and "Production can't be deactivated" in refused.text
    off = call(client, "update_environment", environment="staging", active=False)
    assert off.status_code == 200, off.text
    assert off.json()["active"] is False and off.json()["changed"] == ["active: True → False"]

    listed = {e["slug"]: e["active"] for e in call(client, "list_environments").json()["environments"]}
    assert listed == {"prod": True, "staging": False}
    assert [j["name"] for j in call(client, "list_jobs").json()["jobs"]] == ["Deploy Prod"]
    assert [j["name"] for j in call(client, "list_jobs", environment="staging").json()["jobs"]] == [
        "Deploy Staging"
    ]
    run = call(client, "run_job", job_id=job)
    assert run.status_code == 409 and "Staging is inactive" in run.json()["error"]["message"]

    # Back on and made production in one call.
    on = call(client, "update_environment", environment="staging", active=True, production=True)
    assert on.status_code == 200, on.text
    assert on.json()["active"] is True and on.json()["production"] is True


def test_an_inactive_environments_flights_lose_their_crons_in_motherduck(worker, sql, keys, repo):
    account = FakeAccount()
    worker.flight_api = account.open
    env_id = flights_env(sql, keys)
    write_flight(repo, "orders")
    deploy(worker, sql, env_id)
    fid = account.flights["orders"]
    flight = sql.execute("select id from flights").fetchone()
    sql.execute("insert into flight_schedules (flight_id, cron) values (%s, '0 6 * * *')", (flight["id"],))

    def sync():
        with account.open(None, None) as api:
            flight_work.sync_schedules(sql, api, {"id": env_id})

    sync()
    assert account.crons[fid] == ("0 6 * * *", "ACTIVE")
    deactivate(sql, env_id)
    sync()
    assert fid not in account.crons
    # Kept here, and not paused, so it comes back as it was.
    assert sql.execute("select cron, enabled from flight_schedules").fetchone() == {
        "cron": "0 6 * * *",
        "enabled": True,
    }
    sql.execute("update environments set active = true where id = %s", (env_id,))
    sync()
    assert account.crons[fid] == ("0 6 * * *", "ACTIVE")
