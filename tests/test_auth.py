import re

from duckbuild import auth
from tests.authenticator import Authenticator
from tests.conftest import ORIGIN


def test_setup_code_is_logged_and_required(app, sql):
    assert app.setup_code
    browser = app.browser()
    assert browser.get("/environments", follow_redirects=False).headers["location"].startswith("/login")
    assert browser.get("/login", follow_redirects=False).headers["location"] == "/setup"

    wrong = browser.post(
        "/setup/options", data={"code": "AAAA-AAAA-AAAA-AAAA", "email": "a@b.co", "display_name": "A"}
    )
    assert wrong.status_code == 403
    assert sql.execute("select setup_done_at from instance").fetchone()["setup_done_at"] is None


def test_setup_creates_the_first_admin_once(app, admin, sql):
    browser, _ = admin
    assert browser.get("/environments").status_code == 200
    user = sql.execute("select email, role::text as role from users").fetchone()
    assert user == {"email": "ada@example.com", "role": "admin"}
    instance = sql.execute("select setup_done_at, setup_code_hash from instance").fetchone()
    assert instance["setup_done_at"] is not None and instance["setup_code_hash"] is None

    # The code can't be used again, and the setup page is gone.
    again = app.browser().post(
        "/setup/options", data={"code": app.setup_code, "email": "eve@example.com", "display_name": "Eve"}
    )
    assert again.status_code == 409
    assert app.browser().get("/setup", follow_redirects=False).status_code == 303


def test_setup_leads_to_a_dashboard_without_a_project(app):
    browser = app.browser()
    response = app.register(
        browser,
        "/setup/options",
        {"code": app.setup_code, "email": "ada@example.com", "display_name": "Ada"},
        Authenticator(ORIGIN),
    )
    page = browser.get(response.json()["redirect"])
    assert page.status_code == 200
    assert "Add a Project" in page.text


def test_sign_in_with_passkey(app, admin, sql):
    browser, authenticator = admin
    browser.post("/logout")
    assert browser.get("/environments", follow_redirects=False).status_code == 303

    response = app.sign_in(browser, authenticator)
    assert response.status_code == 200, response.text
    assert browser.get("/environments").status_code == 200
    assert sql.execute("select sign_count from passkeys").fetchone()["sign_count"] == 1


def test_sign_in_rejects_unknown_passkey_and_replayed_challenge(app, admin):
    stranger = Authenticator(ORIGIN)
    stranger.create({"rp": {"id": "testserver"}, "user": {"id": "AA"}, "challenge": "AA"})
    browser = app.browser()
    assert app.sign_in(browser, stranger).status_code == 400

    _, authenticator = admin
    options = browser.post("/passkeys/login/options").json()
    assertion = authenticator.get(options)
    assert browser.post("/passkeys/login", json=assertion).status_code == 200
    assert browser.post("/passkeys/login", json=assertion).status_code == 400


def test_login_redirect_stays_on_site(app, admin):
    browser, authenticator = admin
    browser.post("/logout")
    options = browser.post("/passkeys/login/options").json()
    response = browser.post("/passkeys/login?next=//evil.example/x", json=authenticator.get(options))
    assert response.json()["redirect"] == "/"


def test_invite_flow_and_roles(app, admin, sql):
    browser, _ = admin
    page = browser.post("/admin/users/invite", data={"email": "Grace@Example.com", "role": "viewer"})
    match = re.search(r'value="(http://testserver/invite/[^"]+)"', page.text)
    assert match, page.text
    link = match.group(1)
    path = link.removeprefix(ORIGIN)

    guest = app.browser()
    assert "grace@example.com" in guest.get(path).text
    response = app.register(guest, f"{path}/options", {"display_name": "Grace"}, Authenticator(ORIGIN))
    assert response.status_code == 200, response.text

    # Viewers see the health of the data going into BI, not environments; only admins create or change them.
    assert guest.get("/environments").status_code == 403
    assert guest.get("/environments/new").status_code == 403
    assert guest.get("/admin/users").status_code == 403
    # The invite works once.
    assert app.browser().get(path).status_code == 404
    assert sql.execute(
        "select role::text as role from users where email = 'grace@example.com'"
    ).fetchone() == {"role": "viewer"}


def test_last_admin_cannot_be_demoted_or_disabled(app, admin, sql):
    browser, _ = admin
    me = sql.execute("select id from users").fetchone()["id"]
    assert browser.post(f"/admin/users/{me}/role", data={"role": "viewer"}).status_code == 422
    assert browser.post(f"/admin/users/{me}/disable").status_code == 422
    assert sql.execute("select role::text as role from users").fetchone()["role"] == "admin"


def test_admins_cannot_change_their_own_role_even_with_another_admin(app, admin, sql):
    browser, _ = admin
    me = sql.execute("select id from users").fetchone()["id"]
    other = sql.execute(
        "insert into users (email, display_name, role, webauthn_id)"
        " values ('bo@example.com', 'Bo', 'admin', '\\x01') returning id"
    ).fetchone()["id"]
    page = browser.get("/admin/users").text
    assert f'action="/admin/users/{me}/role"' not in page
    assert f'action="/admin/users/{other}/role"' in page
    assert browser.post(f"/admin/users/{me}/role", data={"role": "viewer"}).status_code == 422
    assert browser.post(f"/admin/users/{me}/disable").status_code == 422
    assert sql.execute(
        "select role::text as role, disabled_at from users where id = %s", (me,)
    ).fetchone() == {
        "role": "admin",
        "disabled_at": None,
    }
    # Another admin's role still changes.
    assert (
        browser.post(
            f"/admin/users/{other}/role", data={"role": "operator"}, follow_redirects=False
        ).status_code
        == 303
    )


def test_cross_origin_posts_are_refused(app, admin):
    browser, _ = admin
    response = browser.post("/logout", headers={"Origin": "https://evil.example"})
    assert response.status_code == 403
    assert browser.get("/environments").status_code == 200


def test_setup_code_changes_on_restart(sql):
    first = auth.ensure_setup_code(sql)
    second = auth.ensure_setup_code(sql)
    assert first and second
    assert first != second
    assert not auth.check_setup_code(sql, first)
    assert auth.check_setup_code(sql, second.lower().replace("-", " "))


def test_setup_code_command_prints_only_a_new_code(database_url, sql, monkeypatch, capsys):
    import pytest

    from duckbuild import __main__ as cli
    from duckbuild.settings import get_settings

    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setattr("sys.argv", ["duckbuild", "setup-code"])
    get_settings.cache_clear()
    try:
        logged = auth.ensure_setup_code(sql)
        cli.main()
        printed = capsys.readouterr().out
        assert re.fullmatch(r"[A-Z2-9]{4}(-[A-Z2-9]{4}){3}\n", printed)
        assert auth.check_setup_code(sql, printed.strip())
        assert not auth.check_setup_code(sql, logged)  # The code in the log stops working.

        sql.execute("update instance set setup_done_at = now()")
        with pytest.raises(SystemExit, match="Setup is already done"):
            cli.main()
    finally:
        get_settings.cache_clear()
