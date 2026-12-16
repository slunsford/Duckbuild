import json
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from duckbuild import alerts, mail, runs, sealing
from duckbuild.alerts import SendResult
from tests.test_worker import make_env, make_job, set_behaviour

RESEND_KEY = "re_test_key_abcdefgh"


def deliveries(sql):
    return sql.execute(
        "select d.email, d.status::text as status, d.attempts, d.last_error, a.kind, a.subject, a.body, a.html"
        " from alert_deliveries d join alerts a on a.id = d.alert_id order by d.id"
    ).fetchall()


def sample(sql):
    return alerts.test_message(sql, "https://duckbuild.example.com")


def run_job(worker, sql, job):
    run_id = runs.enqueue_job(sql, job, "manual")
    worker.run_once()
    return run_id


@pytest.fixture
def job(sql, keys):
    env = make_env(sql, keys)
    job = make_job(sql, env)
    sql.execute(
        "insert into alert_recipients (environment_id, email) values (%s, 'team@example.com'), (%s, 'Ops@Example.com')",
        (env, env),
    )
    sql.execute("insert into alert_recipients (job_id, email) values (%s, 'ops@example.com')", (job,))
    return job


# The state-change rule


def test_alerts_on_new_failure_and_recovery_only(worker, sql, repo, job):
    run_job(worker, sql, job)
    assert deliveries(sql) == []  # Succeeding while healthy sends nothing.

    set_behaviour(repo, exit=1)
    first_failure = run_job(worker, sql, job)
    sent = deliveries(sql)
    # Job and environment recipients, without duplicates.
    assert sorted(d["email"] for d in sent) == ["ops@example.com", "team@example.com"]
    assert sent[0]["kind"] == "failure"
    assert sent[0]["subject"] == "[Duckbuild] Failed: Nightly in Main › Prod"
    assert f"/main/runs/{first_failure}" in sent[0]["body"] and "model.analytics.orders: error" in sent[0]["body"]
    # Text and HTML say the same things: the failed step, the failing node, a link to the run.
    assert "Step: 1 of 1: dbt build" in sent[0]["body"]
    html = sent[0]["html"]
    assert ">Failed</span>" in html and "Nightly in Main › Prod failed" in html
    assert "1 of 1: dbt build" in html and "model.analytics.orders" in html
    assert f'href="http://testserver/main/runs/{first_failure}"' in html and ">View Run</a>" in html

    run_job(worker, sql, job)
    assert len(deliveries(sql)) == 2  # Still failing: no more email.

    set_behaviour(repo, exit=0)
    recovered = run_job(worker, sql, job)
    recovery = [d for d in deliveries(sql) if d["kind"] == "recovery"]
    assert len(recovery) == 2
    assert f"Run #{recovered} succeeded" in recovery[0]["body"]
    assert f"first success since run #{first_failure} failed" in recovery[0]["body"]
    assert ">Recovered</span>" in recovery[0]["html"]


def test_project_recipients_hear_about_every_environment(worker, sql, repo, job):
    project = sql.execute("select id from projects").fetchone()["id"]
    sql.execute(
        "insert into alert_recipients (project_id, email) values (%s, 'lead@example.com'), (%s, 'TEAM@example.com')",
        (project, project),
    )
    set_behaviour(repo, exit=1)
    run_job(worker, sql, job)
    # The job's, its environment's and its project's, without duplicates.
    assert sorted(d["email"] for d in deliveries(sql)) == [
        "lead@example.com",
        "ops@example.com",
        "team@example.com",
    ]
    # Another project's recipients hear nothing.
    other = sql.execute(
        "insert into projects (slug, name, repo_url) values ('other', 'Other', 'https://example.com/x.git') returning id"
    ).fetchone()["id"]
    sql.execute("insert into alert_recipients (project_id, email) values (%s, 'else@example.com')", (other,))
    assert "else@example.com" not in alerts.recipients(
        sql,
        environment_id=sql.execute("select environment_id from jobs where id = %s", (job,)).fetchone()[
            "environment_id"
        ],
    )


