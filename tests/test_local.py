"""Local environments: developers' own setup, and the profiles.yml they download."""

import re

import yaml

from duck_wrangler import ingest, local, runs
from tests.authenticator import Authenticator
from tests.conftest import ORIGIN
from tests.test_environments import ENV
from tests.test_ingest import FLIGHTS, add_connection, env_row
from tests.test_portable import export, upload
from tests.test_reconcile import seen_share
from tests.test_worker import make_env, make_job

LOCAL = {
    "kind": "local",
    "name": "Local development",
    "slug": "local",
    "target_database": "dbt_dev",
    "dbt_schema": "",
    "dbt_version": "",
    "threads": "8",
    "targets_form": "1",
    "md_target_on": "on",
    "md_target": "md",
    "file_target_on": "on",
    "file_target": "local",
    "default_target": "md",
}
SHARE_URL = "md:_share/ingest/6f1c9a2e-1b5d-4c3e-8a7f-2d9e0b4c5a61"


def with_raw_data(browser, sql):
    """A flights environment whose share's URL reconcile has read, and a local environment reading it."""
    add_connection(browser)
    browser.post("/projects/main/environments", data=FLIGHTS)
    created = browser.post("/projects/main/environments", data=LOCAL, follow_redirects=False)
    assert created.status_code == 303, created.text
    sql.execute("update environment_shares set url = %s where name = 'ingest'", (SHARE_URL,))
    return env_row(sql, "local")


def test_a_local_environment_has_no_connection_and_generates_the_developers_profile(admin, sql):
    browser, _ = admin
    env = with_raw_data(browser, sql)
    assert (env["kind"], env["connection_id"], env["threads"]) == ("local", None, 8)
    assert (env["md_target"], env["file_target"], env["default_target"]) == ("md", "local", "md")

    response = browser.get("/local/profiles.yml")
    assert response.status_code == 200
    assert response.headers["content-disposition"] == 'attachment; filename="profiles.yml"'
    text = response.text
    assert text.startswith(
        "# dbt profile for Main, from Duck Wrangler's Local development local environment."
    )
    assert "MOTHERDUCK_TOKEN" in text and "token" not in yaml.safe_load(text)["main"]
    # Named for the project until a run reads dbt_project.yml.
    profile = yaml.safe_load(text)
    attach = [{"path": SHARE_URL, "alias": "ingest", "read_only": True}]
    assert profile == {
        "main": {
            "target": "md",
            "outputs": {
                "md": {"type": "duckdb", "path": "md:dbt_dev", "threads": 8, "attach": attach},
                "local": {"type": "duckdb", "path": "dbt_dev.duckdb", "threads": 8, "attach": attach},
            },
        }
    }

    page = browser.get("/local").text
    assert "Local environment" in page and "create database if not exists &#34;dbt_dev&#34;;" in page
    assert "<code>*.duckdb</code>" in page and "New job" not in page
    # It's listed in its project, and has no jobs or runs.
    assert "Each developer's own" in browser.get("/environments").text
    assert browser.get("/local/jobs/new").status_code == 404
    assert "Local development" not in browser.get("/").text

    # The flights environment lists it as a reader.
    assert "by developers, none listed yet" in browser.get("/ingest").text


def test_the_profile_follows_the_settings(admin, sql, worker, keys):
    browser, _ = admin
    env = with_raw_data(browser, sql)
    built = local.build(sql, env)
    assert not built["profile_known"] and built["profile_name"] == "main"

    # A run reads the profile name dbt_project.yml gives, and the download uses it from then on.
    runs.enqueue_job(sql, make_job(sql, make_env(sql, keys, slug="ci")), "manual")
    worker.run_once()
    assert sql.execute("select dbt_profile from projects where slug = 'main'").fetchone()["dbt_profile"] == (
        "analytics"
    )
    built = local.build(sql, env_row(sql, "local"))
    assert built["profile_known"] and list(yaml.safe_load(built["entry"])) == ["analytics"]
    # The deployed environment's dbt version is the advice, unless the local environment names one.
    assert [d["version"] for d in built["deployed"]] == ["2.0.0"]

    # Only the DuckDB file target, as the default, with a schema; and a share attached by hand by name.
    browser.post(
        "/local",
        data={
            **LOCAL,
            "md_target_on": "",
            "dbt_schema": "dev",
            "dbt_version": "2.0.11",
            "default_target": "md",
            "attach_alias": "lookups",
            "attach_source": "md:ingest",
        },
    )
    env = env_row(sql, "local")
    assert (env["md_target"], env["default_target"]) == (None, "file")
    built = local.build(sql, env)
    outputs = yaml.safe_load(built["entry"])["analytics"]
    assert outputs["target"] == "local" and list(outputs["outputs"]) == ["local"]
    out = outputs["outputs"]["local"]
    assert out["schema"] == "dev" and [a["path"] for a in out["attach"]] == [SHARE_URL, SHARE_URL]
    assert built["create_database"] is None and built["dbt_version"] == "2.0.11"

    # Without a target, or with two of one name, it won't save.
    off = browser.post("/local", data={**LOCAL, "md_target_on": "", "file_target_on": ""})
    assert off.status_code == 422 and "Turn on at least one target." in off.text
    same = browser.post("/local", data={**LOCAL, "file_target": "md"})
    assert same.status_code == 422 and "different names" in same.text


