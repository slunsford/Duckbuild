"""Exporting a project's settings to a file, and importing one as a new project."""

import json

from tests.test_environments import ENV
from tests.test_ingest import FLIGHTS, add_connection
from tests.test_reconcile import setup_environment
from tests.test_worker import make_job


def build_project(browser, sql) -> None:
    """The main project with a flights environment, a dbt environment reading it, and a job with everything set."""
    add_connection(browser)
    assert browser.post("/projects/main/environments", data=FLIGHTS).status_code == 200
    owned = setup_environment(browser)
    share = sql.execute("select id from environment_shares where name = 'marts'").fetchone()["id"]
    browser.post(f"{owned}/shares/{share}/grants", data={"grantee_type": "role", "grantee": "analysts"})
    browser.post("/main/prod", data={**ENV, "attach_alias": "lookups", "attach_source": "md:lookups"})
    browser.post("/main/prod/recipients", data={"email": "team@example.com"})
    browser.post("/admin/projects/main/recipients", data={"email": "lead@example.com"})
    browser.post(
        "/projects/main/environments",
        data=ENV | {"slug": "ci", "name": "CI", "target_database": "analytics_ci", "dbt_target": "ci"},
    )
    envs = {r["slug"]: r["id"] for r in sql.execute("select id, slug from environments")}
    # Named outright, rather than following the project's only flights environment.
    sql.execute("update environments set reads_from_id = %s where id = %s", (envs["ingest"], envs["prod"]))
    job = make_job(
        sql,
        envs["ci"],
        name="PR checks",
        steps=["build --select state:modified+", "test"],
        defer_environment_id=envs["prod"],
        on_pull_request=True,
        pr_isolation="schema",
    )
    browser.post(
        f"/jobs/{job}/schedules", data={"every": "cron", "cron": "0 6 * * 1-5", "timezone": "Europe/Paris"}
    )
    browser.post(
        f"/jobs/{job}/blackouts",
        data={"starts_at": "22:00", "ends_at": "02:00", "timezone": "UTC", "days": "weekends"},
    )
    browser.post(f"/jobs/{job}/recipients", data={"email": "ci@example.com"})


def export(browser, slug="main") -> dict:
    response = browser.get(f"/admin/projects/{slug}/export")
    assert response.status_code == 200, response.text
    assert response.headers["content-disposition"] == f'attachment; filename="{slug}.duckbuild.json"'
    return response.json()


def upload(browser, doc, **fields):
    data = json.dumps(doc).encode() if isinstance(doc, dict) else doc
    return browser.post(
        "/admin/projects/import",
        data=fields,
        files={"file": ("p.duckbuild.json", data, "application/json")},
    )


def test_export_holds_every_setting_but_no_token(admin, sql):
    browser, _ = admin
    build_project(browser, sql)
    response = browser.get("/admin/projects/main/export")
    assert "md_secret_token" not in response.text and "abcd" not in response.text
    doc = response.json()
    assert doc["project"] == {
        "slug": "main",
        "name": "Main",
        "repo_url": "https://example.com/a.git",
        "dbt_project_dir": ".",
        "pages_dir": "pages",
    }
    assert [c["name"] for c in doc["connections"]] == ["Flights", "Prod writer"]
    envs = {e["slug"]: e for e in doc["environments"]}
    assert envs["ingest"]["shares"][0]["managed"] is True
    prod = envs["prod"]
    assert prod["reads_from"] == {"project": "main", "environment": "ingest"}
    assert prod["databases"] == ["analytics_marts"]
    assert prod["shares"] == [
        {
            "name": "marts",
            "database_name": "analytics_marts",
            "access": "restricted",
            "visibility": "hidden",
            "update_mode": "automatic",
            "managed": False,
            "grants": [{"type": "role", "grantee": "analysts"}],
        }
    ]
    assert prod["attachments"] == [{"alias": "lookups", "source": "md:lookups"}]
    assert prod["alert_recipients"] == ["team@example.com"]
    assert doc["alert_recipients"] == ["lead@example.com"]
    (job,) = envs["ci"]["jobs"]
    assert job["defer_to"] == "prod" and job["pr_isolation"] == "schema"
    assert job["schedules"] == [{"cron": "0 6 * * 1-5", "timezone": "Europe/Paris", "enabled": True}]
    assert job["blackouts"] == [
        {"timezone": "UTC", "days": "weekends", "starts_at": "22:00", "ends_at": "02:00"}
    ]
    assert job["alert_recipients"] == ["ci@example.com"]
    assert sql.execute("select action from audit_log order by id desc limit 1").fetchone()["action"] == (
        "project.export"
    )


