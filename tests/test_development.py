"""The development guide for agents: the project's settings it depends on, and warnings whose fixes are calls."""

from tests.test_api import agent, call, make_token
from tests.test_ingest import FLIGHTS, add_connection

STAGING = {
    "name": "Staging",
    "slug": "staging",
    "ref_kind": "branch",
    "ref_name": "main",
    "connection_id": "2",
    "target_database": "analytics_staging",
    "dbt_target": "staging",
    "raw_database": "ingest_staging",
    "source_name": "",
    "flight_database_key": "TARGET_DATABASE",
}


def fix_all(admins, found):
    for w in found["warnings"]:
        response = call(admins, w["fix"]["tool"], **w["fix"]["arguments"])
        assert response.status_code == 200, (w, response.text)


def test_the_guide_gives_the_projects_settings_and_fixes_for_what_stops_the_workflow(app, admin, sql):
    browser, _ = admin
    add_connection(browser)
    assert (
        browser.post("/projects/main/environments", data=FLIGHTS, follow_redirects=False).status_code == 303
    )
    client = agent(app, make_token(browser))
    admins = agent(app, make_token(browser, "Admin", "admin"))

    found = call(client, "get_development_guide").json()
    assert "database: ingest" in found["guide"] and found["project"]["flights_dir"] == "flights"
    assert (found["environments"][0]["source_name"], found["environments"][0]["flight_database_key"]) == (
        "ingest",
        None,
    )
    assert [w["fix"]["tool"] for w in found["warnings"]] == [
        "update_environment",
        "create_job",
        "update_local_development",
    ]
    assert found["warnings"][0]["fix"]["arguments"]["flight_database_key"] == "TARGET_DATABASE"
    assert found["warnings"][1]["fix"]["arguments"]["steps"] == ["deploy flights", "run flights --changed"]
    assert "admin token" in found["fixes"]
    # Advice only: the call changed nothing.
    assert sql.execute("select count(*) as n from jobs").fetchone()["n"] == 0

    # Staging has flights of its own under another name, and takes pull requests with no CI job.
    assert (
        browser.post("/projects/main/environments", data=STAGING, follow_redirects=False).status_code == 303
    )
    fix_all(admins, found)
    found = call(client, "get_development_guide").json()
    problems = [(w["environment"], w["fix"]["tool"]) for w in found["warnings"]]
    assert problems == [
        ("staging", "update_environment"),
        ("staging", "create_job"),
        ("staging", "create_job"),
    ]
    assert found["warnings"][0]["fix"]["arguments"]["source_name"] == "ingest"
    ci, merge = (w["fix"]["arguments"] for w in found["warnings"][1:])
    assert ci["on_pull_request"] and merge["on_merges_and_releases"]
    assert ci["steps"] == ["check flights", "run flights --changed", "build --select state:modified+"]
    assert merge["steps"] == ["deploy flights", "run flights --changed", "build --select state:modified+"]
    fix_all(admins, found)
    found = call(client, "get_development_guide").json()
    assert found["warnings"] == [] and "fixes" not in found
    staging = next(e for e in found["environments"] if e["slug"] == "staging")
    assert staging["source_name"] == "ingest" and staging["reads_raw_data_as"] == ["ingest"]
    assert {j["type"] for j in found["jobs"]} == {"CI", "Merge"}

    # A CI job that leaves out the flight steps gets them back in front of its build.
    job = next(j for j in found["jobs"] if j["type"] == "CI")
    call(admins, "update_job", job_id=job["id"], steps=["build --select state:modified+"])
    found = call(client, "get_development_guide").json()
    assert [w["fix"]["arguments"] for w in found["warnings"]] == [
        {
            "job_id": job["id"],
            "steps": ["check flights", "run flights --changed", "build --select state:modified+"],
        }
    ]
    fix_all(admins, found)

    # Without a database key, pull requests can't run flights.
    call(admins, "update_environment", environment="staging", flight_database_key=None)
    found = call(client, "get_development_guide").json()
    assert [w["fix"] for w in found["warnings"]] == [
        {
            "tool": "update_environment",
            "arguments": {
                "project": "main",
                "environment": "staging",
                "flight_database_key": "TARGET_DATABASE",
            },
        }
    ]


def test_the_writing_guides_are_served(app, admin):
    browser, _ = admin
    client = agent(app, make_token(browser))
    assert "front matter" in call(client, "get_guides_guide").json()["guide"]
    assert "REQUIRED_DATABASES" in call(client, "get_dives_guide").json()["guide"]
