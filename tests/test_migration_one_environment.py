"""Flights, guides and dives environments become ordinary ones, with jobs that do what each did by itself."""

from importlib import resources

import pytest
from psycopg import errors
from psycopg.rows import dict_row

from duckbuild.db import Conn


@pytest.fixture
def before(postgresql):
    """An install just before the migration: a dbt, a flights, a guides and a dives environment in one project."""
    info = postgresql.info
    url = f"postgresql://{info.user}@{info.host}:{info.port}/{info.dbname}"
    files = sorted(
        (f for f in resources.files("duckbuild.migrations").iterdir() if f.name.endswith(".sql")),
        key=lambda f: f.name,
    )
    with Conn.connect(url, autocommit=True, row_factory=dict_row) as conn:
        for f in files:
            if f.name < "0095":
                conn.execute(f.read_bytes())
        conn.execute("insert into projects (slug, name, repo_url) values ('main', 'Main', 'r')")
        conn.execute("insert into connections (name, username) values ('c', 'sa')")
        for slug, kind, target, source, dbt in (
            ("prod", "dbt", "analytics", None, "prod"),
            ("ingest", "flights", "ingest", "raw", None),
            ("guides", "guides", None, None, None),
            ("dives", "dives", None, None, None),
        ):
            conn.execute(
                "insert into environments (project_id, connection_id, slug, name, kind, ref_kind, target_database,"
                " source_name, dbt_target, flights_dir) values (1, 1, %s, initcap(%s), %s, 'release', %s, %s, %s,"
                " 'pipelines')",
                (slug, slug, kind, target, source, dbt),
            )
        conn.execute(
            "insert into jobs (environment_id, name, steps) values (1, 'Nightly', array['seed', 'build --select a'])"
        )
        migration = next(f for f in files if f.name.startswith("0095")).read_bytes()

        def migrate():
            with conn.transaction():
                conn.execute(migration)

        yield conn, migrate


def test_each_kind_becomes_a_deployed_environment_with_its_job(before):
    conn, migrate = before
    for env_id, kind in ((1, "dbt"), (2, "deploy"), (3, "publish"), (4, "dives_publish")):
        conn.execute(
            "insert into runs (environment_id, project_id, job_id, trigger, kind, status, started_at, finished_at)"
            " values (%s, 1, %s, 'git', %s, 'success', now(), now())",
            (env_id, 1 if kind == "dbt" else None, kind),
        )
    conn.execute("insert into run_steps (run_id, position, args, status) values (1, 1, '{seed}', 'success')")
    conn.execute(
        "update environments set deploy_alert_state = 'failing', deploy_failing_since_run_id = 2 where slug = 'ingest'"
    )
    migrate()

    envs = conn.execute(
        "select slug, kind, target_database, raw_database, source_name from environments order by id"
    ).fetchall()
    assert [tuple(e.values()) for e in envs] == [
        ("prod", "deployed", "analytics", None, None),
        ("ingest", "deployed", None, "ingest", "raw"),
        ("guides", "deployed", None, None, None),
        ("dives", "deployed", None, None, None),
    ]
    assert conn.execute("select flights_dir, guides_dir, dives_dir from projects").fetchone() == {
        "flights_dir": "pipelines",
        "guides_dir": "guides",
        "dives_dir": "dives",
    }
    jobs = conn.execute(
        "select environment_id, name, steps, on_merges_and_releases as git, alert_state::text as alert,"
        " failing_since_run_id as since from jobs order by environment_id"
    ).fetchall()
    dbt = [{"kind": "dbt", "command": "seed"}, {"kind": "dbt", "command": "build --select a"}]
    assert [tuple(j.values()) for j in jobs] == [
        (1, "Nightly", dbt, False, "ok", None),
        (2, "Deploy Flights", [{"kind": "deploy_flights"}], True, "failing", 2),
        (3, "Publish Guides", [{"kind": "publish_guides"}], True, "ok", None),
        (4, "Publish Dives", [{"kind": "publish_dives"}], True, "ok", None),
    ]
    # Past deploys and publishes are that job's runs, with the same numbers.
    runs = conn.execute(
        "select r.id, r.kind, j.name, s.kind as step, s.status::text as status from runs r"
        " join jobs j on j.id = r.job_id join run_steps s on s.run_id = r.id order by r.id"
    ).fetchall()
    assert [tuple(r.values()) for r in runs] == [
        (1, "job", "Nightly", "dbt", "success"),
        (2, "job", "Deploy Flights", "deploy_flights", "success"),
        (3, "job", "Publish Guides", "publish_guides", "success"),
        (4, "job", "Publish Dives", "publish_dives", "success"),
    ]


def test_flight_runs_learn_what_they_were_runs_of(before):
    conn, migrate = before
    conn.execute(
        "insert into flights (environment_id, name, path, flight_id) values (2, 'orders', 'pipelines/orders',"
        " gen_random_uuid())"
    )
    conn.execute("insert into flight_runs (flight_id, run_number, status) values (1, 4, 'succeeded')")
    migrate()
    flight = conn.execute("select flight_id from flights").fetchone()["flight_id"]
    conn.execute("insert into flight_runs (flight_id, run_number, status) values (1, 5, 'succeeded')")
    known = conn.execute(
        "select project_id, flight_name, environment_slug, motherduck_flight_id from flight_runs order by id"
    ).fetchall()
    assert [tuple(r.values()) for r in known] == [(1, "orders", "ingest", flight)] * 2
    conn.execute("delete from environments where slug = 'ingest'")
    kept = conn.execute("select flight_id, flight_name from flight_runs").fetchall()
    assert [tuple(r.values()) for r in kept] == [(None, "orders")] * 2


def test_environments_that_disagree_on_a_directory_stop_it(before):
    conn, migrate = before
    conn.execute(
        "insert into environments (project_id, connection_id, slug, name, kind, ref_kind, target_database,"
        " source_name, flights_dir) values (1, 1, 'other', 'Other', 'flights', 'release', 'other', 'other', 'elsewhere')"
    )
    with pytest.raises(
        errors.RaiseException, match=r"flights directories in Main \(Ingest: pipelines, Other: elsewhere\)"
    ):
        migrate()
    # Nothing changed, so the version before still runs.
    assert conn.execute("select count(*) as n from environments where kind = 'flights'").fetchone()["n"] == 2
