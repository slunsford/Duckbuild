"""OAuth for MCP clients: discovery, registration, approval, codes, refresh and revocation, as claude.ai drives it."""

import base64
import hashlib
import secrets
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from duckbuild.api import registry
from tests.conftest import ORIGIN
from tests.test_api import agent, call, make_token, mcp
from tests.test_runs_web import make_viewer

CALLBACK = "https://claude.ai/api/mcp/auth_callback"


@pytest.fixture(autouse=True)
def fresh_limits():
    registry.LIMITER.reset()
    yield
    registry.LIMITER.reset()


def client_app(app) -> TestClient:
    """A client as an MCP client's server calls: no cookies, no Origin."""
    return TestClient(app.client.app, base_url=ORIGIN)


def register(app, redirect=CALLBACK, name="Claude") -> str:
    response = client_app(app).post(
        "/oauth/register",
        json={
            "redirect_uris": [redirect],
            "client_name": name,
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["client_id"]


def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


def authorize(browser, client_id: str, challenge: str, **extra) -> str:
    """Follow the client's authorization link to the approval page; returns that page's address."""
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": CALLBACK,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": "xyz",
        "resource": f"{ORIGIN}/mcp",
    } | extra
    response = browser.get("/oauth/authorize", params=params, follow_redirects=False)
    assert response.status_code == 302, response.text
    return response.headers["location"]


def approve(browser, page: str, **form) -> dict[str, list[str]]:
    """Approve on the page, and return what the client gets back."""
    secret = parse_qs(urlsplit(page).query)["request"][0]
    data = {"request": secret, "decision": "approve", "control_scope": "read", "reach": "all"} | form
    response = browser.post("/oauth/approve", data=data, follow_redirects=False)
    assert response.status_code == 303, response.text
    location = response.headers["location"]
    assert location.startswith(CALLBACK)
    return parse_qs(urlsplit(location).query)


def exchange(app, client_id: str, code: str, verifier: str):
    return client_app(app).post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CALLBACK,
            "client_id": client_id,
            "code_verifier": verifier,
            "resource": f"{ORIGIN}/mcp",
        },
    )


def connect(app, browser, **form) -> tuple[str, dict]:
    client_id = register(app)
    verifier, challenge = pkce()
    answer = approve(browser, authorize(browser, client_id, challenge), **form)
    tokens = exchange(app, client_id, answer["code"][0], verifier)
    assert tokens.status_code == 200, tokens.text
    return client_id, tokens.json()


def test_a_client_finds_how_to_sign_in_from_the_mcp_servers_401(app, admin):
    response = client_app(app).post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert response.status_code == 401
    challenge = response.headers["www-authenticate"]
    assert f'resource_metadata="{ORIGIN}/.well-known/oauth-protected-resource/mcp"' in challenge
    assert "invalid_token" not in challenge

    resource = client_app(app).get("/.well-known/oauth-protected-resource/mcp").json()
    assert resource["resource"] == f"{ORIGIN}/mcp" and resource["authorization_servers"] == [ORIGIN]
    server = client_app(app).get("/.well-known/oauth-authorization-server").json()
    assert server["issuer"] == ORIGIN
    assert server["authorization_endpoint"] == f"{ORIGIN}/oauth/authorize"
    assert server["registration_endpoint"] == f"{ORIGIN}/oauth/register"
    assert server["code_challenge_methods_supported"] == ["S256"]
    assert server["scopes_supported"] == ["read", "operate", "admin", "query"]


def test_registration_takes_only_redirects_a_browser_can_safely_follow(app, admin):
    for uri in ("http://evil.example/callback", "javascript:alert(1)"):
        response = client_app(app).post(
            "/oauth/register", json={"redirect_uris": [uri], "client_name": "Bad"}
        )
        assert response.status_code == 400 and response.json()["error"] == "invalid_redirect_uri"
    for uri in (
        "http://localhost:33418/callback",
        "http://127.0.0.1:9000/cb",
        "cursor://anysphere.cursor/oauth",
    ):
        register(app, uri)


