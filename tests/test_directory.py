"""Inviting people from Entra ID's directory, against a stand-in for Microsoft Graph."""

from urllib.parse import parse_qs, urlsplit

import pytest

from duckbuild import directory, oidc

ISSUER = "https://login.microsoftonline.com/00000000-0000-0000-0000-000000000000/v2.0"
GRACE = {"displayName": "Grace Hopper", "mail": "Grace@example.com", "userPrincipalName": "gh@example.com"}
ADA = {"displayName": "Ada", "mail": None, "userPrincipalName": "ada@example.com"}
GONE = {"displayName": "Gone", "mail": "gone@example.com", "accountEnabled": False}


class Graph:
    def __init__(self):
        self.people = [GRACE, ADA, GONE]
        self.error: Exception | None = None
        self.queries: list[dict] = []
        self.forms: list[dict] = []

    def fetch(self, url, form=None):
        if form is None:
            return {
                "issuer": ISSUER,
                "authorization_endpoint": "https://idp/authorize",
                "token_endpoint": "https://idp/token",
                "jwks_uri": "https://idp/keys",
            }
        self.forms.append(form)
        return {"access_token": "app-token", "expires_in": 3600}

    def graph(self, url, token):
        assert token == "app-token"
        self.queries.append({k: v[0] for k, v in parse_qs(urlsplit(url).query).items()})
        if self.error:
            raise self.error
        return {"value": self.people}


@pytest.fixture
def graph(monkeypatch, admin, sql, settings) -> Graph:
    g = Graph()
    monkeypatch.setattr(oidc, "fetch", g.fetch)
    monkeypatch.setattr(directory, "graph", g.graph)
    oidc._discovered.clear()
    directory._tokens.clear()
    oidc.make_key(sql, "testserver", settings.sign_in_key)
    sql.execute("update oidc_keys set verified_at = now()")
    sql.execute(
        "update instance set sign_in_method = 'oidc', oidc_provider = 'entra', oidc_issuer = %s,"
        " oidc_client_id = 'app'",
        (ISSUER,),
    )
    return g


def invite(browser, email):
    return browser.post("/admin/users/invite", data={"email": email, "role": "viewer"})


def test_the_invite_form_suggests_people_without_an_account(admin, graph):
    browser, _ = admin
    assert 'data-suggest="/admin/users/directory"' in browser.get("/admin/users").text
    found = browser.get("/admin/users/directory", params={"q": 'gra"ce'}).json()
    assert found == {"people": [{"name": "Grace Hopper", "email": "grace@example.com"}], "note": None}
    assert '"displayName:grace"' in graph.queries[0]["$search"]
    browser.get("/admin/users/directory")
    assert [f["grant_type"] for f in graph.forms] == ["client_credentials"]


def test_only_people_in_the_directory_can_be_invited(admin, graph, sql):
    browser, _ = admin
    graph.people = []
    refused = invite(browser, "o'neil@else.org")
    assert refused.status_code == 422 and "in your organization" in refused.text
    assert "mail eq 'o''neil@else.org'" in graph.queries[0]["$filter"]
    graph.error = oidc.OIDCError("Microsoft Graph said: HTTP 503")
    assert invite(browser, "grace@example.com").status_code == 502
    assert sql.execute("select count(*) as n from invites").fetchone()["n"] == 0

    # Invited by sign-in name, the invite is for the address the provider gives when they sign in.
    graph.error, graph.people = None, [GRACE]
    assert invite(browser, "gh@example.com").status_code == 200
    assert sql.execute("select email from invites").fetchone()["email"] == "grace@example.com"


def test_without_the_permission_any_address_can_be_invited(admin, graph, sql):
    browser, _ = admin
    graph.error = directory.NotPermitted("no")
    assert "User.Read.All" in browser.get("/admin/users/directory").json()["note"]
    assert invite(browser, "someone@else.org").status_code == 200


def test_other_sign_in_methods_take_any_address(admin, graph, sql):
    browser, _ = admin
    sql.execute("update instance set oidc_provider = 'okta'")
    assert "data-suggest" not in browser.get("/admin/users").text
    assert browser.get("/admin/users/directory").status_code == 404
    assert invite(browser, "someone@else.org").status_code == 200
    assert graph.queries == []
