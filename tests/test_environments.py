from duckbuild import sealing


def reads(*rows: tuple[str, str, str] | str) -> dict[str, list[str]]:
    """A dbt environment form's source database rows: what each reads (a flights environment's id, history or
    database), with a database's source and alias."""
    full = [(r, "", "") if isinstance(r, str) else r for r in rows]
    return {
        "read_reads": [r[0] for r in full],
        "read_db": [r[1] for r in full],
        "read_alias": [r[2] for r in full],
    }


ENV = {
    "name": "Production",
    "slug": "prod",
    "ref_kind": "release",
    "ref_name": "",
    "connection_id": "1",
    "target_database": "analytics_prod",
    "dbt_target": "prod",
    "dbt_version": "2.0.0",
    # Reads nothing: a test that reads a flights environment names it, as the form does.
    **reads(),
}


def sources_of(sql, slug="prod"):
    return [
        (r["reads"], r["source"], r["alias"])
        for r in sql.execute(
            "select s.reads, s.source, s.alias from environment_sources s join environments e"
            " on e.id = s.environment_id where e.slug = %s order by s.position",
            (slug,),
        )
    ]


def test_create_environment(admin, sql):
    browser, _ = admin
    response = browser.post("/projects/main/environments", data=ENV, follow_redirects=False)
    assert response.status_code == 303, response.text
    assert response.headers["location"] == "/prod?reconcile=1"

    env = sql.execute(
        "select e.ref_name, p.slug as project, c.service_account from environments e"
        " join projects p on p.id = e.project_id join connections c on c.id = e.connection_id"
    ).fetchone()
    assert env == {"ref_name": None, "project": "main", "service_account": "prod_sa"}

    page = browser.get("/main/prod/settings").text
    assert 'action="/prod"' in page and "md_secret_token" not in page

    actions = [r["action"] for r in sql.execute("select action from audit_log order by id")]
    assert actions[-1] == "environment.create"


def test_new_connection_from_the_environment_form_joins_the_shared_list(admin, sql, keys):
    browser, _ = admin
    new = {
        "connection_id": "new",
        "new_name": "Acme prod",
        "new_organization": "Acme",
        "new_service_account": "acme_sa",
        "new_token": "md_acme_token_wxyz",
    }
    response = browser.post("/projects/main/environments", data={**ENV, **new}, follow_redirects=False)
    assert response.status_code == 303, response.text
    row = sql.execute(
        "select c.name, c.organization, s.sealed from connections c join secrets s on s.id = c.token_secret_id"
        " where c.name = 'Acme prod'"
    ).fetchone()
    assert row["organization"] == "Acme"
    assert sealing.open_sealed(keys.private, bytes(row["sealed"])) == "md_acme_token_wxyz"
    assert "Acme prod" in browser.get("/admin/connections").text

    # Another environment picks it from the list instead of entering it again.
    other = sql.execute("select id from connections where name = 'Acme prod'").fetchone()["id"]
    browser.post(
        "/projects/main/environments",
        data={**ENV, "slug": "stage", "name": "Stage", "connection_id": str(other)},
    )
    assert (
        sql.execute("select count(*) as n from environments where connection_id = %s", (other,)).fetchone()[
            "n"
        ]
        == 2
    )

    # A new connection with a name that's taken saves nothing, not even the environment.
    clash = browser.post("/projects/main/environments", data={**ENV, **new, "slug": "third"})
    assert clash.status_code == 422 and "Another connection uses this name." in clash.text
    assert sql.execute("select count(*) as n from environments").fetchone()["n"] == 2


def test_unsealable_new_token_saves_nothing(app, admin, sql):
    from dataclasses import replace

    browser, _ = admin
    app.client.app.state.settings = replace(app.client.app.state.settings, secrets_public_key=None)
    bad = browser.post(
        "/projects/main/environments",
        data={
            **ENV,
            "connection_id": "new",
            "new_name": "X",
            "new_service_account": "x",
            "new_token": "md_nope",
        },
    )
    assert bad.status_code == 422 and "DUCKBUILD_SECRETS_PUBLIC_KEY" in bad.text
    assert sql.execute("select count(*) as n from environments").fetchone()["n"] == 0


def test_invalid_environment_is_rejected(admin, sql):
    browser, _ = admin
    bad = {**ENV, "slug": "Prod!", "ref_kind": "branch", "ref_name": "", "dbt_version": "latest"}
    response = browser.post("/projects/main/environments", data=bad)
    assert response.status_code == 422
    assert "Enter a branch or tag name." in response.text
    assert "A version such as 2.0.11." in response.text
    assert sql.execute("select count(*) as n from environments").fetchone()["n"] == 0
    for name, what in (
        ("my_db", "MotherDuck&#39;s default database"),
        ("duckbuild", "where Duckbuild copies run"),
    ):
        protected = browser.post("/projects/main/environments", data={**ENV, "target_database": name})
        assert protected.status_code == 422 and what in protected.text


