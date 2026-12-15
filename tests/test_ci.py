import base64
import hashlib
import hmac
import json
import re
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from duckbuild import ci, github, job_types, runs, sealing, steps, tasks
from duckbuild.worker import git as worker_git
from duckbuild.worker import places
from duckbuild.worker.motherduck import CREATED
from tests.conftest import git
from tests.test_worker import log_text, make_env, make_job, run_row, task_log, task_row

WEBHOOK_SECRET = "whsec_test_secret"
REPO = "acme/analytics"


@pytest.fixture(scope="module")
def pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()


class FakeGitHub:
    """Stands in for api.github.com: records every call and hands out ids."""

    def __init__(self):
        self.calls: list[tuple[str, str, dict | None]] = []
        self.next_id = 100
        self.fail: dict[str, int] = {}

    def __call__(self, method, url, headers, body):
        path = url.removeprefix("https://api.github.com")
        payload = json.loads(body) if body else None
        self.calls.append((method, path, payload))
        for fragment, status in self.fail.items():
            if fragment in path:
                return status, {"message": "nope"}
        if path.endswith("/access_tokens"):
            return 201, {"token": "ghs_installation_token"}
        self.next_id += 1
        return 201 if method == "POST" else 200, {"id": self.next_id}

    def to(self, fragment: str, method: str | None = None) -> list[Any]:
        return [p for m, path, p in self.calls if fragment in path and (method is None or m == method)]


@pytest.fixture
def hub(worker) -> FakeGitHub:
    fake = FakeGitHub()
    worker.github_transport = fake
    return fake


@pytest.fixture
def github_setup(sql, keys, pem, repo, monkeypatch, worker):
    """The instance is connected to GitHub, and its repository's URL resolves to the local test repository."""
    key_secret = sql.execute(
        "insert into secrets (purpose, sealed, hint) values ('github_app_key', %s, '') returning id",
        (sealing.seal(keys.public, pem),),
    ).fetchone()["id"]
    hook_secret = sql.execute(
        "insert into secrets (purpose, sealed, hint) values ('github_webhook_secret', %s, '') returning id",
        (sealing.seal(keys.public, WEBHOOK_SECRET),),
    ).fetchone()["id"]
    url = f"https://github.com/{REPO}.git"
    sql.execute(
        "update instance set github_app_id = '12345', github_key_secret_id = %s,"
        " github_webhook_secret_id = %s",
        (key_secret, hook_secret),
    )
    sql.execute("update projects set repo_url = %s", (url,))
    # Fetches of the GitHub URL read the local repository instead.
    monkeypatch.setitem(worker_git.GIT_ENV, "GIT_CONFIG_COUNT", "1")
    monkeypatch.setitem(worker_git.GIT_ENV, "GIT_CONFIG_KEY_0", f"url.{repo.as_uri()}.insteadOf")
    monkeypatch.setitem(worker_git.GIT_ENV, "GIT_CONFIG_VALUE_0", url)


def branch(repo: Path, name: str, **behaviour) -> str:
    """A branch with one more commit, and its SHA. The checkout goes back to main."""
    git(repo, "checkout", "-q", "-b", name, "main")
    (repo / "transform" / "fake_dbt.json").write_text(json.dumps(behaviour))
    (repo / "transform" / f"{name}.sql").write_text(name)
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", name)
    sha = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "main")
    return sha


def pull_request(
    action: str, sha: str, number: int = 7, head_repo: str = REPO, repository: str = REPO
) -> dict:
    return {
        "action": action,
        "number": number,
        "pull_request": {
            "number": number,
            "title": "Add coffee ratings",
            "html_url": f"https://github.com/{REPO}/pull/{number}",
            "head": {"sha": sha, "ref": "feature", "repo": {"full_name": head_repo}},
        },
        "repository": {"full_name": repository},
        "installation": {"id": 555},
    }


