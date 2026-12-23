"""Entra ID access tokens on the API and MCP server (entra.py), from a fake tenant whose tokens are signed as Entra
signs them, for an app an admin allowed, acting as the person they're for."""

import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from duckbuild import entra, oidc
from duckbuild.api import registry
from tests.test_api import agent, call, mcp
from tests.test_oidc import CLIENT_ID, ISSUER, run_test, set_up, sign_in
from tests.test_oidc import provider as provider  # a fixture
from tests.test_runs_web import make_viewer

EXPLORER = "11111111-2222-3333-4444-555555555555"
ADA_OID = "00000000-0000-0000-0000-00000000ada0"


@pytest.fixture(autouse=True)
def fresh():
    entra.forget_keys()
    registry.LIMITER.reset()
    yield
    entra.forget_keys()
    registry.LIMITER.reset()


def entra_token(provider, oid=ADA_OID, email="ada@example.com", key=None, kid="idp-1", **claims) -> str:
    """An access token as Entra issues one to an app for Duckbuild's scopes."""
    now = int(time.time())
    body = {
        "iss": ISSUER,
        "aud": CLIENT_ID,
        "iat": now,
        "nbf": now,
        "exp": now + 3600,
        "ver": "2.0",
        "oid": oid,
        "tid": "tenant-1",
        "sub": "per-app-subject",
        "azp": EXPLORER,
        "scp": "query read",
        "preferred_username": email,
        "name": "Ada",
    } | claims
    return jwt.encode(
        {k: v for k, v in body.items() if v is not None},
        key or provider.key,
        algorithm="RS256",
        headers={"kid": kid},
    )


def entra_instance(app, browser, sql, provider, oid=ADA_OID):
    """An instance that signs in with Entra ID, whose admin has signed in once in a browser since it kept object
    IDs, so their token can find them."""
    set_up(browser, sql, provider)
    run_test(browser, provider, {"sub": "ada-sub", "email": "ada@example.com", "name": "Ada"})
    sql.execute("update instance set sign_in_method = 'oidc', oidc_provider = 'entra'")
    _, done = sign_in(app, provider, sub="ada-sub", email="ada@example.com", name="Ada", oid=oid)
    assert done.status_code == 303, done.text
    assert sql.execute("select oidc_object_id from users where email = 'ada@example.com'").fetchone() == {
        "oidc_object_id": oid
    }


def allow(browser, name="Explorer", client_id=EXPLORER):
    return browser.post(
        "/admin/sign-in/apps", data={"app_name": name, "app_client_id": client_id}, follow_redirects=False
    )


def test_an_allowed_apps_entra_token_acts_as_the_person(app, admin, sql, provider):
    browser, _ = admin
    entra_instance(app, browser, sql, provider)
    explorer = agent(app, entra_token(provider))
    refused = call(explorer, "list_projects")
    assert refused.status_code == 401 and EXPLORER in refused.json()["error"]["message"]

    assert allow(browser).status_code == 303
    page = browser.get("/admin/sign-in").text
    assert "Explorer" in page and EXPLORER in page and f"api://{CLIENT_ID}" in page
    assert call(explorer, "list_projects").status_code == 200
    # Within the scopes it was given: read, not operate.
    assert call(explorer, "run_job", job_id=1).status_code == 403

    # One token for Ada's use of the app, however many calls, so the rate limit and the audit log name it.
    assert call(explorer, "list_projects").status_code == 200
    rows = sql.execute(
        "select t.label, t.control_scope, t.query, u.email from api_tokens t join users u on u.id = t.user_id"
        " where t.entra_app_id is not null"
    ).fetchall()
    assert rows == [{"label": "Explorer", "control_scope": "read", "query": True, "email": "ada@example.com"}]
    assert sql.execute(
        "select detail->>'via' as via from audit_log where action = 'api_token.create'"
    ).fetchone() == {"via": "entra"}
    reference = browser.get("/api").text
    assert f"api://{CLIENT_ID}/query" in reference and 'href="/admin/sign-in#api-access"' in reference
    account = browser.get("/account").text
    assert "Explorer" in account and "Entra ID" in account
    # It isn't one of the tokens Ada made.
    assert "Explorer" not in account.split('id="connected-apps"')[0]

    # The MCP server takes it too.
    async def look(client):
        return await client.list_tools()

    tools = {t.name for t in mcp(app, entra_token(provider), look).tools}
    assert "list_projects" in tools and "run_job" not in tools


