"""Local development: developers' own setup, and the profiles.yml they download."""

import re

import yaml

from duckbuild import ingest, local, runs
from duckbuild.worker import checks as check_work
from duckbuild.worker.errors import RunError
from tests.authenticator import Authenticator
from tests.conftest import ORIGIN
from tests.test_environments import ENV
from tests.test_ingest import FLIGHTS, add_connection, env_row, reading
from tests.test_portable import export, upload
from tests.test_reconcile import seen_share
from tests.test_runs_web import make_viewer
from tests.test_worker import make_env, make_job

INGEST = "ingest flights environment"


def named(sql, data):
    """The form's fields with the ingest flights environment's id where targets() left INGEST."""
    if INGEST not in data.get("source_reads", []):
        return data
    row = sql.execute("select id from environments where slug = 'ingest'").fetchone()
    return {**data, "source_reads": [str(row["id"]) if r == INGEST else r for r in data["source_reads"]]}


def targets(*rows, default=0):
    """The form's fields for these targets. Each reads the ingest flights environment unless it has `sources`, and
    a source of {} reads it too: named() puts in its id."""
    blank = {"builds": "motherduck", "db": "dbt_dev", "schema": ""}
    no_source = {"reads": INGEST, "db": "", "file": "", "alias": ""}
    sources = [
        {"target": str(i), **no_source, **s} for i, row in enumerate(rows) for s in row.get("sources", [{}])
    ]
    rows = [{"key": str(i), **blank, **row} for i, row in enumerate(rows)]
    return {
        "target_default": str(default),
        **{f"target_{k}": [row[k] for row in rows] for k in ("key", "name", *blank)},
        **{f"source_{k}": [s[k] for s in sources] for k in ("target", *no_source)},
    }


MD = {"name": "md"}
FILE = {"name": "local", "builds": "file"}
TAB = "/admin/projects/main/local"
PROFILE = "/projects/main/profiles.yml"
LOCAL = {
    "threads": "8",
    **targets(MD, FILE),
}
SHARE_URL = "md:_share/ingest/6f1c9a2e-1b5d-4c3e-8a7f-2d9e0b4c5a61"


def with_raw_data(browser, sql):
    """A flights environment whose share's URL reconcile has read, and a project's targets reading it. Returns the
    project's id."""
    add_connection(browser)
    browser.post("/projects/main/environments", data=FLIGHTS)
    created = browser.post(TAB, data=named(sql, LOCAL), follow_redirects=False)
    assert created.status_code == 303, created.text
    sql.execute("update environment_shares set url = %s where name = 'ingest'", (SHARE_URL,))
    return env_row(sql, "ingest")["project_id"]


def test_a_projects_settings_generate_the_developers_profile(admin, sql):
    browser, _ = admin
    assert "Set Up Local Development" in browser.get(TAB).text and browser.get(PROFILE).status_code == 404
    project_id = with_raw_data(browser, sql)
    assert local.settings(sql, project_id)["threads"] == 8
    assert [(t["name"], t["is_default"]) for t in ingest.targets(sql, project_id)] == [
        ("md", True),
        ("local", False),
    ]

    response = browser.get(PROFILE)
    assert response.status_code == 200
    assert response.headers["content-disposition"] == 'attachment; filename="profiles.yml"'
    text = response.text
    assert text.startswith("# dbt profile for Main, from Duckbuild.")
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

    page = browser.get(TAB).text
    assert "Set Up Local" not in page and "create database if not exists dbt_dev;" in page
    assert "<code>*.duckdb</code> and <code>*.duckdb.wal</code>" in page


