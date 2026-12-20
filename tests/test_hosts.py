import re
from dataclasses import replace

import pytest

from duckbuild import auth, hosts, sealing
from duckbuild.github import GitHubError
from tests.authenticator import Authenticator
from tests.conftest import ORIGIN
from tests.test_invites import FakeSender

LINK = re.compile(r"http://testserver/recover/[\w-]+")
OLD = "old.example.com"


def move_here(sql, settings) -> int | None:
    """As if the instance had been at OLD, and the web app just started at testserver."""
    sql.execute("update instance set host = %s", (OLD,))
    sql.execute("update passkeys set rp_id = %s", (OLD,))
    return hosts.note_start(sql, settings)


def add_person(app, admin, sql, email="grace@example.com", name="Grace"):
    browser, _ = admin
    link = re.search(
        r"http://testserver/invite/[\w-]+",
        browser.post("/admin/users/invite", data={"email": email, "role": "operator"}).text,
    ).group(0)
    person, authenticator = app.browser(), Authenticator(ORIGIN)
    assert app.register(person, link + "/options", {"display_name": name}, authenticator).status_code == 200
    return person, authenticator


@pytest.fixture
def resend(sql, keys, settings, admin):
    secret = sql.execute(
        "insert into secrets (purpose, sealed, hint) values ('resend_api_key', %s, '') returning id",
        (sealing.seal(keys.public, "re_test"),),
    ).fetchone()["id"]
    sql.execute(
        "update instance set resend_secret_id = %s, sender_address = 'duck@example.com', name = 'Acme'",
        (secret,),
    )
    return replace(settings, secrets_private_key=keys.private)


def test_the_first_start_notes_the_host_and_its_passkeys(app, admin, sql):
    assert sql.execute("select host from instance").fetchone()["host"] == "testserver"
    assert sql.execute("select rp_id from passkeys").fetchall() == [{"rp_id": "testserver"}]
    # Starting again on the same host changes nothing.
    assert hosts.note_start(sql, app.client.app.state.settings) is None
    assert sql.execute("select count(*) as n from host_changes").fetchone()["n"] == 0


def test_a_move_emails_everyone_a_link_to_add_a_passkey_for_the_new_host(app, admin, sql, settings, resend):
    browser, ada_key = admin
    add_person(app, admin, sql)
    assert move_here(sql, settings) is not None
    assert sql.execute("select old_host, new_host from host_changes").fetchone() == {
        "old_host": OLD,
        "new_host": "testserver",
    }

    # Their passkeys were made for the old host, so they no longer sign in.
    stranger = app.browser()
    assert app.sign_in(stranger, ada_key).status_code == 400

    sender = FakeSender()
    assert hosts.deliver_pending(sql, resend, send=sender) == 2
    by_person = {call["to"]: call for call in sender.calls}
    call = by_person["grace@example.com"]
    assert call["subject"] == "Acme has moved to testserver"
    assert f"Passkeys made for {OLD} don't work at testserver." in call["text"]
    link = LINK.search(call["text"]).group(0)
    assert hosts.deliver_pending(sql, resend, send=sender) == 0

    # Settings says what's left, and People who's missing one.
    page = browser.get("/admin/projects").text
    assert f"Moved From {OLD}" in page and "2 people need a passkey for testserver" in page
    assert "Links to add one were emailed" in page
    assert page.count("No Passkey") == 0
    assert browser.get("/admin/users").text.count("No Passkey</span>") == 2

    # The link adds a passkey for this host, and signs Grace in.
    fresh, key = app.browser(), Authenticator(ORIGIN)
    assert app.register(fresh, link.removeprefix(ORIGIN) + "/options", {}, key).status_code == 200
    assert fresh.get("/account").status_code == 200
    assert app.sign_in(app.browser(), key).status_code == 200
    assert "1 person needs a passkey" in browser.get("/admin/projects").text

    # Grace's old passkey is marked, and can go even though it's one of two.
    account = fresh.get("/account/passkeys").text
    assert f"For {OLD}" in account


def test_the_notice_can_be_dismissed(app, admin, sql, settings):
    browser, _ = admin
    change = move_here(sql, settings)
    page = browser.get("/admin/users").text
    assert f"Moved From {OLD}" in page
    # No Resend here, so the admin makes each link.
    assert "Make a link for each" in page
    dismissed = browser.post(
        f"/admin/host-changes/{change}/dismiss",
        headers={"Referer": ORIGIN + "/admin/users"},
        follow_redirects=False,
    )
    assert dismissed.headers["location"] == "/admin/users"
    assert f"Moved From {OLD}" not in browser.get("/admin/users").text


