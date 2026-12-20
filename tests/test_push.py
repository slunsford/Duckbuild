"""Push notifications: devices turned on from the Account page, and alerts pushed to them by the worker."""

import json
from dataclasses import replace

import http_ece
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from duckbuild import alerts, mail, push

IPHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 26_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148"
MAC_CHROME = "Mozilla/5.0 (Macintosh; Intel Mac OS X 15_6) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0 Safari/537.36"


class Browser:
    """A browser's side of a push subscription: its key pair and auth secret."""

    def __init__(self, endpoint="https://web.push.apple.com/QGuQyavXutnMH"):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.auth = b"0123456789abcdef"
        self.endpoint = endpoint

    def subscription(self):
        public = self.key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        return {
            "endpoint": self.endpoint,
            "keys": {"p256dh": push.b64url(public), "auth": push.b64url(self.auth)},
        }

    def read(self, body: bytes) -> dict:
        return json.loads(
            http_ece.decrypt(body, private_key=self.key, auth_secret=self.auth, version="aes128gcm")
        )


def turn_on(browser, device: Browser, user_agent=IPHONE):
    browser.get("/account/notifications")  # Makes the instance's key, as opening the page does.
    return browser.post("/account/push", json=device.subscription(), headers={"User-Agent": user_agent})


def failure_message():
    return mail.Message(
        kind="failure",
        instance_name="Duckbuild",
        accent="#2f6f6a",
        subject="[Duckbuild] Failed: Nightly in Production",
        headline="Nightly in Production failed",
        intro="Run #12 failed. It's the first failure since the job last succeeded.",
        link="http://testserver/main/runs/12",
        link_label="View run",
    )


def test_a_device_is_turned_on_from_the_account_page(app, admin, sql, keys):
    browser, _ = admin
    page = browser.get("/account/notifications").text
    assert 'id="notifications"' in page and "Turn On for This Device" in page
    instance = sql.execute("select vapid_public_key, vapid_secret_id from instance").fetchone()
    assert instance["vapid_public_key"] and f'data-push-key="{instance["vapid_public_key"]}"' in page
    sealed = sql.execute(
        "select sealed from secrets where id = %s", (instance["vapid_secret_id"],)
    ).fetchone()
    assert b"PRIVATE KEY" not in bytes(sealed["sealed"]), "the signing key is sealed"
    browser.get("/account/notifications")
    assert sql.execute("select count(*) as n from secrets where purpose = 'vapid'").fetchone()["n"] == 1

    device = Browser()
    response = turn_on(browser, device)
    assert response.status_code == 200, response.text
    row = sql.execute("select * from push_subscriptions").fetchone()
    assert row["label"] == "Home Screen app on iPhone" and row["endpoint"] == device.endpoint
    assert device.endpoint in browser.get("/account/notifications").text

    # The same browser again replaces its subscription rather than adding another.
    turn_on(browser, device, MAC_CHROME)
    assert [r["label"] for r in sql.execute("select label from push_subscriptions")] == ["Chrome on Mac"]

    bad = browser.post("/account/push", json={"endpoint": "http://example.com/x", "keys": {}})
    assert bad.status_code == 422 and "HTTPS" in bad.json()["error"]

    # Someone else's device can't be tested or removed.
    other = sql.execute("select id from push_subscriptions").fetchone()["id"]
    browser.post(f"/account/push/{other}/delete")
    assert sql.execute("select count(*) as n from push_subscriptions").fetchone()["n"] == 0
    assert browser.post(f"/account/push/{other}/test").status_code == 404


def test_the_service_worker_and_manifest_are_served_from_the_root(app):
    sw = app.client.get("/sw.js")
    assert sw.headers["service-worker-allowed"] == "/" and "showNotification" in sw.text
    manifest = app.client.get("/manifest.webmanifest").json()
    assert manifest["display"] == "standalone" and manifest["start_url"] == "/"


