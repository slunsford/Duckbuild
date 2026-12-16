"""Runs are numbered per project, and their pages live under it."""

from importlib import resources

import pytest
from psycopg.rows import dict_row

from duckbuild import runs
from duckbuild.db import Conn
from tests.test_environments import ENV
from tests.test_projects import add_project


def test_each_project_numbers_its_runs_and_pages_them_under_it(admin, sql):
    browser, _ = admin
    browser.post("/projects/main/environments", data=ENV)
    add_project(browser)
    browser.post("/projects/finance/environments", data={**ENV, "target_database": "finance_prod"})
    browser.post("/main/prod/jobs", data={"name": "Nightly", "steps": ["build"], "enabled": "on"})
    browser.post("/finance/prod/jobs", data={"name": "Ledger", "steps": ["build"], "enabled": "on"})
    jobs = {r["name"]: r["id"] for r in sql.execute("select id, name from jobs").fetchall()}

    first = runs.enqueue_job(sql, jobs["Nightly"], "manual")
    theirs = runs.enqueue_job(sql, jobs["Ledger"], "manual")
    second = runs.enqueue_job(sql, jobs["Nightly"], "manual")
    assert [runs.numbered(sql, r)["number"] for r in (first, theirs, second)] == [1, 1, 2]
    assert runs.numbered(sql, theirs)["path"] == "/finance/runs/1"

    # A deleted run's number isn't used again.
    sql.execute("delete from runs where id = %s", (second,))
    assert runs.numbered(sql, runs.enqueue_job(sql, jobs["Nightly"], "manual"))["number"] == 3

    page = browser.get("/finance/runs/1")
    assert page.status_code == 200 and "<h1>Run #1" in page.text and "Ledger" in page.text
    assert "Nightly" in browser.get("/main/runs/1").text
    assert browser.get("/main/runs/2").status_code == 404
    started = browser.post(f"/jobs/{jobs['Ledger']}/run", follow_redirects=False)
    assert started.headers["location"] == "/finance/runs/2"


def test_a_run_page_works_when_an_environment_shares_the_projects_slug(admin, sql):
    browser, _ = admin
    browser.post("/projects/main/environments", data={**ENV, "slug": "main"})
    browser.post("/main/jobs", data={"name": "Nightly", "steps": ["build"], "enabled": "on"})
    job = sql.execute("select id from jobs").fetchone()["id"]
    runs.enqueue_job(sql, job, "manual")
    # With one project, /main/… is the environment's, but a run's page is always the project's.
    assert "<h1>Run #1" in browser.get("/main/runs/1").text


@pytest.fixture
def before(postgresql):
    """Two projects' runs, interleaved, just before the migration."""
    info = postgresql.info
    url = f"postgresql://{info.user}@{info.host}:{info.port}/{info.dbname}"
    files = sorted(
        (f for f in resources.files("duckbuild.migrations").iterdir() if f.name.endswith(".sql")),
        key=lambda f: f.name,
    )
    with Conn.connect(url, autocommit=True, row_factory=dict_row) as conn:
        for f in files:
            if f.name < "0108":
                conn.execute(f.read_bytes())
        conn.execute("insert into projects (slug, name, repo_url) values ('a', 'A', 'r'), ('b', 'B', 'r')")
        conn.execute("insert into connections (name, username) values ('c', 'sa')")
        conn.execute(
            "insert into environments (project_id, connection_id, slug, name, ref_kind, target_database, dbt_target)"
            " values (1, 1, 'prod', 'Prod', 'release', 'a_prod', 'prod'), (2, 1, 'prod', 'Prod', 'release', 'b_prod', 'prod')"
        )
        for project in (1, 2, 1, 1, 2):
            conn.execute(
                "insert into runs (environment_id, project_id, trigger, kind, status)"
                " values (%s, %s, 'manual', 'job', 'success')",
                (project, project),
            )
        # A pull request's flight report names the run that ran each flight by its id.
        conn.execute(
            "update runs set flights_report = %s where id = 4",
            ('{"flights": [{"name": "orders", "run": {"id": 7, "check_run": 3}}, {"name": "stock"}]}',),
        )
        migration = next(f for f in files if f.name.startswith("0108")).read_bytes()
        yield conn, lambda: conn.execute(migration)


def test_runs_so_far_are_numbered_in_order_per_project(before):
    conn, migrate = before
    migrate()
    rows = conn.execute("select id, project_id, number from runs order by id").fetchall()
    assert [(r["project_id"], r["number"]) for r in rows] == [(1, 1), (2, 1), (1, 2), (1, 3), (2, 2)]
    counts = conn.execute("select id, run_count from projects order by id").fetchall()
    assert [r["run_count"] for r in counts] == [3, 2]
    report = conn.execute("select flights_report from runs where id = 4").fetchone()["flights_report"]
    assert report["flights"] == [
        {"name": "orders", "run": {"id": 7, "check_run": 3, "check_run_number": 2}},
        {"name": "stock"},
    ]
    # New runs go on from there.
    conn.execute(
        "insert into runs (environment_id, project_id, trigger, kind) values (2, 2, 'manual', 'job')"
    )
    assert conn.execute("select max(number) as n from runs where project_id = 2").fetchone()["n"] == 3