def test_duplicate_slug(admin):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    response = browser.post("/projects/main/environments", data=ENV)
    assert response.status_code == 422
    assert "Another environment in this project uses this slug." in response.text


def test_edit_records_changes(admin, sql):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    browser.post("/main/prod", data={**ENV, "target_database": "analytics_main"})
    entry = sql.execute("select detail from audit_log where action = 'environment.update'").fetchone()
    assert entry["detail"] == {"target_database": {"from": "analytics_prod", "to": "analytics_main"}}


def test_source_databases_are_set_on_the_environment_form(admin, sql):
    browser, _ = admin
    share = "md:_share/ingest/0b8a3c9e-6f0f-4d4e-9a52-3f1d0c2b7a11"
    # A flights row names its flights environment.
    unnamed = browser.post("/projects/main/environments", data={**ENV, **reads("")})
    assert unnamed.status_code == 422 and "needs a flights environment chosen" in unnamed.text
    created = browser.post(
        "/projects/main/environments",
        data={**ENV, **reads(("database", "md:lookups", "lookups"), ("database", share, "ingest"))},
        follow_redirects=False,
    )
    assert created.status_code == 303, created.text
    assert sources_of(sql) == [("database", "md:lookups", "lookups"), ("database", share, "ingest")]
    form = browser.get("/main/prod/settings").text
    assert 'name="read_alias" value="ingest"' in form and f'value="{share}"' in form

    # Every problem is listed at once, and nothing is saved.
    bad = browser.post(
        "/main/prod",
        data={
            **ENV,
            **reads(
                ("database", share, "ingest"),
                ("database", "md:other", "ingest"),
                ("database", "s3://x", "Bad"),
            ),
        },
    )
    assert bad.status_code == 422 and "two source databases called ingest" in bad.text
    assert "reads md:&lt;database&gt; or a share URL" in bad.text
    assert len(sources_of(sql)) == 2

    # Saving the form makes the environment read exactly its rows, in order; none reads nothing.
    browser.post(
        "/main/prod",
        data={**ENV, **reads(("database", share, "ingest"), ("database", "md:lookups", "lookups"))},
    )
    assert sources_of(sql) == [("database", share, "ingest"), ("database", "md:lookups", "lookups")]
    browser.post("/main/prod", data={k: v for k, v in ENV.items() if not k.startswith("read_")})
    assert sources_of(sql) == []
    actions = [
        r["action"] for r in sql.execute("select action from audit_log where action = 'environment.sources'")
    ]
    assert len(actions) == 3, "created, then changed twice"
    # The Databases tab doesn't edit them.
    assert 'name="read_alias"' not in browser.get("/main/prod/settings/databases").text


def test_delete_requires_typed_slug(admin, sql):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    browser.post("/main/prod/delete", data={"confirm": "nope"})
    assert sql.execute("select count(*) as n from environments").fetchone()["n"] == 1
    browser.post("/main/prod/delete", data={"confirm": "prod"})
    assert sql.execute("select count(*) as n from environments").fetchone()["n"] == 0
    # The connection and its token stay for other environments.
    assert sql.execute("select count(*) as n from connections").fetchone()["n"] == 1


def test_signed_out_and_htmx_redirects(app):
    browser = app.browser()
    assert browser.get("/main/prod", follow_redirects=False).headers["location"] == "/login?next=/main/prod"
    response = browser.post("/main/prod", data={"name": "x"}, headers={"HX-Request": "true"})
    assert response.status_code == 401 and response.headers["HX-Redirect"].startswith("/login")


def test_branding_sets_name_and_accent(admin):
    browser, _ = admin
    assert browser.post("/admin/branding", data={"name": ""}).status_code == 422
    browser.post("/admin/branding", data={"name": "Acme Data"})
    assert (
        browser.post("/admin/branding/accent", data={"accent_color": "javascript:alert(1)"}).status_code
        == 422
    )
    assert browser.post("/admin/branding/accent", data={"accent_color": "#FF6600"}).text.startswith("Saved.")
    page = browser.get("/environments").text
    assert "--accent: #ff6600" in page and "Acme Data" in page


