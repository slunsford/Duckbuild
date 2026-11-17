from duck_wrangler import sealing

ENV = {
    "name": "Production",
    "slug": "prod",
    "ref_kind": "release",
    "ref_name": "",
    "service_account": "prod_sa",
    "target_database": "analytics_prod",
    "dbt_target": "prod",
    "dbt_version": "2.0.0",
}


def test_create_environment_seals_token(admin, sql, keys):
    browser, _ = admin
    response = browser.post(
        "/environments", data={**ENV, "token": "md_secret_token_abcd"}, follow_redirects=False
    )
    assert response.status_code == 303, response.text
    assert response.headers["location"] == "/environments/prod"

    env = sql.execute(
        "select e.ref_name, s.sealed, s.hint from environments e join secrets s on s.id = e.token_secret_id"
    ).fetchone()
    assert env["ref_name"] is None
    assert env["hint"] == "abcd"
    assert sealing.open_sealed(keys.private, bytes(env["sealed"])) == "md_secret_token_abcd"

    page = browser.get("/environments/prod").text
    assert "abcd" in page and "md_secret_token" not in page

    actions = [r["action"] for r in sql.execute("select action from audit_log order by id")]
    assert actions[-2:] == ["environment.create", "environment.token.set"]


def test_replacing_token_removes_old_secret(admin, sql):
    browser, _ = admin
    browser.post("/environments", data={**ENV, "token": "md_first_token_1111"})
    browser.post("/environments/prod", data={**ENV, "token": "md_second_token_2222"})
    hints = [r["hint"] for r in sql.execute("select hint from secrets")]
    assert hints == ["2222"]


def test_invalid_environment_is_rejected(admin, sql):
    browser, _ = admin
    bad = {**ENV, "slug": "Prod!", "ref_kind": "branch", "ref_name": "", "dbt_version": "latest"}
    response = browser.post("/environments", data=bad)
    assert response.status_code == 422
    assert "Enter a branch or tag name." in response.text
    assert "A version such as 2.0.11, or leave it empty." in response.text
    assert sql.execute("select count(*) as n from environments").fetchone()["n"] == 0


def test_duplicate_slug(admin):
    browser, _ = admin
    browser.post("/environments", data=ENV)
    response = browser.post("/environments", data=ENV)
    assert response.status_code == 422
    assert "Another environment uses this slug." in response.text


def test_edit_records_changes(admin, sql):
    browser, _ = admin
    browser.post("/environments", data=ENV)
    browser.post("/environments/prod", data={**ENV, "target_database": "analytics_main"})
    entry = sql.execute("select detail from audit_log where action = 'environment.update'").fetchone()
    assert entry["detail"] == {"target_database": {"from": "analytics_prod", "to": "analytics_main"}}


def test_attachments_via_htmx(admin, sql):
    browser, _ = admin
    browser.post("/environments", data=ENV)
    htmx = {"HX-Request": "true"}
    share = "md:_share/ingest/0b8a3c9e-6f0f-4d4e-9a52-3f1d0c2b7a11"

    response = browser.post(
        "/environments/prod/attachments", data={"alias": "ingest", "source": share}, headers=htmx
    )
    assert response.status_code == 200
    assert 'id="attachments"' in response.text and "<html" not in response.text

    duplicate = browser.post(
        "/environments/prod/attachments", data={"alias": "ingest", "source": "md:other"}, headers=htmx
    )
    assert duplicate.status_code == 422 and "already in use" in duplicate.text

    bad = browser.post(
        "/environments/prod/attachments", data={"alias": "x", "source": "s3://bucket"}, headers=htmx
    )
    assert bad.status_code == 422

    attachment = sql.execute("select id from environment_attachments").fetchone()
    browser.post(f"/environments/prod/attachments/{attachment['id']}/delete", headers=htmx)
    assert sql.execute("select count(*) as n from environment_attachments").fetchone()["n"] == 0


def test_delete_requires_typed_slug(admin, sql):
    browser, _ = admin
    browser.post("/environments", data={**ENV, "token": "md_secret_token_abcd"})
    browser.post("/environments/prod/delete", data={"confirm": "nope"})
    assert sql.execute("select count(*) as n from environments").fetchone()["n"] == 1
    browser.post("/environments/prod/delete", data={"confirm": "prod"})
    assert sql.execute("select count(*) as n from environments").fetchone()["n"] == 0
    assert sql.execute("select count(*) as n from secrets").fetchone()["n"] == 0


def test_signed_out_and_htmx_redirects(app):
    browser = app.browser()
    assert (
        browser.get("/environments/prod", follow_redirects=False).headers["location"]
        == "/login?next=/environments/prod"
    )
    response = browser.post(
        "/environments/prod/attachments",
        data={"alias": "a", "source": "md:b"},
        headers={"HX-Request": "true"},
    )
    assert response.status_code == 401 and response.headers["HX-Redirect"].startswith("/login")