def test_the_profile_follows_the_settings(admin, sql, worker, keys):
    browser, _ = admin
    project_id = with_raw_data(browser, sql)
    built = local.build(sql, project_id)
    assert not built["profile_known"] and built["profile_name"] == "main"
    # A name set by hand is used until then.
    browser.post(TAB, data=named(sql, {**LOCAL, "profile_name": "warehouse"}))
    built = local.build(sql, project_id)
    assert built["profile_known"] and list(yaml.safe_load(built["entry"])) == ["warehouse"]
    assert 'name="profile_name" type="text" value="warehouse"' in browser.get(TAB).text

    # A run reads the profile name dbt_project.yml gives, and the download uses it from then on.
    runs.enqueue_job(sql, make_job(sql, make_env(sql, keys, slug="ci")), "manual")
    worker.run_once()
    assert sql.execute("select dbt_profile from projects where slug = 'main'").fetchone()["dbt_profile"] == (
        "analytics"
    )
    built = local.build(sql, project_id)
    assert built["profile_known"] and list(yaml.safe_load(built["entry"])) == ["analytics"]
    assert 'name="profile_name" type="text" value="analytics"' in browser.get(TAB).text
    # Developers install the dbt version production uses. Without one, they see what each environment uses.
    assert [d["version"] for d in built["deployed"]] == ["2.0.0"] and built["dbt_version"] is None
    assert "The project's environments use" in browser.get(TAB).text
    sql.execute("update environments set production = true where slug = 'ci'")
    assert local.build(sql, project_id)["dbt_version"] == "2.0.0"
    assert "<code>2.0.0</code>, the version production uses." in browser.get(TAB).text

    # Only a DuckDB file target, with a schema; and a share added by name, beside the raw data.
    lookups = {"reads": "database", "db": "md:ingest", "alias": "lookups"}
    browser.post(
        TAB, data=named(sql, {**LOCAL, **targets({**FILE, "schema": "dev", "sources": [{}, lookups]})})
    )
    built = local.build(sql, project_id)
    outputs = yaml.safe_load(built["entry"])["analytics"]
    assert outputs["target"] == "local" and list(outputs["outputs"]) == ["local"]
    out = outputs["outputs"]["local"]
    assert out["schema"] == "dev" and [a["path"] for a in out["attach"]] == [SHARE_URL, SHARE_URL]
    assert built["create_database"] is None

    same = browser.post(TAB, data=named(sql, {**LOCAL, **targets(MD, {**FILE, "name": "md"})}))
    assert same.status_code == 422 and "md is used twice." in same.text

    # Without targets, it's off, as it was before it was set up.
    browser.post(TAB, data={"threads": "8"})
    assert local.build(sql, project_id) is None and "Set Up Local Development" in browser.get(TAB).text