def test_entra_tokens_that_dont_check_out(app, admin, sql, provider):
    browser, _ = admin
    entra_instance(app, browser, sql, provider)
    allow(browser)
    other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    cases = {
        "for another app": entra_token(provider, aud="00000003-0000-0000-c000-000000000000"),
        "another tenant's": entra_token(provider, iss="https://login.example.com/tenant-2/v2.0"),
        "expired": entra_token(provider, exp=int(time.time()) - 3600),
        "v1": entra_token(provider, ver="1.0"),
        "app-only": entra_token(provider, scp=None, roles=["Read.All"]),
        "forged": entra_token(provider, key=other_key),
        "an unknown key": entra_token(provider, key=other_key, kid="made-up"),
        "no object ID": entra_token(provider, oid=None),
        "scopes Duckbuild doesn't have": entra_token(provider, scp="User.Read"),
    }
    messages = {}
    for case, token in cases.items():
        refused = call(agent(app, token), "list_projects")
        assert refused.status_code == 401, case
        messages[case] = refused.json()["error"]["message"]
    assert (
        "another app" in messages["for another app"] and f"api://{CLIENT_ID}" in messages["for another app"]
    )
    assert "expired" in messages["expired"]
    assert "requestedAccessTokenVersion" in messages["v1"]
    assert "no delegated scopes" in messages["app-only"]
    assert "doesn't publish" in messages["an unknown key"]
    assert "give nothing your role allows" in messages["scopes Duckbuild doesn't have"]
    assert not sql.execute("select 1 from api_tokens where entra_app_id is not null").fetchall()

    # Only while people sign in with Entra ID.
    sql.execute("update instance set sign_in_method = 'passkeys'")
    off = call(agent(app, entra_token(provider)), "list_projects")
    assert (
        off.status_code == 401 and "only while people sign in with Entra ID" in off.json()["error"]["message"]
    )


def test_who_an_entra_token_is_for(app, admin, sql, provider):
    browser, _ = admin
    entra_instance(app, browser, sql, provider)
    allow(browser)
    # An account from before single sign-on. (Inviting looks people up in the directory, which the fake tenant lacks.)
    sql.execute(
        "insert into users (email, display_name, role, webauthn_id)"
        " values ('operator@example.com', 'Op', 'operator', '\\x00'::bytea)"
    )

    # Someone with an account here that hasn't kept their object ID gets no second account.
    unlinked = call(
        agent(app, entra_token(provider, oid="op-oid", email="operator@example.com")), "list_projects"
    )
    assert unlinked.status_code == 401 and "Sign in to" in unlinked.json()["error"]["message"]
    assert (
        sql.execute("select count(*) as n from users where email = 'operator@example.com'").fetchone()["n"]
        == 1
    )

    # Someone with no account needs an invite, unless anyone from the provider may join.
    stranger = entra_token(provider, oid="new-oid", email="grace@example.com", name="Grace", scp="query read")
    assert call(agent(app, stranger), "list_metrics").status_code == 401
    sql.execute("update instance set oidc_new_accounts = 'viewer'")
    joined = agent(app, stranger)
    # A viewer reads what viewers see, and a tool that shows more is refused.
    assert call(joined, "list_projects").status_code == 200
    assert call(joined, "list_connections").status_code == 403
    grace = sql.execute(
        "select role::text as role, display_name, oidc_object_id from users where email = 'grace@example.com'"
    ).fetchone()
    assert grace == {"role": "viewer", "display_name": "Grace", "oidc_object_id": "new-oid"}
    # A scope that isn't one of Duckbuild's gives nothing at all.
    nothing = call(agent(app, entra_token(provider, oid="new-oid", scp="profile")), "list_projects")
    assert (
        nothing.status_code == 401 and "give nothing your role allows" in nothing.json()["error"]["message"]
    )

    # When they sign in in a browser later, it's the same account.
    _, done = sign_in(app, provider, sub="grace-sub", email="grace@example.com", name="Grace", oid="new-oid")
    assert done.status_code == 303
    assert (
        sql.execute("select count(*) as n from users where email = 'grace@example.com'").fetchone()["n"] == 1
    )

    sql.execute("update users set disabled_at = now() where email = 'grace@example.com'")
    disabled = call(agent(app, stranger), "list_metrics")
    assert disabled.status_code == 401 and "disabled" in disabled.json()["error"]["message"]