def test_branding_sets_accent(admin):
    browser, _ = admin
    response = browser.post(
        "/admin/branding",
        data={
            "name": "Acme Data",
            "accent_color": "#ff6600",
            "logo_url": "javascript:alert(1)",
            "favicon_url": "",
            "sender_address": "",
        },
    )
    assert response.status_code == 422
    browser.post(
        "/admin/branding",
        data={
            "name": "Acme Data",
            "accent_color": "#ff6600",
            "logo_url": "",
            "favicon_url": "",
            "sender_address": "",
        },
    )
    page = browser.get("/environments").text
    assert "--accent: #ff6600" in page and "Acme Data" in page


def test_environment_page_only_shows_and_editing_has_tabs(app, admin, sql):
    from tests.test_runs_web import make_viewer

    browser, _ = admin
    browser.post("/environments", data={**ENV, "token": "md_secret_token_abcd"})
    browser.post("/environments/prod/attachments", data={"alias": "ingest", "source": "md:raw"})
    browser.post("/environments/prod/recipients", data={"email": "team@example.com"})

    page = browser.get("/environments/prod").text
    # Values are shown, but nothing on the page changes them.
    assert "ending in <code>abcd</code>" in page and "md:raw" in page and "team@example.com" in page
    for action in ("/attachments", "/recipients"):
        assert f'action="/environments/prod{action}' not in page

    for tab, marker in [
        ("edit", 'action="/environments/prod"'),
        ("edit/databases", 'action="/environments/prod/attachments"'),
        ("edit/alerts", 'action="/environments/prod/recipients"'),
    ]:
        response = browser.get(f"/environments/prod/{tab}")
        assert (
            response.status_code == 200 and marker in response.text and 'aria-current="page"' in response.text
        )

    operator = make_viewer(app, browser, "operator")
    assert operator.get("/environments/prod/edit/alerts").status_code == 200
    assert operator.get("/environments/prod/edit").status_code == 403
    assert make_viewer(app, browser).get("/environments/prod/edit/alerts").status_code == 403


def test_schema_is_optional_and_checked(admin, sql):
    browser, _ = admin
    browser.post("/environments", data=ENV)
    assert sql.execute("select dbt_schema from environments").fetchone()["dbt_schema"] is None
    assert "(dbt's default schema)" in browser.get("/environments/prod").text

    browser.post("/environments/prod", data={**ENV, "dbt_schema": "prod"})
    assert sql.execute("select dbt_schema from environments").fetchone()["dbt_schema"] == "prod"
    bad = browser.post("/environments/prod", data={**ENV, "dbt_schema": "prod; drop"})
    assert bad.status_code == 422 and "A schema name" in bad.text


def test_token_is_set_and_rotated_from_the_environment_form(app, admin, sql, keys):
    from dataclasses import replace

    browser, _ = admin
    browser.post("/environments", data=ENV)
    form = browser.get("/environments/prod/edit").text
    assert (
        "Rotate token" not in form and 'for="token">Service account token</label>' in form
    )  # Not set: field shown.
    assert "/edit/token" not in form  # There's no separate Token tab any more.

    # Saving with the field filled seals it; the other fields save in the same request.
    browser.post("/environments/prod", data={**ENV, "name": "Production 2", "token": "md_secret_token_abcd"})
    env = sql.execute("select name, token_secret_id from environments").fetchone()
    assert env["name"] == "Production 2" and env["token_secret_id"] is not None
    form = browser.get("/environments/prod/edit").text
    assert (
        '<details class="rotate">' in form
        and "Rotate token" in form
        and "ending in <code>abcd</code>" in form
    )
    assert "md_secret_token" not in form

    # Leaving it blank keeps the token; filling it rotates it and drops the old secret.
    first = env["token_secret_id"]
    browser.post("/environments/prod", data={**ENV})
    assert sql.execute("select token_secret_id from environments").fetchone()["token_secret_id"] == first
    browser.post("/environments/prod", data={**ENV, "token": "md_rotated_token_wxyz"})
    current = sql.execute("select token_secret_id from environments").fetchone()["token_secret_id"]
    assert (
        current != first
        and sql.execute("select count(*) as n from secrets where id = %s", (first,)).fetchone()["n"] == 0
    )
    assert (
        sealing.open_sealed(
            keys.private,
            bytes(sql.execute("select sealed from secrets where id = %s", (current,)).fetchone()["sealed"]),
        )
        == "md_rotated_token_wxyz"
    )

    # A token that can't be sealed saves nothing, and the field stays open beside its error.
    app.client.app.state.settings = replace(app.client.app.state.settings, secrets_public_key=None)
    bad = browser.post("/environments/prod", data={**ENV, "name": "Renamed", "token": "md_nope"})
    assert (
        bad.status_code == 422
        and '<details class="rotate" open>' in bad.text
        and "DUCK_WRANGLER_SECRETS_PUBLIC_KEY" in bad.text
    )
    assert sql.execute("select name from environments").fetchone()["name"] == "Production"  # Not "Renamed".