def test_project_recipients_are_edited_on_the_project_page_and_a_jobs_alerts_tab(app, admin, sql):
    from tests.test_runs_web import make_viewer
    from tests.test_schedules import make_scheduled_job

    browser, _ = admin
    job, _ = make_scheduled_job(browser, sql)
    project = sql.execute("select id from projects where slug = 'main'").fetchone()["id"]

    added = browser.post(
        "/admin/projects/main/recipients", data={"email": "Lead@Example.com"}, follow_redirects=False
    )
    assert added.headers["location"] == "/admin/projects/main#project-alerts"
    bad = browser.post("/admin/projects/main/recipients", data={"email": "nope"}, follow_redirects=False)
    assert "recipient_error=invalid" in bad.headers["location"]
    page = browser.get("/admin/projects/main").text
    assert "lead@example.com" in page and 'action="/admin/projects/main/recipients"' in page
    assert sql.execute(
        "select action, target_type, target_id from audit_log order by id desc limit 1"
    ).fetchone() == {"action": "alert_recipient.add", "target_type": "project", "target_id": "main"}

    # Shown wherever the alerts go: listed once on a job's alerts tab, beside the job's and the environment's own.
    assert browser.get(f"/jobs/{job}/settings/alerts").text.count("lead@example.com") == 1
    assert 'href="/admin/projects/main#project-alerts"' in browser.get("/main/prod/settings/alerts").text

    # Operators can't open the project's page, so they edit them on a job's alerts tab.
    operator = make_viewer(app, browser, "operator")
    assert operator.get("/admin/projects/main").status_code == 403
    assert (
        operator.post("/admin/projects/main/recipients", data={"email": "x@example.com"}).status_code == 403
    )
    tab = operator.get(f"/jobs/{job}/settings/alerts").text
    assert 'id="project-alerts"' in tab and f'action="/recipients/project/{project}"' in tab
    back = f"/jobs/{job}/settings/alerts"
    moved = operator.post(
        f"/recipients/project/{project}",
        data={"email": "ops@example.com", "back": back},
        follow_redirects=False,
    )
    assert moved.headers["location"] == f"{back}#project-alerts"
    assert (
        make_viewer(app, browser)
        .post(f"/recipients/project/{project}", data={"email": "v@example.com"})
        .status_code
        == 403
    )

    rows = sql.execute(
        "select id, email from alert_recipients where project_id = %s order by email", (project,)
    ).fetchall()
    assert [r["email"] for r in rows] == ["lead@example.com", "ops@example.com"]
    removed = browser.post(f"/recipients/{rows[0]['id']}/delete", follow_redirects=False)
    assert removed.headers["location"] == "/admin/projects/main#project-alerts"
    assert (
        sql.execute(
            "select count(*) as n from alert_recipients where project_id = %s", (project,)
        ).fetchone()["n"]
        == 1
    )


def test_errors_alert_but_cancellations_do_not(worker, sql, keys, job):
    sql.execute("update environments set dbt_version = '9.9.9'")
    run_job(worker, sql, job)
    [first, _] = deliveries(sql)
    assert first["kind"] == "failure" and "Couldn't install dbt 9.9.9" in first["body"]

    other = make_job(sql, make_env(sql, keys, slug="staging"), name="Other")
    run_id = runs.enqueue_job(sql, other, "manual")
    runs.request_cancel(sql, run_id)
    assert alerts.on_run_finished(sql, run_id, "http://x") is None


def test_a_blocked_run_alerts_and_says_what_it_needs(worker, sql, job):
    from duckbuild.worker.errors import Blocked

    def prepare(*args):
        raise Blocked("The MotherDuck account has no database or share named ingest (attached as ingest).")

    worker.prepare_account = prepare
    worker.read_account = lambda token, work_dir, username=None: {"databases": [], "shares": []}
    run_job(worker, sql, job)
    sent = deliveries(sql)[0]
    assert sent["subject"] == "[Duckbuild] Blocked: Nightly in Main › Prod"
    assert "didn't start dbt" in sent["body"] and "named ingest" in sent["body"]