def test_revoking_allowing_and_removing_an_app(app, admin, sql, provider):
    browser, _ = admin
    entra_instance(app, browser, sql, provider)
    allow(browser)
    explorer = agent(app, entra_token(provider))
    assert call(explorer, "list_projects").status_code == 200
    token_id = sql.execute("select id from api_tokens where entra_app_id is not null").fetchone()["id"]

    assert browser.post(f"/account/tokens/{token_id}/revoke", follow_redirects=False).status_code == 303
    revoked = call(explorer, "list_projects")
    assert revoked.status_code == 401 and "You revoked Explorer" in revoked.json()["error"]["message"]
    assert "Allow" in browser.get("/account").text
    assert browser.post(f"/account/tokens/{token_id}/allow", follow_redirects=False).status_code == 303
    assert call(explorer, "list_projects").status_code == 200
    assert browser.post(f"/account/tokens/{token_id}/allow").status_code == 404

    app_id = sql.execute("select id from entra_apps").fetchone()["id"]
    assert browser.post(f"/admin/sign-in/apps/{app_id}/remove", follow_redirects=False).status_code == 303
    assert call(explorer, "list_projects").status_code == 401
    assert not sql.execute("select 1 from api_tokens where entra_app_id is not null").fetchall()
    actions = [
        r["action"] for r in sql.execute("select action from audit_log where action like 'entra_app.%'")
    ]
    assert actions == ["entra_app.add", "entra_app.remove"]


def test_adding_an_app_is_checked(app, admin, sql, provider):
    browser, _ = admin
    operator = make_viewer(app, browser, "operator")
    entra_instance(app, browser, sql, provider)
    assert allow(browser).status_code == 303
    for name, client_id, message in (
        ("", EXPLORER, "Between 1 and 80"),
        ("Other", "not-a-guid", "Application (client) ID"),
        ("Again", EXPLORER, "Another app has this name or client ID"),
    ):
        refused = allow(browser, name, client_id)
        assert refused.status_code == 422 and message in refused.text
    sql.execute("update instance set oidc_client_id = %s", (EXPLORER.replace("1", "9"),))
    own = allow(browser, "Itself", EXPLORER.replace("1", "9"))
    assert own.status_code == 422 and "own client ID" in own.text
    assert (
        operator.post("/admin/sign-in/apps", data={"app_name": "X", "app_client_id": EXPLORER}).status_code
        == 403
    )


def test_rotated_keys_are_fetched_again(app, admin, sql, provider, monkeypatch):
    browser, _ = admin
    entra_instance(app, browser, sql, provider)
    allow(browser)
    fetched = []
    original = provider.fetch
    published = {"kid": "idp-1"}

    def counting(url, form=None):
        fetched.append(url)
        if url == ISSUER + "/keys":
            key = jwt.algorithms.RSAAlgorithm.to_jwk(provider.key.public_key(), as_dict=True)
            return {"keys": [{**key, "kid": published["kid"]}]}
        return original(url, form)

    monkeypatch.setattr(oidc, "fetch", counting)
    assert call(agent(app, entra_token(provider)), "list_projects").status_code == 200
    assert call(agent(app, entra_token(provider)), "list_projects").status_code == 200
    assert fetched.count(ISSUER + "/keys") == 1

    # Entra rotates to a key this cache hasn't seen: it's fetched again, though not more often than KEYS_REFETCH.
    provider.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    published["kid"] = "idp-2"
    rotated = entra_token(provider, kid="idp-2")
    assert call(agent(app, rotated), "list_projects").status_code == 401
    monkeypatch.setattr(entra, "KEYS_REFETCH", 0.0)
    assert call(agent(app, rotated), "list_projects").status_code == 200
    assert fetched.count(ISSUER + "/keys") == 2
