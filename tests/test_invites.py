import re
from dataclasses import replace

import pytest

from duckbuild import invites, sealing
from duckbuild.alerts import SendResult

LINK = re.compile(r"http://testserver/invite/[\w-]+")


class FakeSender:
    def __init__(self, *results: SendResult):
        self.results = list(results)
        self.calls = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        return self.results.pop(0) if self.results else SendResult("sent", provider_id="email_1")


@pytest.fixture
def resend(sql, keys, settings, admin):
    """Resend set up, and the worker's settings."""
    secret = sql.execute(
        "insert into secrets (purpose, sealed, hint) values ('resend_api_key', %s, '') returning id",
        (sealing.seal(keys.public, "re_test"),),
    ).fetchone()["id"]
    sql.execute(
        "update instance set resend_secret_id = %s, sender_address = 'duck@example.com', name = 'Acme'",
        (secret,),
    )
    return replace(settings, secrets_private_key=keys.private)


def invite(browser, email="grace@example.com"):
    return browser.post("/admin/users/invite", data={"email": email, "role": "operator"}).text


def test_an_invite_is_emailed_once(app, admin, sql, resend):
    browser, _ = admin
    assert "Send Invite" in browser.get("/admin/users").text
    link = LINK.search(invite(browser)).group(0)

    sender = FakeSender()
    assert invites.deliver_pending(sql, resend, send=sender) == 1
    call = sender.calls[0]
    assert call["to"] == "grace@example.com" and call["subject"] == "Join Acme"
    assert "Ada invited you to join Acme as an Operator." in call["text"]
    assert link in call["text"] and link in call["html"]
    assert app.browser().get(link).status_code == 200
    assert sql.execute("select email_status::text as s, sealed_token from invites").fetchone() == {
        "s": "sent",
        "sealed_token": None,
    }
    assert invites.deliver_pending(sql, resend, send=sender) == 0
    assert "delivery-sent" in browser.get("/admin/users").text


def test_without_resend_the_link_is_only_copied(admin, sql, settings):
    browser, _ = admin
    assert "Create Invite" in browser.get("/admin/users").text
    assert LINK.search(invite(browser))
    assert invites.deliver_pending(sql, settings, send=FakeSender()) == 0
    assert "Not Emailed" in browser.get("/admin/users").text


def test_a_failed_send_is_retried_then_given_up_on(admin, sql, resend):
    browser, _ = admin
    invite(browser)
    invites.deliver_pending(sql, resend, send=FakeSender(SendResult("retry", "slow down")))
    assert "slow down" in browser.get("/admin/users").text
    assert invites.deliver_pending(sql, resend, send=FakeSender()) == 0  # Backing off.
    sql.execute("update invites set email_next_attempt_at = now(), created_at = now() - interval '25 hours'")
    sender = FakeSender()
    invites.deliver_pending(sql, resend, send=sender)
    assert sender.calls == []
    assert sql.execute("select email_status::text as s, sealed_token from invites").fetchone() == {
        "s": "failed",
        "sealed_token": None,
    }


def test_a_revoked_invite_is_not_emailed(admin, sql, resend):
    browser, _ = admin
    page = invite(browser)
    browser.post(re.search(r'action="(/admin/invites/\w+/revoke)"', page).group(1))
    assert invites.deliver_pending(sql, resend, send=FakeSender()) == 0