def test_no_recipients_still_tracks_state(worker, sql, keys, repo):
    set_behaviour(repo, exit=1)
    job_id = make_job(sql, make_env(sql, keys))
    run_job(worker, sql, job_id)
    assert deliveries(sql) == []
    assert sql.execute("select alert_state::text as s from jobs").fetchone()["s"] == "failing"


# Delivery


class FakeSender:
    def __init__(self, *results: SendResult):
        self.results = list(results)
        self.calls = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        return self.results.pop(0) if self.results else SendResult("sent", provider_id="email_1")


@pytest.fixture
def configured(sql, keys, settings):
    secret = sql.execute(
        "insert into secrets (purpose, sealed, hint) values ('resend_api_key', %s, '') returning id",
        (sealing.seal(keys.public, RESEND_KEY),),
    ).fetchone()["id"]
    sql.execute(
        "update instance set resend_secret_id = %s, sender_address = 'alerts@example.com', name = 'Acme \"Data\"'",
        (secret,),
    )
    return replace(settings, secrets_private_key=keys.private)


def test_delivery_sends_one_email_per_address(sql, configured):
    alerts.create_alert(sql, sample(sql), to=["a@example.com", "A@example.com ", "b@example.com"])
    sender = FakeSender()
    assert alerts.deliver_pending(sql, configured, send=sender) == 2
    assert [c["to"] for c in sender.calls] == ["a@example.com", "b@example.com"]
    call = sender.calls[0]
    assert call["api_key"] == RESEND_KEY and call["sender"] == "\"Acme 'Data'\" <alerts@example.com>"
    assert call["idempotency_key"].startswith("duckbuild-alert-delivery-")
    assert "Nightly in Analytics › Production failed" in call["text"] and call["html"].startswith(
        "<!doctype html>"
    )
    assert {d["status"] for d in deliveries(sql)} == {"sent"}
    assert alerts.deliver_pending(sql, configured, send=sender) == 0


def test_bad_addresses_are_dropped_without_stopping_the_rest(sql, configured):
    alerts.create_alert(sql, sample(sql), to=["not-an-address", "rejected@example.com", "ok@example.com"])
    sender = FakeSender(SendResult("dropped", "Invalid `to` field."))
    alerts.deliver_pending(sql, configured, send=sender)
    assert [(d["email"], d["status"]) for d in deliveries(sql)] == [
        ("not-an-address", "dropped"),
        ("rejected@example.com", "dropped"),
        ("ok@example.com", "sent"),
    ]
    assert len(sender.calls) == 2  # The invalid address never reached Resend.


def test_transient_failures_retry_with_backoff(sql, configured):
    alerts.create_alert(sql, sample(sql), to=["a@example.com"])
    alerts.deliver_pending(
        sql, configured, send=FakeSender(SendResult("retry", "rate_limit_exceeded (429): slow down"))
    )
    row = sql.execute(
        "select status::text as s, attempts, next_attempt_at > now() + interval '50 seconds' as later, last_error from alert_deliveries"
    ).fetchone()
    assert row == {
        "s": "pending",
        "attempts": 1,
        "later": True,
        "last_error": "rate_limit_exceeded (429): slow down",
    }
    # Not due yet.
    assert alerts.deliver_pending(sql, configured, send=FakeSender()) == 0
    sql.execute("update alert_deliveries set next_attempt_at = now()")
    alerts.deliver_pending(sql, configured, send=FakeSender())
    assert deliveries(sql)[0]["status"] == "sent"


