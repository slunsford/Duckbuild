"""Single sign-on against a fake OIDC provider that checks what a real one would."""

import base64
import hashlib
import secrets
import time
from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from duckbuild import auth, oidc, sealing
from duckbuild.oidc import OIDCError
from tests.authenticator import Authenticator
from tests.conftest import ORIGIN
from tests.test_photos import jpeg, upload

ISSUER = "https://login.example.com/tenant-1/v2.0"
CLIENT_ID = "app-123"


class Provider:
    """An identity provider: discovery, keys, and a token endpoint that wants a certificate it was given."""

    def __init__(self):
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.trusted: list[str] = []
        self.codes: dict[str, dict] = {}
        self.claims_override: dict = {}
        self.methods = ["private_key_jwt", "client_secret_post"]

    def doc(self) -> dict:
        return {
            "issuer": ISSUER,
            "authorization_endpoint": ISSUER + "/authorize",
            "token_endpoint": ISSUER + "/token",
            "jwks_uri": ISSUER + "/keys",
            "token_endpoint_auth_methods_supported": self.methods,
            "id_token_signing_alg_values_supported": ["RS256"],
        }

    def trust(self, sql) -> None:
        """Upload every certificate the instance has to the app registration."""
        self.trusted = [r["certificate_pem"] for r in sql.execute("select certificate_pem from oidc_keys")]

    def fetch(self, url: str, form: dict | None = None) -> dict:
        if url == ISSUER + "/.well-known/openid-configuration":
            return self.doc()
        if url == ISSUER + "/keys":
            jwk = jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key(), as_dict=True)
            return {"keys": [{**jwk, "kid": "idp-1"}]}
        if url == ISSUER + "/token":
            assert form is not None
            return self.token(form)
        raise AssertionError(url)

    def token(self, form: dict) -> dict:
        assert form["client_assertion_type"] == oidc.ASSERTION_TYPE
        for pem in self.trusted:
            public = x509.load_pem_x509_certificate(pem.encode()).public_key()
            try:
                claims = jwt.decode(
                    form["client_assertion"], public, algorithms=["RS256"], audience=ISSUER + "/token"
                )
            except jwt.InvalidSignatureError:
                continue
            assert claims["iss"] == claims["sub"] == CLIENT_ID
            break
        else:
            raise OIDCError("The provider said: AADSTS700027: the certificate isn't registered on the app.")
        grant = self.codes.pop(form["code"], None)
        if grant is None:
            raise OIDCError("The provider said: invalid_grant")
        challenge = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest()).rstrip(
            b"="
        )
        assert challenge.decode() == grant["challenge"]
        now = int(time.time())
        claims = {
            "iss": ISSUER,
            "aud": CLIENT_ID,
            "iat": now,
            "exp": now + 600,
            "nonce": grant["nonce"],
            **grant["person"],
            **self.claims_override,
        }
        return {
            "id_token": jwt.encode(claims, self.key, algorithm="RS256", headers={"kid": "idp-1"}),
            "access_token": "graph-token",
        }

    def sign_in(self, browser, location: str, **person):
        """The person signs in at the provider, which sends their browser back with a code."""
        query = {k: v[0] for k, v in parse_qs(urlsplit(location).query).items()}
        assert location.startswith(ISSUER + "/authorize?")
        assert query["client_id"] == CLIENT_ID and query["code_challenge_method"] == "S256"
        code = secrets.token_urlsafe(8)
        self.codes[code] = {"challenge": query["code_challenge"], "nonce": query["nonce"], "person": person}
        return browser.get(
            urlsplit(query["redirect_uri"]).path,
            params={"code": code, "state": query["state"]},
            follow_redirects=False,
        )


@pytest.fixture
def provider(monkeypatch) -> Provider:
    p = Provider()
    monkeypatch.setattr(oidc, "fetch", p.fetch)
    oidc._discovered.clear()
    return p


ADA = {"sub": "ada-sub", "email": "ada@example.com", "name": "Ada"}