def sign(body: bytes, secret: str = WEBHOOK_SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def deliver(
    app, payload: dict, event: str = "pull_request", delivery: str | None = None, secret: str = WEBHOOK_SECRET
):
    body = json.dumps(payload).encode()
    return app.browser().post(
        "/webhooks/github",
        content=body,
        headers={
            "X-GitHub-Event": event,
            "X-GitHub-Delivery": delivery or f"d-{hashlib.sha256(body).hexdigest()[:12]}",
            "X-Hub-Signature-256": sign(body, secret),
            "Content-Type": "application/json",
        },
    )


def ci_job(sql, keys, **overrides) -> tuple[int, int]:
    env_id = make_env(sql, keys, slug="ci", target_database="analytics_ci", dbt_target="ci")
    job_id = make_job(
        sql,
        env_id,
        name="PR build",
        steps=["build --select state:modified+"],
        on_pull_request=True,
        **overrides,
    )
    return env_id, job_id


# The pieces


def test_signature_check():
    body = b'{"zen": "Keep it logically awesome."}'
    assert github.verify_signature("s3cret", body, sign(body, "s3cret"))
    assert not github.verify_signature("s3cret", body, sign(body, "other"))
    assert not github.verify_signature("s3cret", body + b" ", sign(body, "s3cret"))
    assert not github.verify_signature("s3cret", body, None)
    assert not github.verify_signature("s3cret", body, "sha1=abc")


def test_app_jwt_is_signed_by_the_key_and_short_lived(pem):
    token = github.app_jwt("12345", pem, now=1_000_000)
    header, claims, signature = token.split(".")

    def decode(part: str) -> bytes:
        return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))

    assert json.loads(decode(header)) == {"alg": "RS256", "typ": "JWT"}
    parsed = json.loads(decode(claims))
    assert parsed["iss"] == "12345" and parsed["exp"] - parsed["iat"] <= 600
    public = github.private_key(pem).public_key()
    public.verify(decode(signature), f"{header}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256())


def test_private_key_must_be_rsa_pem():
    with pytest.raises(github.GitHubError):
        github.private_key("not a key")


def test_installation_token_is_reused_until_it_nears_expiry(pem):
    fake, now = FakeGitHub(), [1000.0]
    app = github.GitHubApp("https://api.github.com", "1", pem, transport=fake, clock=lambda: now[0])
    app.create_check_run(5, REPO, name="a", head_sha="x")
    app.create_check_run(5, REPO, name="b", head_sha="x")
    assert len(fake.to("access_tokens")) == 1
    now[0] += 3600
    app.create_check_run(5, REPO, name="c", head_sha="x")
    assert len(fake.to("access_tokens")) == 2


def test_a_pull_request_owns_only_its_own_schemas():
    names = ["main", "ci_pr_1", "ci_pr_1_staging", "ci_pr_12", "ci_pr_12_marts", "ci_pr_1x", "prod"]
    assert ci.owned_schemas(names, 1) == ["ci_pr_1", "ci_pr_1_staging"]
    assert ci.owned_schemas(names, 12) == ["ci_pr_12", "ci_pr_12_marts"]
    assert ci.owned_schemas(names, 2) == []


# The receiver


def test_receiver_needs_the_webhook_to_be_set_up(app):
    assert deliver(app, {"zen": "x"}, event="ping").status_code == 404


def test_receiver_stores_a_delivery_once(app, sql, github_setup):
    assert deliver(app, {"zen": "x"}, event="ping", delivery="abc").status_code == 202
    assert deliver(app, {"zen": "x"}, event="ping", delivery="abc").status_code == 202  # a redelivery
    assert sql.execute("select count(*) as n from webhook_deliveries").fetchone()["n"] == 1


def test_receiver_ignores_events_nothing_uses(app, sql, github_setup):
    assert deliver(app, {}, event="star").status_code == 204
    assert sql.execute("select count(*) as n from webhook_deliveries").fetchone()["n"] == 0


def test_receiver_refuses_a_huge_body(app, github_setup):
    response = app.browser().post(
        "/webhooks/github",
        content=b"x" * (2 * 1024 * 1024 + 1),
        headers={"X-GitHub-Event": "ping", "X-GitHub-Delivery": "big"},
    )
    assert response.status_code == 413


def test_a_ping_with_the_right_signature_is_done(app, sql, worker, github_setup):
    deliver(app, {"zen": "x"}, event="ping")
    assert worker.process_webhooks() == 1
    row = sql.execute("select status, note from webhook_deliveries").fetchone()
    assert row["status"] == "done" and "signature matches" in row["note"]


def test_a_forged_delivery_is_rejected_and_starts_nothing(app, sql, keys, worker, hub, github_setup, repo):
    ci_job(sql, keys)
    deliver(app, pull_request("opened", branch(repo, "feature")), secret="not-the-secret")
    worker.process_webhooks()
    row = sql.execute("select status, note from webhook_deliveries").fetchone()
    assert row["status"] == "rejected" and "signature" in row["note"]
    assert sql.execute("select count(*) as n from runs").fetchone()["n"] == 0
    assert hub.calls == []


def test_events_for_another_repository_are_ignored(app, sql, keys, worker, hub, github_setup, repo):
    ci_job(sql, keys)
    deliver(app, pull_request("opened", branch(repo, "feature"), repository="acme/other"))
    worker.process_webhooks()
    assert sql.execute("select status from webhook_deliveries").fetchone()["status"] == "ignored"
    assert sql.execute("select count(*) as n from runs").fetchone()["n"] == 0


# CI


def test_an_opened_pull_request_builds_its_commit_in_its_own_database(
    app, sql, keys, worker, hub, github_setup, repo
):
    env_id, job_id = ci_job(sql, keys)
    # Making the database is what records it as the pull request's.
    worker.prepare_account = lambda token, database, attachments, work_dir: [f"{CREATED}{database}"]
    sha = branch(repo, "feature")
    deliver(app, pull_request("opened", sha))
    worker.process_webhooks()

    run = sql.execute("select *, status::text as status from runs").fetchone()
    assert (run["trigger"], run["pr_number"], run["pr_sha"], run["database_override"]) == (
        "ci",
        7,
        sha,
        "analytics_ci_pr_7",
    )
    assert run["job_id"] == job_id and run["environment_id"] == env_id
    [check] = hub.to("/check-runs", "POST")
    assert check["name"] == "Duckbuild: PR build" and check["head_sha"] == sha and check["status"] == "queued"
    assert check["details_url"] == f"http://testserver/runs/{run['id']}"

    assert worker.run_once()
    run = run_row(sql, run["id"])
    log = log_text(sql, run["id"])
    assert run["status"] == "success", log
    assert (run["git_ref"], run["git_sha"]) == ("pull/7", sha)
    # The profile builds into the pull request's database, and models keep the schemas they'd have anywhere.
    assert "path: md:analytics_ci_pr_7" in log and "schema:" not in log
    assert run["schema_override"] is None
    made = sql.execute("select environment_id, name from pull_request_databases").fetchall()
    assert [(m["environment_id"], m["name"]) for m in made] == [(env_id, "analytics_ci_pr_7")]
    assert sql.execute("select count(*) as n from environment_state").fetchone()["n"] == 0

    [started, finished] = hub.to("/check-runs/", "PATCH")
    assert started == {"status": "in_progress"}
    assert finished["conclusion"] == "success" and finished["status"] == "completed"
    assert finished["output"]["title"] == "Passed"
    [comment] = hub.to("/comments", "POST")
    assert (
        comment["body"].startswith(ci.COMMENT_MARKER)
        and "PR build" in comment["body"]
        and "✅ Passed" in comment["body"]
    )
    # The run rendered a preview of the environment's docs, and the comment links to it.
    env_slug = sql.execute("select slug from environments where id = %s", (env_id,)).fetchone()["slug"]
    assert f"(http://testserver/docs/{env_slug}/pr-7/)" in comment["body"]
    assert sql.execute("select comment_id from pull_requests").fetchone()["comment_id"] is not None


def test_a_job_can_build_a_pull_request_into_schemas_instead(app, sql, keys, worker, hub, github_setup, repo):
    ci_job(sql, keys, pr_isolation="schema")
    sha = branch(repo, "feature")
    deliver(app, pull_request("opened", sha))
    worker.process_webhooks()
    run = sql.execute("select schema_override, database_override from runs").fetchone()
    assert (run["schema_override"], run["database_override"]) == ("ci_pr_7", None)

    assert worker.run_once()
    log = log_text(sql, 1)
    assert run_row(sql, 1)["status"] == "success", log
    assert "schema: ci_pr_7" in log and "path: md:analytics_ci\\n" in log
    assert sql.execute("select count(*) as n from pull_request_databases").fetchone()["n"] == 0


def test_a_failing_pull_request_reports_the_failure_but_sends_no_job_alert(
    app, sql, keys, worker, hub, github_setup, repo
):
    _, job_id = ci_job(sql, keys)
    deliver(app, pull_request("opened", branch(repo, "broken", exit=1)))
    worker.process_webhooks()
    assert worker.run_once()

    finished = hub.to("/check-runs/", "PATCH")[-1]
    assert finished["conclusion"] == "failure"
    assert finished["output"]["title"] == "1 failing"
    assert "model.analytics.orders" in finished["output"]["text"]
    # The check is the notification. A branch that's still being worked on mustn't flip the job's alert state.
    assert (
        sql.execute("select alert_state::text as s from jobs where id = %s", (job_id,)).fetchone()["s"]
        == "ok"
    )
    assert sql.execute("select count(*) as n from alerts").fetchone()["n"] == 0


def test_the_comment_is_updated_in_place(app, sql, keys, worker, hub, github_setup, repo):
    ci_job(sql, keys)
    deliver(app, pull_request("opened", branch(repo, "one")))
    worker.process_webhooks()
    worker.run_once()
    deliver(app, pull_request("synchronize", branch(repo, "two")))
    worker.process_webhooks()
    worker.run_once()

    assert len(hub.to("/comments", "POST")) == 1
    [update] = hub.to("/issues/comments/", "PATCH")
    assert "Run #2" in update["body"]


def test_a_new_commit_replaces_the_queued_run(app, sql, keys, worker, hub, github_setup, repo):
    ci_job(sql, keys)
    first, second = branch(repo, "one"), branch(repo, "two")
    deliver(app, pull_request("opened", first))
    worker.process_webhooks()
    deliver(app, pull_request("synchronize", second))
    worker.process_webhooks()

    rows = sql.execute("select pr_sha, status::text as status from runs order by id").fetchall()
    assert [(r["pr_sha"], r["status"]) for r in rows] == [(first, "cancelled"), (second, "queued")]
    # The replaced run's check doesn't stay queued forever.
    cancelled = [p for p in hub.to("/check-runs/", "PATCH") if p.get("conclusion") == "cancelled"]
    assert len(cancelled) == 1
    assert sql.execute("select head_sha from pull_requests").fetchone()["head_sha"] == second


def rerequest(check_run_id: int | None = None, sha: str | None = None, action: str = "rerequested") -> dict:
    """What GitHub sends when someone presses Re-run on one check, or on all of them."""
    about = {"check_run": {"id": check_run_id}} if check_run_id else {"check_suite": {"head_sha": sha}}
    return {"action": action, **about, "repository": {"full_name": REPO}, "installation": {"id": 555}}


def test_a_pull_request_run_can_be_rerun_from_its_page(
    app, admin, sql, keys, worker, hub, github_setup, repo
):
    browser, _ = admin
    _, job_id = ci_job(sql, keys)
    sha = branch(repo, "feature")
    deliver(app, pull_request("opened", sha))
    worker.process_webhooks()
    assert "/runs/1/rerun" not in browser.get("/runs/1").text  # It hasn't finished.
    assert browser.post("/runs/1/rerun").status_code == 409
    worker.run_once()
    assert "/runs/1/rerun" in browser.get("/runs/1").text

    # The job was what was wrong, so its steps as they are now are what run.
    sql.execute('update jobs set steps = \'[{"kind": "dbt", "command": "build"}]\' where id = %s', (job_id,))
    hub.calls.clear()
    response = browser.post("/runs/1/rerun", follow_redirects=False)
    assert response.headers["location"] == "/runs/2"
    run = sql.execute("select * from runs where id = 2").fetchone()
    assert (run["trigger"], run["kind"], run["job_id"], run["pr_number"], run["pr_sha"]) == (
        "ci",
        "job",
        job_id,
        7,
        sha,
    )
    assert run["database_override"] == "analytics_ci_pr_7" and run["triggered_by"]
    assert sql.execute("select args from run_steps where run_id = 2").fetchall() == [{"args": ["build"]}]
    assert "for pull request #7" in browser.get("/runs/2").text

    # The web app can't reach GitHub, so the new check starts with the run.
    assert worker.run_once()
    [check] = hub.to("/check-runs", "POST")
    assert (check["head_sha"], check["status"]) == (sha, "in_progress")
    assert hub.to("/check-runs/", "PATCH")[-1]["conclusion"] == "success"

    # Only the latest run can be rerun, and only while the pull request is open.
    assert "newer run" in browser.post("/runs/1/rerun").text
    deliver(app, pull_request("closed", sha))
    worker.process_webhooks()
    assert "/runs/2/rerun" not in browser.get("/runs/2").text
    assert "closed" in browser.post("/runs/2/rerun").text


def test_a_job_run_reruns_as_a_manual_run(admin, sql, keys, worker, repo):
    browser, _ = admin
    job_id = make_job(sql, make_env(sql, keys))
    run_id = runs.enqueue_job(sql, job_id, "schedule")
    worker.run_once()
    browser.post(f"/runs/{run_id}/rerun")
    new = sql.execute("select trigger, job_id, pr_number from runs order by id desc limit 1").fetchone()
    assert new == {"trigger": "manual", "job_id": job_id, "pr_number": None}


def test_github_re_run_buttons_rerun_checks(app, sql, keys, worker, hub, github_setup, repo):
    _, job_id = ci_job(sql, keys)
    sha = branch(repo, "feature")
    deliver(app, pull_request("opened", sha))
    worker.process_webhooks()
    worker.run_once()

    def press(**about) -> int:
        event = "check_run" if "check_run_id" in about else "check_suite"
        sql.execute("delete from webhook_deliveries")
        assert deliver(app, rerequest(**about), event=event).status_code == 202
        worker.process_webhooks()
        return sql.execute("select count(*) as n from runs").fetchone()["n"]

    check = sql.execute("select check_run_id from runs").fetchone()["check_run_id"]
    assert press(check_run_id=check) == 2
    assert hub.to("/check-runs", "POST")[-1]["status"] == "queued"
    assert press(check_run_id=check) == 2  # The new run is already waiting.
    worker.run_once()
    assert press(sha=sha) == 3  # Re-run all checks starts only the latest run again.
    worker.run_once()
    sql.execute("update jobs set enabled = false where id = %s", (job_id,))
    assert press(sha=sha) == 3

    # The other changes GitHub sends about checks aren't kept.
    assert deliver(app, rerequest(sha=sha, action="completed"), event="check_suite").status_code == 204


def test_flights_checks_can_be_rerun(sql, keys, admin):
    browser, _ = admin
    env_id = make_env(sql, keys)
    sql.execute(
        "insert into pull_requests (project_id, number, title, url, head_sha, state)"
        " select project_id, 7, 't', 'u', 'abc', 'open' from environments where id = %s",
        (env_id,),
    )
    run_id = runs.enqueue(
        sql, environment_id=env_id, steps=[], trigger="ci", kind="flights_check", pr_number=7, pr_sha="abc"
    )
    sql.execute("update runs set status = 'failed' where id = %s", (run_id,))
    browser.post(f"/runs/{run_id}/rerun")
    new = sql.execute("select kind, pr_number, pr_sha from runs order by id desc limit 1").fetchone()
    assert new == {"kind": "flights_check", "pr_number": 7, "pr_sha": "abc"}


def test_pull_requests_from_forks_do_not_run(app, sql, keys, worker, hub, github_setup, repo):
    ci_job(sql, keys)
    deliver(app, pull_request("opened", branch(repo, "forked"), head_repo="stranger/analytics"))
    worker.process_webhooks()

    assert sql.execute("select count(*) as n from runs").fetchone()["n"] == 0
    [check] = hub.to("/check-runs", "POST")
    assert check["conclusion"] == "neutral" and "fork" in check["output"]["title"]
    assert "fork" in sql.execute("select note from webhook_deliveries").fetchone()["note"]


def test_a_job_that_is_not_ci_is_left_alone(app, sql, keys, worker, hub, github_setup, repo):
    env_id = make_env(sql, keys, slug="ci")
    make_job(sql, env_id)
    deliver(app, pull_request("opened", branch(repo, "feature")))
    worker.process_webhooks()
    assert sql.execute("select status from webhook_deliveries").fetchone()["status"] == "ignored"
    assert sql.execute("select count(*) as n from runs").fetchone()["n"] == 0


def test_a_run_survives_github_being_unreachable(app, sql, keys, worker, hub, github_setup, repo):
    ci_job(sql, keys)
    hub.fail["/check-runs"] = 500
    deliver(app, pull_request("opened", branch(repo, "feature")))
    worker.process_webhooks()
    assert worker.run_once()
    assert run_row(sql, 1)["status"] == "success"


def test_closing_a_pull_request_drops_the_database_it_made(app, sql, keys, worker, hub, github_setup, repo):
    env_id, _ = ci_job(sql, keys)
    worker.prepare_account = lambda token, database, attachments, work_dir: [f"{CREATED}{database}"]
    sha = branch(repo, "feature")
    deliver(app, pull_request("opened", sha))
    worker.process_webhooks()
    worker.run_once()

    dropped: list[tuple[str, str]] = []
    worker.drop_pr_database = lambda token, name, work_dir: dropped.append((token, name)) or True
    deliver(app, pull_request("closed", sha))
    worker.process_webhooks()
    cleanup = sql.execute("select * from tasks where kind = 'cleanup'").fetchone()
    assert cleanup["environment_id"] == env_id and cleanup["pr_number"] == 7
    assert (cleanup["database_override"], cleanup["schema_override"]) == ("analytics_ci_pr_7", None)
    # A task, so it took no run number.
    assert sql.execute("select count(*) as n from runs").fetchone()["n"] == 1

    assert worker.run_once()
    assert task_row(sql, cleanup["id"])["status"] == "success"
    assert dropped == [("md_service_token_9f8e7d6c", "analytics_ci_pr_7")]
    assert "Dropped database analytics_ci_pr_7" in task_log(sql, cleanup["id"])
    assert sql.execute("select count(*) as n from pull_request_databases").fetchone()["n"] == 0
    assert sql.execute("select state from pull_requests").fetchone()["state"] == "closed"


def test_cleanup_never_drops_a_database_duckbuild_did_not_make(
    app, sql, keys, worker, hub, github_setup, repo
):
    """The database was already there when the run began, so prepare_account didn't create it."""
    ci_job(sql, keys)
    sha = branch(repo, "feature")
    deliver(app, pull_request("opened", sha))
    worker.process_webhooks()
    worker.run_once()
    assert sql.execute("select count(*) as n from pull_request_databases").fetchone()["n"] == 0

    worker.drop_pr_database = lambda *a: pytest.fail("dropped a database it didn't make")
    deliver(app, pull_request("closed", sha))
    worker.process_webhooks()
    assert worker.run_once()
    cleanup = sql.execute("select id from tasks where kind = 'cleanup'").fetchone()
    assert task_row(sql, cleanup["id"])["status"] == "success"
    assert "Left analytics_ci_pr_7 alone" in task_log(sql, cleanup["id"])


def test_closing_a_pull_request_built_into_schemas_drops_only_its_schemas(
    app, sql, keys, worker, hub, github_setup, repo
):
    env_id, _ = ci_job(sql, keys, pr_isolation="schema")
    sha = branch(repo, "feature")
    deliver(app, pull_request("opened", sha))
    worker.process_webhooks()
    worker.run_once()

    dropped_in: list[tuple[str, str, int]] = []

    def fake_drop(token, database, number, work_dir):
        dropped_in.append((token, database, number))
        return ci.owned_schemas(["main", "ci_pr_7", "ci_pr_7_staging", "ci_pr_70"], number)

    worker.drop_pr_schemas = fake_drop
    worker.drop_pr_database = lambda *a: pytest.fail("a schema run has no database to drop")
    deliver(app, pull_request("closed", sha))
    worker.process_webhooks()
    cleanup = sql.execute("select * from tasks where kind = 'cleanup'").fetchone()
    assert cleanup["environment_id"] == env_id
    assert (cleanup["schema_override"], cleanup["database_override"]) == ("ci_pr_7", None)

    assert worker.run_once()
    assert task_row(sql, cleanup["id"])["status"] == "success"
    assert dropped_in == [("md_service_token_9f8e7d6c", "analytics_ci", 7)]
    log = task_log(sql, cleanup["id"])
    assert "Dropped schema ci_pr_7\n" in log + "\n" and "Dropped schema ci_pr_7_staging" in log
    assert "ci_pr_70" not in log


def test_closing_a_pull_request_that_never_ran_has_nothing_to_clean(
    app, sql, keys, worker, hub, github_setup, repo
):
    ci_job(sql, keys)
    deliver(app, pull_request("closed", branch(repo, "feature")))
    worker.process_webhooks()
    assert sql.execute("select count(*) as n from runs").fetchone()["n"] == 0


def test_a_cleanup_waits_for_a_running_build_in_its_environment(sql, keys, worker, github_setup):
    """Cleanup goes through the environment's queue, so it can't drop anything under a build."""
    env_id, _ = ci_job(sql, keys)
    sql.execute(
        "insert into pull_requests (project_id, number, title, url, head_sha, state)"
        " select project_id, 7, 't', 'u', 'x', 'closed' from environments where id = %s",
        (env_id,),
    )
    sql.execute(
        "insert into runs (environment_id, project_id, trigger, status)"
        " select id, project_id, 'ci', 'running' from environments where id = %s",
        (env_id,),
    )
    sql.execute(
        "insert into queue_places (environment_id, queue, run_id, holding) values (%s, 'build', 1, true)",
        (env_id,),
    )
    tasks.enqueue(sql, environment_id=env_id, kind="cleanup", trigger="ci", pr_number=7)
    assert worker.claim(sql) is None
    # And a run waits for a running task the same way.
    places.leave(sql, "runs", 1)
    assert worker.claim(sql)[0] == "tasks"
    runs.enqueue(sql, environment_id=env_id, steps=[["build"]], trigger="manual")
    assert worker.claim(sql) is None


# Settings


def test_connecting_the_app_stores_its_key_sealed(admin, sql, keys, pem):
    browser, _ = admin
    page = browser.get("/admin/github")
    assert page.status_code == 200
    # The setup instructions list every permission the app uses.
    for permission in ("Checks", "Contents", "Deployments", "Metadata", "Pull requests"):
        assert f"<strong>{permission}</strong>" in page.text
    bad = browser.post("/admin/github/app", data={"app_id": "abc", "private_key_pem": pem})
    assert bad.status_code == 422
    bad_key = browser.post("/admin/github/app", data={"app_id": "12345", "private_key_pem": "nonsense"})
    assert bad_key.status_code == 422
    ok = browser.post(
        "/admin/github/app", data={"app_id": "12345", "private_key_pem": pem}, follow_redirects=False
    )
    assert ok.status_code == 303
    row = sql.execute(
        "select i.github_app_id, s.sealed from instance i join secrets s on s.id = i.github_key_secret_id"
    ).fetchone()
    assert row["github_app_id"] == "12345" and pem not in bytes(row["sealed"]).decode(errors="ignore")
    assert sealing.open_sealed(keys.private, bytes(row["sealed"])) == pem.strip()
    assert pem not in browser.get("/admin/github").text


def test_the_webhook_secret_is_shown_once(admin, sql, keys):
    browser, _ = admin
    made = browser.post("/admin/github/webhook-secret")
    assert made.status_code == 200
    stored = sql.execute(
        "select s.sealed from instance i join secrets s on s.id = i.github_webhook_secret_id"
    ).fetchone()
    secret = sealing.open_sealed(keys.private, bytes(stored["sealed"]))
    assert secret in made.text
    assert 'aria-label="Copy Webhook Secret"' in made.text
    assert secret not in browser.get("/admin/github").text


def test_a_job_can_be_made_a_ci_job(admin, sql, keys):
    browser, _ = admin
    make_env(sql, keys, slug="ci")
    response = browser.post(
        "/main/ci/jobs",
        data={
            "name": "PR build",
            "steps": "build --select state:modified+",
            "enabled": "on",
            "on_pull_request": "on",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    assert sql.execute("select on_pull_request from jobs").fetchone()["on_pull_request"] is True


def _section(page: str, name: str) -> bool:
    """Whether the job form has the settings section with this legend."""
    return f"<legend>{name}</legend>" in page


def test_new_job_form_offers_ci_and_merge_types_that_build_only_what_changed(admin, sql, keys):
    browser, _ = admin
    env_id = make_env(sql, keys, slug="ci")
    make_env(sql, keys, slug="prod")

    # Scheduled is the default: no trigger, an optional schedule, and no name filled in.
    scheduled = browser.get("/main/ci/jobs/new").text
    assert (
        "<strong>CI</strong>" in scheduled
        and "<strong>Merge</strong>" in scheduled
        and "<strong>Release</strong>" in scheduled
    )
    assert "<strong>Scheduled</strong>" in scheduled and 'value="build"' in scheduled
    assert (
        not _section(scheduled, "Merges")
        and not _section(scheduled, "Releases")
        and not _section(scheduled, "Pull Requests")
    )
    assert 'name="on_pull_request"' not in scheduled and 'name="add_schedule"' in scheduled
    # The environment comes before the type, since a merge type depends on it.
    assert scheduled.index('name="environment_id"') < scheduled.index(
        '<h2 class="type-cards-title">Type</h2>'
    )

    # CI builds what changed in pull requests, so it shows only the pull request settings, always on.
    ci_form = browser.get("/main/ci/jobs/new?type=ci").text
    assert 'value="build --select state:modified+"' in ci_form and 'value="CI Job"' in ci_form
    assert (
        _section(ci_form, "Pull Requests")
        and not _section(ci_form, "Merges")
        and not _section(ci_form, "Releases")
    )
    assert '<input type="hidden" name="on_pull_request" value="on">' in ci_form
    assert 'name="on_merges_and_releases"' not in ci_form
    assert "Defer To</label>" not in ci_form.split('id="job-form"')[1].split("</form>")[0]
    # It previews guides and dives, and runs only the changed flights, but never deploys them.
    adds = ci_form.split('class="add-steps"')[1].split("</div>")[0]
    assert 'data-add-step="publish_guides"' in adds and 'data-add-step="publish_dives"' in adds
    assert 'data-add-step="deploy_flights"' not in adds
    assert '<span class="run-flights-fixed">Flights <span>Changed</span></span>' in ci_form
    assert steps.pull_request_problem(["publish guides", "publish dives", "build"]) is None
    assert "can't deploy flights" in (steps.pull_request_problem(["deploy flights"]) or "")

    # Merge shows only the ref-move settings.
    merge = browser.get("/main/ci/jobs/new?type=merge").text
    assert 'value="build --select state:modified+"' in merge and 'value="Merge Job"' in merge
    assert _section(merge, "Merges") and not _section(merge, "Pull Requests")
    assert (
        '<input type="hidden" name="on_merges_and_releases" value="on">' in merge
        and 'name="on_pull_request"' not in merge
    )
    assert re.search(rf'<option value="{env_id}" data-path=[^>]* selected>', merge)

    # What the form posts makes a working job without further edits.
    created = browser.post(
        "/main/ci/jobs",
        data={
            "job_type": "ci",
            "name": "Pull Request CI",
            "steps": "build --select state:modified+",
            "enabled": "on",
            "on_pull_request": "on",
        },
        follow_redirects=False,
    )
    assert created.status_code == 303
    job = sql.execute("select on_pull_request, on_merges_and_releases from jobs").fetchone()
    assert job["on_pull_request"] is True and job["on_merges_and_releases"] is False

    # An unknown type is just a scheduled job.
    assert 'value="build"' in browser.get("/main/ci/jobs/new?type=nonsense").text


def test_a_failed_create_keeps_the_type_and_its_settings(admin, sql, keys):
    browser, _ = admin
    make_env(sql, keys, slug="ci")
    # An empty name is refused; the form comes back as a CI form, without the type cards that would reset it.
    response = browser.post(
        "/main/ci/jobs",
        data={"job_type": "ci", "name": "", "steps": "build", "on_pull_request": "on"},
    )
    assert response.status_code == 422
    assert (
        _section(response.text, "Pull Requests")
        and not _section(response.text, "Merges")
        and not _section(response.text, "Releases")
    )
    # The type cards stay, with the type it was sent as still chosen.
    assert 'data-kind="ci"' in response.text and 'aria-current="true"' in response.text


def test_a_saved_job_is_edited_as_the_type_its_trigger_says(admin, sql, keys):
    browser, _ = admin
    env_id = make_env(sql, keys, slug="ci")
    pull = make_job(sql, env_id, name="PR", on_pull_request=True)
    merge = make_job(sql, env_id, name="Merge", on_merges_and_releases=True)
    scheduled = make_job(sql, env_id, name="Nightly")

    pr_page = browser.get(f"/jobs/{pull}/settings").text
    assert (
        _section(pr_page, "Pull Requests")
        and not _section(pr_page, "Merges")
        and not _section(pr_page, "Releases")
    )
    merge_page = browser.get(f"/jobs/{merge}/settings").text
    assert _section(merge_page, "Merges") and not _section(merge_page, "Pull Requests")
    # A scheduled job has no trigger to set: its schedules are on its Schedule tab.
    page = browser.get(f"/jobs/{scheduled}/settings").text
    assert (
        not _section(page, "Merges")
        and not _section(page, "Releases")
        and not _section(page, "Pull Requests")
    )
    assert '<h2 class="type-cards-title">' not in pr_page

    # A job starts one way.
    both = browser.post(
        f"/jobs/{scheduled}",
        data={"name": "Nightly", "steps": "build", "on_pull_request": "on", "on_merges_and_releases": "on"},
    )
    assert both.status_code == 422 and "A job starts one way" in both.text

    # Saving a CI job leaves its other trigger off.
    browser.post(
        f"/jobs/{pull}",
        data={"name": "PR", "steps": "build", "enabled": "on", "on_pull_request": "on"},
        follow_redirects=False,
    )
    saved = sql.execute(
        "select on_pull_request, on_merges_and_releases from jobs where id = %s", (pull,)
    ).fetchone()
    assert saved["on_pull_request"] is True and saved["on_merges_and_releases"] is False


def test_a_release_following_environment_names_its_merge_job_a_release_build(admin, sql, keys):
    browser, _ = admin
    env_id = make_env(sql, keys, slug="prod", ref_kind="release", ref_name=None)
    # A merge asked for on an environment that gets releases is a release job.
    page = browser.get("/main/prod/jobs/new?type=merge").text
    assert (
        'value="Release Job"' in page
        and 'data-kind="release" href="/prod/jobs/new?type=release" aria-current="true"' in page
    )
    assert "<legend>Releases</legend>" in page
    assert re.search(rf'<option value="{env_id}" data-path=[^>]* selected>', page)


# Merge and release jobs


def push_event(ref: str, after: str = "a" * 40, **extra) -> dict:
    return {"ref": ref, "after": after, "repository": {"full_name": REPO}, **extra}


def release_event(action: str, tag: str = "v2.0.0", **release) -> dict:
    return {"action": action, "release": {"tag_name": tag, **release}, "repository": {"full_name": REPO}}


def follower(sql, keys, slug: str, ref_kind: str, ref_name: str | None = None, **job) -> int:
    env_id = make_env(sql, keys, slug=slug, ref_kind=ref_kind, ref_name=ref_name)
    return make_job(sql, env_id, name=f"{slug} build", on_merges_and_releases=True, **job)


def runs_of(sql) -> list[tuple[int, str, str]]:
    return [
        (r["job_id"], r["trigger"], r["status"])
        for r in sql.execute("select job_id, trigger, status::text as status from runs order by id")
    ]


def test_a_merge_to_the_followed_branch_runs_the_jobs_that_ask(app, sql, keys, worker, github_setup):
    staging = follower(sql, keys, "staging", "branch", "main")
    follower(sql, keys, "other", "branch", "develop")  # follows another branch
    quiet = make_env(sql, keys, slug="quiet", ref_kind="branch", ref_name="main")
    make_job(sql, quiet)  # follows main, but doesn't ask
    deliver(app, push_event("refs/heads/main"), event="push")
    worker.process_webhooks()

    # The environment that follows main without a job asking gets a docs refresh: a task, not a run.
    assert runs_of(sql) == [(staging, "git", "queued")]
    refresh = sql.execute("select environment_id, kind, trigger from tasks").fetchall()
    assert [(r["environment_id"], r["kind"], r["trigger"]) for r in refresh] == [(quiet, "docs", "git")]
    log = sql.execute("select kind, outcome, reason, run_id from trigger_log").fetchone()
    assert (
        (log["kind"], log["outcome"]) == ("git", "queued") and "main" in log["reason"] and log["run_id"] == 1
    )
    assert worker.run_once()
    assert run_row(sql, 1)["status"] == "success"


def test_a_push_while_a_run_is_waiting_does_not_queue_another(app, sql, keys, worker, github_setup):
    job = follower(sql, keys, "staging", "branch", "main")
    deliver(app, push_event("refs/heads/main", "a" * 40), event="push")
    deliver(app, push_event("refs/heads/main", "b" * 40), event="push")
    worker.process_webhooks()
    assert runs_of(sql) == [(job, "git", "queued")]
    outcomes = [r["outcome"] for r in sql.execute("select outcome from trigger_log order by id")]
    assert outcomes == ["queued", "skipped"]


def test_a_push_while_a_run_is_going_queues_the_next(app, sql, keys, worker, github_setup):
    job = follower(sql, keys, "staging", "branch", "main")
    env_id = sql.execute("select id from environments").fetchone()["id"]
    sql.execute(
        "insert into runs (environment_id, project_id, job_id, trigger, status)"
        " select id, project_id, %s, 'git', 'running' from environments where id = %s",
        (job, env_id),
    )
    deliver(app, push_event("refs/heads/main"), event="push")
    worker.process_webhooks()
    assert runs_of(sql) == [(job, "git", "running"), (job, "git", "queued")]


def test_pushes_to_other_refs_and_deleted_branches_do_nothing(app, sql, keys, worker, github_setup):
    follower(sql, keys, "staging", "branch", "main")
    deliver(app, push_event("refs/heads/feature"), event="push")
    deliver(app, push_event("refs/heads/main", deleted=True), event="push")
    deliver(app, push_event("refs/notes/commits"), event="push")
    worker.process_webhooks()
    assert runs_of(sql) == []
    assert {r["status"] for r in sql.execute("select status from webhook_deliveries")} == {"ignored"}


def test_a_pushed_tag_runs_the_jobs_following_it(app, sql, keys, worker, github_setup):
    job = follower(sql, keys, "tagged", "tag", "v1.0.0")
    follower(sql, keys, "other", "tag", "v9")
    deliver(app, push_event("refs/tags/v1.0.0"), event="push")
    worker.process_webhooks()
    assert runs_of(sql) == [(job, "git", "queued")]


def test_a_released_release_runs_release_jobs_once(app, sql, keys, worker, github_setup):
    prod = follower(sql, keys, "prod", "release")
    pre = follower(sql, keys, "beta", "prerelease")
    # A full release fires both events. `released` starts release environments, `published` prerelease ones.
    deliver(app, release_event("published"), event="release")
    deliver(app, release_event("released"), event="release")
    deliver(app, release_event("created"), event="release")
    worker.process_webhooks()
    assert sorted(runs_of(sql)) == sorted([(prod, "git", "queued"), (pre, "git", "queued")])


def test_a_prerelease_starts_only_prerelease_jobs(app, sql, keys, worker, github_setup):
    follower(sql, keys, "prod", "release")
    pre = follower(sql, keys, "beta", "prerelease")
    deliver(app, release_event("published", "v2.0.0-rc1", prerelease=True), event="release")
    worker.process_webhooks()
    assert runs_of(sql) == [(pre, "git", "queued")]


def test_a_draft_release_does_not_run_anything(app, sql, keys, worker, github_setup):
    follower(sql, keys, "prod", "release")
    deliver(app, release_event("released", draft=True), event="release")
    worker.process_webhooks()
    assert runs_of(sql) == []


def test_a_disabled_job_does_not_follow_the_ref(app, sql, keys, worker, github_setup):
    follower(sql, keys, "staging", "branch", "main", enabled=False)
    deliver(app, push_event("refs/heads/main"), event="push")
    worker.process_webhooks()
    # Only the docs refresh, which is a task, not a run.
    assert runs_of(sql) == []
    assert sql.execute("select kind from tasks").fetchone()["kind"] == "docs"


def test_a_forged_push_starts_nothing(app, sql, keys, worker, github_setup):
    follower(sql, keys, "staging", "branch", "main")
    deliver(app, push_event("refs/heads/main"), event="push", secret="wrong")
    worker.process_webhooks()
    assert runs_of(sql) == []


def test_a_job_can_be_set_to_run_on_merges_and_releases(admin, sql, keys):
    browser, _ = admin
    make_env(sql, keys, slug="staging")
    response = browser.post(
        "/main/staging/jobs",
        data={"name": "Merge", "steps": "build", "enabled": "on", "on_merges_and_releases": "on"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    assert sql.execute("select on_merges_and_releases from jobs").fetchone()["on_merges_and_releases"] is True
    page = browser.get(f"{response.headers['location']}/settings")
    assert _section(page.text, "Merges")


# Reading a private repository


def test_the_token_reaches_git_only_as_a_header_for_github(monkeypatch):
    monkeypatch.setitem(worker_git.GIT_ENV, "GIT_CONFIG_COUNT", "1")  # something else already set one
    plain = worker_git.auth_env(None)
    assert plain["GIT_CONFIG_COUNT"] == "1"

    env = worker_git.auth_env("ghs_secret")
    assert env["GIT_CONFIG_COUNT"] == "2"
    assert env["GIT_CONFIG_KEY_1"] == "http.https://github.com/.extraheader"
    basic = base64.b64encode(b"x-access-token:ghs_secret").decode()
    assert env["GIT_CONFIG_VALUE_1"] == f"AUTHORIZATION: basic {basic}"
    assert "ghs_secret" not in "".join(v for k, v in env.items() if k != "GIT_CONFIG_VALUE_1")
    assert worker_git.is_github_https("https://github.com/acme/analytics.git")
    assert not worker_git.is_github_https("git@github.com:acme/analytics.git")
    assert not worker_git.is_github_https("https://evil.example/github.com/acme/analytics.git")


def spy_on_git(monkeypatch) -> list[str | None]:
    seen: list[str | None] = []
    original = worker_git.update_mirror

    def update_mirror(work_dir, repo_url, token=None):
        seen.append(token)
        return original(work_dir, repo_url, token)

    monkeypatch.setattr(worker_git, "update_mirror", update_mirror)
    return seen


def test_a_run_reads_the_repository_as_the_app_and_keeps_the_token_out_of_the_log(
    sql, keys, worker, hub, github_setup, monkeypatch
):
    seen = spy_on_git(monkeypatch)
    looked_up: list[str | None] = []
    worker.release_lookup = lambda url, pre, token=None: looked_up.append(token) or "v1.0.0"
    env_id = make_env(sql, keys, slug="prod", ref_kind="release", ref_name=None)
    run_id = runs.enqueue_job(sql, make_job(sql, env_id), "manual")
    assert worker.run_once()

    assert run_row(sql, run_id)["status"] == "success", log_text(sql, run_id)
    assert seen == ["ghs_installation_token"] and looked_up == ["ghs_installation_token"]
    assert "ghs_installation_token" not in log_text(sql, run_id)
    assert hub.to("/repos/acme/analytics/installation", "GET") == [None]


def test_a_run_without_the_app_installed_goes_on_without_credentials(
    sql, keys, worker, hub, github_setup, monkeypatch
):
    seen = spy_on_git(monkeypatch)
    hub.fail["/repos/acme/analytics/installation"] = 404
    env_id = make_env(sql, keys, slug="prod")
    run_id = runs.enqueue_job(sql, make_job(sql, env_id), "manual")
    assert worker.run_once()

    assert run_row(sql, run_id)["status"] == "success", log_text(sql, run_id)
    assert seen == [None]
    assert "trying without" in log_text(sql, run_id)


def test_the_token_is_not_sent_to_other_hosts(sql, keys, worker, hub, github_setup, monkeypatch, repo):
    seen = spy_on_git(monkeypatch)
    sql.execute("update projects set repo_url = %s", (repo.as_uri(),))
    env_id = make_env(sql, keys, slug="prod")
    runs.enqueue_job(sql, make_job(sql, env_id), "manual")
    assert worker.run_once()
    assert seen == [None] and hub.calls == []


def test_without_the_app_set_up_nothing_changes(sql, keys, worker, hub, monkeypatch):
    seen = spy_on_git(monkeypatch)
    env_id = make_env(sql, keys, slug="prod")
    runs.enqueue_job(sql, make_job(sql, env_id), "manual")
    assert worker.run_once()
    assert seen == [None] and hub.calls == []


def test_a_connected_app_shows_its_facts_and_a_rotate_button(admin, pem):
    browser, _ = admin
    before = browser.get("/admin/github").text
    assert (
        'class="rotate"' not in before and "data-dropzone" in before
    )  # nothing set: the form is right there

    browser.post("/admin/github/app", data={"app_id": "12345", "private_key_pem": pem})
    after = browser.get("/admin/github").text
    assert 'class="rotate"' in after and "Rotate Key" in after
    assert "<code>12345</code>" in after and "Set 20" in after
    assert pem.strip() not in after

    # A key that doesn't parse leaves the form open, so the error and the field are both in view.
    bad = browser.post("/admin/github/app", data={"app_id": "12345", "private_key_pem": "nonsense"})
    assert bad.status_code == 422 and 'class="rotate" open' in bad.text


def test_new_job_form_can_add_a_schedule(admin, sql, keys):
    browser, _ = admin
    make_env(sql, keys, slug="ci")
    page = browser.get("/main/ci/jobs/new").text
    # A scheduled job can be given its first schedule as it's made.
    assert 'name="add_schedule"' in page
    # A CI or merge job starts from git, so its form has no schedule.
    for kind in ("ci", "merge"):
        typed = browser.get(f"/main/ci/jobs/new?type={kind}").text
        assert 'name="add_schedule"' not in typed

    base = {"name": "Nightly", "steps": "build", "enabled": "on"}
    # Without the box ticked no schedule is made, even though the picker's fields are posted.
    browser.post("/main/ci/jobs", data={**base, "every": "daily", "at": "02:00", "timezone": "UTC"})
    assert sql.execute("select count(*) as n from job_schedules").fetchone()["n"] == 0

    created = browser.post(
        "/main/ci/jobs",
        data={
            **base,
            "name": "Nightly 2",
            "add_schedule": "on",
            "every": "daily",
            "at": "02:30",
            "timezone": "UTC",
        },
        follow_redirects=False,
    )
    assert created.status_code == 303
    row = sql.execute("select cron, timezone, enabled, next_run_at from job_schedules").fetchone()
    assert (row["cron"], row["timezone"], row["enabled"]) == ("30 2 * * *", "UTC", True)
    assert row["next_run_at"] is not None

    # A bad schedule stops the job being made, and the form keeps what was typed.
    bad = browser.post(
        "/main/ci/jobs",
        data={
            **base,
            "name": "Broken",
            "add_schedule": "on",
            "every": "cron",
            "cron": "nope",
            "timezone": "UTC",
        },
    )
    assert bad.status_code == 422 and 'role="alert"' in bad.text and 'value="nope"' in bad.text
    assert sql.execute("select count(*) as n from jobs where name = 'Broken'").fetchone()["n"] == 0


def test_a_job_is_made_in_the_environment_picked_on_the_form_and_can_move(admin, sql, keys):
    browser, _ = admin
    ci_id = make_env(sql, keys, slug="ci")
    prod_id = make_env(sql, keys, slug="prod")
    # The Jobs page's button has no environment of its own; the form has the picker.
    assert 'href="/jobs/new"' in browser.get("/jobs").text
    form = browser.get("/main/ci/jobs/new").text
    assert (
        'name="environment_id"' in form
        and f'<option value="{ci_id}" data-path="/ci" data-git-kind="merge"' in form
    )

    created = browser.post(
        "/main/ci/jobs",
        data={"environment_id": str(prod_id), "name": "Nightly", "steps": "build", "enabled": "on"},
        follow_redirects=False,
    )
    assert created.status_code == 303
    job = sql.execute("select id, environment_id from jobs").fetchone()
    assert job["environment_id"] == prod_id

    # Moving it in its settings keeps the job, and a name already taken there is refused.
    moved = browser.post(
        f"/jobs/{job['id']}",
        data={"environment_id": str(ci_id), "name": "Nightly", "steps": "build", "enabled": "on"},
        follow_redirects=False,
    )
    assert moved.status_code == 303
    assert sql.execute("select environment_id from jobs").fetchone()["environment_id"] == ci_id
    assert sql.execute("select count(*) as n from audit_log where action = 'job.update'").fetchone()["n"] == 1
    browser.post("/main/prod/jobs", data={"name": "Nightly", "steps": "build"})
    other = sql.execute("select id from jobs where environment_id = %s", (prod_id,)).fetchone()["id"]
    clash = browser.post(
        f"/jobs/{other}", data={"environment_id": str(ci_id), "name": "Nightly", "steps": "build"}
    )
    assert clash.status_code == 422 and "already has a job with that name" in clash.text


def test_merge_and_ci_jobs_are_marked_and_have_no_schedule_tab(admin, sql, keys):
    browser, _ = admin
    make_env(sql, keys, slug="ci")
    for name, flags in (
        ("Checks", "on_pull_request"),
        ("Release", "on_merges_and_releases"),
        ("Nightly", ""),
    ):
        data = {"name": name, "steps": "build", "enabled": "on", **({flags: "on"} if flags else {})}
        browser.post("/main/ci/jobs", data=data)
    ids = {r["name"]: r["id"] for r in sql.execute("select id, name from jobs").fetchall()}

    assert "</i>CI</span>" in browser.get(f"/jobs/{ids['Checks']}").text
    assert "</i>Merge</span>" in browser.get(f"/jobs/{ids['Release']}").text
    jobs_page = browser.get("/jobs").text
    # With no schedule, a job with triggers runs on them, and any other only when someone starts it.
    assert (
        jobs_page.count("On Trigger") == 2 and jobs_page.count("Manually") == 1 and "By hand" not in jobs_page
    )
    assert "</i>CI</span>" in jobs_page and "</i>Merge</span>" in jobs_page
    nightly = browser.get(f"/jobs/{ids['Nightly']}").text
    assert "</i>CI</span>" not in nightly and "</i>Merge</span>" not in nightly

    assert "/settings/schedule" not in browser.get(f"/jobs/{ids['Checks']}/settings").text
    assert "/settings/schedule" not in browser.get(f"/jobs/{ids['Release']}/settings").text
    assert "/settings/schedule" in browser.get(f"/jobs/{ids['Nightly']}/settings").text
    # Nor can one be given a schedule another way.
    added = browser.post(
        f"/jobs/{ids['Checks']}/schedules", data={"every": "daily", "at": "06:00", "timezone": "UTC"}
    )
    assert added.status_code == 422 and "starts from git" in added.text


def test_a_ci_job_goes_only_where_pull_requests_merge(admin, sql, keys):
    browser, _ = admin
    dev_id = make_env(sql, keys, slug="dev")
    prod_id = make_env(sql, keys, slug="prod", ref_kind="release", ref_name=None)
    data = {"name": "CI", "steps": "build", "enabled": "on", "on_pull_request": "on"}

    # Asked for by its address, the form is a scheduled job's.
    form = browser.get("/main/prod/jobs/new?type=ci").text
    assert '<input type="hidden" name="job_type" value="scheduled">' in form
    assert 'name="on_pull_request"' not in form
    refused = browser.post("/main/prod/jobs", data=data)
    assert refused.status_code == 422 and "needs an environment that follows a branch" in refused.text

    # One in an environment that follows a branch can't move there.
    browser.post("/main/dev/jobs", data=data)
    job_id = sql.execute("select id from jobs").fetchone()["id"]
    assert browser.post(f"/jobs/{job_id}", data={**data, "environment_id": str(prod_id)}).status_code == 422

    # One that's there from before can be changed, and moved where it belongs.
    old = make_job(sql, prod_id, name="Old CI", on_pull_request=True)
    changed = {**data, "name": "Old CI", "steps": "test"}
    assert browser.post(f"/jobs/{old}", data=changed, follow_redirects=False).status_code == 303
    moved = browser.post(
        f"/jobs/{old}", data={**changed, "environment_id": str(dev_id)}, follow_redirects=False
    )
    assert moved.status_code == 303
    assert sql.execute("select environment_id from jobs where id = %s", (old,)).fetchone() == {
        "environment_id": dev_id
    }


def test_each_type_starts_with_the_environments_flights():
    def start(kind, **env):
        values = job_types.starting_values(kind, {"id": 1, "ref_kind": "branch", **env})
        return values["steps"], values["landed_only"]

    both = {"target_database": "analytics", "raw_database": "raw", "flight_database_key": "TARGET_DATABASE"}
    changed = "build --select state:modified+"
    assert start("scheduled", **both) == (["run flights", "build"], True)
    assert start("ci", **both) == (["run flights --changed", changed], False)
    assert start("merge", **both) == (["deploy flights", "run flights --changed", changed], False)
    assert start("scheduled", target_database="analytics") == (["build"], False)
    assert start("scheduled", raw_database="raw") == (["run flights"], False)


def test_type_cards_keep_the_environment_chosen_on_the_form(admin, sql, keys):
    browser, _ = admin
    make_env(sql, keys, slug="ci")
    make_env(sql, keys, slug="prod")
    # The cards link to the form for the environment it shows.
    assert 'href="/prod/jobs/new?type=ci"' in browser.get("/prod/jobs/new").text


def test_a_merge_job_is_named_and_badged_for_what_its_environment_follows(admin, sql, keys):
    browser, _ = admin
    make_env(sql, keys, slug="ci")
    sql.execute("update environments set ref_kind = 'release', ref_name = null where slug = 'ci'")
    page = browser.get("/main/ci/jobs/new?type=merge").text
    assert 'value="Release Job"' in page and "</i>Release</span>" in page
    assert '<i class="fa-solid fa-tag"' in page
    # Each environment's option says which of Merge and Release it gets, for the page to hide the other card.
    assert 'data-git-kind="release"' in page
    browser.post("/main/ci/jobs", data={"name": "R", "steps": "build", "on_merges_and_releases": "on"})
    jid = sql.execute("select id from jobs").fetchone()["id"]
    assert "</i>Release</span>" in browser.get(f"/jobs/{jid}").text
    sql.execute("update environments set ref_kind = 'branch', ref_name = 'main' where slug = 'ci'")
    assert "</i>Merge</span>" in browser.get(f"/jobs/{jid}").text


def test_a_ci_jobs_runs_are_grouped_under_their_pull_requests(admin, sql, keys):
    browser, _ = admin
    env_id = make_env(sql, keys, slug="ci")
    job = make_job(sql, env_id, name="PR build", on_pull_request=True)
    sql.execute(
        "insert into pull_requests (project_id, number, title, url, head_sha, state)"
        " select project_id, n, 'Pull ' || n, 'https://github.com/o/r/pull/' || n, 'abc', 'open'"
        " from environments, (values (7), (8)) as v(n) where id = %s",
        (env_id,),
    )
    first, second, third = (
        runs.enqueue(
            sql,
            environment_id=env_id,
            job_id=job,
            steps=[steps.parse("build")],
            trigger="ci",
            pr_number=n,
            pr_sha="abc",
        )
        for n in (7, 8, 7)
    )
    page = browser.get(f"/jobs/{job}").text
    # The pull request with the newest run comes first, with its runs under it, linked to GitHub.
    assert page.index('href="https://github.com/o/r/pull/7"') < page.index(
        'href="https://github.com/o/r/pull/8"'
    )
    assert page.index(f"/runs/{third}") < page.index(f"/runs/{first}") < page.index("pull/8")
    assert page.index("pull/8") < page.index(f"/runs/{second}")
    assert "Pull 7" in page and page.count('class="pr-group"') == 2


def test_other_jobs_runs_are_not_grouped(admin, sql, keys):
    browser, _ = admin
    env_id = make_env(sql, keys)
    job = make_job(sql, env_id)
    runs.enqueue(sql, environment_id=env_id, job_id=job, steps=[steps.parse("build")], trigger="manual")
    page = browser.get(f"/jobs/{job}").text
    assert "pr-group" not in page
