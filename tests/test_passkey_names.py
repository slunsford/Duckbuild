import uuid

from duckbuild import passkeys
from tests.authenticator import Authenticator
from tests.conftest import ORIGIN

ONE_PASSWORD = uuid.UUID("bada5566-a7aa-401f-bd96-45619a55120d")


def add_passkey(app, browser, aaguid: uuid.UUID):
    response = app.register(browser, "/account/passkeys/options", {}, Authenticator(ORIGIN, aaguid.bytes))
    assert response.status_code == 200, response.text


def test_providers_by_aaguid():
    assert passkeys.provider(ONE_PASSWORD)["name"] == "1Password"
    assert passkeys.provider(str(ONE_PASSWORD).upper())["icon_light"].startswith("data:image/")
    assert passkeys.provider(uuid.UUID(int=0)) is None
    assert passkeys.provider(None) is None


def test_a_new_passkey_is_named_for_its_provider(app, admin, sql):
    browser, _ = admin
    add_passkey(app, browser, ONE_PASSWORD)
    rows = sql.execute("select label, aaguid from passkeys order by id").fetchall()
    # The admin's first passkey came from an anonymous authenticator (an all-zero AAGUID).
    assert rows == [
        {"label": "Passkey", "aaguid": uuid.UUID(int=0)},
        {"label": "1Password", "aaguid": ONE_PASSWORD},
    ]
    page = browser.get("/account/passkeys").text
    assert "1Password" in page and 'class="passkey-icon"' in page and "fa-key" in page


def test_renaming_a_passkey(app, admin, sql):
    browser, _ = admin
    add_passkey(app, browser, ONE_PASSWORD)
    key_id = sql.execute("select id from passkeys where aaguid = %s", (ONE_PASSWORD,)).fetchone()["id"]

    form = browser.get(f"/account/passkeys?rename={key_id}").text
    assert f'action="/account/passkeys/{key_id}/rename"' in form

    response = browser.post(
        f"/account/passkeys/{key_id}/rename", data={"label": "  Work   laptop "}, follow_redirects=False
    )
    assert response.status_code == 303
    assert (
        sql.execute("select label from passkeys where id = %s", (key_id,)).fetchone()["label"]
        == "Work laptop"
    )
    # Under a name of its own, the provider still shows beneath it.
    page = browser.get("/account/passkeys").text
    assert "Work laptop" in page and '<span class="passkey-provider">1Password</span>' in page

    # A blank name goes back to the provider's.
    browser.post(f"/account/passkeys/{key_id}/rename", data={"label": " "})
    assert (
        sql.execute("select label from passkeys where id = %s", (key_id,)).fetchone()["label"] == "1Password"
    )


def test_someone_elses_passkey_cant_be_renamed(app, admin, sql):
    browser, _ = admin
    other = sql.execute(
        "insert into users (email, display_name, role, webauthn_id) values ('bo@example.com', 'Bo', 'viewer', '\\x01')"
        " returning id"
    ).fetchone()["id"]
    key_id = sql.execute(
        "insert into passkeys (user_id, credential_id, public_key) values (%s, '\\x02', '\\x03') returning id",
        (other,),
    ).fetchone()["id"]
    assert browser.post(f"/account/passkeys/{key_id}/rename", data={"label": "Mine"}).status_code == 404
    assert sql.execute("select label from passkeys where id = %s", (key_id,)).fetchone()["label"] == "Passkey"
