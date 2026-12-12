import json
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from duckbuild import job_webhooks, runs, sealing
from duckbuild.job_webhooks import CallResult
from tests.test_worker import make_env, make_job, set_behaviour

HOOK = "https://api.vercel.com/v1/integrations/deploy/prj_abc123/secretkey"


def add_hook(sql, keys, job, url=HOOK, fires_on="success", name="Deploy reports"):
    """An environment webhook, called by `job` (one job id or several)."""
    jobs = job if isinstance(job, list) else [job]
    env = sql.execute("select environment_id from jobs where id = %s", (jobs[0],)).fetchone()[
        "environment_id"
    ]
    hook = sql.execute(
        "insert into webhooks (environment_id, name, url_sealed, host, hint, fires_on) values (%s, %s, %s, %s, %s, %s)"
        " returning id",
        (env, name, sealing.seal(keys.public, url), job_webhooks.host(url), sealing.hint(url), fires_on),
    ).fetchone()["id"]
    for j in jobs:
        sql.execute("insert into job_webhooks (job_id, webhook_id) values (%s, %s)", (j, hook))
    return hook


def calls(sql):
    return sql.execute(
        "select c.*, c.status::text as status, h.name from webhook_calls c join webhooks h on h.id = c.webhook_id"
        " order by c.id"
    ).fetchall()


def run_job(worker, sql, job):
    run_id = runs.enqueue_job(sql, job, "manual")
    worker.run_once()
    return run_id


class Recorder:
    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        return self.results.pop(0) if self.results else CallResult("sent", 204)


@pytest.fixture
def job(sql, keys):
    return make_job(sql, make_env(sql, keys))


def test_each_finished_run_calls_the_hooks_for_its_outcome(worker, sql, repo, keys, job):
    add_hook(sql, keys, job, name="Deploy reports")
    add_hook(sql, keys, job, url="https://hooks.example.com/fail", fires_on="failure", name="Page someone")
    add_hook(sql, keys, job, url="https://hooks.example.com/any", fires_on="finished", name="Log it")

    first = run_job(worker, sql, job)
    second = run_job(worker, sql, job)
    # Every success calls, not only a change of state: a deploy hook should follow every build.
    assert [(c["name"], c["run_id"]) for c in calls(sql)] == [
        ("Deploy reports", first),
        ("Log it", first),
        ("Deploy reports", second),
        ("Log it", second),
    ]
    body = calls(sql)[0]["payload"]
    assert body["event"] == "run.finished" and body["status"] == "success"
    assert body["run"]["url"].endswith(f"/runs/{first}") and body["run"]["git_sha"]
    assert body["job"]["name"] == "Nightly" and body["environment"]["slug"] == "prod"

    set_behaviour(repo, exit=1)
    failed = run_job(worker, sql, job)
    assert [c["name"] for c in calls(sql) if c["run_id"] == failed] == ["Page someone", "Log it"]
    assert calls(sql)[-1]["payload"]["status"] == "failed"


def test_one_hook_serves_several_jobs(worker, sql, keys, job):
    env = sql.execute("select environment_id from jobs where id = %s", (job,)).fetchone()["environment_id"]
    merge = make_job(sql, env, name="Merge build", on_merges_and_releases=True)
    other = make_job(sql, env, name="Hourly")
    add_hook(sql, keys, [job, merge])

    full_run = run_job(worker, sql, job)
    merge_run = runs.enqueue_job(sql, merge, "git")
    worker.run_once()
    run_job(worker, sql, other)  # Doesn't call it.
    assert [c["run_id"] for c in calls(sql)] == [full_run, merge_run]

    # A job that moves to another environment stops calling this one's webhooks.
    elsewhere = make_env(sql, keys, slug="staging")
    sql.execute("update jobs set environment_id = %s where id = %s", (elsewhere, merge))
    assert (
        sql.execute("select count(*) as n from job_webhooks where job_id = %s", (merge,)).fetchone()["n"] == 0
    )


def test_cancelled_and_pull_request_runs_call_nothing(worker, sql, keys, job):
    add_hook(sql, keys, job, fires_on="finished")
    cancelled = runs.enqueue_job(sql, job, "manual")
    sql.execute("update runs set status = 'cancelled', finished_at = now() where id = %s", (cancelled,))
    assert job_webhooks.on_run_finished(sql, cancelled, "http://x") == 0
    sql.execute(
        "insert into pull_requests (project_id, number, title, url, head_sha, state)"
        " select project_id, 7, 't', 'u', 'x', 'open' from environments"
    )
    pr = runs.enqueue_job(sql, job, "ci")
    sql.execute("update runs set status = 'success', finished_at = now(), pr_number = 7 where id = %s", (pr,))
    assert job_webhooks.on_run_finished(sql, pr, "http://x") == 0
    assert calls(sql) == []