def test_an_alert_is_pushed_to_its_recipients_devices_encrypted_and_signed(app, admin, sql, settings, keys):
    browser, _ = admin
    device = Browser()
    turn_on(browser, device)
    alert = alerts.create_alert(sql, failure_message(), to=["ADA@example.com", "someone@example.com"])
    assert sql.execute("select count(*) as n from push_deliveries").fetchone()["n"] == 1

    sent = []

    def send(**request):
        sent.append(request)
        return push.Result("sent")

    worker_settings = replace(settings, secrets_private_key=keys.private)
    assert push.deliver_pending(sql, worker_settings, send) == 1
    (request,) = sent
    assert device.read(request["body"]) == {
        "title": "Nightly in Production failed",
        "body": "Run #12 failed. It's the first failure since the job last succeeded.",
        "url": "http://testserver/main/runs/12",
        "tag": f"alert-{alert}",
    }
    scheme, _, params = request["authorization"].partition(" ")
    fields = dict(p.split("=", 1) for p in params.split(", "))
    assert (
        scheme == "vapid"
        and fields["k"] == sql.execute("select vapid_public_key from instance").fetchone()["vapid_public_key"]
    )
    public = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), push.unb64url(fields["k"]))
    claims = jwt.decode(fields["t"], public, algorithms=["ES256"], audience="https://web.push.apple.com")
    assert claims["sub"] == "http://testserver"
    assert sql.execute("select status::text as s from push_deliveries").fetchone()["s"] == "sent"
    assert push.deliver_pending(sql, worker_settings, send) == 0

    # A test email doesn't push; a test from the Account page pushes to that device only.
    alerts.create_alert(sql, alerts.test_message(sql, "http://testserver"), to=["ada@example.com"])
    assert sql.execute("select count(*) as n from push_deliveries").fetchone()["n"] == 1
    device_id = sql.execute("select id from push_subscriptions").fetchone()["id"]
    assert browser.post(f"/account/push/{device_id}/test", follow_redirects=False).status_code == 303
    push.deliver_pending(sql, worker_settings, send)
    assert device.read(sent[-1]["body"])["title"] == "Notifications are working"


def test_a_device_the_push_service_has_forgotten_is_removed_and_failures_retry(
    app, admin, sql, settings, keys
):
    browser, _ = admin
    turn_on(browser, Browser())
    worker_settings = replace(settings, secrets_private_key=keys.private)

    alerts.create_alert(sql, failure_message(), to=["ada@example.com"])
    push.deliver_pending(sql, worker_settings, lambda **r: push.Result("retry", "HTTP 503"))
    row = sql.execute(
        "select status::text as s, last_error, next_attempt_at > now() as later from push_deliveries"
    ).fetchone()
    assert (row["s"], row["last_error"], row["later"]) == ("pending", "HTTP 503", True)
    assert "Failing" in browser.get("/account/notifications").text

    sql.execute("update push_deliveries set next_attempt_at = now()")
    push.deliver_pending(sql, worker_settings, lambda **r: push.Result("gone", "HTTP 410"))
    assert sql.execute("select count(*) as n from push_subscriptions").fetchone()["n"] == 0
    assert sql.execute("select count(*) as n from push_deliveries").fetchone()["n"] == 0


def test_web_push_send_reads_the_push_services_answers(monkeypatch):
    import io
    import urllib.error
    from email.message import Message

    def answer(code):
        def urlopen(request, timeout):
            raise urllib.error.HTTPError(request.full_url, code, "x", Message(), io.BytesIO(b"nope"))

        return urlopen

    for code, outcome in ((410, "gone"), (404, "gone"), (429, "retry"), (502, "retry"), (400, "dropped")):
        monkeypatch.setattr("urllib.request.urlopen", answer(code))
        result = push.web_push_send(endpoint="https://push.example/x", body=b"", authorization="", topic="t")
        assert result.outcome == outcome, code


def test_device_labels():
    assert push.device_label(IPHONE + " Safari/604.1") == "Safari on iPhone"
    assert push.device_label(MAC_CHROME) == "Chrome on Mac"
    assert push.device_label("") == "This browser"