def test_without_a_share_url_the_profile_says_what_to_do(admin, sql):
    browser, _ = admin
    env = with_raw_data(browser, sql)
    sql.execute("update environment_shares set url = null")
    built = local.build(sql, env)
    assert "md:ingest" in built["entry"]
    assert any("Run a reconcile check on Main" in n for n in built["notes"])


def test_developers_are_granted_the_raw_data(admin, sql, worker):
    browser, _ = admin
    with_raw_data(browser, sql)
    browser.post("/projects/main/environments", data=ENV)
    added = browser.post("/local/developers", data={"grantee_type": "role", "grantee": "developers"})
    assert added.status_code == 200 and "developers" in added.text
    assert (
        browser.post("/local/developers", data={"grantee_type": "role", "grantee": "developers"}).status_code
        == 422
    )

    flights = ingest.flights_environment(sql, env_row(sql, "ingest")["id"])
    assert sorted((g["grantee_type"], g["grantee"]) for g in ingest.derived_grants(sql, flights)) == [
        ("role", "developers"),
        ("user", "prod_sa"),
    ]

    accounts = {
        "md_flights_sa_token_wxyz": {
            "databases": ["ingest"],
            "shares": [{**seen_share("ingest", "ingest"), "url": SHARE_URL.replace("6f1c", "7a2d")}],
        },
        "md_secret_token_abcd": {"databases": ["analytics_prod"], "shares": []},
    }
    worker.read_account = lambda token, work_dir, username=None: accounts[token]
    browser.post("/projects/main/environments/reconcile")
    worker.process_reconcile()
    plan = sql.execute("select * from reconcile_plans order by id desc").fetchone()
    assert sorted(o["summary"] for o in plan["operations"]) == [
        "Grant read on ingest to role developers",
        "Grant read on ingest to user prod_sa",
    ]
    # The read records the share's URL for developers' profiles.
    assert sql.execute("select url from environment_shares where name = 'ingest'").fetchone()["url"] == (
        SHARE_URL.replace("6f1c", "7a2d")
    )

    # Once granted, removing the developers revokes their grant.
    accounts["md_flights_sa_token_wxyz"]["shares"][0]["grants"] = [
        ["role", "developers"],
        ["user", "prod_sa"],
    ]
    developer = sql.execute("select id from environment_developers").fetchone()["id"]
    browser.post(f"/local/developers/{developer}/delete")
    browser.post("/projects/main/environments/reconcile")
    worker.process_reconcile()
    plan = sql.execute("select * from reconcile_plans order by id desc").fetchone()
    assert [o["summary"] for o in plan["operations"]] == ["Revoke read on ingest from role developers"]


def test_operators_can_download_the_profile_and_viewers_are_not_offered_it(app, admin, sql):
    browser, _ = admin
    with_raw_data(browser, sql)
    page = browser.post("/admin/users/invite", data={"email": "grace@example.com", "role": "operator"})
    path = re.search(r'value="(http://testserver/invite/[^"]+)"', page.text).group(1).removeprefix(ORIGIN)
    viewer = app.browser()
    app.register(viewer, f"{path}/options", {"display_name": "Grace"}, Authenticator(ORIGIN))

    # The environment's page, its profile and the account page's setup are for developers; editing is for admins.
    page = viewer.get("/local")
    assert (
        page.status_code == 200
        and "Download profiles.yml" in page.text
        and 'href="/local/edit"' not in page.text
    )
    assert viewer.get("/local/edit").status_code == 403
    assert viewer.get("/local/profiles.yml").status_code == 200
    account = viewer.get("/account").text
    assert "Develop Main locally" in account and 'href="/local/profiles.yml"' in account
    # Viewers don't build the project, so they get neither.
    page = browser.post("/admin/users/invite", data={"email": "lin@example.com", "role": "viewer"})
    path = re.search(r'value="(http://testserver/invite/[^"]+)"', page.text).group(1).removeprefix(ORIGIN)
    reader = app.browser()
    app.register(reader, f"{path}/options", {"display_name": "Lin"}, Authenticator(ORIGIN))
    assert reader.get("/local/profiles.yml").status_code == 403
    assert "Develop Main locally" not in reader.get("/account").text
    # Only a local environment has a profile to download.
    assert browser.get("/ingest/profiles.yml").status_code == 404
    assert app.browser().get("/local/profiles.yml", follow_redirects=False).status_code in (302, 303)


def test_owned_databases_cant_be_added_to_a_local_environment(admin, sql):
    browser, _ = admin
    with_raw_data(browser, sql)
    assert browser.post("/local/owned/databases", data={"name": "extra"}).status_code == 404
    page = browser.get("/local/edit/databases").text
    assert "Developers" in page and "Databases it owns" not in page


def test_export_and_import_keep_a_local_environment(admin, sql):
    browser, _ = admin
    with_raw_data(browser, sql)
    browser.post("/local/developers", data={"grantee_type": "user", "grantee": "ada@example.com"})
    doc = export(browser)
    exported = next(e for e in doc["environments"] if e["slug"] == "local")
    assert exported["connection"] is None and exported["developers"] == [
        {"type": "user", "grantee": "ada@example.com"}
    ]
    assert exported["md_target"] == "md" and exported["threads"] == 8
    response = upload(browser, doc, slug="copy", name="Copy")
    assert response.status_code == 200, response.text
    copy = export(browser, "copy")
    for d in (doc, copy):
        del d["exported_at"], d["project"]["slug"], d["project"]["name"]
    assert copy == doc