def test_import_makes_the_same_project_reusing_connections(admin, sql):
    browser, _ = admin
    build_project(browser, sql)
    doc = export(browser)
    response = upload(browser, doc, slug="copy", name="Copy")
    assert response.status_code == 200, response.text
    assert "Imported Copy, with 3 environments and 1 job." in response.text

    copy = export(browser, "copy")
    for d in (doc, copy):
        del d["exported_at"], d["project"]["slug"], d["project"]["name"]
    # The copy reads from its own flights environment, not the original's.
    next(e for e in doc["environments"] if e["slug"] == "prod")["reads_from"]["project"] = "copy"
    assert copy == doc
    assert sql.execute("select count(*) as n from connections").fetchone()["n"] == 2

    # Imported schedules are due, and the copy's environments are where its own URLs say.
    assert sql.execute(
        "select s.next_run_at is not null as due from job_schedules s join jobs j on j.id = s.job_id"
        " join environments e on e.id = j.environment_id join projects p on p.id = e.project_id"
        " where p.slug = 'copy'"
    ).fetchone()["due"]
    assert browser.get("/copy/prod").status_code == 200


def test_import_adds_missing_connections_without_a_token(admin, sql):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    doc = export(browser)
    doc["connections"][0]["name"] = "Elsewhere"
    doc["environments"][0]["connection"] = "Elsewhere"
    response = upload(browser, doc, slug="other")
    assert response.status_code == 200, response.text
    added = sql.execute(
        "select id, service_account, token_secret_id from connections where name = 'Elsewhere'"
    ).fetchone()
    assert added["service_account"] == "prod_sa" and added["token_secret_id"] is None
    assert f'href="/admin/connections/{added["id"]}">Elsewhere</a>' in response.text


def test_import_turns_down_a_file_with_problems_and_changes_nothing(admin, sql):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    doc = export(browser)

    taken = upload(browser, doc)
    assert taken.status_code == 422 and "A project with the slug main already exists" in taken.text

    bad = json.loads(json.dumps(doc))
    bad["connections"][0]["service_account"] = "someone_else"
    bad["environments"][0]["target_database"] = "not a name"
    bad["environments"][0]["jobs"] = [{"name": "Broken", "steps": ["init"], "schedules": [{"cron": "nope"}]}]
    response = upload(browser, bad, slug="other")
    assert response.status_code == 422
    assert "this instance has a connection of that name for prod_sa, not someone_else" in response.text
    assert "target database: A database name" in response.text
    assert "job Broken: step 1" in response.text and "schedule &#39;nope&#39;" in response.text

    assert upload(browser, b"not json", slug="other").status_code == 422
    assert "isn&#39;t JSON" in upload(browser, b"not json", slug="other").text
    assert upload(browser, {"something": "else"}, slug="other").status_code == 422
    assert [r["slug"] for r in sql.execute("select slug from projects")] == ["main"]


def test_project_slugs_cannot_hide_project_pages(admin):
    browser, _ = admin
    response = browser.post(
        "/admin/projects", data={"name": "Import", "slug": "import", "repo_url": "https://example.com/i.git"}
    )
    assert response.status_code == 422
    assert browser.get("/admin/projects/import").status_code == 200