def test_environment_page_only_shows_and_editing_has_tabs(app, admin, sql):
    from tests.test_runs_web import make_viewer

    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    browser.post("/main/prod", data={**ENV, **reads(("database", "md:raw", "ingest"))})
    browser.post("/main/prod/recipients", data={"email": "team@example.com"})

    for tab, marker in [
        ("settings", 'action="/prod"'),
        ("settings/databases", 'action="/prod/owned/databases"'),
        ("settings/alerts", 'action="/prod/recipients"'),
    ]:
        response = browser.get(f"/main/prod/{tab}")
        assert (
            response.status_code == 200 and marker in response.text and 'aria-current="page"' in response.text
        )

    operator = make_viewer(app, browser, "operator")
    # Operators see an environment's overview, and edit alert recipients from a job's alerts tab.
    seen = operator.get("/main/prod")
    assert seen.status_code == 200 and 'href="/prod/settings' not in seen.text
    assert operator.get("/main/prod/settings/alerts").status_code == 403
    assert operator.get("/main/prod/settings").status_code == 403
    assert make_viewer(app, browser).get("/main/prod/settings/alerts").status_code == 403


def test_schema_is_optional_and_checked(admin, sql):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    assert sql.execute("select dbt_schema from environments").fetchone()["dbt_schema"] is None

    browser.post("/main/prod", data={**ENV, "dbt_schema": "prod"})
    assert sql.execute("select dbt_schema from environments").fetchone()["dbt_schema"] == "prod"
    bad = browser.post("/main/prod", data={**ENV, "dbt_schema": "prod; drop"})
    assert bad.status_code == 422 and "A schema name" in bad.text


def test_saving_database_settings_prompts_for_reconcile(admin, sql):
    browser, _ = admin
    created = browser.post("/projects/main/environments", data=ENV, follow_redirects=False)
    assert created.headers["location"] == "/prod?reconcile=1"
    page = browser.get(created.headers["location"]).text
    assert "the reconcile plan is applied" in page
    assert 'action="/projects/main/environments/reconcile"' in page
    assert "the reconcile plan is applied" not in browser.get("/prod").text

    # A new branch is nothing reconcile carries; a new database is.
    branch = browser.post(
        "/prod", data={**ENV, "ref_kind": "branch", "ref_name": "main"}, follow_redirects=False
    )
    assert branch.headers["location"] == "/prod/settings"
    moved = browser.post("/prod", data={**ENV, "target_database": "analytics"}, follow_redirects=False)
    assert moved.headers["location"] == "/prod/settings?reconcile=1"
    assert "the reconcile plan is applied" in browser.get(moved.headers["location"]).text

    owned = browser.post("/main/prod/owned/databases", data={"name": "analytics_extra"})
    assert "the reconcile plan is applied" in owned.text


def test_a_source_database_without_an_alias_takes_its_name(admin, sql):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    share = "md:_share/lookups/0b8a3c9e-6f0f-4d4e-9a52-3f1d0c2b7a11"
    browser.post("/prod", data={**ENV, **reads(("database", "md:Raw_Data", ""), ("database", share, ""))})
    assert sources_of(sql) == [("database", "md:Raw_Data", "raw_data"), ("database", share, "lookups")]
    # A new row comes from the template.
    form = browser.get("/projects/main/environments/new").text
    assert "<template data-row-template>" in form and 'name="read_reads"' in form


def test_an_environments_slug_is_fixed_once_created(admin, sql):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    saved = browser.post("/prod", data={**ENV, "slug": "production", "name": "Live"}, follow_redirects=False)
    assert saved.headers["location"] == "/prod/settings"
    row = sql.execute("select slug, name from environments").fetchone()
    assert (row["slug"], row["name"]) == ("prod", "Live")
    form = browser.get("/prod/settings").text
    assert '<input id="slug" value="prod" readonly' in form and 'name="slug"' not in form


def test_a_project_has_one_production_and_marking_another_moves_it(admin, sql):
    browser, _ = admin
    new = browser.get("/projects/main/environments/new").text
    assert 'name="production" checked' in new  # The project has none yet.
    browser.post("/projects/main/environments", data={**ENV, "production": "on"})
    assert 'name="production" checked' not in browser.get("/projects/main/environments/new").text
    staging = {**ENV, "name": "Staging", "slug": "staging", "target_database": "analytics_staging"}
    browser.post("/projects/main/environments", data=staging)
    edit = browser.get("/main/staging/settings").text
    assert "Replaces Production." in edit
    browser.post("/main/staging", data={**staging, "production": "on"})
    rows = sql.execute("select slug from environments where production").fetchall()
    assert rows == [{"slug": "staging"}]
    # Only a dbt environment can be production.
    browser.post(
        "/projects/main/environments",
        data={"kind": "local", "name": "Local", "slug": "local", "production": "on", "ref_kind": "release"},
    )
    assert sql.execute("select production from environments where slug = 'local'").fetchone() in (
        None,
        {"production": False},
    )
