"""Single sign-on against a fake OIDC provider that checks what a real one would."""

import base64
import hashlib
import secrets
import time
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from duck_wrangler import oidc
from duck_wrangler.oidc import OIDCError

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
        return {"id_token": jwt.encode(claims, self.key, algorithm="RS256", headers={"kid": "idp-1"})}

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
        data={"oidc_issuer": ISSUER, "oidc_client_id": CLIENT_ID, "oidc_display_name": "Example", **extra},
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
    assert "A test sign-in has to work first" in page and "/auth/oidc/callback" in page

    bad = browser.post(
        "/admin/sign-in/provider",
        data={"oidc_issuer": "https://login.example.com/common/v2.0", "oidc_client_id": CLIENT_ID},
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

    # Passkeys are off; the sign-in page offers the provider.
    visitor = app.browser()
    assert "Sign in with Example" in visitor.get("/login").text
    assert visitor.post("/passkeys/login/options").status_code == 409

    ada, landed = sign_in(app, provider, **ADA)
    assert landed.headers["location"] == "/account"
    assert "You sign in with Example, as ada@example.com" in ada.get("/account").text

    # The issuer and client ID can't change while people depend on them.
    browser.post(
        "/admin/sign-in/provider",
        data={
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
    assert "Waiting for a test sign-in" in browser.get("/admin/sign-in").text
    jwks = app.browser().get("/oidc/jwks.json").json()
    assert len(jwks["keys"]) == 2 and all(k["kid"] and k["x5c"] for k in jwks["keys"])
    pem = browser.get(f"/admin/sign-in/keys/{rows[1]['id']}/certificate.pem")
    assert pem.text.startswith("-----BEGIN CERTIFICATE-----")

    provider.trust(sql)
    assert run_test(browser, provider).status_code == 303
    assert [r["id"] for r in sql.execute("select id from oidc_keys")] == [rows[1]["id"]]
    assert first != rows[1]["id"]


def test_private_key_never_leaves(app, admin, sql, provider):
    browser, _ = admin
    set_up(browser, sql, provider)
    page = browser.get("/admin/sign-in").text + app.browser().get("/oidc/jwks.json").text
    assert "PRIVATE KEY" not in page
    private = sql.execute("select private_key_pem from oidc_keys").fetchone()["private_key_pem"]
    key = serialization.load_pem_private_key(private.encode(), None)
    assert isinstance(key, rsa.RSAPrivateKey)