def test_delivery_opens_the_url_and_retries_what_a_retry_can_fix(sql, settings, keys, job):
    configured = replace(settings, secrets_private_key=keys.private)
    add_hook(sql, keys, job)
    run_id = runs.enqueue_job(sql, job, "manual")
    sql.execute("update runs set status = 'success', finished_at = now() where id = %s", (run_id,))
    job_webhooks.on_run_finished(sql, run_id, "https://dw.example.com")

    caller = Recorder(CallResult("retry", 503, "It answered 503."))
    assert job_webhooks.deliver_pending(sql, configured, call=caller) == 1
    assert caller.calls[0]["url"] == HOOK
    assert json.loads(caller.calls[0]["body"])["run"]["id"] == run_id
    pending = calls(sql)[0]
    assert (pending["status"], pending["attempts"], pending["response_status"]) == ("pending", 1, 503)
    assert job_webhooks.deliver_pending(sql, configured, call=caller) == 0  # Backing off.

    sql.execute("update webhook_calls set next_attempt_at = now()")
    job_webhooks.deliver_pending(sql, configured, call=caller)
    sent = calls(sql)[0]
    assert (sent["status"], sent["response_status"], sent["last_error"]) == ("sent", 204, None)
    # Each attempt names the same call, so a receiver can tell a retry from a new run.
    assert caller.calls[0]["call_id"] == caller.calls[1]["call_id"]


def test_a_refusal_fails_and_stale_calls_expire(sql, settings, keys, job):
    configured = replace(settings, secrets_private_key=keys.private)
    add_hook(sql, keys, job, fires_on="finished")
    for _ in range(2):
        run_id = runs.enqueue_job(sql, job, "manual")
        sql.execute("update runs set status = 'success', finished_at = now() where id = %s", (run_id,))
        job_webhooks.on_run_finished(sql, run_id, "http://x")
    sql.execute(
        "update webhook_calls set created_at = now() - interval '25 hours' where id = (select max(id) from webhook_calls)"
    )
    job_webhooks.deliver_pending(sql, configured, call=Recorder(job_webhooks.classify(404)))
    refused, stale = calls(sql)
    assert (refused["status"], refused["response_status"], refused["last_error"]) == (
        "failed",
        404,
        "It answered 404.",
    )
    assert stale["status"] == "failed" and "24 hours" in stale["last_error"]


def test_classify():
    assert job_webhooks.classify(429).outcome == "retry"
    assert job_webhooks.classify(502).outcome == "retry"
    assert job_webhooks.classify(401).outcome == "failed"
    assert job_webhooks.classify(302).outcome == "failed" and "redirect" in job_webhooks.classify(302).detail


def test_check_url():
    assert job_webhooks.check_url(f"  {HOOK} ") == HOOK
    for bad, message in [
        ("", "Paste"),
        ("http://example.com/hook", "https://"),
        ("https:///nohost", "no host"),
        ("https://user:pw@example.com/", "user name"),
        ("https://example.com/a b", "spaces"),
    ]:
        with pytest.raises(job_webhooks.WebhookError, match=message):
            job_webhooks.check_url(bad)


def test_http_call_posts_json_and_reports_redirects(monkeypatch):
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            received.append((dict(self.headers), body))
            if self.path == "/moved":
                self.send_response(301)
                self.send_header("Location", "/elsewhere")
            else:
                self.send_response(201)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        assert job_webhooks.http_call(url=f"{base}/hook", body=b'{"a": 1}', call_id=9) == CallResult(
            "sent", 201
        )
        moved = job_webhooks.http_call(url=f"{base}/moved", body=b"{}", call_id=10)
        assert moved.outcome == "failed" and moved.status == 301
    finally:
        server.shutdown()
    headers, body = received[0]
    assert headers["Content-Type"] == "application/json" and headers["X-Duckbuild-Delivery"] == "9"
    assert body == b'{"a": 1}'
    assert len(received) == 2  # The redirect wasn't followed.


# The Webhooks tab