def test_missing_setup_waits_and_stale_alerts_expire(sql, settings, keys):
    alerts.create_alert(sql, sample(sql), to=["a@example.com"])
    alerts.deliver_pending(sql, replace(settings, secrets_private_key=keys.private), send=FakeSender())
    assert "add an API key under Settings → Email" in deliveries(sql)[0]["last_error"]

    sql.execute("update alerts set created_at = now() - interval '25 hours'")
    sql.execute("update alert_deliveries set next_attempt_at = now()")
    alerts.deliver_pending(sql, settings, send=FakeSender())
    assert deliveries(sql)[0]["status"] == "failed"


def test_classify():
    assert (
        alerts.classify(400, {"name": "validation_error", "message": "Invalid `to` field."}).outcome
        == "dropped"
    )
    assert (
        alerts.classify(
            403, {"name": "validation_error", "message": "The example.com domain is not verified."}
        ).outcome
        == "retry"
    )
    assert (
        alerts.classify(429, {"name": "rate_limit_exceeded", "message": "Too many requests"}).outcome
        == "retry"
    )
    assert alerts.classify(500, {}).detail == "error (500): HTTP 500"


def test_resend_http_client(monkeypatch):
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append((dict(self.headers), body))
            if body["to"] == ["bad@example.com"]:
                self.send_response(400)
                payload = {"statusCode": 400, "name": "validation_error", "message": "Invalid `to` field."}
            else:
                self.send_response(200)
                payload = {"id": "49a3999c"}
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

        def log_message(self, format, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(alerts, "RESEND_URL", f"http://127.0.0.1:{server.server_port}/emails")
    try:
        common = {"api_key": RESEND_KEY, "sender": "A <a@example.com>", "subject": "S", "text": "T"}
        ok = alerts.resend_send(to="ok@example.com", idempotency_key="k1", **common)
        bad = alerts.resend_send(to="bad@example.com", idempotency_key="k2", **common)
    finally:
        server.shutdown()
    assert ok == SendResult("sent", provider_id="49a3999c")
    assert bad.outcome == "dropped"
    headers, body = received[0]
    assert headers["Authorization"] == f"Bearer {RESEND_KEY}" and headers["Idempotency-Key"] == "k1"
    assert body == {"from": "A <a@example.com>", "to": ["ok@example.com"], "subject": "S", "text": "T"}


# Settings and recipients in the UI


def test_recipient_fields_suggest_members_not_listed_yet(app, admin, sql):
    browser, _ = admin
    sql.execute(
        "insert into users (email, display_name, role, webauthn_id, disabled_at) values"
        " ('grace@example.com', 'Grace', 'viewer', 'g', null), ('gone@example.com', 'Gone', 'viewer', 'x', now())"
    )
    browser.post("/admin/projects/main/recipients", data={"email": "ada@example.com"})
    page = browser.get("/admin/projects/main").text
    assert '<option value="grace@example.com" label="Grace">' in page
    assert '<option value="ada@example.com"' not in page
    assert "gone@example.com" not in page


def test_email_settings_and_recipients(app, admin, sql, keys):
    from tests.test_environments import ENV
    from tests.test_runs_web import make_viewer

    browser, _ = admin
    browser.post("/admin/email/key", data={"api_key": RESEND_KEY})
    row = sql.execute(
        "select s.sealed, s.hint from instance i join secrets s on s.id = i.resend_secret_id"
    ).fetchone()
    assert sealing.open_sealed(keys.private, bytes(row["sealed"])) == RESEND_KEY and row["hint"] == "efgh"
    page = browser.get("/admin/email").text
    assert "efgh" in page and RESEND_KEY not in page

    browser.post("/admin/email/test")
    assert [(d["email"], d["kind"]) for d in deliveries(sql)] == [("ada@example.com", "test")]

    browser.post("/projects/main/environments", data=ENV)
    browser.post("/main/prod/recipients", data={"email": "Team@Example.com"})
    browser.post("/main/prod/recipients", data={"email": "team@example.com"})
    bad = browser.post("/main/prod/recipients", data={"email": "nope"}, follow_redirects=False)
    assert "recipient_error=invalid" in bad.headers["location"]
    assert [r["email"] for r in sql.execute("select email from alert_recipients")] == ["team@example.com"]
    assert "team@example.com" in browser.get("/main/prod/settings/alerts").text
    browser.post("/main/prod/jobs", data={"name": "Nightly", "steps": ["build"], "enabled": "on"})
    job_id = sql.execute("select id from jobs").fetchone()["id"]
    alerts_tab = browser.get(f"/jobs/{job_id}/settings/alerts").text
    assert alerts_tab.count("team@example.com") == 1 and "Also emailed" not in alerts_tab

    viewer = make_viewer(app, browser)
    assert viewer.post("/main/prod/recipients", data={"email": "x@example.com"}).status_code == 403
    assert viewer.get("/admin/email").status_code == 403

    recipient = sql.execute("select id from alert_recipients").fetchone()["id"]
    browser.post(f"/recipients/{recipient}/delete")
    assert sql.execute("select count(*) as n from alert_recipients").fetchone()["n"] == 0


def test_email_escapes_what_comes_from_a_run():
    message = mail.Message(
        kind="failure",
        instance_name="Acme <Data>",
        accent="#3b6fd8",
        subject="s",
        headline="<b>Nightly</b> failed",
        intro="x",
        link="https://example.com/runs/1",
        link_label="View run",
        error="<script>alert(1)</script>",
        nodes=[mail.Node("model.a", "error", 'Binder Error: "<img src=x>"')],
    )
    text, html = mail.render(message)
    assert "<script>" not in html and "&lt;script&gt;" in html and "<img src=x>" not in html
    assert "Acme &lt;Data&gt;" in html and "<b>Nightly</b>" not in html
    assert "<script>alert(1)</script>" in text  # Plain text needs no escaping.


def test_email_has_a_dark_palette_for_clients_that_read_one():
    message = mail.Message(
        kind="recovery",
        instance_name="Acme",
        accent="#3b6fd8",
        subject="s",
        headline="h",
        intro="x",
        link="https://example.com/runs/1",
        link_label="View run",
    )
    _, html = mail.render(message)
    assert '<meta name="color-scheme" content="light dark">' in html
    assert "@media (prefers-color-scheme: dark)" in html and "[data-ogsc] .text" in html
    dark = mail.TONES["recovery"]
    assert f"background: {dark['dark_bg']} !important; color: {dark['dark_fg']} !important;" in html


def test_button_text_reads_on_any_accent():
    assert mail.on_color("#3b6fd8") == "#ffffff"
    assert mail.on_color("#f5d90a") == "#1d1d1b"


def test_a_key_that_is_set_shows_only_a_rotate_button(app, admin, sql):
    browser, _ = admin
    before = browser.get("/admin/email").text
    assert (
        "Rotate Key" not in before and 'for="api_key">API Key</label>' in before
    )  # Not set: the field is right there.

    browser.post("/admin/email/key", data={"api_key": RESEND_KEY})
    after = browser.get("/admin/email").text
    assert '<details class="rotate">' in after and "Rotate Key" in after and "New API Key" in after
    assert "Replace API Key" not in after and RESEND_KEY not in after

    failed = browser.post("/admin/email/key", data={"api_key": "   "})
    assert (
        '<details class="rotate" open>' in failed.text
    )  # A failed save keeps the field open beside its error.


def test_the_test_email_looks_like_a_real_jobs_failure_alert(sql, job):
    message = alerts.test_message(sql, "https://duckbuild.example.com")
    assert message.kind == "test"
    assert message.subject == "[Duckbuild] Test: Failed: Nightly in Main › Prod"
    assert [f.label for f in message.facts] == ["Run", "Step", "Commit", "Took", "Finished"]
    assert message.nodes and message.error
    text, html = mail.render(message)
    assert "Nothing failed" in text and "model.analytics.orders" in html