def test_an_admin_makes_a_passkey_link_on_the_people_page(app, admin, sql, settings):
    browser, _ = admin
    add_person(app, admin, sql)
    move_here(sql, settings)
    grace_id = sql.execute("select id from users where email = 'grace@example.com'").fetchone()["id"]
    page = browser.post(f"/admin/users/{grace_id}/passkey-link").text
    assert "Passkey Link Created" in page and "Send this link to Grace" in page
    link = LINK.search(page).group(0)
    fresh, key = app.browser(), Authenticator(ORIGIN)
    assert app.register(fresh, link.removeprefix(ORIGIN) + "/options", {}, key).status_code == 200
    # Once Grace has one, there's no link to make.
    assert browser.post(f"/admin/users/{grace_id}/passkey-link").status_code == 404


def test_use_passkeys_counts_only_passkeys_for_this_host(app, admin, sql, settings):
    move_here(sql, settings)
    links = auth.use_passkeys(sql, ORIGIN, "testserver")
    assert [email for email, _ in links] == ["ada@example.com"]


def test_the_last_passkey_that_works_here_cant_be_removed(app, admin, sql, settings):
    browser, authenticator = admin
    move_here(sql, settings)
    old = sql.execute("select id from passkeys").fetchone()["id"]
    # Ada adds one for this host while still signed in.
    options = browser.post("/account/passkeys/options")
    assert browser.post("/passkeys/register", json=authenticator.create(options.json())).status_code == 200
    new = sql.execute("select id from passkeys where rp_id = 'testserver'").fetchone()["id"]
    assert (
        browser.post(f"/account/passkeys/{new}/delete", follow_redirects=False)
        .headers["location"]
        .endswith("error=last-passkey")
    )
    browser.post(f"/account/passkeys/{old}/delete")
    assert sql.execute("select id from passkeys").fetchall() == [{"id": new}]


class FakeApp:
    def __init__(self, error: Exception | None = None, url: str = f"https://{OLD}/webhooks/github"):
        self.error = error
        self.url = url
        self.urls = []

    def hook_config(self):
        return {"url": self.url}

    def set_hook_url(self, url):
        if self.error:
            raise self.error
        self.urls.append(url)


def test_the_worker_points_the_github_apps_webhook_at_the_new_host(app, admin, sql, settings):
    sql.execute("update instance set github_app_id = '1'")
    move_here(sql, settings)
    github = FakeApp()
    hosts.point_github_hook(sql, settings, github)
    assert github.urls == [f"{ORIGIN}/webhooks/github"]
    assert sql.execute("select github_status from host_changes").fetchone()["github_status"] == "done"
    hosts.point_github_hook(sql, settings, github)
    assert len(github.urls) == 1


def test_a_webhook_that_goes_to_another_instance_is_left_alone(app, admin, sql, settings):
    browser, _ = admin
    sql.execute("update instance set github_app_id = '1'")
    move_here(sql, settings)
    github = FakeApp(url="https://other.example.com/webhooks/github")
    hosts.point_github_hook(sql, settings, github)
    assert github.urls == []
    page = browser.get("/admin/projects").text
    assert "couldn't be pointed here: it sends events to other.example.com" in page


def test_a_failed_webhook_update_is_shown(app, admin, sql, settings):
    browser, _ = admin
    sql.execute("update instance set github_app_id = '1'")
    move_here(sql, settings)
    hosts.point_github_hook(sql, settings, FakeApp(GitHubError("GitHub answered 401.")))
    page = browser.get("/admin/projects").text
    assert "couldn't be pointed here: GitHub answered 401." in page


def test_under_single_sign_on_the_notice_waits_for_a_sign_in_on_the_new_host(app, admin, sql, settings):
    browser, _ = admin
    sql.execute("update instance set sign_in_method = 'oidc'")
    move_here(sql, settings)
    page = browser.get("/admin/projects").text
    assert f"{ORIGIN}/auth/oidc/callback" in page
    # Nobody needs a passkey link: people sign in at the provider.
    assert "need a passkey" not in page
    assert sql.execute("select count(*) as n from passkey_recoveries").fetchone()["n"] == 0
    hosts.oidc_signed_in(sql, "testserver")
    assert f"Moved From {OLD}" not in browser.get("/admin/projects").text


def test_caddy_answers_only_at_hosts_the_instance_moved_from(app, admin, sql, settings):
    move_here(sql, settings)
    client = app.client
    assert client.get("/internal/old-host", follow_redirects=False, params={"domain": OLD}).status_code == 200
    assert (
        client.get("/internal/old-host", follow_redirects=False, params={"domain": OLD.upper()}).status_code
        == 200
    )
    assert (
        client.get("/internal/old-host", follow_redirects=False, params={"domain": "testserver"}).status_code
        == 404
    )
    assert (
        client.get(
            "/internal/old-host", follow_redirects=False, params={"domain": "evil.example.com"}
        ).status_code
        == 404
    )