def set_up(browser, sql, provider, **extra) -> None:
    saved = browser.post(
        "/admin/sign-in/provider",
        data={
            "oidc_provider": "other",
            "oidc_issuer": ISSUER,
            "oidc_client_id": CLIENT_ID,
            "oidc_display_name": "Example",
            **extra,
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303, saved.text
    provider.trust(sql)


def run_test(browser, provider, person=ADA):
    started = browser.post("/admin/sign-in/test", follow_redirects=False)
    assert started.status_code == 303, started.text
    return provider.sign_in(browser, started.headers["location"], **person)


def sign_in(app, provider, **person):
    browser = app.browser()
    started = browser.get("/auth/oidc/start", params={"next": "/account"}, follow_redirects=False)
    return browser, provider.sign_in(browser, started.headers["location"], **person)


def test_set_up_test_switch_and_sign_in(app, admin, sql, provider):
    browser, _ = admin
    page = browser.get("/admin/sign-in").text
    assert "Test a sign-in first" in page and "/auth/oidc/callback" in page

    bad = browser.post(
        "/admin/sign-in/provider",
        data={
            "oidc_provider": "other",
            "oidc_issuer": "https://login.example.com/common/v2.0",
            "oidc_client_id": CLIENT_ID,
        },
    )
    assert bad.status_code == 422 and "your tenant&#39;s own issuer URL" in bad.text
    set_up(browser, sql, provider)
    assert sql.execute("select count(*) as n from oidc_keys").fetchone()["n"] == 1
    refused = browser.post("/admin/sign-in/method", data={"method": "oidc"})
    assert refused.status_code == 422 and "Test sign-in first" in refused.text

    done = run_test(browser, provider)
    assert done.headers["location"] == "/admin/sign-in?tested=1"
    assert sql.execute("select verified_at is not null as ok from oidc_keys").fetchone()["ok"]
    assert sql.execute("select oidc_subject from users where email = 'ada@example.com'").fetchone() == {
        "oidc_subject": "ada-sub"
    }
    browser.post("/admin/sign-in/method", data={"method": "oidc"})
    assert sql.execute("select sign_in_method from instance").fetchone()["sign_in_method"] == "oidc"

    # The sign-in page offers the provider, and a passkey beside it.
    visitor = app.browser()
    login = visitor.get("/login").text
    assert "Sign In with Example" in login and "Sign In with a Passkey" in login

    ada, landed = sign_in(app, provider, **ADA)
    assert landed.headers["location"] == "/account"
    assert "You sign in with Example, as ada@example.com" in ada.get("/account/passkeys").text

    # The issuer and client ID can't change while people depend on them.
    browser.post(
        "/admin/sign-in/provider",
        data={
            "oidc_provider": "other",
            "oidc_issuer": "https://elsewhere.example.com",
            "oidc_client_id": "x",
            "oidc_display_name": "Example",
        },
    )
    assert sql.execute("select oidc_issuer from instance").fetchone()["oidc_issuer"] == ISSUER


def test_who_gets_an_account(app, admin, sql, provider):
    browser, _ = admin
    set_up(browser, sql, provider)
    run_test(browser, provider)
    browser.post("/admin/sign-in/method", data={"method": "oidc"})

    _, refused = sign_in(app, provider, sub="bob-sub", email="Bob@Example.com", name="Bob")
    assert refused.status_code == 400 and "bob@example.com doesn&#39;t have an account here" in refused.text

    browser.post("/admin/users/invite", data={"email": "bob@example.com", "role": "operator"})
    _, landed = sign_in(app, provider, sub="bob-sub", email="Bob@Example.com", name="Bob")
    assert landed.status_code == 303
    assert sql.execute(
        "select display_name, role::text as role from users where email = 'bob@example.com'"
    ).fetchone() == {
        "display_name": "Bob",
        "role": "operator",
    }
    assert sql.execute("select accepted_at is not null as ok from invites").fetchone()["ok"]
    # Entra ID without the email claim: preferred_username is the address. Bob is found by subject anyway.
    _, again = sign_in(app, provider, sub="bob-sub", preferred_username="robert@example.com")
    assert again.status_code == 303

    browser.post(
        "/admin/sign-in/provider", data={"oidc_display_name": "Example", "oidc_new_accounts": "viewer"}
    )
    _, carol = sign_in(app, provider, sub="carol-sub", email="carol@example.com", name="Carol")
    assert carol.status_code == 303
    carol_row = sql.execute(
        "select id, role::text as role from users where email = 'carol@example.com'"
    ).fetchone()
    assert carol_row["role"] == "viewer"
    browser.post(f"/admin/users/{carol_row['id']}/disable")
    _, disabled = sign_in(app, provider, sub="carol-sub", email="carol@example.com")
    assert "Your account is disabled" in disabled.text

    # Someone else claiming Bob's address can't take over his account.
    _, imposter = sign_in(app, provider, sub="mallory-sub", email="bob@example.com")
    assert "already linked to bob@example.com" in imposter.text


def test_failed_tests_and_bad_tokens(app, admin, sql, provider):
    browser, _ = admin
    set_up(browser, sql, provider)
    provider.trusted = []
    failed = run_test(browser, provider)
    assert failed.status_code == 400 and "the certificate isn&#39;t registered" in failed.text
    assert sql.execute("select verified_at from oidc_keys").fetchone()["verified_at"] is None

    provider.trust(sql)
    provider.claims_override = {"aud": "someone-else"}
    wrong_audience = run_test(browser, provider)
    assert "The ID token didn&#39;t check out" in wrong_audience.text
    provider.claims_override = {"iss": "https://evil.example.com"}
    assert "The ID token didn&#39;t check out" in run_test(browser, provider).text
    provider.claims_override = {"nonce": "replayed"}
    assert "for a different sign-in" in run_test(browser, provider).text
    provider.claims_override = {}

    # A provider that only takes client secrets can't be used.
    provider.methods = ["client_secret_basic"]
    oidc._discovered.clear()
    assert "doesn&#39;t accept a certificate" in run_test(browser, provider).text
    provider.methods = ["private_key_jwt"]
    oidc._discovered.clear()

    # A callback can't be replayed.
    started = browser.post("/admin/sign-in/test", follow_redirects=False)
    location = started.headers["location"]
    assert provider.sign_in(browser, location, **ADA).status_code == 303
    assert "expired or was already used" in provider.sign_in(browser, location, **ADA).text


def test_rotating_the_certificate(app, admin, sql, provider):
    browser, _ = admin
    set_up(browser, sql, provider)
    run_test(browser, provider)
    first = sql.execute("select id from oidc_keys").fetchone()["id"]
    browser.post("/admin/sign-in/keys")
    browser.post("/admin/sign-in/keys")  # Only one waits at a time.
    rows = sql.execute("select id, verified_at from oidc_keys order by id").fetchall()
    assert len(rows) == 2 and rows[1]["verified_at"] is None
    assert "Waiting for a Test Sign-in" in browser.get("/admin/sign-in").text
    jwks = app.browser().get("/oidc/jwks.json").json()
    assert len(jwks["keys"]) == 2 and all(k["kid"] and k["x5c"] for k in jwks["keys"])
    pem = browser.get(f"/admin/sign-in/keys/{rows[1]['id']}/certificate.pem")
    assert pem.text.startswith("-----BEGIN CERTIFICATE-----")

    provider.trust(sql)
    assert run_test(browser, provider).status_code == 303
    assert [r["id"] for r in sql.execute("select id from oidc_keys")] == [rows[1]["id"]]
    assert first != rows[1]["id"]


def test_private_key_never_leaves(app, admin, sql, provider, settings):
    browser, _ = admin
    set_up(browser, sql, provider)
    page = browser.get("/admin/sign-in").text + app.browser().get("/oidc/jwks.json").text
    assert "PRIVATE KEY" not in page
    row = sql.execute("select * from oidc_keys").fetchone()
    assert row["private_key_pem"] is None and b"PRIVATE KEY" not in row["private_key_sealed"]
    key = serialization.load_pem_private_key(oidc.private_key(row, settings.sign_in_key).encode(), None)
    assert isinstance(key, rsa.RSAPrivateKey)


def test_a_key_from_before_encryption_is_encrypted(app, admin, sql, provider, settings):
    browser, _ = admin
    set_up(browser, sql, provider)
    pem = oidc.private_key(oidc.newest_key(sql), settings.sign_in_key)
    sql.execute("update oidc_keys set private_key_pem = %s, private_key_sealed = null", (pem,))
    assert "keygen sign-in" in browser.get("/admin/sign-in").text
    assert run_test(browser, provider).status_code == 303  # It works as it is meanwhile.

    oidc.encrypt_keys(sql, None)
    oidc.encrypt_keys(sql, "not a key")
    assert oidc.newest_key(sql)["private_key_pem"] == pem
    oidc.encrypt_keys(sql, settings.sign_in_key)
    assert oidc.newest_key(sql)["private_key_pem"] is None
    assert "keygen sign-in" not in browser.get("/admin/sign-in").text
    assert run_test(browser, provider).status_code == 303


def test_a_lost_sign_in_key_means_a_new_certificate(app, admin, sql, provider):
    browser, _ = admin
    set_up(browser, sql, provider)
    lost = sealing.encrypt(sealing.generate_key(), "pem")
    sql.execute("update oidc_keys set private_key_sealed = %s", (lost,))
    failed = run_test(browser, provider)
    assert failed.status_code == 400 and "make a new certificate" in failed.text
    assert "Make a New Certificate" in failed.text
    browser.post("/admin/sign-in/keys")
    provider.trust(sql)
    assert run_test(browser, provider).status_code == 303


def test_no_certificate_is_made_without_a_sign_in_key(app, admin, sql, provider, settings):
    browser, _ = admin
    app.client.app.state.settings = replace(settings, sign_in_key=None)
    form = {"oidc_provider": "other", "oidc_issuer": ISSUER, "oidc_client_id": CLIENT_ID}
    refused = browser.post("/admin/sign-in/provider", data=form)
    assert refused.status_code == 422 and "DUCKBUILD_SIGN_IN_KEY" in refused.text
    assert sql.execute("select count(*) as n from oidc_keys").fetchone()["n"] == 0


def test_a_new_instance_set_up_with_single_sign_on_only(app, sql, provider):
    browser = app.browser()
    assert "/setup/sso" in browser.get("/setup").text
    page = browser.get("/setup/sso").text
    assert "/auth/oidc/callback" in page and "Upload the certificate" not in page

    provider_form = {
        "oidc_provider": "other",
        "oidc_issuer": ISSUER,
        "oidc_client_id": CLIENT_ID,
        "oidc_display_name": "Example",
    }
    wrong = browser.post("/setup/sso", data={"code": "AAAA-BBBB-CCCC-DDDD", **provider_form})
    assert (
        wrong.status_code == 403
        and sql.execute("select oidc_issuer from instance").fetchone()["oidc_issuer"] is None
    )

    saved = browser.post("/setup/sso", data={"code": app.setup_code, **provider_form})
    assert saved.status_code == 200 and "Sign In with Example" in saved.text
    assert "PRIVATE KEY" not in saved.text
    assert browser.get("/setup/sso/certificate.pem").text.startswith("-----BEGIN CERTIFICATE-----")
    # Saving again keeps the certificate, which may be uploaded by now.
    browser.post("/setup/sso", data={"code": app.setup_code, **provider_form})
    assert sql.execute("select count(*) as n from oidc_keys").fetchone()["n"] == 1

    # Signing in needs the code too, and fails while the provider doesn't have the certificate.
    assert browser.post("/setup/sso/sign-in", data={"code": "nope"}).status_code == 403
    started = browser.post("/setup/sso/sign-in", data={"code": app.setup_code}, follow_redirects=False)
    failed = provider.sign_in(browser, started.headers["location"], **ADA)
    assert failed.status_code == 400 and "the certificate isn&#39;t registered" in failed.text
    assert "Setup Code" in failed.text  # The code wasn't carried back; it's asked for again.

    provider.trust(sql)
    started = browser.post("/setup/sso/sign-in", data={"code": app.setup_code}, follow_redirects=False)
    landed = provider.sign_in(browser, started.headers["location"], **ADA)
    assert landed.status_code == 303 and landed.headers["location"] == "/"
    assert sql.execute(
        "select u.role::text as role, u.oidc_subject, i.sign_in_method, i.setup_code_hash is null as used"
        " from users u, instance i"
    ).fetchone() == {"role": "admin", "oidc_subject": "ada-sub", "sign_in_method": "oidc", "used": True}
    assert sql.execute("select update_alerts from users").fetchone()["update_alerts"]
    assert sql.execute("select verified_at is not null as ok from oidc_keys").fetchone()["ok"]
    assert sql.execute("select count(*) as n from passkeys").fetchone()["n"] == 0
    assert "You sign in with Example" in browser.get("/account/passkeys").text
    assert browser.get("/admin/sign-in").status_code == 200

    # Setup is over: its pages are gone, and a second person through the old flow gets nothing.
    assert browser.get("/setup/sso", follow_redirects=False).status_code == 303
    assert app.browser().get("/setup/sso/certificate.pem").status_code == 404
    _, again = sign_in(app, provider, sub="ada-sub", email="ada@example.com")
    assert again.status_code == 303
    _, bob = sign_in(app, provider, sub="bob-sub", email="bob@example.com")
    assert "doesn&#39;t have an account here" in bob.text


def test_setup_sign_in_cant_finish_after_setup(app, sql, provider):
    browser = app.browser()
    form = {
        "code": app.setup_code,
        "oidc_provider": "other",
        "oidc_issuer": ISSUER,
        "oidc_client_id": CLIENT_ID,
    }
    browser.post("/setup/sso", data=form)
    provider.trust(sql)
    first = browser.post("/setup/sso/sign-in", data={"code": app.setup_code}, follow_redirects=False)
    second = app.browser()
    late = second.post("/setup/sso/sign-in", data={"code": app.setup_code}, follow_redirects=False)
    assert provider.sign_in(browser, first.headers["location"], **ADA).status_code == 303
    # The second sign-in began before setup finished; it must not make another admin.
    provider.sign_in(second, late.headers["location"], sub="eve-sub", email="eve@example.com")
    assert [r["email"] for r in sql.execute("select email from users")] == ["ada@example.com"]


def set_up_with_sso_only(app, sql, provider) -> None:
    browser = app.browser()
    form = {
        "code": app.setup_code,
        "oidc_provider": "other",
        "oidc_issuer": ISSUER,
        "oidc_client_id": CLIENT_ID,
    }
    browser.post("/setup/sso", data=form)
    provider.trust(sql)
    started = browser.post("/setup/sso/sign-in", data={"code": app.setup_code}, follow_redirects=False)
    assert provider.sign_in(browser, started.headers["location"], **ADA).status_code == 303


def test_use_passkeys_gives_admins_without_one_a_way_back_in(app, sql, provider):
    set_up_with_sso_only(app, sql, provider)
    links = auth.use_passkeys(sql, ORIGIN, "testserver")
    assert sql.execute("select sign_in_method from instance").fetchone()["sign_in_method"] == "passkeys"
    assert [email for email, _ in links] == ["ada@example.com"]
    path = links[0][1].removeprefix(ORIGIN)

    # Running it again replaces the link; the first one stops working.
    stale = path
    path = auth.use_passkeys(sql, ORIGIN, "testserver")[0][1].removeprefix(ORIGIN)
    browser, authenticator = app.browser(), Authenticator(ORIGIN)
    assert browser.get(stale).status_code == 404
    page = browser.get(path)
    assert page.status_code == 200 and "ada@example.com" in page.text

    added = app.register(browser, path + "/options", {}, authenticator)
    assert added.status_code == 200 and added.json() == {"redirect": "/account/passkeys"}
    assert sql.execute("select u.email from passkeys p join users u on u.id = p.user_id").fetchall() == [
        {"email": "ada@example.com"}
    ]
    assert browser.get("/account").status_code == 200
    # The link works once; afterwards Ada signs in with the passkey.
    assert app.browser().post(path + "/options").status_code == 404
    fresh = app.browser()
    assert app.sign_in(fresh, authenticator).status_code == 200
    assert fresh.get("/account").status_code == 200

    # With an admin who has a passkey, nobody gets a link.
    assert auth.use_passkeys(sql, ORIGIN, "testserver") == []


def test_recovery_links_dont_work_under_single_sign_on(app, sql, provider):
    set_up_with_sso_only(app, sql, provider)
    path = auth.use_passkeys(sql, ORIGIN, "testserver")[0][1].removeprefix(ORIGIN)
    sql.execute("update instance set sign_in_method = 'oidc'")
    browser = app.browser()
    assert browser.get(path).status_code == 404
    assert browser.post(path + "/options").status_code == 409


def test_passkeys_alongside_single_sign_on(app, admin, sql, provider):
    browser, authenticator = admin
    set_up(browser, sql, provider)
    run_test(browser, provider)
    browser.post("/admin/sign-in/method", data={"method": "oidc"})

    # Ada signed in at the provider just now (the test), so her passkey works.
    assert app.sign_in(app.browser(), authenticator).status_code == 200
    page = browser.get("/account/passkeys").text
    assert "Add a Passkey" in page and "Yours work until" in page

    # A month on without signing in at the provider, it doesn't: removing her there locks her out here too.
    sql.execute("update users set oidc_signed_in_at = now() - interval '31 days'")
    lapsed = app.sign_in(app.browser(), authenticator)
    assert lapsed.status_code == 403 and "Sign in with Example first" in lapsed.json()["error"]
    sign_in(app, provider, **ADA)
    assert app.sign_in(app.browser(), authenticator).status_code == 200

    # A sign-in at a provider the instance no longer trusts doesn't count.
    sql.execute("update users set oidc_issuer = 'https://old.example.com'")
    assert app.sign_in(app.browser(), authenticator).status_code == 403
    sql.execute("update users set oidc_issuer = %s", (ISSUER,))

    # A passkey is a spare under single sign-on, so the last one can go.
    passkey = sql.execute("select id from passkeys").fetchone()["id"]
    browser.post(f"/account/passkeys/{passkey}/delete")
    assert sql.execute("select count(*) as n from passkeys").fetchone()["n"] == 0


def test_photos_from_the_provider(app, admin, sql, provider, monkeypatch):
    browser, _ = admin
    pictures = {"https://pics.example.com/ada.jpg": jpeg(300, 300, (10, 20, 30))}
    monkeypatch.setattr(oidc, "fetch_image", lambda url, headers=None: pictures.get(url))
    set_up(browser, sql, provider)
    person = {**ADA, "picture": "https://pics.example.com/ada.jpg"}
    run_test(browser, provider, person)
    browser.post("/admin/sign-in/method", data={"method": "oidc"})

    def photo() -> dict:
        return sql.execute("select source, data from user_photos").fetchone()

    assert photo()["source"] == "provider"
    assert sql.execute("select photo_version from users").fetchone()["photo_version"]

    # A changed photo at the provider replaces it at the next sign-in.
    first = photo()["data"]
    pictures["https://pics.example.com/ada.jpg"] = jpeg(300, 300, (200, 20, 30))
    sign_in(app, provider, **person)
    assert photo()["data"] != first

    # One Ada uploads stays put, until she removes it.
    upload(browser, jpeg(400, 400))
    uploaded = photo()["data"]
    sign_in(app, provider, **person)
    assert photo() == {"source": "upload", "data": uploaded}
    browser.post("/account/photo/remove")
    sign_in(app, provider, **person)
    assert photo()["source"] == "provider"

    # No photo there, or one that isn't an image: nothing changes, and sign-in still works.
    current = photo()
    pictures["https://pics.example.com/ada.jpg"] = b"not an image"
    assert sign_in(app, provider, **person)[1].status_code == 303
    assert sign_in(app, provider, **ADA)[1].status_code == 303
    assert photo() == current


def test_entra_photos_come_from_graph(monkeypatch):
    calls = []
    monkeypatch.setattr(oidc, "fetch_image", lambda url, headers=None: calls.append((url, headers)) or b"img")
    entra = {"oidc_provider": "entra"}
    assert oidc._photo(entra, {"access_token": "t"}, {"picture": "https://elsewhere.example.com/x"}) == b"img"
    assert calls == [(oidc.GRAPH_PHOTO, {"Authorization": "Bearer t"})]
    assert oidc._photo(entra, {}, {}) is None
    assert oidc._photo({"oidc_provider": "okta"}, {}, {}) is None


def test_photo_urls_must_be_public_https():
    for url in (
        "http://pics.example.com/a.jpg",
        "https://127.0.0.1/a.jpg",
        "https://10.0.0.5/a.jpg",
        "https://169.254.169.254/latest/meta-data",
        "https://[::1]/a.jpg",
    ):
        with pytest.raises(OIDCError):
            oidc.fetch_image(url)


def test_known_providers_build_the_issuer():
    tenant = "90d316fd-9802-404b-ab5e-00d4fb886080"
    entra = f"https://login.microsoftonline.com/{tenant}/v2.0"
    # The tenant ID alone, or pasted inside a sign-in URL: either way, the v2.0 issuer.
    assert oidc.issuer_for("entra", {"tenant": tenant}) == entra
    assert (
        oidc.issuer_for("entra", {"tenant": f"https://login.microsoftonline.com/{tenant.upper()}"}) == entra
    )
    assert oidc.fields_for("entra", entra) == {"tenant": tenant}
    for not_a_tenant in ("common", "organizations", "contoso.onmicrosoft.com", ""):
        with pytest.raises(OIDCError, match="tenant ID"):
            oidc.issuer_for("entra", {"tenant": not_a_tenant})

    assert oidc.issuer_for("okta", {"domain": "https://Acme.okta.com/"}) == "https://acme.okta.com"
    assert oidc.issuer_for("auth0", {"domain": "acme.us.auth0.com"}) == "https://acme.us.auth0.com/"
    assert oidc.fields_for("auth0", "https://acme.us.auth0.com/") == {"domain": "acme.us.auth0.com"}
    with pytest.raises(OIDCError, match="domain"):
        oidc.issuer_for("okta", {"domain": "not a domain"})

    keycloak = oidc.issuer_for("keycloak", {"server": "https://sso.example.com/", "realm": "acme"})
    assert keycloak == "https://sso.example.com/realms/acme"
    assert oidc.fields_for("keycloak", keycloak) == {"server": "https://sso.example.com", "realm": "acme"}
    with pytest.raises(OIDCError):
        oidc.issuer_for("nope", {})


def test_entra_gets_microsofts_button(app, admin, sql, provider, monkeypatch):
    browser, _ = admin
    tenant = "90d316fd-9802-404b-ab5e-00d4fb886080"
    issuer = f"https://login.microsoftonline.com/{tenant}/v2.0"
    monkeypatch.setattr(oidc, "fetch", lambda url, form=None: {**provider.doc(), "issuer": issuer})
    saved = browser.post(
        "/admin/sign-in/provider",
        data={"oidc_provider": "entra", "oidc_tenant": tenant, "oidc_client_id": CLIENT_ID},
        follow_redirects=False,
    )
    assert saved.status_code == 303, saved.text
    row = sql.execute("select oidc_provider, oidc_issuer from instance").fetchone()
    assert row == {"oidc_provider": "entra", "oidc_issuer": issuer}
    assert f'value="{tenant}"' in browser.get("/admin/sign-in").text
    sql.execute("update instance set sign_in_method = 'oidc'")
    login = app.browser().get("/login").text
    assert 'class="button sso-microsoft"' in login and "Sign in with Microsoft" in login