def test_a_person_approves_a_client_which_then_uses_the_mcp_server_as_them(app, admin, sql):
    browser, _ = admin
    client_id = register(app)
    verifier, challenge = pkce()
    page = authorize(browser, client_id, challenge)

    # Signed out, approving starts with signing in, which comes back here.
    signed_out = TestClient(app.client.app, base_url=ORIGIN).get(page, follow_redirects=False)
    assert signed_out.status_code == 303 and signed_out.headers["location"].startswith(
        "/login?next=/oauth/approve"
    )

    shown = browser.get(page)
    assert shown.status_code == 200 and "Connect Claude" in shown.text and "claude.ai" in shown.text
    assert shown.headers["x-frame-options"] == "DENY"

    answer = approve(browser, page, control_scope="operate", query="on")
    assert answer["state"] == ["xyz"]
    # The approval page can't be used twice.
    assert browser.get(page).status_code == 404

    assert (
        exchange(app, client_id, answer["code"][0], "wrong-verifier-" + "x" * 40).json()["error"]
        == "invalid_grant"
    )
    granted = exchange(app, client_id, answer["code"][0], verifier)
    assert granted.status_code == 200, granted.text
    body = granted.json()
    assert body["scope"] == "read operate query" and body["expires_in"] == 3600 and body["refresh_token"]
    # A code works once.
    assert exchange(app, client_id, answer["code"][0], verifier).json()["error"] == "invalid_grant"

    async def tools(client):
        return {t.name for t in (await client.list_tools()).tools}

    names = mcp(app, body["access_token"], tools)
    assert "run_job" in names and "update_job" not in names and "list_metrics" in names
    # The JSON API takes it too, and names the grant by its app.
    listed = agent(app, body["access_token"]).get("/api/v1").json()
    assert listed["token"]["label"] == "Claude" and listed["token"]["scopes"] == ["read", "operate", "query"]

    # It's under Connected Apps, not API Tokens.
    account = browser.get("/account").text
    apps = account[account.index('id="connected-apps"') :]
    assert "Claude" in apps and f"{ORIGIN}/mcp" in apps
    assert '<td class="card-head">Claude' not in account[: account.index('id="connected-apps"')]
    assert sql.execute("select 1 from audit_log where action = 'oauth.approve'").fetchone()


def test_refreshing_replaces_both_tokens(app, admin):
    browser, _ = admin
    client_id, first = connect(app, browser)

    def refresh(token):
        return client_app(app).post(
            "/oauth/token",
            data={"grant_type": "refresh_token", "refresh_token": token, "client_id": client_id},
        )

    second = refresh(first["refresh_token"])
    assert second.status_code == 200, second.text
    second = second.json()
    assert (
        second["access_token"] != first["access_token"] and second["refresh_token"] != first["refresh_token"]
    )
    assert refresh(first["refresh_token"]).json()["error"] == "invalid_grant"
    stale = agent(app, first["access_token"]).get("/api/v1")
    assert stale.status_code == 401
    assert agent(app, second["access_token"]).get("/api/v1").status_code == 200


def test_an_expired_access_token_tells_the_client_to_refresh(app, admin, sql):
    browser, _ = admin
    _, body = connect(app, browser)
    sql.execute("update api_tokens set access_expires_at = now() - interval '1 minute'")
    response = client_app(app).post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers={"Authorization": f"Bearer {body['access_token']}"},
    )
    assert response.status_code == 401 and 'error="invalid_token"' in response.headers["www-authenticate"]


def test_revoking_a_connected_app_ends_it(app, admin, sql):
    browser, _ = admin
    client_id, body = connect(app, browser)
    token_id = sql.execute("select id from api_tokens where oauth_client_id = %s", (client_id,)).fetchone()[
        "id"
    ]
    revoked = browser.post(f"/account/tokens/{token_id}/revoke", follow_redirects=False)
    assert revoked.headers["location"] == "/account#connected-apps"
    assert agent(app, body["access_token"]).get("/api/v1").status_code == 401
    refreshed = client_app(app).post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": body["refresh_token"], "client_id": client_id},
    )
    assert refreshed.json()["error"] == "invalid_grant"

    # And the client can give it up itself.
    client_id, body = connect(app, browser)
    gave_up = client_app(app).post(
        "/oauth/revoke", data={"token": body["refresh_token"], "client_id": client_id}
    )
    assert gave_up.status_code == 200, gave_up.text
    assert agent(app, body["access_token"]).get("/api/v1").status_code == 401


def test_denying_tells_the_client(app, admin, sql):
    browser, _ = admin
    client_id = register(app)
    page = authorize(browser, client_id, pkce()[1])
    answer = approve(browser, page, decision="deny")
    assert answer["error"] == ["access_denied"] and answer["state"] == ["xyz"]
    assert not sql.execute("select 1 from oauth_requests").fetchone()


def test_tokens_are_only_for_this_mcp_server(app, admin):
    browser, _ = admin
    client_id = register(app)
    response = browser.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": CALLBACK,
            "code_challenge": pkce()[1],
            "state": "s",
            "resource": "https://other.example/mcp",
        },
        follow_redirects=False,
    )
    assert parse_qs(urlsplit(response.headers["location"]).query)["error"] == ["invalid_target"]


def test_a_viewers_grant_goes_no_further_than_read(app, admin):
    browser, _ = admin
    viewer = make_viewer(app, browser)
    client_id = register(app)
    verifier, challenge = pkce()
    page = authorize(viewer, client_id, challenge, scope="read operate admin query")
    shown = viewer.get(page).text
    assert '<option value="read" selected>' in shown and 'value="operate"' not in shown
    # Posting an admin scope anyway gets the viewer nothing more.
    secret = parse_qs(urlsplit(page).query)["request"][0]
    refused = viewer.post(
        "/oauth/approve", data={"request": secret, "decision": "approve", "control_scope": "admin"}
    )
    assert refused.status_code == 422
    answer = approve(viewer, page, control_scope="", query="on")
    body = exchange(app, client_id, answer["code"][0], verifier).json()
    assert body["scope"] == "query"


def test_api_tokens_still_work_beside_oauth(app, admin):
    browser, _ = admin
    token = make_token(browser)
    assert call(agent(app, token), "list_projects").status_code == 200
