import base64
import hashlib
import hmac
import json
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from duck_wrangler import ci, github, runs, sealing
from duck_wrangler.worker import git as worker_git
from duck_wrangler.worker.motherduck import CREATED
from tests.conftest import git
from tests.test_worker import log_text, make_env, make_job, run_row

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
        "update instance set repo_url = %s, github_app_id = '12345', github_key_secret_id = %s,"
        " github_webhook_secret_id = %s",
        (url, key_secret, hook_secret),
    )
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
    assert (
        check["name"] == "Duck Wrangler: PR build" and check["head_sha"] == sha and check["status"] == "queued"
    )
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
    cleanup = sql.execute("select * from runs where kind = 'cleanup'").fetchone()
    assert cleanup["environment_id"] == env_id and cleanup["pr_number"] == 7
    assert (cleanup["database_override"], cleanup["schema_override"]) == ("analytics_ci_pr_7", None)
    assert (
        sql.execute("select count(*) as n from run_steps where run_id = %s", (cleanup["id"],)).fetchone()["n"]
        == 0
    )

    assert worker.run_once()
    assert run_row(sql, cleanup["id"])["status"] == "success"
    assert dropped == [("md_service_token_9f8e7d6c", "analytics_ci_pr_7")]
    assert "Dropped database analytics_ci_pr_7" in log_text(sql, cleanup["id"])
    assert sql.execute("select count(*) as n from pull_request_databases").fetchone()["n"] == 0
    assert sql.execute("select state from pull_requests").fetchone()["state"] == "closed"


def test_cleanup_never_drops_a_database_duck_wrangler_did_not_make(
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
    cleanup = sql.execute("select id from runs where kind = 'cleanup'").fetchone()
    assert run_row(sql, cleanup["id"])["status"] == "success"
    assert "Left analytics_ci_pr_7 alone" in log_text(sql, cleanup["id"])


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
    cleanup = sql.execute("select * from runs where kind = 'cleanup'").fetchone()
    assert cleanup["environment_id"] == env_id
    assert (cleanup["schema_override"], cleanup["database_override"]) == ("ci_pr_7", None)

    assert worker.run_once()
    assert run_row(sql, cleanup["id"])["status"] == "success"
    assert dropped_in == [("md_service_token_9f8e7d6c", "analytics_ci", 7)]
    log = log_text(sql, cleanup["id"])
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
        "insert into pull_requests (number, title, url, head_sha, state) values (7, 't', 'u', 'x', 'closed')"
    )
    sql.execute("insert into runs (environment_id, trigger, status) values (%s, 'ci', 'running')", (env_id,))
    runs.enqueue(sql, environment_id=env_id, steps=[], trigger="ci", kind="cleanup", pr_number=7)
    assert worker.claim(sql) is None


# Settings


def test_connecting_the_app_stores_its_key_sealed(admin, sql, keys, pem):
    browser, _ = admin
    assert browser.get("/admin/github").status_code == 200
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
    assert 'aria-label="Copy webhook secret"' in made.text
    assert secret not in browser.get("/admin/github").text


def test_a_job_can_be_made_a_ci_job(admin, sql, keys):
    browser, _ = admin
    make_env(sql, keys, slug="ci")
    response = browser.post(
        "/environments/ci/jobs",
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


# Merge and release jobs


def push_event(ref: str, after: str = "a" * 40, **extra) -> dict:
    return {"ref": ref, "after": after, "repository": {"full_name": REPO}, **extra}


def release_event(action: str, tag: str = "v2.0.0", **release) -> dict:
    return {"action": action, "release": {"tag_name": tag, **release}, "repository": {"full_name": REPO}}


def follower(sql, keys, slug: str, ref_kind: str, ref_name: str | None = None, **job) -> int:
    env_id = make_env(sql, keys, slug=slug, ref_kind=ref_kind, ref_name=ref_name)
    return make_job(sql, env_id, name=f"{slug} build", on_ref_move=True, **job)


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

    assert runs_of(sql) == [(staging, "git", "queued")]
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
        "insert into runs (environment_id, job_id, trigger, status) values (%s, %s, 'git', 'running')",
        (env_id, job),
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
    assert runs_of(sql) == []


def test_a_forged_push_starts_nothing(app, sql, keys, worker, github_setup):
    follower(sql, keys, "staging", "branch", "main")
    deliver(app, push_event("refs/heads/main"), event="push", secret="wrong")
    worker.process_webhooks()
    assert runs_of(sql) == []


def test_a_job_can_be_set_to_run_when_the_ref_moves(admin, sql, keys):
    browser, _ = admin
    make_env(sql, keys, slug="staging")
    response = browser.post(
        "/environments/staging/jobs",
        data={"name": "Merge", "steps": "build", "enabled": "on", "on_ref_move": "on"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    assert sql.execute("select on_ref_move from jobs").fetchone()["on_ref_move"] is True
    page = browser.get(response.headers["location"])
    assert "the branch main" in page.text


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
    sql.execute("update instance set repo_url = %s", (repo.as_uri(),))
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
    assert 'class="rotate"' in after and "Rotate key" in after
    assert "<code>12345</code>" in after and "Set 20" in after
    assert pem.strip() not in after

    # A key that doesn't parse leaves the form open, so the error and the field are both in view.
    bad = browser.post("/admin/github/app", data={"app_id": "12345", "private_key_pem": "nonsense"})
    assert bad.status_code == 422 and 'class="rotate" open' in bad.text