def test_each_target_reads_its_own_sources_under_the_same_names(admin, sql):
    browser, _ = admin
    project_id = with_raw_data(browser, sql)
    sample = {"reads": "database", "db": "md:ingest_sample", "alias": "ingest"}
    files = [{"reads": "file", "file": f"raw/{name}.duckdb"} for name in ("ingest", "lookups")]
    rows = targets(
        {**MD, "sources": [{}, {"reads": "database", "db": "md:lookups"}]},
        {"name": "sample", "db": "dbt_sample", "sources": [sample]},
        {"name": "offline", "builds": "file", "sources": files},
        {"name": "bare", "builds": "file", "db": "bare", "sources": []},
        default=2,
    )
    saved = browser.post(TAB, data=named(sql, {**LOCAL, **rows}), follow_redirects=False)
    # It reads the same flights environment as before, so there's nothing to reconcile.
    assert saved.status_code == 303 and "reconcile" not in saved.headers["location"]
    built = local.build(sql, project_id)
    profile = yaml.safe_load(built["entry"])["main"]
    attached = {
        name: [(a["alias"], a["path"]) for a in o.get("attach", [])] for name, o in profile["outputs"].items()
    }
    assert profile["target"] == "offline" and attached == {
        "md": [("ingest", SHARE_URL), ("lookups", "md:lookups")],
        "sample": [("ingest", "md:ingest_sample")],
        "offline": [("ingest", "raw/ingest.duckdb"), ("lookups", "raw/lookups.duckdb")],
        "bare": [],
    }
    assert built["create_database"].count("create database") == 2
    # Each file is filled from the MotherDuck data of the same name.
    assert [f["path"] for f in built["source_files"]] == ["raw/ingest.duckdb", "raw/lookups.duckdb"]
    assert "attach 'md:lookups';" in built["source_files"][1]["sql"]
    page = browser.get(TAB).text
    assert "copy from database ingest_sample to local_copy;" in page and "your databases" in page
    assert 'value="raw/ingest.duckdb"' in browser.get(TAB).text

    # Reading no flights environment, its developers need no grant.
    none = browser.post(TAB, data={**LOCAL, **targets({**MD, "sources": [sample]})}, follow_redirects=False)
    assert "reconcile=1" in none.headers["location"]
    browser.post(f"{TAB}/developers", data={"grantee_type": "role", "grantee": "developers"})
    flights = ingest.flights_environment(sql, env_row(sql, "ingest")["id"])
    assert ingest.derived_grants(sql, flights) == []

    for bad, message in (
        ({"sources": [{"reads": "file", "file": "raw.csv"}]}, "reads a .duckdb file"),
        ({"sources": [{"reads": "database", "db": "elsewhere"}]}, "reads md:"),
        ({"sources": [{}, sample]}, "two source databases called ingest"),
        (
            {"builds": "file", "sources": [{"reads": "file", "file": "dbt_dev.duckdb"}]},
            "builds into the file it reads",
        ),
    ):
        page = browser.post(TAB, data=named(sql, {**LOCAL, **targets({**MD, **bad})}))
        assert page.status_code == 422 and message in page.text

    # An export keeps them.
    browser.post(TAB, data=named(sql, {**LOCAL, **rows}))
    doc = export(browser)
    assert upload(browser, doc, slug="copy", name="Copy").status_code == 200
    copied = export(browser, "copy")["local_development"]
    assert copied["targets"] == doc["local_development"]["targets"]
    assert [[s["source"] for s in t["source_databases"]] for t in copied["targets"]] == [
        ["ingest", "md:lookups"],
        ["md:ingest_sample"],
        ["raw/ingest.duckdb", "raw/lookups.duckdb"],
        [],
    ]


def test_a_developer_chooses_the_default_target_before_downloading(admin, sql):
    browser, _ = admin
    with_raw_data(browser, sql)

    def default(query=""):
        return yaml.safe_load(browser.get(f"{PROFILE}{query}").text)["main"]["target"]

    # The choice is for that download only, and a target the project doesn't have leaves its own default.
    assert default("?target=local") == "local"
    assert default() == default("?target=gone") == "md"

    page = browser.get(TAB).text
    assert "<option selected>md</option>" in page and "\n  target: md\n" in page
    page = browser.get("/projects/main/local-setup?target=local").text
    assert "<option selected>local</option>" in page and "\n  target: local\n" in page
    assert 'href="/projects/main/profiles.yml?target=local"' in page

    # With one target there's nothing to choose.
    browser.post(TAB, data=named(sql, {**LOCAL, **targets(MD)}))
    assert 'name="target"' not in browser.get(TAB).text


def test_without_a_share_url_the_profile_says_what_to_do(admin, sql):
    browser, _ = admin
    project_id = with_raw_data(browser, sql)
    sql.execute("update environment_shares set url = null")
    built = local.build(sql, project_id)
    assert "md:ingest" in built["entry"]
    assert any("Run a reconcile check on Main" in n for n in built["notes"])