def test_webhooks_on_the_job_and_environment(app, admin, sql, keys):
    from tests.test_environments import ENV
    from tests.test_runs_web import make_viewer

    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    browser.post("/main/prod/jobs", data={"name": "Nightly", "steps": ["build"], "enabled": "on"})
    browser.post("/main/prod/jobs", data={"name": "Merge build", "steps": ["build"], "enabled": "on"})
    nightly, merge = [r["id"] for r in sql.execute("select id from jobs order by id")]

    def linked():
        return [r["job_id"] for r in sql.execute("select job_id from job_webhooks order by job_id")]

    bad = browser.post(
        f"/jobs/{nightly}/webhooks", data={"name": "Deploy", "url": "http://insecure.example.com/x"}
    )
    assert bad.status_code == 422 and "Use an https:// URL." in bad.text
    assert "insecure.example.com" not in bad.text  # The URL isn't echoed back.

    # Added from a job's tab: it joins the environment, and that job calls it.
    browser.post(
        f"/jobs/{nightly}/webhooks", data={"name": "Deploy reports", "url": HOOK, "fires_on": "success"}
    )
    hook = sql.execute("select * from webhooks").fetchone()
    assert sealing.open_sealed(keys.private, bytes(hook["url_sealed"])) == HOOK
    assert (hook["host"], hook["hint"]) == ("api.vercel.com", "tkey")
    assert linked() == [nightly]

    # Another job in the environment sees it, and ticks it to call it too.
    tab = browser.get(f"/jobs/{merge}/settings/webhooks").text
    assert "Deploy reports" in tab and "api.vercel.com/••••tkey" in tab and "secretkey" not in tab
    browser.post(f"/jobs/{merge}/webhooks/{hook['id']}", data={"use": "on"})
    assert linked() == [nightly, merge]
    browser.post(f"/jobs/{nightly}/webhooks/{hook['id']}", data={})
    assert linked() == [merge]
    assert "Deploy reports" in browser.get(f"/jobs/{merge}/settings/webhooks").text

    duplicate = browser.post(f"/jobs/{merge}/webhooks", data={"name": "deploy REPORTS", "url": HOOK})
    assert duplicate.status_code == 422 and "already has a webhook with that name" in duplicate.text

    # The environment's Webhooks tab lists them with the jobs that call them, and adds them for no job yet.
    env_tab = browser.get("/main/prod/settings/webhooks").text
    assert "Webhooks for Jobs in" in env_tab and "Merge build" in env_tab
    browser.post(
        "/main/prod/webhooks",
        data={"name": "Log it", "url": "https://hooks.example.com/x", "fires_on": "finished"},
    )
    assert sql.execute("select count(*) as n from webhooks").fetchone()["n"] == 2
    assert linked() == [merge]
    actions = {r["action"] for r in sql.execute("select action from audit_log")}
    assert {"webhook.add", "job_webhook.use", "job_webhook.stop"} <= actions

    viewer = make_viewer(app, browser)
    assert viewer.get(f"/jobs/{merge}/settings/webhooks").status_code == 403
    assert viewer.post(f"/webhooks/{hook['id']}/delete").status_code == 403

    removed = browser.post(
        f"/webhooks/{hook['id']}/delete",
        data={"back": f"/jobs/{merge}/settings/webhooks"},
        follow_redirects=False,
    )
    assert removed.headers["location"] == f"/jobs/{merge}/settings/webhooks"
    assert linked() == []


def test_only_a_deployed_environment_has_a_webhooks_tab(app, admin, sql):
    """Only a dbt environment has jobs to call webhooks."""
    from tests.test_environments import ENV
    from tests.test_ingest import FLIGHTS, add_connection
    from tests.test_local import LOCAL, named

    browser, _ = admin
    add_connection(browser)
    browser.post("/projects/main/environments", data=ENV)
    browser.post("/projects/main/environments", data=FLIGHTS)
    browser.post("/projects/main/environments", data=named(sql, LOCAL))
    envs = sql.execute("select slug, kind::text as kind from environments order by id").fetchall()
    assert sorted(e["kind"] for e in envs) == ["deployed", "deployed", "local"]
    for slug, kind in ((e["slug"], e["kind"]) for e in envs):
        alerts = browser.get(f"/main/{slug}/settings/alerts")
        assert alerts.status_code == 200, (slug, alerts.text[:500])
        assert ("/settings/webhooks" in alerts.text) == (kind == "deployed")
        assert browser.get(f"/main/{slug}/settings/webhooks").status_code == (
            200 if kind == "deployed" else 404
        )
