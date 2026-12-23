"""Service accounts: accounts for apps and automation, made by an admin, that act only through their API tokens."""

import re

from tests.test_api import agent, call, setup
from tests.test_runs_web import make_viewer


def add(browser, name="CI", role="operator") -> int:
    page = browser.post("/admin/service-accounts", data={"name": name, "role": role}, follow_redirects=False)
    assert page.status_code == 303, page.text
    return int(page.headers["location"].rsplit("/", 1)[1])


def make_token(browser, account: int, label="GitHub Actions", scope="operate", query=False):
    data = {"label": label, "control_scope": scope, "expires": "90"} | ({"query": "on"} if query else {})
    page = browser.post(f"/admin/service-accounts/{account}/tokens", data=data)
    if page.status_code != 200:
        return page
    match = re.search(r'value="(duckbuild_[^"]+)"', page.text)
    assert match, "the new token is shown once"
    return match.group(1)


def test_only_admins_manage_service_accounts(app, admin):
    browser, _ = admin
    operator = make_viewer(app, browser, "operator")
    assert operator.get("/admin/service-accounts").status_code == 403
    assert operator.post("/admin/service-accounts", data={"name": "CI", "role": "admin"}).status_code == 403
    account = add(browser)
    assert operator.post(f"/admin/service-accounts/{account}/tokens", data={"label": "x"}).status_code == 403
    assert "Service Accounts" in browser.get("/admin").text


def test_a_service_account_has_a_unique_name_and_a_role(admin, sql):
    browser, _ = admin
    assert browser.post("/admin/service-accounts", data={"name": " ", "role": "viewer"}).status_code == 422
    assert browser.post("/admin/service-accounts", data={"name": "CI", "role": "owner"}).status_code == 422
    account = add(browser)
    taken = browser.post("/admin/service-accounts", data={"name": "ci", "role": "viewer"})
    assert taken.status_code == 422 and "Another service account has this name." in taken.text
    page = browser.get("/admin/service-accounts").text
    assert f'href="/admin/service-accounts/{account}"' in page and "Operator" in page

    browser.post(f"/admin/service-accounts/{account}", data={"name": "Deploys", "role": "admin"})
    row = sql.execute(
        "select display_name, role::text as role, email from users where id = %s", (account,)
    ).fetchone()
    assert row == {"display_name": "Deploys", "role": "admin", "email": None}
    actions = [
        r["action"] for r in sql.execute("select action from audit_log where action like 'service_account.%'")
    ]
    assert actions == ["service_account.create", "service_account.update"]


def test_service_accounts_are_not_people(app, admin, sql):
    browser, _ = admin
    add(browser, "Robo Admin", "admin")
    assert "Robo Admin" not in browser.get("/admin/users").text
    # The People page's role and disable routes don't reach a service account.
    robo = sql.execute("select id from users where kind = 'service'").fetchone()["id"]
    assert browser.post(f"/admin/users/{robo}/disable").status_code == 404


def test_its_tokens_act_as_it_capped_by_its_role(app, admin, sql):
    browser, _ = admin
    job = setup(browser, sql)
    account = add(browser, "CI", "operator")
    # Its role caps what a token can be given, as a person's does.
    refused = make_token(browser, account, scope="admin")
    assert refused.status_code == 422 and "up to what the role allows" in refused.text
    token = make_token(browser, account)
    ci = agent(app, token)
    assert ci.get("/api/v1").json()["token"] == {
        "label": "GitHub Actions",
        "owner": "CI",
        "scopes": ["read", "operate"],
    }

    started = call(ci, "run_job", job_id=job)
    assert started.status_code == 200, started.text
    run = sql.execute(
        "select u.display_name from runs r join users u on u.id = r.triggered_by where r.number = %s",
        (started.json()["run"],),
    ).fetchone()
    assert run["display_name"] == "CI"
    # The admin made the token, and the audit log says so.
    made = sql.execute(
        "select u.email, a.detail from audit_log a join users u on u.id = a.actor_id where a.action = 'api_token.create'"
    ).fetchone()
    assert made["email"] == "ada@example.com" and made["detail"]["owner"] == account

    # Demoting it narrows its tokens at once; disabling it ends them until it's enabled again.
    browser.post(f"/admin/service-accounts/{account}", data={"name": "CI", "role": "viewer"})
    assert call(ci, "run_job", job_id=job).status_code == 403
    browser.post(f"/admin/service-accounts/{account}", data={"name": "CI", "role": "operator"})
    browser.post(f"/admin/service-accounts/{account}/disable")
    assert ci.get("/api/v1").status_code == 401
    assert "Disabled" in browser.get("/admin/service-accounts").text
    browser.post(f"/admin/service-accounts/{account}/enable")
    assert ci.get("/api/v1").status_code == 200

    # An admin can rename a token and change its scope, up to the account's role.
    token_id = sql.execute("select id from api_tokens where user_id = %s", (account,)).fetchone()["id"]
    path = f"/admin/service-accounts/{account}/tokens/{token_id}"
    page = browser.get(f"/admin/service-accounts/{account}").text
    assert f'action="{path}#api-tokens"' in page
    assert browser.post(path, data={"label": "Deploys", "control_scope": "admin"}).status_code == 422
    browser.post(path, data={"label": "Deploys", "control_scope": "read"})
    told = ci.get("/api/v1").json()["token"]
    assert told["label"] == "Deploys" and told["scopes"] == ["read"]
    changed = sql.execute("select detail from audit_log where action = 'api_token.update'").fetchone()[
        "detail"
    ]
    assert changed["owner"] == account

    # Revoking one of its tokens ends that token only.
    browser.post(f"/admin/service-accounts/{account}/tokens/{token_id}/revoke")
    assert ci.get("/api/v1").status_code == 401
    # A person's token isn't revoked from a service account's page.
    mine = sql.execute(
        "insert into api_tokens (user_id, label, token_hash, hint, query)"
        " select id, 'Mine', '\\x01', 'abcd', true from users where email = 'ada@example.com' returning id"
    ).fetchone()["id"]
    assert browser.post(f"/admin/service-accounts/{account}/tokens/{mine}/revoke").status_code == 404
    assert (
        browser.post(f"/admin/service-accounts/{account}/tokens/{mine}", data={"label": "x"}).status_code
        == 404
    )


def test_a_viewer_service_account_only_queries_metrics(admin):
    browser, _ = admin
    account = add(browser, "Dashboards", "viewer")
    page = browser.get(f"/admin/service-accounts/{account}").text
    # There's nothing to choose: its tokens can only query metrics.
    assert 'name="query" value="on"' in page and 'value="Query Metrics" readonly' in page
    assert 'name="control_scope" value=""' in page and 'type="checkbox" name="query"' not in page
    assert make_token(browser, account, scope="read").status_code == 422
    assert make_token(browser, account, scope="", query=True).startswith("duckbuild_")