def test_developers_are_granted_the_raw_data(admin, sql, worker):
    browser, _ = admin
    with_raw_data(browser, sql)
    browser.post("/projects/main/environments", data=ENV | reading(sql))
    added = browser.post(f"{TAB}/developers", data={"grantee_type": "role", "grantee": "developers"})
    assert added.status_code == 200 and "developers" in added.text
    assert (
        browser.post(f"{TAB}/developers", data={"grantee_type": "role", "grantee": "developers"}).status_code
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
            "shares": [
                {
                    **seen_share("ingest", "ingest"),
                    "visibility": "discoverable",
                    "url": SHARE_URL.replace("6f1c", "7a2d"),
                }
            ],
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
    developer = sql.execute("select id from local_developers").fetchone()["id"]
    browser.post(f"{TAB}/developers/{developer}/delete")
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

    # The profile and the account page's setup are for developers; the settings are for admins.
    assert viewer.get(TAB).status_code == 403
    assert viewer.get(PROFILE).status_code == 200
    account = viewer.get("/account/local").text
    assert "Develop Main Locally" in account and f'action="{PROFILE}"' in account
    # Viewers don't build the project, so they get neither.
    page = browser.post("/admin/users/invite", data={"email": "lin@example.com", "role": "viewer"})
    path = re.search(r'value="(http://testserver/invite/[^"]+)"', page.text).group(1).removeprefix(ORIGIN)
    reader = app.browser()
    app.register(reader, f"{path}/options", {"display_name": "Lin"}, Authenticator(ORIGIN))
    assert reader.get(PROFILE).status_code == 403
    assert reader.get("/account/local").status_code == 404
    assert 'href="/account/local"' not in reader.get("/account").text
    assert app.browser().get(PROFILE, follow_redirects=False).status_code in (302, 303)


def test_export_and_import_keep_local_development(admin, sql):
    browser, _ = admin
    with_raw_data(browser, sql)
    browser.post(f"{TAB}/developers", data={"grantee_type": "user", "grantee": "ada@example.com"})
    doc = export(browser)
    exported = doc["local_development"]
    assert exported["developers"] == [{"type": "user", "grantee": "ada@example.com"}]
    assert [t["name"] for t in exported["targets"]] == ["md", "local"] and exported["threads"] == 8
    response = upload(browser, doc, slug="copy", name="Copy")
    assert response.status_code == 200, response.text
    copy = export(browser, "copy")
    for d in (doc, copy):
        del d["exported_at"], d["project"]["slug"], d["project"]["name"]
    assert copy == doc


def test_a_profiles_yml_fills_in_the_form(admin, sql):
    browser, _ = admin
    project_id = with_raw_data(browser, sql)
    fill = f"{TAB}/profile"

    # A profile Duckbuild made reads back as the targets it was made from.
    read = local.read_profile(sql, project_id, local.build(sql, project_id)["file"])
    assert read["targets"] == ingest.targets(sql, project_id)
    assert (read["profile_name"], read["threads"], read["notes"]) == ("main", 8, [])

    text = """
analytics:
  target: dev
  outputs:
    prod: {type: snowflake, password: hunter2}
    file: {type: duckdb, path: target/dev.duckdb}
    dev:
      type: duckdb
      path: md:scratch?motherduck_token=hunter2
      schema: staging
      threads: 6
      settings: {motherduck_token: hunter2}
      attach:
        - {path: raw/lookups.duckdb}
        - {path: "md:crm", alias: sales}
        - {path: "host=db password=hunter2", type: postgres, alias: app}
"""
    page = browser.post(fill, data={"profile": text})
    assert page.status_code == 200 and "hunter2" not in page.text
    assert 'value="analytics"' in page.text and 'name="threads" type="number" value="6"' in page.text
    assert "prod was left out" in page.text and "Left out of dev: settings." in page.text
    read = local.read_profile(sql, project_id, text)
    file, dev = read["targets"]
    assert (file["builds_into"], file["database"], file["is_default"]) == ("file", "dev", False)
    assert (dev["builds_into"], dev["database"], dev["schema"], dev["is_default"]) == (
        "motherduck",
        "scratch",
        "staging",
        True,
    )
    assert [(s["reads"], s["source"], s["alias"]) for s in dev["sources"]] == [
        ("file", "raw/lookups.duckdb", "lookups"),
        ("database", "md:crm", "sales"),
    ]
    # Nothing is saved until the form is.
    assert [t["name"] for t in ingest.targets(sql, project_id)] == ["md", "local"]

    # With several profiles, the one named in the form is used.
    both = text + "other:\n  outputs:\n    ci: {type: duckdb, path: 'md:ci'}\n"
    unclear = browser.post(fill, data={"profile": both})
    assert unclear.status_code == 422 and "analytics, other" in unclear.text
    assert unclear.headers["hx-retarget"] == "#profile-error"
    assert 'value="ci"' in browser.post(fill, data={"profile": both, "profile_name": "other"}).text
    for bad in ("", "just text", "a: [hunter2", "a: {outputs: {x: {type: postgres}}}"):
        refused = browser.post(fill, data={"profile": bad})
        assert refused.status_code == 422 and "hunter2" not in refused.text


def test_people_create_their_databases_with_their_own_tokens(app, admin, worker, sql):
    browser, _ = admin
    with_raw_data(browser, sql)
    assert "add a MotherDuck token" in browser.get(TAB).text
    ran = []
    worker.check_account = lambda token, work_dir: {"user": "ada", "databases": 0, "shares": 0}
    worker.run_statements = lambda token, statements, work_dir: ran.append((token, statements))
    check_work.answer_pending(worker)

    token = {"name": "Work", "token": "md_personal_token_wxyz"}
    assert browser.post("/account/motherduck", data=token, follow_redirects=False).status_code == 303
    again = browser.post("/account/motherduck", data=token)
    assert again.status_code == 422 and "Another of your tokens" in again.text
    assert "md_personal_token" not in again.text
    assert 'id="new-motherduck-token" popover data-reopen' in again.text
    assert 'hx-select="#motherduck-tokens"' in browser.get("/account/local").text
    # Adding one only signs in with it.
    assert check_work.answer_pending(worker) == 1 and ran == []
    assert "<code>ada</code>" in browser.get("/account/local").text

    token_id = sql.execute("select id from motherduck_tokens").fetchone()["id"]
    create = "/projects/main/create-database"
    for _ in range(2):  # A double click asks once.
        asked = browser.post(create, data={"token": token_id}, headers={"HX-Request": "true"})
        assert "Creating" in asked.text and 'hx-trigger="every 2s"' in asked.text
    assert check_work.answer_pending(worker) == 1
    assert ran == [("md_personal_token_wxyz", ['create database if not exists "dbt_dev"'])]
    page = browser.get(create).text
    assert "Created as <code>ada</code>" in page and "every 2s" not in page

    def refused(token, statements, work_dir):
        raise RunError("No permission to create databases.")

    worker.run_statements = refused
    browser.post(create, data={"token": token_id})
    check_work.answer_pending(worker)
    assert "No permission to create databases." in browser.get(TAB).text

    # Limited to another project, it's offered there instead.
    other_id = sql.execute(
        "insert into projects (slug, name, repo_url) values ('other', 'Other', 'https://example.com/o') returning id"
    ).fetchone()["id"]
    edit = f"/account/motherduck/{token_id}"
    assert f'action="{edit}#motherduck"' in browser.get("/account/local").text
    refused = browser.post(edit, data={"name": "Work", "reach": "some"}).text
    assert "at least one project" in refused and refused.count("data-reopen") == 1
    assert f'id="edit-motherduck-{token_id}" popover data-reopen' in refused
    browser.post(edit, data={"name": "Job", "reach": "some", "projects": [other_id]})
    assert browser.post(create, data={"token": token_id}).status_code == 404
    assert "add a MotherDuck token" in browser.get(TAB).text
    local.save_targets(sql, other_id, local.new_targets(sql, other_id))
    # The same database name in another project hasn't been created yet.
    page = browser.get("/admin/projects/other/local").text
    assert "Create Database" in page and "No permission" not in page
    browser.post(edit, data={"name": "Job", "reach": "all"})
    assert "Create Database" in browser.get(TAB).text

    # Nobody else can use it or remove it, and viewers have no use for one.
    other = make_viewer(app, browser, "operator")
    assert other.post(create, data={"token": token_id}).status_code == 404
    assert other.post(f"/account/motherduck/{token_id}/delete").status_code == 404
    viewer = make_viewer(app, browser)
    assert viewer.post("/account/motherduck", data=token).status_code == 403
    assert viewer.get("/account/local").status_code == 404

    browser.post(f"/account/motherduck/{token_id}/delete")
    assert (
        sql.execute("select 1 from secrets where purpose like 'motherduck_token:user:%'").fetchone() is None
    )
    assert "add a MotherDuck token" in browser.get(TAB).text
